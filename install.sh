#!/bin/sh
# Installs the driver under $1 (empty for the running system).
# $2 overrides Python's module directory.
set -eu
cd "$(dirname "$0")"
root=${1:-}
lib=${2:-$(python3 -c 'import sysconfig; print(sysconfig.get_path("purelib"))')}
script=/usr/libexec/xapi-storage-script

install -d "$root$lib/msavol" "$root/etc/xapi.d/plugins" "$root$script"
install -m 644 msavol/*.py "$root$lib/msavol/"
install -m 755 plugin/msavol "$root/etc/xapi.d/plugins/msavol"
install -d "$root/etc/xapi.d/vm-pre-migrate"
install -m 755 plugin/msavol-pre-migrate "$root/etc/xapi.d/vm-pre-migrate/50-msavol"
install -d "$root/etc/xapi.d/host-post-declare-dead"
install -m 755 plugin/msavol-host-dead "$root/etc/xapi.d/host-post-declare-dead/50-msavol"
install -d "$root/usr/lib/udev/rules.d"
install -m 644 plugin/61-msavol.rules "$root/usr/lib/udev/rules.d/"
install -m 755 plugin/msavol-plugin "$root$script/msavol-plugin"

link() { # directory, methods...
    dir="$root$script/$1"; shift
    install -d "$dir"
    for method; do ln -sf ../../msavol-plugin "$dir/$method"; done
}
link volume/org.xen.xapi.storage.msa-vol Plugin.Query Plugin.diagnostics \
    SR.probe SR.create SR.attach SR.detach SR.destroy SR.stat SR.ls \
    SR.set_name SR.set_description \
    Volume.create Volume.destroy Volume.stat Volume.snapshot Volume.clone \
    Volume.resize Volume.set Volume.unset Volume.set_name Volume.set_description \
    Volume.enable_cbt Volume.disable_cbt Volume.data_destroy \
    Volume.list_changed_blocks Volume.compose
link datapath/msa Plugin.Query Plugin.diagnostics Datapath.attach \
    Datapath.activate Datapath.activate_readonly Datapath.deactivate \
    Datapath.detach Datapath.open \
    Datapath.close Datapath.import_activate Data.mirror Data.stat
