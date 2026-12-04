#!/usr/bin/env bash
# Start the acbuild web UI. Everything it needs is in the Python standard
# library, so there is nothing to install.
#
#   ./run.sh                      listen on 127.0.0.1:8770
#   ./run.sh --port 9000          different port
#   ./run.sh --host 0.0.0.0 --token "$(openssl rand -hex 16)"
#
# Off localhost, always pass --token: this app can check out arbitrary refs
# and start builds. The safest remote access is an SSH tunnel:
#   ssh -L 8770:127.0.0.1:8770 <this-host>
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
exec python3 app.py "$@"
