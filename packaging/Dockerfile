# The build system for the standalone version. Horn takes its Python, GTK and C library from here,
# so the age of this system does not limit where Horn runs. GTK older than 4.20 crashes on new KDE.
FROM ubuntu:26.04
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
    gcc make patchelf ccache python3-dev python3-venv python3-gi python3-gi-cairo gir1.2-gtk-4.0 \
    librsvg2-common libglib2.0-bin fonts-dejavu-core binutils xvfb xauth >/dev/null \
 && python3 -m venv --system-site-packages /nuitka \
 && /nuitka/bin/pip install -q nuitka==4.4.4
