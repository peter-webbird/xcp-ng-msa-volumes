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

from msavol import host, pool
from msavol.array import ArrayError
from msavol.meta import Meta, MetaError
from msavol.move import Move, opened_as, receiver, receiving

log = logging.getLogger("msavol")

RESUME_AFTER = 10  # seconds until a guest resumes if a log switch was killed
UNMAP_AFTER = 30  # seconds until the array is asked again to unmap a disk


def sr_dir(sr):
    return "%s/%s" % (host.RUN, sr)


class Disk:
    def __init__(self, store, vdi):
        self.store = store
        self.meta = store.meta
        self.vdi = vdi
        self.path = "%s/%s.json" % (sr_dir(store.sr), vdi)
        self.move = Move(store.sr, vdi)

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
        """To be called before tapdisk closes a log. None if there is none, or on error."""
        try:
            return host.dm_hold(self._log_name(item)) if item else None
        except (OSError, host.HostError) as e:
            log.error("%s: cannot hold the change log: %s", self.vdi, e)
            return None

    def _close_log(self, item, held, closed=True):
        """Unless all of it is on disk, it stays marked as open: everything changed.
        closed is False if tapdisk had died."""
        complete = False
        if held:
            with held:
                try:
                    host.dm_flush(self._log_name(item))
                    complete = closed
                except (OSError, host.HostError) as e:
                    log.error("%s: some changes are not known: %s", self.vdi, e)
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
                    pool.on_master("Volumes", "end_copy", self.store.sr,
                                   [self.vdi, rec["copy"], False])
                    rec = self._record()
                if rec["nodata"]:
                    raise host.HostError("this snapshot's data was destroyed")
                array = self.store.array
                with host.lock(rec["vol"]):  # see _disconnect()
                    device = self._connect(rec)
                    try:
                        pid, minor = host.tap_create()
                    except Exception:
                        host.disconnect(array, rec["vol"], rec["wwn"])
                        raise
                    st = {"vol": rec["vol"], "wwn": rec["wwn"], "device": device,
                          "pid": pid, "minor": minor, "domains": [], "active": [],
                          "log": None, "paused": False, "move_log": None,
                          "info": self.store.describe(self.vdi, rec)}
                    host.save_json(self.path, st)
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
                         "extra": {}}],
            *([["BlockDevice", {"path": tapdev}]] if found else []),
            ["Nbd", {"uri": nbd}],
        ]

    def _connect(self, rec):
        """In a live migration, the VM is stopped by now and cannot go back to the other
        host. So wait for the array then, instead of failing."""
        arriving = False
        while True:
            try:
                return host.connect(self.store.array, rec["vol"], rec["wwn"])
            except ArrayError as e:
                try:
                    arriving = pool.arriving(self.vdi)
                except Exception as problem:  # the pool's master may be away as well
                    log.error("cannot ask xapi about %s: %s", self.vdi, problem)
                if not arriving:
                    raise
                log.error("%s: the VM waits for the array: %s", self.vdi, e)
                self.store.array.session = None  # log in again, to any controller
                time.sleep(5)

    def activate(self, domain):
        with host.lock(self.vdi):
            st, rec = self.state(), self._record()
            if rec["incoming"]:  # xapi goes on even if Volume.compose failed
                raise host.HostError("this disk was not moved here completely")
            if not st["active"]:
                self.move.reopened()
                item = rec["log"] if rec["rw"] else None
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
                                  not rec["rw"], self._log_path(item))
                except host.HostError:
                    if item:
                        self._close_log(item, self._hold_log(item))
                    raise
                st["log"] = item
            if domain not in st["active"]:
                st["active"].append(domain)
            host.save_json(self.path, st)

    def deactivate(self, domain):
        st = host.load_json(self.path)
        # Before taking the disk's lock, as the process that moves it needs that.
        moving = st and st["active"] == [domain] and self.move.closing()
        with host.lock(self.vdi):
            st = host.load_json(self.path)
            if not st or self._deactivate(st, domain, moving):
                return
        if self._migrating():
            self.detach(domain)  # xapi does not call this after an error
            raise host.HostError("%s could not be moved: the other SR lacks the last "
                                 "changes" % self.vdi)
        self.move.forget()

    def _migrating(self):
        """Xapi does not say so when it gives up a move after the copy was complete, for
        example because another disk's copy failed. The VM may then run on for months,
        and an error at the end would kill it if it is about to go to another host."""
        try:
            tasks = pool.migrations(self.vdi)
            return bool(set(tasks) & set(self.move.load()["tasks"]))
        except Exception as e:
            log.error("cannot ask xapi whether %s is being moved: %s", self.vdi, e)
            return True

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
            closed = host.tap_close(st["pid"], st["minor"])
            if item:
                st["log"] = None
                host.save_json(self.path, st)  # first, as only this process can check it
                self._close_log(item, held, closed)
            if moving:
                moved = self.move.finish()
            st["move_log"] = None
        st["active"].remove(domain)
        host.save_json(self.path, st)
        return moved

    def detach(self, domain):
        st, move = host.load_json(self.path), self.move.load()  # in this order
        self._detach(domain)
        # Did this end the move of a disk whose VM is off? In a live move, XAPI does this
        # while the VM still writes. To give up a move, it may do it twice.
        if domain.startswith("u0_mirror_") and st and domain in st["domains"] and \
                move and move["complete"] and \
                all(d.startswith("u0_") for d in st["active"]):
            try:
                if move["failed"] or not move["finished"]:
                    raise host.HostError("%s was opened during its move" % self.vdi)
                pool.close_moved(self.store.sr, self.vdi, domain)  # calls deactivate()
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
            os.unlink(self.path)
            try:
                self.meta.load()  # fails at once if the storage is away
                if host.locked("unmap-" + self.store.sr):
                    raise ArrayError("already waiting for the array")
                self.store.array.patience = 5  # the VM's shutdown waits for this
                host.disconnect(self.store.array, st["vol"], st["wwn"])
            except (OSError, MetaError, ArrayError, host.HostError) as e:
                log.warning("left %s mapped for now: %s", st["vol"], e)
                p = self.background("unmap", st["vol"], st["wwn"])
                host.leave_service_cgroup(p.pid)

    # -- moving to and from other SRs, see move.py ---------------------------

    def start_move(self, remote):
        self._stop_sending()  # xapi may have given up an earlier one, see _migrating()
        if self._record()["sharable"]:  # only this host's writes would be noticed
            raise host.HostError("a shared disk cannot be moved while it is in use")
        tasks = pool.migrations(self.vdi)
        if not tasks:  # then _migrating() could never tell
            raise host.HostError("xapi is not moving a VM that uses this disk")
        return self.move.start("send", remote, tasks=tasks)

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
                base = Disk(self.store, base)
                if complete:
                    pool.on_master("Volumes", "received", self.store.sr,
                                   [self.vdi, base.vdi])
                    base.detach("move-" + self.vdi)
                else:
                    base.close(host.load_json(base.path))
        else:
            self._stop_sending()
        self.move.forget()
        if st["kind"] == "send" and st["complete"]:
            host.save_json(self.move.path, st)  # for reopened(), if the VM reboots

    def import_activate(self, domain):
        """Volume.compose will be called for this disk. Until then it is incomplete."""
        self.state()
        for vdi in receiving(self.store.sr, domain):
            other = Disk(self.store, vdi)
            # Left by an earlier try? But XAPI's short names are now and then the same for
            # two disks of a VM, which it moves at the same time. receiver() refuses that.
            if vdi != self.vdi and other.move.over():
                other.give_up()
        pool.on_master("Volumes", "receive", self.store.sr, [self.vdi])
        return self.move.listen()

    def close(self, st):
        """Closes a useless disk for all who have it open in that state."""
        for domain in st and st["domains"] or [""]:  # none if a detach was interrupted
            self.detach(domain)

    def give_up(self):
        """Closes a disk whose move to here has failed, and its base. Returns whether it
        did: not if something else has the disk open."""
        st = host.load_json(self.path)
        if not st:
            rec = self.meta.load()["vdis"].get(self.vdi)
            if rec and rec["vol"] and host.has_device(rec["wwn"]):
                log.warning("%s: an attach was interrupted", self.vdi)
                _disconnect(self.store, rec["vol"], rec["wwn"])
            return False
        if not all(d.startswith(("MIR", "CP", "move-")) for d in st["domains"]):
            return False
        bases, move = [], self.move.load()
        if move and not move["base"]:  # xapi may have opened it, but not connected yet
            bases = [(vdi, "CP" + d[3:]) for d in st["domains"]
                     for vdi in opened_as(self.store.sr, "CP" + d[3:])]
        self.move.stop()
        self.close(st)
        for vdi, domain in bases:
            Disk(self.store, vdi).detach(domain)
        return True

    # -- called by the pool master through the XAPI plugin -------------------

    def switch(self):
        """Moves a running disk to the log the metadata names. Every write is in
        one log or the other. Returns True if the disk is in use here."""
        st, move = host.load_json(self.path), self.move.load()
        if st and not st["paused"] and move and move["kind"] == "send" and \
                move["complete"] and not self._migrating():
            self._stop_sending()
        with host.lock(self.vdi):
            st = host.load_json(self.path)
            if not st or not st["active"]:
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
        host.tap_pause(st["pid"], st["minor"])  # harmless if it already is
        host.tap_unpause(st["pid"], st["minor"], log_path)
        st.update(changes, paused=False)
        host.save_json(self.path, st)

    def background(self, task, *args):
        return subprocess.Popen(
            [sys.executable, "-m", "msavol.disk", task, self.store.sr] + list(args),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)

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
    from msavol.volumes import Store
    time.sleep(RESUME_AFTER)
    while True:
        st = host.load_json("%s/%s.json" % (sr_dir(sr), vdi))
        if not st or not st["paused"]:
            return
        log.warning("%s: nobody resumed this disk, doing it now", vdi)
        try:
            Disk(Store(sr), vdi).switch()
            return
        except Exception as e:
            log.error("%s: resuming failed: %s", vdi, e)
        time.sleep(10)


