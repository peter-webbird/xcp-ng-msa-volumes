"""Drives the installed plugin the way xapi does, on simulated hardware."""
import array
import glob
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

from lab import Lab, PluginError
from msavol import move, uses


class Case(unittest.TestCase):
    number = 0
    standard = False  # without the workarounds

    @classmethod
    def setUpClass(cls):
        cls.lab = Lab(cls.number)
        cls.addClassCleanup(cls.lab.close)
        if cls.standard:
            open(cls.lab.dir + "/standard", "w").close()
        cls.lab.setup_sr()

    def tracked(self):
        disk = self.lab.create()
        self.lab.vol("enable_cbt", disk)
        return disk, self.lab.vol("snapshot", disk)["key"]

    def held(self, call, action):
        """Runs action while call, in another thread, is held by a "slow-" hook."""
        lab, done = self.lab, []

        def run():
            try:
                done.append(call())
            except Exception as e:
                done.append(e)
        t = threading.Thread(target=run)
        t.start()
        while not os.path.exists(lab.dir + "/slow"):
            time.sleep(0.05)
        try:
            action()
        finally:
            os.unlink(lab.dir + "/slow")
            t.join()
        if isinstance(done[0], Exception):
            raise done[0]
        return done[0]

    def written_clone(self):
        """A clone with a 1 and a 2 in its second and third block."""
        lab = self.lab
        disk = lab.create()
        lab.plug("a", disk).write(1, 1)
        lab.unplug("a", disk)
        clone = lab.vol("clone", disk)["key"]
        lab.plug("a", clone).write(2, 2)
        lab.unplug("a", clone)
        return clone

    def during_copy(self, clone, action):
        with open(self.lab.dir + "/sim/hold-copies", "w") as hold:
            pass

        def act():
            try:
                action()
            finally:
                os.unlink(hold.name)
        return self.held(lambda: self.lab.vol(
            "resize", clone, crash="slow-copy_state", new_size=128 << 20), act)

    def refused(self, text, call, *args, **kwargs):
        with self.assertRaises(PluginError) as caught:
            call(*args, **kwargs)
        self.assertIn(text, str(caught.exception))


class Lifecycle(Case):
    number = 1

    def test_xcp_ng_9_connects_vms_through_nbd(self):
        lab = self.lab
        disk = lab.create()
        call = dict(uri="msa://%s/%s" % (lab.sr, disk), domain="1")
        for flag in (False, True):
            if flag:
                open(lab.dir + "/xcp-ng-9", "w").close()
            found = lab.call("a", "Datapath.attach", **call)["implementations"]
            st = lab.disk_state("a", disk)
            nbd = "nbd:unix:/run/blktap-control/nbd%d.%d:exportname=%s" % (
                st["pid"], st["minor"], disk)
            path = "%s/tapdev%d" % (lab.dir, st["minor"])
            self.assertEqual(found.pop(0), ["XenDisk", {
                "backend_type": "vbd3", "params": nbd if flag else path,
                "extra": {"vdi-uuid": lab.vol("stat", disk)["uuid"]}}])
            self.assertEqual(found, ([] if flag else [["BlockDevice", {"path": path}]]) +
                             [["Nbd", {"uri": nbd}]])
            lab.call("a", "Datapath.detach", **call)
        os.unlink(lab.dir + "/xcp-ng-9")
        lab.vol("destroy", disk)

    def test_equal_content_ids_mean_equal_data(self):
        lab = self.lab

        def content(key):
            return lab.vol("stat", key)["keys"].get("content_id")

        def snapshot(disk):  # as XAPI does it
            snap = lab.vol("snapshot", disk)["key"]
            lab.vol("set", snap, k="content_id", v=disk)
            return snap
        disk = lab.create()
        one, two = snapshot(disk), snapshot(disk)
        if self.standard:
            self.assertEqual(content(one), content(two))
            self.assertIsNone(content(disk))
        else:
            self.assertEqual([content(one), content(two)], [one, two])
            self.assertNotEqual(content(disk), content(disk))
            clone = lab.vol("clone", one)["key"]
            self.assertEqual(content(clone), one)
            lab.plug("b", clone)
            lab.unplug("b", clone)
            self.assertNotIn(content(clone), (one, content(clone)))
            # XAPI has copied a snapshot from another SR to the clone.
            lab.vol("set", clone, k="content_id", v="theirs")
            self.assertEqual(content(clone), "theirs")
            copy = snapshot(clone)
            lab.plug("b", clone)
            lab.unplug("b", clone)
            later = snapshot(clone)
            self.assertEqual([content(copy), content(later)], ["theirs", later])
            for key in (clone, copy, later):
                lab.vol("destroy", key)
        for key in (disk, one, two):
            lab.vol("destroy", key)

    def test_whole_life(self):
        lab = self.lab
        meta_only = set(lab.array_state())
        self.assertEqual(len(meta_only), 1)
        disk = lab.create()
        a = lab.plug("a", disk)
        shown = "%s/%%s/phy/%s/%s" % (lab.dir, lab.sr, lab.vol("stat", disk)["uuid"])
        self.assertEqual(os.readlink(shown % "a"), lab.disk_state("a", disk)["device"])
        for n in range(8):
            a.write(n, 1)
        snap = lab.vol("snapshot", disk)["key"]
        for n in range(4):
            a.write(n, 2)

        # live migration: attached on both hosts, active on one at a time
        uri = "msa://%s/%s" % (lab.sr, disk)
        lab.call("b", "Datapath.attach", uri=uri, domain="2")
        lab.call("a", "Datapath.deactivate", uri=uri, domain="1")
        lab.call("b", "Datapath.activate", uri=uri, domain="2")
        lab.call("a", "Datapath.detach", uri=uri, domain="1")
        b = lab.guest("b", disk)
        self.assertEqual([b.read(n) for n in range(8)], [2] * 4 + [1] * 4)
        self.assertEqual([os.path.islink(shown % h) for h in "ab"], [False, True])
        lab.unplug("b", disk, "2")
        self.assertFalse(os.path.islink(shown % "b"))

        self.assertEqual(lab.contents(snap, 8), [1] * 8)
        clone = lab.vol("clone", snap)["key"]
        self.assertEqual(lab.vol("stat", clone)["keys"].get("vdi-type"),
                         None if self.standard else "user")  # XAPI sets none for a clone
        for value in ("", "cbt_metadata"):
            lab.vol("set", clone, k="vdi-type", v=value)
            self.assertEqual(lab.vol("stat", clone)["keys"]["vdi-type"],
                             value or ("" if self.standard else "user"))
        lab.vol("unset", clone, k="vdi-type")
        c = lab.plug("a", clone)
        c.write(0, 3)
        lab.unplug("a", clone)
        self.assertEqual(lab.contents(clone, 2), [3, 1])
        self.assertEqual(lab.contents(snap, 2), [1, 1])

        listed = {v["key"]: v for v in lab.call("a", "SR.ls", sr=lab.sr)}
        self.assertEqual(set(listed), {disk, snap, clone})
        self.assertEqual(listed[snap]["read_write"], not self.standard)  # replicas inherit it
        s = lab.plug("a", snap)
        self.assertRaises(OSError, s.write, 0, 9)
        lab.unplug("a", snap)
        self.assertEqual(lab.contents(snap, 1), [1])
        self.assertLess(listed[disk]["physical_utilisation"], 32 << 20)
        for name, v in lab.array_state().items():
            self.assertEqual(v["priority"], "never-delete", name)
            # Writable disks stay mapped to all hosts, at one LUN.
            if not name.endswith("-meta"):
                self.assertEqual(set(v["maps"]), set() if name == lab.document()[
                    "vdis"][snap]["vol"] else {"a.*", "b.*"}, name)
                self.assertLess(len(set(v["maps"].values())), 2)

        # The array refuses to delete parents, so the driver has to wait.
        lab.vol("destroy", disk)
        lab.vol("destroy", disk)
        lab.vol("destroy", snap)
        self.assertEqual([v["key"] for v in lab.call("a", "SR.ls", sr=lab.sr)], [clone])
        self.assertEqual(len(lab.array_state()), 4)
        self.assertEqual(lab.contents(clone, 2), [3, 1])
        lab.vol("destroy", clone)
        self.assertEqual(set(lab.array_state()), meta_only)

    def test_metadata_fields_from_either_host(self):
        lab = self.lab
        disk = lab.create(5)  # rounded up to the array's 4 MiB
        lab.vol("set", disk, "b", k="vdi-type", v="user")
        lab.vol("set", disk, k="x", v="y")
        lab.vol("unset", disk, "b", k="x")
        lab.vol("set_name", disk, new_name="caf\u00e9")
        stat = lab.vol("stat", disk, "b")
        stat["keys"].pop("content_id", None)  # see wrong-content-id
        self.assertEqual((stat["name"], stat["keys"], stat["virtual_size"]),
                         ("caf\u00e9", {"vdi-type": "user"}, 8 << 20))
        lab.vol("resize", disk, new_size=100 << 20)
        self.assertEqual(lab.vol("stat", disk)["virtual_size"], 100 << 20)
        self.assertEqual(lab.contents(disk, 1600)[-1], 0)
        self.refused("cannot shrink", lab.vol, "resize", disk, new_size=4 << 20)
        lab.call("b", "SR.set_name", sr=lab.sr, new_name="renamed")
        self.assertEqual(lab.call("a", "SR.stat", sr=lab.sr)["name"], "renamed")
        lab.vol("destroy", disk)
        self.refused("Volume_does_not_exist", lab.vol, "stat", disk)

    def test_sr_guards(self):
        lab = self.lab
        disk = lab.create()
        self.refused("still has 1 disks", lab.call, "a", "SR.destroy", sr=lab.sr)
        lab.plug("b", disk)
        self.refused("still attached", lab.call, "b", "SR.detach", sr=lab.sr)
        lab.unplug("b", disk)
        lab.vol("destroy", disk)
        self.assertTrue(lab.call("a", "SR.probe", configuration=lab.conf)[0]["complete"])
        self.refused("cert_sha256=" + lab.pin, lab.call, "a", "SR.probe",
                     configuration=dict(lab.conf, cert_sha256="00"))
        self.refused("already has volumes", lab.call, "a", "SR.create", uuid=lab.sr,
                     name="", description="", configuration=lab.conf)
        full = dict(lab.conf, min_free_gib="9")
        lab.call("a", "SR.attach", configuration=full)
        self.refused("below min_free_gib", lab.create)
        lab.call("a", "SR.attach", configuration=lab.conf)

    def test_hand_made_mappings_are_left_alone(self):
        """As on a real array: other volumes, mapped to the whole host group."""
        lab = self.lab
        lab.api("create/volume/pool/A/size/8192/OtherLun")
        lab.api("map/volume/access/rw/lun/3/initiator/All%20Hosts.*.*/OtherLun")
        disk = lab.create()
        lab.plug("a", disk).write(0, 1)
        lab.unplug("a", disk)
        lab.vol("destroy", disk)
        lab.call("b", "SR.attach", configuration=lab.conf)
        self.assertEqual(lab.array_state()["OtherLun"]["maps"], {"All Hosts.*.*": 3})
        lab.api("unmap/volume/initiator/All%20Hosts.*.*/OtherLun")
        lab.api("delete/volumes/OtherLun")

    def test_zz_sr_goes_away_completely(self):
        lab = self.lab
        for h in "bab":
            lab.call(h, "SR.detach", sr=lab.sr)
        lab.call("a", "SR.attach", configuration=lab.conf)
        lab.call("a", "SR.destroy", sr=lab.sr)
        self.assertEqual(lab.array_state(), {})


