#!/bin/sh
# Pull the latest Stock Scout code from GitHub and restart. Your .env and data/ are never touched.
set -e
cd "$(dirname "$0")"
git pull --ff-only
docker compose up -d --build
# remove leftover copies of old versions so the disk doesn't fill up
docker image prune -f >/dev/null
echo UPDATE-OK
