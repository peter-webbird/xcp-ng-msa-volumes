"""SR and Volume operations.

Changes are made by the pool master only, under the SR lock, in this order:
record the intent, change the array, record the result. Array volumes are only
ever deleted because a record says so, never because a record is missing.
"""
import base64
import functools
import logging
import os
import uuid

import xapi.storage.api.v5.volume as api

from msavol import array as msa
from msavol import disk, host, pool
from msavol.meta import CBT_BLOCK, VOLUME_SIZE, Meta, editing, xapi_bitmap

log = logging.getLogger("msavol")

GIB = 1 << 30
REQUIRED = ("address", "username", "pool", "cert_sha256")
# About where the array's own high threshold is. Past that it refuses new volumes,
# so a lower value only helps for what it still accepts.
MIN_FREE_GIB = "400"


class VolumeError(Exception):
    pass


def _conf_with_password(configuration):
    conf = dict(configuration)
    if "password_secret" in conf:  # xapi replaces "password" with this
        conf["password"] = pool.secret(conf["password_secret"])
    missing = [k for k in REQUIRED + ("password",) if k not in conf]
    if missing:
        raise VolumeError("missing device-config: " + ", ".join(missing))
    return conf


class Store:
    """One attached SR."""

    def __init__(self, sr):
        self.sr = sr
        self.conf = disk.load_json(disk.sr_dir(sr) + "/sr.json")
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
        return {
            "key": key, "uuid": key, "name": rec["name"],
            "description": rec["description"], "read_write": rec["rw"],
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
        progress = True
        while progress:
            progress = False
            for key, rec in list(vdis.items()):
                if not (rec["deleted"] or rec["pending"] or rec["nodata"]):
                    continue
                if rec["vol"]:
                    if any(r["vol"] and r["parent"] == key for r in vdis.values()):
                        continue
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

    def add(self, doc, make, **fields):
        """Creates an array volume and its record, in crash-safe steps."""
        free = self.array.pool_space()
        limit = int(self.conf.get("min_free_gib", MIN_FREE_GIB))
        if free < limit * GIB:
            raise VolumeError("pool %s has %d GiB free, below min_free_gib=%d" % (
                self.conf["pool"], free // GIB, limit))
        key = str(uuid.uuid4())
        rec = {"name": "", "description": "", "size": 0, "rw": True, "sharable": False,
               "keys": {}, "parent": None, "cbt": False, "log": None, "segs": [],               "deleted": False, "nodata": False, "pending": True, "wwn": None,
               "vol": msa.volume_name(self.sr, key)}
        rec.update(fields)
        doc["vdis"][key] = rec
        self.meta.commit(doc)
        # If this fails, a later collect() cleans up. Not now: after a timeout the
        # array may still be busy creating the volume.
        make(key, rec["vol"])
        rec["wwn"] = self.array.protect(rec["vol"]).wwn
        rec["pending"] = False
        self.meta.commit(doc)
        return self.describe(key, rec)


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
        return store.describe(key, store.record(store.meta.load(), key))

    @changes
    def create(self, store, name, description, size, sharable):
        size = max(size + msa.PAGE - 1, msa.PAGE) // msa.PAGE * msa.PAGE
        doc = store.meta.load()
        return store.add(doc, lambda key, vol: store.array.create(vol, size),
                         name=name, description=description, size=size,
                         sharable=sharable)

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
        store.collect(doc)

    @changes
    def clone(self, store, key):
        doc = store.meta.load()
        src = self._source(store, doc, key)
        return store.add(doc, lambda _, vol: store.array.snapshot(src["vol"], vol),
                         name=src["name"], description=src["description"],
                         size=src["size"], parent=key)

    @changes
    def snapshot(self, store, key):
        doc = store.meta.load()
        src = self._source(store, doc, key)

        def make(snap, vol):
            if src["log"]:
                # The array takes the snapshot while the guest keeps writing, however
                # long that takes. The new log starts just before, so it counts for
                # both sides: a few blocks more than needed, but never one less.
                new = store.meta.new_log(doc, src["log"]["size"])  # see resize()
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
        # Larger than recorded if a resize was interrupted.
        rec["size"] = max(rec["size"], store.array.verify(rec["vol"], rec["wwn"]).size)
        return rec

    @changes
    def resize(self, store, key, new_size):
        doc = store.meta.load()
        rec = store.record(doc, key)
        size = (new_size + msa.PAGE - 1) // msa.PAGE * msa.PAGE
        if size == rec["size"]:
            return
        if size < rec["size"]:
            raise VolumeError("disks cannot shrink")
        if rec["parent"]:
            raise VolumeError("the array cannot resize a clone; copy the disk first")
        actual = store.array.verify(rec["vol"], rec["wwn"]).size
        size = max(size, actual)  # an earlier resize may have been interrupted
        if rec["log"]:
            # Logs have a fixed size, so tracking starts over. This comes first:
            # a log must never be smaller than the volume.
            new = store.meta.new_log(doc, size)  # must not reuse the old segments
            rec["segs"] = []
            store.switch_log(doc, key, new)
        if actual < size:
            store.array.expand(rec["vol"], size - actual)
            if store.array.verify(rec["vol"], rec["wwn"]).size < size:
                raise VolumeError("the array did not expand the volume")
        rec["size"] = size
        store.meta.commit(doc)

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
            raise VolumeError("changes can only be tracked on a writable, "
                              "non-shared disk")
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
        size = base["size"]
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
        conf = _conf_with_password(configuration)
        msa.Array(str(uuid.uuid4()), conf).pool_space()
        return [{"configuration": configuration, "complete": True, "extra_info": {}}]

    def create(self, dbg, sr_uuid, configuration, name, description):
        conf = _conf_with_password(configuration)
        array = msa.Array(sr_uuid, conf)
        vol = msa.meta_name(sr_uuid)
        if array.volumes():
            raise VolumeError("the array already has volumes named %s*" % array.prefix)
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
        conf = _conf_with_password(configuration)
        sr = conf.get("sr_uuid")
        if not sr:
            raise VolumeError("missing device-config: sr_uuid")
        array = msa.Array(sr, conf)
        vol = msa.meta_name(sr)
        meta = array.volumes().get(vol)
        if meta is None:
            raise api.SR_does_not_exist(sr)
        with host.lock(sr):
            device = host.connect(array, vol, meta.wwn)
            if Meta(device).load()["sr"]["uuid"] != sr:
                raise VolumeError("%s belongs to another SR" % vol)
            disk.save_json(disk.sr_dir(sr) + "/sr.json",
                           dict(conf, meta_device=device, meta_wwn=meta.wwn))
            store = Store(sr)
            doc = store.meta.load()
            opened, mapped = self._open_disks(sr), host.mapped(array)
            for key, rec in doc["vdis"].items():
                if rec["vol"] in mapped and rec["wwn"] and key not in opened:
                    log.info("%s is still mapped from before a reboot", rec["vol"])
                    try:
                        array.verify(rec["vol"], rec["wwn"])
                        host.disconnect(array, rec["vol"], rec["wwn"])
                    except (msa.ArrayError, host.HostError) as e:
                        log.warning("left %s mapped: %s", rec["vol"], e)
            if pool.is_master():
                store.collect(doc)
        return sr

    @staticmethod
    def _open_disks(sr):
        return [f[:-5] for f in os.listdir(disk.sr_dir(sr))
                if f.endswith(".json") and f != "sr.json"]

    def detach(self, dbg, sr):
        with host.lock(sr):
            try:
                store = Store(sr)
            except api.Sr_not_attached:
                return
            if self._open_disks(sr):
                raise VolumeError("disks of this SR are still attached")
            host.disconnect(store.array, msa.meta_name(sr), store.conf["meta_wwn"])
            os.unlink(disk.sr_dir(sr) + "/sr.json")

    def destroy(self, dbg, sr):
        with host.lock(sr):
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
        info = store.meta.load()["sr"]
        free = store.array.pool_space()
        used = sum(v.allocated for v in store.array.volumes().values())
        # The pool is shared, so "total" is what this SR has plus what is left.
        return {"sr": sr, "uuid": sr, "name": info["name"],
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
