#!/usr/bin/env bash
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")" && pwd)"
DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$DESKTOP_DIR"

cat > "$DESKTOP_DIR/puthipress.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=PuthiPress
Comment=Bangla & English PDF to EPUB 3 Studio
Exec="$APP_DIR/PuthiPress"
Icon=$APP_DIR/icon.png
Terminal=true
Categories=Office;Publishing;Utility;
StartupNotify=true
EOF

chmod +x "$DESKTOP_DIR/puthipress.desktop" "$APP_DIR/PuthiPress"
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
fi
echo "Installed desktop launcher: $DESKTOP_DIR/puthipress.desktop"
echo "You can now open PuthiPress from your application menu or run: $APP_DIR/PuthiPress"