class ExistingSRs(Case):
    number = 12

    def test_existing_srs_are_found(self):
        lab = self.lab
        disk = lab.create()
        lab.plug("a", disk).write(0, 7)
        lab.unplug("a", disk)
        name = lab.document()["sr"]["name"]
        conf = dict(lab.conf)
        del conf["sr_uuid"]

        def probe(**more):
            new, *srs = lab.call("b", "SR.probe", configuration=dict(conf, **more))
            self.assertNotIn("sr", new)
            for sr in srs:
                self.assertEqual(sr["configuration"]["sr_uuid"], sr["sr"]["uuid"])
            return {sr["sr"]["uuid"]: sr["sr"]["name"] for sr in srs}

        def mapped():
            return {n: v["maps"] for n, v in lab.array_state().items()}
        # A path appears after the SR was attached. To use it now would interrupt the SR.
        lab.call("b", "SR.detach", sr=lab.sr)
        paths = lab.hosts["b"]["initiators"]
        lab.hosts["b"]["initiators"] = paths[:1]
        lab.save_hosts()
        lab.call("b", "SR.attach", configuration=lab.conf)
        lab.hosts["b"]["initiators"] = paths
        lab.save_hosts()
        before = mapped()
        self.assertEqual(probe(), {lab.sr: name})
        self.assertEqual(mapped(), before)
        self.assertEqual(lab.contents(disk, 1, "b"), [7])  # still attached
        for h in "ab":
            lab.call(h, "SR.detach", sr=lab.sr)
        self.assertEqual(probe(), {lab.sr: name})
        self.assertEqual(mapped(), before)

        lab.api("create/volume/pool/A/size/8192/xvzzzz-meta")  # not formatted
        other = str(uuid.uuid4())
        lab.call("a", "SR.create", uuid=other, name="other", description="",
                 configuration=conf)
        self.assertEqual(probe(), {lab.sr: name, other: "other"})
        self.assertEqual(probe(sr_uuid=other), {other: "other"})
        self.refused(other, lab.call, "a", "SR.attach", configuration=conf)
        lab.call("a", "SR.attach", configuration=dict(conf, sr_uuid=other))
        lab.call("a", "SR.destroy", sr=other)
        self.refused("cannot be read", lab.call, "a", "SR.attach", configuration=conf)
        lab.api("delete/volumes/xvzzzz-meta")
        for h in "ab":
            self.assertEqual(lab.call(h, "SR.attach", configuration=conf), lab.sr)
        self.assertEqual(lab.contents(disk, 1), [7])
        lab.vol("destroy", disk)


class SharedDisks(Case):
    number = 14

    def shared(self):
        return self.lab.vol("create", name="Statefile for HA", description="",
                            size=4 << 20, sharable=True)["key"]

    def test_two_hosts_use_one_disk(self):
        lab = self.lab
        disk = self.shared()
        self.assertTrue(lab.vol("stat", disk)["sharable"])
        a, b = lab.plug("a", disk), lab.plug("b", disk)
        for n in range(20):
            a.write(1, n)
            b.write(2, n)
            self.assertEqual((b.read(1), a.read(2)), (n, n))
        lab.unplug("a", disk)
        b.write(1, 99)
        self.assertEqual(lab.contents(disk, 3, "a"), [0, 99, 19])
        self.refused("unshared", lab.vol, "enable_cbt", disk)
        clone = lab.vol("clone", disk)
        self.assertTrue(clone["sharable"])  # as xapi assumes
        lab.vol("destroy", clone["key"])
        self.refused("shared disk", lab.call, "b", "Data.mirror", domain="1",
                     uri="msa://%s/%s" % (lab.sr, disk), remote="nbd+unix:///x?socket=x")
        lab.plug("a", disk)
        lab.vol("destroy", disk)  # xapi allows that only if it has lost track of who uses it
        for host in "ab":
            self.assertRaises(FileNotFoundError, lab.disk_state, host, disk)

    def test_ha_disks_are_attached_at_boot(self):
        """Before xapi runs, also if the last shutdown was orderly."""
        lab = self.lab
        disk, other = self.shared(), lab.create()
        conf = [arg for item in lab.conf.items() for arg in ("--configuration",) + item]

        def attach():
            self.assertEqual(lab.static("b", "SR.attach", *conf), lab.sr)
            uri = lab.static("a", "Volume.stat", lab.sr, disk)["uri"][0]
            found = lab.static("b", "Datapath.attach", uri, "0")["implementations"]
            lab.static("b", "Datapath.activate", uri, "0")
            path = dict((k, v) for k, v in found)["BlockDevice"]["path"]
            self.assertTrue(os.path.exists(path))
            return uri, lab.guest("b", disk)

        uri, guest = attach()  # when HA is enabled
        kept = "%s/b/etc" % lab.dir
        self.assertEqual([os.stat(kept + "/" + f).st_mode & 0o777
                          for f in os.listdir(kept)], [0o600] * len(os.listdir(kept)))
        guest.write(5, 5)
        lab.plug("b", other)
        for orderly in (True, False):
            pids = [lab.disk_state("b", other)["pid"]]
            if orderly:
                lab.static("b", "Datapath.deactivate", uri, "0")
                lab.static("b", "Datapath.detach", uri, "0")
            else:
                pids.append(lab.disk_state("b", disk)["pid"])
            for pid in pids:
                os.kill(pid, 9)
            shutil.rmtree("%s/b/run" % lab.dir)
            open(lab.dir + "/no-xapi", "w").close()
            _, guest = attach()
            self.assertEqual(guest.read(5), 5)
            guest.write(6, 6)
            os.unlink(lab.dir + "/no-xapi")
            lab.call("b", "SR.attach", configuration=lab.conf)
            self.assertEqual(guest.read(6), 6)
            lab.plug("b", other)
        lab.unplug("b", other)
        lab.unplug("b", disk, "0")

    def test_backup_of_the_pools_metadata(self):
        """xe-backup-metadata and xe-restore-metadata know its disk by the uuid."""
        lab = self.lab

        def create(**more):
            return lab.vol("create", name="Pool Metadata Backup", description="",
                           size=4 << 20, sharable=False, **more)
        fixed = str(uuid.uuid5(uuid.UUID("e93e0639-2bdb-4a59-8b46-352b3f408c19"), lab.sr))
        self.refused("refused for this test", create, crash="no-create")
        first, second = create(), create()
        self.assertEqual(first["uuid"], fixed)
        self.assertEqual(second["uuid"], second["key"])
        snap = lab.vol("snapshot", first["key"])
        self.assertEqual(snap["uuid"], snap["key"])
        lab.vol("destroy", first["key"])
        self.assertEqual(create()["uuid"], fixed)


class ChangedBlocks(Case):
    number = 2

    def disk(self):
        disk = self.lab.create()
        self.lab.vol("enable_cbt", disk)
        self.assertTrue(self.lab.vol("stat", disk)["cbt_enabled"])
        return disk

    def test_exact_while_running_and_after_moving(self):
        lab = self.lab
        before = lab.array_state()
        disk = self.disk()
        guest = lab.plug("b", disk)  # the master is the other host
        guest.write(1, 1)
        s1 = lab.vol("snapshot", disk)["key"]
        guest.write(2, 1)
        guest.write(1023, 1)
        self.assertEqual(lab.changed(s1, disk), {2, 1023})
        s2 = lab.vol("snapshot", disk, "b")["key"]
        self.assertEqual(lab.changed(s1, s2, host="b"), {2, 1023})
        guest.write(3, 1)
        self.assertEqual(lab.changed(s2, disk), {3})
        lab.unplug("b", disk)
        guest = lab.plug("a", disk)
        guest.write(4, 1)
        self.assertEqual(lab.changed(s2, disk), {3, 4})
        lab.unplug("a", disk)
        self.assertEqual(lab.changed(s1, disk), {2, 3, 4, 1023})
        s3 = lab.vol("snapshot", disk)["key"]
        self.assertEqual(lab.changed(s2, s3), {3, 4})
        self.assertEqual(lab.changed(s3, disk), set())

        # What backup tools do once they have read a snapshot.
        lab.vol("data_destroy", s2)
        self.assertEqual(lab.changed(s2, s3), {3, 4})
        self.assertEqual(lab.vol("stat", s2)["key"], s2)
        self.refused("data was destroyed", lab.vol, "clone", s2)
        # A missing middle snapshot must not lose its changes.
        lab.vol("destroy", s2)
        self.assertEqual(lab.changed(s1, s3), {2, 3, 4, 1023})
        lab.vol("destroy", s1)
        self.refused("no change history", lab.changed, s1, s3)
        lab.vol("disable_cbt", disk)
        self.refused("no change history", lab.changed, s3, disk)
        lab.vol("destroy", disk)
        lab.vol("destroy", s3)
        self.assertEqual(set(lab.array_state()), set(before))

    def test_halted_replica_reports_no_change(self):
        """Otherwise Xen Orchestra starts a new full copy every time."""
        lab = self.lab
        disk = self.disk()
        lab.plug("a", disk).write(7, 7)
        lab.unplug("a", disk)
        snap = lab.vol("snapshot", disk)["key"]
        self.assertEqual(lab.changed(snap, disk), set())
        lab.plug("a", disk)
        self.assertEqual(lab.changed(snap, disk), set())
        lab.unplug("a", disk)
        self.assertEqual(lab.changed(snap, disk), set())

    def test_enable_disable_on_a_running_disk(self):
        lab = self.lab
        disk = lab.create()
        guest = lab.plug("b", disk)
        guest.write(0, 1)
        lab.vol("enable_cbt", disk)
        snap = lab.vol("snapshot", disk)["key"]
        guest.write(5, 1)
        self.assertEqual(lab.changed(snap, disk), {5})
        lab.vol("disable_cbt", disk)
        guest.write(6, 1)
        lab.vol("enable_cbt", disk)
        self.refused("no change history", lab.changed, snap, disk)
        lab.unplug("b", disk)
        self.assertEqual(lab.contents(disk, 8), [1, 0, 0, 0, 0, 1, 1, 0])

    def test_writes_racing_with_snapshots_are_never_missed(self):
        lab = self.lab
        disk = self.disk()
        guest = lab.plug("b", disk)
        stop, written = threading.Event(), []

        def hammer():
            n = 0
            while not stop.is_set():
                n += 1
                guest.write(n * 37 % 256, n % 251 + 1)
            written.append(n)
        t = threading.Thread(target=hammer)
        t.start()
        try:
            snaps = [lab.vol("snapshot", disk)["key"] for _ in range(4)]
        finally:
            stop.set()
            t.join()
        self.assertGreater(written[0], 100)
        lab.unplug("b", disk)
        points = snaps + [disk]
        data = [lab.contents(p, 256) for p in points]
        for i in range(len(points) - 1):
            differ = {n for n in range(256) if data[i][n] != data[i + 1][n]}
            self.assertLessEqual(differ, lab.changed(points[i], points[i + 1]))