def _disconnect(store, vol, wwn):
    """Unless a disk has it open: maybe another one than before, see Store.swap()."""
    with host.lock(vol):
        if all((host.load_json(path) or {}).get("vol") != vol
               for path in glob.glob(sr_dir(store.sr) + "/*.json")):
            host.disconnect(store.array, vol, wwn)


def _unmap(sr, vol, wwn):
    """Removes the devices and the mapping of a detached volume, once the array answers.
    Ends if the SR is detached: attaching it again does the same."""
    from msavol.volumes import Store
    while True:
        store = Store(sr)
        try:
            with host.lock("unmap-" + sr):  # so that others need not try as well
                store.array.pool_space()  # can take minutes
            _disconnect(store, vol, wwn)
            return
        except (OSError, ArrayError, host.HostError) as e:
            log.warning("%s is still mapped: %s", vol, e)
        time.sleep(UNMAP_AFTER)


def _give_up(sr, vdi):
    from msavol.volumes import Store
    log.warning("%s: the move to here has failed, closing it", vdi)
    try:
        Disk(Store(sr), vdi).give_up()
    except Exception as e:
        log.error("%s could not be closed: %s", vdi, e, exc_info=True)


if __name__ == "__main__":
    import xapi.storage.log  # noqa: F401  (sends logging to SMlog)
    from msavol import disk
    {"resume": disk._watchdog, "unmap": disk._unmap,
     "give_up": disk._give_up}[sys.argv[1]](*sys.argv[2:])
