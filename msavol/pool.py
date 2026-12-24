"""Talking to the other hosts of the pool through XAPI."""
import json
import logging
import queue
import threading

log = logging.getLogger("msavol")
PLUGIN = "msavol"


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
