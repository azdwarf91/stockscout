#!/bin/sh
# Pull the latest Stock Scout code from GitHub and restart. Your .env and data/ are never touched.
set -e
cd "$(dirname "$0")"
git pull --ff-only
docker compose up -d --build
echo UPDATE-OK
