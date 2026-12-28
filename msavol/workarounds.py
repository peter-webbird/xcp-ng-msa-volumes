"""What the driver only does because of bugs and habits of XAPI, Xen Orchestra and tapdisk.

Each function here stands in for a simpler, standard behaviour, which is its first branch.
That one is switched off. To see whether a workaround is still needed, put its name into
STANDARD on real hosts, and try what its heading describes; the simulation has the bugs
built in. When it is not, delete the function, move the first branch to where the function
is called, and delete what the heading says goes with it, and what the tests say of it.

Seen with XCP-ng 8.3 (XAPI 26.1.23, blktap 3.55.5). Some use internals of XAPI, so test
them after every update.
"""
import json
import logging
import os
import socket
import subprocess
import time
import uuid
from xmlrpc.client import ServerProxy

from msavol import cluster, host
from msavol.array import ArrayError
from msavol.meta import MetaError

log = logging.getLogger("msavol")

STANDARD = frozenset()  # names of the workarounds that are off


# -- moved-disk-stays-open ---------------------------------------------------------
# After moving a disk whose VM is off away from here, XAPI never closes the new disk, and
# keeps the move on record. When it starts the next time, it takes the move for unfinished
# and deletes the new disk. DATA LOSS.
# Gone with: xapi-project/xen-api#7334, merged to feature/sxm-v3, in no release yet. Not with
# it alone: it can close the new disk too early if something else closes the old one during a
# live move, and records of earlier moves still delete disks. More patches are to be proposed.

XAPI = "/var/run/nonpersistent"  # where it keeps what it attached and moves
TIMEOUT = 600  # seconds for another host to close a disk


def close_moved(d, domain):
    """At the detach that ends such a move. An error here makes XAPI give it up, while the
    old disk still exists. XAPI only closes the new disk when the old one is deactivated,
    and here it leaves that out. If it has closed the new disk already, this does nothing."""
    if "moved-disk-stays-open" in STANDARD:
        return
    key = "%s/%s" % (d.store.sr, d.vdi)
    for dp in os.listdir(XAPI + "/xapi/storage-dps"):
        if "u0_" + dp.replace("-", "_") == domain:  # as XAPI names dom0's domains
            _storage("VDI.deactivate", dbg=cluster.PLUGIN, dp=dp, sr=d.store.sr,
                     vdi=d.vdi, vm="0")
    for name in ("send", "recv"):  # XAPI does not report if it failed
        with open("%s/storage_mirrors_%s.json" % (XAPI, name)) as f:
            if key in json.load(f):
                raise RuntimeError("XAPI did not close the new disk of %s" % d.vdi)
    log.info("%s was moved, and XAPI has closed the new disk", d.vdi)


def _storage(method, **args):
    """Calls XAPI's storage layer on this host. Its local socket needs no session."""
    import XenAPI
    socket.setdefaulttimeout(TIMEOUT)
    try:
        reply = getattr(ServerProxy(
            "http://_var_lib_xcp_xapi/services/SM", transport=XenAPI.UDSTransport(),
            allow_none=True), method)(args)
        if reply["Status"] != "Success":
            raise RuntimeError(reply)
    finally:
        socket.setdefaulttimeout(None)


# -- late-attach -------------------------------------------------------------------
# In a live migration, xenopsd opens the disks on the target when the VM is stopped and
# cannot go back to the other host. If that fails, the VM is lost.
# Gone with: xenopsd's setting xenopsd-vbd-plug-unplug-legacy=false, once it is the
# default. It opens them before the VM stops.
# Goes with it: plugin/msavol-pre-migrate, also in install.sh and rpm/, and "answers" in
# plugin/msavol.

def connect(d, rec):
    """Maps a disk's volume to this host. Waits for the array if a VM waits for it."""
    if "late-attach" in STANDARD:
        return d.store.connect(rec)
    arrives = False
    while True:
        try:
            return d.store.connect(rec)
        except ArrayError as e:
            try:
                arrives = _arrives(d.vdi)
            except Exception as problem:  # the pool's master may be away as well
                log.error("cannot ask xapi about %s: %s", d.vdi, problem)
            if not arrives:
                raise
            log.error("%s: the VM waits for the array: %s", d.vdi, e)
            d.store.array.session = None  # log in again, to any controller
            time.sleep(5)


