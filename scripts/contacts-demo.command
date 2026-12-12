#!/bin/sh
# Start only the isolated synthetic book, regardless of the current directory.
set -eu
cd "$(dirname "$0")/.."
exec python3 -B .agents/skills/apple-contacts-audit/scripts/review_server.py --demo --open
