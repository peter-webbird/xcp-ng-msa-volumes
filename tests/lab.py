"""Two simulated hosts and a simulated array on this machine. Needs root."""
import base64
import glob
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import uuid

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from msavol.meta import Meta  # noqa: E402

XAPI_LIB = os.environ.get("XAPI_STORAGE_LIB", "")
SCRIPT = "/root/usr/libexec/xapi-storage-script/"
POOL_SIZE = 8 << 30


class PluginError(Exception):
    pass


def adapters():
    found = glob.glob("/sys/devices/tcm_loop_0/tcm_loop_adapter_*/host*")
    return {p.rsplit("/", 1)[1]: int(re.search(r"adapter_(\d+)/", p).group(1))
            for p in found}


class Lab:
    """number keeps labs that run at the same time apart."""

    def __init__(self, number):
        self.dir = "/var/tmp/msavol-lab-%d" % number
        if os.path.exists(self.dir):
            sys.exit("%s is left over from an earlier run" % self.dir)
        os.makedirs(self.dir)
        subprocess.run([REPO + "/install.sh", self.dir + "/root", "/lib"], check=True)
        with open(self.dir + "/pool.img", "wb") as f:
            f.truncate(POOL_SIZE)
        self.loop = subprocess.check_output(
            ["losetup", "--show", "-f", self.dir + "/pool.img"],
            universal_newlines=True).strip()
        self.initiators = ["6001405%08d%d" % (number, i) for i in range(4)]
        self.port = 18440 + number
        self.number = number
        self.start_array()
        self.conf = {"address": "127.0.0.1:1,127.0.0.1:%d" % self.port,
                     "username": "sim", "password_secret": "s-1", "pool": "A",
                     "cert_sha256": self.pin, "min_free_gib": "0"}

    def start_array(self):
        import fcntl
        with open("/var/tmp/msavol-lab.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # to know which adapters are ours
            before = adapters()
            self.log = open(self.dir + "/sim.log", "a+")
            cmd = [sys.executable, REPO + "/sim/msasim.py", "--data", self.loop,
                   "--state", self.dir + "/sim", "--fabric", "loop",
                   "--port", str(self.port), "--portal", "127.0.0.1",
                   "--tag", "msalab%d" % self.number, "--hba", str(900 + self.number)]
            for n, i in enumerate(self.initiators):
                cmd += ["--initiator", "%s=%s" % ("ab"[n // 2], i)]
            self.sim = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=self.log,
                                        universal_newlines=True)
            self.pin = self.sim.stdout.readline().strip().split("=")[-1]
            if self.sim.stdout.readline().strip() != "ready":
                sys.exit("simulator failed: " + open(self.dir + "/sim.log").read())
            new = {h: n for h, n in adapters().items() if h not in before}
        threading.Thread(target=self._drain, args=(self.sim.stdout,),
                         daemon=True).start()
        scsi = sorted(new, key=new.get)
        self.hosts = {
            "a": {"scsi": scsi[:2], "initiators": self.initiators[:2], "master": True},
            "b": {"scsi": scsi[2:], "initiators": self.initiators[2:], "master": False}}
        self.save_hosts()

    def _drain(self, pipe):
        for line in pipe:
            self.log.write(line)
            self.log.flush()

    def save_hosts(self):
        with open(self.dir + "/hosts.json", "w") as f:
            json.dump(self.hosts, f)

    def env(self, host, crash=""):
        path = [REPO + "/tests/dom0", self.dir + "/root/lib", XAPI_LIB]
        return dict(os.environ, MSAVOL_HOST=host, MSAVOL_LAB=self.dir,
                    MSAVOL_CRASH=crash, PYTHONPATH=":".join(path))

    def call(self, host, method, crash="", **args):
        kind = "datapath/msa/" if method.startswith("Data") else \
            "volume/org.xen.xapi.storage.msa-vol/"
        args["dbg"] = "test"
        p = subprocess.run([self.dir + SCRIPT + kind + method, "--json"],
                           input=json.dumps(args) + "\n", env=self.env(host, crash),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=50)
        if p.returncode:
            raise PluginError("%s on %s: %s%s" % (method, host, p.stdout,
                                                  p.stderr[-3000:]))
        return json.loads(p.stdout or "null")

    def static(self, host, method, *args):
        """As XAPI's static-vdis script calls the driver for HA."""
        kind = "datapath/msa/" if method.startswith("Data") else \
            "volume/org.xen.xapi.storage.msa-vol/"
        return json.loads(subprocess.check_output(
            [self.dir + SCRIPT + kind + method, "static-vdis"] + list(args),
            env=self.env(host), universal_newlines=True))

    # -- shorthands --------------------------------------------------------

    def setup_sr(self):
        self.sr = str(uuid.uuid4())
        self.conf = self.call("a", "SR.create", uuid=self.sr, name="sr",
                              description="", configuration=self.conf)
        for h in self.hosts:
            self.call(h, "SR.attach", configuration=self.conf)

    def vol(self, method, key=None, host="a", **args):
        if key:
            args["key"] = key
        return self.call(host, "Volume." + method, sr=self.sr, **args)

    def create(self, mib=64):
        return self.vol("create", name="disk", description="", size=mib << 20,
                        sharable=False)["key"]

    def plug(self, host, key, domain="1"):
        uri = "msa://%s/%s" % (self.sr, key)
        self.call(host, "Datapath.attach", uri=uri, domain=domain)
        self.call(host, "Datapath.activate", uri=uri, domain=domain)
        return self.guest(host, key)

    def unplug(self, host, key, domain="1"):
        uri = "msa://%s/%s" % (self.sr, key)
        self.call(host, "Datapath.deactivate", uri=uri, domain=domain)
        self.call(host, "Datapath.detach", uri=uri, domain=domain)

    def disk_state(self, host, key):
        with open("%s/%s/run/%s/%s.json" % (self.dir, host, self.sr, key)) as f:
            return json.load(f)

    def document(self):
        with open("%s/a/run/%s/sr.json" % (self.dir, self.sr)) as f:
            return Meta(json.load(f)["meta_device"]).load()

    def guest(self, host, key):
        return Guest(self, self.disk_state(host, key)["pid"])

    def contents(self, key, count, host="b"):
        guest = self.plug(host, key, "reader")
        try:
            return [guest.read(n) for n in range(count)]
        finally:
            self.unplug(host, key, "reader")

    def changed(self, key, key2, size=64 << 20, host="a"):
        reply = self.vol("list_changed_blocks", key, host, key2=key2, offset=0,
                         length=-1)
        assert reply["granularity"] == 65536
        raw = base64.b64decode(reply["bitmap"])
        assert len(raw) == size // 65536 // 8
        return {i for i in range(len(raw) * 8) if raw[i // 8] & (0x80 >> i % 8)}

    def api(self, path):
        """One command to the array, like an administrator would give."""
        context = ssl._create_unverified_context()
        reply = None
        session = ""
        login = "login/" + hashlib.sha256(b"sim_sim").hexdigest()
        for p in (login, path):
            c = http.client.HTTPSConnection("127.0.0.1", self.port, context=context)
            c.request("GET", "/api/" + p, headers={"sessionKey": session})
            reply = json.loads(c.getresponse().read().decode())
            session = reply["status"][0]["response"]
        assert reply["status"][0]["return-code"] == 0, reply
        return reply

    def array_state(self):
        """The driver's volumes by host, also if the array lists them for the whole group."""
        with open(self.dir + "/sim/state.json") as f:
            volumes = json.load(f)["volumes"]
        for name, v in volumes.items():
            if name.startswith("xv") and "All Hosts.*.*" in v["maps"]:
                lun = v["maps"].pop("All Hosts.*.*")
                v["maps"].update({h + ".*": lun for h in self.hosts})
        return volumes

    def close(self):
        """Fails if the driver left anything behind."""
        for p in glob.glob(self.dir + "/tap-*"):
            pid = int(p.rsplit("-", 1)[1])
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.2)
        # Only this lab's logs: they sit on its metadata volume.
        with open(self.dir + "/dm.log", "w") as out:
            for name in self.log_devices():
                subprocess.run(["dmsetup", "remove", "--retry", name], stdout=out,
                               stderr=out)
        self.sim.terminate()
        code = self.sim.wait(60)
        self.log.flush()
        with open(self.dir + "/sim.log") as f:
            text = f.read()
        subprocess.run(["losetup", "-d", self.loop], check=True)
        if code or "Traceback" in text:
            raise RuntimeError("simulator did not stop cleanly:\n" + text[-3000:])
        shutil.rmtree(self.dir)

    def log_devices(self):
        names = subprocess.check_output(["dmsetup", "ls"], universal_newlines=True)
        ours = [os.path.basename(p)[:-5]
                for p in glob.glob(self.dir + "/*/run/*/*.json")]
        return [line.split()[0] for line in names.splitlines()
                if any(line.startswith("msavol-" + k) for k in ours)]


class Guest:
    """I/O through a (fake) tapdisk."""

    def __init__(self, lab, pid):
        self.pid = pid
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(60)
        self.sock.connect("%s/tap-%d" % (lab.dir, pid))
        self.file = self.sock.makefile("rw")

    def _call(self, *message):
        self.file.write(json.dumps([message[0], message[1:]]) + "\n")
        self.file.flush()
        error, result = json.loads(self.file.readline())
        if error:
            raise OSError(error)
        return result

    def write(self, block, byte):
        self._call("write", block, byte)

    def read(self, block):
        return self._call("read", block)
