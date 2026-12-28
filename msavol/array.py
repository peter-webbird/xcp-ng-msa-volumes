"""HPE MSA management API over HTTPS (JSON output).

Every call that changes the array refuses names outside this SR's prefix, and
deletes also check the volume's WWN, so other volumes on the array are safe.
"""
import atexit
import contextlib
import hashlib
import http.client
import json
import logging
import os
import re
import ssl
import time
import uuid
from collections import namedtuple
from urllib.parse import quote

from msavol import host

log = logging.getLogger("msavol")

BLOCK = 512
PAGE = 4 << 20  # the array rounds volume sizes DOWN to this
NOT_READY = -10399  # "The MC is not ready. Wait a few seconds then retry"
DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"

COPY_POLL = 5  # seconds between looks at a running copy

Volume = namedtuple("Volume", "name wwn size allocated serial")


PATIENT = 60  # seconds for a connection. With less, everything else takes less too.


class ArrayError(Exception):
    pass


class ArrayAway(ArrayError):
    """No controller answers."""


def _base36(value):
    out = ""
    while value:
        value, digit = divmod(value, 36)
        out = DIGITS[digit] + out
    return out.rjust(25, "0")


def prefix(sr_uuid):
    return "xv%s-" % _base36(uuid.UUID(sr_uuid).int)[-4:]


def volume_name(sr_uuid, vdi_uuid):
    """24 characters, the longest name the array accepts for a snapshot (its manual
    says 32, which is only true for volumes). The metadata records which name
    belongs to which disk, so it need not hold the whole uuid."""
    return prefix(sr_uuid) + _base36(uuid.UUID(vdi_uuid).int)[:17]


def meta_name(sr_uuid):
    return prefix(sr_uuid) + "meta"


