import contextlib
import glob
import os
import tempfile
import unittest
import uuid
from unittest import mock

from msavol import array, host, meta, store, volumes


class Names(unittest.TestCase):
    def test_names_fit_and_belong_to_one_sr(self):
        sr = "00000000-0000-4000-8000-00000000abcd"
        name = array.volume_name(sr, "ffffffff-ffff-4fff-bfff-ffffffffffff")
        self.assertEqual(len(name), 24)
        self.assertTrue(name.startswith(array.prefix(sr)))
        self.assertNotEqual(array.prefix(sr), array.prefix(sr[:-1] + "e"))

    def test_foreign_volumes_are_refused(self):
        a = array.Array(str(uuid.uuid4()), {"address": "x", "username": "u",
                                            "password": "p", "pool": "A"})
        a.call = lambda *w: self.fail("reached the array: %s" % (w,))
        for change in (lambda: a.create("prod", 1), lambda: a.snapshot("prod", "x"),
                       lambda: a.snapshot(a.prefix + "x", "prod"),
                       lambda: a.expand("prod", 1),
                       lambda: a.delete("prod", None, False),
                       lambda: a.map("prod", 1, ["i"]), lambda: a.unmap("prod", ["i"]),
                       lambda: a.protect("prod"), lambda: a.abort_copy("prod"),
                       lambda: a.copy("prod", a.prefix + "x"),
                       lambda: a.copy(a.prefix + "x", "prod")):
            self.assertRaises(array.ArrayError, change)


class Replies(unittest.TestCase):
    def ask(self, *codes):
        """Calls once, with the array answering these return codes in turn."""
        a = array.Array(str(uuid.uuid4()), {"address": "x", "username": "u",
                                            "password": "p", "pool": "A"})
        a.session, self.asked = "s", 0

        def get(*args):
            self.asked += 1
            if codes[self.asked - 1] is None:
                raise OSError("timed out")
            return {"status": [{"return-code": codes[self.asked - 1]}]}
        a._get = get
        with mock.patch("time.sleep"):
            return a.call("create", "volume")

    def test_a_warning_is_a_success(self):
        self.ask(-1001)
        self.assertRaises(array.ArrayError, self.ask, -10007)

    def test_only_a_busy_array_is_asked_again(self):
        self.ask(-10399, -10399, 0)
        self.assertEqual(self.asked, 3)
        self.assertRaises(array.ArrayError, self.ask, None, 0)
        self.assertEqual(self.asked, 1)  # it may have been carried out

    def test_login_waits_for_busy_controllers(self):
        a = array.Array(str(uuid.uuid4()), {"address": "x,y", "username": "u",
                                            "password": "p", "pool": "A"})
        replies = [(-10399, 1), (-10399, 1), (1, 0), (0, 0)]
        a._get = lambda *args: {"status": [dict(zip(
            ("return-code", "response-type-numeric"), replies.pop(0)), response="key")]}
        with mock.patch("time.sleep"), mock.patch("atexit.register"):
            a._login()
        self.assertEqual((a.session, a.address), ("key", "x"))

    def test_a_controller_that_only_accepts_logins_is_skipped(self):
        conf = {"address": "x, y", "username": "u", "password": "p", "pool": "A"}

        def get(address, path, *args):
            if path.startswith("login/"):
                tried.append(address)
            elif address in hung:
                waited.append(args[-1])
                raise OSError("timed out")
            return {"status": [{"return-code": 1, "response-type-numeric": 0,
                                "response": "key of " + address}]}
        with mock.patch("atexit.register"), tempfile.TemporaryDirectory() as run, \
                mock.patch.object(host, "RUN", run + "/new"):
            for hung, asked in (("", "x"), ("x", "xy"), ("x", "y"), ("", "y"), ("y", "yx"),
                                ("", "x")):  # the one that worked is remembered
                a = array.Array(str(uuid.uuid4()), conf)
                a._get, tried, waited = get, [], []
                a._login()
                self.assertEqual("".join(tried), asked)
                self.assertEqual((a.session, a.address), ("key of " + asked[-1], asked[-1]))
            hung = ""
            for path in ("login/", "show/pools"):
                for bad in ({}, {"status": []}, {"status": [{"return-code": -10399}]}):
                    with open(a.hint, "w") as f:
                        f.write("y")
                    a._get, tried = lambda address, p, *args: bad if (
                        address == "y" and p.startswith(path)) else get(address, p, *args), []
                    a._login()
                    self.assertEqual(a.address, "x")
            with open(a.hint, "wb") as f:
                f.write(b"\xff")  # damaged
            a._get = get
            hung = "xy"
            for a.patience, waits in ((array.PATIENT, {20, 180}), (5, {5})):
                waited = []
                with self.assertRaisesRegex(array.ArrayAway, "commands do not"):
                    a._login()
                self.assertEqual(set(waited), waits)