class Races(Case):
    number = 4

    def test_guest_keeps_writing_while_the_array_is_slow(self):
        lab = self.lab
        disk, s0 = self.tracked()
        guest = lab.plug("b", disk)
        guest.write(1, 1)
        took = []

        def write():
            started = time.time()
            guest.write(5, 5)
            took.append(time.time() - started)
        s1 = self.held(lambda: lab.vol("snapshot", disk, crash="slow-snapshot"),
                       write)["key"]
        self.assertLess(took[0], 0.5)
        self.assertEqual(lab.changed(s1, disk), {5})
        self.assertEqual(lab.changed(s0, s1), {1, 5})  # 5 is one too many: fine
        guest.write(6, 6)
        s2 = lab.vol("snapshot", disk)["key"]
        self.assertEqual(lab.changed(s1, s2), {5, 6})
        self.assertEqual(lab.changed(s2, disk), set())
        lab.unplug("b", disk)
        self.assertEqual(lab.contents(s1, 6), [0, 1, 0, 0, 0, 0])

    def test_disk_opened_while_an_unreachable_host_is_skipped(self):
        """The host has read which log to use, but not marked it yet. The master
        gets no answer from it, and sees that nobody uses the old log."""
        lab = self.lab
        disk, s0 = self.tracked()
        uri, snaps = "msa://%s/%s" % (lab.sr, disk), []
        lab.call("b", "Datapath.attach", uri=uri, domain="1")

        def snapshot():
            lab.hosts["b"]["down"] = True
            lab.save_hosts()
            try:
                snaps.append(lab.vol("snapshot", disk)["key"])
            finally:
                del lab.hosts["b"]["down"]
                lab.save_hosts()
        self.held(lambda: lab.call("b", "Datapath.activate", uri=uri, domain="1",
                                   crash="slow-load"), snapshot)
        lab.guest("b", disk).write(5, 5)
        self.assertEqual(lab.changed(snaps[0], disk), {5})
        lab.unplug("b", disk)

    def test_host_killed_while_its_guest_is_paused(self):
        lab = self.lab
        disk, s0 = self.tracked()
        guest = lab.plug("b", disk)
        guest.write(1, 1)
        s1 = lab.vol("snapshot", disk, crash="host-tap_unpause")["key"]
        self.assertTrue(lab.disk_state("b", disk)["paused"])
        started = time.time()
        guest.write(2, 2)  # blocks until the watchdog resumes the disk
        self.assertLess(time.time() - started, 30)
        self.assertIn(2, lab.changed(s1, disk))
        s2 = lab.vol("snapshot", disk)["key"]
        guest.write(3, 3)
        self.assertEqual(lab.changed(s2, disk), {3})
        lab.unplug("b", disk)

    def test_master_dies_before_the_log_switch(self):
        lab = self.lab
        disk = lab.create()  # its first snapshot is when nothing else needs the log
        lab.vol("enable_cbt", disk)
        guest = lab.plug("b", disk)
        self.assertRaises(PluginError, lab.vol, "snapshot", disk, crash="ask-switch")
        # No other disk may be given the log that is still open.
        self.assertIn(lab.disk_state("b", disk)["log"]["off"],
                      [g["off"] for g in lab.document()["leaked"]])
        guest.write(1, 1)
        snap = lab.vol("snapshot", disk)["key"]
        guest.write(2, 2)
        self.assertEqual(lab.changed(snap, disk), {2})
        lab.unplug("b", disk)

    def test_interrupted_delete_does_not_leave_an_untracked_disk(self):
        lab = self.lab
        disk, s0 = self.tracked()
        self.assertRaises(PluginError, lab.vol, "destroy", disk, crash="ask-switch")
        self.assertNotIn(disk, {v["key"] for v in lab.call("a", "SR.ls", sr=lab.sr)})
        lab.vol("destroy", disk)
        lab.vol("destroy", s0)
        self.assertNotIn(disk, lab.document()["vdis"])


class Growth(Case):
    number = 5

    def test_history_survives_growing(self):
        lab = self.lab
        disk, s0 = self.tracked()
        lab.plug("a", disk).write(1, 1)
        lab.unplug("a", disk)
        lab.vol("resize", disk, new_size=128 << 20)
        lab.vol("resize", disk, new_size=192 << 20)
        guest = lab.plug("b", disk)
        guest.write(2, 2)
        guest.write(3071, 3)
        self.assertEqual(lab.changed(s0, disk, size=192 << 20), {1, 2, 3071})
        s1 = lab.vol("snapshot", disk)["key"]
        self.assertEqual(lab.changed(s0, s1, size=192 << 20), {1, 2, 3071})
        lab.unplug("b", disk)
        lab.vol("resize", disk, new_size=256 << 20)
        guest = lab.plug("a", disk)
        guest.write(4095, 4)
        self.assertEqual(lab.changed(s0, disk, size=256 << 20), {1, 2, 3071, 4095})
        # up to a snapshot from before the last resize: its own size
        self.assertEqual(lab.changed(s0, s1, size=192 << 20), {1, 2, 3071})
        os.kill(guest.pid, 9)
        time.sleep(0.2)
        lab.unplug("a", disk)
        self.assertEqual(lab.changed(s1, disk, size=256 << 20), set(range(4096)))
        lab.vol("destroy", s0)
        self.assertEqual(lab.changed(s1, disk, size=256 << 20), set(range(4096)))

    def test_interrupted_resize_can_be_retried(self):
        lab = self.lab
        disk, s0 = self.tracked()
        lab.plug("a", disk).write(1, 1)
        lab.unplug("a", disk)
        s1 = lab.vol("snapshot", disk)["key"]
        self.assertRaises(PluginError, lab.vol, "resize", disk, crash="new_log",
                          new_size=128 << 20)
        self.assertEqual(lab.changed(s0, s1), {1})  # history not overwritten
        self.assertRaises(PluginError, lab.vol, "resize", disk, crash="expand",
                          new_size=128 << 20)
        self.assertEqual(lab.vol("stat", disk)["virtual_size"], 64 << 20)
        s1 = lab.vol("snapshot", disk)["key"]
        self.assertEqual(lab.vol("stat", disk)["virtual_size"], 128 << 20)
        self.assertEqual(lab.changed(s1, disk, size=128 << 20), set())
        lab.plug("a", disk)  # the log must cover what the array already made
        self.assertEqual(lab.disk_state("a", disk)["log"]["size"], 128 << 20)
        lab.unplug("a", disk)
        lab.vol("resize", disk, new_size=128 << 20)
        s2 = lab.vol("snapshot", disk)["key"]
        guest = lab.plug("a", disk)
        guest.write(2047, 1)
        self.assertEqual(lab.changed(s2, disk, size=128 << 20), {2047})
        lab.unplug("a", disk)


class CloneGrowth(Case):
    number = 6

    def test_clone_can_grow(self):
        lab = self.lab
        others = {v["key"] for v in lab.call("a", "SR.ls", sr=lab.sr)}
        before = set(lab.array_state())
        disk = lab.create()
        lab.plug("a", disk).write(1, 1)
        lab.unplug("a", disk)
        clone = lab.vol("clone", disk)["key"]
        lab.vol("enable_cbt", clone)
        s0 = lab.vol("snapshot", clone)["key"]
        guest = lab.plug("b", clone)
        guest.write(2, 2)
        lab.unplug("b", clone)
        lab.vol("resize", clone, new_size=128 << 20)
        self.assertEqual(lab.vol("stat", clone)["virtual_size"], 128 << 20)
        self.assertEqual(lab.vol("stat", s0)["virtual_size"], 64 << 20)
        # On the array it is still a snapshot of the old, now hidden volume.
        self.assertNotEqual(lab.document()["vdis"][s0]["parent"], clone)
        guest = lab.plug("b", clone)
        guest.write(2047, 3)
        self.assertEqual([guest.read(n) for n in (0, 1, 2, 1024, 2047)],
                         [0, 1, 2, 0, 3])
        self.assertEqual(lab.changed(s0, clone, size=128 << 20), {2, 2047})
        lab.unplug("b", clone)
        self.assertEqual(lab.contents(s0, 3), [0, 1, 0])
        self.assertEqual(lab.contents(disk, 3), [0, 1, 0])
        listed = {v["key"]: v for v in lab.call("a", "SR.ls", sr=lab.sr)}
        self.assertEqual(set(listed) - others, {disk, clone, s0})
        self.assertLess(listed[clone]["physical_utilisation"], 32 << 20)
        s1 = lab.vol("snapshot", clone)["key"]  # of the new volume now
        lab.vol("resize", clone, new_size=192 << 20)  # a base volume by now
        for key in (disk, s0, clone, s1):
            lab.vol("destroy", key)
        self.assertEqual(set(lab.array_state()), before)

    def test_a_failed_copy_changes_nothing(self):
        lab = self.lab
        clone = self.written_clone()
        volumes = set(lab.array_state())
        with open(lab.dir + "/sim/fail-copies", "w") as fail:
            pass
        self.refused("could not copy", lab.vol, "resize", clone, new_size=128 << 20)
        os.unlink(fail.name)
        self.assertEqual(set(lab.array_state()), volumes)
        self.assertEqual(lab.vol("stat", clone)["virtual_size"], 64 << 20)
        self.assertEqual(lab.contents(clone, 3), [0, 1, 2])


