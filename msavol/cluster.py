"""The other hosts of the pool, through XAPI. All that normal operation needs XAPI for:

  - only the pool master changes an SR's records, and any host may be asked to
  - only a host itself can say whether it still has a disk open
  - only the host that runs a VM can switch or flush its disk's change log
  - XAPI keeps the array's password
"""
import contextlib
import json
import logging
import queue
import re
import threading

log = logging.getLogger("msavol")
PLUGIN = "msavol"


def this_host():
    """Its UUID"""
    with open("/etc/xensource-inventory") as f:
        return re.search("^INSTALLATION_UUID='(.+)'", f.read(), re.M).group(1)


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


def in_time(seconds, function, *args):
    """XAPI has no time limit of its own, for example if the master has just died."""
    result = queue.Queue()

    def run():
        try:
            result.put((function(*args), None))
        except Exception as e:
            result.put((None, e))
    threading.Thread(target=run, daemon=True).start()
    try:
        value, error = result.get(timeout=seconds)
    except queue.Empty:
        raise TimeoutError("no answer in %d seconds" % seconds)
    if error:
        raise error
    return value


def member(uuid):
    """The reference and the name of a host, None if it is not in the pool any more."""
    with xapi() as x:
        for ref in x.host.get_all():
            if x.host.get_uuid(ref) == uuid:
                return ref, x.host.get_name_label(ref)
    return None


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
