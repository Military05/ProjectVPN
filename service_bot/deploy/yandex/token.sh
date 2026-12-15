#!/bin/bash
# Run by the owner at a private interactive terminal, never via chat.
set -euo pipefail
umask 077
[[ $EUID = 0 && -t 0 && -d /etc/family ]]
read -r -s -p 'Новый токен BotFather для того же бота (ввод скрыт): ' token
printf '\n'
[[ $token =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo 'Проверьте формат токена'; exit 1; }
file=$(mktemp /etc/family/.token.XXXXXXXX)
trap 'rm -f -- "$file"' EXIT
printf '%s' "$token" > "$file"
unset token
mv "$file" /etc/family/telegram.token
