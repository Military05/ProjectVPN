#!/bin/zsh
set -eu
umask 077
BASE="$(cd "$(dirname "$0")" && pwd)"
OUTPUT="$BASE/Recovery"
if [[ -L "$OUTPUT" ]]; then
    echo "Папка протоколов не должна быть ссылкой."
    exit 1
fi
mkdir -p "$OUTPUT"
exec "$BASE/ProjectVPN Xray.command" --recovery-report "$OUTPUT/ProjectVPN-restore-$(date -u +%Y%m%dT%H%M%SZ).json"
