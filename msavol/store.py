"""What the Volume and the Datapath part share: an attached SR with its records."""
import glob
import logging
import uuid

import xapi.storage.api.v5.volume as api

from msavol import array as msa
from msavol import cluster, host, workarounds
from msavol.meta import Meta
from msavol.uses import Uses

log = logging.getLogger("msavol")

GIB = 1 << 30
# About where the array's own high threshold is. Past that it refuses new volumes,
# so a lower value only helps for what it still accepts.
MIN_FREE_GIB = "400"


class VolumeError(Exception):
    pass


class Store:
    """One attached SR."""

    def __init__(self, sr):
        self.sr = sr
        self.conf = host.load_json(host.sr_dir(sr) + "/sr.json")
        if self.conf is None:
            raise api.Sr_not_attached(sr)
        self.meta = Meta(self.conf["meta_device"])
        self.uses = Uses(sr, self.conf["meta_device"])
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
            "key": key, "uuid": rec["uuid"] or key, "name": rec["name"],
            "description": rec["description"],
            "read_write": workarounds.read_write(rec),
            "sharable": rec["sharable"], "virtual_size": rec["size"],
            "physical_utilisation": allocated,
            "uri": ["msa://%s/%s" % (self.sr, key)],
            "keys": workarounds.keys(self, key, rec),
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
                        if rec.get("unsure"):
                            self._hold_luns(rec)
                        self.array.delete(rec["vol"], rec["wwn"], bool(rec["parent"]))
                    except msa.ArrayAway as e:  # so do not wait for it again for each
                        log.warning("will retry deleting: %s", e)
                        return self.meta.commit(doc)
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

    def _hold_luns(self, rec):
        """A host that did not answer may still write there."""
        luns = set(self.array.luns().get(rec["vol"], {}).values())
        if luns:  # else an earlier try got as far as unmapping it
            with self.uses.editing() as uses:
                uses["held"][rec["vol"]] = {"wwn": rec["wwn"], "luns": sorted(luns)}

    def held_luns(self):
        """Of all SRs, as they are on the same hosts."""
        return {lun for path in glob.glob(host.sr_dir("*") + "/sr.json")
                for old in Store(path.split("/")[-2]).uses.load()["held"].values()
                for lun in old["luns"]}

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
        _, sure = cluster.ask_hosts("switch", self.sr, key)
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

    # The caller of these holds the volume's lock.

    def connect(self, rec):
        """Returns the volume's device on this host. A writable one is mapped to all hosts
        the first time, and stays so. From then on it needs no management of the array."""
        vol, wwn = rec["vol"], rec["wwn"]
        if not rec["rw"]:
            return host.connect(self.array, vol, wwn)
        lun = self.uses.load()["luns"].get(vol)
        # Left by a crash, and maybe from before the disk grew?
        if host.has_device(wwn) and not self.opened(vol):
            host.forget(wwn)
        if lun is not None:
            try:
                return host.find(wwn, lun, 30)
            except host.HostError as e:  # this host is new, or someone unmapped it
                log.warning("%s: %s", vol, e)
        try:
            lun = cluster.on_master("Volumes", "share", self.sr, [vol, wwn])
        except Exception as e:  # XAPI may be away, or the array for the master only
            log.warning("%s is not mapped to all hosts: %s", vol, e)
            lun = None
        if lun is None:
            return host.connect(self.array, vol, wwn)
        return host.find(wwn, lun)

    def shared(self, vol):
        return vol in self.uses.load()["luns"]

    def disconnect(self, vol, wwn):
        if self.shared(vol):
            host.forget(wwn)
        else:
            host.disconnect(self.array, vol, wwn)

    def opened(self, vol):
        """Whether a disk has it open: maybe another one than before, see swap()."""
        return any((host.load_json(path) or {}).get("vol") == vol
                   for path in glob.glob(host.sr_dir(self.sr) + "/*.json"))

    def let_go(self, vol, wwn, disconnect):
        """Unless a disk has it open. Returns whether one has."""
        with host.lock(vol):
            if self.opened(vol):
                return True
            disconnect(vol, wwn)
        return False

    def disconnect_unused(self, vol, wwn):
        self.let_go(vol, wwn, self.disconnect)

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