def _arrives(vdi):
    """Whether a VM with this disk is being moved to another host, or could be: a disk
    that is moved to this SR at the same time belongs to no VM until that is over."""
    with cluster.xapi() as x:
        kinds = ("pool_migrate", "migrate_send")
        vms = [x.VBD.get_VM(vbd) for rec in x.VDI.get_all_records_where(
            'field "location" = "%s"' % vdi).values() for vbd in rec["VBDs"]]
        if not vms:
            vms, kinds = x.VM.get_all(), ("migrate_send",)
        return any(name in kinds for vm in vms
                   for name in x.VM.get_current_operations(vm).values())


def migration_problem(vm_uuid):
    """Before a live migration: what is wrong if the target cannot reach the array. For
    the hook plugin/msavol-pre-migrate, which goes with this workaround."""
    if "late-attach" in STANDARD:
        return None
    from msavol.move import Move  # which needs this module
    with cluster.xapi() as x:
        disks, vm = {}, x.VM.get_by_uuid(vm_uuid)
        tasks = set(x.VM.get_current_operations(vm))
        target = x.VM.get_scheduled_to_be_resident_on(vm)
        if target == "OpaqueRef:NULL":
            target = x.VM.get_resident_on(vm)
        for vbd in x.VM.get_VBDs(vm):
            vdi = x.VBD.get_VDI(vbd)
            if vdi == "OpaqueRef:NULL" or x.SR.get_type(x.VDI.get_SR(vdi)) != "msa-vol":
                continue
            sr = x.SR.get_uuid(x.VDI.get_SR(vdi))
            st = Move(sr, x.VDI.get_location(vdi)).load()
            if not (st and st["complete"] and
                    (tasks & set(st["tasks"]) or "silent-give-up" in STANDARD)):  # it stays
                disks.setdefault(sr, []).append(x.VDI.get_location(vdi))
    return next(filter(None, (cluster.call(target, "answers", [sr] + disks[sr])
                              for sr in disks)), None)


# -- silent-give-up ----------------------------------------------------------------
# XAPI does not say so when it gives up a live move after the copy was complete, for
# example because another disk's copy failed. The VM may then run on for months, and an
# error at the end would kill it if it is about to go to another host.
# Gone with: nothing known. XAPI would have to cancel what it started with Data.mirror.
# Goes with it: "tasks" in move.py. migration_problem() uses them as well.

def tasks_of_move(vdi):
    """When a live move away from here begins: XAPI's tasks behind it."""
    if "silent-give-up" in STANDARD:
        return []
    tasks = _moving_tasks(vdi)
    if not tasks:  # then still_moving() could never tell
        raise host.HostError("xapi is not moving a VM that uses this disk")
    return tasks


def still_moving(d):
    """Whether XAPI still wants the move of a disk whose copy is complete."""
    if "silent-give-up" in STANDARD:
        return True
    try:
        return bool(set(_moving_tasks(d.vdi)) & set(d.move.load()["tasks"]))
    except Exception as e:
        log.error("cannot ask xapi whether %s is being moved: %s", d.vdi, e)
        return True


def _moving_tasks(vdi):
    """XAPI's tasks that are moving a VM with this disk to other storage."""
    with cluster.xapi() as x:
        return [task for rec in x.VDI.get_all_records_where(
                    'field "location" = "%s"' % vdi).values() for vbd in rec["VBDs"]
                for task, name in x.VM.get_current_operations(x.VBD.get_VM(vbd)).items()
                if name == "migrate_send"]


# -- copies-stay-open --------------------------------------------------------------
# When a live move to here fails, XAPI closes the new disks. But it tries that only once,
# which fails if a toolstack is just being restarted. They then stay open, and block the
# next move of the same VM, as XAPI uses the same names again. Nor does it close the disks
# of a VM that could not start at the end of a move, before it deletes them.
# Gone with: nothing known. XAPI would have to clean up when it starts.
# Goes with it: "give_up" in disk.py and plugin/msavol, and Move.over().

def receive_failed(d):
    """In the process that receives a disk, once its move has failed. It outlives the
    restart, see Move.listen()."""
    if "copies-stay-open" in STANDARD:
        return
    d.background("give_up", d.vdi)


