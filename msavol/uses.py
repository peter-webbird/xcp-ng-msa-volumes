"""Where the disks of an SR are mapped and which host uses each, so that a VM can start
while the array's management is away, but not on two hosts at once.

  luns  {array volume: LUN}, for each that is mapped to all hosts at the same LUN
  used  {disk: {"host": UUID, "id": of this use}}, for each that a host may write to

A document of its own on the metadata volume, because the SR's records are locked for hours
while the array copies a disk. Only the pool master changes it, any host may read it.
"""
import contextlib
import copy

from msavol import host
from msavol.meta import SECOND, Meta


class Uses:
    def __init__(self, sr, device):
        self.sr = sr
        self.meta = Meta(device, SECOND)

    def load(self):
        if self.meta.blank():  # the SR is from a version without this
            return {"luns": {}, "used": {}}
        return self.meta.load()

    @contextlib.contextmanager
    def editing(self):
        """Never held while something else is waited for."""
        with host.lock("uses-" + self.sr):
            if self.meta.blank():
                self.meta.format({"luns": {}, "used": {}})
            doc = self.meta.load()
            before = copy.deepcopy(doc)
            yield doc
            if doc != before:
                self.meta.commit(doc)
