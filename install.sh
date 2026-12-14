#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
AUTOSTART_DIR="${HOME}/.config/autostart"

mkdir -p "${BIN_DIR}" "${APP_DIR}" "${AUTOSTART_DIR}"
chmod +x "${REPO_DIR}/gnome-mixer"
ln -sf "${REPO_DIR}/gnome-mixer" "${BIN_DIR}/gnome-mixer"

cat > "${APP_DIR}/dev.local.GnomeSoundMixer.desktop" <<EOF
[Desktop Entry]
Name=Sound Mixer
Comment=Modern GNOME vertical sound mixer for PipeWire
Exec=${BIN_DIR}/gnome-mixer
Icon=multimedia-volume-control
Terminal=false
Type=Application
Categories=AudioVideo;Audio;Mixer;GTK;
StartupNotify=true
StartupWMClass=dev.local.GnomeSoundMixer
EOF

cat > "${AUTOSTART_DIR}/dev.local.GnomeSoundMixer.desktop" <<EOF
[Desktop Entry]
Name=Sound Mixer
Comment=Keep GNOME Sound Mixer warm in the background for quick shortcut toggle
Exec=${BIN_DIR}/gnome-mixer --background
Icon=multimedia-volume-control
Terminal=false
Type=Application
X-GNOME-Autostart-enabled=true
EOF

update-desktop-database "${APP_DIR}" 2>/dev/null || true

echo "Installed gnome-mixer to ${BIN_DIR}/gnome-mixer"
echo "Bind a GNOME custom keyboard shortcut (for example Super+G) to:"
echo "  ${BIN_DIR}/gnome-mixer --toggle"