def close_earlier_tries(d, domain):
    """When a disk begins to be received."""
    if "copies-stay-open" in STANDARD:
        return
    from msavol.move import receiving  # which needs this module
    for vdi in receiving(d.store.sr, domain):
        other = d.sibling(vdi)
        # Left by an earlier try? But XAPI's short names are now and then the same for
        # two disks of a VM, which it moves at the same time. receiver() refuses that.
        if vdi != d.vdi and other.move.over():
            give_up(other)


def close_before_delete(store, vdi, rec):
    """Returns whether no host has it open any more."""
    if "copies-stay-open" in STANDARD or not rec["rw"]:
        return True
    return cluster.ask_hosts("give_up", store.sr, vdi, True)[1]


def close_incomplete_base(base, domain):
    """When the disk that it belongs to is detached."""
    if "copies-stay-open" in STANDARD:
        return base.detach(domain)
    _close(base, host.load_json(base.path))


def give_up(d, deleted=False):
    """Closes a disk whose move to here has failed, and its base. Not if something else has
    the disk open, unless the disk is deleted. Then its device would only hang, and with it
    all that looks at every device, such as lvs. Returns nothing, so that ask_hosts() waits
    for all hosts."""
    st = host.load_json(d.path)
    if not st:
        rec = d.meta.load()["vdis"].get(d.vdi)
        if rec and rec["vol"] and host.has_device(rec["wwn"]):
            log.warning("%s: an attach was interrupted", d.vdi)
            d.store.disconnect_unused(rec["vol"], rec["wwn"])
        return
    if not deleted and not all(
            name.startswith(("MIR", "CP", "move-")) for name in st["domains"]):
        return
    bases, state = [], d.move.load()
    if state and not state["base"]:  # xapi may have opened it, but not connected yet
        bases = [(vdi, "CP" + name[3:]) for name in st["domains"]
                 for vdi in host.opened_as(d.store.sr, "CP" + name[3:])]
    d.move.stop()
    for name in st["domains"]:
        if name.startswith("move-"):  # d is the base of that disk, whose process has it open
            d.sibling(name[5:]).move.stop()
    _close(d, st)
    for vdi, domain in bases:
        d.sibling(vdi).detach(domain)


def _close(d, st):
    """Closes a useless disk for all who have it open in that state."""
    for domain in st and st["domains"] or [""]:  # none if a detach was interrupted
        d.detach(domain)


# -- stale-mirror ------------------------------------------------------------------
# After a failed or cancelled live move, the source's tapdisk may send the VM's writes of
# the next try to the receiver of the first one, and XAPI does not notice. Seen in the lab:
# with another driver the move then succeeds, and the new disk lacks them. This driver would
# refuse the new disk, but only at the end, when the VM has been stopped.
# Gone with: xapi-project/xen-api, to be reported ("MIRROR_FAILED ... earlier failed
# mirror").
# Goes with it: Receiver.connected.

RECONNECT = 10  # seconds for the VM's tapdisk to be back, in case it is just paused


def check_writes_arrive(connected):
    """When XAPI starts the copy. It has made the VM's tapdisk connect before."""
    if "stale-mirror" in STANDARD:
        return
    if not connected.wait(RECONNECT):
        raise host.HostError("the VM's writes do not arrive")


# -- stat-before-close -------------------------------------------------------------
# XAPI calls Volume.stat before it closes a disk. Without an answer, it leaves the disk of
# a stopped VM open.
# Gone with: nothing known.
# Goes with it: "info" in Disk.attach(), except for its "uuid".

def stat(store, vdi):
    """Volume.stat"""
    if "stat-before-close" in STANDARD:
        return store.describe(vdi, store.record(store.meta.load(), vdi))
    try:
        return store.describe(vdi, store.record(store.meta.load(), vdi))
    except (OSError, MetaError):  # the storage is away
        st = host.load_json("%s/%s.json" % (host.sr_dir(store.sr), vdi))
        if st and "info" in st:
            return st["info"]
        raise


# -- replica-read-only -------------------------------------------------------------
# Xen Orchestra gives a replica the read_write of the snapshot that it copies, and other
# SRs then refuse to write the copy.
# Gone with: a fix in Xen Orchestra, not reported yet.

def read_write(rec):
    """What to say of a disk. Snapshots are not writable, and activate() sees to that."""
    if "replica-read-only" in STANDARD:
        return rec["rw"]
    return True


