"""This host's side: SCSI paths, multipath, device-mapper and tapdisk."""
import contextlib
import fcntl
import glob
import json
import logging
import mmap
import os
import random
import re
import signal
import subprocess
import time

log = logging.getLogger("msavol")

RUN = "/var/run/msavol"
STATISTICS = "/dev/sm/phy"
KEPT = "/etc/msavol"  # passwords, and where SRs are: volumes._password(), SRs._kept()
LUNS = range(64, 255)  # clear of hand-made mappings; some HBAs stop at 255
OWN_LUNS = 30  # the last ones, for what is mapped to one host only
SCSI_ID = "/usr/lib/udev/scsi_id"


class HostError(Exception):
    pass


def sr_dir(sr):
    """Where this host keeps what it has open."""
    return "%s/%s" % (RUN, sr)


def opened_as(sr, domain):
    """The disks that this host has open as that domain."""
    run = sr_dir(sr) + "/"
    return [name[:-5] for name in os.listdir(run) if name.endswith(".json") and
            domain in (load_json(run + name) or {}).get("domains", [])]


def run(*cmd, meanwhile=None):
    """meanwhile is called every 0.1 s until the command is done. That one must print little:
    nothing reads it before, as Python 3.6 can fail if it calls communicate() twice."""
    p = subprocess.Popen([str(c) for c in cmd], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         universal_newlines=True)
    while meanwhile:
        try:
            p.wait(timeout=0.1)
            break
        except subprocess.TimeoutExpired:
            meanwhile()
    out, err = p.communicate()
    log.debug("%s -> %d", " ".join(str(c) for c in cmd), p.returncode)
    if p.returncode:
        raise HostError("%s: %s" % (cmd[0], (err or out).strip()))
    return out.strip()


def retry(fn, times=5, delay=1):
    for left in range(times - 1, -1, -1):
        try:
            return fn()
        except (HostError, OSError):
            if not left:
                raise
            time.sleep(delay)


