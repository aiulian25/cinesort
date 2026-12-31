#!/bin/bash
set -e

# Remove the CLI shim postinst generated (not tracked by the package manager).
# The previous package can be removed after its replacement installed the shim.
case "${1:-}" in
    remove|purge|0|"") rm -f /usr/bin/cinesort-cli ;;
esac

if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t /usr/share/icons/hicolor/ 2>/dev/null || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database /usr/share/applications/ 2>/dev/null || true
fi
