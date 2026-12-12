#!/bin/sh
# Launch only the local editor. The optional example is opened from inside it.
set -eu
cd "$(dirname "$0")"
exec python3 -B scripts/review_server.py --open
