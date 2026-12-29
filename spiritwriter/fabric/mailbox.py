"""Messages between agents on one machine, that only the agent they are for can open.

Run each agent as its own user. Each has a folder that it alone can write and
the others can read:

    /srv/agents/builder/card.json          its signed public keys
    /srv/agents/builder/out/tester/*.msg   what it sent to tester

A message is signed by its sender and sealed to its recipient. So the operating
system keeps an agent from touching another's folder or private keys, sealing
keeps it from reading what isn't addressed to it, and the signature shows who
wrote what.

    mail = Mailbox("/srv/agents", "builder")
    mail.join()
    mail.send("tester", "Build 41 is ready", shards=[notes])
    for message in mail.inbox():
        print(message.sender, message.text)

**This protects nothing between agents that run as the same user**: each can
read the other's private keys. :meth:`Mailbox.shared_users` finds them.

Everyone in the group can see who wrote to whom, when, and how much. An agent
with root, or with sudo, can read everything.

Needs PyNaCl: ``pip install 'spiritwriter[sealed]'``. There is a command too:
``spiritwriter-mail --help``. For setting up the users, see
``examples/08_agents_on_one_machine``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from spiritwriter.fabric.delivery import key_card, opening_key
from spiritwriter.fabric.sealed import (
    UnsealError, generate_owner_keypair, seal_for_owner, unseal_as_owner,
)
from spiritwriter.fabric.shard import AtomKind, MemoryShard, ShardAtom, _one_line, generate_signing_keypair

SCOPE = "agent:mail"
MAX_BYTES = 16 * 1024 * 1024
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


@dataclass(frozen=True)
class Message:
    """One message, checked: signed by ``sender`` and meant for whoever opened it."""

    id: str
    sender: str
    text: str
    sent_at: str  # as the sender says, in UTC
    shards: tuple[MemoryShard, ...] = ()
    file: str = ""  # which file it came in, as kept in the list of read ones


@dataclass
class Inbox:
    """What arrived. Iterate over it for the messages."""

    messages: list[Message] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)  # (file, why)

    def __iter__(self):
        return iter(self.messages)

    def __len__(self) -> int:
        return len(self.messages)


def _name(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise ValueError(f"An agent's name is lowercase letters, digits, - and _, not {name!r}")
    return name


def _file(sender: str, path: Path) -> str:
    """How the list of read messages names a file. Its sender chose the name, so it could hold anything."""
    return hashlib.sha256(f"{sender}/{path.name}".encode("utf-8", "surrogateescape")).hexdigest()[:32]


def _write(path: Path, data: bytes, mode: int) -> None:
    """Write all of it or nothing, with this mode whatever the umask."""
    tmp = path.with_name(f".{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _read(path: Path) -> bytes:
    """Read an ordinary file. Another agent chose what is there, so no links, pipes or giants."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not an ordinary file")
        data = f.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"larger than {MAX_BYTES} bytes")
    return data


