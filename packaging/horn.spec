Name:           horn
Version:        @VERSION@
Release:        1
Summary:        Free, reversible Linux performance tuner
License:        MIT
URL:            https://github.com/a5alaf/horn
Source0:        horn-%{version}.tar.gz
BuildArch:      noarch
AutoReqProv:    no
Requires:       python3 >= 3.9
Requires:       python3-gobject
Requires:       (gtk4 >= 4.12 or typelib-1_0-Gtk-4_0 >= 4.12)
# The GUI loads cairo typelib data, which GTK itself does not pull in.
Requires:       (gobject-introspection or girepository-1_0)
Requires:       polkit
Recommends:     iw
Recommends:     ethtool

%description
Horn changes kernel, CPU, memory, storage, network and input settings for
speed and low latency, and can put every original value back.

%prep
%setup -q

%install
DESTDIR=%{buildroot} PREFIX=/usr ./install.sh

%post
systemctl daemon-reload 2>/dev/null || :

%preun
if [ "$1" = 0 ]; then
@PREREMOVE@
fi
:

%files
/usr/bin/horn
/usr/lib/horn
/usr/lib/systemd/system/horn.service
/usr/share/applications/local.horn.Horn.desktop
/usr/share/icons/hicolor/scalable/apps/local.horn.Horn.svg
/usr/share/licenses/horn
/usr/share/doc/horn
