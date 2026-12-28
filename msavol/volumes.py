"""SR and Volume operations.

Changes are made by the pool master only, under the SR lock, in this order:
record the intent, change the array, record the result. Array volumes are only
ever deleted because a record says so, never because a record is missing.
"""
import base64
import contextlib
import functools
import glob
import logging
import os
import random
import time
import uuid

import xapi.storage.api.v5.volume as api

from msavol import array as msa
from msavol import cluster, host, workarounds
from msavol.disk import Disk
from msavol.meta import CBT_BLOCK, VOLUME_SIZE, Meta, MetaError, editing, xapi_bitmap
from msavol.store import Store, VolumeError

log = logging.getLogger("msavol")

REQUIRED = ("address", "username", "pool", "cert_sha256")
COPY_LOST = 3600  # seconds in which the array lists no copy, before giving up on it


def _password(secret, at_boot):
    """HA's disks are attached at boot, before xapi runs and can tell the password. So a
    host that has them keeps it, as xapi itself does in its database."""
    path = "%s/%s" % (host.KEPT, secret)
    kept = host.load_json(path)
    if kept and at_boot:
        return kept
    password = cluster.secret(secret)
    if kept or at_boot:
        host.save_json(path, password)
    return password


def _conf_with_password(configuration, at_boot=False):
    conf = dict(configuration)
    if "password_secret" in conf:  # xapi replaces "password" with this
        conf["password"] = _password(conf["password_secret"], at_boot)
    missing = [k for k in REQUIRED + ("password",) if k not in conf]
    if missing:
        raise VolumeError("missing device-config: " + ", ".join(missing))
    return conf


def changes(fn, alone=True):
    """Runs on the pool master, one at a time per SR. XAPI already sends most
    calls there, but not those it makes while starting a reset-on-boot VM."""
    @functools.wraps(fn)
    def wrapper(self, dbg, sr, *args):
        if not cluster.is_master():
            return cluster.on_master(type(self).__name__, fn.__name__, sr, args)
        with host.lock(sr) if alone else contextlib.suppress():
            return fn(self, Store(sr), *args)
    return wrapper


# For what a VM's start needs: a copy in the array can keep the SR locked for hours.
changes_uses = functools.partial(changes, alone=False)


