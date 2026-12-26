"""Moving the disks of a running VM to and from other SRs, as XAPI 26.1.23 does it.

Out of this SR: XAPI calls Data.mirror. A process on the VM's host copies the disk to
an NBD server, while tapdisk logs which blocks the VM changes. It then copies those,
and so on, until few are left. When XAPI stops the VM to continue it elsewhere,
Disk.deactivate() waits until the rest is copied, and fails if it cannot be. So XAPI
never starts a VM on a copy that lacks something. Data.stat cannot tell it that late.
If the VM is off, XAPI makes the same calls, but the disk is attached and not open, and
XAPI has to be told to close the new disk, see pool.close_moved().

Into this SR from a driver of the same kind (SMAPIv3): XAPI writes to a new disk through
its tapdisk. Nothing here is involved.

Into this SR from an older driver (SMAPIv1): XAPI makes two disks. It sends what the VM
writes from now on to the first, "leaf", and everything else to the second, "base". At
the end it stops the VM and calls Volume.compose, to put the first on top of the second.
As this driver could only do that by copying, one process receives both. From when the
base is there, it writes both to the base, where the VM's writes win. So in the end the
two only swap volumes. XAPI attaches the leaf as domain MIR<hash> and the base as
CP<hash>.

State: <vdi>.move, by this process, and <vdi>.move-end, by Disk when the VM stops.
Locks: "move-<vdi>" is held as long as the process lives, "move-step-<vdi>" while it
changes logs.
"""
import array
import contextlib
import logging
import mmap
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse

from msavol import host, meta

log = logging.getLogger("msavol")

SECTOR = 512
MIB = 1 << 20
BRIEF = 128 * MIB  # this much may be left to copy when the VM is stopped
REQUESTS = 8  # as many as tapdisk's NBD server takes at once
# Seconds for one answer from the other SR, to a write of 1 MiB. Not for the whole copy,
# which may take days. Patient, as a slow moment must not cost that, or a stopped VM.
# A broken connection is noticed without this.
TIMEOUT = 600
RECONNECT = 10  # seconds for the VM's tapdisk to be back, in case it is just paused
WRITE, DISCONNECT = 1, 2
OPTION = struct.Struct(">8sII")
REQUEST = struct.Struct(">IHH8sQI")
REPLY = struct.Struct(">II8s")


def _receive(sock, count):
    data = mmap.mmap(-1, max(count, 1))  # aligned, as O_DIRECT needs
    view, done = memoryview(data), 0
    while done < count:
        got = sock.recv_into(view[done:count])
        if not got:
            raise host.HostError("the other side closed the connection")
        done += got
    return view[:count]


class Client:
    """Writes to an NBD server. The one connection is used until the end, because
    XAPI's proxy only takes one."""

    def __init__(self, sock, name):
        self.sock = sock
        sock.settimeout(TIMEOUT)
        self.waiting = 0
        if bytes(_receive(sock, 16)) != b"NBDMAGICIHAVEOPT":
            raise host.HostError("this is not an NBD server")
        _receive(sock, 2)
        sock.sendall(struct.pack(">I", 3) + OPTION.pack(b"IHAVEOPT", 1, len(name)) + name)
        self.size = struct.unpack(">QH", _receive(sock, 10))[0]

    @classmethod
    def connect(cls, uri):
        parts = urlparse(uri)  # nbd+unix:///<export>?socket=<path>
        path = parse_qs(parts.query)["socket"][0]
        sock = socket.socket(socket.AF_UNIX)
        host.retry(lambda: sock.connect(path), TIMEOUT)  # the proxy may be starting
        return cls(sock, (parts.netloc + parts.path).strip("/").encode())

    def _reply(self):
        magic, error, _ = REPLY.unpack(_receive(self.sock, REPLY.size))
        if magic != 0x67446698 or error:
            raise host.HostError("the other side reports error %d" % error)
        self.waiting -= 1

    def write(self, offset, data):
        if self.waiting == REQUESTS:
            self._reply()
        self.sock.sendall(REQUEST.pack(0x25609513, 0, WRITE, bytes(8), offset, len(data)))
        self.sock.sendall(data)
        self.waiting += 1

    def settle(self):
        while self.waiting:
            self._reply()

    def idle(self, seconds):
        """Waits. There is nothing to receive meanwhile, unless the other side is gone."""
        if select.select([self.sock], [], [], seconds)[0]:
            raise host.HostError("the other side closed the connection")


