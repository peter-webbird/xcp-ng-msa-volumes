# HPE MSA storage for XCP-ng

This driver gives each VM disk its own thin volume on an HPE MSA 2060 over Fibre Channel
or iSCSI. The array allocates space as the VM writes. Snapshots share unchanged blocks
with the original disk, so each snapshot needs space only for blocks that change.

**Prototype. Do not use it for data you need.** The driver passed lab tests on two
XCP-ng 8.3 hosts connected to a simulated array over iSCSI. Since 28 December 2026 it also
runs on a real MSA 2060 with three XCP-ng 8.3 hosts over Fibre Channel, so far with **one
Linux test VM** and no real data. The [manual](MANUAL.md#tests-on-a-real-array) lists what
passed there.

Not tested on a real array yet: many VMs or large disks, a full pool, controller failover,
a longer loss of a Fibre Channel path, a host crash, high availability and runs lasting
weeks. No one has tested Windows guests.

**Backups do not work on the December 2026 XCP-ng 9.0 Alpha.** Both Xen Orchestra
backups and `xe vdi-export` fail with this driver. Otherwise a version from 28 December
passed its lab tests there. Release 0.1 is newer and has not been run on 9.0.

HPE, Vates and the XCP-ng project did not make this driver and do not support it.

To try it without an MSA, [build a lab with three PCs](MANUAL.md#lab).
The [manual](MANUAL.md) covers [features and limits](MANUAL.md#what-works),
[high availability](MANUAL.md#high-availability) and [disaster recovery](MANUAL.md#disaster-recovery).

## Set it up

Use an up-to-date XCP-ng 8.3 **test pool**. The example uses pool A on the array.

### 1. Prepare the array and hosts

- Create a user on the array with the *standard* role for the driver.
- Enable overcommit on the array pool and leave more than about 400 GiB free.
- Connect every host over Fibre Channel or iSCSI. Enable multipathing and check that
  the array lists each host's initiators. For iSCSI, configure each host to log in
  automatically, including after a reboot. The driver creates and maps the volumes.
- Check that every host can reach both controllers over HTTPS on the management network.

### 2. Get the package

Download the RPM for XCP-ng 8.3 from the
[releases](../../releases) and copy it to
every host. Or build it: from the project root on a Linux machine with `rpmbuild`, run
`rpm/build.sh`, which makes packages for XCP-ng 8.3 and 9.0.

### 3. Install on every host

Wait until all disk moves, snapshots and backups have finished. If the pool also uses
XOSTOR, avoid restarting the toolstack just after these jobs finish.
[The lab saw data loss in this situation](MANUAL.md#install).

On each host, run these commands from the directory containing the RPM:

    yum install ./xcp-ng-msa-volumes-0.1-1.xcpng8.3.noarch.rpm
    xe-toolstack-restart

### 4. Verify each controller's certificate

Replace the placeholders in angle brackets with your values. Use an XCP-ng host UUID
for `<host>` and the controller's management address for `<controller A>`.

    xe sr-probe type=msa-vol host-uuid=<host> device-config:address=<controller A> \
      device-config:username=<user> device-config:password=<password> \
      device-config:pool=A device-config:cert_sha256=0

The probe deliberately fails because `0` cannot match the certificate. Compare the
SHA-256 fingerprint in the error with the one your browser shows for that controller.
Repeat with controller B. Use the fingerprints below only after you verify both.

### 5. Create the shared storage repository (SR)

Run this once on the XCP-ng pool master:

    xe sr-create type=msa-vol shared=true content-type=user name-label="MSA A" \
      device-config:address=<controller A>,<controller B> \
      device-config:username=<user> device-config:password=<password> \
      device-config:pool=A device-config:cert_sha256=<fingerprint A>,<fingerprint B>

The driver manages its own volumes and leaves unrelated volumes and their mappings alone.

## Use it

The SR appears in Xen Orchestra. You can create disks, take snapshots, back up and
replicate VMs, migrate running VMs between hosts and move disks between SRs.

### Space and availability

- **Watch free space on the array pool.** The disks can grow beyond the pool's capacity.
  By default the driver refuses new disks and snapshots below 400 GiB free. Existing
  disks can still fill the pool. In the lab, VMs got write errors when they needed new
  space. A real MSA may behave differently. If it makes writes wait, entire hosts could hang.
- **Keep the management network available.** Creating a disk, taking a snapshot, and so
  every backup, need it, and so does the first start of a VM on this SR. After that, a VM
  can start, reboot and migrate without it. Running VMs never need it.
- **If a host fails for good and high availability is off,** tell XCP-ng with
  `xe host-declare-dead uuid=<host>` before you start its VMs elsewhere. Be sure that the
  host is off. Until then, the driver refuses to open their disks on another host.
- **Shut down the VM before growing a disk.** To grow a clone or a disk reverted to a
  snapshot, the array must first copy the whole disk. Allow room for the copy. Until it
  finishes, no one can create, snapshot or delete disks on this SR.

### Backups and replication

In Xen Orchestra, enable *Use NBD* and *changed block tracking* (CBT) for incremental
backups and replication. CBT records which blocks the VM has written since the last
snapshot. Without these settings, backups copy the whole disk every time.
See the [separate settings for XOSTOR replication](MANUAL.md#replication-to-and-from-xostor).

### Moving disks between SRs

Turn off CBT before moving a running VM's disks. XCP-ng refuses the move with CBT enabled.

- **Prevent reboots during a live move to this SR**, including automatic reboots after
  updates. XAPI, the XCP-ng management service, can lose every write after the reboot,
  report success and delete the original disk. This bug also affects other storage.
- **Do not shut down the VM during a live move out of this SR.** XAPI may report success
  even if the move did not finish.
- **If a live move to this SR fails or you cancel it,** follow the
  [recovery instructions](MANUAL.md#moving-disks-of-a-running-vm) before retrying.
  The next move can fail too. If the toolstack restarted, wait several minutes for
  cleanup. Check that the VM runs correctly on its original disks before deleting
  any copies or snapshots left behind.

### Remove the driver

Move all disks to other storage, then destroy the empty SR. This deletes its last
volume, which holds the SR's records. On every host, run `yum remove xcp-ng-msa-volumes`
and then `xe-toolstack-restart`.

## Design

The driver plugs into SMAPIv3, the newer version of XCP-ng's storage management
interface. It uses XCP-ng's existing storage components unchanged, including tapdisk,
the process that handles a VM's disk reads and writes.

    VM -> tapdisk -> multipath -> the disk's volume on the MSA

### Why one volume per disk?

With one large shared logical unit (LUN), the hosts would have to divide up the space,
grow disks fast enough to keep up with writes and merge snapshot data. The MSA already
manages thin volumes and snapshots. Both snapshots and clones use array snapshots.
The hosts need no LVM, VHD or QCOW2 layer, no service to grow disks as VMs write and
no merge after a snapshot is deleted.

This ties the driver to the array and its limits. The MSA allows 512 snapshots with
the extended licence. Clones count towards that limit. A deleted disk keeps its space
until its last snapshot or clone is gone.

### Who manages the disks?

The XCP-ng pool master alone updates the SR's records, so the driver needs no separate
system to choose a writer. A small volume on the array holds two copies of the disk
names, sizes and relationships. The master writes to each copy in turn. The records
travel with the SR when you [connect it to another pool](MANUAL.md#connecting-an-sr-that-exists-already).
**Never connect the same SR to two XCP-ng pools at once.**

When a VM starts for the first time, the master maps its volumes to all hosts, and they
stay mapped. Its host finds them on the SAN and opens them. When the VM stops, the host
closes them. So a VM can start on any host while the array's management is down. Reads and
writes go directly to the array, so running VMs also continue without the pool master.
The price: only about 160 disks can be in use at once in the pool if they are to start this
way, and every host could reach every disk.

### What the driver checks

- **One host per disk.** The SR's records say which host uses a disk. Before another host
  may write to it, the driver asks the first one, and refuses if the disk is still open
  there or the host does not answer. XCP-ng's own storage does the same. A host that hangs
  and comes back can still write what it had begun. Only fencing prevents that, which is
  part of high availability.
- **Volume identity.** The driver checks controller certificates against the configured
  fingerprints. It refuses to change volumes outside the SR's name prefix. A missing
  disk record never triggers deletion. Before deleting a volume, the driver checks
  its unique identifier (WWN) unless creation stopped before it could record one.
- **Backup history.** If a crash or outage leaves a change log in doubt, the driver
  reports that every block changed. The next backup may copy the whole disk.
- **Disk moves.** The driver blocks use of a disk marked incomplete. For live moves
  from older drivers such as LVM and NFS, it refuses the move if it detects that VM
  writes are missing. It cannot detect the reboot case above. If the last writes
  cannot be copied during a move out, the move fails and the original disk stays.
- **XCP-ng bugs.** [workarounds.py](msavol/workarounds.py) keeps workarounds together
  so developers can disable each one separately when testing a fix. Some rely on
  XAPI internals and need retesting after updates.

### What XCP-ng must enforce

The driver relies on XCP-ng not to delete a disk that is in use, and to know when a host
is dead. The array and Xen Orchestra provide low-space warnings.

See the [guide to the source files](MANUAL.md#how-it-is-built) and the
[list of workarounds](MANUAL.md#workarounds).

## Tests

[The simulator](sim/msasim.py) answers MSA management commands and uses Linux to
create thin volumes and snapshots. The tests run the driver on simulated hosts and
kill processes partway through operations to check recovery.

The manual explains how to [run the tests](MANUAL.md#tests) and how to
[test with two XCP-ng hosts and a third PC running the simulator](MANUAL.md#lab).

## Licence

The driver uses the [GNU Lesser General Public License 2.1](LICENSE).

Co-authored by Claude Opus 5.6, Anthropic's AI model.
