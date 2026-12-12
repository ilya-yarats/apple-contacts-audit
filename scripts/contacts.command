#!/bin/sh
# Start an empty local session, regardless of the current directory.
set -eu
cd "$(dirname "$0")/.."
exec python3 -B .agents/skills/apple-contacts-audit/scripts/review_server.py --open