class CopyRaces(Case):
    number = 7

    def test_interrupted_growth_of_a_clone(self):
        lab = self.lab
        clone = self.written_clone()
        volumes = set(lab.array_state())
        # just after it started, while it runs, and between its end and the swap
        for crash in ("copy", "copy_state", "protect"):
            hold = lab.dir + "/sim/hold-copies"
            if crash != "protect":
                open(hold, "w").close()
            self.assertRaises(PluginError, lab.vol, "resize", clone, crash=crash,
                              new_size=128 << 20)
            self.assertEqual(len(lab.array_state()), len(volumes) + 1)
            lab.vol("destroy", lab.create())  # another disk's cleanup
            self.assertEqual(len(lab.array_state()), len(volumes) + 1)
            lab.plug("a", clone).write(3, 3)  # gives up the copy, also a running one
            lab.unplug("a", clone)
            self.assertEqual(set(lab.array_state()), volumes)
            if crash != "protect":
                os.unlink(hold)

        def use():
            lab.call("a", "SR.attach", configuration=lab.conf)  # toolstack restart
            lab.vol("destroy", lab.create())
        self.during_copy(clone, use)
        self.assertEqual(lab.vol("stat", clone)["virtual_size"], 128 << 20)
        self.assertEqual(lab.contents(clone, 4), [0, 1, 2, 3])

    def test_no_write_is_lost_to_a_copy(self):
        lab = self.lab
        clone = self.written_clone()
        volumes = set(lab.array_state())
        # xapi restarted and started the VM before the resize got this far
        lab.plug("b", clone)
        self.refused("in use", lab.vol, "resize", clone, new_size=128 << 20)
        lab.unplug("b", clone)
        lab.hosts["b"]["down"] = True
        lab.save_hosts()
        try:
            self.refused("did not answer", lab.vol, "resize", clone,
                         new_size=128 << 20)
        finally:
            del lab.hosts["b"]["down"]
            lab.save_hosts()

        def start_vm():  # and that gives up the copy
            guest = lab.plug("b", clone)
            guest.write(4, 4)
            lab.unplug("b", clone)
        self.refused("could not copy", self.during_copy, clone, start_vm)
        self.assertEqual(lab.contents(clone, 5), [0, 1, 2, 0, 4])
        self.assertEqual(lab.vol("stat", clone)["virtual_size"], 64 << 20)
        lab.vol("destroy", lab.create())
        self.assertEqual(set(lab.array_state()), volumes)


class Other:
    """A disk on another SR, behind an NBD server."""

    def __init__(self, path, size):
        self.data = bytearray(size)
        self.delay = 0
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(path)
        self.listener.listen(1)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        self.conn = self.listener.accept()[0]
        try:
            move.serve(self.conn, len(self.data), lambda name: None, self._write,
                       lambda: None)
        except (OSError, move.host.HostError):
            pass

    def _write(self, offset, data):
        time.sleep(self.delay)
        self.data[offset:offset + len(data)] = data


class MoveOut(Case):
    """The calls that xapi makes to move a running VM's disk to another SR."""
    XAPI = "u0_mirror_vbd_1_xvda"  # the domain that it attaches the disk to

    def start(self, disk):
        """Returns the other disk and what xapi asks the progress of."""
        lab = self.lab
        open(lab.dir + "/task-1", "w").close()
        path = "%s/nbd-%s" % (lab.dir, disk[:8])
        other = Other(path, 64 << 20)
        self.uri = "msa://%s/%s" % (lab.sr, disk)
        os.makedirs(lab.dir + "/xapi/storage-dps", exist_ok=True)
        open(lab.dir + "/xapi/storage-dps/mirror_vbd-1-xvda", "w").close()
        for name in ("send", "recv"):
            with open("%s/storage_mirrors_%s.json" % (lab.dir, name), "w") as f:
                json.dump({"%s/%s" % (lab.sr, disk): {}}, f)
        lab.call("a", "Datapath.attach", uri=self.uri, domain=self.XAPI)
        return other, lab.call("a", "Data.mirror", uri=self.uri, domain="1",
                               remote="nbd+unix:///x?socket=" + path)

    def wait(self, operation):
        while True:
            st = self.lab.call("a", "Data.stat", operation=operation)
            if st["complete"] or st["failed"]:
                return st

    def detach(self, domain):
        self.lab.call("a", "Datapath.detach", uri=self.uri, domain=domain)

    def closed(self):
        """The disks of which xapi was asked to close the copy"""
        try:
            with open(self.lab.dir + "/closed") as f:
                return f.read().split()
        except FileNotFoundError:
            return []

    def stop_vm(self):
        self.lab.call("a", "Datapath.deactivate", uri=self.uri, domain="1")

    def end(self):
        self.detach("1")
        os.unlink(self.lab.dir + "/task-1")


class MovesOut(MoveOut):
    number = 8

    def test_move(self):
        lab = self.lab
        disk = lab.create()
        guest = lab.plug("a", disk)
        expected = [0] * 1024
        stop = threading.Event()

        def write():
            while not stop.is_set():
                block, value = random.randrange(1000), random.randrange(256)
                guest.write(block, value)
                expected[block] = value
        for n in range(0, 1000, 3):
            guest.write(n, 7)
            expected[n] = 7
        writer = threading.Thread(target=write)
        writer.start()
        other, operation = self.start(disk)
        other.delay = 0.005
        time.sleep(3)  # several rounds
        stop.set()
        writer.join()
        self.assertEqual(self.wait(operation)["failed"], False)
        self.detach(self.XAPI)  # xapi does this first
        self.assertNotIn(disk, self.closed())  # the VM still writes
        for n in range(1000, 1010):  # not copied before the VM stops
            guest.write(n, 9)
            expected[n] = 9
        self.stop_vm()
        self.assertEqual([other.data[n << 16] for n in range(1024)], expected)
        self.end()
        self.assertEqual(lab.contents(disk, 1024), expected)
        left = os.listdir(lab.dir + "/a/run") + os.listdir("%s/a/run/%s" % (
            lab.dir, lab.sr))
        self.assertEqual([f for f in left if disk in f], [disk + ".move"])

    def test_given_up_after_the_copy_was_complete(self):
        """Xapi does not say so. What the VM does later must not fail for it."""
        lab = self.lab
        disk = lab.create()
        guest = lab.plug("a", disk)
        for again in (True, False):
            other, operation = self.start(disk)
            self.assertTrue(self.wait(operation)["complete"])
            self.detach(self.XAPI)
            os.unlink("%s/nbd-%s" % (lab.dir, disk[:8]))
            guest.write(1, 1)
            if not again:
                other.conn.shutdown(socket.SHUT_RDWR)
        os.rename(lab.dir + "/task-1", lab.dir + "/task-2")  # moves another disk
        guest.write(2, 2)
        lab.unplug("a", disk)
        self.assertEqual(lab.contents(disk, 3), [0, 1, 2])

        guest = lab.plug("a", disk)
        _, operation = self.start(disk)
        self.assertTrue(self.wait(operation)["complete"])
        self.detach(self.XAPI)
        for name in ("/task-1", "/task-2"):
            os.unlink(lab.dir + name)
        lab.vol("enable_cbt", disk)
        snap = lab.vol("snapshot", disk)["key"]
        guest.write(3, 3)
        self.assertEqual(lab.changed(snap, disk), {3})
        lab.unplug("a", disk)

    def test_disk_of_a_vm_that_is_off(self):
        """Xapi attaches the disk, but does not activate it."""
        lab = self.lab
        disk = lab.create()
        guest = lab.plug("a", disk)
        expected = [n % 251 for n in range(1024)]
        for n in range(1024):
            guest.write(n, expected[n])
        lab.unplug("a", disk)
        other, operation = self.start(disk)
        self.assertEqual(self.wait(operation), {
            "failed": False, "complete": True, "progress": 1.0})
        self.assertNotIn(disk, self.closed())
        self.detach(self.XAPI)
        self.assertEqual(self.closed().count(disk), 0 if self.standard else 1)
        self.assertEqual([other.data[n << 16] for n in range(1024)], expected)
        self.assertEqual(lab.contents(disk, 1024), expected)
        os.unlink("%s/nbd-%s" % (lab.dir, disk[:8]))

        # Xapi must give up the move then, or it deletes the new disk when it restarts.
        for problem, error in () if self.standard else (
                ("no-xapi", "not running"), ("close-fails", "did not close")):
            _, operation = self.start(disk)
            self.assertTrue(self.wait(operation)["complete"])
            open("%s/%s" % (lab.dir, problem), "w").close()
            self.refused(error, self.detach, self.XAPI)
            self.detach(self.XAPI)  # xapi does this to give up
            os.unlink("%s/%s" % (lab.dir, problem))
            self.assertFalse(os.path.exists("%s/a/run/%s/%s.json" % (
                lab.dir, lab.sr, disk)))
            os.unlink("%s/nbd-%s" % (lab.dir, disk[:8]))
        # Nor may it succeed if xapi was not asked, as dom0 has read the disk meanwhile.
        _, operation = self.start(disk)
        self.assertTrue(self.wait(operation)["complete"])
        lab.plug("a", disk, "u0_copy")
        self.refused("lacks", lab.unplug, "a", disk, "u0_copy")
        self.refused("opened during", self.detach, self.XAPI)
        with open(lab.dir + "/a.log") as f:
            self.assertIn("given up: %s was opened during" % disk, f.read())
        os.unlink("%s/nbd-%s" % (lab.dir, disk[:8]))
        self.assertEqual(lab.contents(disk, 1024), expected)
        closed = self.closed().count(disk)

        for stopped in (False, True):  # should the VM start nevertheless
            other, operation = self.start(disk)
            other.delay = 1  # 64 MiB, 8 at once, so 8 seconds
            time.sleep(1)
            guest = lab.plug("a", disk)
            guest.write(1, 77)
            if stopped:
                lab.unplug("a", disk)
            self.assertTrue(self.wait(operation)["failed"])
            if not stopped:
                lab.unplug("a", disk)
            self.detach(self.XAPI)
            os.unlink("%s/nbd-%s" % (lab.dir, disk[:8]))
        self.assertEqual(self.closed().count(disk), closed)

    def test_given_up(self):
        lab = self.lab
        disk = lab.create()
        guest = lab.plug("a", disk)
        guest.write(0, 0xff)
        for connected in (True, False):
            other, operation = self.start(disk)
            other.delay = 20  # a copy that is not complete
            if connected:
                time.sleep(1)
            self.detach(self.XAPI)
            self.assertTrue(self.wait(operation)["failed"])
            os.unlink("%s/nbd-%s" % (lab.dir, disk[:8]))
            guest.write(1, 1)
        lab.vol("enable_cbt", disk)
        snap = lab.vol("snapshot", disk)["key"]
        guest.write(2, 2)
        self.assertEqual(lab.changed(snap, disk), {2})
        self.refused("tracked", self.lost, disk)
        lab.unplug("a", disk)

    def lost(self, disk):
        """xapi refuses to move a tracked disk; so does the driver."""
        _, operation = self.start(disk)
        st = self.wait(operation)
        self.detach(self.XAPI)
        self.assertTrue(st["failed"])
        raise PluginError("tracked")