def serve(sock, size, opened, write, closed):
    """The server's side of one connection, for clients that only write. opened(name)
    is called for each client, write(offset, data) for each request, several at once,
    and closed() when a client has said goodbye and all it wrote is there. Like tapdisk's,
    it then starts over, because tapdisk as the client does that whenever it is paused.
    Returns if no other client follows."""
    lock = threading.Lock()

    def handle(handle_id, offset, data):
        error = 0
        try:
            write(offset, data)
        except Exception as e:
            log.error("writing %d bytes at %d: %s", len(data), offset, e)
            error = 5
        with lock, contextlib.suppress(OSError):
            sock.sendall(REPLY.pack(0x67446698, error, handle_id))

    while True:
        try:
            sock.sendall(b"NBDMAGICIHAVEOPT" + struct.pack(">H", 3))
            flags = struct.unpack(">I", _receive(sock, 4))[0]
        except (OSError, host.HostError):
            return
        while True:
            _, option, length = OPTION.unpack(_receive(sock, OPTION.size))
            data = bytes(_receive(sock, length))
            if option == 1:
                break
            sock.sendall(struct.pack(">QIII", 0x3e889045565a9, option, 0x80000001, 0))
        opened(data.rstrip(b"\0").decode())
        sock.sendall(struct.pack(">QH", size, 1) + bytes(0 if flags & 2 else 124))
        with ThreadPoolExecutor(REQUESTS) as pool:  # waits for the last ones
            room = threading.Semaphore(4 * REQUESTS)
            while True:
                magic, _, kind, handle_id, offset, length = REQUEST.unpack(
                    _receive(sock, REQUEST.size))
                if magic != 0x25609513:
                    raise host.HostError("unexpected data")
                if kind == DISCONNECT:
                    break
                if kind != WRITE or offset + length > size \
                        or offset % SECTOR or length % SECTOR:
                    raise host.HostError("unexpected request %d at %d+%d" % (
                        kind, offset, length))
                data = _receive(sock, length)
                room.acquire()
                pool.submit(handle, handle_id, offset, data).add_done_callback(
                    lambda _: room.release())
        closed()


