#!/bin/bash
set -e

# ── Python venv repair ────────────────────────────────────────────────────────
# The venv bundled in the .deb was built on the CI/dev machine for a specific
# CPython minor version (e.g. 3.12).  On the target machine that exact version
# may not be installed, or the symlinks inside the venv may point to the wrong
# prefix.  This block:
#   1. Discovers the Python version the venv expects (from lib/pythonX.Y/).
#   2. Looks for that exact version on the system.
#   3. If found, rewrites the symlinks and pyvenv.cfg — no network access needed.
#   4. If NOT found, it stops there and says so. It used to rebuild the venv
#      here, which meant running pip as ROOT against the network during a
#      package install: a package manager's post-install is the wrong place to
#      resolve dependencies, and a half-finished one left /opt in a state the
#      app then had to detect. The app repairs its own runtime on first launch
#      instead — unprivileged, in the user's home, retried on every launch
#      until it works (electron/runtime.js).

VENV=/opt/CineSort/resources/venv

# --- helpers ------------------------------------------------------------------
find_venv_python_version() {
    # Read lib/pythonX.Y to discover what the venv was built for.
    local libdir="$VENV/lib"
    [ -d "$libdir" ] || return 1
    local entry
    entry=$(ls "$libdir" 2>/dev/null | grep -E '^python[0-9]+\.[0-9]+$' | head -1)
    [ -n "$entry" ] && echo "$entry" | sed 's/python//'
}

# This script runs as ROOT, so it must never execute an interpreter that an
# unprivileged account could have planted or replaced. /usr/local/bin is
# root-owned on a standard system but not everywhere — Homebrew-on-Linux and
# similar setups make it user-writable — and a python3 dropped there would run
# as root at the next CineSort install or upgrade.
#
# Trusted means: the file, resolved through every symlink, and each directory
# above it, owned by root and writable by nobody else. The RESOLVED path is
# printed and is what gets executed: checking a link's target and then running
# the link would let the link be re-pointed in between.
resolve_trusted_executable() {
    local path
    path="$(readlink -f "$1" 2>/dev/null)" || return 1
    [ -n "$path" ] && [ -f "$path" ] && [ -x "$path" ] || return 1
    local resolved="$path"
    while :; do
        [ "$(stat -c %u "$path" 2>/dev/null)" = "0" ] || return 1
        case "$(stat -c %A "$path" 2>/dev/null)" in
            ?????w* | ????????w?) return 1 ;;   # group- or world-writable
        esac
        [ "$path" = "/" ] && break
        path="$(dirname "$path")"
    done
    echo "$resolved"
}

find_system_python() {
    # Try an explicit version first (highest first so we get the newest compatible).
    local want_ver="$1"   # e.g. "3.12" — may be empty
    local prefixes="/usr/bin /usr/local/bin"
    local trusted

    if [ -n "$want_ver" ]; then
        for pre in $prefixes; do
            if trusted="$(resolve_trusted_executable "$pre/python$want_ver")"; then
                echo "$trusted"; return 0
            fi
        done
    fi

    # Prefer the generic python3 binary and let IT report its version —
    # this works for any future minor (a hardcoded 13..9 loop silently
    # missed Python 3.14 on Fedora 44). Executed only once trusted.
    for pre in $prefixes; do
        trusted="$(resolve_trusted_executable "$pre/python3")" || continue
        if "$trusted" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
            echo "$trusted"; return 0
        fi
    done

    # Last resort: explicit versioned names (covers systems where python3
    # itself is <3.9 but a newer versioned interpreter is installed).
    for minor in 20 19 18 17 16 15 14 13 12 11 10 9; do
        for pre in $prefixes; do
            if trusted="$(resolve_trusted_executable "$pre/python3.$minor")"; then
                echo "$trusted"; return 0
            fi
        done
    done
    return 1
}

fix_venv_symlinks() {
    local py_path="$1"
    local py_ver="$2"   # e.g. "3.12"
    local bin="$VENV/bin"

    ln -sf "$py_path" "$bin/python3"
    local vlink="$bin/python$py_ver"
    ln -sf "$py_path" "$vlink"

    # Rewrite the home= line in pyvenv.cfg so the venv activates correctly.
    local cfg="$VENV/pyvenv.cfg"
    if [ -f "$cfg" ]; then
        local py_dir
        py_dir="$(dirname "$py_path")"
        sed -i "s|^home = .*|home = $py_dir|" "$cfg"
    fi
}

