Name:           horn
Version:        @VERSION@
Release:        1
Summary:        Free, reversible Linux performance tuner
License:        MIT
URL:            https://github.com/a5alaf/horn
Source0:        horn-%{version}-x86_64.tar.gz
ExclusiveArch:  x86_64
AutoReqProv:    no
Requires:       polkit
Recommends:     iw
Recommends:     ethtool

%description
Horn changes kernel, CPU, memory, storage, network and input settings for
speed and low latency, and can put every original value back.

%prep
%setup -q -n horn-%{version}-x86_64

%install
DESTDIR=%{buildroot} PREFIX=/usr ./install.sh

%post
systemctl daemon-reload 2>/dev/null || :
systemctl try-restart horn-auto.service 2>/dev/null || :

%preun
if [ "$1" = 0 ]; then
@PREREMOVE@
fi
:

%files
/usr/bin/horn
/usr/lib/horn
/usr/lib/systemd/system/horn.service
/usr/lib/systemd/system/horn-auto.service
/usr/share/applications/local.horn.Horn.desktop
/usr/share/icons/hicolor/scalable/apps/local.horn.Horn.svg
/usr/share/licenses/horn
/usr/share/doc/horn
