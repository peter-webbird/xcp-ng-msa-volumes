#!/usr/bin/python3
"""Simulates an HPE MSA well enough to test the driver on real block devices.

Volumes are dm-thin devices exported by the kernel's SCSI target (LIO), and the
management API answers the commands the driver uses with the array's own rules.
Run as root on a machine whose --data device holds nothing you need:

  msasim.py --data /dev/sdX --state /var/lib/msasim --fabric iscsi \\
            --portal 192.0.2.10 --initiator host1=iqn... --initiator host2=iqn...

Needs dm-thin, LIO and openssl. shortcut: single pool, single controller, no
caching or failover behaviour; use a real array to test those.
"""
import argparse
import contextlib
import hashlib
import http.server
import json
import os
import re
import signal
import ssl
import subprocess
import threading
import time
import uuid
from urllib.parse import unquote

BLOCK = 512
PAGE = 4 << 20
CFG = "/sys/kernel/config/target"
IQN = "iqn.2026-12.sim.msa:array"
GROUP = "All Hosts"
HIGH_THRESHOLD_FREE = 0.0321  # as on a 12 TiB pool


class Refused(Exception):
    def __init__(self, text, code=-10007):
        super().__init__(text)
        self.code = code


def run(*cmd):
    p = subprocess.run([str(c) for c in cmd], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
    if p.returncode:
        raise Refused("%s: %s" % (" ".join(map(str, cmd)), p.stderr.strip()))
    return p.stdout


def put(path, text):
    with open(path, "w") as f:
        f.write(text)


class Loopback:
    """Each initiator becomes a local SCSI host. For tests on one machine."""

    def __init__(self, args):
        self.targets = {}
        for wwpn in [i.split("=")[-1] for i in args.initiator]:
            tpg = "%s/loopback/naa.%s/tpgt_1" % (CFG, wwpn)
            os.makedirs(tpg)
            put(tpg + "/nexus", "naa.%s" % wwpn)
            self.targets[wwpn] = tpg

    def map(self, initiator, lun, name, backstore):
        path = "%s/lun/lun_%d" % (self.targets[initiator], lun)
        os.mkdir(path)
        os.symlink(backstore, path + "/" + name)

    def unmap(self, initiator, lun, name):
        path = "%s/lun/lun_%d" % (self.targets[initiator], lun)
        os.unlink(path + "/" + name)
        os.rmdir(path)

    def close(self):
        for tpg in self.targets.values():
            put(tpg + "/nexus", "NULL")
            os.rmdir(tpg)
            os.rmdir(os.path.dirname(tpg))


class Iscsi:
    """One target, with a separate LUN map per initiator, like the array has."""

    def __init__(self, args):
        self.tpg = "%s/iscsi/%s/tpgt_1" % (CFG, IQN)
        self.portal = "%s/np/%s:3260" % (self.tpg, args.portal)
        self.initiators = [i.split("=")[-1] for i in args.initiator]
        self.exported = {}
        os.makedirs(self.portal)
        for name, value in (("authentication", "0"), ("generate_node_acls", "0"),
                            ("demo_mode_write_protect", "0")):
            put("%s/attrib/%s" % (self.tpg, name), value)
        for i in self.initiators:
            os.mkdir("%s/acls/%s" % (self.tpg, i))
        put(self.tpg + "/enable", "1")

    def map(self, initiator, lun, name, backstore):
        if name not in self.exported:
            number = min(set(range(1024)) - set(self.exported.values()))
            path = "%s/lun/lun_%d" % (self.tpg, number)
            os.mkdir(path)
            os.symlink(backstore, path + "/" + name)
            self.exported[name] = number
        acl = "%s/acls/%s/lun_%d" % (self.tpg, initiator, lun)
        os.mkdir(acl)
        os.symlink("%s/lun/lun_%d" % (self.tpg, self.exported[name]), acl + "/" + name)
        put(acl + "/write_protect", "0")

    def unmap(self, initiator, lun, name):
        acl = "%s/acls/%s/lun_%d" % (self.tpg, initiator, lun)
        os.unlink(acl + "/" + name)
        os.rmdir(acl)
        still = any(os.path.lexists("%s/acls/%s/%s/%s" % (self.tpg, i, d, name))
                    for i in self.initiators
                    for d in os.listdir("%s/acls/%s" % (self.tpg, i))
                    if d.startswith("lun_"))
        if not still:
            path = "%s/lun/lun_%d" % (self.tpg, self.exported.pop(name))
            os.unlink(path + "/" + name)
            os.rmdir(path)

    def close(self):
        put(self.tpg + "/enable", "0")
        for i in self.initiators:
            os.rmdir("%s/acls/%s" % (self.tpg, i))
        os.rmdir(self.portal)
        os.rmdir(self.tpg)
        os.rmdir(os.path.dirname(self.tpg))


class Sim:
    def __init__(self, args):
        self.dir = args.state
        self.tag = args.tag
        self.initiators = [i.split("=")[-1] for i in args.initiator]
        # Like a real setup: hosts, and one group that contains all of them.
        self.hosts = {}
        for i in args.initiator:
            self.hosts.setdefault(i.split("=")[0], []).append(i.split("=")[-1])
        self.login = hashlib.sha256(
            ("%s_%s" % (args.user, args.password)).encode()).hexdigest()
        self.sessions = set()
        self.lock = threading.Lock()
        self.hba = "%s/core/iblock_%d" % (CFG, args.hba)
        os.makedirs(self.dir, exist_ok=True)
        self.state = {"next": 1, "volumes": {}, "copies": {}, "events": []}
        fresh = not os.path.exists(self.dir + "/state.json")
        if not fresh:
            with open(self.dir + "/state.json") as f:
                self.state = json.load(f)
        self._open_pool(args.data, fresh)
        os.makedirs(self.hba, exist_ok=True)
        self.fabric = {"loop": Loopback, "iscsi": Iscsi}[args.fabric](args)
        for name, v in self.state["volumes"].items():
            self._export(name, v)
            for who, lun in v["maps"].items():
                for i in self.members(who):
                    self.fabric.map(i, lun, name, self._backstore(name))

    # -- devices -----------------------------------------------------------

    def _open_pool(self, data, fresh):
        self.data_sectors = int(run("blockdev", "--getsz", data)) // 8192 * 8192
        meta = self.dir + "/thin-metadata"
        if fresh:
            with open(meta, "wb") as f:
                f.truncate(128 << 20)
        self.loop = run("losetup", "--show", "-f", meta).strip()
        self.pool = self.tag + "-pool"
        run("dmsetup", "create", self.pool, "--table",
            "0 %d thin-pool %s %s 8192 0"
            % (self.data_sectors, self.loop, data))

    def _message(self, text):
        run("dmsetup", "message", self.pool, 0, text)

    def _dm(self, v):
        return "%s-%d" % (self.tag, v["id"])

    def _table(self, v):
        return "0 %d thin /dev/mapper/%s %d" % (v["size"] // BLOCK, self.pool, v["id"])

    def _backstore(self, name):
        return self.hba + "/" + name

    def _export(self, name, v):
        run("dmsetup", "create", self._dm(v), "--table", self._table(v))
        path = self._backstore(name)
        os.mkdir(path)
        put(path + "/wwn/vpd_unit_serial", v["serial"])
        put(path + "/control", "udev_path=/dev/mapper/" + self._dm(v))
        put(path + "/enable", "1")

    def _unexport(self, name, v):
        with contextlib.suppress(FileNotFoundError):  # an earlier try got this far
            os.rmdir(self._backstore(name))
        subprocess.run(["udevadm", "settle", "--timeout=10"])  # late on a busy machine
        run("dmsetup", "remove", "--retry", self._dm(v))

    def close(self):
        for name, v in self.state["volumes"].items():
            for who, lun in v["maps"].items():
                for i in self.members(who):
                    self.fabric.unmap(i, lun, name)
            self._unexport(name, v)
        self.fabric.close()
        os.rmdir(self.hba)
        run("dmsetup", "remove", "--retry", self.pool)
        run("losetup", "-d", self.loop)

    def save(self):
        with open(self.dir + "/state.json.tmp", "w") as f:
            json.dump(self.state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(self.dir + "/state.json.tmp", self.dir + "/state.json")

    # -- commands ----------------------------------------------------------

    def volume(self, name):
        if name not in self.state["volumes"]:
            raise Refused("The specified volume was not found.", -10075)
        return self.state["volumes"][name]

    def _free(self):
        used, total = run("dmsetup", "status", self.pool).split()[5].split("/")
        return (int(total) - int(used)) * PAGE, int(total) * PAGE

    def _add(self, name, size, parent, priority, data_of=None):
        if len(name.encode()) > 32 or re.search(r'[",<\\]', name):
            raise Refused("The name is invalid. - %s" % name)
        if name in self.state["volumes"]:
            raise Refused("The name is already in use. - %s" % name, -10003)
        number = self.state["next"]
        serial = uuid.uuid4().hex
        v = {"id": number, "size": size, "parent": parent, "maps": {},
             "serial": serial, "wwn": "6001405" + serial[:25], "priority": priority}
        if parent or data_of:
            source = self.volume(parent or data_of)
            run("dmsetup", "suspend", self._dm(source))
            try:
                self._message("create_snap %d %d" % (number, source["id"]))
            finally:
                run("dmsetup", "resume", self._dm(source))
        else:
            self._message("create_thin %d" % number)
        self.state["next"] += 1
        self.state["volumes"][name] = v
        self._export(name, v)

    def create_volume(self, words):
        opts, name = options(words), words[-1]
        size = int(opts["size"]) * BLOCK // PAGE * PAGE
        free, total = self._free()
        if free < total * HIGH_THRESHOLD_FREE:
            raise Refused("The requested operation cannot be completed because the pool "
                          "has exceeded its high threshold. (%s) - Failed to create the "
                          "volume." % name, -3479)
        if size < PAGE:
            raise Refused("The size is too small.")
        self._add(name, size, None, opts.get("snapshot-retention-priority", "medium"))

    def create_snapshot(self, source, name):
        if len(name) > 24:  # the manual says 32
            raise Refused("The specified name is too long.", -10175)
        self._add(name, self.volume(source)["size"], source, "medium")

    def copy(self, name, source):
        """The data is there at once, but only this simulator's own log says when a
        real array would be ready. Until then it refuses any use of the new volume."""
        if self.volume(source)["maps"]:
            raise Refused("Cannot copy a volume that is mapped.", -10733)
        self._add(name, self.volume(source)["size"], None, "medium", source)
        self.state["copies"][name] = {"source": source, "started": time.time()}
        self._event("251", "A virtual volume-copy operation started. (source: %s, "
                    "destination: %s, SN: %s)" % (
                        source, name[:18], self.volume(source)["serial"]))

    def _event(self, code, message):
        self.state["events"].insert(0, {"event-code": code, "message": message})
        del self.state["events"][1000:]

    def _finish_copies(self):
        """A file "hold-copies" or "fail-copies" in the state directory delays or
        fails them."""
        if os.path.exists(self.dir + "/hold-copies"):
            return
        failed = os.path.exists(self.dir + "/fail-copies")
        for name, c in list(self.state["copies"].items()):
            if time.time() - c["started"] < 0.3:
                continue
            del self.state["copies"][name]
            serial = self.volume(name)["serial"]
            if failed:
                self.delete(name, False)
                self._event("267", "A volume-copy operation failed. (volume SN: %s)"
                            % serial)
            else:
                self._event("268", "A volume-copy operation completed successfully. "
                            "(volume SN: %s)" % serial)
            self.save()

    def _not_copying(self, name, source_too=False):
        for new, c in self.state["copies"].items():
            if name == new or source_too and name == c["source"]:
                raise Refused("simulator: %s is being copied" % name)

    def abort_copy(self, name):
        if name not in self.state["copies"]:
            raise Refused("Cannot abort because no copy operation is running on the "
                          "specified volume.", -3515)
        del self.state["copies"][name]
        self.delete(name, False)

    def show_copies(self):
        found = [{"source-volume": c["source"], "destination-volume": name,
                  "progress": "50%"} for name, c in self.state["copies"].items()]
        return {"volume-copies": found} if found else {}

    def expand(self, words):
        opts, v = options(words), self.volume(words[-1])
        self._not_copying(words[-1])
        if v["parent"]:
            raise Refused("Volume is not of type base.", -10058)
        v["size"] += int(opts["size"]) * BLOCK // PAGE * PAGE
        dm = self._dm(v)
        run("dmsetup", "suspend", dm)
        run("dmsetup", "load", dm, "--table", self._table(v))
        run("dmsetup", "resume", dm)

    def delete(self, name, snapshot):
        v = self.volume(name)
        self._not_copying(name, True)
        if bool(v["parent"]) != snapshot:
            raise Refused("The volume type is not valid for this command. - %s" % name)
        if any(o["parent"] == name for o in self.state["volumes"].values()):
            raise Refused("The volume cannot be deleted because there is at least one "
                          "other volume that depends upon it. (%s)" % name, -3442)
        if v["maps"]:
            raise Refused("The volume is mapped. - %s" % name)
        self._unexport(name, v)
        self._message("delete %d" % v["id"])
        del self.state["volumes"][name]

    def members(self, who):
        """The initiators behind an initiator, a "host.*" or a "group.*.*"."""
        if who == GROUP + ".*.*":
            return self.initiators
        if who.endswith(".*") and who[:-2] in self.hosts:
            return self.hosts[who[:-2]]
        if who in self.initiators:
            return [who]
        raise Refused("The initiator was not found. - %s" % who, -10386)

    def map(self, words):
        opts, name = options(words[2:]), words[-1]
        v, lun = self.volume(name), int(opts["lun"])
        self._not_copying(name)
        for who in opts["initiator"].split(","):
            ids = set(self.members(who))
            for other, o in self.state["volumes"].items():
                if other == name and who in o["maps"]:
                    raise Refused("simulator: remapping is not supported")
                for taken, n in o["maps"].items():
                    if ids & set(self.members(taken)) and (n == lun or other == name):
                        raise Refused("The specified LUN overlaps a previously "
                                      "defined LUN. - %d" % lun, -3177)
            for i in ids:
                self.fabric.map(i, lun, name, self._backstore(name))
            v["maps"][who] = lun
        self._sum_up(v)

    def _sum_up(self, v):
        """The array lists mappings to all initiators of a host as one to the host, and
        those to all hosts of a group as one to the group."""
        maps = {i: lun for who, lun in v["maps"].items() for i in self.members(who)}
        for whole, ids in [(GROUP + ".*.*", self.initiators)] + [
                (h + ".*", ids) for h, ids in self.hosts.items()]:
            luns = {maps.get(i) for i in ids}
            if len(luns) == 1 and None not in luns:
                for i in ids:
                    del maps[i]
                maps[whole] = luns.pop()
        v["maps"] = maps

    def unmap(self, words):
        name, v = words[-1], self.volume(words[-1])
        if "initiator" not in words:
            raise Refused("simulator: what a real array does without initiators is unknown")
        ids = {i for who in options(words)["initiator"].split(",") for i in self.members(who)}
        # Seen on a real array for all initiators of a host, assumed for a group.
        v["maps"] = {i: lun for who, lun in v["maps"].items() for i in self.members(who)}
        for i in ids & set(v["maps"]):
            self.fabric.unmap(i, v["maps"].pop(i), name)
        self._sum_up(v)

    def show_maps(self, names):
        def entry(who, lun):
            serial = who if who in self.initiators else "serial of " + who
            return {"lun": str(lun), "access": "read-write", "identifier": serial,
                    "nickname": "" if who in self.initiators else who}
        return {"volume-group-view": [], "volume-view": [
            {"volume-name": n, "volume-view-mappings": [
                entry(*m) for m in self.volume(n)["maps"].items()] + [
                    {"lun": "", "access": "not-mapped", "nickname": "",
                     "identifier": "all other initiators"}]} for n in names]}

    def show_host_groups(self):
        return {"host-group": [{
            "name": GROUP, "serial-number": "serial of %s.*.*" % GROUP,
            "host": [{"name": h, "serial-number": "serial of %s.*" % h,
                      "initiator": [{"id": i} for i in ids]}
                     for h, ids in self.hosts.items()]}],
            "host": [{"name": "-nohost-", "serial-number": "NOHOST"}]}

    def show_volumes(self):
        found = []
        for name, v in self.state["volumes"].items():
            used = int(run("dmsetup", "status", self._dm(v)).split()[3])
            found.append({"volume-name": name, "wwn": v["wwn"].upper(),
                          "serial-number": v["serial"], "storage-pool-name": "A",
                          "blocksize": BLOCK, "total-size-numeric": v["size"] // BLOCK,
                          "allocated-size-numeric": used,
                          "snapshot-retention-priority": v["priority"]})
        return {"volumes": found} if found else {}

    def show_pools(self):
        free, total = self._free()
        return {"pools": [{"name": "A", "blocksize": BLOCK,
                           "total-avail-numeric": free // BLOCK,
                           "total-size-numeric": total // BLOCK}]}

    def execute(self, words):
        """Returns the reply's payload. Refused becomes an error status."""
        self._finish_copies()
        head = tuple(words[:2])
        if head == ("show", "volumes"):
            return self.show_volumes()
        if head == ("show", "pools"):
            return self.show_pools()
        if head == ("show", "initiators"):
            return {"initiator": [{"id": i} for i in self.initiators]}
        if head == ("show", "host-groups"):
            return self.show_host_groups()
        if head == ("show", "maps") and len(words) < 4 and "initiator" not in words:
            return self.show_maps(words[2:] or self.state["volumes"])
        if words[:3] == ["show", "events", "last"]:
            return {"events": self.state["events"][:int(words[3])]}
        if head == ("show", "volume-copies"):
            return self.show_copies()
        if head == ("create", "volume"):
            self.create_volume(words)
        elif words[:3] == ["copy", "volume", "name"] and len(words) == 5:
            self.copy(words[3], words[4])
        elif head == ("abort", "copy") and len(words) == 3:
            self.abort_copy(words[2])
        elif words[:3] == ["create", "snapshots", "volumes"] and len(words) == 5:
            self.create_snapshot(words[3], words[4])
        elif words[:3] == ["set", "volume", "snapshot-retention-priority"]:
            self._not_copying(words[4])
            self.volume(words[4])["priority"] = words[3]
        elif head == ("expand", "volume"):
            self.expand(words)
        elif head == ("delete", "volumes") and len(words) == 3:
            self.delete(words[2], False)
        elif head == ("delete", "snapshot") and len(words) == 3:
            self.delete(words[2], True)
        elif head == ("map", "volume"):
            self.map(words)
        elif head == ("unmap", "volume"):
            self.unmap(words)
        else:
            raise Refused("The command was not recognized.", -10027)
        self.save()
        return {}

    def request(self, path, session):
        words = [unquote(w) for w in path.split("/")[2:]]
        if words[0] == "login":
            if words[1] != self.login:
                return status("Authentication Unsuccessful", 2)
            key = uuid.uuid4().hex
            self.sessions.add(key)
            return status(key, 1, error=False)
        with self.lock:
            if session not in self.sessions:
                return status("Invalid sessionkey", 2)
            if words == ["exit"]:
                self.sessions.discard(session)
                return status("ok", 0)
            try:
                return dict(self.execute(words), **status("Command completed.", 0))
            except Refused as e:
                return status("Error: %s" % e, e.code)
            except (KeyError, IndexError, ValueError, OSError) as e:
                return status("Error: %r in %s" % (e, words), -10027)


def options(words):
    """The words after the verb and noun come in pairs, then the name."""
    words = words[2 if words[0] in ("create", "expand", "unmap") else 0:-1]
    return dict(zip(words[::2], words[1::2]))


def status(text, code, error=None):
    error = code != 0 if error is None else error
    return {"status": [{"response-type": "Error" if error else "Success",
                        "response-type-numeric": int(error),
                        "response": text, "return-code": code}]}


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--data", required=True, help="block device for the pool (ERASED)")
    p.add_argument("--state", required=True, help="directory for the array's state")
    p.add_argument("--fabric", choices=["loop", "iscsi"], default="iscsi")
    p.add_argument("--initiator", action="append", required=True, metavar="HOST=ID",
                   help="WWPN or IQN; repeat for each")
    p.add_argument("--portal", default="0.0.0.0")
    p.add_argument("--port", type=int, default=443)
    p.add_argument("--user", default="sim")
    p.add_argument("--password", default="sim")
    p.add_argument("--tag", default="msasim", help="prefix of device-mapper names")
    p.add_argument("--hba", type=int, default=77, help="LIO backstore number")
    args = p.parse_args()

    sim = Sim(args)
    try:
        cert, key = args.state + "/cert.pem", args.state + "/key.pem"
        if not os.path.exists(cert):
            run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days",
                "3650", "-subj", "/CN=msasim", "-keyout", key, "-out", cert)
        with open(cert) as f:
            print("cert_sha256=" + hashlib.sha256(
                ssl.PEM_cert_to_DER_cert(f.read())).hexdigest(), flush=True)

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"  # keeps connections open

            def handle(self):
                with contextlib.suppress(ConnectionResetError):  # the client exited
                    super().handle()

            def do_GET(self):
                body = json.dumps(sim.request(self.path, self.headers.get("sessionKey")))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body.encode())))
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, fmt, *a):
                if "/login/" not in self.path and "/show/" not in self.path:
                    print(self.path, flush=True)

        server = http.server.ThreadingHTTPServer((args.portal, args.port), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(
            target=server.shutdown).start())
        print("ready", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    finally:
        with sim.lock:
            sim.close()


if __name__ == "__main__":
    main()