class Copies(unittest.TestCase):
    """Waiting for the array to copy a disk."""

    def wait(self, *states, low=False):
        clock, states = [0], list(states)

        def look(*args):
            state = states.pop(0) if len(states) > 1 else states[0]
            if state == "error":
                raise array.ArrayError("controller failover")
            return state
        store = mock.Mock()
        store.meta.load.return_value = {"vdis": {"new": {"vol": "v", "wwn": "w"}}}
        store.array.copy_state = look
        store.check_space.side_effect = volumes.VolumeError("low") if low else None
        with mock.patch.object(volumes, "Store", return_value=store), \
                mock.patch("time.time", lambda: clock[0]), \
                mock.patch("time.sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            volumes.Volumes._wait("sr", "disk", "new")
        return clock[0]

    def test_a_long_copy_survives_errors(self):
        self.assertEqual(self.wait(*["running"] * 1000, "error", "error", "done"), 5015)

    def test_a_copy_is_given_up(self):
        with self.assertRaisesRegex(volumes.VolumeError, "does not tell"):
            self.wait("running", "unknown")
        with self.assertRaisesRegex(volumes.VolumeError, "low"):
            self.wait("running", low=True)

    def test_only_its_own_event_ends_a_copy(self):
        a = array.Array(str(uuid.uuid4()), {"address": "x", "username": "u",
                                            "password": "p", "pool": "A"})
        name = a.prefix + "3gg4jckx26llksv8k"
        replies = {
            "volumes": {"volumes": [{
                "volume-name": name, "wwn": "600C", "total-size-numeric": 8,
                "allocated-size-numeric": 0, "serial-number": "00c0ff71"}]},
            "events": {"events": [
                {"event-code": "268", "message": "completed (volume SN: 00c0ff64)"},
                {"event-code": "251", "message": "started (SN: 00c0ff71)"}]},
            "volume-copies": {"copy-volumes": [{"progress": "1%"}], "status": [{}]}}
        a.call = lambda *w: replies[w[1]]
        self.assertEqual(a.copy_state(name, "600c"), "running")
        replies["volume-copies"] = {"status": [{}]}
        self.assertEqual(a.copy_state(name, "600c"), "unknown")
        replies["events"]["events"][0]["message"] = "completed (volume SN: 00c0ff71)"
        self.assertEqual(a.copy_state(name, "600c"), "done")
        self.assertEqual(a.copy_state(name, "600d"), "failed")


class Commands(unittest.TestCase):

    def test_one_that_closes_an_output_before_it_ends(self):
        for early, late in ((1, 2), (2, 1)):
            called = []
            script = "exec %d>&-; sleep 0.3; echo done >&%d" % (early, late)
            out = host.run("sh", "-c", script, meanwhile=lambda: called.append(1))
            self.assertEqual(out, "done" if late == 1 else "")
            self.assertTrue(called)


class Cgroups(unittest.TestCase):
    def test_tapdisk_leaves_the_service(self):
        """XCP-ng 8.3 has cgroup v1, and 9 has v2."""
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(host, "CGROUPS", root + "/"), \
                mock.patch("subprocess.call"):
            for group in ("", "systemd/", "systemd/control.slice/forkexecd.service/"):
                os.makedirs(root + "/" + group, exist_ok=True)
                path = root + "/" + group + "cgroup.procs"
                open(path, "w").close()
                host.leave_service_cgroup(7)
                with open(path) as f:
                    self.assertEqual(f.read(), "7", group)


class Mappings(unittest.TestCase):
    """The replies are cut down from a real MSA 2060 (firmware IN210P003)."""

    HOSTS = {"host-group": [
        {"serial-number": "g1", "host": [
            {"serial-number": "h1", "initiator": [{"id": "w1"}, {"id": "w2"}]},
            {"serial-number": "h2", "initiator": [{"id": "w3"}]}]},
        {"serial-number": "UNGROUPEDHOSTS", "host": [{"serial-number": "NOHOST"}]}],
        "host": [{"serial-number": "NOHOST"}]}

    def array(self, maps):
        a = array.Array(str(uuid.uuid4()), {"address": "x", "username": "u",
                                            "password": "p", "pool": "A"})
        views = [{"volume-name": n, "volume-view-mappings": [
            {"lun": lun, "identifier": i, "nickname": nick}]} for n, lun, i, nick in maps]
        a.call = lambda *w: self.HOSTS if w[1] == "host-groups" else {
            "volume-group-view": [], "volume-view": views}
        return a

    def test_mappings_of_the_group_and_host_count(self):
        a = self.array([("OtherLun", "3", "g1", "Servers.*.*"),
                        ("one", "4", "h1", "host1.*"), ("two", "5", "w1", "host12"),
                        ("other", "6", "h2", "host2.*"), ("none", "", "w1", "")])
        self.assertEqual(a.visible(["w1", "w2"]), {
            "OtherLun": {"Servers.*.*": 3}, "one": {"host1.*": 4},
            "two": {"w1": 5}})

    def test_luns_of_every_initiator(self):
        a = self.array([("OtherLun", "3", "g1", "G.*.*"), ("one", "4", "h1", "host1.*"),
                        ("two", "5", "w3", "host21"), ("none", "", "w1", ""),
                        ("rest", "6", "all other initiators", "")])
        self.assertEqual(a.luns(), {
            "OtherLun": {"w1": 3, "w2": 3, "w3": 3}, "one": {"w1": 4, "w2": 4},
            "two": {"w3": 5}, "rest": {None: 6}})

    def test_a_new_path_is_mapped_too(self):
        a = self.array([("meta", "4", "w1", ""), ("one", "5", "w1", ""),
                        ("one", "5", "h2", "host2.*"), ("two", "6", "h1", "host1.*")])
        a.known_initiators = lambda ids: ["w1", "w2"]
        made = []
        a.map = lambda *args: made.append(args)
        store = mock.Mock(sr="x", conf={})
        store.uses.load.return_value = {"luns": {"one": 5, "two": 6, "deleted": 7}}
        with mock.patch.multiple(host, initiators=lambda: [], find=lambda *a: None), \
                mock.patch.object(array, "Array", lambda *args: a):
            volumes.SRs._add_paths(store, "meta", "wwn")
        self.assertEqual(made, [("one", 5, ["w2"]), ("meta", 4, ["w2"])])

    def test_luns_held_for_any_sr_are_not_used(self):
        """Two SRs of this driver have the same hosts, and so the same LUNs."""
        held = {"one": {"v": {"wwn": "w", "luns": [64]}},
                "two": {"u": {"wwn": "x", "luns": [65]}}}
        stores = {sr: mock.Mock(sr=sr) for sr in held}
        held_luns = store.Store.held_luns
        for sr, one in stores.items():
            one.uses.load.return_value = {"luns": {}, "used": {}, "held": held[sr]}
        with mock.patch.object(store, "Store", stores.get), \
                mock.patch.multiple(host, LUNS=range(64, 69), OWN_LUNS=1), \
                mock.patch("glob.glob", lambda _: ["/x/one/sr.json", "/x/two/sr.json"]):
            found = held_luns(stores["one"])
            self.assertEqual(found, {64, 65})
            self.assertEqual(volumes.Volumes._free_lun(stores["one"], {66}, found), 67)

    def test_lun_choice_avoids_the_groups_luns(self):
        a = self.array([("OtherLun", str(n), "g1", "G.*.*") for n in host.LUNS
                        if n != 99])
        views = a.call("show", "maps")["volume-view"]
        for n, v in enumerate(views):
            v["volume-name"] += str(n)
        a.known_initiators = lambda ids: ["w1", "w2"]
        made = []
        a.map = lambda *args: made.append(args)
        with mock.patch.multiple(host, initiators=lambda: [], _wait_for_disk=lambda *a: a,
                                 lock=lambda name: contextlib.suppress()):
            self.assertEqual(host.connect(a, "x", "6"), ("36", 99))
        self.assertEqual(made, [("x", 99, ["w1", "w2"])])

    def test_other_arrays_disks_at_the_same_lun_are_left_alone(self):
        live = {"sda": "3other", "sdb": "3ours", "sdc": "3ours"}
        scanned = {"sda": "3other", "sdb": "3previous", "sdc": "3ours"}
        dropped = []
        with mock.patch.multiple(
                host, _disks=lambda: [(70, d) for d in live], _identity=live.get,
                _scanned_identity=scanned.get, _drop=dropped.append,
                _scan=lambda lun: None, _multipathed=lambda: False), \
                mock.patch("os.path.exists", return_value=True):
            self.assertEqual(host._wait_for_disk("3ours", 70), "/dev/sdc")
        self.assertEqual(dropped, ["sdb"])

    def test_raids_that_dom0_started(self):
        with tempfile.TemporaryDirectory() as top:
            for path, text in (("sda/device/wwid", "naa.600a"), ("sdb/device/wwid", "naa.600b"),
                               ("sdb/sdb1/dev", "8:17"), ("dm-3/dm/uuid", "mpath-3600c")):
                os.makedirs(os.path.dirname("%s/%s" % (top, path)), exist_ok=True)
                with open("%s/%s" % (top, path), "w") as f:
                    f.write(text + "\n")
            for md, disk in (("md1", "sda"), ("md2", "sdb/sdb1"), ("md3", "dm-3")):
                os.makedirs("%s/%s/slaves" % (top, md))
                os.symlink("%s/%s" % (top, disk),
                           "%s/%s/slaves/%s" % (top, md, os.path.basename(disk)))
            found = glob.glob(top + "/md*/slaves/*")
            with mock.patch("glob.glob", lambda _: found):
                for wwns, raids in ((["600a"], ["md1"]), (["600b", "600c"], ["md2", "md3"]),
                                    (["600d", None], []), ([None, "600a"], ["md1"])):
                    self.assertEqual(host.raids(wwns), raids)

    def test_one_host_lets_go_of_a_disk_mapped_to_all(self):
        a = self.array([("x", "5", "g1", "G.*.*"), ("y", "6", "w1", "")])
        made = []
        a.unmap = lambda *args: made.append(args)
        for name in "xy":
            host._unmap(a, name, a.visible(["w1", "w2"])[name], ["w1", "w2"])
        self.assertEqual(made, [("x", ["w1", "w2"]), ("y", ["w1"])])

    def test_a_group_is_never_unmapped(self):
        a = self.array([])
        self.assertRaises(array.ArrayError, a.unmap, a.prefix + "x", ["G.*.*"])


class Metadata(unittest.TestCase):
    def setUp(self):
        # O_DIRECT needs a real filesystem, not tmpfs.
        self.file = tempfile.NamedTemporaryFile(dir="/var/tmp")
        self.addCleanup(self.file.close)
        self.file.truncate(meta.VOLUME_SIZE)
        self.meta = meta.Meta(self.file.name)
        self.doc = {"sr": {}, "vdis": {}, "leaked": [], "unsure": []}
        self.meta.format(self.doc)

    def add_disk(self, size=1 << 30, clean=True):
        rec = {"log": None, "segs": []}
        rec["log"] = self.meta.new_log(self.doc, size)
        self.meta.set_clean(rec["log"], clean)
        self.doc["unsure"].clear()
        self.doc["vdis"][str(uuid.uuid4())] = rec
        return rec["log"]

    def test_torn_commit_keeps_the_previous_document(self):
        self.doc["n"] = 1
        self.meta.commit(self.doc)
        self.doc["n"] = 2
        self.meta.commit(self.doc)
        with open(self.file.name, "r+b") as f:
            f.seek((self.meta.seq % 2) * meta.SLOT + meta.SECTOR + 3)
            f.write(b"\0\0\0")
        self.assertEqual(meta.Meta(self.file.name).load()["n"], 1)

    def test_second_writer_is_refused(self):
        other = meta.Meta(self.file.name)
        doc = other.load()
        self.meta.commit(self.doc)
        self.assertRaises(meta.MetaError, other.commit, doc)

    def test_logs_never_overlap_and_space_is_reused(self):
        logs = [self.add_disk(s << 40) for s in (1, 64, 2, 1)]
        spans = sorted((g["off"], g["off"] + self.meta.log_length(g["size"]))
                       for g in logs)
        for (_, end), (start, _) in zip(spans, spans[1:]):
            self.assertLessEqual(end, start)
        first = min(self.doc["vdis"], key=lambda k: self.doc["vdis"][k]["log"]["off"])
        gone = self.doc["vdis"].pop(first)["log"]
        self.assertEqual(self.add_disk(gone["size"])["off"], gone["off"])

    def test_reader_never_gets_a_document_older_than_its_start(self):
        for n in (1, 2):
            self.doc["n"] = n
            self.meta.commit(self.doc)
        reader, slots = meta.Meta(self.file.name), []
        real = reader._slot

        def slot(index):  # the older slot was read, then two commits happen
            slots.append(index)
            found = real(index)
            if len(slots) == 1:
                for n in (3, 4):
                    self.doc["n"] = n
                    self.meta.commit(self.doc)
            return None if len(slots) == 2 else found  # torn at that moment
        reader._slot = slot
        self.assertEqual(reader.load()["n"], 4)

    def test_unclean_log_means_everything_changed(self):
        item = self.add_disk()
        self.assertEqual(self.meta.bitmap(self.doc, item), 0)
        self.meta.set_clean(item, False)
        self.assertEqual(self.meta.bitmap(self.doc, item), (1 << 16384) - 1)
        self.assertEqual(self.meta.bitmap(self.doc, item, flushed=True), 0)
        self.doc["unsure"].append(item["off"])
        self.assertEqual(self.meta.bitmap(self.doc, item, flushed=True),
                         (1 << 16384) - 1)

    def test_xapi_bit_order(self):
        self.assertEqual(meta.xapi_bitmap(1 | 1 << 9, 16 * 65536), b"\x80\x40")

    def test_header_matches_the_real_cbt_tool(self):
        tool = os.environ.get("CBT_UTIL")
        if not tool:
            self.skipTest("set CBT_UTIL to blktap's cbt-util")
        import subprocess
        item = self.add_disk(clean=False)
        with tempfile.NamedTemporaryFile() as f:
            f.write(self.meta._read(item["off"], self.meta.log_length(item["size"])))
            f.flush()
            size, flag = [subprocess.check_output(
                [tool, "get", "-n", f.name, what], universal_newlines=True).strip()
                for what in ("-s", "-f")]
        self.assertEqual((size, flag), (str(1 << 30), "0"))


if __name__ == "__main__":
    unittest.main()
