"""SR and Volume operations.

Changes are made by the pool master only, under the SR lock, in this order:
record the intent, change the array, record the result. Array volumes are only
ever deleted because a record says so, never because a record is missing.
"""
import base64
import functools
import glob
import logging
import os
import time
import uuid

import xapi.storage.api.v5.volume as api

from msavol import array as msa
from msavol import disk, host, pool
from msavol.meta import CBT_BLOCK, VOLUME_SIZE, Meta, MetaError, editing, xapi_bitmap

log = logging.getLogger("msavol")

GIB = 1 << 30
REQUIRED = ("address", "username", "pool", "cert_sha256")
# About where the array's own high threshold is. Past that it refuses new volumes,
# so a lower value only helps for what it still accepts.
MIN_FREE_GIB = "400"
COPY_LOST = 3600  # seconds in which the array lists no copy, before giving up on it


class VolumeError(Exception):
    pass


BACKUP = "Pool Metadata Backup"  # the disk that xe-backup-metadata makes


def _password(secret, at_boot):
    """HA's disks are attached at boot, before xapi runs and can tell the password. So a
    host that has them keeps it, as xapi itself does in its database."""
    path = "%s/%s" % (host.KEPT, secret)
    kept = host.load_json(path)
    if kept and at_boot:
        return kept
    password = pool.secret(secret)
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