class Mailbox:
    """One agent's end of the shared folder.

    Args:
        root: the shared folder, with a subfolder for each agent.
        name: this agent.
        home: where this agent's private keys and its list of read messages
            live. Nobody else may read it. Default ``~/.spiritwriter/mail``.
    """

    def __init__(self, root: str | Path, name: str, home: str | Path | None = None):
        self.root = Path(root)
        self.name = _name(name)
        self.home = Path(home) if home else Path.home() / ".spiritwriter" / "mail"

    # -- keys ---------------------------------------------------------------

    @property
    def _key_file(self) -> Path:
        return self.home / f"{self.name}.key"

    def join(self) -> None:
        """Make this agent's keys, if it has none, and publish its card."""
        folder = self.root / self.name
        if not folder.is_dir():
            raise FileNotFoundError(f"{folder} doesn't exist. Whoever set up {self.root} creates one for each agent.")
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self._key_file.exists():
            sign, public = generate_signing_keypair()
            box = generate_owner_keypair()
            _write(self._key_file, json.dumps({
                "sign": sign.hex(), "public": public.hex(), "open": box.private_key.hex(), "opens_with": box.public_key.hex(),
            }).encode(), 0o600)
        keys = self._keys()
        card = key_card(self.name, keys["opens_with"], keys["sign"])
        _write(folder / "card.json", json.dumps({"public": keys["public"].hex(), "card": card.to_json()}).encode(), 0o640)

    def _keys(self) -> dict[str, bytes]:
        try:
            raw = self._key_file.read_text("utf-8")
        except FileNotFoundError:
            raise FileNotFoundError(f"{self.name} has no keys here yet. Run join() first.") from None
        if os.name == "posix" and self._key_file.stat().st_mode & 0o077:
            raise PermissionError(f"{self._key_file} can be read by others. Run: chmod 600 {self._key_file}")
        return {k: bytes.fromhex(v) for k, v in json.loads(raw).items()}

    def _card(self, agent: str) -> tuple[bytes, bytes]:
        """An agent's signing key, and the key to seal to. Only that agent can write its folder."""
        path = self.root / _name(agent) / "card.json"
        try:
            d = json.loads(_read(path))
            public = bytes.fromhex(d["public"])
            card = MemoryShard.from_json(d["card"])
            opens = opening_key(card, public)
        except FileNotFoundError:
            raise LookupError(f"{agent} hasn't joined {self.root}") from None
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise PermissionError(f"{agent}'s card is damaged: {e}") from e
        if card.origin != agent:
            raise PermissionError(f"{agent}'s folder holds a card for {card.origin}")
        return public, opens

    # -- who ----------------------------------------------------------------

    def agents(self) -> list[str]:
        """Everyone who has joined."""
        os.listdir(self.root)  # say so if it is missing, or closed to us: glob() would just find nothing
        return sorted(p.parent.name for p in self.root.glob("*/card.json") if _NAME.fullmatch(p.parent.name))

    def shared_users(self) -> list[tuple[str, ...]]:
        """Agents that run as the same user, so nothing separates them."""
        owners: dict[int, list[str]] = {}
        if os.name == "posix":
            for a in self.agents():
                owners.setdefault((self.root / a / "card.json").lstat().st_uid, []).append(a)
        return [tuple(v) for v in owners.values() if len(v) > 1]

    # -- send and read --------------------------------------------------------

    def send(self, to: str, text: str, shards: Iterable[MemoryShard] = ()) -> str:
        """Send ``text``, and any shards, to one agent. Returns the message's id."""
        keys = self._keys()
        _, opens = self._card(to)
        attached = tuple(shards)
        for s in attached:
            s._check()
        # The recipient, the time and the attachments are inside what is signed, so the
        # message can't be passed on as one to somebody else, or have a shard swapped.
        letter = MemoryShard(atoms=[
            ShardAtom(text=text, kind=AtomKind.FACT, entity=to, key="message"),
            ShardAtom(text=datetime.now(timezone.utc).isoformat(timespec="microseconds"), kind=AtomKind.FACT, entity=to, key="sent"),
            ShardAtom(text=uuid.uuid4().hex, kind=AtomKind.FACT, entity=to, key="random"),
            *(ShardAtom(text=s.shard_id, kind=AtomKind.CONTEXT, entity=to, key="attached", value=str(i))
              for i, s in enumerate(attached)),
        ], scope=SCOPE, origin=self.name)
        letter.sign(keys["sign"])
        sealed = seal_for_owner(
            json.dumps({"letter": letter.to_json(), "shards": [s.to_json() for s in attached]}).encode("utf-8"), opens)
        if len(sealed) > MAX_BYTES:
            raise ValueError(f"The message is {len(sealed)} bytes sealed; the most is {MAX_BYTES}")
        out = self.root / self.name / "out"
        for folder in (out, out / to):
            folder.mkdir(exist_ok=True)
            os.chmod(folder, 0o2750)  # every time: a send that was cut off may have left it closed
        _write(out / to / f"{time.time_ns():020d}-{letter.shard_id[:16]}.msg", sealed, 0o640)
        return letter.shard_id

    def _open(self, path: Path, sender: str, keys: dict[str, bytes], signed_with: bytes) -> Message:
        d = json.loads(unseal_as_owner(_read(path), keys["open"]))
        letter = MemoryShard.from_json(d["letter"])
        letter.verify(signed_with)
        if letter.scope != SCOPE or letter.origin != sender:
            raise PermissionError(f"signed by {sender}, but not a message from it")
        if any(a.entity != self.name for a in letter.atoms):
            raise PermissionError("was written to another agent")
        parts = {a.key: a.text for a in letter.atoms if a.key != "attached"}
        shards = tuple(MemoryShard.from_json(s) for s in d["shards"])
        listed = [a.text for a in sorted((a for a in letter.atoms if a.key == "attached"), key=lambda a: int(a.value))]
        if [s.shard_id for s in shards] != listed:
            raise PermissionError("the attached shards are not the ones that were signed for")
        # A sender can sign anything, and what it signed goes on to be printed, sorted and stored.
        if not isinstance(parts["message"], str) or not isinstance(parts["sent"], str):
            raise ValueError("the text and the time have to be strings")
        sent = datetime.fromisoformat(parts["sent"]).astimezone(timezone.utc).isoformat(timespec="microseconds")
        for s in shards:
            s._check()
            if not isinstance(s.scope, str) or not isinstance(s.origin, (str, type(None))) or not all(
                    isinstance(a.text, str) for a in s.atoms):
                raise ValueError("an attached shard has fields of the wrong type")
        return Message(letter.shard_id, sender, parts["message"], sent, shards, _file(sender, path))

    def inbox(self, *, unread: bool = True, mark: bool = True) -> Inbox:
        """Messages to this agent, oldest first.

        By default only new ones, which then count as read; ``mark=False`` leaves
        them new. Files that can't be
        opened, or weren't written by the agent whose folder they are in, are in
        ``refused`` each time, until the sender removes them.
        """
        keys, got, seen = self._keys(), Inbox(), self._seen()
        new: set[str] = set()
        for sender in self.agents():
            folder = self.root / sender / "out" / self.name
            try:
                paths = sorted(p for p in folder.iterdir() if p.suffix == ".msg")
            except (FileNotFoundError, NotADirectoryError):
                continue  # it never wrote to us
            except OSError as e:
                got.refused.append((str(folder), str(e)))
                continue
            card: bytes | None = None
            for path in paths:
                if unread and _file(sender, path) in seen:
                    continue
                try:
                    card = card or self._card(sender)[0]
                    message = self._open(path, sender, keys, card)
                except FileNotFoundError:
                    continue  # removed by its sender just now
                except ImportError:
                    raise
                except (UnsealError, OSError, ValueError, KeyError, TypeError, AttributeError, LookupError) as e:
                    got.refused.append((str(path), str(e) or type(e).__name__))
                    continue
                except Exception as e:  # PyNaCl and cryptography errors
                    got.refused.append((str(path), f"not sealed to {self.name}, or not signed by {sender} ({type(e).__name__})"))
                    continue
                if message.id in new or (unread and message.id in seen):
                    continue
                new.add(message.id)
                got.messages.append(message)
        got.messages.sort(key=lambda m: (m.sent_at, m.id))
        if mark:
            self.mark_read(got)
        return got

    def _seen(self) -> set[str]:
        try:
            return set((self.home / f"{self.name}.read").read_text("utf-8").split())
        except FileNotFoundError:
            return set()

    def mark_read(self, messages: Iterable[Message]) -> None:
        """Leave these out of :meth:`inbox` from now on."""
        seen = self._seen()
        if new := {x for m in messages for x in (m.id, m.file) if x} - seen:
            _write(self.home / f"{self.name}.read", ("\n".join(sorted(seen | new)) + "\n").encode(), 0o600)

    def vouched(self, shard: MemoryShard, sender: str) -> tuple[bytes | None, str]:
        """Whether an attached shard is what it says it is: a key that signed it, if any, and what is wrong, or "".

        The sender signed the list of what it attached, so it answers for shards that say they are its
        own. One that says it is from somebody else needs that agent's signature. One that says nothing
        about who made it is only content, and can't be a statement about another shard.
        """
        if shard.origin is None:
            return None, "a statement about another shard, and nobody's" if ":attest:" in shard.scope else ""
        try:
            key = self._card(shard.origin)[0]
            shard.verify(key)
            return key, ""
        except Exception:  # no card, no signature, or not theirs
            return None, "" if shard.origin == sender else f"says it is from {shard.origin}, who didn't sign it"

    def prune(self, days: float) -> int:
        """Delete messages this agent sent more than ``days`` ago, read or not. Returns how many."""
        old = [p for p in (self.root / self.name / "out").glob("*/*.msg") if p.lstat().st_mtime < time.time() - days * 86400]
        for p in old:
            p.unlink()
        return len(old)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="spiritwriter-mail", description="Sealed messages between agents on one machine.")
    p.add_argument("--root", default=os.environ.get("SPIRITWRITER_MAIL_ROOT", "/srv/agents"), help="the shared folder")
    p.add_argument("--name", default=os.environ.get("SPIRITWRITER_MAIL_NAME"), help="this agent (or SPIRITWRITER_MAIL_NAME)")
    do = p.add_subparsers(dest="do", required=True)
    do.add_parser("join", help="make this agent's keys and publish its card")
    do.add_parser("who", help="list the agents, and say if any aren't separated")
    s = do.add_parser("send", help="send a message; without TEXT it is read from standard input")
    s.add_argument("to")
    s.add_argument("text", nargs="?")
    s.add_argument("--shard", action="append", default=[], type=Path, help="attach a shard's JSON file")
    i = do.add_parser("inbox", help="print new messages; prints nothing if there are none")
    i.add_argument("--all", action="store_true", help="include those already read")
    i.add_argument("--peek", action="store_true", help="leave them unread")
    i.add_argument("--save", type=Path, help="store attached shards in the shard store at this folder, except those that "
                                             "say they are from someone who didn't sign them")
    d = do.add_parser("prune", help="delete messages this agent sent")
    d.add_argument("--days", type=float, required=True, help="older than this")
    a = p.parse_args(argv)
    if not a.name:
        p.error("say who you are with --name or SPIRITWRITER_MAIL_NAME")
    try:
        mail = Mailbox(a.root, a.name)
        if a.do == "join":
            mail.join()
            print(f"{a.name} joined {a.root}")
        elif a.do == "who":
            print("\n".join(mail.agents()))
            for same in mail.shared_users():
                print(f"Not separated: {', '.join(same)} run as the same user and can read each other's keys.", file=sys.stderr)
        elif a.do == "send":
            text = a.text if a.text is not None else sys.stdin.read()
            print(mail.send(a.to, text, [MemoryShard.from_json(f.read_text("utf-8")) for f in a.shard]))
        elif a.do == "prune":
            print(f"Deleted {mail.prune(a.days)}")
        else:
            got = mail.inbox(unread=not a.all, mark=False)
            store = None
            if a.save and any(m.shards for m in got):
                from spiritwriter.fabric.store import ShardStore
                store = ShardStore(a.save)
            for m in got:
                print(f"--- Message from {m.sender}, {m.sent_at[:19]}Z")
                # Marked line by line, so that a message can't contain what looks like another one.
                print("\n".join("| " + _one_line(line) for line in m.text.splitlines()) or "| ")
                for s in m.shards:
                    key, wrong = mail.vouched(s, m.sender)
                    if store and not wrong:
                        store.put(s, trusted_keys=[key] if key else None)
                    print(_one_line(f"[shard {s.shard_id}, scope {s.scope}, from {s.origin or 'nobody in particular'}"
                                    f"{', signed' if key else ''}{', saved' if store and not wrong else ''}"
                                    f"{', NOT TO BE TRUSTED: ' + wrong if wrong else ''}]"))
            for path, why in got.refused:
                print(_one_line(f"Refused {path}: {why}"), file=sys.stderr)
            sys.stdout.flush()
            if not a.peek:
                mail.mark_read(got)  # only once it has been printed
    except (OSError, ValueError, LookupError, ImportError) as e:
        print(f"spiritwriter-mail: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