class Move:
    """What Disk needs to know about the process that moves it."""

    def __init__(self, sr, vdi):
        self.sr = sr
        self.vdi = vdi
        self.path = "%s/%s/%s.move" % (host.RUN, sr, vdi)
        self.end = self.path + "-end"
        self.socket = "%s/%s" % (host.RUN, vdi)  # short enough for a socket's name
        self.lock = threading.Lock()

    def load(self):
        return host.load_json(self.path)

    def update(self, **changes):
        with self.lock:
            host.save_json(self.path, dict(self.load(), **changes))

    def running(self):
        return host.locked("move-" + self.vdi)

    def start(self, kind, *args, tasks=()):
        if self.running():
            raise host.HostError("%s is being moved already" % self.vdi)
        self.forget()
        key = str(uuid.uuid4())
        host.save_json(self.path, {
            "id": key, "kind": kind, "pid": None, "ready": False, "base": None,
            "complete": False, "failed": False, "finished": False, "progress": 0.0,
            "tasks": tasks, "closed": False})
        with host.lock("move-" + self.vdi) as f:  # the process inherits it
            subprocess.Popen(
                [sys.executable, "-m", "msavol.move", kind, self.sr, self.vdi] +
                list(args), pass_fds=[f.fileno()], start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
        return key

    def stop(self):
        while self.running():
            pid = self.load()["pid"]
            if pid:  # not during a log change, as the guest is paused then
                with host.lock("move-step-" + self.vdi), \
                        contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            time.sleep(0.05)

    def forget(self):
        for path in (self.path, self.end, self.path + "-log0", self.path + "-log1",
                     self.socket + ".fd", self.socket + ".nbd"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)

    # -- out of this SR ------------------------------------------------------------

    def status(self, key):
        for _ in range(20):  # XAPI asks again at once
            running = self.running()  # first: it ends after it has saved its state
            st = self.load()
            if not st or st["id"] != key:
                return {"failed": True, "complete": False}
            failed = st["failed"] or not (running or st["finished"])
            if failed or st["complete"]:
                break
            time.sleep(0.25)
        return {"failed": failed, "complete": st["complete"] and not failed,
                "progress": st["progress"]}

    def closing(self):
        """Before the VM's disk is closed, without that disk's lock. Returns whether
        the rest has to be copied."""
        st = self.load()
        if not st or st["kind"] != "send":
            return False
        with host.lock("move-step-" + self.vdi):  # no more log changes after this
            host.save_json(self.end, {"closed": False})
            complete = self.load()["complete"]
        if not complete:  # XAPI has not been told that it could stop the VM
            self.stop()
            self.update(failed=True)
        return complete

    def reopened(self):
        """Before the disk is opened. If the VM reboots once the copy is complete, the
        copy lacks everything from then on, and xapi may not have noticed."""
        if self.load():
            self.update(failed=True, finished=False)

    def finish(self):
        """After the disk was closed: waits for the rest. Returns whether all is there."""
        host.save_json(self.end, {"closed": True})
        while self.running() and not self.load()["failed"]:
            time.sleep(0.05)
        return self.load()["finished"]

    # -- into this SR --------------------------------------------------------------

    def listen(self):
        """Returns the socket that takes the connection with the VM's writes."""
        self.start("receive")
        while not self.load()["ready"]:
            if not self.running():
                raise host.HostError("cannot receive %s, see SMlog" % self.vdi)
            time.sleep(0.05)
        host.leave_service_cgroup(self.load()["pid"])  # see Receiver.run()
        return self.socket + ".fd"

    def over(self):
        """Whether the VM's writes no longer arrive."""
        running, st = self.running(), self.load()
        return not running or not st or st["closed"] or st["failed"]

    def received(self):
        """Ends receiving. Returns the base, and whether everything is in it. The VM's
        tapdisk has said goodbye by now, but that may not have been handled yet."""
        deadline, alive, st = time.time() + TIMEOUT, self.running(), self.load()
        while alive and st and st["base"] and not st["closed"] and not st["failed"] \
                and time.time() < deadline:
            time.sleep(0.05)
            alive, st = self.running(), self.load()
        self.stop()
        if not st:  # xapi detached it at the same time
            return None, False
        return st["base"], alive and st["closed"] and not st["failed"]


def opened_as(sr, domain):
    """The disks that this host has open as that domain."""
    run = "%s/%s/" % (host.RUN, sr)
    return [name[:-5] for name in os.listdir(run) if name.endswith(".json") and
            domain in (host.load_json(run + name) or {}).get("domains", [])]


def receiving(sr, domain):
    """Those of them that are being received."""
    return [vdi for vdi in opened_as(sr, domain)
            if (Move(sr, vdi).load() or {}).get("kind") == "receive"]


def receiver(sr, domain):
    """The socket for the base of a disk that is being received, if domain is one."""
    found = receiving(sr, "MIR" + domain[2:]) if domain.startswith("CP") else []
    if len(found) > 1:
        raise host.HostError("several disks are being received as %s" % domain)
    return Move(sr, found[0]).socket + ".nbd" if found else None


class Sender:
    def __init__(self, move, disk):
        self.move = move
        self.disk = disk
        self.log = None

    def _next_log(self):
        """Tapdisk continues with an empty log."""
        last = self.log or ""
        new = self.move.path + ("-log1" if last.endswith("0") else "-log0")
        with open(new, "wb") as f:
            f.truncate(meta.LOG_HEADER.size + meta.bitmap_bytes(self.size))
        self.disk.log_move(new)
        self.log = new

    @staticmethod
    def _bits(path):
        with open(path, "rb") as f:
            f.seek(meta.LOG_HEADER.size)
            return f.read()

    def _changed(self, path):
        """The changed parts of the disk, as (offset, length)"""
        bits, start, end = self._bits(path), 0, 0
        for run in re.finditer(b"[^\0]+", bits):
            for n in range(run.start() * 8, run.end() * 8):
                if bits[n // 8] >> n % 8 & 1:
                    offset = n * meta.CBT_BLOCK
                    if offset != end or end - start == MIB:
                        if end:
                            yield start, end - start
                        start = offset
                    end = offset + meta.CBT_BLOCK
        if end:
            yield start, end - start

    def run(self, uri):
        remote = Client.connect(uri)
        device = os.open(self.disk.state()["device"], os.O_RDONLY | os.O_DIRECT)
        self.size = os.lseek(device, 0, os.SEEK_END)
        if remote.size < self.size:
            raise host.HostError("the other disk is smaller")
        everything = ((n, MIB) for n in range(0, self.size, MIB))
        if not self.disk.state()["active"]:  # the VM is off, and see reopened()
            self.copy(device, remote, everything, True)
            self.move.update(complete=True, finished=True, progress=1.0)
            return
        with host.lock("move-step-" + self.move.vdi):
            self._next_log()  # from now on, changes are logged
        self.copy(device, remote, everything, True)
        while True:
            changes, last = self.step()
            if changes:
                self.copy(device, remote, self._changed(changes), False)
            if last:
                break
            for _ in range(0 if changes else 20):  # reading a large log takes a while
                remote.idle(0.05)
                if os.path.exists(self.move.end):
                    break
        self.move.update(finished=True)

    def step(self):
        """Returns the log with what to copy next, and whether that is the last."""
        with host.lock("move-step-" + self.move.vdi):
            end = host.load_json(self.move.end)
            if end:
                return (self.log, True) if end["closed"] else (None, False)
            blocks = bin(int.from_bytes(self._bits(self.log), "little")).count("1")
            if blocks * meta.CBT_BLOCK <= BRIEF:
                if not self.move.load()["complete"]:
                    self.move.update(complete=True, progress=1.0)
                    log.info("%s: the copy is complete", self.move.vdi)
                return None, False
            old = self.log
            self._next_log()
        return old, False

    def copy(self, device, remote, parts, blank):
        """Leaves out zeros if the other disk is blank."""
        buf, zeros = mmap.mmap(-1, 2 * MIB), bytes(2 * MIB)
        view, started, count = memoryview(buf), time.time(), 0
        for number, (offset, length) in enumerate(parts):
            length = min(length, self.size - offset)
            os.lseek(device, offset, os.SEEK_SET)
            if os.readv(device, [view[:length]]) != length:
                raise host.HostError("short read at %d" % offset)
            if not blank or buf[:length] != zeros[:length]:
                remote.write(offset, view[:length])
                count += length
            if blank and number % 1024 == 0:
                self.move.update(progress=0.99 * offset / self.size)
        remote.settle()
        log.info("%s: copied %d MiB in %.1f s", self.move.vdi, count // MIB,
                 time.time() - started)


class Receiver:
    def __init__(self, move, disk):
        self.move = move
        self.disk = disk
        self.device = os.open(disk.state()["device"], os.O_RDWR | os.O_DIRECT)
        self.size = os.lseek(self.device, 0, os.SEEK_END)
        self.cond = threading.Condition()
        self.busy = 0  # writes of the VM under way
        self.switching = False
        # Sectors that the VM has written, by MiB: an integer with a bit for each
        self.written = {}
        self.full = (1 << MIB // SECTOR) - 1
        self.failed = threading.Event()
        self.connected = threading.Event()  # the VM's tapdisk is, now

    def _vm_opens(self, name):
        self.connected.set()
        self.move.update(closed=False)

    def _vm_closes(self):
        self.connected.clear()
        self.move.update(closed=True)

    def _fail(self):
        self.move.update(failed=True)
        self.failed.set()

    def _pieces(self, offset, length):
        """(MiB, first sector in it, sectors) for a part of the disk"""
        while length:
            part = min(length, MIB - offset % MIB)
            yield offset // MIB, offset % MIB // SECTOR, part // SECTOR
            offset, length = offset + part, length - part

    def write_vm(self, offset, data):
        with self.cond:
            self.cond.wait_for(lambda: not self.switching)
            for n, first, count in self._pieces(offset, len(data)):
                bits = self.written.get(n, 0) | ((1 << count) - 1) << first
                self.written[n] = self.full if bits == self.full else bits
            self.busy += 1
        try:
            self._write(self.device, offset, data)
        finally:
            with self.cond:
                self.busy -= 1
                self.cond.notify_all()

    def write_base(self, offset, data):
        """Holding the lock, so that the VM's writes are either marked or come later."""
        with self.cond:
            for start, length in self._parts(offset, len(data), False):
                self._write(self.device, start, data[start - offset:][:length])

    def _parts(self, offset, length, written):
        """The parts that the VM has written, or those it has not"""
        for n, first, count in self._pieces(offset, length):
            bits = self.written.get(n, 0)
            if bits in (0, self.full):  # much faster
                if bool(bits) == written:
                    yield n * MIB + first * SECTOR, count * SECTOR
                continue
            start = first
            for sector in range(first, first + count + 1):
                wanted = sector < first + count and bool(bits >> sector & 1) == written
                if not wanted:
                    if start < sector:
                        yield n * MIB + start * SECTOR, (sector - start) * SECTOR
                    start = sector + 1

    def _write(self, device, offset, data):
        try:
            if os.pwrite(device, data, offset) != len(data):
                raise host.HostError("short write")
        except Exception:
            self._fail()
            raise

    def use_base(self, vdi):
        """From now on, everything goes to that disk."""
        from msavol.disk import Disk  # which needs this module
        with self.cond:
            if self.move.load()["base"] == vdi:
                return
            if self.move.load()["base"]:
                raise host.HostError("two bases: %s" % vdi)
            self.switching = True
            try:
                self.cond.wait_for(lambda: not self.busy)
                # Xapi has made tapdisk connect before it copies. After a failed move, that
                # may have gone to the earlier disk. At the end the VM would be lost.
                if not self.connected.wait(RECONNECT):
                    raise host.HostError("the VM's writes do not arrive")
                base = Disk(self.disk.store, vdi)
                self.move.update(base=vdi)  # first, as it is what ends the next step
                base.attach("move-" + self.move.vdi)
                device = os.open(base.state()["device"], os.O_RDWR | os.O_DIRECT)
                if os.lseek(device, 0, os.SEEK_END) != self.size:
                    raise host.HostError("%s has another size" % vdi)
                buf = memoryview(mmap.mmap(-1, MIB))
                for n in self.written:
                    for start, length in self._parts(n * MIB, MIB, True):
                        os.lseek(self.device, start, os.SEEK_SET)
                        if os.readv(self.device, [buf[:length]]) != length:
                            raise host.HostError("short read")
                        self._write(device, start, buf[:length])
                self.device = device
            except Exception:
                self._fail()
                raise
            finally:
                self.switching = False
                self.cond.notify_all()

    def run(self):
        sockets = []
        for kind in (".fd", ".nbd"):
            sock = socket.socket(socket.AF_UNIX)
            sock.bind(self.move.socket + kind)
            sock.listen(8)
            sockets.append(sock)
        self.move.update(ready=True)
        threading.Thread(target=self._accept, daemon=True, args=(
            sockets[0], self._passed, self._vm_opens, self.write_vm,
            self._vm_closes, True)).start()
        threading.Thread(target=self._accept, daemon=True, args=(
            sockets[1], lambda conn: conn, self.use_base, self.write_base,
            lambda: None, False)).start()
        # Xapi closes the disks of a failed move, but tries that only once, which fails if
        # it is just being restarted here. This process outlives that.
        self.failed.wait()
        self.disk.background("give_up", self.move.vdi)

    def _accept(self, sock, *args):
        while True:
            threading.Thread(target=self._connection, daemon=True,
                             args=(sock.accept()[0],) + args).start()

    def _connection(self, conn, unwrap, opened, write, closed, vital):
        try:
            with unwrap(conn) as sock:
                serve(sock, self.size, opened, write, closed)
        except Exception as e:
            log.info("%s: a connection ended: %s", self.move.vdi, e)
            if vital:  # the VM's tapdisk just goes on without it
                self._fail()

    @staticmethod
    def _passed(conn):
        """XAPI connects to pass on a connection that it has with the other host."""
        fds = array.array("i")
        with conn:
            _, extra, _, _ = conn.recvmsg(4096, socket.CMSG_SPACE(fds.itemsize))
        for level, kind, data in extra:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                fds.frombytes(data[:fds.itemsize])
                return socket.socket(fileno=fds[0])
        raise host.HostError("no connection was passed")


def main():
    from msavol.disk import Disk  # which needs this module
    from msavol.volumes import Store
    kind, sr, vdi, *args = sys.argv[1:]
    move, disk = Move(sr, vdi), Disk(Store(sr), vdi)
    move.update(pid=os.getpid())
    try:
        if kind == "send":
            Sender(move, disk).run(*args)
        else:
            Receiver(move, disk).run()
    except Exception as e:
        log.error("%s cannot be moved: %s", vdi, e, exc_info=True)
        move.update(failed=True)
        if kind == "send":
            with host.lock("move-step-" + vdi):  # so that stop() waits for this
                disk.end_move()


if __name__ == "__main__":
    import xapi.storage.log  # noqa: F401  (sends logging to SMlog)
    from msavol import move
    move.main()