@contextlib.contextmanager
def lock(name):
    os.makedirs(RUN + "/locks", mode=0o700, exist_ok=True)
    with open("%s/locks/%s" % (RUN, name), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield f


def locked(name):
    """Whether a process on this host holds that lock."""
    with open("%s/locks/%s" % (RUN, name), "a") as f:
        try:  # shared, as several may ask at once
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def save_json(path, data):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(path + ".tmp", path)


def load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _read(path):
    with open(path) as f:
        return f.read().strip()


def _write(path, text):
    with open(path, "w") as f:
        f.write(text)


# -- SCSI ------------------------------------------------------------------

def scsi_hosts():
    return sorted(os.path.basename(p) for p in
                  glob.glob("/sys/class/fc_host/host*")
                  + glob.glob("/sys/class/iscsi_host/host*"))


def initiators():
    ids = [_read(p)[2:] for p in glob.glob("/sys/class/fc_host/host*/port_name")]
    if glob.glob("/sys/class/iscsi_host/host*"):
        ids += re.findall(r"^InitiatorName=(\S+)",
                          _read("/etc/iscsi/initiatorname.iscsi"), re.M)
    return ids


def _disks():
    """[(LUN, sdX)] behind the SAN-facing SCSI hosts."""
    hosts, found = scsi_hosts(), []
    for path in glob.glob("/sys/block/sd*"):
        with contextlib.suppress(OSError):  # it may be going away
            hctl = os.path.basename(os.readlink(path + "/device")).split(":")
            if "host" + hctl[0] in hosts:
                found.append((int(hctl[3]), os.path.basename(path)))
    return found


def _identity(disk):
    """Asks the device itself: sysfs would repeat what was true when scanned."""
    try:
        return run(SCSI_ID, "-g", "-u", "-d", "/dev/" + disk)
    except HostError:
        return None


def _scanned_identity(disk):
    try:
        return _read("/sys/block/%s/device/wwid" % disk).replace("naa.", "3")
    except OSError:
        return None


def _drop(disk):
    log.info("removing SCSI device %s", disk)
    with contextlib.suppress(OSError):
        _write("/sys/block/%s/device/delete" % disk, "1")


def _scan(lun):
    for h in scsi_hosts():
        _write("/sys/class/scsi_host/%s/scan" % h, "- - %d" % lun)


def _multipathed():
    return subprocess.call(["/sbin/pidof", "-s", "multipathd"],
                           stdout=subprocess.DEVNULL) == 0


def _wait_for_disk(scsi_id, lun, patience=180):  # a busy host can be slow to find it
    mapper = "/dev/mapper/" + scsi_id
    deadline = time.time() + patience
    while time.time() < deadline:
        _scan(lun)
        for _ in range(10):
            ours = []
            # Other arrays may use the same LUN, so leave their disks alone.
            for disk in [d for n, d in _disks() if n == lun]:
                if _identity(disk) != scsi_id:
                    continue
                if _scanned_identity(disk) in (scsi_id, None):
                    ours.append(disk)
                else:  # the kernel still takes it for this LUN's previous volume
                    _drop(disk)
            if ours and not _multipathed():
                if os.path.exists("/dev/" + ours[0]):
                    return "/dev/" + ours[0]
            elif ours:
                if os.path.exists(mapper):
                    return mapper
                with contextlib.suppress(HostError):
                    run("/usr/sbin/multipath", "-a", "/dev/" + ours[0])
                    run("/usr/sbin/multipath", "-r", scsi_id)
            time.sleep(0.5)
    raise HostError("%s did not appear at LUN %d%s" % (scsi_id, lun, "".join(
        ": this host's software RAID %s uses it" % md for md in raids([scsi_id[1:]]))))


def find(wwn, lun, *patience):
    """Returns the device of a volume that is mapped to this host already."""
    with lock("lun"):
        return _wait_for_disk("3" + wwn, lun, *patience)


def forget(*wwns):
    """Removes every local trace of volumes, but not their mapping."""
    with lock("lun"):
        _forget(*("3" + wwn for wwn in wwns))


def lun_of(wwn):
    return next(n for n, disk in _disks() if _scanned_identity(disk) == "3" + wwn)


def present():
    """The WWNs of all volumes that this host has found, also by itself when it booted."""
    return {(_scanned_identity(disk) or "")[1:] for _, disk in _disks()}


def raids(wwns):
    """The software RAIDs that this host itself runs on any of these volumes."""
    found, wwns = set(), list(filter(None, wwns))  # an unfinished volume has none yet
    for path in glob.glob("/sys/block/md*/slaves/*"):  # of a disk, partition or multipath
        for name in ("/device/wwid", "/../device/wwid", "/dm/uuid"):
            with contextlib.suppress(OSError):
                if any(wwn in _read(path + name) for wwn in wwns):
                    found.add(path.split("/")[-3])
    return sorted(found)


def connect(array, name, wwn):
    """Maps a volume to this host only and returns its block device."""
    # Without the lock, as others would wait here too if the array is away.
    mine = array.known_initiators(initiators())
    if not mine:
        raise HostError("the array does not know any initiator of this host")
    with lock("lun"):
        maps = array.visible(mine)
        current = maps.get(name, {})
        # Reuse a mapping only if it covers every path at the same LUN.
        if len(set(current.values())) == 1 and not set(current) < set(mine):
            lun = set(current.values()).pop()
        else:
            if current:
                _forget("3" + wwn)
                _unmap(array, name, current, mine)
            used = {n for m in maps.values() for n in m.values()}
            free = [n for n in LUNS if n not in used]
            if not free:
                raise HostError("no free LUN left on this host")
            lun = random.choice(free[-OWN_LUNS:])  # avoids reusing one just released
            array.map(name, lun, mine)
        return _wait_for_disk("3" + wwn, lun)


def _unmap(array, name, current, mine):
    """The array lists a mapping to all of a host's initiators as one mapping to
    the host, and one to all hosts as one to their group. Unmapping the initiators
    again is what is known to work for that."""
    summed_up = any(w.endswith(".*") for w in current)
    array.unmap(name, mine if summed_up else list(current))


def _forget(*scsi_ids):
    """Removes every local device of these volumes."""
    for scsi_id in scsi_ids:
        mapper = "/dev/mapper/" + scsi_id
        if os.path.exists(mapper):
            with contextlib.suppress(HostError):  # all paths may be down
                run("/usr/sbin/blockdev", "--flushbufs", mapper)
            retry(lambda: run("/usr/sbin/multipath", "-f", scsi_id))
            with contextlib.suppress(HostError):
                run("/usr/sbin/multipath", "-w", scsi_id)
    for _, disk in _disks():
        if _scanned_identity(disk) in scsi_ids or _identity(disk) in scsi_ids:
            with contextlib.suppress(HostError):  # the path may be down
                run("/usr/sbin/blockdev", "--flushbufs", "/dev/" + disk)
            _drop(disk)


def has_device(wwn):
    """Whether this host still knows a volume. Does not ask the device itself."""
    return os.path.exists("/dev/mapper/3" + wwn) or any(
        _scanned_identity(disk) == "3" + wwn for _, disk in _disks())


def disconnect(array, name, wwn):
    """Removes every local trace of a volume, then its mapping."""
    with lock("lun"):
        _forget("3" + wwn)
    # Without the lock, see connect().
    mine = array.known_initiators(initiators())
    with lock("lun"):
        current = array.visible(mine).get(name)
        if current:
            _unmap(array, name, current, mine)


def mapped(array):
    """Names of all volumes mapped to this host, any owner."""
    return array.visible(array.known_initiators(initiators()))


# -- device-mapper (exposes one change log inside the metadata volume) ------

def dm_path(name):
    return "/dev/mapper/" + name


def dm_create(name, device, offset, length):
    if not os.path.exists(dm_path(name)):
        run("/usr/sbin/dmsetup", "create", name, "--table",
            "0 %d linear %s %d" % (length // 512, device, offset // 512))


MAP_LOCKED = 0x2000  # not in Python 3.6


def dm_hold(name):
    """Keeps in memory what the kernel has of a change log, until the result is closed.
    It would forget what it could not write when tapdisk closes the log."""
    with open(dm_path(name), "rb") as f:
        return mmap.mmap(f.fileno(), f.seek(0, os.SEEK_END), prot=mmap.PROT_READ,
                         flags=mmap.MAP_SHARED | MAP_LOCKED)


def dm_flush(name):
    """Raises if the disk lacks anything that is set in memory. Tapdisk or dm_hold() must
    have the log. If a write fails, the kernel says so only once, maybe to tapdisk, which
    ignores it. From then on it takes the data for written."""
    with open(dm_path(name), "rb") as f:
        memory = f.read()
    disk = mmap.mmap(-1, len(memory))
    fd = os.open(dm_path(name), os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    fd = os.open(dm_path(name), os.O_RDONLY | os.O_DIRECT)
    try:
        if os.readv(fd, [disk]) != len(memory):
            raise HostError("short read from %s" % name)
    finally:
        os.close(fd)
    if int.from_bytes(memory, "little") & ~int.from_bytes(disk, "little"):
        raise HostError("%s was not written completely" % name)


def dm_remove(name):
    if os.path.exists(dm_path(name)):
        with contextlib.suppress(HostError):  # the storage may be away
            run("/usr/sbin/blockdev", "--flushbufs", dm_path(name))
        retry(lambda: run("/usr/sbin/dmsetup", "remove", name))


# -- tapdisk ---------------------------------------------------------------

TAP_CTL = "/usr/sbin/tap-ctl"
TAPDEV = "/dev/xen/blktap-2/tapdev"  # not on XCP-ng 9
CGROUPS = "/sys/fs/cgroup/"


def leave_service_cgroup(pid):
    """A process starts inside xapi-storage-script's cgroup, and systemd would
    kill it, for a tapdisk with the VM's disk, when that service restarts."""
    with contextlib.suppress(OSError):
        subprocess.call(["/usr/bin/cgclassify", str(pid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # The last one is for XCP-ng 9, with cgroup v2. Its own tapdisks are there, too.
    for group in ("systemd/control.slice/forkexecd.service/", "systemd/", ""):
        path = CGROUPS + group + "cgroup.procs"
        try:
            if os.path.exists(path):
                _write(path, str(pid))
                return
        except OSError as e:
            log.debug("%s: %s", path, e)
    log.warning("process %s would not survive a xapi-storage-script restart", pid)


def tap_create():
    pid = int(run(TAP_CTL, "spawn"))
    try:
        leave_service_cgroup(pid)
        minor = int(re.search(r"\d+$", run(TAP_CTL, "allocate")).group())
        try:
            run(TAP_CTL, "attach", "-p", pid, "-m", minor)
        except HostError:
            run(TAP_CTL, "free", "-m", minor)
            raise
    except Exception:
        os.kill(pid, signal.SIGTERM)
        raise
    return pid, minor


def tap_open(pid, minor, device, read_only, log_path):
    cmd = [TAP_CTL, "open", "-p", pid, "-m", minor, "-a", "aio:" + device]
    if read_only:
        cmd.append("-R")
    if log_path:
        cmd += ["-C", log_path]
    run(*cmd)


def show_disk(sr, uuid, device):
    """For XAPI's graphs of disks and SRs. It finds the disk of a tapdisk by the device it
    has open, through links as sm makes them, and the disk's VM by the "extra" in the reply
    of Disk.attach(). device is None when the disk is closed."""
    # shortcut: without multipathing the device is /dev/sdX, and a disk that gets the letter
    # of an earlier one has no graphs for a while; give tapdisk a path by WWN if that matters
    link = "%s/%s/%s" % (STATISTICS, sr, uuid)
    with contextlib.suppress(OSError):  # never as important as the disk
        os.makedirs(os.path.dirname(link), exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(link)
        if device:
            os.symlink(device, link)


def tap_alive(pid):
    if os.path.exists("/proc/%d" % pid):
        return True
    log.error("tapdisk %d has died", pid)
    return False


def tap_stop(command, pid, minor, **options):
    """For close and pause, which wait for the requests under way."""
    run(TAP_CTL, command, "-p", pid, "-m", minor, **options)


def tap_free(pid, minor):
    if os.path.exists("/proc/%d" % pid):
        run(TAP_CTL, "detach", "-p", pid, "-m", minor)
    run(TAP_CTL, "free", "-m", minor)


def tap_unpause(pid, minor, log_path):
    """Without a log path tapdisk stops logging, so always pass the current one."""
    cmd = [TAP_CTL, "unpause", "-p", pid, "-m", minor]
    if log_path:
        cmd += ["-c", log_path]
    run(*cmd)
