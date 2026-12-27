# Build: rpm/build.sh
Name:      xcp-ng-msa-volumes
Version:   0.1
Release:   1%{dist}
Summary:   XCP-ng storage driver with one thin HPE MSA volume per VM disk
License:   LGPL-2.1
BuildArch: noarch
# Not installed on XCP-ng 9.0 Alpha by default. It is what runs such drivers.
Requires:  xapi-storage-script
Requires:  python3-xapi-storage, device-mapper-multipath, blktap
AutoReqProv: no
%global __os_install_post %{nil}
# The default (zstd) is unreadable for the rpm of XCP-ng 8.3.
%global _binary_payload w9.gzdio

%description
A SMAPIv3 plugin. Disks, snapshots and clones are volumes of an HPE MSA array,
so snapshots only use the space of the blocks that change.

%install
sh %{srcdir}/install.sh %{buildroot} %{lib}

%files
%{lib}/msavol
/etc/xapi.d/plugins/msavol
/etc/xapi.d/vm-pre-migrate/50-msavol
/etc/xapi.d/host-post-declare-dead/50-msavol
/usr/lib/udev/rules.d/61-msavol.rules
/usr/libexec/xapi-storage-script/msavol-plugin
/usr/libexec/xapi-storage-script/volume/org.xen.xapi.storage.msa-vol
/usr/libexec/xapi-storage-script/datapath/msa

%post
udevadm control --reload || :
python3 -c 'from msavol.volumes import SRs; SRs.keep()' ||
    echo "Restart this host once, while the array's management works." >&2
echo "Run 'xe-toolstack-restart' to load the msa-vol storage type."