class BrokenMovesOut(MoveOut):
    number = 10

    def test_a_move_that_fails_at_the_end_stops_xapi(self):
        lab = self.lab
        for how in ("closed", "hangs", "rebooted", "rebooted, detached"):
            disk = lab.create()
            guest = lab.plug("a", disk)
            guest.write(1, 1)
            other, operation = self.start(disk)
            self.assertTrue(self.wait(operation)["complete"])
            if how == "closed":
                other.conn.shutdown(socket.SHUT_RDWR)
            elif how == "hangs":
                other.delay = 20
            elif how == "rebooted":
                lab.unplug("a", disk)
                guest = lab.plug("a", disk)
                self.assertTrue(self.wait(operation)["failed"])
            else:
                self.stop_vm()
                self.detach(self.XAPI)
                self.detach("1")
                guest = lab.plug("a", disk)
            self.detach(self.XAPI)
            guest.write(2, 2)
            self.refused("lacks the last changes", self.stop_vm)
            self.assertFalse(os.path.exists("%s/a/run/%s/%s.json" % (
                lab.dir, lab.sr, disk)))  # xapi may not call detach now
            self.stop_vm()
            self.end()
            self.assertEqual(lab.contents(disk, 3), [0, 1, 2])


class MoveIn(Case):
    """The calls that xapi makes to move a running VM's disk here from an SR with an
    older driver."""
    SIZE = 8 << 20

    def call(self, method, disk, domain):
        return self.lab.call("b", "Datapath." + method, domain=domain,
                             uri="msa://%s/%s" % (self.lab.sr, disk))

    def start(self, base_of=None, connect=lambda sock: move.Client(sock, b"")):
        """Returns the two disks, the snapshot, and a connection for the VM's writes."""
        self.bye = move.REQUEST.pack(0x25609513, 0, move.DISCONNECT, bytes(8), 0, 0)
        lab = self.lab
        leaf = lab.create(8)
        dummy = lab.vol("snapshot", leaf)["key"]
        self.call("attach", leaf, "MIR123abc")
        self.call("activate", leaf, "MIR123abc")
        base = lab.vol("clone", base_of)["key"] if base_of else lab.create(8)
        path = self.call("import_activate", leaf, "MIR123abc")
        ours, theirs = socket.socketpair()
        with theirs, socket.socket(socket.AF_UNIX) as s:
            s.connect(path)
            s.sendmsg([b"dp"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                 array.array("i", [theirs.fileno()]))])
        return leaf, base, dummy, connect(ours)

    def copier(self, base, connecting=lambda: None):
        for method in ("attach", "activate", "attach"):  # xapi asks twice
            reply = self.call(method, base, "CP123abc")
        uri = dict(reply["implementations"])["Nbd"]["uri"].split(":")
        sock = socket.socket(socket.AF_UNIX)
        sock.connect(uri[2])
        connecting()
        return move.Client(sock, uri[3].split("=")[1].encode())

    def end(self, disk, domain):
        self.call("deactivate", disk, domain)
        self.call("detach", disk, domain)

    def closed(self, *disks):
        deadline = time.time() + 30  # it runs several programs, on a busy machine
        while [d for d in disks if os.path.exists("%s/b/run/%s/%s.json" % (
                self.lab.dir, self.lab.sr, d))]:
            self.assertLess(time.time(), deadline)
            time.sleep(0.1)

    def not_usable(self, disk, host="a"):
        self.refused("not moved here completely", self.lab.plug, host, disk)
        self.lab.unplug(host, disk)


