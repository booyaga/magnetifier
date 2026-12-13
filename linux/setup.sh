#!/usr/bin/env bash
# magnetifier's installer for Linux, with questions in the terminal:
#
#     bash linux/setup.sh
#
# Finds python3 3.11 or newer (or PYTHON=/path/to/python3), then runs
# linux/setup.py with it. For scripts and CI, install.sh does the same work
# without questions. MAGNETIFIER_PLAIN=1 asks plain questions instead of
# dialogs, and then also reads the answers from a pipe.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."

if [ "${MAGNETIFIER_PLAIN:-}" != 1 ] && ! { [ -t 0 ] && [ -t 1 ]; }; then
    echo "linux/setup.sh asks questions, so it needs a terminal. Without one, use install.sh (its options are at its top)."
    exit 2
fi
for py in "${PYTHON:-}" python3 python3.13 python3.12 python3.11; do
    [ -n "$py" ] || continue
    if command -v "$py" > /dev/null 2>&1 && "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2> /dev/null; then
        exec "$py" linux/setup.py "$@"
    fi
done
echo "python 3.11 or newer was not found (python3 is $(python3 --version 2>&1 || echo missing))."
echo "On Debian/Ubuntu: sudo apt install python3 python3-venv; or set PYTHON=/path/to/python3.11."
exit 1
