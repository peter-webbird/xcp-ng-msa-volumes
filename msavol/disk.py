"""Attaching disks on this host, and switching their change logs.

State lives in /var/run/msavol/<sr>/<vdi>.json, so it survives a toolstack
restart and disappears with a reboot, just like the devices it describes.
"""
import contextlib
import glob
import logging
import os
import subprocess
import sys
import time
import uuid

from msavol import cluster, host, workarounds
from msavol.array import ArrayError
from msavol.meta import Meta, MetaError
from msavol.move import Move, receiver
from msavol.store import Store

log = logging.getLogger("msavol")

RESUME_AFTER = 10  # seconds until a guest resumes if a log switch was killed
UNMAP_AFTER = 30  # seconds until the array is asked again to unmap a disk
USE_PATIENCE = 180  # seconds for the master's XAPI to be back, for a VM that is migrated
USE_AGAIN = 30  # seconds until it is asked again to record who uses a disk
COLLECT_AFTER = 60  # seconds; by then a moved VM should run again, with all its disks


class Disk:
    def __init__(self, store, vdi):
        self.store = store
        self.meta = store.meta
        self.vdi = vdi
        self.path = "%s/%s.json" % (host.sr_dir(store.sr), vdi)
        self.move = Move(store.sr, vdi)

    def sibling(self, vdi):
        return Disk(self.store, vdi)

    def _record(self):
        return self.store.record(self.meta.load(), self.vdi)

    def state(self):
        st = host.load_json(self.path)
        if st is None:
            raise host.HostError("%s is not attached" % self.vdi)
        return st

    def _live_log(self):
        rec = self.meta.load()["vdis"].get(self.vdi)
        return rec and rec["log"]

    def _log_name(self, item):
        return "msavol-%s-%x" % (self.vdi, item["off"])

    def _log_path(self, item):
        return host.dm_path(self._log_name(item)) if item else None

    def _map_log(self, item):
        host.dm_create(self._log_name(item), self.meta.device, item["off"],
                       Meta.log_length(item["size"]))

    def _hold_log(self, item):
        """To be called before tapdisk closes a log. None if there is none."""
        return workarounds.hold_log(self._log_name(item)) if item else None

    def _close_log(self, item, held, closed=True):
        """Unless all of it is on disk, it stays marked as open: everything changed.
        closed is False if tapdisk had died."""
        complete = workarounds.log_written(self._log_name(item), held) and closed
        host.dm_remove(self._log_name(item))
        if complete:
            with contextlib.suppress(OSError):
                self.meta.set_clean(item, True)

    # -- datapath ----------------------------------------------------------

    def attach(self, domain):
        with host.lock(self.vdi):
            st = host.load_json(self.path)
            if st is None:
                rec = self._record()
                if rec["copy"]:
                    cluster.on_master("Volumes", "end_copy", self.store.sr,
                                   [self.vdi, rec["copy"], False])
                    rec = self._record()
                if rec["nodata"]:
                    raise host.HostError("this snapshot's data was destroyed")
                with host.lock(rec["vol"]):  # see Store.let_go()
                    device = workarounds.connect(self, rec)
                    try:
                        pid, minor = host.tap_create()
                    except Exception:
                        self.store.disconnect(rec["vol"], rec["wwn"])
                        raise
                    st = {"vol": rec["vol"], "wwn": rec["wwn"], "device": device,
                          "pid": pid, "minor": minor, "domains": [], "active": [],
                          "log": None, "paused": False, "move_log": None,
                          "info": self.store.describe(self.vdi, rec)}
                    host.save_json(self.path, st)
                    # Not the copy in a move: the moved disk gets its volume later, and
                    # xcp-rrdd-iostat keeps the first name that it finds for a device.
                    if not domain.startswith("CP"):
                        host.show_disk(self.store.sr, st["info"]["uuid"], device)
            if domain not in st["domains"]:
                st["domains"].append(domain)
            host.save_json(self.path, st)
        nbd = "nbd:unix:%s:exportname=%s" % (
            receiver(self.store.sr, domain) or
            "/run/blktap-control/nbd%d.%d" % (st["pid"], st["minor"]), self.vdi)
        tapdev = host.TAPDEV + str(st["minor"])
        found = os.path.exists(tapdev)  # not on XCP-ng 9
        return [  # in this order, as xapi's static-vdis takes the first it can use
            ["XenDisk", {"backend_type": "vbd3", "params": tapdev if found else nbd,
                         "extra": {"vdi-uuid": st["info"]["uuid"]}}],  # see show_disk()
            *([["BlockDevice", {"path": tapdev}]] if found else []),
            ["Nbd", {"uri": nbd}],
        ]

    def activate(self, domain, read_only=False):
        with host.lock(self.vdi):
            st, rec = self.state(), self._record()
            if rec["incoming"]:  # xapi goes on even if Volume.compose failed
                raise host.HostError("this disk was not moved here completely")
            writes = rec["rw"] and not read_only
            if writes and st["active"] and st.get("read_only"):
                raise host.HostError("%s is open here, but only to be read" % self.vdi)
            if not st["active"]:
                self.move.reopened()
                st["read_only"] = not writes
                st["use"] = self._use() if writes and not rec["sharable"] else None
                item = rec["log"] if writes else None
                while item:
                    # Claim the log, then look again: the master does the same
                    # in reverse, so one of the two always notices the other.
                    clean = self.meta.claim(item)
                    live = self._live_log()
                    if live == item:
                        self._map_log(item)
                        break
                    self.meta.set_clean(item, clean)
                    item = live
                try:
                    host.tap_open(st["pid"], st["minor"], st["device"],
                                  not writes, self._log_path(item))
                except host.HostError:
                    if item:
                        self._close_log(item, self._hold_log(item))
                    self._used(st)
                    raise
                st["log"] = item
            if domain not in st["active"]:
                st["active"].append(domain)
            host.save_json(self.path, st)

    def _use(self):
        """Fails if another host may write to the disk. Returns the id of this use."""
        me, use = cluster.this_host(), str(uuid.uuid4())
        deadline = time.time() + USE_PATIENCE
        while True:
            used = self.store.uses.load()["used"].get(self.vdi)
            other = used and used["host"] != me
            try:
                problem = cluster.in_time(60 if other or not used else 10,
                                          cluster.on_master, "Volumes", "use",
                                          self.store.sr, [self.vdi, me, use])
            except Exception as e:  # XAPI is away, but a running VM may still reboot
                log.warning("%s: this host's use is not on record yet: %s", self.vdi, e)
                if not other:
                    self.background("use", self.vdi, me, use)
                    return use
                # A VM that is migrated here has stopped on the other host already.
                problem = "the pool master does not say whether host %s still uses the " \
                    "disk %s. If that host is off for sure: xe host-declare-dead " \
                    "uuid=%s (%s)" % (used["host"], self.vdi, used["host"], e)
                if time.time() < deadline:
                    time.sleep(5)
                    continue
            if problem:
                raise host.HostError(problem)
            return use

    def _used(self, st):
        """Not worth waiting for: whoever wants the disk next asks this host."""
        if st.get("use"):
            self.background("used", self.vdi, st["use"])
        st["use"] = None

    def in_use(self):
        """Not by a copy that XAPI has left open: nobody writes to that any more, and
        activate() knows whether it is complete."""
        with host.lock(self.vdi):  # it may be about to open the disk
            st = host.load_json(self.path)
        return any(not d.startswith(("MIR", "CP", "move-")) for d in st and st["active"] or ())

    def reachable(self):
        """Fails if this host could not open the disk for a VM that comes here next."""
        rec = self._record()
        if not self.store.shared(rec["vol"]):
            self.store.array.pool_space()
            return
        with host.lock(rec["vol"]):
            if not self.store.opened(rec["vol"]):
                self.store.connect(rec)
                self.store.disconnect(rec["vol"], rec["wwn"])

    def deactivate(self, domain):
        st = host.load_json(self.path)
        # Before taking the disk's lock, as the process that moves it needs that.
        moving = st and st["active"] == [domain] and self.move.closing()
        with host.lock(self.vdi):
            st = host.load_json(self.path)
            if not st or self._deactivate(st, domain, moving):
                return
        if workarounds.still_moving(self):
            self.detach(domain)  # xapi does not call this after an error
            raise host.HostError("%s could not be moved: the other SR lacks the last "
                                 "changes" % self.vdi)
        self.move.forget()

    def _deactivate(self, st, domain, moving=False):
        """Returns False if the disk was being moved and the other SR lacks something."""
        if domain not in st["active"]:
            return True
        moved = True
        if len(st["active"]) == 1:
            if st["paused"]:
                with contextlib.suppress(host.HostError):  # it may have died
                    self._switch(st)
            item = st["log"]
            held = self._hold_log(item)
            closed = host.tap_alive(st["pid"])  # else its last writes are unknown
            if closed:
                workarounds.tap_stop("close", st["pid"], st["minor"])
            if item:
                st["log"] = None
                host.save_json(self.path, st)  # first, as only this process can check it
                self._close_log(item, held, closed)
            if moving:
                moved = self.move.finish()
            st["move_log"] = None
        st["active"].remove(domain)
        host.save_json(self.path, st)
        if not st["active"]:
            self._used(st)
        return moved

    def detach(self, domain):
        """Fails if this ends the move of a disk whose VM is off, and the new disk lacks
        something: XAPI would delete the old one next, and does not check that."""
        st, move = host.load_json(self.path), self.move.load()  # in this order
        self._detach(domain)
        # In a live move, XAPI does this while the VM still writes. To give up a move, it
        # may do it twice.
        if domain.startswith("u0_mirror_") and st and domain in st["domains"] and \
                move and move["complete"] and \
                all(d.startswith("u0_") for d in st["active"]):
            try:
                if move["failed"] or not move["finished"]:
                    raise host.HostError("%s was opened during its move" % self.vdi)
                workarounds.close_moved(self, domain)  # calls deactivate()
            except Exception as e:  # xapi may report something else
                log.error("the move of %s is given up: %s", self.vdi, e)
                raise

    def _detach(self, domain):
        with host.lock(self.vdi):
            st = host.load_json(self.path)
            if st is None:
                return
            self._deactivate(st, domain)
            if domain in st["domains"]:
                st["domains"].remove(domain)
                host.save_json(self.path, st)
            left = st["domains"]
        self._forget_move(bool(left))
        with host.lock(self.vdi):
            st = host.load_json(self.path)
            if st is None or st["domains"]:
                return
            for path in glob.glob(host.dm_path("msavol-%s-*" % self.vdi)):
                host.dm_remove(os.path.basename(path))  # if that failed before
            host.tap_free(st["pid"], st["minor"])
            host.show_disk(self.store.sr, st["info"]["uuid"], None)
            os.unlink(self.path)
            try:
                self.meta.load()  # fails at once if the storage is away
                if not self.store.shared(st["vol"]) and \
                        host.locked("unmap-" + self.store.sr):
                    raise ArrayError("already waiting for the array")
                self.store.array.patience = 5  # the VM's shutdown waits for this
                self.store.disconnect(st["vol"], st["wwn"])
            except (OSError, MetaError, ArrayError, host.HostError) as e:
                log.warning("left %s mapped for now: %s", st["vol"], e)
                self.background("unmap", st["vol"], st["wwn"])

    # -- moving to and from other SRs, see move.py ---------------------------

    def start_move(self, remote):
        self._stop_sending()  # xapi may have given up an earlier one, see still_moving()
        if self._record()["sharable"]:  # only this host's writes would be noticed
            raise host.HostError("a shared disk cannot be moved while it is in use")
        return self.move.start("send", remote, tasks=workarounds.tasks_of_move(self.vdi))

    def _stop_sending(self):
        self.move.stop()
        self.end_move()

    def log_move(self, path):
        """Tapdisk now logs changes there."""
        with host.lock(self.vdi):
            st = self.state()
            if not st["active"] or st["log"]:
                raise host.HostError("the disk is not open, or its changes are tracked")
            self._reopen(st, path, move_log=path)

    def end_move(self):
        with host.lock(self.vdi):
            st = host.load_json(self.path)
            if st and st["move_log"]:
                self._reopen(st, None, move_log=None)
                self._switch(st)  # change tracking may have been enabled meanwhile

    def _forget_move(self, in_use):
        """When the disk is detached. Xapi attaches it once more to move it to another
        SR, until the copies of all disks of the VM are complete. If this one is not,
        xapi has given up."""
        st = self.move.load()
        if not st or in_use and (st["kind"] == "receive" or st["complete"]):
            return
        if st["kind"] == "receive":
            base, complete = self.move.received()
            if base:
                base = self.sibling(base)
                if complete:
                    cluster.on_master("Volumes", "received", self.store.sr,
                                   [self.vdi, base.vdi])
                    base.detach("move-" + self.vdi)
                else:
                    workarounds.close_incomplete_base(base, "move-" + self.vdi)
        else:
            self._stop_sending()
        self.move.forget()
        if st["kind"] == "send" and st["complete"]:
            host.save_json(self.move.path, st)  # for reopened(), if the VM reboots

    def import_activate(self, domain):
        """Volume.compose will be called for this disk. Until then it is incomplete."""
        self.state()
        workarounds.close_earlier_tries(self, domain)
        cluster.on_master("Volumes", "receive", self.store.sr, [self.vdi])
        return self.move.listen()

    # -- called by the pool master through the XAPI plugin -------------------

    def switch(self):
        """Moves a running disk to the log the metadata names. Every write is in
        one log or the other. Returns True if the disk is in use here."""
        st, move = host.load_json(self.path), self.move.load()
        if st and not st["paused"] and move and move["kind"] == "send" and \
                move["complete"] and not workarounds.still_moving(self):
            self._stop_sending()
        with host.lock(self.vdi):
            st = host.load_json(self.path)
            if not st or not st["active"] or st.get("read_only"):
                return False
            self._switch(st)
            return True

    def _switch(self, st):
        if not os.path.exists("/proc/%d" % st["pid"]):
            raise host.HostError("tapdisk %d has died" % st["pid"])
        if st["move_log"]:
            if not st["paused"]:
                raise host.HostError("%s is being moved" % self.vdi)
            self._reopen(st, st["move_log"])
            return
        old, live = st["log"], self._live_log()
        if live == old and not st["paused"]:
            return
        if live and live != old:  # first, as a failure here must not stop the guest
            self.meta.claim(live)
            self._map_log(live)
        held = self._hold_log(old)
        self._reopen(st, self._log_path(live), log=live)
        if old and live != old:
            self._close_log(old, held)

    def _reopen(self, st, log_path, **changes):
        """Makes tapdisk use another log. The guest is paused for a moment."""
        if not st["paused"]:
            st["paused"] = True
            host.save_json(self.path, st)
            self.background("resume", self.vdi)
        workarounds.tap_stop("pause", st["pid"], st["minor"])  # harmless if it already is
        host.tap_unpause(st["pid"], st["minor"], log_path)
        st.update(changes, paused=False)
        host.save_json(self.path, st)

    def background(self, task, *args):
        p = subprocess.Popen(
            [sys.executable, "-m", "msavol.disk", task, self.store.sr] + list(args),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
        host.leave_service_cgroup(p.pid)  # to survive a toolstack restart

    def attached(self):
        """Waits for an attach that is under way."""
        with host.lock(self.vdi):
            return os.path.exists(self.path)

    def flush_log(self, item):
        """True if this host has the log open and it is now current on disk."""
        with host.lock(self.vdi):
            st = host.load_json(self.path)
            if not st or st["log"] != item:
                return False
            host.dm_flush(self._log_name(item))
            # If tapdisk has died, what it left in memory may be gone.
            with open("/proc/%d/maps" % st["pid"]) as f:
                return os.path.realpath(self._log_path(item)) in f.read().split()


def _watchdog(sr, vdi):
    """Resumes a guest if the process that paused it was killed."""
    time.sleep(RESUME_AFTER)
    while True:
        st = host.load_json("%s/%s.json" % (host.sr_dir(sr), vdi))
        if not st or not st["paused"]:
            return
        log.warning("%s: nobody resumed this disk, doing it now", vdi)
        try:
            Disk(Store(sr), vdi).switch()
            return
        except Exception as e:
            log.error("%s: resuming failed: %s", vdi, e)
        time.sleep(10)


def _unmap(sr, vol, wwn):
    """Removes the devices and the mapping of a detached volume, once the array answers.
    Ends if the SR is detached: attaching it again does the same."""
    while True:
        store = Store(sr)
        try:
            if not store.shared(vol):
                with host.lock("unmap-" + sr):  # so that others need not try as well
                    store.array.pool_space()  # can take minutes
            store.disconnect_unused(vol, wwn)
            return
        except (OSError, ArrayError, host.HostError) as e:
            log.warning("%s is still mapped: %s", vol, e)
        time.sleep(UNMAP_AFTER)


def _use(sr, vdi, me, use):
    """Puts it on record later, as long as it lasts."""
    path = Disk(Store(sr), vdi).path
    while True:
        time.sleep(USE_AGAIN)
        with host.lock(vdi):  # which it had while this began
            st = host.load_json(path)
        if not st or st.get("use") != use:
            return
        with contextlib.suppress(Exception):
            problem = cluster.on_master("Volumes", "use", sr, [vdi, me, use])
            if problem:
                log.error("%s may be open on two hosts: %s", vdi, problem)
            return


def _used(sr, vdi, use):
    cluster.on_master("Volumes", "used", sr, [vdi, use])


def _collect(sr):
    """If this fails, the next change to the SR's disks does it."""
    time.sleep(COLLECT_AFTER)
    cluster.on_master("Volumes", "collect", sr, [])


def _give_up(sr, vdi):
    log.warning("%s: the move to here has failed, closing it", vdi)
    try:
        workarounds.give_up(Disk(Store(sr), vdi))
    except Exception as e:
        log.error("%s could not be closed: %s", vdi, e, exc_info=True)


if __name__ == "__main__":
    import xapi.storage.log  # noqa: F401  (sends logging to SMlog)
    from msavol import disk
    {"resume": disk._watchdog, "unmap": disk._unmap, "use": disk._use,
     "used": disk._used, "give_up": disk._give_up,
     "collect": disk._collect}[sys.argv[1]](*sys.argv[2:])
