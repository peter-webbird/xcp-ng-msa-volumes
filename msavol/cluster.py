"""The other hosts of the pool, through XAPI. All that normal operation needs XAPI for:

  - only the pool master changes an SR's records, and any host may be asked to
  - only the host that runs a VM can switch or flush its disk's change log
  - XAPI keeps the array's password

To coordinate the hosts by other means, replace this module and plugin/msavol.
"""
import contextlib
import json
import logging
import queue
import threading

log = logging.getLogger("msavol")
PLUGIN = "msavol"


def is_master():
    with open("/etc/xensource/pool.conf") as f:
        return f.read().startswith("master")


def _login():
    import XenAPI  # only exists in dom0
    session = XenAPI.xapi_local()
    session.xenapi.login_with_password("root", "", "1.0", PLUGIN)
    return session


@contextlib.contextmanager
def xapi():
    session = _login()
    try:
        yield session.xenapi
    finally:
        session.xenapi.session.logout()


def call(host, function, args):
    with xapi() as x:
        return json.loads(x.host.call_plugin(
            host, PLUGIN, function, {"args": json.dumps(args)}))


def on_master(group, method, sr, args):
    with xapi() as x:
        master = x.pool.get_master(x.pool.get_all()[0])
    return call(master, "volume", [group, method, sr] + list(args))


def secret(uuid):
    with xapi() as x:
        return x.secret.get_value(x.secret.get_by_uuid(uuid))


def ask_hosts(function, *args):
    """Asks every host whether it has a disk open.

    Returns (answer, sure). answer is the reply of the host that has it, or
    None. sure is False if nobody claimed it but some host did not reply.
    """
    with xapi() as x:
        hosts = x.host.get_all()
    replies = queue.Queue()

    def ask(host):
        try:
            replies.put(call(host, function, list(args)))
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
