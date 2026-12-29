# Manual

What the driver is, how to set it up and why it is made this way is in the
[README](README.md). This has the details.

**Status: prototype.** In December 2026 it passed its [lab tests](#lab) on two XCP-ng 8.3
hosts with a simulated array, over iSCSI with one and two paths. That includes Xen
Orchestra's backup, replication, restore and warm migration, outages, host crashes,
toolstack restarts and a full pool. Since 28 December 2026 it also runs on a real MSA 2060,
with one test VM, see [below](#tests-on-a-real-array). **Not tested anywhere yet:** Windows
VMs, more than 40 disks mapped at once, and runs of weeks.

**XCP-ng 9.0 Alpha:** on two hosts, starting, stopping, restarts, snapshots, live migration,
moves, graphs, lost paths and a full pool passed. **Backups with Xen Orchestra and
`xe vdi-export` fail there,** on December 2026's Alpha, for every SR whose disks are not VHD
or QCOW2, also XCP-ng's own: XAPI asks tapdisk which blocks are in use, and tapdisk cannot
say. That needs a fix in XCP-ng. High availability is not in that Alpha. These tests were made
with a version from 28 December; release 0.1 has not been run on 9.0.

## What works

| | |
|---|---|
| Create, delete, grow a disk | yes, with the VM off |
| Snapshot, revert, clone, snapshot of a running VM | yes, made by the array |
| Live migration of a VM between hosts of the pool | yes |
| Changed block tracking for Xen Orchestra backups and replication | yes |
| Moving disks to or from another SR while the VM runs | yes, no changed block tracking meanwhile |
| The same while the VM is off | yes, [with a workaround](#moving-disks-of-a-vm-that-is-off) for a bug in XAPI |
| Finding an SR that exists already, to connect it to a new pool | yes |
| High availability, and disks that several VMs share | yes, no changed block tracking for those |
| The VMs' definitions on the SR, for disaster recovery | yes, by `xe-backup-metadata` |
| Suspend, snapshot with memory | yes |
| Graphs of disks in Xen Orchestra | yes; after an update, once the VM has been restarted or migrated; without multipathing they can be missing for a while |

Things to know before choosing it:

- **Taking a snapshot, creating a disk and the first start of a VM need the array's
  management network.** Running VMs do not, and later starts, reboots, live migrations and
  restarts of hosts do not either. Exceptions: a VM needs it once more after a revert or
  after a clone was grown, on a new or reinstalled host (where it also takes 30 seconds
  longer for each disk), and if its disk gave its LUN away (see below). A VM whose disks are
  reset at each start always needs it. Moving disks away from this SR works without it.
  The SR's free space is not up to date then.
- Before a live migration, the driver checks that the target host can open the disks, and
  stops it otherwise; the VM runs on. If a VM is lost in a migration all the same, it can
  neither be started nor shut down: run `xl destroy <domid>` and `xe-toolstack-restart` on
  the host it came from, then start it.
- **About 160 disks can be mapped to all hosts at once,** for all SRs of this driver
  together, as all hosts see a disk at the same LUN. When all these LUNs are taken, a disk
  that no host has open gives its LUN away, and gets another one the next time. That only
  works while all hosts answer. Otherwise, or if more disks are in use, a disk is only
  mapped to the host that opens it, for which each host has another 30 LUNs, which it also
  uses to read snapshots. Such a disk needs the array's management at each start.
- **After a host has died without high availability,** its VMs only start elsewhere once
  XCP-ng knows that it is dead: `xe host-declare-dead uuid=<host>`. `xe vm-reset-powerstate`
  is not enough. Until then, a start waits for over 3 minutes and is then refused.
  Be sure that the host is off, or two hosts may write to one disk.
- VMs that ran before an update from a version without this get both, the mapping to all
  hosts and the check for a second host, when they are started again or migrated. Update all
  hosts before that.
- The array allows 512 snapshots with the extended licence, and 1023 volumes per
  host. Clones count as snapshots.
- The array cannot grow clones, which includes a disk that was reverted to a snapshot.
  The driver has the array copy such a disk to a new volume first. The pool needs room
  for the copy, and **until it is done XCP-ng cannot create, snapshot or delete any
  disk of this SR**, so backups wait, and fail after about two hours. Running VMs
  notice nothing, but the disk's own VM only starts when the copy is done.
  Should the toolstack restart meanwhile, then starting the VM gives up the copy, and
  the disk has to be resized again.
- A deleted disk keeps its space until its last snapshot or clone is deleted too.
- A pool that fills up stops writes for everything in it. The driver refuses new
  disks and snapshots below `min_free_gib` (default 400, about where the array's own
  high threshold is),
  but it cannot stop existing disks from growing. Watch the pool's free space.
  Past its high threshold an overcommitted pool also switches off write-back
  caching, which slows down every write. If the pool is full: in the lab,
  a VM that needed new space got write errors, and worked again once space was freed and
  the VM restarted. A VM that wrote to space it already had did not notice. How a real MSA
  answers is not known. If it lets writes wait instead, whole hosts can hang.
- Snapshots took 0.1 to 2 seconds on an idle MSA 2060. Its management can get slow,
  with 16 seconds just to connect; the cause is not known. Snapshots then take
  longer, but running VMs do not wait for them. The driver waits up to 3 minutes for
  a command.
- The management of a controller can also hang, while its disks go on. On the MSA 2060 used
  for the tests that happened to each controller once, to one of them before the driver was
  installed. Log in to the other controller with SSH and run `restart mc a` or
  `restart mc b`; one of them needed `restart mc b full`. That does not touch the disks.
- An SR takes one snapshot at a time. In the lab each took 2 to 3 seconds in all, and the
  last of six started together was done after 15 to 20. On the real array, a VM with two
  disks took about 9 seconds.
- After a host has crashed, deleting a disk takes up to half a minute longer for each disk,
  until XCP-ng notices that the host is gone. The driver asks every host whether a failed
  move left the disk open. In the lab that lasted for less than 90 seconds.
- If a host loses all its paths to the array, its VMs wait. After about 90 seconds they get
  disk errors, by XCP-ng's multipath settings for the MSA 2060 (`no_path_retry 18`). Its LVM SRs
  on the array do the same. Restart those VMs once the paths are back.
- If a controller does not answer, the driver tries the next one in `address`. That takes
  up to a minute, or 20 seconds if the controller accepts the login but not commands.
  The host then keeps using the one that worked, until that one fails or the host
  restarts. To go back earlier, delete `/var/run/msavol/controller-*` there.

## Install

Download the package from the
[releases](../../releases), or build it with
`rpm/build.sh` on any Linux machine that has `rpmbuild`. Then,
on every host of the pool, install the one for its version of XCP-ng (`xcpng8.3` or
`xcpng9.0`):

    yum install ./xcp-ng-msa-volumes-0.1-1.xcpng8.3.noarch.rpm
    xe-toolstack-restart

If the pool also uses XOSTOR, do not restart the toolstack while snapshots, backups or moves
run or have just ended: in the lab, XOSTOR once lost a VM's recent data that way.

On the array, create a user with the *standard* role for this driver, and enable
overcommit on the pool. Then, once per pool:

    xe sr-create type=msa-vol shared=true content-type=user name-label="MSA A" \
      device-config:address=<controller A>,<controller B> \
      device-config:username=<user> device-config:password=<password> \
      device-config:pool=A device-config:cert_sha256=<fingerprint>

The pool needs more than about 400 GiB free. Past its high threshold (`show pools`
lists it) the array itself refuses to create volumes, starting with this SR's own
small one, so lowering `min_free_gib` does not help. Free some space first.

In Xen Orchestra, backup and replication jobs need *Use NBD* and changed block
tracking (CBT) switched on. Without them every run copies the whole disk.

## Connecting an SR that exists already

For example after installing the hosts again. The disks keep their names and UUIDs. Which
VM they belong to is in the [backup](#disaster-recovery), if there is one.

**Never connect an SR to two pools at the same time.** Neither notices the other in time,
and both write to its records. Disconnect it from the old pool first, or be sure that
its hosts are off for good. The SR's volumes stay mapped to the old hosts, so unmap them on
the array: `unmap volume initiator <old hosts' initiators> <volumes>`, for all whose names
begin with the SR's prefix.

List the SRs in a pool of the array. This only reads:

    xe sr-probe type=msa-vol host-uuid=<host> device-config:address=... \
      device-config:username=... device-config:password=... device-config:pool=A \
      device-config:cert_sha256=...

Then introduce the SR, and connect every host of the pool to it:

    xe secret-create value=<password>
    xe sr-introduce uuid=<SR> type=msa-vol shared=true content-type=user name-label="MSA A"
    xe pbd-create sr-uuid=<SR> host-uuid=<host> device-config:sr_uuid=<SR> \
      device-config:password_secret=<uuid of the secret> device-config:address=... \
      device-config:username=... device-config:pool=A device-config:cert_sha256=...
    xe pbd-plug uuid=<PBD>

`xe pbd-destroy` also deletes the PBD's secret, so make a new one to connect it again.
**After `xe sr-create`, all hosts use the same secret, so `xe pbd-destroy` for one host takes the
array's password away from all of them.** Running VMs go on, but the driver can no longer change
anything on the array. Then connect every host again, one at a time: move its VMs away, `xe pbd-unplug`,
`xe pbd-destroy`, and the commands above, with a new secret. Going by XAPI's source, `xe pool-eject`
and `xe host-forget` do not delete it; that is not tested.

## Disaster recovery

This keeps the definitions of all VMs on the SR itself, on a disk of 1 GiB. Run it on the
pool master, the first time with `-c`, then for example every night:

    xe-backup-metadata -c -u <SR>

In a new pool, connect the SR as above, then restore the VMs that have disks on it:

    xe-restore-metadata -u <SR> -m sr

It asks for a typed `yes`. Two limits of these tools:

- They do not keep the VMs' snapshots. The snapshots' disks stay on the SR.
- Of a VM and its replica made by Xen Orchestra, only the first is restored, also with
  `--force`, as both have the same MAC seed. So better keep replicas on another SR. Or
  delete the replica's VM record, and import the VM from its file on the backup disk:
  `xe vm-import filename=<VM>.vmmeta sr-uuid=<SR> --metadata --preserve`.

XAPI's own replication (`xe sr-enable-database-replication`) refuses this SR. With XAPI
26.1.23 it cannot work for any driver of this kind (SMAPIv3): XAPI forgets which pool the
data belongs to, and after a restart it no longer updates it.

## High availability

    xe pool-ha-enable heartbeat-sr-uuids=<SR>

Hosts attach the heartbeat disk while they boot, before XAPI runs. The first time, that
needs the array's management network, and its password. So hosts with high availability keep
the password in `/etc/msavol`, for root only, as XAPI does in its own database. If the array
does not answer, XAPI tries again. Once attached, the heartbeat only needs the SAN. Nothing
deletes the password when high availability is switched off; you can do that yourself then.

## Replication to and from XOSTOR

The settings of Xen Orchestra's job that worked in the lab, with XOSTOR on the other side:

| | NBD | Purge snapshot data when using CBT |
|---|---|---|
| From this SR to XOSTOR | on | on |
| From XOSTOR to this SR | on | off |

Without NBD, a job from this SR copies everything on each run, and a job to this SR fails
from the second run on. XOSTOR's documentation advises against NBD, so ask Vates first.

## Moving disks of a running VM

Written for XAPI 26.1.23, which XCP-ng 8.3 has. XAPI refuses to move a disk with changed
block tracking, so switch that off first.

- **From this SR to any other:** the VM's host copies the disk, then what the VM changed
  meanwhile, and so on until less than 128 MiB is left. If the VM writes faster than the
  copy goes, this does not end: cancel it. When XAPI stops the VM, the rest is copied
  before it continues elsewhere. If that fails, or the VM has rebooted meanwhile, the
  move fails and the VM stops. Its disk here is complete. Do not shut the VM down during
  a move: XAPI may take that for a success.
- **To this SR from an older driver (LVM, NFS):** the driver receives what the VM writes
  and what XAPI copies at the same time, straight into the new disk. A disk that did not
  arrive completely cannot be started; delete it, the original is still there.
  XAPI leaves such disks open if the toolstack restarted meanwhile. The driver then closes
  them itself.
- **Back to this SR, with snapshots:** snapshots that came to XOSTOR, LVM or NFS from a
  driver of this kind (SMAPIv3), or from this one before it had `wrong-content-id`
  [below](#workarounds), can get each other's data on the way back. Before such a move, do
  this for each of them: `xe vdi-param-remove uuid=<snapshot's disk>
  param-name=other-config param-key=content_id`.
- **QCOW2 disks with snapshots:** on XCP-ng 8.3, delete all snapshots of such a VM before you
  move it, to this SR or any other. Otherwise XCP-ng itself can leave another snapshot's data
  where a disk should be empty, and report success. This driver cannot prevent that. Seen in
  the lab between two ordinary SRs, with a VM that was reverted once. VHD disks are not
  affected. To see which disks are QCOW2:
  `xe vdi-list params=uuid,name-label,sm-config | grep -i -B2 qcow2`.
- After a move that failed or was cancelled, the next one of the same VM may fail too, with
  `MIRROR_FAILED` or a long error that does not say why. The driver refuses it if the VM's
  writes do not arrive, see `stale-mirror` [below](#workarounds). The VM runs on with all its
  data. In the lab, the try after that worked in two of three cases, and in the third after
  switching the VM off and on. Other SRs may lack this check and lose writes, so switch the
  VM off and on before a move to those.
- Such a move also leaves disks on this SR: copies and their snapshots, attached to no VM.
  Nothing deletes them by itself. Delete them once the VM runs well; its own disks are still
  on the old SR.
- **Data loss, not only with this SR: do not let the VM reboot during a move to here,** also
  not by itself after an update. XAPI then goes on without the new writes, reports success
  and deletes the old disk. The driver cannot tell this from the end of a good move.
- If a toolstack restart breaks off a move, do not repeat it within the next minutes. XAPI
  may still be cleaning up, and then forgets to finish the second move. With this SR the
  move then fails at the end (`Failed during Synchronisation point 4`), and the VM hangs. Its
  disks on the old SR are complete. In the lab, a toolstack restart on the VM's host switched
  the VM off, and it started from there; one on the other host removed the paused copy.
- Rarely, XAPI gives two disks of a VM the same short name. The move is then refused with
  `several disks are being received`; move the disks one at a time.
- At the end of a move, the VM stands still. On a real array that took 11 seconds for a move
  from XOSTOR to this SR, and 10 seconds the other way; a normal live migration took 8 there.
  In a lab with a slow or busy array it was 14 to 30 seconds. So move one disk at a time,
  when little else is going on.
- A copy may take days. The driver only gives up if the other side does not answer at all
  for 10 minutes. Restarting the toolstack of either host does end the move.

### Moving disks of a VM that is off

This works in both directions. From this SR, the driver works around a bug in XAPI 26.1.23
that concerns all drivers of this kind (SMAPIv3): XAPI never closes the new disk and keeps
the move on record. The next time the toolstack of that host restarts, XAPI takes the move
for unfinished and **deletes the new disk**, when the original is long gone.

So when XAPI detaches the old disk, the driver asks it to close the new one, then checks
that XAPI has the move no longer on record. If not, the move fails, and the original stays
as it was. In the lab, moved disks survived a restart of the toolstack, and so did the
original after a move that failed.

- If a move fails, the log on the host that made the copy says `the move of ... is given up`
  and why. XAPI may show another reason. A useless copy can stay on the other SR; delete it.
- Until all disks of the VM are moved, do not copy one of them with `xe vdi-copy`, and do
  not attach it to another VM. The move then fails at the end. If that happens on another
  host, XAPI also leaves the VM without the disk; the original is intact, attach it again.
- The closing and the check use internals of XAPI, which an update may change; moves with
  the VM off then fail. XAPI's own fix (xapi-project/xen-api#7334) was in no release in
  December 2026, and is not enough alone. Keep the [workaround](#workarounds)
  `moved-disk-stays-open` until a release has the rest too, see its comment in
  `workarounds.py`.

### Warm migration

Xen Orchestra's *warm migration* is another way. It needs one more setting, in
`config.toml` of xo-server, followed by a restart of xo-server:

    [xapiOptions]
    preferNbd = true

Without it, the second step fails when the old VM is already shut down and blocked
from starting. Nothing is lost then: unblock it with `xe vm-param-remove uuid=<uuid>
param-name=blocked-operations param-key=start` (and again with `start_on`), and start
it. With the setting, it worked in the lab.

## How it stays safe

- Every command that changes the array refuses a volume whose name lacks this SR's
  own prefix (`xv` + 4 characters + `-`). Deleting also checks the volume's WWN.
- Disks are mapped to all hosts that have the SR, snapshots only to the host that reads
  them, at LUN 64 to 254. Mappings of other volumes, including host group mappings, are read
  to avoid their LUNs, and never changed. A host finds a disk by its LUN, but only opens it
  if the array gives it the right WWN.
- Disks stay mapped until they are deleted, also when a host leaves the pool or the SR is
  forgotten. Exceptions, until the VM's next start: a clone or a reverted disk that was grown,
  and a disk that gave its LUN away. To take them away from a host for good, use `unmap
  volume initiator <host's initiators> <volumes>` on the array.
- Before a host writes to a disk, the pool master records that. A second host is refused
  while the first has the disk open or does not answer. A VM that reboots while XAPI or the
  master is away still starts again on its own host. The records are in `uses.py`'s document
  on the `...-meta` volume.
- The hosts never start a software RAID that they find on a VM's disk: that is what
  `/usr/lib/udev/rules.d/61-msavol.rules` is for. If one runs anyway, the SR does not connect
  to that host. After a reboot, Xen Orchestra only shows it as disconnected: connect it by
  hand to see the error, which names the RAID. Stop it with `mdadm --stop /dev/<name>`, and check
  the VM's RAID, as the host may have written to it. Hosts that boot from a software RAID of
  their own were not tested; there, one could start before the rule is loaded. XCP-ng itself does not start a VM's LVM.
  Do not run `vgchange -ay` without a name on a host.
- Array volumes are deleted only because the driver's records say so, never because
  a record is missing. Records are written before and after each change, in two
  alternating copies on a small volume named `...-meta`.
- If anything about the change tracking is uncertain (a crash, a host that does not
  answer, an outage of the array), it reports "everything changed". The backup is then
  larger, never wrong.
- A VM can be stopped while the array is away. The host closes the disk at once, so it
  writes nothing later. For a snapshot, it asks the array every 30 seconds to unmap it.
- A tracked disk switches to a new change log just before the array's snapshot, which
  pauses it for a moment on its own host. If that is interrupted, the host resumes
  the disk after 10 seconds.

Logs are in `/var/log/SMlog`, marked `SMAPIv3`. On XCP-ng 9 there is no such file; use
`journalctl -t SMAPIv3`.

## How it is built

The driver has the two parts of
[XAPI's storage interface](https://xapi-project.github.io/xapi-storage/), SMAPIv3:

| Files | |
|---|---|
| `volumes.py` | the *Volume* part: creates, deletes and snapshots disks on the array |
| `disk.py`, `move.py` | the *Datapath* part: connects disks to VMs, and moves them to other SRs |
| `store.py`, `meta.py`, `uses.py` | what both share: the SR's records, kept on the array itself |
| `array.py`, `host.py` | the array's management; this host's devices and tapdisk |
| `cluster.py`, `plugin/msavol` | how the hosts of the pool talk to each other, through XAPI |
| `plugin/msavol-host-dead` | what XAPI calls when a host is dead: its disks may be used elsewhere |
| `workarounds.py`, `plugin/msavol-pre-migrate` | what is only there because of bugs elsewhere |

The interface's documentation, a draft, advises against some things that the driver does:

- **It needs XAPI for more than workarounds.** Only the host that runs a VM can switch its
  disk's change log, so the pool master has to reach that host at each snapshot. XCP-ng's
  own drivers do the same. XAPI also keeps the array's password. All of that is in
  `cluster.py`.
- **The Datapath part knows the SR's records**, because they say where a disk is mapped and
  which host uses it, and because of the change logs.
- **Closing or detaching a disk can fail**, if that ends the move of the disk, and the new
  one lacks something. Otherwise XAPI would delete the original.
- **An SR with disks is not deleted**, instead of deleting them too.
- **The SR always calls itself healthy.** XAPI 26.1.23 stops scanning an SR that does not.

### Workarounds

Each is one or a few functions in `msavol/workarounds.py`, with what is known about a fix.
To see whether one is still needed, add its name to `STANDARD` in that file on all lab
hosts. The driver then does what it would without the bug. If what the table describes no
longer happens, delete the workaround as the file says. Checks that keep an incomplete disk
from being used are no workarounds, and stay.

| Name | Without it |
|---|---|
| `moved-disk-stays-open` | **Data loss:** after moving a disk whose VM is off, XAPI deletes the new disk when it starts the next time |
| `change-log-lost` | **Wrong backups:** after an outage of the storage, an incremental backup can lack changes |
| `late-attach` | A live migration kills the VM if the target host cannot open its disks |
| `silent-give-up` | A move that XAPI gave up long ago can stop the VM later, or prevent snapshots |
| `stale-mirror` | After a failed or cancelled live move to here, the next one can end with the VM stopped |
| `copies-stay-open` | After a move to here that failed, the next move of the VM can fail, and deleting the copies can stall `lvs`, and so every LVM SR, on a host |
| `stat-before-close` | A VM's disk stays open if the VM is stopped while the storage is away |
| `tapdisk-sleeps` | A snapshot can pause a VM for up to 10 minutes |
| `replica-read-only` | Replicas on other SRs cannot be written by Xen Orchestra |
| `wrong-content-id` | **Data loss:** after a VM that was reverted was moved here with its snapshots, one of them, or its disk, can have another one's data where it should be empty |
| `clone-without-type` | A clone or a disk that was reverted cannot be moved to XOSTOR |
| `backup-disk-uuid` | `xe-restore-metadata` needs `-o` to find the backup |

## Lab

Three PCs: two XCP-ng 8.3 hosts in a pool, and one with a recent Linux (AlmaLinux
9 or Debian 12) that plays the array. No Fibre Channel is needed: the driver
treats iSCSI the same way, and `sim/msasim.py` answers the same management
commands as the MSA.

1. On each XCP-ng host, find its IQN in `/etc/iscsi/initiatorname.iscsi`.
2. On the third PC, with an empty disk (**it will be erased**):

       modprobe -a target_core_iblock iscsi_target_mod dm_thin_pool
       python3 sim/msasim.py --data /dev/sdX --state /var/lib/msasim \
         --portal <its IP> --initiator host1=<IQN 1> --initiator host2=<IQN 2>

   It prints `cert_sha256=...`. User and password are both `sim`, the pool is `A`.
3. On each XCP-ng host:

       iscsiadm -m discovery -t sendtargets -p <its IP>
       iscsiadm -m node -p <its IP> --op update -n node.startup -v automatic
       iscsiadm -m node -p <its IP> --login

4. Install the driver. For the simulator's disks, replace `600c0ff` with `6001405` in
   `/usr/lib/udev/rules.d/61-msavol.rules` on both hosts. Then create the SR as above, plus
   `device-config:min_free_gib=1` if the disk is smaller than about 400 GiB (only the
   simulator allows that).

Then check, in this order (by 28 December 2026 all of it was done, except the last item,
about the heartbeat disk with multipathing): start a VM; live-migrate it; snapshot it under load;
revert; grow a disk after the revert; replicate it with Xen Orchestra twice and see
that the second run is incremental; move the disk of a running, unimportant VM from
an LVM SR to this one and back, while it writes; pull the power of the host running it,
run `xe host-declare-dead` and start it on the other; make the array's management
unreachable, restart a host and start VMs on it; restart the pool master's toolstack during snapshots; fill
the pool past `min_free_gib`; enable high availability, reboot a host, then pull its
power; back up the VMs' definitions, connect the SR to a newly installed pool and restore
them there; enable multipathing and repeat, and after a reboot with high availability on,
see that `device` in the heartbeat disk's `/var/run/msavol/<SR>/<disk>.json` is a
`/dev/mapper/` path.

## Tests on a real array

On 28 and 29 December 2026, with an MSA 2060 (firmware IN210P003), three XCP-ng 8.3 hosts, each
cabled directly to both controllers over Fibre Channel, and one Linux VM (HVM) with two
disks of about 25 GiB. The VM wrote and read back all the time, and disks were compared by
checksum. All of this passed:

| | |
|---|---|
| Snapshots, reverting, deleting snapshots in any order | no write waited for more than 0.3 seconds |
| Growing a disk, also one that was reverted | the array copied 20 GiB in about 25 seconds |
| Live migration between all three hosts | the VM stood still for about 8 seconds |
| Moving a disk to XOSTOR and back, VM off and running | 72 GiB with its snapshots in about 6 minutes |
| Backup to S3 and replication to XOSTOR with Xen Orchestra | the second run only sent changes; restored copies were identical |
| The array's management blocked | the VM rebooted, migrated and started on another host; a snapshot was refused after 2 minutes |
| Restarting a host | the SR was back by itself |
| Resetting one of a host's two array ports, then the other | one write waited for 2 seconds |
| 12 hours of random writes | no error |

Three faults that only showed there, or while looking into them, are fixed: disks that were
mapped could not be copied, reverted disks could not be moved to XOSTOR, and moving a VM with
snapshots here could mix up their data. **Use release 0.1 or newer.**

Still open on a real array: many VMs, large disks, a full pool, controller failover, a path
that is away for minutes, a host that crashes, high availability, and runs of weeks. Before
growing a clone of some hundred GiB that matters, try it with test data and compare that.

## Tests

    XAPI_STORAGE_LIB=<python3-xapi-storage's site-packages> tests/run.sh

Needs root on a Linux machine with dm-thin and LIO's `tcm_loop`. It creates its own
block devices and removes them again. `tests/clean.sh` cleans up after a crash.
