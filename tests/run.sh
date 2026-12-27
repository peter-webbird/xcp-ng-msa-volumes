#!/bin/bash
# Runs all tests, in parallel. Needs root, dm-thin, LIO with tcm_loop, and
# XAPI_STORAGE_LIB pointing at python3-xapi-storage's site-packages.
cd "$(dirname "$0")" || exit 1
export PATH=/usr/sbin:/usr/bin:/sbin:/bin PYTHONDONTWRITEBYTECODE=1
modprobe -a target_core_mod target_core_iblock tcm_loop dm_thin_pool || exit 1
out=$(mktemp -d)
start() { # name, command...
    local name=$1; shift
    { timeout 240 "$@" >"$out/$name" 2>&1; echo $? >"$out/$name.code"; } &
}
PYTHONPATH="..:$XAPI_STORAGE_LIB" start unit python3 -W ignore::ResourceWarning -m unittest -v test_unit
for case in Lifecycle ExistingSRs SharedDisks ChangedBlocks Failures Races \
        Growth CloneGrowth CopyRaces MovesOut BrokenMovesOut MovesIn BrokenMovesIn ForgottenMovesIn \
        BarelyBegunMovesIn Outages LateUnmap Uses Luns HeldLuns \
        StandardLifecycle StandardMovesIn StandardMovesOut; do
    start "$case" python3 -W ignore::ResourceWarning -m unittest -v "test_e2e.$case"
done
wait
failed=0
for code in "$out"/*.code; do
    [ "$(cat "$code")" = 0 ] || failed=1
    cat "${code%.code}"
done
rm -r "$out"
exit $failed
