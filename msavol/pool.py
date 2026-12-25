"""Talking to the other hosts of the pool through XAPI."""
import json
import logging
import os
import queue
import socket
import threading
from xmlrpc.client import ServerProxy

from msavol.move import Move

log = logging.getLogger("msavol")
PLUGIN = "msavol"
XAPI = "/var/run/nonpersistent"  # where it keeps what it attached and moves
TIMEOUT = 600  # seconds for another host to close a disk


def is_master():
    with open("/etc/xensource/pool.conf") as f:
        return f.read().startswith("master")


def _session():
    import XenAPI  # only exists in dom0
    session = XenAPI.xapi_local()
    session.xenapi.login_with_password("root", "", "1.0", PLUGIN)
    return session


def _call(host, function, args):
    session = _session()
    try:
        return json.loads(session.xenapi.host.call_plugin(
            host, PLUGIN, function, {"args": json.dumps(args)}))
    finally:
        session.xenapi.session.logout()


def on_master(group, method, sr, args):
    session = _session()
    try:
        master = session.xenapi.pool.get_master(session.xenapi.pool.get_all()[0])
    finally:
        session.xenapi.session.logout()
    return _call(master, "volume", [group, method, sr] + list(args))


def secret(uuid):
    session = _session()
    try:
        return session.xenapi.secret.get_value(session.xenapi.secret.get_by_uuid(uuid))
    finally:
        session.xenapi.session.logout()


def migrations(vdi):
    """XAPI's tasks that are moving a VM with this disk to other storage."""
    session = _session()
    try:
        x, found = session.xenapi, []
        for rec in x.VDI.get_all_records_where('field "location" = "%s"' % vdi).values():
            for vbd in rec["VBDs"]:
                operations = x.VM.get_current_operations(x.VBD.get_VM(vbd))
                found += [t for t, name in operations.items() if name == "migrate_send"]
        return found
    finally:
        session.xenapi.session.logout()


def arriving(vdi):
    """Whether a VM with this disk is being moved to another host, or could be: a disk
    that is moved to this SR at the same time belongs to no VM until that is over."""
    session = _session()
    try:
        x, kinds = session.xenapi, ("pool_migrate", "migrate_send")
        vms = [x.VBD.get_VM(vbd) for rec in x.VDI.get_all_records_where(
            'field "location" = "%s"' % vdi).values() for vbd in rec["VBDs"]]
        if not vms:
            vms, kinds = x.VM.get_all(), ("migrate_send",)
        return any(name in kinds for vm in vms
                   for name in x.VM.get_current_operations(vm).values())
    finally:
        session.xenapi.session.logout()


def before_migration(vm_uuid):
    """What is wrong if the target of a live migration cannot reach the array."""
    session = _session()
    try:
        x, srs = session.xenapi, set()
        vm = x.VM.get_by_uuid(vm_uuid)
        moving = "migrate_send" in x.VM.get_current_operations(vm).values()
        target = x.VM.get_scheduled_to_be_resident_on(vm)
        if target == "OpaqueRef:NULL":
            target = x.VM.get_resident_on(vm)
        for vbd in x.VM.get_VBDs(vm):
            vdi = x.VBD.get_VDI(vbd)
            if vdi == "OpaqueRef:NULL" or x.SR.get_type(x.VDI.get_SR(vdi)) != "msa-vol":
                continue
            sr = x.SR.get_uuid(x.VDI.get_SR(vdi))
            move = Move(sr, x.VDI.get_location(vdi)).load() if moving else None
            if not (move and move["kind"] == "send" and move["complete"]):  # it stays
                srs.add(sr)
    finally:
        session.xenapi.session.logout()
    return next(filter(None, (_call(target, "answers", [sr]) for sr in srs)), None)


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


def close_moved(sr, vdi, domain):
    """At the detach that ends the move of a disk whose VM is off. XAPI 26.1.23 only closes
    the new disk when the old one is deactivated, and here it leaves that out. Then it
    keeps the move on record, and deletes the new disk when it starts the next time. If it
    has closed the new disk already, this does nothing. An error here makes XAPI give up
    the move, while the old disk still exists."""
    for dp in os.listdir(XAPI + "/xapi/storage-dps"):
        if "u0_" + dp.replace("-", "_") == domain:  # as XAPI names dom0's domains
            _storage("VDI.deactivate", dbg=PLUGIN, dp=dp, sr=sr, vdi=vdi, vm="0")
    for name in ("send", "recv"):  # XAPI does not report if it failed
        with open("%s/storage_mirrors_%s.json" % (XAPI, name)) as f:
            if "%s/%s" % (sr, vdi) in json.load(f):
                raise RuntimeError("XAPI did not close the new disk of %s" % vdi)
    log.info("%s was moved, and XAPI has closed the new disk", vdi)


def ask_hosts(function, *args):
    """Asks every host whether it has a disk open.

    Returns (answer, sure). answer is the reply of the host that has it, or
    None. sure is False if nobody claimed it but some host did not reply.
    """
    session = _session()
    try:
        hosts = session.xenapi.host.get_all()
    finally:
        session.xenapi.session.logout()
    replies = queue.Queue()

    def ask(host):
        try:
            replies.put(_call(host, function, list(args)))
        except Exception as e:
            log.warning("%s on %s: %s", function, host, e)
            replies.put(e)

    for host in hosts:
        threading.Thread(target=ask, args=(host,), daemon=True).start()
    sure = True
    for _ in hosts:
        try:
            reply = replies.get(timeout=30)
        except queue.Empty:
            return None, False
        if isinstance(reply, Exception):
            sure = False
        elif reply:
            return reply, True
    return None, sure
