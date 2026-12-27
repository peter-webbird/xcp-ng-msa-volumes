"""Entry point behind every Plugin.*, SR.*, Volume.* and Datapath.* symlink."""
import os
import sys
from urllib.parse import urlparse

import xapi
import xapi.storage.api.v5.datapath as datapath
import xapi.storage.api.v5.plugin as plugin
import xapi.storage.api.v5.volume as volume
from xapi.storage import log

from msavol.disk import Disk
from msavol.move import Move
from msavol.store import Store
from msavol.volumes import SRs, Volumes

VERSION = "0.1"


class Plugin(plugin.Plugin_skeleton):
    def __init__(self, kind):
        self.kind = kind

    def query(self, dbg):
        is_volume = self.kind == "volume"
        return {
            "plugin": "msa-vol" if is_volume else "msa",
            "name": "HPE MSA, one volume per disk" + ("" if is_volume else " (datapath)"),
            "description": "Thin disks and snapshots provided by an HPE MSA array",
            "vendor": "xcp-ng-msa-volumes", "copyright": "LGPL-2.1", "version": VERSION,
            "required_api_version": "5.0",
            "features": ["VDI_CREATE", "VDI_DESTROY", "VDI_RESIZE", "VDI_SNAPSHOT",
                         "VDI_CLONE", "VDI_CONFIG_CBT", "VDI_MIRROR", "VDI_MIRROR_IN",
                         "VDI_COMPOSE", "VDI_ATTACH_OFFLINE", "VDI_ACTIVATE_READONLY"
                         ] if is_volume else ["VDI_MIRROR_IN"],
            "configuration": {
                "address": "management address of each controller, comma-separated",
                "username": "array user with the standard role",
                "password": "its password",
                "cert_sha256": "certificate fingerprint of each controller",
                "pool": "A or B",
                "min_free_gib": "refuse new disks below this much free pool space",
            } if is_volume else {},
            "required_cluster_stack": []}

    def diagnostics(self, dbg):
        return "See /var/log/SMlog, on XCP-ng 9 journalctl -t SMAPIv3"


def _disk(uri):
    parts = urlparse(uri)
    return Disk(Store(parts.netloc), parts.path.strip("/"))


class Datapath(datapath.Datapath_skeleton):
    def attach(self, dbg, uri, domain):
        return {"implementations": _disk(uri).attach(domain)}

    def activate(self, dbg, uri, domain):
        _disk(uri).activate(domain)

    def activate_readonly(self, dbg, uri, domain):
        _disk(uri).activate(domain, True)

    def deactivate(self, dbg, uri, domain):
        _disk(uri).deactivate(domain)

    def detach(self, dbg, uri, domain):
        _disk(uri).detach(domain)

    def open(self, dbg, uri, persistent):
        pass

    def close(self, dbg, uri):
        pass

    def import_activate(self, dbg, uri, domain):
        return _disk(uri).import_activate(domain)


class Data(datapath.Data_skeleton):
    def mirror(self, dbg, uri, domain, remote):
        disk = _disk(uri)
        key = disk.start_move(remote)
        return ["MirrorV1", "/".join([disk.store.sr, disk.vdi, key])]

    def stat(self, dbg, operation):
        sr, vdi, key = operation[1].split("/")
        return Move(sr, vdi).status(key)


def main():
    log.log_call_argv()
    path = os.path.abspath(sys.argv[0])
    group, method = os.path.basename(path).split(".")
    kind = "datapath" if "/datapath/" in path else "volume"
    commands = {
        "Plugin": lambda: plugin.Plugin_commandline(Plugin(kind)),
        "SR": lambda: volume.SR_commandline(SRs()),
        "Volume": lambda: volume.Volume_commandline(Volumes()),
        "Datapath": lambda: datapath.Datapath_commandline(Datapath()),
        "Data": lambda: datapath.Data_commandline(Data()),
    }[group]()
    getattr(commands, method.lower())()
