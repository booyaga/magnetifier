#!/usr/bin/env bash
# magnetifier installer for Linux: a venv, your rules.toml, a check, and
# optionally magnetifier's own Transmission and a systemd service.
#
#     ./install.sh [--transmission] [--with-zmq] [--service]
#
# --transmission  builds magnetifier's own Transmission (the daemon of the
#                 official 4.1.4 release, its source checked by hash) into
#                 transmission/4.1.4, and sets rules.toml to use it: own = true,
#                 the url on 127.0.0.1:9092 when it was the usual 9091. run
#                 starts and stops it. The build needs, on Debian/Ubuntu:
#                     sudo apt install build-essential cmake pkg-config libcurl4-openssl-dev libssl-dev
#                 and takes a few minutes; a Transmission you already have is
#                 left alone.
# --with-zmq      installs pyzmq into the venv (only for a magnetico zmq:// feed)
# --service       writes /etc/systemd/system/magnetifier.service for this folder
#                 and this user, and starts it (asks for sudo)
#
# The archive tools are not installed here; on Debian/Ubuntu:
#     sudo apt install p7zip-full unrar
# Without --transmission (own = false), magnetifier uses a Transmission of
# yours at [transmission] url; for a packaged transmission-daemon, note its
# "download-dir" (magnetifier's staging folder), keep "peer-port" fixed, set
# "bind-address-ipv6": "::", "download-queue-enabled": false and
# "seed-queue-enabled": false, while the daemon is stopped (README,
# "Transmission").
#
# Safe to run again: it only creates what is missing.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

PY="${PYTHON:-python3}"
WITH_ZMQ=0
SERVICE=0
OWN=0
for a in "$@"; do
    case "$a" in
        --transmission) OWN=1 ;;
        --with-zmq) WITH_ZMQ=1 ;;
        --service) SERVICE=1 ;;
        *) echo "unknown option: $a (known: --transmission, --with-zmq, --service)"; exit 2 ;;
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
for t in 7z 7zz unrar; do
    if command -v "$t" >/dev/null 2>&1; then echo "found   $t ($(command -v "$t"))"; else echo "missing $t"; fi
done

# -- magnetifier's own transmission ----------------------------------------------
if [ "$OWN" = 1 ]; then
    .venv/bin/python magnetifier.py transmission install
    .venv/bin/python - <<'EOF'
import config, own_transmission as o
c = config.load_config("rules.toml")
t = c.transmission
changed = []
if not t["own"]:
    t["own"] = True
    changed.append("own = true")
if t["url"] == config.TRANSMISSION["url"]:
    t["url"] = o.EXAMPLE_URL
    changed.append("url " + o.EXAMPLE_URL)
if changed:
    config.save_config(c)
    print("rules.toml: " + ", ".join(changed))
EOF
fi

# -- check ----------------------------------------------------------------
echo
.venv/bin/python magnetifier.py check || true

# -- service ----------------------------------------------------------------
if [ "$SERVICE" = 1 ]; then
    UNIT=/etc/systemd/system/magnetifier.service
    # KillSignal=SIGINT ends run like Ctrl+C, in order; KillMode=mixed sends it to run alone,
    # which then stops its own Transmission, and systemd's last kill still reaches everything.
    sudo tee "$UNIT" >/dev/null <<EOF
[Unit]
Description=magnetifier
After=network-online.target transmission-daemon.service
Wants=network-online.target

[Service]
User=$(id -un)
WorkingDirectory=$PWD
ExecStart=$PWD/.venv/bin/python magnetifier.py run
Environment=PYTHONUNBUFFERED=1
KillSignal=SIGINT
KillMode=mixed
TimeoutStopSec=60
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
    sudo systemctl daemon-reload
    sudo systemctl enable --now magnetifier
    echo "service magnetifier started; follow it with: sudo journalctl -u magnetifier -f"
fi

echo
echo "next:"
echo "  .venv/bin/python magnetifier.py run              (crawl, store, download; the page is on http://<this box>:5190/)"
echo "  .venv/bin/python magnetifier.py run --dry-run    (crawl and log only: nothing is downloaded)"