class Volumes(api.Volume_skeleton):

    def stat(self, dbg, sr, key):
        return workarounds.stat(Store(sr), key)

    @changes
    def create(self, store, name, description, size, sharable):
        size = max(size + msa.PAGE - 1, msa.PAGE) // msa.PAGE * msa.PAGE
        doc = store.meta.load()
        return store.add(doc, lambda key, vol: store.array.create(vol, size),
                         name=name, description=description, size=size,
                         sharable=sharable,
                         uuid=workarounds.uuid_of_new_disk(store, doc, name))

    @changes
    def destroy(self, store, key):
        doc = store.meta.load()
        rec = doc["vdis"].get(key)
        if rec is None:  # xapi can ask twice for a reset-on-boot disk
            return
        # "unsure" as long as a host may have it open, see Store._hold_luns()
        rec.update(deleted=True, segs=[], cbt=False, unsure=rec["rw"])
        if rec["log"]:
            store.switch_log(doc, key, None)
        store._forget_snapshot(doc, key)
        store.meta.commit(doc)
        rec["unsure"] = not workarounds.close_before_delete(store, key, rec)
        if rec["unsure"]:
            log.warning("%s is deleted, but a host may still have it open", key)
        if doc["vdis"].get(rec["parent"], {}).get("moved"):  # see compose()
            store.meta.commit(doc)
            return Disk(store, key).background("collect")
        store.collect(doc)

    @changes
    def collect(self, store):
        store.collect(store.meta.load())

    @changes
    def clone(self, store, key):
        doc = store.meta.load()
        src = self._source(store, doc, key)

        def make(new, vol):
            store.array.snapshot(src["vol"], vol)
            same = workarounds.content_id(store, key, src)
            doc["vdis"][new]["keys"] = {"content_id": same} if same else {}
        return store.add(doc, make, name=src["name"], description=src["description"],
                         size=src["size"], parent=key, sharable=src["sharable"])

    @changes
    def snapshot(self, store, key):
        doc = store.meta.load()
        src = self._source(store, doc, key)

        def make(snap, vol):
            if src["log"]:
                # The array takes the snapshot while the guest keeps writing, however
                # long that takes. The new log starts just before, so it counts for
                # both sides: a few blocks more than needed, but never one less.
                new = store.meta.new_log(doc, src["log"]["size"])  # see grow_log()
                src["segs"].append({"snap": snap, "log": new})
                store.switch_log(doc, key, new)
            store.array.snapshot(src["vol"], vol)
            # Asked afterwards, as the disk may be opened meanwhile.
            doc["vdis"][snap]["content_id"] = workarounds.content_id(store, key, src)
        return store.add(doc, make, name=src["name"], description=src["description"],
                         size=src["size"], parent=key, rw=False, cbt=src["cbt"])

    @staticmethod
    def _source(store, doc, key):
        rec = store.record(doc, key)
        if rec["nodata"]:
            raise VolumeError("this snapshot's data was destroyed")
        if rec["incoming"]:
            raise VolumeError("this disk was not moved here completely")
        # Larger than recorded if a resize was interrupted.
        rec["size"] = max(rec["size"], store.array.verify(rec["vol"], rec["wwn"]).size)
        return rec

    def resize(self, dbg, sr, key, new_size):
        copy = self.start_resize(dbg, sr, key, new_size)
        if copy:
            try:
                self._wait(sr, key, copy)
                self.end_copy(dbg, sr, key, copy, True)
            except BaseException:
                try:
                    self.end_copy(dbg, sr, key, copy, False)
                except Exception as e:
                    log.warning("the copy of %s is left for later: %s", key, e)
                raise

    @changes
    def start_resize(self, store, key, new_size):
        """Grows a disk. The array cannot expand a clone, so for that this starts a
        copy to a new volume and returns its key."""
        doc = store.meta.load()
        rec = store.record(doc, key)
        size = (new_size + msa.PAGE - 1) // msa.PAGE * msa.PAGE
        if size == rec["size"]:
            return None
        if size < rec["size"]:
            raise VolumeError("disks cannot shrink")
        # An earlier resize may have been interrupted.
        size = max(size, store.array.verify(rec["vol"], rec["wwn"]).size)
        if rec["parent"]:
            return self._start_copy(store, doc, key, size)
        store.grow_log(doc, key, size)
        store.expand(rec, size)
        rec["size"] = size
        store.meta.commit(doc)
        return None

    def _start_copy(self, store, doc, key, size):
        rec = doc["vdis"][key]
        rec["copy"] = None
        store.collect(doc)
        rec["copy"], new = store.reserve(doc, size=size)
        store.meta.commit(doc)
        try:
            # Opening the disk now cancels this, but a host may have it open already:
            # xapi forgets a resize when it restarts, and then allows both.
            in_use, sure = cluster.ask_hosts("attached", store.sr, key)
            if in_use or not sure:
                raise VolumeError("the disk is in use, or a host did not answer")
            with host.lock("share"):
                if not self._take_away(store, rec["vol"], rec["wwn"]):
                    raise VolumeError("the disk is in use")
            new["wwn"] = store.array.copy(rec["vol"], new["vol"]).wwn
        except Exception:
            rec["copy"] = None
            store.meta.commit(doc)
            raise
        store.meta.commit(doc)
        return rec["copy"]

    @staticmethod
    def _wait(sr, key, copy):
        """Until the array has copied everything. Without the SR lock, as it can take
        hours. A copy survives a controller failover, so errors are only logged."""
        store = Store(sr)
        new = store.meta.load()["vdis"][copy]
        known = time.time()
        while True:
            time.sleep(msa.COPY_POLL)
            try:
                state = store.array.copy_state(new["vol"], new["wwn"])
                if state == "running":
                    store.check_space()
            except msa.ArrayError as e:
                log.warning("cannot follow the copy of %s: %s", key, e)
                store, state = Store(sr), "unknown"  # with a new session
            if state == "done":
                return
            if state == "failed":
                raise VolumeError("the array could not copy the disk; see its event log")
            if state == "running":
                known = time.time()
            elif time.time() - known > COPY_LOST:
                raise VolumeError("the array does not tell what became of the copy")

    @changes
    def end_copy(self, store, key, copy, complete):
        """Swaps the two volumes, then deletes the one that is not needed. Opening
        the disk before that calls this too, to give up the copy."""
        doc = store.meta.load()
        rec = store.record(doc, key)
        if rec["copy"] is None and not complete:
            return  # given up already
        if rec["copy"] != copy:
            raise VolumeError("the disk was used while it was being resized")
        if complete:
            new = doc["vdis"][copy]
            store.expand(new, new["size"])
            store.array.protect(new["vol"])
            store.swap(doc, key, copy)
        rec["copy"] = None
        if complete:
            store.grow_log(doc, key, rec["size"])
        store.meta.commit(doc)
        store.collect(doc)

    # -- where disks are mapped and who uses them, see uses.py ---------------

    @changes_uses
    def share(self, store, vol, wwn):
        """Maps a volume to all hosts that have the SR. Returns its LUN, or None if it is
        mapped in some other way already: it may be in use like that."""
        with host.lock("share"):  # for all SRs, as they share the hosts' LUNs
            store.array.verify(vol, wwn)
            luns = store.array.luns()
            hosts = set(luns[msa.meta_name(store.sr)]) - {None}
            taken = {lun for name, m in luns.items() if name != vol
                     for i, lun in m.items() if i in hosts or i is None}
            held = store.held_luns()
            now = {i: lun for i, lun in luns.get(vol, {}).items() if i in hosts}
            if len(set(now.values())) > 1 or (taken | held) & set(now.values()):
                log.warning("%s cannot have one LUN on all hosts: %s", vol, now)
                with store.uses.editing() as uses:
                    uses["luns"].pop(vol, None)
                return None
            lun = next(iter(now.values())) if now else self._free_lun(store, taken, held)
            if hosts - set(now):
                store.array.map(vol, lun, sorted(hosts - set(now)))
            with store.uses.editing() as uses:
                for name in set(uses["luns"]) - set(luns):  # deleted
                    del uses["luns"][name]
                uses["luns"][vol] = lun
        return lun

    @staticmethod
    def _let_go(store, vol, wwn):
        opened, sure = cluster.ask_hosts("let_go", store.sr, vol, wwn)
        if not sure:
            raise host.HostError("a host does not answer, so %s stays mapped" % vol)
        return not opened

    @classmethod
    def _take_away(cls, store, vol, wwn):
        """Unmaps a volume from all hosts: the array only copies one that is not mapped, and
        others may need its LUN. Returns False if a disk has it open."""
        with store.uses.editing() as uses:  # first, so that no host finds it any more
            lun = uses["luns"].pop(vol, None)
        unused = False
        try:
            unused = cls._let_go(store, vol, wwn)
        finally:
            if not unused and lun is not None:
                with store.uses.editing() as uses:
                    uses["luns"][vol] = lun
        if unused:
            store.array.unmap_all(vol)
        return unused

    @classmethod
    def _free_lun(cls, store, taken, held):
        uses = store.uses.load()
        free = [n for n in host.LUNS[:-host.OWN_LUNS] if n not in taken | held]
        if free:
            return random.choice(free)  # avoids reusing one just released
        # If a host does not answer, that takes long, so the next disk is not tried.
        for vol, old in uses["held"].items():
            if cls._let_go(store, vol, old["wwn"]):
                with store.uses.editing() as uses:
                    del uses["held"][vol]
                return cls._free_lun(store, taken, store.held_luns())
        for key, rec in store.meta.load()["vdis"].items():
            lun = uses["luns"].get(rec["vol"])
            if lun is not None and key not in uses["used"] and \
                    cls._take_away(store, rec["vol"], rec["wwn"]):
                return lun
        raise host.HostError("no free LUN left")

    @changes_uses
    def use(self, store, key, me, use):
        """Before a host may write to a disk. Returns why it may not."""
        while True:
            used = store.uses.load()["used"].get(key)
            if used and used["host"] != me:
                problem = self._still_used(store.sr, key, used["host"])
                if problem:
                    return problem
            with store.uses.editing() as uses:
                if uses["used"].get(key) == used:  # else someone was faster
                    disks = store.meta.load()["vdis"]
                    uses["used"] = {k: u for k, u in uses["used"].items() if k in disks}
                    uses["used"][key] = {"host": me, "id": use}
                    written = {k for k in uses.get("written", ()) if k in disks}
                    if disks.get(key, {"keys": {}})["keys"].get("content_id"):
                        written.add(key)
                    uses["written"] = sorted(written)
                    return None

    @staticmethod
    def _still_used(sr, key, uuid):
        other = cluster.member(uuid)
        if not other:
            return None
        try:
            if cluster.call(other[0], "in_use", [sr, key]):
                return "the disk %s is in use on host %s" % (key, other[1])
        except Exception as e:
            return ("the disk %s was last used on host %s, which does not answer. If that "
                    "host is off for sure: xe host-declare-dead uuid=%s (%s)" % (
                        key, other[1], uuid, e))

    @changes_uses
    def used(self, store, key, use):
        with store.uses.editing() as uses:
            if uses["used"].get(key, {}).get("id") == use:
                del uses["used"][key]

    @changes_uses
    def host_unused(self, store, uuid):
        """It has detached the SR, or XAPI has declared it dead."""
        with store.uses.editing() as uses:
            uses["used"] = {k: u for k, u in uses["used"].items() if u["host"] != uuid}

    # -- receiving a disk from another SR, see move.py ----------------------

    @changes
    def receive(self, store, key):
        with editing(store.meta) as doc:
            store.record(doc, key)["incoming"] = "started"

    @changes
    def received(self, store, key, base):
        with editing(store.meta) as doc:
            store.record(doc, key)["incoming"] = base

    @changes
    def compose(self, store, key, key2):
        """Puts a disk on top of another one, which is then gone. The other one's volume
        has the changes of both already. In a live move, the VM is paused from before this
        until XAPI has also destroyed the disk's snapshot, and that for each of its disks.
        The array can need 10 s to delete the two volumes that are left over, so destroy()
        leaves that for later, and nothing is deleted here."""
        doc = store.meta.load()
        rec = store.record(doc, key)
        store.record(doc, key2)["moved"] = True
        if rec["incoming"] != key2:
            raise VolumeError("%s was not received completely" % key)
        store.swap(doc, key, key2)
        rec["incoming"] = None
        store.meta.commit(doc)

    @changes
    def set(self, store, key, k, v):
        with editing(store.meta) as doc:
            store.record(doc, key)["keys"][k] = v
        if k == "content_id":
            with store.uses.editing() as uses:
                uses["written"] = [d for d in uses.get("written", ()) if d != key]

    @changes
    def unset(self, store, key, k):
        with editing(store.meta) as doc:
            store.record(doc, key)["keys"].pop(k, None)

    @changes
    def set_name(self, store, key, new_name):
        with editing(store.meta) as doc:
            store.record(doc, key)["name"] = new_name

    @changes
    def set_description(self, store, key, new_description):
        with editing(store.meta) as doc:
            store.record(doc, key)["description"] = new_description

    # -- changed block tracking --------------------------------------------

    @changes
    def enable_cbt(self, store, key):
        doc = store.meta.load()
        rec = store.record(doc, key)
        if rec["cbt"]:
            return
        if not rec["rw"] or rec["sharable"]:
            raise VolumeError("changes can only be tracked on a writable, unshared disk")
        rec["cbt"] = True
        size = store.array.verify(rec["vol"], rec["wwn"]).size
        store.switch_log(doc, key, store.meta.new_log(doc, size))

    @changes
    def disable_cbt(self, store, key):
        doc = store.meta.load()
        rec = store.record(doc, key)
        if rec["log"]:
            rec.update(cbt=False, segs=[])
            store.switch_log(doc, key, None)
        elif rec["cbt"]:  # a snapshot
            rec["cbt"] = False
            store.meta.commit(doc)

    @changes
    def data_destroy(self, store, key):
        doc = store.meta.load()
        rec = store.record(doc, key)
        if rec["rw"]:
            raise VolumeError("not a snapshot")
        rec["nodata"] = True
        store.meta.commit(doc)
        store.collect(doc)

    @changes
    def list_changed_blocks(self, store, key, key2, offset, length):
        doc = store.meta.load()
        for base_key, base in doc["vdis"].items():
            snaps = [s["snap"] for s in base["segs"]]
            if key in snaps and (key2 == base_key or key2 in snaps):
                break
        else:
            raise VolumeError("no change history between %s and %s" % (key, key2))
        first = snaps.index(key)
        last = len(snaps) - 1 if key2 == base_key else snaps.index(key2)
        if last < first:
            raise VolumeError("%s is newer than %s" % (key, key2))
        size = doc["vdis"][key2]["size"]  # it may have grown since
        if offset != 0 or 0 <= length < size:
            raise api.Unimplemented("partial list_changed_blocks")
        # Each entry has the log that was started just before its snapshot. The last
        # one is the live log.
        logs = [seg["log"] for seg in base["segs"][first:last + 1]]
        live, flushed = base["log"], False
        if live in logs and not store.meta.is_clean(live):  # open, or a host crashed
            flushed, _ = cluster.ask_hosts("flush_log", store.sr, base_key, live)
        bits = 0
        for item in logs:
            bits |= store.meta.bitmap(doc, item, flushed and item == live)
        return {"granularity": CBT_BLOCK,
                "bitmap": base64.b64encode(xapi_bitmap(bits, size)).decode()}


