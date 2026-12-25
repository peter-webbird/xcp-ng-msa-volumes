"""Talking to the other hosts of the pool through XAPI."""
import json
import logging
import os
import queue
import socket
import threading
from xmlrpc.client import ServerProxy

log = logging.getLogger("msavol")
PLUGIN = "msavol"
DATAPATHS = "/var/run/nonpersistent/xapi/storage-dps"  # where XAPI keeps what it attached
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


def _storage(method, **args):
    """Calls XAPI's storage layer on this host."""
    import XenAPI
    session = _session()
    socket.setdefaulttimeout(TIMEOUT)
    try:
        reply = getattr(ServerProxy(
            "http://_var_lib_xcp_xapi/services/SM?session_id=" + session._session,
            transport=XenAPI.UDSTransport(), allow_none=True), method)(args)
        if reply["Status"] != "Success":
            raise RuntimeError(reply)
    finally:
        socket.setdefaulttimeout(None)
        session.xenapi.session.logout()


def close_moved(sr, vdi, domain):
    """Before the detach that ends the move of a disk whose VM is off. XAPI 26.1.23 only
    closes the new disk when the old one is deactivated, and here it leaves that out. If
    it has closed the new disk already, it has forgotten the move, and this does nothing.
    An error must not stop the detach, as the copy is complete."""
    try:
        for dp in os.listdir(DATAPATHS):
            if "u0_" + dp.replace("-", "_") == domain:  # as XAPI names dom0's domains
                with open("%s/%s" % (DATAPATHS, dp)) as f:
                    at = json.load(f)
                if (at["sr"], at["vdi"]) == (sr, vdi):
                    _storage("VDI.deactivate", dbg=PLUGIN, dp=dp, sr=sr, vdi=vdi,
                             vm=at["vm"])
                    log.info("%s was moved, and XAPI asked to close the new disk", vdi)
                    return
        log.info("%s was moved, and XAPI has no datapath for %s", vdi, domain)
    except Exception as e:
        log.error("%s was moved, but the new disk may still be open: %s", vdi, e)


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
