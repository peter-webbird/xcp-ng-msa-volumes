#!/bin/sh
# Builds the package into $1 (default: the current directory).
set -eu
out=$(readlink -f "${1:-.}")
src=$(readlink -f "$(dirname "$0")/..")
top=$(mktemp -d)
rpmbuild -bb --define "_topdir $top" --define "_rpmdir $out" --define "srcdir $src" \
    "$src/rpm/xcp-ng-msa-volumes.spec"
rm -r "$top"