# -- clone-without-type ------------------------------------------------------------
# XAPI records the type of a disk that it creates or snapshots, but not of a clone, and so
# not of a disk that was reverted. Moving such a disk to XOSTOR fails, which insists on one.
# Gone with: xapi-project/xen-api commit a544d88592, on feature/sxm-v3, not in XAPI 26.25. Only
# for new clones: those from before still need this.

def keys(store, key, rec):
    """What to say of a disk's keys."""
    known = dict(rec["keys"])
    if "clone-without-type" not in STANDARD and not known.get("vdi-type"):
        known["vdi-type"] = "user"
    if "wrong-content-id" not in STANDARD:  # a new ID is equal to no other
        known["content_id"] = content_id(store, key, rec) or str(uuid.uuid4())
    return known


# -- wrong-content-id --------------------------------------------------------------
# To copy only differences, XAPI looks for disks with the same content_id, which means the
# same data. But here it gives one ID to all snapshots of a disk and none to a clone, and a
# disk keeps its ID when it is written to. When it then copies a snapshot from another SR on
# top of a clone of a similar one, it leaves out what is empty, and the other one's data
# stays there. DATA LOSS.
# So snapshots get their ID here, and what XAPI sets for them is not used.
# Gone with: nothing known. Not with xapi-project/xen-api#7375 (in feature/sxm-v3): it gives
# such clones their ID, but snapshots of one disk still share theirs. The two get along.
# Also goes: "written" in uses.py, and "content_id" in volumes.py.
# shortcut: a clone keeps its ID if the pool master is away when it is first written to, and
# until it is closed. Its start and its creation need the master, so that takes bad luck.

def content_id(store, key, rec):
    """None if no other disk can have the same data."""
    if "wrong-content-id" in STANDARD:
        return None
    if not rec["rw"]:
        return rec.get("content_id") or key
    known = rec["keys"].get("content_id")
    # Nothing notes when a sharable disk is written to.
    if known and not rec["sharable"] and key not in store.uses.load().get("written", ()):
        return known
    return None


# -- backup-disk-uuid --------------------------------------------------------------
# xe-restore-metadata looks for the disk of xe-backup-metadata by a UUID that it computes,
# but XAPI does not tell drivers of this kind which UUID it wants for a new disk.
# Gone with: nothing known. Minor: xe-restore-metadata -o does without.

def uuid_of_new_disk(store, doc, name):
    if "backup-disk-uuid" in STANDARD or name != "Pool Metadata Backup":
        return None
    fixed = str(uuid.uuid5(uuid.UUID("e93e0639-2bdb-4a59-8b46-352b3f408c19"), store.sr))
    if any(r["uuid"] == fixed and not r["deleted"] and not r["pending"]
           for r in doc["vdis"].values()):
        return None
    return fixed


# -- tapdisk-sleeps ----------------------------------------------------------------
# Pause and close wait for the requests under way. But after the last one tapdisk can fall
# asleep, for up to 10 minutes, with the guest waiting. Any other request wakes it.
# Gone with: nothing known.
# Goes with it: "meanwhile" of host.run().

def tap_stop(command, pid, minor):
    if "tapdisk-sleeps" in STANDARD:
        return host.tap_stop(command, pid, minor)
    wake = [host.TAP_CTL, "stats", "-p", str(pid), "-m", str(minor)]
    host.tap_stop(command, pid, minor, meanwhile=lambda: subprocess.call(
        wake, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))


# -- change-log-lost ---------------------------------------------------------------
# If the storage was away, tapdisk may close a change log without having written all of it,
# and does not say so. An incremental backup would miss changes. DATA LOSS in backups.
# Gone with: xcp-ng/blktap, to be reported.
# Goes with it: host.dm_hold(), Disk._hold_log() and "held" in disk.py.

def hold_log(name):
    """Before tapdisk closes a change log. Returns something for log_written()."""
    if "change-log-lost" in STANDARD:
        return None
    try:
        return host.dm_hold(name)
    except (OSError, host.HostError) as e:
        log.error("cannot hold the change log %s: %s", name, e)
        return None


def log_written(name, held):
    """After tapdisk has closed the log: whether all of it is on the disk."""
    if "change-log-lost" in STANDARD:
        return True
    if not held:
        return False
    with held:
        try:
            host.dm_flush(name)
            return True
        except (OSError, host.HostError) as e:
            log.error("%s: some changes are not known: %s", name, e)
            return False
