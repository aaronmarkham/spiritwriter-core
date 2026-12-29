#!/usr/bin/env bash
# One Linux user per agent, and a folder where each can write only its own part.
#
#   sudo ./setup.sh builder tester writer
#
# Makes the group "agents", the users "agent-builder" and so on, and /srv/agents.
# Running it again adds agents and leaves the others alone.
# To undo: sudo userdel -r agent-builder (deletes that user's home folder), and so on.
set -euo pipefail

ROOT=${ROOT:-/srv/agents}
GROUP=${GROUP:-agents}

[ "$(id -u)" = 0 ] || { echo "Run this with sudo." >&2; exit 1; }
[ $# -gt 0 ] || { echo "Usage: sudo $0 NAME..." >&2; exit 1; }
for name in "$@"; do
  [[ $name =~ ^[a-z0-9][a-z0-9_-]{0,24}$ ]] || { echo "Not a usable name: $name" >&2; exit 1; }
done

getent group "$GROUP" >/dev/null || groupadd "$GROUP"
# Owned by root, so that no agent can take another's name.
install -d -o root -g "$GROUP" -m 0750 "$ROOT"
for name in "$@"; do
  user="agent-$name"
  id "$user" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$user"
  usermod -aG "$GROUP" "$user"
  chmod 0700 "$(getent passwd "$user" | cut -d: -f6)"
  # The 2 makes new files belong to the group.
  install -d -o "$user" -g "$GROUP" -m 2750 "$ROOT/$name"
  echo "$user is ready. Next: sudo -iu $user spiritwriter-mail --name $name join"
done