class MovesIn(MoveIn):
    number = 9

    def read(self, disk):
        self.lab.plug("a", disk)
        with open(self.lab.disk_state("a", disk)["device"], "rb", 0) as f:
            subprocess.check_call(["blockdev", "--flushbufs", f.name])
            data = f.read(self.SIZE)
        self.lab.unplug("a", disk)
        return data

    def test_move(self):
        """Once to a blank disk, once to a clone that has most of it already."""
        lab, rng = self.lab, random.Random(4)
        old = bytearray(b"".join(bytes([rng.randrange(1, 256)]) * 512
                                 for _ in range(self.SIZE // 512)))
        before = None
        for turn in range(2):
            leaf, base, dummy, vm = self.start(before)
            expected, recent = bytearray(old), []

            def write():
                offset = rng.randrange(self.SIZE // 512) * 512
                length = min(rng.choice([1, 1, 2, 8, 300]) * 512, self.SIZE - offset)
                data = bytes([rng.randrange(256)]) * length
                # Which of two writes at the same time wins is anyone's guess.
                if any(o < offset + length and offset < o + n for o, n in recent):
                    vm.settle()
                recent[:] = recent[1 - move.REQUESTS:] + [(offset, length)]
                vm.write(offset, data)
                expected[offset:offset + length] = data
            for _ in range(50):  # before the other connection is there
                write()
            vm.settle()
            # The snapshot on the other side pauses its tapdisk, which reconnects.
            vm.sock.sendall(self.bye)
            vm = move.Client(vm.sock, b"")
            copier = self.copier(base)
            for offset in range(0, self.SIZE, 256 << 10):
                part = old[offset:offset + (256 << 10)]
                if turn == 0 or rng.random() < 0.1:
                    copier.write(offset, part)
                write()
            copier.settle()
            copier.sock.close()
            self.end(base, "CP123abc")
            for _ in range(50):
                write()
            vm.settle()
            vm.sock.sendall(self.bye)
            vm.sock.close()
            self.refused("not received completely", lab.vol, "compose", leaf, key2=base)
            self.end(leaf, "MIR123abc")
            self.not_usable(leaf)
            self.refused("not received completely", lab.vol, "compose", leaf, key2=dummy)
            lab.vol("compose", leaf, key2=base)
            volumes = set(lab.array_state())
            lab.vol("destroy", dummy)  # the VM waits, so the array's part comes later
            self.assertEqual(set(lab.array_state()), volumes)
            for _ in range(200):
                if len(lab.array_state()) == len(volumes) - 2:
                    break
                time.sleep(0.1)
            self.assertEqual(len(lab.array_state()), len(volumes) - 2)
            self.assertEqual(self.read(leaf), expected)
            old, before = expected, leaf
        listed = {v["key"] for v in lab.call("a", "SR.ls", sr=lab.sr)}
        self.assertNotIn(base, listed)


class BrokenMovesIn(MoveIn):
    number = 11

    def test_an_incomplete_disk_is_never_used(self):
        lab = self.lab
        for how in ("killed", "disconnected", "silent", "master is gone"):
            volumes = set(lab.array_state())
            leaf, base, dummy, vm = self.start()
            vm.write(0, bytes(512))
            vm.settle()
            copier = self.copier(base)
            copier.write(0, bytes(4096))
            copier.settle()
            self.end(base, "CP123abc")
            if how == "killed":
                with open("%s/b/run/%s/%s.move" % (lab.dir, lab.sr, leaf)) as f:
                    os.kill(json.load(f)["pid"], 9)
            elif how == "disconnected":  # its tapdisk says goodbye, if it can
                vm.sock.close()
            if how == "master is gone":
                vm.sock.sendall(self.bye)
                lab.hosts["a"]["down"] = True
                lab.save_hosts()
                self.call("deactivate", leaf, "MIR123abc")
                self.refused("HOST_OFFLINE", self.call, "detach", leaf, "MIR123abc")
                del lab.hosts["a"]["down"]
                lab.save_hosts()
                self.not_usable(leaf, "b")
            else:
                self.end(leaf, "MIR123abc")
            self.refused("not received completely", lab.vol, "compose", leaf, key2=base)
            self.not_usable(leaf)
            self.refused("not moved here completely", lab.vol, "snapshot", leaf)
            for disk in (dummy, leaf, base):
                lab.vol("destroy", disk)
            self.assertEqual(set(lab.array_state()), volumes)


class ForgottenMovesIn(MoveIn):
    number = 17

    def test_xapi_does_not_close_the_disks(self):
        lab = self.lab
        volumes = set(lab.array_state())
        disks, pids = [], []

        def begin():
            leaf, base, dummy, vm = self.start()
            copier = self.copier(base)
            copier.write(0, bytes(4096))
            copier.settle()
            disks.extend([dummy, leaf, base])
            pids.extend(lab.disk_state("b", d)["pid"] for d in (leaf, base))
            return leaf, base, vm, copier
        leaf, base, vm, copier = begin()
        vm.sock.close()
        self.closed(leaf, base)
        leaf, base, vm, copier = begin()
        self.end(leaf, "MIR123abc")  # but not the base
        self.closed(leaf, base)
        leaf, base, vm, copier = begin()
        # Another disk of the same VM can get the same names.
        leaf2, base2, dummy, vm2 = self.start()
        self.refused("several disks", self.copier, base2)
        self.end(base2, "CP123abc")
        vm2.sock.close()
        self.closed(leaf2)
        disks.extend([dummy, leaf2, base2])
        time.sleep(2)  # the first one's base stays open
        self.assertIn("move-" + leaf, lab.disk_state("b", base)["domains"])
        copier.write(0, bytes(4096))
        copier.settle()
        vm.write(0, bytes(512))
        vm.settle()
        # If the connection ends well, only xapi could know whether the move goes on.
        vm.sock.sendall(self.bye)
        vm.sock.close()
        new, new_base, vm, copier = begin()  # it uses the same names again
        self.closed(leaf, base)
        copier.write(4096, bytes(4096))
        copier.settle()
        vm.write(0, bytes(512))
        vm.settle()
        vm.sock.sendall(self.bye)
        vm.sock.close()
        self.call("deactivate", new, "MIR123abc")
        path = "%s/b/run/%s/%s.json" % (lab.dir, lab.sr, new)
        with open(path) as f:
            state = dict(json.load(f), domains=[])  # a detach was interrupted
        with open(path, "w") as f:
            json.dump(state, f)
        lab.vol("destroy", new)
        self.closed(new, new_base)
        leaf, base, vm, copier = begin()
        with open("%s/b/run/%s/%s.move" % (lab.dir, lab.sr, leaf)) as f:
            pids.append(json.load(f)["pid"])
        vm.sock.sendall(self.bye)
        vm.sock.close()
        time.sleep(0.5)
        # Xapi forgets Volume.compose, starts the VM, and does not clean up after that.
        self.refused("not moved here completely", lab.plug, "b", leaf)
        other = lab.create()  # another disk of the VM
        lab.plug("b", other)
        lab.vol("destroy", other)
        self.closed(other)
        lab.vol("destroy", base)  # first, while the process that receives has it open
        self.assertFalse(os.path.exists("/proc/%d" % pids[-1]))
        lab.vol("destroy", leaf)
        self.closed(leaf, base)
        self.assertFalse([p for p in pids if os.path.exists("/proc/%d" % p)])
        for disk in disks:
            lab.vol("destroy", disk)
        self.assertEqual(set(lab.array_state()), volumes)


class BarelyBegunMovesIn(MoveIn):
    number = 18

    def test_disks_that_xapi_never_connected_to(self):
        lab = self.lab
        volumes = set(lab.array_state())
        leaf, base, dummy, vm = self.start()
        self.call("attach", base, "CP123abc")
        self.assertFalse(glob.glob(lab.dir + "/b/phy/*/" + base))
        vm.sock.close()
        self.closed(leaf, base)
        # Tapdisk still sends the writes to the disk of an earlier move, on another host.
        more = []
        for connect in (lambda sock: sock, lambda sock: move.Client(sock, b"").sock):
            leaf2, base2, dummy2, sock = self.start(connect=connect)
            if more:  # it was connected, but is not any more
                sock.sendall(self.bye)
                time.sleep(0.5)
            with self.assertRaisesRegex(move.host.HostError, "closed the connection"):
                self.copier(base2)
            self.closed(leaf2, base2)
            sock.close()
            more += [dummy2, leaf2, base2]
        # But a move goes on if tapdisk is only paused just then.
        leaf2, base2, dummy2, vm = self.start()
        vm.sock.sendall(self.bye)
        time.sleep(0.5)
        copier = self.copier(base2, threading.Timer(
            0.3, move.Client, (vm.sock, b"")).start)
        copier.write(0, bytes(4096))
        copier.settle()
        vm.sock.close()
        self.closed(leaf2, base2)
        more += [dummy2, leaf2, base2]
        lone = lab.create()
        for method in ("attach", "activate"):
            self.call(method, lone, "MIR456def")
        copy = lab.create()  # the same VM, now off, is moved again
        self.call("attach", copy, "CP456def")
        lab.vol("destroy", lone)
        self.closed(lone)
        self.assertEqual(lab.disk_state("b", copy)["domains"], ["CP456def"])
        self.call("detach", copy, "CP456def")
        half = lab.create()  # the toolstack restart killed the attach
        open(lab.dir + "/no-share", "w").close()
        self.assertRaises(PluginError, lab.call, "b", "Datapath.attach", crash="map",
                          domain="MIR789abc", uri="msa://%s/%s" % (lab.sr, half))
        vol = lab.document()["vdis"][half]["vol"]
        self.assertTrue(lab.array_state()[vol]["maps"])
        lab.vol("destroy", half)
        with open(lab.dir + "/b.log") as f:
            self.assertRegex(f.read(), "array: unmap/volume/.*/" + vol)
        os.unlink(lab.dir + "/no-share")
        for disk in [dummy, leaf, base, copy] + more:
            lab.vol("destroy", disk)
        self.assertEqual(set(lab.array_state()), volumes)


class LateUnmap(MoveIn):
    number = 16

    def test_a_volume_that_another_disk_has_by_then_stays(self):
        """At the end of a move to here, the disk gets the volume of the base."""
        lab = self.lab
        open(lab.dir + "/no-share", "w").close()
        leaf, base, dummy, vm = self.start()
        copier = self.copier(base)
        copier.write(0, bytes(4096))
        copier.settle()
        copier.sock.close()
        self.end(base, "CP123abc")
        vm.sock.sendall(self.bye)
        vm.sock.close()
        old, new = (lab.document()["vdis"][d]["vol"] for d in (leaf, base))
        self.call("deactivate", leaf, "MIR123abc")
        open(lab.dir + "/no-unmap", "w").close()
        lab.call("b", "Datapath.detach", domain="MIR123abc", crash="no-unmap",
                 uri="msa://%s/%s" % (lab.sr, leaf))
        lab.vol("compose", leaf, key2=base)
        lab.plug("b", leaf)
        self.assertEqual(lab.disk_state("b", leaf)["vol"], new)
        self.assertTrue(lab.array_state()[old]["maps"])  # its snapshot keeps it
        os.unlink(lab.dir + "/no-unmap")
        time.sleep(4)
        self.assertTrue(lab.array_state()[new]["maps"])
        self.assertFalse(lab.array_state()[old]["maps"])
        lab.unplug("b", leaf)
        self.assertFalse(lab.array_state()[new]["maps"])


class Failures(Case):
    number = 3
    EVERYTHING = set(range(1024))

    def test_dead_tapdisk_means_everything_changed(self):
        lab = self.lab
        disk = lab.create()
        lab.vol("enable_cbt", disk)
        snap = lab.vol("snapshot", disk)["key"]
        guest = lab.plug("a", disk)
        guest.write(1, 1)
        os.kill(guest.pid, 9)
        time.sleep(0.2)
        self.assertEqual(lab.changed(snap, disk), self.EVERYTHING)
        after = lab.vol("snapshot", disk)["key"]  # e.g. by a backup job
        lab.unplug("a", disk)
        self.assertEqual(lab.changed(snap, after), self.EVERYTHING)
        self.assertEqual(lab.changed(snap, disk), self.EVERYTHING)
        left = subprocess.check_output(["dmsetup", "ls"], universal_newlines=True)
        self.assertNotIn(disk, left)
        # ...and stays so until the next snapshot, even after a clean run.
        lab.plug("b", disk)
        lab.unplug("b", disk)
        self.assertEqual(lab.changed(snap, disk), self.EVERYTHING)
        snap2 = lab.vol("snapshot", disk)["key"]
        self.assertEqual(lab.changed(snap2, disk), set())

    def test_unreachable_host_is_never_assumed_idle(self):
        lab = self.lab
        disk = lab.create()
        lab.vol("enable_cbt", disk)
        snap = lab.vol("snapshot", disk)["key"]
        guest = lab.plug("b", disk)
        lab.hosts["b"]["down"] = True
        lab.save_hosts()
        try:
            guest.write(1, 1)
            snap2 = lab.vol("snapshot", disk)["key"]
            guest.write(2, 1)
            self.assertEqual(lab.changed(snap2, disk), self.EVERYTHING)
        finally:
            del lab.hosts["b"]["down"]
            lab.save_hosts()
        # The old log is still being written to, so nobody else may get it.
        other = lab.create()
        lab.vol("enable_cbt", other)
        o = lab.plug("a", other)
        osnap = lab.vol("snapshot", other)["key"]
        guest.write(9, 1)
        o.write(3, 1)
        self.assertEqual(lab.changed(osnap, other), {3})
        lab.unplug("a", other)
        lab.unplug("b", disk)
        self.assertEqual(lab.changed(snap2, disk), self.EVERYTHING)
        self.assertIn(1, lab.changed(snap, snap2))
        self.assertEqual(lab.changed(osnap, other), {3})

    def test_master_crash_during_create_and_snapshot(self):
        lab = self.lab
        before = set(lab.array_state())
        self.assertRaises(Exception, lab.vol, "create", crash="create", name="x",
                          description="", size=4 << 20, sharable=False)
        self.assertEqual(len(lab.array_state()), len(before) + 1)

        disk = lab.create()
        lab.vol("enable_cbt", disk)
        guest = lab.plug("b", disk)
        guest.write(1, 1)
        s0 = lab.vol("snapshot", disk)["key"]
        self.assertRaises(Exception, lab.vol, "snapshot", disk, crash="snapshot")
        started = time.time()
        guest.write(2, 2)
        self.assertLess(time.time() - started, 1)
        self.assertEqual(lab.changed(s0, disk), {2})
        self.assertEqual(guest.read(1), 1)

        listed = {v["key"] for v in lab.call("a", "SR.ls", sr=lab.sr)}
        self.assertIn(disk, listed)
        lab.call("a", "SR.attach", configuration=lab.conf)
        names = set(lab.array_state()) - before
        self.assertEqual(len(names), 2, "leftovers were not removed")
        lab.unplug("b", disk)

    def test_refused_snapshot_loses_no_changes(self):
        lab = self.lab
        disk = lab.create()
        lab.vol("enable_cbt", disk)
        guest = lab.plug("b", disk)
        s0 = lab.vol("snapshot", disk)["key"]
        volumes = set(lab.array_state())
        guest.write(1, 1)
        self.refused("refused for this test", lab.vol, "snapshot", disk,
                     crash="no-snapshot")
        guest.write(2, 2)
        self.assertEqual(set(lab.array_state()), volumes)
        self.assertEqual(lab.changed(s0, disk), {1, 2})
        s1 = lab.vol("snapshot", disk)["key"]
        self.assertEqual(lab.changed(s0, s1), {1, 2})
        self.assertEqual(lab.changed(s1, disk), set())
        lab.unplug("b", disk)
        lab.vol("destroy", s0)
        self.assertEqual(lab.changed(s1, disk), set())

    def test_host_reboot_drops_old_mappings_only_there(self):
        lab = self.lab
        disk, other = lab.create(), lab.create()
        snap = lab.vol("snapshot", disk)["key"]
        lab.plug("b", disk)
        lab.plug("b", snap)
        lab.plug("a", other)
        vols = {d: lab.document()["vdis"][d]["vol"] for d in (disk, snap, other)}

        def mapped():
            return {d: set(lab.array_state()[vol]["maps"]) for d, vol in vols.items()}
        before = {disk: {"a.*", "b.*"}, snap: {"b.*"}, other: {"a.*", "b.*"}}
        # A reboot empties /var/run and kills the tapdisk.
        for d in (disk, snap):
            os.kill(lab.disk_state("b", d)["pid"], 9)
            os.unlink("%s/b/run/%s/%s.json" % (lab.dir, lab.sr, d))
        # Without a reboot, this could be a disk that is just being opened.
        lab.call("b", "SR.attach", configuration=lab.conf)
        self.assertEqual(mapped(), before)
        os.unlink("%s/b/run/%s/sr.json" % (lab.dir, lab.sr))
        lab.call("b", "SR.attach", configuration=lab.conf)
        self.assertEqual(mapped(), dict(before, **{snap: set()}))
        self.assertEqual(lab.guest("a", other).read(0), 0)
        lab.unplug("a", other)

    def test_wrong_wwn_is_never_deleted(self):
        lab = self.lab
        before = set(lab.array_state())
        disk = lab.create()
        name = (set(lab.array_state()) - before).pop()
        # Someone replaced the volume by another with the same name.
        lab.api("delete/volumes/" + name)
        lab.api("create/volume/pool/A/size/8192/" + name)
        for change, args in (("snapshot", {}), ("clone", {}),
                             ("resize", {"new_size": 128 << 20})):
            self.refused("not the volume this SR created", lab.vol, change, disk,
                         **args)
        lab.vol("destroy", disk)
        self.assertIn(name, lab.array_state())


class Outages(Case):
    number = 15

    def maps(self, host):
        """The disks that the array has mapped to this host"""
        return [n for n, v in self.lab.array_state().items() if not n.endswith("-meta")
                and any(m.startswith(host) for m in v["maps"])]

    def unmapped(self, host, left):
        for _ in range(200):
            if len(self.maps(host)) == left:
                return
            time.sleep(0.1)
        self.fail("still mapped: %s" % self.maps(host))

    def test_vm_stopped_while_only_the_management_is_away(self):
        """That must not take a minute for each disk and controller."""
        lab = self.lab
        open(lab.dir + "/no-share", "w").close()  # the VMs' disks are only mapped to b
        disks = [lab.create() for _ in range(3)]
        left = len(self.maps("b"))
        for disk in disks:
            lab.plug("b", disk)
        open(lab.dir + "/no-answer", "w").close()
        started = time.time()
        for disk in disks:
            lab.unplug("b", disk)
        self.assertLess(time.time() - started, 40)
        with open(lab.dir + "/b.log") as f:
            self.assertIn("already waiting for the array", f.read())
        os.unlink(lab.dir + "/no-answer")
        self.unmapped("b", left)
        os.unlink(lab.dir + "/no-share")

    def test_live_migration_while_the_management_is_away(self):
        """The target opens the disks when the VM has stopped on the source for good."""
        lab = self.lab

        def hook(vm):
            p = subprocess.run([lab.dir + "/root/etc/xapi.d/vm-pre-migrate/50-msavol",
                                "-vmuuid", vm, "-reason", "source"], env=lab.env("a"),
                               stdout=subprocess.PIPE, universal_newlines=True)
            return p.returncode, p.stdout
        open(lab.dir + "/no-share", "w").close()
        disk = lab.create()
        vm = "b OpaqueRef:NULL other %s/%s" % (lab.sr, disk)
        self.assertEqual(hook(vm), (0, ""))
        open(lab.dir + "/no-login", "w").close()
        code, text = hook(vm)
        self.assertEqual(code, 2)
        self.assertIn("no controller reachable", text)
        self.assertEqual(hook("b other"), (0, ""))
        self.assertEqual(hook("nowhere " + lab.sr)[0], 1)
        # A disk that has been moved to another SR does not need this one any more.
        state = "%s/a/run/%s/%s.move" % (lab.dir, lab.sr, disk)
        with open(state, "w") as f:
            json.dump({"complete": True, "tasks": ["task-1"]}, f)
        for task, code in (("task-2", 2), ("task-1", 0)):
            open("%s/%s" % (lab.dir, task), "w").close()
            self.assertEqual(hook(vm)[0], code)
            os.unlink("%s/%s" % (lab.dir, task))
        os.unlink(state)
        self.refused("no controller reachable", lab.plug, "b", disk)
        os.unlink(lab.dir + "/no-login")
        for flags in (("no-login", "task-1", "no-vbd"), ("lost-session", "pool-1")):
            for name in flags:  # now a migration is under way
                open("%s/%s" % (lab.dir, name), "w").close()
            with ThreadPoolExecutor(1) as executor:
                plugged = executor.submit(lab.plug, "b", disk)
                time.sleep(4)
                open(lab.dir + "/no-xapi", "w").close()
                time.sleep(6)
                self.assertFalse(plugged.done())
                os.unlink(lab.dir + "/no-xapi")
                os.unlink("%s/%s" % (lab.dir, flags[0]))
                self.assertEqual(plugged.result().read(0), 0)
            for name in flags[1:]:
                os.unlink("%s/%s" % (lab.dir, name))
            lab.unplug("b", disk)
        os.unlink(lab.dir + "/no-share")

    def test_vm_stopped_while_the_array_is_away(self):
        lab = self.lab
        open(lab.dir + "/no-share", "w").close()
        disk, snap = self.tracked()
        guest = lab.plug("b", disk)
        guest.write(1, 1)

        def stat():
            found = lab.vol("stat", disk, "b")
            found["keys"].pop("content_id")  # new each time, see wrong-content-id
            return found
        known = stat()
        before = self.maps("b")
        for again in (True, False):
            open(lab.dir + "/outage", "w").close()
            self.refused("Input/output error", lab.vol, "stat", disk, "a")
            self.assertEqual(stat(), known)  # xapi asks this first
            lab.unplug("b", disk)
            self.assertFalse(os.path.exists("/proc/%d" % guest.pid))
            self.assertFalse(os.path.exists("%s/b/run/%s/%s.json" % (
                lab.dir, lab.sr, disk)))
            self.assertNotIn(disk, subprocess.check_output(
                ["dmsetup", "ls"], universal_newlines=True))
            self.assertEqual(self.maps("b"), before)
            if again:  # opened here again, before the mapping is gone
                os.rename(lab.dir + "/outage", lab.dir + "/no-unmap")
                guest = lab.plug("b", disk)
                os.unlink(lab.dir + "/no-unmap")
                time.sleep(3)
                self.assertEqual(self.maps("b"), before)
                self.assertEqual(guest.read(1), 1)
        os.unlink(lab.dir + "/outage")
        self.unmapped("b", len(before) - 1)
        os.unlink(lab.dir + "/no-share")
        self.assertEqual(lab.changed(snap, disk), Failures.EVERYTHING)
        self.assertEqual(lab.contents(disk, 2, "a"), [0, 1])

    def test_changes_that_the_kernel_could_not_write(self):
        """The VM goes on after the outage. The kernel has reported the lost write once,
        to tapdisk, and does not try again."""
        lab = self.lab
        for closed in (True, False):
            disk, snap = self.tracked()
            guest = lab.plug("a", disk)
            name = "msavol-%s-%x" % (disk, lab.disk_state("a", disk)["log"]["off"])
            table = subprocess.check_output(["dmsetup", "table", name],
                                            universal_newlines=True).strip()

            def load(new):
                for args in (["suspend", "--noflush", "--nolockfs", name],
                             ["load", name, "--table", new], ["resume", name]):
                    subprocess.check_call(["dmsetup"] + args)
            guest.write(1, 1)
            load("0 %s error" % table.split()[1])
            subprocess.call(["sync", "/dev/mapper/" + name], stderr=subprocess.DEVNULL)
            load(table)
            if closed:
                lab.unplug("a", disk)
            self.assertIn(1, lab.changed(snap, disk))
            snap2 = lab.vol("snapshot", disk)["key"]
            self.assertIn(1, lab.changed(snap, snap2))
            self.assertEqual(lab.changed(snap2, disk), set())
            if not closed:
                lab.unplug("a", disk)



class UsesCase(Case):
    def uses(self):
        with open("%s/a/run/%s/sr.json" % (self.lab.dir, self.lab.sr)) as f:
            return uses.Uses(self.lab.sr, json.load(f)["meta_device"]).load()

    def used(self):
        return self.uses()["used"]

    def lun(self, disk):
        return self.uses()["luns"][self.lab.document()["vdis"][disk]["vol"]]

    def uri(self, disk):
        return "msa://%s/%s" % (self.lab.sr, disk)

    def few_luns(self, count):
        taken = {n for v in self.lab.array_state().values() for n in v["maps"].values()}
        with open(self.lab.dir + "/few-luns", "w") as f:  # the last one is not for all hosts
            json.dump([n for n in range(64, 80) if n not in taken][:count], f)

    def down(self, *hosts):
        """These hosts do not answer the others."""
        for h in self.lab.hosts:
            self.lab.hosts[h]["down"] = h in hosts
        self.lab.save_hosts()

    def script(self, name, *args):
        return subprocess.run([self.lab.dir + "/root/etc/xapi.d/" + name] + list(args),
                              env=self.lab.env("a"), stdout=subprocess.PIPE,
                              universal_newlines=True)


class Uses(UsesCase):
    number = 22

    def test_vms_start_without_the_management(self):
        lab = self.lab
        disk, new, *spare = [lab.create() for _ in range(5)]
        lab.plug("a", disk).write(1, 1)
        kept = "%s/b/etc/%s.json" % (lab.dir, lab.sr)  # there is none after an update
        os.unlink(kept)
        known = lab.call("b", "SR.stat", sr=lab.sr)  # XAPI asks this whenever it attaches
        with open("../rpm/xcp-ng-msa-volumes.spec") as f:
            update = re.search("^python3 -c '(.*)'", f.read(), re.M).group(1)
        subprocess.run([sys.executable, "-c", update], env=lab.env("b"), check=True)
        self.assertTrue(os.path.exists(kept))
        for flag in ("/no-login", "/no-answer"):  # refused, or packets are dropped
            open(lab.dir + flag, "w").close()
            for h in "aab":  # reboot, then a start on another host
                lab.unplug("a", disk)
                started = time.time()
                self.assertEqual(lab.plug(h, disk).read(1), 1)
                self.assertLess(time.time() - started, 20)
            if flag == "/no-login":
                hook = "vm-pre-migrate/50-msavol"
                for d, code in ((disk, 0), (new, 2)):
                    self.assertEqual(self.script(
                        hook, "-vmuuid", "b %s/%s" % (lab.sr, d)).returncode, code)
                open(lab.dir + "/outage", "w").close()  # b's paths are gone
                self.assertEqual(self.script(
                    hook, "-vmuuid", "b %s/%s" % (lab.sr, disk)).returncode, 2)
                os.unlink(lab.dir + "/outage")
                self.refused("no controller reachable", lab.vol, "snapshot", disk)
                self.refused("no controller reachable", lab.plug, "a", new)
                lab.unplug("a", new)
            lab.unplug("b", disk)
            # A host restarts, orderly
            lab.call("b", "SR.detach", sr=lab.sr)
            if flag == "/no-login":
                lab.call("b", "SR.attach", configuration=lab.conf)
                self.assertEqual(lab.call("b", "SR.stat", sr=lab.sr), known)
                os.unlink("%s/b/etc/%s-space.json" % (lab.dir, lab.sr))  # after an update
                self.assertEqual(lab.call("b", "SR.stat", sr=lab.sr)["total_space"], 0)
                self.assertEqual(lab.contents(disk, 2, "b"), [0, 1])
                for _ in range(3):  # nor does the master wait for each deleted disk
                    lab.vol("destroy", spare.pop())
                lab.call("a", "SR.detach", sr=lab.sr)
                lab.call("a", "SR.attach", configuration=lab.conf)
            os.unlink(lab.dir + flag)
            lab.call("b", "SR.attach", configuration=lab.conf)
            lab.plug("a", disk)
        lab.unplug("a", disk)
        for d in (disk, new):
            lab.vol("destroy", d)
        self.assertEqual(len(lab.array_state()), 1)

    def test_only_one_host_writes_to_a_disk(self):
        lab = self.lab
        disk = lab.create()
        lab.plug("a", disk).write(1, 1)
        self.assertEqual(self.used()[disk]["host"], "a")
        self.refused("is in use on host a", lab.plug, "b", disk)
        # XAPI also calls this for a toolstack restart, while the host's VMs run.
        self.script("host-post-declare-dead/50-msavol", "-hostuuid", "a", "-reason",
                    "clean-shutdown")
        self.assertEqual(self.used()[disk]["host"], "a")
        self.assertEqual(lab.guest("a", disk).read(1), 1)
        lab.call("a", "Datapath.deactivate", domain="1", uri="msa://%s/%s" % (lab.sr, disk))
        lab.call("b", "Datapath.activate", domain="1", uri="msa://%s/%s" % (lab.sr, disk))
        time.sleep(3)  # the source's late word must not end the target's use
        self.assertEqual(self.used()[disk]["host"], "b")
        lab.unplug("a", disk)
        # The host with the VM stops answering.
        lab.hosts["b"]["down"] = True
        lab.save_hosts()
        self.refused("xe host-declare-dead uuid=b", lab.plug, "a", disk)
        p = self.script("host-post-declare-dead/50-msavol", "-hostuuid", "b", "-reason",
                        "fenced")
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        lab.call("a", "Datapath.activate", domain="1", uri="msa://%s/%s" % (lab.sr, disk))
        self.assertEqual(self.used()[disk]["host"], "a")
        del lab.hosts["b"]["down"]
        lab.save_hosts()
        lab.unplug("b", disk)
        time.sleep(3)
        self.assertEqual(self.used()[disk]["host"], "a")
        # A reboot of the VM while XAPI is away
        open(lab.dir + "/no-xapi", "w").close()
        lab.unplug("a", disk)
        lab.plug("a", disk)
        use = lab.disk_state("a", disk)["use"]
        os.unlink(lab.dir + "/no-xapi")
        for _ in range(100):  # it gets on record later
            if self.used().get(disk) == {"host": "a", "id": use}:
                break
            time.sleep(0.1)
        self.assertEqual(self.used()[disk], {"host": "a", "id": use})
        # The master's toolstack is restarting while a VM is migrated.
        lab.call("b", "Datapath.attach", domain="1", uri=self.uri(disk))
        open(lab.dir + "/no-xapi", "w").close()
        lab.call("a", "Datapath.deactivate", domain="1", uri=self.uri(disk))
        threading.Timer(4, os.unlink, [lab.dir + "/no-xapi"]).start()
        lab.call("b", "Datapath.activate", domain="1", uri=self.uri(disk))
        self.assertEqual(self.used()[disk]["host"], "b")
        lab.unplug("a", disk)
        lab.unplug("b", disk)
        self.assertEqual(lab.contents(disk, 2, "b"), [0, 1])
        for _ in range(100):
            if disk not in self.used():
                break
            time.sleep(0.1)
        self.assertNotIn(disk, self.used())
        lab.vol("destroy", disk)

    def test_two_hosts_open_a_disk_at_once(self):
        lab = self.lab
        disk = lab.create()
        lab.vol("enable_cbt", disk)
        lab.call("a", "Datapath.attach", domain="1", uri=self.uri(disk))
        with ThreadPoolExecutor(2) as executor:
            first = executor.submit(lab.call, "a", "Datapath.activate", crash="slow-claim",
                                    domain="1", uri=self.uri(disk))
            while not os.path.exists(lab.dir + "/slow"):  # on record, but not open yet
                time.sleep(0.05)
            second = executor.submit(lab.plug, "b", disk)
            time.sleep(3)
            self.assertFalse(second.done())
            os.unlink(lab.dir + "/slow")
            first.result()
            self.refused("is in use on host a", second.result)
        for h in "ab":
            lab.unplug(h, disk)
        lab.vol("destroy", disk)

    def test_many_hosts_read_a_disk(self):
        lab = self.lab
        disk = lab.create()
        lab.plug("a", disk).write(1, 1)
        lab.unplug("a", disk)
        for h in "ab":  # XAPI copies a template twice at the same time
            lab.call(h, "Datapath.attach", domain="0", uri=self.uri(disk))
            lab.call(h, "Datapath.activate_readonly", domain="0", uri=self.uri(disk))
            guest = lab.guest(h, disk)
            self.assertEqual(guest.read(1), 1)
            self.assertRaises(OSError, guest.write, 1, 2)
        self.refused("only to be read", lab.plug, "a", disk)
        lab.unplug("a", disk)
        for h in "ab":
            lab.unplug(h, disk, "0")
        self.assertEqual(self.used().get(disk), None)
        lab.vol("destroy", disk)


class Luns(UsesCase):
    number = 23

    def test_a_disk_mapped_to_one_host_gets_mapped_to_all(self):
        """As by a version before this, or while the array had a problem."""
        lab = self.lab
        disk = lab.create()
        vol = lab.document()["vdis"][disk]["vol"]
        open(lab.dir + "/no-share", "w").close()
        # Not at a random LUN, which may be taken on b.
        lab.api("map/volume/access/rw/lun/200/initiator/%s/%s" % (
            ",".join(lab.hosts["a"]["initiators"]), vol))
        lab.plug("a", disk).write(1, 1)
        before = lab.array_state()[vol]["maps"]
        self.assertEqual(before, {"a.*": 200})
        os.unlink(lab.dir + "/no-share")
        uri = "msa://%s/%s" % (lab.sr, disk)  # live migration
        lab.call("b", "Datapath.attach", uri=uri, domain="1")
        self.assertEqual(lab.array_state()[vol]["maps"], dict(before, **{
            "b.*": before["a.*"]}))
        lab.unplug("a", disk)
        lab.call("b", "Datapath.activate", uri=uri, domain="1")
        self.assertEqual(lab.guest("b", disk).read(1), 1)
        lab.unplug("b", disk)
        # Someone takes it away from a host.
        lab.api("unmap/volume/initiator/%s/%s" % (
            ",".join(lab.hosts["b"]["initiators"]), vol))
        self.assertEqual(lab.contents(disk, 2, "b"), [0, 1])
        lab.vol("destroy", disk)

    def test_unused_disks_give_their_lun_away(self):
        lab = self.lab
        self.few_luns(5)
        disks = [lab.create() for _ in range(6)]
        for n, disk in enumerate(disks):
            lab.plug("a", disk).write(0, n)
            lab.unplug("a", disk)
        for n, disk in enumerate(disks):
            self.assertEqual(lab.contents(disk, 1), [n])
        for disk in disks[:4]:
            lab.plug("a", disk)
        self.assertEqual(lab.plug("a", disks[4]).read(0), 4)  # mapped to a only
        self.assertRaises(KeyError, self.lun, disks[4])
        self.refused("no free LUN", lab.plug, "a", disks[5])
        self.assertEqual([lab.guest("a", d).read(0) for d in disks[:5]], [0, 1, 2, 3, 4])
        for disk in disks[4:]:
            lab.unplug("a", disk)
        lab.unplug("a", disks[2])
        self.assertEqual(lab.plug("a", disks[4]).read(0), 4)
        os.unlink(lab.dir + "/few-luns")
        for disk in (disks[0], disks[1], disks[3], disks[4]):
            lab.unplug("a", disk)
        for disk in disks:
            lab.vol("destroy", disk)


class HeldLuns(UsesCase):
    """A disk is deleted while the host that has it open does not answer. If that host still
    writes, it must not be to another disk."""
    number = 24

    def held(self):
        return [old["luns"] for old in self.uses()["held"].values()]

    def test_lun_of_a_disk_that_may_still_be_open(self):
        lab = self.lab
        self.few_luns(3)
        old, first, second = [lab.create() for _ in range(3)]
        lab.plug("b", old)
        lun = self.lun(old)
        self.down("b")
        vol = lab.document()["vdis"][old]["vol"]
        lab.vol("destroy", old, crash="no-delete")
        lab.api("unmap/volume/initiator/%s/%s" % (
            ",".join(i for h in lab.hosts.values() for i in h["initiators"]), vol))  # a try that only got as far as this
        lab.vol("destroy", lab.create())  # tries again
        self.assertNotIn(vol, lab.array_state())
        self.assertIn([lun], self.held())
        lab.plug("a", first)
        self.assertNotEqual(self.lun(first), lun)
        lab.plug("a", second)  # mapped to a only, so b cannot reach it
        self.assertRaises(KeyError, self.lun, second)
        lab.unplug("a", second)
        lab.unplug("b", old)
        self.down()
        lab.plug("a", second)
        self.assertEqual(self.lun(second), lun)
        self.assertNotIn([lun], self.held())
        for disk in (first, second):
            lab.unplug("a", disk)
            lab.vol("destroy", disk)
        os.unlink(lab.dir + "/few-luns")

    def test_disks_that_are_mapped_to_one_host(self):
        """The other one, at the same LUN on another host, could be shared later."""
        lab = self.lab
        old, new = lab.create(), lab.create()
        vols = [lab.document()["vdis"][d]["vol"] for d in (old, new)]
        for vol, h in zip(vols, "ba"):
            lab.api("map/volume/access/rw/lun/200/initiator/%s/%s" % (
                ",".join(lab.hosts[h]["initiators"]), vol))
        self.down("b")
        lab.vol("destroy", old)
        self.assertIn([200], self.held())
        lab.plug("a", new)
        self.assertEqual(set(lab.array_state()[vols[1]]["maps"]), {"a.*"})
        self.down()
        lab.unplug("a", new)
        lab.vol("destroy", new)


# As it should be once the bugs are fixed. XAPI's part is not simulated, so this shows that
# each workaround can be left out, not that it is no longer needed.
class StandardLifecycle(Lifecycle):
    number = 19
    standard = True


class StandardMovesIn(MovesIn):
    number = 20
    standard = True


class StandardMovesOut(MovesOut):
    number = 21
    standard = True
    test_given_up_after_the_copy_was_complete = None  # about silent-give-up

if __name__ == "__main__":
    unittest.main()
