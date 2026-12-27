# HPE MSA storage for XCP-ng, one thin volume per disk

A storage driver for XCP-ng that gives every VM disk its own thin volume on an HPE MSA 2060
(Fibre Channel or iSCSI). XCP-ng's own LVM storage gives each disk its full size on the
array, and again for each snapshot. With this driver, the array does what it is good at: a
disk takes the space of what is in it, and a snapshot only that of the blocks that change
afterwards.

**Not ready for production. Do not use it for data you need.** It has passed its tests in a
lab with XCP-ng 8.3, against a simulated array over iSCSI, and its array commands work on a
real MSA 2060. The two have never been used together. Not tested yet: Fibre Channel, Windows
VMs, pools of three or more hosts, and more than hours of use. On the XCP-ng 9.0 Alpha,
backups do not work yet. It is not made or supported by HPE, Vates or the XCP-ng project.

[The manual](MANUAL.md) has the details: what works, all limits, high availability, disaster
recovery, moving disks, and how to build a lab without an MSA.

## Set it up

For a **test pool** with XCP-ng 8.3, up to date.

**1. Prepare the array.**
- Create a user with the *standard* role for the driver.
- Enable overcommit on the pool, and have more than about 400 GiB free in it.
- All hosts must be connected to the array over Fibre Channel or iSCSI, with multipathing on,
  and the array must list their initiators. With iSCSI, the hosts must log in to the array by
  themselves, also after a reboot. You do not create or map any volume.
- All hosts must also reach the array's management address over HTTPS.

**2. Build the package,** on any Linux machine that has `rpmbuild`:

    rpm/build.sh

**3. Install it on every host of the pool.** Do not do that while disks are moved, or while
snapshots or backups run.

    yum install ./xcp-ng-msa-volumes-0.1-1.xcpng8.3.noarch.rpm
    xe-toolstack-restart

**4. Get the fingerprint of the array's certificate.** This fails, and the error shows it.
Compare it with the certificate that a browser shows for the array.

    xe sr-probe type=msa-vol host-uuid=<host> device-config:address=<controller A> \
      device-config:username=<user> device-config:password=<password> \
      device-config:pool=A device-config:cert_sha256=0

Do the same with controller B's address.

**5. Create the storage,** once, on the pool master:

    xe sr-create type=msa-vol shared=true content-type=user name-label="MSA A" \
      device-config:address=<controller A>,<controller B> \
      device-config:username=<user> device-config:password=<password> \
      device-config:pool=A device-config:cert_sha256=<fingerprint A>,<fingerprint B>

The driver only changes volumes that it has created itself. Other volumes on the array, and
their mappings, stay as they are.

## Use it

The storage then shows up in Xen Orchestra like any other. New disks, snapshots, backups,
replication, live migration and moving disks from and to other storage work as usual. What is
different:

- **Watch the free space of the array's pool.** The disks can add up to more than the pool
  holds. When it is full, VMs that need more space get write errors. The driver refuses new
  disks and snapshots before that, but cannot stop existing disks from growing.
- **The array's management must be reachable** to start or reboot a VM, to take a snapshot,
  to create a disk, and for a live migration. Running VMs do not need it.
- **A disk can only be made larger while its VM is off.** After a revert to a snapshot, the
  array has to copy the whole disk first.
- **Backup jobs in Xen Orchestra** need *Use NBD* and changed block tracking switched on.
  Without them, every run copies the whole disk.
- **Do not let a VM reboot while its disks are moved live to this storage.** A bug in XCP-ng
  then loses what the VM wrote after the reboot, on any storage.
- **If a live move to this storage fails or is cancelled,** read
  [this](MANUAL.md#moving-disks-of-a-running-vm) before you repeat it.

To get rid of it, move all disks to other storage and destroy the SR. That also deletes its
last volume on the array. Then remove the package from all hosts with
`yum remove xcp-ng-msa-volumes`, and restart the toolstack.

## Design

    VM -> tapdisk -> multipath -> the disk's own volume on the array
                                  (the array keeps it thin, and makes its snapshots)

When a VM starts, the driver maps the volumes of its disks to that host only, and opens them.
When the VM stops, it unmaps them again. A snapshot or a clone is a snapshot on the array.

### What we chose, and why

- **One volume per disk, not one large LUN.** On a shared LUN, something on the hosts has to
  hand out space, make volumes larger while VMs write, and merge snapshots. An array with thin
  pools and snapshots already does all of that. So there is no LVM, no VHD or QCOW2, nothing
  to merge after a snapshot is deleted, and no service that has to be faster than a VM
  writes. The price: it only works with this kind of array, and within its limits, such as
  512 snapshots with the extended licence.
- **A plugin of the new kind (SMAPIv3).** SMAPIv1, XCP-ng's present kind, is to be replaced.
  And a plugin stands next to XCP-ng's own storage code: nothing of XCP-ng is changed or
  replaced, and its own tapdisk is used as it is.
- **The records are on the array too.** A small volume holds the names, sizes and relations of
  the disks, in two copies that are written in turn. So the storage can be connected to
  another pool, and a volume is only deleted because a record says so, never because one is
  missing.
- **The array's management is only for changes.** Reads and writes go straight from the host
  to the volume. If the management or the pool master is away, running VMs go on.
- **Only the pool master changes the records.** XCP-ng already has one master. Mapping a disk
  and opening it is done by the host that runs the VM.
- **Touch nothing else.** The names of the driver's volumes begin with a prefix of their SR,
  and every command that changes something refuses other names. Before a deletion, the
  volume's WWN is compared, too. The array's certificate is pinned.
- **If in doubt, everything has changed.** The driver keeps its own log of changed blocks for
  incremental backups. After a crash or an outage it does not guess: the next backup is
  larger, not wrong.
- **Refuse rather than risk data.** A disk that did not arrive completely in a move cannot be
  started. If a move out lacks the last writes, it fails, and the old disk stays. A move in is
  refused if the VM's writes do not arrive.
- **Work around bugs elsewhere in one place.** Testing found bugs in XCP-ng's toolstack that
  can lose data when disks are moved. The driver's answers to them are in one file,
  [`workarounds.py`](msavol/workarounds.py), one entry each, and can be switched off one by
  one when a bug is fixed.

### What it leaves to others

That a disk is open for writing on one host only is up to XCP-ng, and so is that a disk in use
is not deleted. The driver has no protection of its own for either. Warnings that the pool is
nearly full are up to the array and Xen Orchestra.

More about the parts of the code is in [the manual](MANUAL.md#how-it-is-built).

## Tests

`sim/msasim.py` plays an MSA: the same management commands, with thin volumes and snapshots
made by Linux. The tests run the driver on simulated hosts against it, and kill it in the
middle of its work. See [the manual](MANUAL.md#tests), also for
[a lab of three PCs](MANUAL.md#lab).

## Licence

[LGPL 2.1](LICENSE), like XCP-ng's storage manager.

Co-authored by Claude Opus 5.6, Anthropic's AI model.
