#!/bin/sh
set -eu
cd "$(dirname "$0")"
exec .runtime/venv/bin/python setup_bot.py
