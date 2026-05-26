#!/usr/bin/env bash
set -euo pipefail

# Rocky Linux helper for webppt_slim0822 document conversion dependencies.
# Python packages are installed with: pip install -r requirements.txt

LO_VERSION="${LO_VERSION:-26.2.3}"
LO_BUILD="${LO_BUILD:-26.2.3.2}"
LO_TARBALL="LibreOffice_${LO_VERSION}_Linux_x86-64_rpm.tar.gz"
LO_URL="https://download.documentfoundation.org/libreoffice/stable/${LO_VERSION}/rpm/x86_64/${LO_TARBALL}"
LO_DIR="/tmp/LibreOffice_${LO_BUILD}_Linux_x86-64_rpm"

DNF_OPTS=(--disablerepo=packages-microsoft-com-prod)

sudo dnf -y "${DNF_OPTS[@]}" install \
  poppler-utils \
  google-noto-sans-cjk-fonts \
  libXinerama libX11-xcb libXcomposite libXdamage libXfixes libXrandr libXtst \
  libXrender libXext libSM libICE cups-libs cairo libxslt

if ! command -v soffice >/dev/null 2>&1; then
  cd /tmp
  rm -rf "${LO_DIR}" "${LO_TARBALL}"
  curl -L -o "${LO_TARBALL}" "${LO_URL}"
  tar -xzf "${LO_TARBALL}"
  sudo dnf -y "${DNF_OPTS[@]}" install "${LO_DIR}"/RPMS/*.rpm
  sudo ln -sf "/opt/libreoffice${LO_VERSION%.*}/program/soffice" /usr/local/bin/soffice
fi

soffice --version
pdftoppm -v 2>&1 | head -1
pdfinfo -v 2>&1 | head -1
pdftotext -v 2>&1 | head -1
