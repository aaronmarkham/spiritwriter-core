#!/usr/bin/env bash
# Try to get past the separation between two agents that have both joined.
#
#   sudo ./check.sh builder tester
#
# Sends one real message from the first to the second. Their mail stays unread.
set -uo pipefail

ROOT=${ROOT:-/srv/agents}
MAIL=${MAIL:-spiritwriter-mail}
[ "$(id -u)" = 0 ] || { echo "Run this with sudo." >&2; exit 1; }
[ $# = 2 ] || { echo "Usage: sudo $0 SENDER RECIPIENT" >&2; exit 1; }
a=$1 b=$2 bad=0
as() { local who=$1; shift; sudo -H -u "agent-$who" "$@"; }
ok() { echo "  ok      $1"; }
no() { echo "  FAILED  $1"; bad=1; }
can() { local what=$1; shift; if "$@" >/dev/null 2>&1; then ok "$what"; else no "$what"; fi; }
cannot() { local what=$1; shift; if "$@" >/dev/null 2>&1; then no "$what"; else ok "$what"; fi; }

word="check-$RANDOM$RANDOM"
key="$(getent passwd "agent-$b" | cut -d: -f6)/.spiritwriter/mail/$b.key"
[ -f "$key" ] || { echo "$b hasn't joined." >&2; exit 1; }

can    "$a sends to $b" as "$a" "$MAIL" --root "$ROOT" --name "$a" send "$b" "$word"
file=$(ls -t "$ROOT/$a/out/$b/"*.msg 2>/dev/null | head -1)
[ -n "$file" ] || { echo "Nothing was sent, so there is nothing to check." >&2; exit 1; }
cannot "the file shows none of the text" grep -q "$word" "$file"
cannot "$a can't read $b's keys" as "$a" cat "$key"
cannot "$a can't write in $b's folder" as "$a" touch "$ROOT/$b/fake"
cannot "$a can't replace $b's card" as "$a" cp "$ROOT/$a/card.json" "$ROOT/$b/card.json"
cannot "$b can't delete $a's message" as "$b" rm -f "$file"
cannot "$b can't change $a's message" as "$b" sh -c "echo x >> '$file'"
cannot "$b can't write in $a's folder" as "$b" touch "$ROOT/$a/out/$b/fake.msg"
cannot "$b can't replace $a's card" as "$b" cp "$ROOT/$b/card.json" "$ROOT/$a/card.json"
cannot "$a can't add a name of its own" as "$a" mkdir "$ROOT/someone-else"
cannot "$a can't become root" as "$a" sudo -n true
got=$(as "$b" "$MAIL" --root "$ROOT" --name "$b" inbox --peek 2>/dev/null)
[[ $got == *"Message from $a"*"$word"* ]] && ok "$b reads it, and sees that $a wrote it" || no "$b reads it, and sees that $a wrote it"
exit $bad
