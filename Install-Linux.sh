#!/bin/sh
# Portable installer entry point for Linux arm64 (and any POSIX shell).
cd "$(dirname "$0")" || exit 1
exec python3 scripts/manage.py "$@"