# --- main logic ---------------------------------------------------------------
if [ -d "$VENV" ]; then
    VENV_VER=$(find_venv_python_version || true)
    SYS_PY=$(find_system_python "$VENV_VER" || true)

    if [ -z "$SYS_PY" ]; then
        echo "WARNING: CineSort could not find Python 3.9+ on this system." >&2
        echo "         Install Python 3.9 or later, then re-run this setup:" >&2
        echo "           deb:  sudo dpkg --configure cinesort" >&2
        echo "           rpm:  sudo dnf reinstall cinesort   (or just relaunch the app)" >&2
    else
        SYS_MINOR="$("$SYS_PY" -c 'import sys; print(str(sys.version_info.major)+"."+str(sys.version_info.minor))')"

        if [ "$SYS_MINOR" = "$VENV_VER" ]; then
            # Exact match — just fix symlinks (fast, no network, no install).
            echo "CineSort postinst: fixing venv symlinks for Python $SYS_MINOR..."
            fix_venv_symlinks "$SYS_PY" "$SYS_MINOR"
        else
            # Version mismatch: the bundled C extensions are built for Python
            # $VENV_VER and cannot be reused under $SYS_MINOR. Deliberately NOT
            # rebuilt here — that is a network pip install as root. The app
            # does it on first launch, in the user's own home.
            echo "CineSort postinst: the bundled Python environment is built for" \
                 "$VENV_VER and this system has $SYS_MINOR."
            echo "                   CineSort will build its own environment on first" \
                 "launch (one-time, needs an internet connection)."
        fi
    fi
fi
# ─────────────────────────────────────────────────────────────────────────────

# ── Electron sandbox setup ────────────────────────────────────────────────────
# Preferred approach: make chrome-sandbox setuid root so the full Chromium
# sandbox works without --no-sandbox. This is safer than disabling the sandbox.
CHROME_SANDBOX=/opt/CineSort/chrome-sandbox
SANDBOX_READY=no
if [ -f "$CHROME_SANDBOX" ]; then
  chown root "$CHROME_SANDBOX" 2>/dev/null || true
  chmod 4755 "$CHROME_SANDBOX" 2>/dev/null || true
  # Did it actually take? A non-root install, a read-only /opt or a filesystem
  # mounted nosuid all leave it unprivileged, and then the sandbox launch fails
  # and drag-and-drop stops returning paths. The setuid bit is the portable
  # signal; ownership is whatever the chown above managed, and the app checks
  # both at startup anyway (electron/security.js).
  [ -u "$CHROME_SANDBOX" ] && SANDBOX_READY=yes
fi

# The fallback, and ONLY as a fallback: --no-sandbox in the desktop entry used
# to be added unconditionally, which disabled the sandbox the two commands
# above had just set up correctly. Now it is added only when they did not take,
# so a normal install runs sandboxed and a constrained one still runs.
DESKTOP=/usr/share/applications/cinesort.desktop
if [ -f "$DESKTOP" ]; then
  if [ "$SANDBOX_READY" = "yes" ]; then
    echo "CineSort postinst: chrome-sandbox is setuid root — keeping the Chromium sandbox on."
    # Remove the flag a previous version of this script may have added.
    sed -i 's|^\(Exec=.*cinesort\) --no-sandbox|\1|' "$DESKTOP"
  elif ! grep -q -- '--no-sandbox' "$DESKTOP"; then
    echo "CineSort postinst: chrome-sandbox could not be made setuid root — launching with --no-sandbox."
    # Rewrite any Exec= line that contains the cinesort binary but lacks
    # --no-sandbox. Works regardless of whether %U or other args are present.
    sed -i 's|^\(Exec=.*cinesort\)\(.*\)$|\1 --no-sandbox\2|' "$DESKTOP"
  fi
fi
# ─────────────────────────────────────────────────────────────────────────────

# ── Headless CLI launcher ────────────────────────────────────────────────────
# The CLI is the same Python package the app already ships; it just needs the
# bundled interpreter and the right cwd. A generated shim keeps that knowledge
# in the packaging layer instead of inside the application.
CLI_BIN=/usr/bin/cinesort-cli
if [ -x /opt/CineSort/resources/venv/bin/python3 ]; then
  cat > "$CLI_BIN" <<'CLI_EOF'
#!/bin/sh
# CineSort headless CLI — installed by the cinesort package.
#
# The interpreter is CHOSEN, not assumed. This used to exec the bundled venv
# unconditionally, so on a machine where that venv cannot run the app — a
# different Python minor version, or an arm64 install carrying the build
# machine's x86_64 extensions — the window worked (it had rebuilt a runtime in
# the user's home) and the CLI died on an ImportError. Same order and same
# check as the app: the user-local rebuild first, because it only exists when
# the bundled one could not be used, and each candidate must import what the
# backend imports before it is used. Mirrors electron/runtime.js.
cd /opt/CineSort/resources/app || exit 1
for py in "$HOME/.local/share/cinesort/venv/bin/python3" \
          /opt/CineSort/resources/venv/bin/python3; do
  [ -x "$py" ] || continue
  "$py" -c 'import pydantic_core, uvicorn, httpx, fastapi' 2>/dev/null || continue
  exec "$py" -m app.cli "$@"
done
echo "cinesort-cli: no usable Python runtime." >&2
echo "Launch the CineSort app once so it can build its runtime, then retry." >&2
exit 1
CLI_EOF
  chmod 755 "$CLI_BIN"
fi

# Refresh icon cache and desktop database
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t /usr/share/icons/hicolor/ 2>/dev/null || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database /usr/share/applications/ 2>/dev/null || true
fi
