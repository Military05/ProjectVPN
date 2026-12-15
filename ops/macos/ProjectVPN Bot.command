#!/bin/zsh
set -eu
umask 077
BASE="$(cd "$(dirname "$0")" && pwd)"
exec "$BASE/ProjectVPN Xray.command" --group "$@"