class Store:
    """One attached SR."""

    def __init__(self, sr):
        self.sr = sr
        self.conf = host.load_json(disk.sr_dir(sr) + "/sr.json")
        if self.conf is None:
            raise api.Sr_not_attached(sr)
        self.meta = Meta(self.conf["meta_device"])
        self._array = None

    @property
    def array(self):
        if self._array is None:
            self._array = msa.Array(self.sr, self.conf)
        return self._array

    @staticmethod
    def record(doc, key):
        rec = doc["vdis"].get(key)
        if rec is None or rec["deleted"] or rec["pending"]:
            raise api.Volume_does_not_exist(key)
        return rec

    def describe(self, key, rec, allocated=0):
        # Snapshots are not writable, and activate() sees to that. But Xen Orchestra gives
        # a replica what is said here, and other SRs then refuse to write the copy.
        return {
            "key": key, "uuid": rec["uuid"] or key, "name": rec["name"],
            "description": rec["description"], "read_write": True,
            "sharable": rec["sharable"], "virtual_size": rec["size"],
            "physical_utilisation": allocated,
            "uri": ["msa://%s/%s" % (self.sr, key)], "keys": rec["keys"],
            "cbt_enabled": rec["cbt"],
        }

    def collect(self, doc):
        """Finishes interrupted creations and deletes what nothing needs.

        The array cannot delete a volume that has snapshots, so a deleted disk
        stays, hidden, until its last snapshot or clone is gone.
        """
        vdis = doc["vdis"]
        copies = {r["copy"] for r in vdis.values() if not r["deleted"]}
        progress = True
        while progress:
            progress = False
            for key, rec in list(vdis.items()):
                if key in copies or not (
                        rec["deleted"] or rec["pending"] or rec["nodata"]):
                    continue
                if rec["vol"]:
                    if any(r["vol"] and r["parent"] == key for r in vdis.values()):
                        continue
                    if rec["pending"]:
                        self.array.abort_copy(rec["vol"])
                    try:
                        self.array.delete(rec["vol"], rec["wwn"], bool(rec["parent"]))
                    except msa.ArrayError as e:
                        log.warning("will retry deleting %s: %s", rec["vol"], e)
                        continue
                    rec["vol"] = None
                    progress = True
                if rec["deleted"] or rec["pending"]:
                    self._forget_snapshot(doc, key)
                    del vdis[key]
                    progress = True
                    self.meta.commit(doc)
        self.meta.commit(doc)

    @staticmethod
    def _forget_snapshot(doc, key):
        """A segment is still needed after its snapshot is gone, if an older
        snapshot remains. shortcut: such segments are not merged, fine for a
        few snapshots per disk; merge them if hundreds become normal."""
        for rec in doc["vdis"].values():
            for seg in rec["segs"]:
                if seg["snap"] == key:
                    seg["snap"] = None
            while rec["segs"] and rec["segs"][0]["snap"] is None:
                rec["segs"].pop(0)

    def switch_log(self, doc, key, new):
        """Makes new the disk's current log, also on the host that has it open.

        Each host answers only when nothing there uses an older log. Until all have,
        or the one using the disk has, new is "unsure" and the space of older logs
        stays reserved ("leaked").
        shortcut: if the disk is deleted before that, the space is lost, 1 MiB per
        512 GiB of disk; clean it up if hosts are often down for long.
        """
        rec = doc["vdis"][key]
        old, rec["log"] = rec["log"], new
        trusted = old and old["off"] not in doc["unsure"]
        if old:
            doc["leaked"].append(dict(old, vdi=key))
        self.meta.commit(doc)
        _, sure = pool.ask_hosts("switch", self.sr, key)
        if sure:
            doc["leaked"] = [g for g in doc["leaked"] if g["vdi"] != key]
        # Without an answer from every host: one marks a log before use and then
        # looks again which one is current, so if the old log is clean after the
        # commit, nobody writes with it any more.
        if new and (sure or trusted and self.meta.is_clean(old)):
            doc["unsure"].remove(new["off"])
        self.meta.commit(doc)

    def check_space(self):
        free = self.array.pool_space()
        limit = int(self.conf.get("min_free_gib", MIN_FREE_GIB))
        if free < limit * GIB:
            raise VolumeError("pool %s has %d GiB free, below min_free_gib=%d" % (
                self.conf["pool"], free // GIB, limit))

    def reserve(self, doc, **fields):
        """A pending record for a new array volume. Commit it before creating that."""
        self.check_space()
        key = str(uuid.uuid4())
        rec = {"name": "", "description": "", "size": 0, "rw": True, "keys": {},
               "parent": None, "cbt": False, "log": None, "segs": [], "copy": None,
               "incoming": None, "sharable": False, "uuid": None,
               "deleted": False, "nodata": False, "pending": True, "wwn": None,
               "vol": msa.volume_name(self.sr, key)}
        rec.update(fields)
        doc["vdis"][key] = rec
        return key, rec

    def add(self, doc, make, **fields):
        """Creates an array volume and its record, in crash-safe steps."""
        key, rec = self.reserve(doc, **fields)
        self.meta.commit(doc)
        # If this fails, a later collect() cleans up. Not now: after a timeout the
        # array may still be busy creating the volume.
        make(key, rec["vol"])
        rec["wwn"] = self.array.protect(rec["vol"]).wwn
        rec["pending"] = False
        self.meta.commit(doc)
        return self.describe(key, rec)

    def expand(self, rec, size):
        actual = self.array.verify(rec["vol"], rec["wwn"]).size
        if actual < size:
            self.array.expand(rec["vol"], size - actual)
            if self.array.verify(rec["vol"], rec["wwn"]).size < size:
                raise VolumeError("the array did not expand the volume")

    @staticmethod
    def swap(doc, key, new_key):
        """Two disks trade volumes. The second one is then deleted."""
        rec, new = doc["vdis"][key], doc["vdis"][new_key]
        for r in doc["vdis"].values():
            if r["parent"] == key:  # the array's snapshots stay with the old volume
                r["parent"] = new_key
        for field in ("vol", "wwn", "parent", "size"):
            rec[field], new[field] = new[field], rec[field]
        new.update(pending=False, deleted=True)

    def grow_log(self, doc, key, size):
        """Continues change tracking for a larger disk. Comes before the growth or
        with it, as a log must never be smaller than the volume. The older logs
        still count for the older, smaller area."""
        rec = doc["vdis"][key]
        if rec["log"]:
            new = self.meta.new_log(doc, size)
            if rec["segs"]:
                rec["segs"].append({"snap": None, "log": new})
            self.switch_log(doc, key, new)


def changes(fn):
    """Runs on the pool master, one at a time per SR. XAPI already sends most
    calls there, but not those it makes while starting a reset-on-boot VM."""
    @functools.wraps(fn)
    def wrapper(self, dbg, sr, *args):
        if not pool.is_master():
            return pool.on_master(type(self).__name__, fn.__name__, sr, args)
        with host.lock(sr):
            return fn(self, Store(sr), *args)
    return wrapper


class Volumes(api.Volume_skeleton):

    def stat(self, dbg, sr, key):
        store = Store(sr)
        try:
            return store.describe(key, store.record(store.meta.load(), key))
        except (OSError, MetaError):
            # Without an answer, xapi does not close the disk of a VM that is stopped.
            st = host.load_json(disk.Disk(store, key).path)
            if st and "info" in st:
                return st["info"]
            raise

    @changes
    def create(self, store, name, description, size, sharable):
        size = max(size + msa.PAGE - 1, msa.PAGE) // msa.PAGE * msa.PAGE
        doc = store.meta.load()
        fixed = None
        if name == BACKUP:  # xe-restore-metadata looks for this uuid, in any pool
            fixed = str(uuid.uuid5(uuid.UUID("e93e0639-2bdb-4a59-8b46-352b3f408c19"),
                                   store.sr))
            if any(r["uuid"] == fixed and not r["deleted"] and not r["pending"]
                   for r in doc["vdis"].values()):
                fixed = None
        return store.add(doc, lambda key, vol: store.array.create(vol, size),
                         name=name, description=description, size=size,
                         sharable=sharable, uuid=fixed)

    @changes
    def destroy(self, store, key):
        doc = store.meta.load()
        rec = doc["vdis"].get(key)
        if rec is None:  # xapi can ask twice for a reset-on-boot disk
            return
        rec.update(deleted=True, segs=[], cbt=False)
        if rec["log"]:
            store.switch_log(doc, key, None)
        store._forget_snapshot(doc, key)
        store.meta.commit(doc)
        if rec["incoming"]:  # a host may still have it open, see Receiver.run()
            pool.ask_hosts("give_up", store.sr, key)
        store.collect(doc)

    @changes
    def clone(self, store, key):
        doc = store.meta.load()
        src = self._source(store, doc, key)
        return store.add(doc, lambda _, vol: store.array.snapshot(src["vol"], vol),
                         name=src["name"], description=src["description"],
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

    @staticmethod
    def _start_copy(store, doc, key, size):
        rec = doc["vdis"][key]
        rec["copy"] = None
        store.collect(doc)
        rec["copy"], new = store.reserve(doc, size=size)
        store.meta.commit(doc)
        try:
            # Opening the disk now cancels this, but a host may have it open already:
            # xapi forgets a resize when it restarts, and then allows both.
            in_use, sure = pool.ask_hosts("attached", store.sr, key)
            if in_use or not sure:
                raise VolumeError("the disk is in use, or a host did not answer")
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
        has the changes of both already."""
        doc = store.meta.load()
        rec = store.record(doc, key)
        store.record(doc, key2)
        if rec["incoming"] != key2:
            raise VolumeError("%s was not received completely" % key)
        store.swap(doc, key, key2)
        rec["incoming"] = None
        store.meta.commit(doc)
        store.collect(doc)

    @changes
    def set(self, store, key, k, v):
        with editing(store.meta) as doc:
            store.record(doc, key)["keys"][k] = v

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
            flushed, _ = pool.ask_hosts("flush_log", store.sr, base_key, live)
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
                found.append(self._stat(array, self._read_info(array)))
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
            for path in glob.glob(disk.sr_dir("*") + "/sr.json"):
                attached = host.load_json(path)
                if attached and attached["meta_wwn"] == volume.wwn:
                    # connect() might repair its mapping, which interrupts it
                    return Meta(attached["meta_device"]).load()["sr"]
            try:
                return Meta(host.connect(array, name, volume.wwn)).load()["sr"]
            finally:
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
        meta = array.volumes().get(vol)
        if meta is None:
            raise api.SR_does_not_exist(sr)
        with host.lock(sr), host.lock(vol):
            device = host.connect(array, vol, meta.wwn)
            if Meta(device).load()["sr"]["uuid"] != sr:
                raise VolumeError("%s belongs to another SR" % vol)
            path = disk.sr_dir(sr) + "/sr.json"
            # Later, a disk that is mapped but not open is about to be opened.
            mapped = () if os.path.exists(path) else host.mapped(array)
            host.save_json(path, dict(conf, meta_device=device, meta_wwn=meta.wwn))
            store = Store(sr)
            doc = store.meta.load()
            opened = self._open_disks(sr)
            for key, rec in doc["vdis"].items():
                if rec["vol"] in mapped and rec["wwn"] and key not in opened:
                    log.info("%s is still mapped from before a reboot", rec["vol"])
                    try:
                        array.verify(rec["vol"], rec["wwn"])
                        host.disconnect(array, rec["vol"], rec["wwn"])
                    except (msa.ArrayError, host.HostError) as e:
                        log.warning("left %s mapped: %s", rec["vol"], e)
            if pool.is_master() and not at_boot:  # another host may be the master now
                store.collect(doc)
        return sr

    @staticmethod
    def _open_disks(sr):
        return [f[:-5] for f in os.listdir(disk.sr_dir(sr))
                if f.endswith(".json") and f != "sr.json"]

    def detach(self, dbg, sr):
        with host.lock(sr), host.lock(msa.meta_name(sr)):
            try:
                store = Store(sr)
            except api.Sr_not_attached:
                return
            if self._open_disks(sr):
                raise VolumeError("disks of this SR are still attached")
            host.disconnect(store.array, msa.meta_name(sr), store.conf["meta_wwn"])
            os.unlink(disk.sr_dir(sr) + "/sr.json")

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
            os.unlink(disk.sr_dir(sr) + "/sr.json")

    def stat(self, dbg, sr):
        store = Store(sr)
        return self._stat(store.array, store.meta.load()["sr"])

    @staticmethod
    def _stat(array, info):
        free = array.pool_space()
        used = sum(v.allocated for v in array.volumes().values())
        # The pool is shared, so "total" is what this SR has plus what is left.
        return {"sr": info["uuid"], "uuid": info["uuid"], "name": info["name"],
                "description": info["description"], "free_space": free,
                "total_space": used + free, "datasources": [], "clustered": True,
                "health": ["Healthy", ""]}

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