class Array:
    def __init__(self, sr_uuid, conf):
        self.addresses = [a.strip() for a in conf["address"].split(",")]
        self.user = conf["username"]
        self.password = conf["password"]
        self.hint = "%s/controller-%s" % (host.RUN, quote(conf["address"], safe=","))
        self.pins = [p.strip().replace(":", "").lower()
                     for p in conf.get("cert_sha256", "").split(",")]
        self.pool = conf["pool"]
        self.prefix = prefix(sr_uuid)
        self.address = None
        self.session = None
        self.conn = None
        self.patience = PATIENT
        self.used = 0

    # -- transport ---------------------------------------------------------

    def _open(self, address):
        # The array's certificate is self-signed, so it is pinned instead.
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        self.conn = http.client.HTTPSConnection(address, timeout=self.patience,
                                                context=context)
        self.conn.connect()
        self.conn.auto_open = 0  # or it would reconnect without this check
        seen = hashlib.sha256(self.conn.sock.getpeercert(True)).hexdigest()
        if seen not in self.pins:
            raise ArrayError(
                "untrusted certificate on %s: if this is your array, set "
                "device-config:cert_sha256=%s (comma-separate one per "
                "controller)" % (address, seen))

    def _close(self):
        if self.conn:
            self.conn.close()
        self.conn = None

    def _get(self, address, path, headers, timeout=60):
        """Keeps the connection: opening one has been seen to take 16 seconds."""
        if time.time() - self.used > 2:  # the array may be about to close it
            self._close()
        try:
            if self.conn is None:
                self._open(address)
            self.conn.sock.settimeout(timeout)
            self.conn.request("GET", "/api/" + path, headers=headers)
            response = self.conn.getresponse()
            reply = json.loads(response.read().decode("utf-8", "replace"))
        except Exception:
            self._close()
            raise
        if self.conn.sock is None:  # the array does not want to keep it
            self._close()
        self.used = time.time()
        return reply

    def _login(self):
        digest = hashlib.sha256(
            ("%s_%s" % (self.user, self.password)).encode()).hexdigest()
        deadline = time.time() + (180 if self.patience == PATIENT else self.patience)
        busy, patience, last = True, min(20, self.patience), None
        # Every call from xapi is a new process, which would wait for a dead controller
        # again. So the next one starts with the one that worked instead.
        with contextlib.suppress(OSError, ValueError), open(self.hint) as f:
            last = f.read()
        addresses = sorted(self.addresses, key=lambda address: address != last)
        while busy:
            busy, slow, errors = False, False, []
            for address in addresses:
                try:
                    reply = self._get(address, "login/" + digest, {"datatype": "json"},
                                      self.patience)
                except (OSError, ValueError, http.client.HTTPException) as e:
                    errors.append("%s: %s" % (address, e))
                    continue
                status = (reply.get("status") or [{}])[-1]
                if status.get("return-code", NOT_READY) == NOT_READY:
                    errors.append("%s: %s" % (address, status.get("response", "no status")))
                    busy = busy or (time.time() + 3 < deadline and 3)
                    self._close()
                    continue
                # Unlike other replies, a good login has a non-zero return-code.
                if status["response-type-numeric"] != 0:
                    raise ArrayError("login to %s: %s" % (address, status["response"]))
                try:  # one was seen to accept logins but never answer a command
                    pools = self._get(address, "show/pools", {
                        "datatype": "json", "sessionKey": status["response"]}, patience)
                except (OSError, ValueError, http.client.HTTPException) as e:
                    errors.append("%s: login works, commands do not: %s" % (address, e))
                    slow = True
                    continue
                answer = (pools.get("status") or [{}])[-1]
                if answer.get("return-code", NOT_READY) == NOT_READY:  # said for days, too
                    errors.append("%s: %s" % (address, answer.get("response", "no status")))
                    # Longer, as each round leaves a session open there.
                    busy = time.time() + 10 < deadline and 10
                    self._close()
                    continue
                self.session = status["response"]
                self.address = address
                if address != addresses[0]:
                    with contextlib.suppress(OSError):
                        os.makedirs(host.RUN, mode=0o700, exist_ok=True)
                        with open(self.hint, "w") as f:
                            f.write(address)
                atexit.register(self._logout)
                return
            if busy:
                time.sleep(busy)
            elif slow and patience == 20 and self.patience == PATIENT:  # maybe just slow
                busy, patience = True, 180
        raise ArrayAway("no controller reachable: " + "; ".join(errors))

    def _logout(self):
        if self.conn is None or time.time() - self.used > 2:
            return  # not worth a new connection: the session times out by itself
        try:
            self.call("exit", timeout=2)  # too short to try twice
        except Exception as e:
            log.debug("array logout: %s", e)

    @staticmethod
    def _check(reply, what):
        status = reply.get("status") or [{"return-code": -1, "response": "no status"}]
        for item in status:
            code = item.get("return-code", -1)
            text = "%s: %s (%s)" % (what, item.get("response"), code)
            if -1999 <= code <= -1000:  # done, with a warning
                log.warning("array: %s", text)
            elif code != 0:
                raise ArrayError(text)

    def call(self, *words, timeout=None):
        """Patient, because a busy array can be very slow. After a timeout or lost
        reply the array may still have done it, so only an array that says it is
        not ready is asked again."""
        if self.session is None:
            self._login()
        timeout = timeout or (180 if self.patience == PATIENT else 20)
        path = "/".join(quote(str(w), safe=",:*") for w in words)
        deadline = time.time() + timeout
        while True:
            log.debug("array: %s", path)
            try:
                reply = self._get(self.address, path,
                                  {"datatype": "json", "sessionKey": self.session},
                                  max(1, deadline - time.time()))
            except (OSError, ValueError, http.client.HTTPException) as e:
                raise ArrayError("%s: %s" % (path, e))
            codes = [s.get("return-code") for s in reply.get("status") or []]
            if set(codes) != {NOT_READY} or time.time() + 3 > deadline:
                self._check(reply, path)
                return reply
            time.sleep(3)

    # -- queries -----------------------------------------------------------

    def volumes(self):
        """This SR's volumes and snapshots, by name."""
        found = {}
        for v in self.call("show", "volumes").get("volumes", []):
            name = v["volume-name"]
            if name.startswith(self.prefix):
                found[name] = Volume(name, v["wwn"].lower(),
                                     int(v["total-size-numeric"]) * BLOCK,
                                     int(v["allocated-size-numeric"]) * BLOCK,
                                     v["serial-number"].lower())
        return found

    def sr_prefixes(self):
        """The prefix of every SR that this pool holds, also of other XCP-ng pools."""
        return [v["volume-name"][:-4] for v in self.call("show", "volumes").get(
                    "volumes", [])
                if re.match("xv[0-9a-z]{4}-meta$", v["volume-name"])
                and v["storage-pool-name"].lower() == self.pool.lower()]

    def pool_space(self):
        """Free bytes of the pool, shared with everything else in it."""
        for p in self.call("show", "pools").get("pools", []):
            if p["name"].lower() == self.pool.lower():
                return int(p["total-avail-numeric"]) * int(p.get("blocksize", BLOCK))
        raise ArrayError("pool %s not found" % self.pool)

    def copy_state(self, name, wwn):
        """"done", "running", "failed" or "unknown", for a volume made by copy().

        The array lists a new copy at once and like any other volume, so only its
        event log tells whether the data is there. The array deletes failed copies.
        """
        volume = self.volumes().get(name)
        if volume is None or volume.wwn != wwn:
            return "failed"
        for event in self.call("show", "events", "last", 400).get("events", []):
            if event["event-code"] == "268" and \
                    "SN: %s)" % volume.serial in event["message"]:
                return "done"
        # What an entry looks like has not been seen on a real array yet, so any counts,
        # also someone else's: better to wait longer than to give up a copy of hours.
        copies = self.call("show", "volume-copies")
        copies.pop("status", None)
        return "running" if any(copies.values()) else "unknown"

    def known_initiators(self, ids):
        """Those of a host's initiators that the array has seen."""
        seen = {i["id"].lower(): i["id"]
                for i in self.call("show", "initiators").get("initiator", [])}
        return [seen[i.lower()] for i in ids if i.lower() in seen]

    def visible(self, initiators):
        """{volume: {who: LUN}} for a host with these initiators, any owner.

        The array lists a mapping only under the initiator, host or host group
        it was made for, so "who" is any of those, in the form unmap expects.
        """
        mine = set(initiators)
        names = mine | {"all other initiators"}
        reply = self.call("show", "host-groups")
        for group in reply.get("host-group", []) + [reply]:
            for h in group.get("host", []):
                if mine & {i["id"] for i in h.get("initiator", [])}:
                    names |= {h["serial-number"], group.get("serial-number")}
        found = {}
        for view in self.call("show", "maps").get("volume-view", []):
            for m in view.get("volume-view-mappings", []):
                if m.get("lun") and m["identifier"] in names:
                    who = m["identifier"] if m["identifier"] in mine else m["nickname"]
                    found.setdefault(view["volume-name"], {})[who] = int(m["lun"])
        return found

    def luns(self):
        """{volume: {initiator: LUN}}, any owner. None stands for all other initiators."""
        behind = {"all other initiators": [None]}
        reply = self.call("show", "host-groups")
        for group in reply.get("host-group", []) + [reply]:
            hosts = {h["serial-number"]: [i["id"] for i in h.get("initiator", [])]
                     for h in group.get("host", [])}
            behind.update(hosts)
            behind[group.get("serial-number")] = [i for ids in hosts.values() for i in ids]
        found = {}
        for view in self.call("show", "maps").get("volume-view", []):
            for m in view.get("volume-view-mappings", []):
                for i in behind.get(m["identifier"], [m["identifier"]]):
                    if m.get("lun"):
                        found.setdefault(view["volume-name"], {})[i] = int(m["lun"])
        return found

    # -- changes -----------------------------------------------------------

    def _own(self, name):
        if not name.startswith(self.prefix):
            raise ArrayError("refusing to change %s: not a volume of this SR" % name)

    def create(self, name, size):
        self._own(name)
        self.call("create", "volume", "pool", self.pool, "size", size // BLOCK,
                  "snapshot-retention-priority", "never-delete", name)
        volume = self.volumes()[name]
        if volume.size < size:
            raise ArrayError("%s is %d bytes, wanted %d" % (name, volume.size, size))
        return volume

    def snapshot(self, source, name):
        """A writable, thin, point-in-time copy. The source may be a snapshot."""
        self._own(source)
        self._own(name)
        self.call("create", "snapshots", "volumes", source, name)

    def copy(self, source, name):
        """Starts copying a volume or snapshot to a new, independent volume."""
        self._own(source)
        self._own(name)
        self.call("copy", "volume", "name", name, source)
        return self.volumes()[name]

    def abort_copy(self, name):
        """The array then deletes the new volume."""
        self._own(name)
        try:
            self.call("abort", "copy", name)
        except ArrayError as e:
            log.debug("%s", e)  # nothing was being copied

    def protect(self, name):
        """The array may otherwise delete snapshots by itself to free space."""
        self._own(name)
        self.call("set", "volume", "snapshot-retention-priority", "never-delete", name)
        return self.volumes()[name]

    def verify(self, name, wwn):
        """The volume, if it is still the one that was recorded."""
        volume = self.volumes().get(name)
        if volume is None or volume.wwn != wwn:
            raise ArrayError("%s is not the volume this SR created: WWN is %s, "
                             "expected %s" % (name, volume and volume.wwn, wwn))
        return volume

    def expand(self, name, extra):
        self._own(name)
        self.call("expand", "volume", "size", extra // BLOCK, name)

    def delete(self, name, wwn, is_snapshot):
        """Deletes a volume if it still exists. wwn is None only for one whose
        creation was interrupted before its WWN was recorded."""
        self._own(name)
        volume = self.volumes().get(name)
        if volume is None:
            return
        if wwn and volume.wwn != wwn:
            raise ArrayError("refusing to delete %s: WWN is %s, expected %s"
                             % (name, volume.wwn, wwn))
        views = self.call("show", "maps", name).get("volume-view", [])
        if any(m.get("lun") for v in views for m in v.get("volume-view-mappings", [])):
            self.call("unmap", "volume", name)
        self.call("delete", "snapshot" if is_snapshot else "volumes", name)

    def map(self, name, lun, initiators):
        self._own(name)
        self.call("map", "volume", "access", "rw", "lun", lun,
                  "initiator", ",".join(initiators), name)

    def unmap_all(self, name):
        self._own(name)
        self.call("unmap", "volume", name)

    def unmap(self, name, who):
        self._own(name)
        if any(w.endswith(".*.*") for w in who):
            raise ArrayError("%s was mapped to a whole host group by hand; unmap it "
                             "there first" % name)
        # Also a caller in a hurry must not give up on what the array may still do.
        self.call("unmap", "volume", "initiator", ",".join(who), name, timeout=180)
