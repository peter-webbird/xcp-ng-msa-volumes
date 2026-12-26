#!/bin/bash
# Removes what a crashed test run left behind. Touches only the tests' own names.
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
cfg=/sys/kernel/config/target
pkill -f 'msasim.py .*--tag msalab'
pkill -f 'tests/dom0/tap-ctl daemon'
sleep 1
for tpg in "$cfg"/loopback/naa.6001405000000*/tpgt_1; do
    [ -d "$tpg" ] || continue
    for lun in "$tpg"/lun/lun_*; do
        [ -d "$lun" ] || continue
        find "$lun" -maxdepth 1 -type l -delete
        rmdir "$lun"
    done
    echo NULL >"$tpg/nexus"
    rmdir "$tpg" "$(dirname "$tpg")"
done 2>/dev/null
for hba in "$cfg"/core/iblock_9[0-2][0-9]; do  # 900 + the lab's number
    [ -d "$hba" ] && find "$hba" -mindepth 1 -maxdepth 1 -type d -exec rmdir {} + ; rmdir "$hba"
done 2>/dev/null
for state in /var/tmp/msavol-lab-[0-9]*/[ab]/run/*/*.json; do
    disk=$(basename "$state" .json)
    dmsetup ls | awk -v p="msavol-$disk-" 'index($1, p) == 1 {print $1}'
done | sort -u | xargs -r -n1 dmsetup remove --retry
dmsetup ls | awk '/^msalab[0-9]+-[0-9]/ {print $1}' | xargs -r -n1 dmsetup remove --retry
dmsetup ls | awk '/^msalab[0-9]+-pool/ {print $1}' | xargs -r -n1 dmsetup remove --retry
losetup -a | grep /var/tmp/msavol-lab- | cut -d: -f1 | xargs -r -n1 losetup -d
rm -rf /var/tmp/msavol-lab-[0-9]* /var/tmp/msavol-lab.lock