class SRs(api.SR_skeleton):

    def probe(self, dbg, configuration):
        """What SR.create needs, then each SR that already exists."""
        found = [{"configuration": configuration, "complete": True, "extra_info": {}}]
        for sr in filter(None, self._find(_conf_with_password(configuration))):
            if configuration.get("sr_uuid", sr["uuid"]) == sr["uuid"]:
                found.append({"configuration": dict(configuration, sr_uuid=sr["uuid"]),
                              "complete": True, "sr": sr, "extra_info": {}})
        return found

    def _find(self, conf):
        """One entry for each SR in the pool, None if it cannot be read."""
        array, found = msa.Array(str(uuid.uuid4()), conf), []
        array.pool_space()  # which fails if there is no such pool
        for array.prefix in array.sr_prefixes():
            try:
                found.append(self._stat(self._read_info(array), *self._space(array)))
            except (MetaError, msa.ArrayError, host.HostError, OSError) as e:
                log.warning("cannot read %smeta: %s", array.prefix, e)
                found.append(None)
        return found

    @staticmethod
    def _read_info(array):
        name = array.prefix + "meta"
        with host.lock(name):
            volume = array.volumes().get(name)
            if volume is None:
                raise host.HostError("it was deleted")
            for path in glob.glob(host.sr_dir("*") + "/sr.json"):
                attached = host.load_json(path)
                if attached and attached["meta_wwn"] == volume.wwn:
                    # connect() might repair its mapping, which interrupts it
                    return Meta(attached["meta_device"]).load()["sr"]
            stays = name in host.mapped(array)  # this host had the SR, see SRs.detach()
            try:
                return Meta(host.connect(array, name, volume.wwn)).load()["sr"]
            finally:
                if stays:
                    host.forget(volume.wwn)
                else:
                    host.disconnect(array, name, volume.wwn)

    def create(self, dbg, sr_uuid, configuration, name, description):
        conf = _conf_with_password(configuration)
        array = msa.Array(sr_uuid, conf)
        vol = msa.meta_name(sr_uuid)
        if array.volumes():
            raise VolumeError("the array already has volumes named %s*" % array.prefix)
        with host.lock(vol):
            wwn = array.create(vol, VOLUME_SIZE).wwn
            try:
                device = host.connect(array, vol, wwn)
                Meta(device).format({
                    "sr": {"uuid": sr_uuid, "name": name, "description": description},
                    "vdis": {}, "leaked": [], "unsure": []})
                host.disconnect(array, vol, wwn)
            except Exception:
                host.disconnect(array, vol, wwn)
                array.delete(vol, wwn, False)
                raise
        return dict(configuration, sr_uuid=sr_uuid)

    def attach(self, dbg, configuration):
        at_boot = dbg == "static-vdis"  # xapi's script for HA, which also runs later
        conf = _conf_with_password(configuration, at_boot)
        sr = conf.get("sr_uuid")
        if not sr:  # XAPI's disaster recovery cannot say which
            found = self._find(conf)
            if len(found) != 1 or not found[0]:
                raise VolumeError("missing device-config: sr_uuid. The pool has %s" % (
                    ", ".join(s["uuid"] if s else "one that cannot be read"
                              for s in found) or "no SR"))
            sr = found[0]["uuid"]
        array = msa.Array(sr, conf)
        vol = msa.meta_name(sr)
        with host.lock(sr), host.lock(vol):
            device, wwn = self._connect_meta(array, sr, vol)
            doc = Meta(device).load()
            if doc["sr"]["uuid"] != sr:
                raise VolumeError("%s belongs to another SR" % vol)
            # Our udev rule prevents this, but may be missing, or come too late in an initrd.
            raids = host.raids([rec["wwn"] for rec in doc["vdis"].values()])
            if raids:
                error = ("this host itself runs the software RAID %s of a VM, which can damage "
                         "it: mdadm --stop it, and check why 61-msavol.rules did not prevent it"
                         % ", ".join(raids))
                if not at_boot:  # HA must not fail because of one VM's disk
                    raise VolumeError(error)
                log.error(error)
            path = host.sr_dir(sr) + "/sr.json"
            again = os.path.exists(path)
            host.save_json(path, dict(conf, meta_device=device, meta_wwn=wwn))
            self.keep(sr)
            store = Store(sr)
            doc = store.meta.load()
            if not again:  # later, a disk that is mapped but not open is about to be opened
                self._clean_up(store, doc)
                self._add_paths(store, vol, wwn)
            if cluster.is_master() and not at_boot:  # another host may be the master now
                store.collect(doc)
        return sr

    @staticmethod
    def _kept(name):
        """Where a host finds the SR after a reboot while the array's management is away."""
        return "%s/%s.json" % (host.KEPT, name)

    @classmethod
    def keep(cls, *srs):
        """The package also calls this, for the SRs that are connected during an update."""
        for sr in srs or [path.split("/")[-2] for path in glob.glob(host.sr_dir("*/sr.json"))]:
            wwn = host.load_json(host.sr_dir(sr) + "/sr.json")["meta_wwn"]
            host.save_json(cls._kept(sr), {"wwn": wwn, "lun": host.lun_of(wwn)})

    def _connect_meta(self, array, sr, vol):
        kept = host.load_json(self._kept(sr))
        if kept:
            try:
                return host.find(kept["wwn"], kept["lun"], 30), kept["wwn"]
            except host.HostError as e:
                log.warning("%s: %s", vol, e)
        meta = array.volumes().get(vol)
        if meta is None:
            raise api.SR_does_not_exist(sr)
        return host.connect(array, vol, meta.wwn), meta.wwn

    def _clean_up(self, store, doc):
        """After a reboot, which found every mapped volume."""
        opened, present = self._open_disks(store.sr), host.present()
        unused = [rec for key, rec in doc["vdis"].items()
                  if rec["wwn"] in present and key not in opened]
        try:
            shared = [rec["wwn"] for rec in unused if store.shared(rec["vol"])]
            if shared:
                host.forget(*shared)
            for rec in unused:
                if rec["wwn"] not in shared:
                    log.info("%s is still mapped from before a reboot", rec["vol"])
                    store.disconnect_unused(rec["vol"], rec["wwn"])
        except (msa.ArrayError, host.HostError) as e:
            log.warning("some volumes stay mapped: %s", e)

    @staticmethod
    def _add_paths(store, meta, wwn):
        """After a reboot: this host may have got another HBA."""
        array = msa.Array(store.sr, store.conf)
        array.patience = 20  # it can wait for the next time
        try:
            mine, luns = array.known_initiators(host.initiators()), array.luns()
            new = [i for i in mine if i not in luns.get(meta, {})]
            old = [luns[meta][i] for i in mine if i not in new]
            if not new or not old:
                return
            for vol, lun in store.uses.load()["luns"].items():
                missing = [i for i in new if i not in luns.get(vol, {})]
                if vol in luns and missing:
                    try:
                        array.map(vol, lun, missing)
                    except msa.ArrayError as e:
                        log.warning("%s lacks a path to this host: %s", vol, e)
            array.map(meta, old[0], new)  # last, as this is what the next reboot looks at
            host.find(wwn, old[0], 30)  # adds the path
        except (msa.ArrayError, host.HostError) as e:
            log.warning("could not check this host's paths: %s", e)

    @staticmethod
    def _open_disks(sr):
        return [f[:-5] for f in os.listdir(host.sr_dir(sr))
                if f.endswith(".json") and f != "sr.json"]

    def detach(self, dbg, sr):
        with host.lock(sr), host.lock(msa.meta_name(sr)):
            try:
                store = Store(sr)
            except api.Sr_not_attached:
                return
            if self._open_disks(sr):
                raise VolumeError("disks of this SR are still attached")
            with contextlib.suppress(Exception):  # XAPI may be stopping
                me = cluster.this_host()
                if any(u["host"] == me for u in store.uses.load()["used"].values()):
                    cluster.in_time(10, cluster.on_master, "Volumes", "host_unused", sr, [me])
            # It stays mapped, like the disks: XAPI also does this before a host reboots.
            host.forget(store.conf["meta_wwn"])
            os.unlink(host.sr_dir(sr) + "/sr.json")

    def destroy(self, dbg, sr):
        with host.lock(sr), host.lock(msa.meta_name(sr)):
            store = Store(sr)
            doc = store.meta.load()
            store.collect(doc)
            if doc["vdis"]:
                raise VolumeError("the SR still has %d disks" % len(doc["vdis"]))
            vol, wwn = msa.meta_name(sr), store.conf["meta_wwn"]
            host.disconnect(store.array, vol, wwn)
            store.array.delete(vol, wwn, False)
            os.unlink(host.sr_dir(sr) + "/sr.json")
            for name in (sr, sr + "-space"):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(self._kept(name))

    def stat(self, dbg, sr):
        """XAPI needs an answer to connect an SR, so without the array it gets the last
        one. A host keeps that for after a reboot."""
        store, path = Store(sr), self._kept(sr + "-space")
        info, kept = store.meta.load()["sr"], None
        with contextlib.suppress(ValueError):  # damaged
            kept = host.load_json(path)
        store.array.patience = 20
        try:
            space = self._space(store.array)
        except msa.ArrayError as e:
            log.warning("the sizes of %s are not up to date: %s", sr, e)
            return self._stat(info, *kept or (0, 0))
        if space != kept:
            try:
                with host.lock("space-" + sr):
                    host.save_json(path, space)
            except OSError as e:  # dom0's disk is full
                log.warning("could not keep the sizes of %s: %s", sr, e)
        return self._stat(info, *space)

    @staticmethod
    def _space(array):
        return [array.pool_space(), sum(v.allocated for v in array.volumes().values())]

    @staticmethod
    def _stat(info, free, used):
        # The pool is shared, so "total" is what this SR has plus what is left.
        return {"sr": info["uuid"], "uuid": info["uuid"], "name": info["name"],
                "description": info["description"], "free_space": free,
                "total_space": used + free, "datasources": [],
                "clustered": False,  # that is for clustered local storage
                "health": ["Healthy", ""]}  # xapi does not scan an SR that is not

    def ls(self, dbg, sr):
        store = Store(sr)
        volumes = store.array.volumes()
        found = []
        for key, rec in store.meta.load()["vdis"].items():
            if rec["deleted"] or rec["pending"]:
                continue
            volume = volumes.get(rec["vol"])
            if volume is None and not rec["nodata"]:
                # Still listed: if it vanished, xapi would forget its VM.
                log.error("%s (%s) is missing from the array", rec["vol"], key)
            found.append(store.describe(key, rec, volume.allocated if volume else 0))
        return found

    @changes
    def set_name(self, store, new_name):
        with editing(store.meta) as doc:
            doc["sr"]["name"] = new_name

    @changes
    def set_description(self, store, new_description):
        with editing(store.meta) as doc:
            doc["sr"]["description"] = new_description
