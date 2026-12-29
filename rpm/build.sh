#!/bin/sh
# Builds a package for each version of XCP-ng into $1 (default: the current directory).
set -eu
out=$(readlink -f "${1:-.}")
src=$(readlink -f "$(dirname "$0")/..")
top=$(mktemp -d)
build() { # version of XCP-ng, of its Python
    # The package would otherwise name the computer that built it.
    rpmbuild -bb --define "_topdir $top" --define "_rpmdir $out" --define "srcdir $src" \
        --define "_buildhost localhost" \
        --define "dist .xcpng$1" --define "lib /usr/lib/python$2/site-packages" \
        "$src/rpm/xcp-ng-msa-volumes.spec"
}
build 8.3 3.6
build 9.0 3.12
rm -r "$top"
