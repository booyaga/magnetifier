#!/usr/bin/env bash
# magnetifier installer for Linux: a venv, your rules.toml, a check, and
# optionally a systemd service.
#
#     ./install.sh [--with-zmq] [--service]
#
# --with-zmq  installs pyzmq into the venv (only for a magnetico zmq:// feed)
# --service   writes /etc/systemd/system/magnetifier.service for this folder
#             and this user, and starts it (asks for sudo)
#
# Transmission and the archive tools are not installed here; on Debian/Ubuntu:
#     sudo apt install transmission-daemon p7zip-full unrar
# and in /etc/transmission-daemon/settings.json (or ~/.config/transmission-daemon/)
# note "download-dir": that is magnetifier's staging folder. Keep "peer-port"
# fixed (the daemon's default) and, where the network advertises IPv6 that does
# not reach the internet, set "bind-address-ipv6": "::" so that Transmission 4.1
# does not tie trackers and web seeds to the dead address (README, "Transmission").
# Set "download-queue-enabled": false and "seed-queue-enabled": false too:
# magnetifier is the queue (max_active). Edit the file while the daemon is
# stopped; it rewrites settings.json when it exits.
#
# Safe to run again: it only creates what is missing.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

PY="${PYTHON:-python3}"
WITH_ZMQ=0
SERVICE=0
for a in "$@"; do
    case "$a" in
        --with-zmq) WITH_ZMQ=1 ;;
        --service) SERVICE=1 ;;
        *) echo "unknown option: $a (known: --with-zmq, --service)"; exit 2 ;;
    esac
done

# -- python ---------------------------------------------------------------
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    echo "python 3.11 or newer is needed (found: $("$PY" --version 2>&1 || echo none)); set PYTHON=/path/to/python3.11"
    exit 1
fi
echo "python $("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])') ($PY)"
if [ ! -x .venv/bin/python ]; then
    echo "creating .venv"
    "$PY" -m venv .venv
fi
if [ "$WITH_ZMQ" = 1 ]; then
    echo "installing pyzmq"
    .venv/bin/pip install -q -r requirements.txt
fi

# -- settings file --------------------------------------------------------
if [ ! -f rules.toml ]; then
    cp rules.example.toml rules.toml
    echo "rules.toml created from rules.example.toml"
fi

# -- tools on this machine --------------------------------------------------
for t in transmission-daemon 7z 7zz unrar; do
    if command -v "$t" >/dev/null 2>&1; then echo "found   $t ($(command -v "$t"))"; else echo "missing $t"; fi
done

# -- check ----------------------------------------------------------------
echo
.venv/bin/python magnetifier.py check || true

# -- service ----------------------------------------------------------------
if [ "$SERVICE" = 1 ]; then
    UNIT=/etc/systemd/system/magnetifier.service
    sudo tee "$UNIT" >/dev/null <<EOF
[Unit]
Description=magnetifier
After=network-online.target transmission-daemon.service
Wants=network-online.target

[Service]
User=$(id -un)
WorkingDirectory=$PWD
ExecStart=$PWD/.venv/bin/python magnetifier.py run
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    sudo systemctl daemon-reload
    sudo systemctl enable --now magnetifier
    echo "service magnetifier started; follow it with: journalctl -u magnetifier -f"
fi

echo
echo "next:"
echo "  .venv/bin/python magnetifier.py run --dry-run    (crawl and log, send nothing)"
echo "  .venv/bin/python magnetifier.py run              (for real; the page is on http://<this box>:5190/)"
