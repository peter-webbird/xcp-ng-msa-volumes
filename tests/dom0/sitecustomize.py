"""Makes one process behave as if it ran on simulated host $MSAVOL_HOST."""
import json
import logging
import os
import socket
import subprocess
import time
import types

if "MSAVOL_HOST" in os.environ:
    from msavol import array, cluster, disk, host, meta, move, workarounds

    class Everything:
        def __contains__(self, name):
            return True

    NAME = os.environ["MSAVOL_HOST"]
    LAB = os.environ["MSAVOL_LAB"]
    with open(LAB + "/hosts.json") as f:
        HOSTS = json.load(f)
    host.RUN = "%s/%s/run" % (LAB, NAME)
    host.KEPT = "%s/%s/etc" % (LAB, NAME)
    host.STATISTICS = "%s/%s/phy" % (LAB, NAME)
    host.TAP_CTL = os.path.dirname(os.path.abspath(__file__)) + "/tap-ctl"
    host.TAPDEV = LAB + "/tapdev"
    if os.path.exists(LAB + "/standard"):
        workarounds.STANDARD = Everything()
    host.scsi_hosts = lambda: HOSTS[NAME]["scsi"]
    host.initiators = lambda: HOSTS[NAME]["initiators"]
    cluster.is_master = lambda: HOSTS[NAME]["master"]
    cluster.this_host = lambda: NAME
    disk.RESUME_AFTER = 3
    disk.COLLECT_AFTER = 2
    array.COPY_POLL = 0.1
    disk.UNMAP_AFTER = disk.USE_AGAIN = 1
    move.BRIEF, move.TIMEOUT, workarounds.RECONNECT = 1 << 20, 5, 2

    def away(owner, name, error, flag="/outage"):
        """With the file outage, this fails, as if the array were gone."""
        real = getattr(owner, name)

        def call(*args, **kwargs):
            if os.path.exists(LAB + flag):
                raise error
            return real(*args, **kwargs)
        setattr(owner, name, call)
    for owner, name in ((meta.Meta, "_read"), (meta.Meta, "_write"), (host, "dm_flush")):
        away(owner, name, OSError(5, "Input/output error"))
    away(array.Array, "_login", array.ArrayAway("no controller reachable"))
    connect = array.Array._open

    def _open(self, address):
        until = time.time() + self.patience / 2
        while os.path.exists(LAB + "/no-answer"):  # packets are dropped
            if time.time() > until:
                raise socket.timeout("timed out")
            time.sleep(0.1)
        connect(self, address)
    array.Array._open = _open
    away(array.Array, "_login", array.ArrayAway("no controller reachable"), "/no-login")
    visible = array.Array.visible

    def lost(self, mine):
        if os.path.exists(LAB + "/lost-session"):
            self.session = "expired"
            raise array.ArrayError("lost connection")
        return visible(self, mine)
    array.Array.visible = lost
    away(array.Array, "pool_space", array.ArrayError("not yet"), "/no-unmap")
    away(array.Array, "luns", array.ArrayError("not now"), "/no-share")
    if os.path.exists(LAB + "/few-luns"):
        with open(LAB + "/few-luns") as f:
            host.LUNS, host.OWN_LUNS = json.load(f), 1
    # tcm_loop adds and removes devices by itself when the array maps a volume,
    # rejects LUN scans, and loses count if the host deletes a device.
    host._scan = lambda lun: None
    host._drop = lambda name: host._write("/sys/block/%s/device/rescan" % name, "1")

    def call_plugin(target, plugin, function, args):
        if HOSTS[target].get("down"):
            raise RuntimeError("HOST_OFFLINE")
        return subprocess.run(
            [LAB + "/root/etc/xapi.d/plugins/" + plugin, function, json.dumps(args)],
            env=dict(os.environ, MSAVOL_HOST=target, MSAVOL_CALLED="1",
                     MSAVOL_CRASH=crash if crash.startswith("host-") else ""), check=True,
            stdout=subprocess.PIPE, universal_newlines=True).stdout

    logging.basicConfig(filename="%s/%s.log" % (LAB, NAME), level=logging.DEBUG,
                        format="%(asctime)s %(process)d %(message)s")

    N = types.SimpleNamespace
    xenapi = N(
        host=N(get_all=lambda: list(HOSTS), call_plugin=call_plugin,
               get_uuid=lambda h: h, get_name_label=lambda h: h),
        pool=N(get_all=lambda: ["pool"], get_master=lambda _: next(
            h for h in HOSTS if HOSTS[h]["master"])),
        secret=N(get_by_uuid=lambda u: u, get_value=lambda u: {"s-1": "sim"}[u]),
        session=N(logout=lambda: None),
        VDI=N(get_all_records_where=lambda _: {"vdi": {
                  "VBDs": [] if os.path.exists(LAB + "/no-vbd") else ["vbd"]}},
              get_SR=lambda v: v.split("/")[0], get_location=lambda v: v.split("/")[-1]),
        VBD=N(get_VM=lambda _: "vm", get_VDI=lambda v: v),
        SR=N(get_uuid=lambda s: s, get_type=lambda s: "msa-vol" if "-" in s else "lvm"),
        # In tests, a VM's uuid is "<target host> <SR/disk or null>..."
        VM=N(get_all=lambda: ["vm"], get_by_uuid=lambda u: u, get_VBDs=lambda u: u.split()[1:],
             get_scheduled_to_be_resident_on=lambda u: u.split()[0],
             get_resident_on=lambda u: "a",
             get_current_operations=lambda _: {
                 name: "migrate_send" if name[:5] == "task-" else "pool_migrate"
                 for name in os.listdir(LAB) if name[:5] in ("task-", "pool-")}))

    def session():
        if os.path.exists(LAB + "/no-xapi"):
            raise ConnectionRefusedError("xapi is not running")
        return N(xenapi=xenapi)
    cluster._login = session

    def storage(method, dbg, dp, sr, vdi, vm):
        """XAPI's VDI.deactivate: calls the driver, then closes the new disk, and
        forgets the move. With the file close-fails, that fails, and XAPI hides it."""
        session()
        assert method == "VDI.deactivate"
        subprocess.run(
            [LAB + "/root/usr/libexec/xapi-storage-script/datapath/msa/Datapath.deactivate",
             "--json"], input=json.dumps({
                 "dbg": dbg, "uri": "msa://%s/%s" % (sr, vdi),
                 "domain": "u0_" + dp.replace("-", "_")}),
            env=os.environ, check=True, stdout=subprocess.PIPE, universal_newlines=True)
        with open(LAB + "/closed", "a") as f:
            f.write(vdi + "\n")
        for name in ("send", "recv"):
            if name == "send" or not os.path.exists(LAB + "/close-fails"):
                host.save_json("%s/storage_mirrors_%s.json" % (LAB, name), {})
    workarounds._storage = storage
    workarounds.XAPI = LAB

    # MSAVOL_CRASH=<Array or Meta method>: die right after it.
    # MSAVOL_CRASH=no-<Array method>: the array refuses it.
    # MSAVOL_CRASH=slow-<Array method>: wait until the test removes $LAB/slow.
    # MSAVOL_CRASH=ask-<function>: die instead of asking the hosts.
    # MSAVOL_CRASH=host-<function>: the host's plugin dies instead of calling it.
    crash = os.environ.get("MSAVOL_CRASH", "")
    if crash.startswith("host-"):
        if "MSAVOL_CALLED" in os.environ:
            setattr(host, crash[5:], lambda *args: os._exit(9))
            del os.environ["MSAVOL_CRASH"]  # not in its watchdog
    elif crash.startswith("ask-"):
        ask = cluster.ask_hosts
        cluster.ask_hosts = lambda function, *args: os._exit(9) \
            if function == crash[4:] else ask(function, *args)
    elif crash.startswith("slow-"):
        owner = array.Array if hasattr(array.Array, crash[5:]) else meta.Meta
        slow = getattr(owner, crash[5:])

        def and_wait(*args, **kwargs):
            setattr(owner, crash[5:], slow)  # only the first time
            result = slow(*args, **kwargs)
            open(LAB + "/slow", "w").close()
            while os.path.exists(LAB + "/slow"):
                time.sleep(0.05)
            return result
        setattr(owner, crash[5:], and_wait)
    elif crash.startswith("no-"):
        def refuse(*args, **kwargs):
            raise array.ArrayError("refused for this test")
        setattr(array.Array, crash[3:], refuse)
        del os.environ["MSAVOL_CRASH"]  # not in what it leaves behind
    elif crash:
        owner = array.Array if hasattr(array.Array, crash) else meta.Meta
        real = getattr(owner, crash)

        def and_die(*args, **kwargs):
            real(*args, **kwargs)
            os._exit(9)
        setattr(owner, crash, and_die)
