"""Shard store — local cache with DHT-ready interface.

Storage layout (content-addressed, like git objects):
    shards/
        ab/
            cd1234...json    # shard file, first 2 chars as directory
        index.json           # scope → [shard_id] mapping for fast lookup
        refs/                # named refs (like git branches)
            project-csp.ref  # pointer to latest shard for a scope

Local-first: everything is files. DHT layer wraps this with
network resolution when a shard_id isn't found locally.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, TypeVar

from cryptography.exceptions import InvalidSignature

from spiritwriter.fabric._filelock import exclusive
from spiritwriter.fabric.emitter import parse_trace_ref
from spiritwriter.fabric.shard import (
    AtomKind, AtomStatus, DecayClass, MemoryShard, ShardAtom, ShardRef,
    pubkey_thumbprint, public_key_of,
)
from spiritwriter.fabric.crypto import EncryptedShard, encrypt_shard, decrypt_shard, DecryptionError
from spiritwriter.fabric.entitlement import (
    EntitlementToken, validate_capability, validate_scope,
    is_expired, get_shard_key, Capability,
)
from spiritwriter.fabric.network import NetworkResolver

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# Between a scope and the shard that the attestations in it are about.
_ATTEST = ":attest:"


def _public_keys(keys: Iterable[bytes]) -> list[bytes]:
    """The keys as a list, each once. Catches one key passed on its own."""
    out = [] if isinstance(keys, (bytes, str)) else list(dict.fromkeys(keys))
    if isinstance(keys, (bytes, str)) or not all(isinstance(k, bytes) and len(k) == 32 for k in out):
        raise TypeError("trusted_keys must be a list of 32-byte Ed25519 public keys")
    return out


def _signed_by(shard: MemoryShard, key: bytes) -> bool:
    try:
        return shard.verify(key)
    except (ValueError, TypeError, InvalidSignature):  # TypeError: a signature that isn't text
        return False


def _statement(record: MemoryShard) -> tuple:
    """What an attestation says, apart from who says it."""
    atom = record.atoms[0]
    return atom.status, atom.confidence, atom.source_ref

# Temp files left by a killed writer are only swept once this old, so a live
# writer's in-flight temp file is never removed.
_STALE_TMP_SECS = 3600

# Windows refuses to replace or delete a file while a reader has it open, and
# to open one that is being replaced, so try again for a while. Elsewhere a
# refusal is final.
_IN_USE_RETRIES = 100 if os.name == "nt" else 0
_IN_USE_WAIT = 0.01


class _LockState:
    """Per-lock-file reentrancy state, shared by every store on that file."""

    def __init__(self) -> None:
        self.guard = threading.RLock()  # serializes threads in this process
        self.depth = 0  # reentrancy depth of the thread holding ``guard``


# Keyed by resolved lock path so two ShardStore instances on one root share
# state (flock is per open file description; a second instance in the same
# thread would otherwise block on its own process's lock).
_LOCK_STATES: dict[str, _LockState] = {}
_LOCK_STATES_GUARD = threading.Lock()


def _lock_state(lock_path: Path) -> _LockState:
    key = os.path.realpath(lock_path)
    with _LOCK_STATES_GUARD:
        state = _LOCK_STATES.get(key)
        if state is None:
            state = _LOCK_STATES[key] = _LockState()
        return state


def _reset_lock_states() -> None:
    # A forked child inherits whatever another thread held at fork time and
    # can never release it, so start from a clean registry.
    global _LOCK_STATES_GUARD
    _LOCK_STATES_GUARD = threading.Lock()
    _LOCK_STATES.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_lock_states)


def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically: temp file, fsync, os.replace.

    Readers see the old or the new content, never a partial file. The temp
    file is created with mode 0o666 so the kernel applies the process umask
    itself (reading the umask directly means ``os.umask`` set-and-restore,
    which is not thread-safe). An existing file's mode is preserved.
    """
    # Cut short, so a name that only just fits doesn't stop fitting.
    tmp = path.with_name(f"{path.name[:40]}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        mode = os.stat(path).st_mode & 0o7777
    except OSError:
        mode = None
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if mode is not None and hasattr(os, "fchmod"):
                os.fchmod(f.fileno(), mode)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        _unless_in_use(lambda: os.replace(tmp, path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


def _unless_in_use(action: Callable[[], _T]) -> _T:
    """Do ``action``, waiting for a file that Windows says is in use."""
    for _ in range(_IN_USE_RETRIES):
        try:
            return action()
        except PermissionError:
            time.sleep(_IN_USE_WAIT)
    return action()


def _read_if_there(path: Path) -> str | None:
    """The file's text, or ``None`` if it's absent, even if only just deleted."""
    try:
        return _unless_in_use(lambda: path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except OSError as exc:
        # Windows says EINVAL to a name it could never hold, such as "job:x".
        if exc.errno == errno.EINVAL:
            return None
        raise


def _fsync_dir(directory: Path) -> None:
    """Persist a rename by fsyncing its directory. Best-effort: a no-op
    where directories can't be opened or synced (e.g. Windows)."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _sweep_stale_tmp(directory: Path, pattern: str) -> None:
    """Remove temp files in ``directory`` older than ``_STALE_TMP_SECS``."""
    cutoff = time.time() - _STALE_TMP_SECS
    try:
        candidates = list(directory.glob(pattern))
    except OSError:
        return
    for tmp in candidates:
        try:
            if tmp.stat().st_mtime < cutoff:
                tmp.unlink()
        except OSError:
            pass


# Chars disallowed in Windows filenames (NTFS/FAT), plus control chars and
# `%` itself (so encoded names round-trip unambiguously). Names using only
# portable characters are stored as-is — existing refs on Linux/macOS keep
# their old on-disk form. Only problematic names get percent-encoded.
_ILLEGAL_REF_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f%]')
_PCT_DECODE_RE = re.compile(r'%([0-9A-Fa-f]{2})')

# Reserved Windows device names — illegal as filenames regardless of
# extension (CON.ref, com1.anything, etc.). Matched case-insensitively
# against the part before the first dot.
_WINDOWS_RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def _encode_ref_name(name: str) -> str:
    """Encode a ref name for safe use as a filename on all platforms.

    Handles three Windows-specific constraints:
      - illegal characters (`<>:"/\\|?*`, control chars) → percent-encoded.
      - reserved device names (`CON`, `PRN`, `COM1`, ...) → first char of
        the stem is percent-encoded so the resulting filename no longer
        matches the reservation.
      - trailing `.` or space → the offending char is percent-encoded so
        Windows doesn't silently strip it at the filesystem layer.
    `%` is in the illegal set so every encoding roundtrips unambiguously.
    """
    encoded = _ILLEGAL_REF_CHARS_RE.sub(
        lambda m: f"%{ord(m.group(0)):02X}", name
    )
    if encoded:
        stem = encoded.split(".", 1)[0]
        if stem.upper() in _WINDOWS_RESERVED:
            encoded = f"%{ord(encoded[0]):02X}{encoded[1:]}"
        if encoded[-1] in ". ":
            encoded = f"{encoded[:-1]}%{ord(encoded[-1]):02X}"
    return encoded


def _decode_ref_name(encoded: str) -> str:
    """Reverse of _encode_ref_name — recover the original ref name."""
    return _PCT_DECODE_RE.sub(
        lambda m: chr(int(m.group(1), 16)), encoded
    )


class ShardStore:
    """Content-addressed shard storage.

    Local file-based store that mirrors git's object storage pattern.
    Designed to be wrapped by a DHT resolver for distributed access.
    """

    def __init__(self, root: str | Path, resolver: NetworkResolver | None = None):
        self.root = Path(root)
        self.shards_dir = self.root / "shards"
        self.refs_dir = self.root / "refs"
        self.index_path = self.root / "index.json"
        self._resolver = resolver
        self._lock_path = self.root / "index.json.lock"
        self.shards_dir.mkdir(parents=True, exist_ok=True)
        self.refs_dir.mkdir(parents=True, exist_ok=True)

    def _shard_path(self, shard_id: str) -> Path:
        """Git-style object path: ab/cd1234...json"""
        return self.shards_dir / shard_id[:2] / f"{shard_id[2:]}.json"

    @contextmanager
    def _index_lock(self) -> Iterator[None]:
        """Exclusive advisory lock around index read-modify-write cycles.

        Serializes writers across processes and threads via a sidecar
        ``index.json.lock`` file. Reentrant per lock file within a thread, so a mutator may
        call another and several stores on one root can nest. The lock file
        is never deleted — removing it would let two processes lock
        different inodes.
        """
        state = _lock_state(self._lock_path)
        with state.guard:
            if state.depth:
                state.depth += 1
                try:
                    yield
                finally:
                    state.depth -= 1
                return
            with open(self._lock_path, "a+b") as f, exclusive(f.fileno(), at=0):
                state.depth = 1
                try:
                    yield
                finally:
                    state.depth = 0

    def _read_index(self) -> dict[str, list[str]] | None:
        """Parse index.json. ``None`` if absent; ``ValueError`` if corrupt.

        ``ValueError`` covers ``JSONDecodeError`` and ``UnicodeDecodeError``
        (a torn write can end mid-character); anything that isn't a JSON
        object is also corrupt.
        """
        raw = _read_if_there(self.index_path)
        if raw is None:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError(f"index is {type(data).__name__}, expected object")
        return data

    def _load_index(self) -> dict[str, list[str]]:
        """Load scope → [shard_id] index.

        A corrupt index (e.g. torn by a writer from before atomic saves) is
        rebuilt from the shard files in memory only: readers take no lock
        and never write, so a read-only store still works. Write paths
        persist the healed index when they save; :meth:`reindex` persists it
        explicitly.
        """
        try:
            index = self._read_index()
        except ValueError:
            logger.warning(
                "Shard index %s is corrupt; rebuilding in memory from shard "
                "files (run reindex() to persist)",
                self.index_path,
            )
            return self._scan_index()
        return {} if index is None else index

    def _scan_index(
        self, order: dict[str, list[str]] | None = None
    ) -> dict[str, list[str]]:
        """Reconstruct the index by scanning shard files.

        Plaintext, encrypted and sealed shards all carry a top-level
        ``scope``. Ids that appear in ``order`` keep that order; the rest
        are appended sorted (their original insertion order is not
        recoverable).
        """
        found: dict[str, set[str]] = {}
        for prefix_dir in sorted(self.shards_dir.iterdir()):
            if not prefix_dir.is_dir():
                continue
            for shard_file in sorted(prefix_dir.iterdir()):
                name = shard_file.name
                if not name.endswith(".json"):
                    continue
                stem = name[: -len(".json")]
                for suffix in (".enc", ".sealed"):
                    if stem.endswith(suffix):
                        stem = stem[: -len(suffix)]
                        break
                try:
                    scope = json.loads(shard_file.read_text(encoding="utf-8"))["scope"]
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                found.setdefault(scope, set()).add(prefix_dir.name + stem)

        index: dict[str, list[str]] = {}
        for scope, ids in found.items():
            kept = [i for i in (order or {}).get(scope, []) if i in ids]
            kept_set = set(kept)
            index[scope] = kept + sorted(ids - kept_set)
        return index

    def _save_index(self, index: dict[str, list[str]]) -> None:
        """Write the index atomically (see :func:`_atomic_write_text`)."""
        _atomic_write_text(
            self.index_path, json.dumps(index, indent=2, ensure_ascii=False)
        )
        _sweep_stale_tmp(self.root, "index.json.*.tmp")

    def _index_add(self, entries: Iterable[tuple[str, str]]) -> None:
        """Ensure each ``(scope, shard_id)`` is listed. Idempotent."""
        with self._index_lock():
            index = self._load_index()
            listed: dict[str, set[str]] = {}
            changed = False
            for scope, shard_id in entries:
                ids = index.setdefault(scope, [])
                if scope not in listed:
                    listed[scope] = set(ids)
                if shard_id not in listed[scope]:
                    ids.append(shard_id)
                    listed[scope].add(shard_id)
                    changed = True
            if changed or self._index_needs_heal():
                self._save_index(index)

    def _index_needs_heal(self) -> bool:
        """True if index.json is missing or unparseable on disk."""
        try:
            return self._read_index() is None
        except ValueError:
            return True

    def reindex(self) -> dict[str, list[str]]:
        """Rebuild the index from the shard files on disk and persist it.

        Heals a store whose index lost entries (old concurrent-writer bug,
        crash windows, hand edits) or is corrupt. Ids still present keep
        their existing order. Returns ``{"added": [...], "removed": [...]}``
        shard ids and logs a summary.
        """
        with self._index_lock():
            try:
                old = self._read_index() or {}
            except ValueError:
                old = {}
            new = self._scan_index(order=old)
            old_ids = {i for ids in old.values() for i in ids}
            new_ids = {i for ids in new.values() for i in ids}
            added = sorted(new_ids - old_ids)
            removed = sorted(old_ids - new_ids)
            self._save_index(new)
            for prefix_dir in self.shards_dir.iterdir():
                if prefix_dir.is_dir():
                    _sweep_stale_tmp(prefix_dir, "*.tmp")
            _sweep_stale_tmp(self.refs_dir, "*.tmp")
        if added or removed:
            logger.warning(
                "Reindexed %s: added %d, removed %d",
                self.index_path, len(added), len(removed),
            )
        return {"added": added, "removed": removed}

    def verify_index(self) -> dict[str, list[str]]:
        """Compare the index with the shard files without changing anything.

        Returns ``{"missing": [...], "dangling": [...]}``: ids on disk but
        not indexed, and indexed ids with no file. Both empty means
        consistent. This scans every shard file, so it is an explicit,
        opt-in check; ``count()`` and other hot paths do not call it.
        """
        try:
            indexed = self._read_index() or {}
        except ValueError:
            indexed = {}
        actual = self._scan_index()
        have = {i for ids in indexed.values() for i in ids}
        want = {i for ids in actual.values() for i in ids}
        return {"missing": sorted(want - have), "dangling": sorted(have - want)}

    # === Core Operations ===

    def put(self, shard: MemoryShard, *, trusted_keys: Iterable[bytes] | None = None) -> ShardRef:
        """Store a shard. Returns its ref. Idempotent (content-addressed).

        The first writer's metadata stays, with one exception: a shard without
        an ``origin`` belongs to nobody, so it takes the longer-lived
        ``decay_class`` of the two.

        A signature is not in the address either, so a copy without one, or with
        a false one, would keep out the signed shard that comes later. Pass
        ``trusted_keys`` when you take in a signed shard from elsewhere, such as
        a withdrawal: it then replaces a stored copy that none of them signed.
        """
        self._write(shard, [] if trusted_keys is None else _public_keys(trusted_keys))

        # Always ensure it is indexed, even if the file already existed: a
        # crash after the file write must not leave the shard unindexed.
        self._index_add([(shard.scope, shard.shard_id)])

        return shard.ref

    def put_many(self, shards: Iterable[MemoryShard], *, trusted_keys: Iterable[bytes] | None = None) -> list[ShardRef]:
        """Store many shards and update the index once. Returns their refs, in order.

        The index is one file, and :meth:`put` rewrites it for every new shard,
        so saving a large collection one at a time gets slower as it grows. Use
        this for more than a few hundred.

        ``shards`` may be a generator, and is not held in memory. If it raises
        partway, or a shard is refused, what was already written is indexed
        before the error reaches you. If the process is killed, run it again or
        call :meth:`reindex`: until then the written shards can be read by id,
        but :meth:`by_scope` doesn't list them.
        """
        keys = [] if trusted_keys is None else _public_keys(trusted_keys)
        refs: list[ShardRef] = []
        try:
            for shard in shards:
                self._write(shard, keys)
                refs.append(shard.ref)
        finally:
            if refs:
                self._index_add((r.scope, r.shard_id) for r in refs)
        return refs

    def _write(self, shard: MemoryShard, keys: list[bytes]) -> None:
        """Write one shard's file, unless a copy that should stay is already there."""
        shard._check()
        path = self._shard_path(shard.shard_id)

        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(path, shard.to_json())
        elif any(_signed_by(shard, k) for k in keys) and not self._stored_signed_by(path, keys):
            _atomic_write_text(path, shard.to_json())
        elif shard.origin is None:
            self._keep_longer(shard)

    def _stored_signed_by(self, path: Path, keys: list[bytes]) -> bool:
        """Whether the copy on disk is signed by one of ``keys``. A damaged copy is not."""
        try:
            stored = MemoryShard.from_json(path.read_text("utf-8"))
        except (ValueError, TypeError, KeyError):
            return False
        return any(_signed_by(stored, k) for k in keys)

    def _keep_longer(self, shard: MemoryShard) -> None:
        """Raise the stored copy's decay class to that of ``shard`` if it lives longer."""
        lifetimes = list(DecayClass)  # longest first
        with self._index_lock():
            try:
                stored = self.get(shard.shard_id)
            except ValueError:  # unreadable, which get() reports to whoever wants it
                return
            if stored is not None and lifetimes.index(shard.decay_class) < lifetimes.index(stored.decay_class):
                stored.decay_class = shard.decay_class
                _atomic_write_text(self._shard_path(shard.shard_id), stored.to_json())

    def get(self, shard_id: str) -> MemoryShard | None:
        """Retrieve a shard by content address.

        L1: local file. L2: network fallback (if a resolver is configured).

        Returns ``None`` ONLY on genuine absence (no local file and, when a
        resolver is configured, the resolver reports the shard was never
        published). A transport/config failure from the resolver —
        ``NetworkUnavailable`` / ``NetworkTimeout``, or ``S3ConfigurationError``
        from the S3 backend — PROPAGATES; it is never collapsed into ``None``,
        so a transient failure is not mistaken for "absent". A caller that must
        not treat a transient failure as missing (e.g. a hosted worker
        resolving through this API) should let the error fail the operation
        rather than proceed as if the data were gone.
        """
        # L1: local file
        raw = _read_if_there(self._shard_path(shard_id))
        if raw is not None:
            return MemoryShard.from_json(raw)

        # L2: network fallback
        if self._resolver:
            shard = self._resolver.resolve(shard_id)
            if shard:
                self.put(shard)  # cache locally
                return shard

        return None

    def has(self, shard_id: str) -> bool:
        """Check if a shard exists locally."""
        return self._shard_path(shard_id).exists()

    def delete(self, shard_id: str) -> bool:
        """Remove a shard. Returns True if it existed."""
        path = self._shard_path(shard_id)
        if not path.exists():
            return False
        # Update the index first and unlink only once that succeeded, so a
        # failure never leaves a dangling index entry. Errors propagate.
        with self._index_lock():
            index = self._load_index()
            changed = False
            for scope in list(index):
                if shard_id in index[scope]:
                    index[scope].remove(shard_id)
                    changed = True
                    if not index[scope]:
                        del index[scope]
            if changed:
                self._save_index(index)
            _unless_in_use(lambda: path.unlink(missing_ok=True))
        return True

    # === Query Operations ===

    def resolve(self, ref: ShardRef) -> MemoryShard | None:
        """Resolve a shard reference to its full content.

        Delegates to :meth:`get`, so it inherits the same contract: ``None``
        only on genuine absence; a transport/config failure PROPAGATES rather
        than collapsing to ``None``.
        """
        return self.get(ref.shard_id)

    def resolve_many(self, refs: list[ShardRef]) -> list[MemoryShard]:
        """Resolve multiple refs, skipping any that are genuinely absent.

        Inherits :meth:`get`'s contract: a genuinely-absent shard is skipped,
        but a transport/config failure PROPAGATES — the batch fails loud rather
        than returning a misleadingly-partial list that hides an unreachable
        backend.
        """
        shards = []
        for ref in refs:
            shard = self.get(ref.shard_id)
            if shard is not None:
                shards.append(shard)
        return shards

    def hydrate(self, refs: list[ShardRef]) -> str:
        """Resolve refs and render as injectable context.

        This is the main entry point for agent context hydration:
        sub-agent receives refs → calls hydrate() → gets context string.
        """
        shards = self.resolve_many(refs)
        if not shards:
            return ""
        parts = [s.hydrate_context() for s in shards]
        return "\n".join(parts)

    def by_scope(self, scope: str) -> list[MemoryShard]:
        """Get all shards in a scope.

        Skips genuinely-absent shards; a transport/config failure from the
        resolver PROPAGATES (see :meth:`get`) rather than yielding a partial set.
        """
        index = self._load_index()
        shard_ids = index.get(scope, [])
        shards = []
        for sid in shard_ids:
            shard = self.get(sid)
            if shard is not None:
                shards.append(shard)
        return shards

    def by_entity(self, entity_key: str) -> list[MemoryShard]:
        """Get all shards (any scope) with at least one atom for this entity.

        Lets multiple producers each contribute atoms about the same entity
        (e.g. ``article:{sha256(url)}``) without duplicating each other's
        content; consumers merge atoms across the returned shards at the
        entity level.

        Scans all plaintext shards via ``iter_all()``, which explicitly
        skips encrypted (``.enc.json``) and sealed (``.sealed.json``)
        payloads by filename — entity lives in atom content and is
        unreadable without the relevant key.
        """
        return [
            shard for shard in self.iter_all()
            if any(atom.entity == entity_key for atom in shard.atoms)
        ]

    # === Attestations ===

    def attest(
        self,
        shard: str | ShardRef,
        origin: str,
        *,
        session: str | None = None,
        trace_ref: str | None = None,
        confidence: float = 1.0,
        status: AtomStatus | str | None = None,
        source_ref: str | None = None,
        private_key: bytes | None = None,
    ) -> ShardRef:
        """Put on record that ``origin`` says a stored shard holds.

        The record is a shard of its own that points at the other one, so any
        number of agents can vouch for the same content without changing its
        address. Saying the same thing twice from one session records it once.
        Saying something else replaces what was said before in that session: the
        earlier record stays, and ``parent_shard_id`` of the new one points at it.

        Args:
            shard: what is being vouched for. It has to be in this store.
            origin: who says so.
            session: the ``run_id`` it was learned in. Taken from ``trace_ref``
                if left out, and has to match it if both are given.
            trace_ref: ``chain:<run_id>#<event hash>`` of the exact event.
            confidence: how sure they are.
            status: ``denied`` or ``ended`` to say it does not hold, or no longer.
            source_ref: where they have it from.
            private_key: Ed25519 seed to sign the record with.
        """
        if not isinstance(origin, str) or not origin.strip():
            raise ValueError("origin must be a non-empty string")
        shard_id = shard if isinstance(shard, str) else shard.shard_id
        target = self.get(shard_id)
        if target is None:
            raise KeyError(f"Shard {shard_id} not found")
        if trace_ref is not None:
            run_id = parse_trace_ref(trace_ref).run_id
            if session is not None and session != run_id:
                raise ValueError(f"session {session!r} is not the run in trace_ref, {run_id!r}")
            session = run_id
        said = f"{origin} says shard {shard_id} holds"
        public_key = None if private_key is None else public_key_of(private_key)
        if public_key is not None:
            # In the text, so that it is in the address: signing something that
            # was said before must not be taken for a repeat and dropped.
            said += f", signed by {pubkey_thumbprint(public_key)}"
        # Every signed record is its own: otherwise the same words, said again
        # later or in another store, could be cancelled by an old record that
        # took back the first ones.
        unique = "" if public_key is None else f", record {uuid.uuid4().hex}"
        record = MemoryShard(
            atoms=[ShardAtom(
                text=said + unique, kind=AtomKind.FACT, entity=shard_id, key="holds", value="yes",
                confidence=confidence, status=status, source_ref=source_ref,
                qualifiers=[f"according to {origin}"],  # hydration leaves the text out
            )],
            scope=f"{target.scope}{_ATTEST}{shard_id}",
            origin=origin,
            session=session,
            trace_ref=trace_ref,
            decay_class=target.decay_class,
        )

        def authentic(r: MemoryShard) -> bool:
            if public_key is None:
                return r.signature is None
            try:
                return r.verify(public_key)
            except (ValueError, TypeError, InvalidSignature):
                return False

        with self._index_lock():
            # A record that can't be read, or whose fields have the wrong type,
            # is left alone so that a withdrawal still gets through.
            earlier = [
                r for r in self._readable_in(record.scope)
                if isinstance(r.origin, str) and (r.session is None or isinstance(r.session, str))
                and (r.origin, r.session) == (origin, session) and r.atoms
                and isinstance(r.atoms[0].text, str)
                and (r.atoms[0].text == said or r.atoms[0].text.startswith((f"{said}, record ", f"{said}, replacing ")))
                and authentic(r)
            ]
            replaced = {r.parent_shard_id for r in earlier}
            standing = [r for r in earlier if r.shard_id not in replaced]
            if standing:
                last = max(standing, key=lambda r: (r.created_at, r.shard_id))
                if _statement(last) == _statement(record):
                    return last.ref
                # In the text as well, so that going back to an earlier view
                # is a new record and not a repeat of the old one.
                record.atoms[0].text = f"{said}{unique}, replacing {last.shard_id}"
                record.parent_shard_id = last.shard_id
            if private_key is not None:
                record.sign(private_key)
            return self.put(record)

    def attestations(self, shard: str | ShardRef) -> list[MemoryShard]:
        """Everyone on record in this store about a shard, for it or against it.

        A record whose ``parent_shard_id`` is another one here replaces it: the
        same voice changed its mind.

        Whether to believe them is up to you. ``origin`` is only a name unless
        the record is signed, so check with :meth:`MemoryShard.verify`.

        The shard's own scope decides where to look, because write access goes
        by scope. If the shard is not in this store, pass a :class:`ShardRef`,
        which carries it. An id alone then finds nothing.
        """
        shard_id = shard if isinstance(shard, str) else shard.shard_id
        scope = self._scope_of(shard_id)
        if scope is None and isinstance(shard, ShardRef):
            scope = shard.scope
        return [] if scope is None else self._attestations_in(scope, shard_id)

    def _readable_in(self, scope: str) -> list[MemoryShard]:
        """Shards in a scope that can be read. One that can't is left out."""
        found = []
        for sid in self._load_index().get(scope, []):
            try:
                shard = self.get(sid)
            except (ValueError, TypeError, KeyError):
                continue
            if shard is not None:
                found.append(shard)
        return found

    def _attestations_in(self, scope: str, shard_id: str) -> list[MemoryShard]:
        return [
            record
            for record in self.by_scope(f"{scope}{_ATTEST}{shard_id}")
            if record.origin is not None and any(a.entity == shard_id and a.key == "holds" for a in record.atoms)
        ]

    def _scope_of(self, shard_id: str) -> str | None:
        """The scope of a shard held here, in the clear or not. No network."""
        for path in (self._shard_path(shard_id), self._encrypted_path(shard_id), self._sealed_path(shard_id)):
            raw = _read_if_there(path)
            if raw is not None:
                return json.loads(raw).get("scope")
        return None

    def list_scopes(self) -> list[str]:
        """List all scopes that have shards."""
        return list(self._load_index().keys())

    def iter_all(self) -> Iterator[MemoryShard]:
        """Iterate all plaintext shards in the store.

        Encrypted (``.enc.json``) and sealed (``.sealed.json``) payloads
        are skipped by filename — their contents aren't MemoryShard-shaped.
        The previous implementation skipped them only by catching the
        resulting deserialization error, which tied correctness to
        accidental failure of ``from_json``.
        """
        for prefix_dir in sorted(self.shards_dir.iterdir()):
            if not prefix_dir.is_dir():
                continue
            for shard_file in sorted(prefix_dir.iterdir()):
                name = shard_file.name
                if not name.endswith(".json"):
                    continue
                if name.endswith((".enc.json", ".sealed.json")):
                    continue
                try:
                    yield MemoryShard.from_json(
                        shard_file.read_text(encoding="utf-8")
                    )
                except Exception:
                    continue

    def count(self) -> int:
        """Total shards in store."""
        return sum(
            len(sids) for sids in self._load_index().values()
        )

    # === Named Refs (like git branches) ===

    def _ref_path(self, name: str) -> Path:
        """Build the on-disk path for a ref, encoding unsafe chars."""
        return self.refs_dir / f"{_encode_ref_name(name)}.ref"

    def set_ref(self, name: str, shard_id: str) -> None:
        """Set a named reference pointing to a shard.

        Use for "latest project context" pointers that update
        as new shards supersede old ones. The switch is atomic: a reader gets
        the old shard_id or the new one, never an empty ref.
        """
        path = self._ref_path(name)
        if path.is_symlink():  # update the ref it points at, not the link
            path = Path(os.path.realpath(path))
        _atomic_write_text(path, shard_id)

    def get_ref(self, name: str) -> str | None:
        """Resolve a named reference to a shard_id."""
        raw = _read_if_there(self._ref_path(name))
        return None if raw is None else raw.strip()

    def resolve_ref(self, name: str) -> MemoryShard | None:
        """Resolve a named ref to its full shard.

        A missing ref returns ``None``. When the ref exists, resolution
        delegates to :meth:`get`, inheriting its contract: ``None`` only on
        genuine absence of the target shard; a transport/config failure
        PROPAGATES rather than collapsing to ``None``.
        """
        shard_id = self.get_ref(name)
        if shard_id:
            return self.get(shard_id)
        return None

    def delete_ref(self, name: str) -> bool:
        """Remove a named ref. Returns True if it existed."""
        try:
            _unless_in_use(self._ref_path(name).unlink)
            return True
        except FileNotFoundError:
            return False

    def list_refs(self, prefix: str = "") -> list[str]:
        """List all named refs, optionally filtered by prefix.

        Ref filenames are percent-decoded on the way out. Note: a pre-existing
        ref on Linux/macOS whose raw filename happens to contain a `%HH`
        sequence (e.g. ``already%3Aencoded.ref``) will now be decoded when
        listed. Such names are vanishingly rare in practice; when produced by
        this API post-fix, literal `%` is always escaped so roundtrip is safe.
        """
        refs = [_decode_ref_name(p.stem) for p in self.refs_dir.glob("*.ref")]
        if prefix:
            refs = [r for r in refs if r.startswith(prefix)]
        return sorted(refs)

    def move_scope(self, shard_id: str, new_scope: str) -> MemoryShard:
        """Create a new shard with updated scope (shards are immutable).

        Stores the new shard and returns it. The original shard
        remains in the store under its original scope.
        """
        shard = self.get(shard_id)
        if shard is None:
            raise KeyError(f"Shard {shard_id} not found")
        new_shard = MemoryShard(
            atoms=shard.atoms,
            scope=new_scope,
            origin=shard.origin,
            decay_class=shard.decay_class,
            created_at=shard.created_at,
            trace_ref=shard.trace_ref,
            session=shard.session,
            parent_shard_id=shard_id,  # link to original
            tags=shard.tags,
            meta=shard.meta,
        )
        self.put(new_shard)
        return new_shard

    # === Maintenance ===

    def prune_expired(self) -> int:
        """Remove shards whose decay class has expired.

        TTL is measured from last_checked if set (actively polled shards
        stay alive), otherwise from created_at. An attestation stays for as
        long as the shard it is about does, and a signed one that denies or ends
        a shard stays for good.

        Returns count of pruned shards.
        """
        import time
        now = time.time()
        pruned = 0
        ttls = {
            DecayClass.STABLE: 90 * 86400,
            DecayClass.ACTIVE: 14 * 86400,
            DecayClass.SESSION: 86400,
            DecayClass.CHECKPOINT: 4 * 3600,
        }

        # Attestations last, so that what they are about is already settled.
        for shard in sorted(self.iter_all(), key=lambda s: s.scope.count(_ATTEST)):
            if _ATTEST in shard.scope and shard.signature and any(a.status is not None for a in shard.atoms):
                continue  # a signed withdrawal: without it, what it withdrew would load again
            ttl = ttls.get(shard.decay_class)
            if ttl is None:
                continue  # permanent — never prune
            try:
                from datetime import datetime, timezone
                # Use last_checked if available (polled shards stay alive),
                # otherwise fall back to created_at
                anchor = shard.last_checked or shard.created_at
                anchor_ts = datetime.fromisoformat(
                    anchor.replace("Z", "+00:00")
                ).timestamp()
                if now - anchor_ts > ttl:
                    about, marker, target = shard.scope.rpartition(_ATTEST)
                    if marker and self._scope_of(target) == about:
                        continue
                    self.delete(shard.shard_id)
                    pruned += 1
            except Exception:
                continue

        return pruned

    # === Encrypted Shard Operations ===

    def _encrypted_path(self, shard_id: str) -> Path:
        """Path for encrypted shard: same layout, .enc.json suffix."""
        return self.shards_dir / shard_id[:2] / f"{shard_id[2:]}.enc.json"

    def put_encrypted(self, encrypted: EncryptedShard) -> str:
        """Store an encrypted shard. Returns shard_id."""
        path = self._encrypted_path(encrypted.shard_id)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(path, encrypted.to_json())

        # Scope is visible even when encrypted
        self._index_add([(encrypted.scope, encrypted.shard_id)])

        return encrypted.shard_id

    def get_encrypted(self, shard_id: str) -> EncryptedShard | None:
        """Retrieve an encrypted shard by id. Falls back to network.

        Returns ``None`` ONLY on genuine absence. A transport/config failure
        from the resolver (``NetworkUnavailable`` / ``NetworkTimeout``, or
        ``S3ConfigurationError`` from the S3 backend) PROPAGATES — it is never
        collapsed into ``None``, so a transient failure is not mistaken for
        "absent". See :meth:`get` for the full contract.
        """
        raw = _read_if_there(self._encrypted_path(shard_id))
        if raw is not None:
            return EncryptedShard.from_json(raw)

        if self._resolver:
            encrypted = self._resolver.resolve_encrypted(shard_id)
            if encrypted:
                self.put_encrypted(encrypted)  # cache locally
                return encrypted

        return None

    def has_encrypted(self, shard_id: str) -> bool:
        """Check if an encrypted shard exists."""
        return self._encrypted_path(shard_id).exists()

    def encrypt_and_store(self, shard: MemoryShard, key: bytes) -> EncryptedShard:
        """Encrypt a shard and store the encrypted version. Returns EncryptedShard."""
        encrypted = encrypt_shard(shard, key)
        self.put_encrypted(encrypted)
        return encrypted

    def decrypt_and_get(self, shard_id: str, key: bytes) -> MemoryShard:
        """Retrieve and decrypt a shard. Raises DecryptionError on failure."""
        encrypted = self.get_encrypted(shard_id)
        if encrypted is None:
            raise KeyError(f"Encrypted shard {shard_id} not found")
        return self._opened("encrypted", encrypted, lambda copy: decrypt_shard(copy, key), DecryptionError)

    def _opened(self, kind: str, copy: Any, opens: Callable[[Any], MemoryShard],
                errors: type[Exception] | tuple[type[Exception], ...]) -> MemoryShard:
        """Open a copy, or if that fails, another one that the network has.

        The one here may be bad, or have been made for somebody else's key. The copy that opens
        takes its place, and if none does, the first error is raised.
        """
        try:
            return opens(copy)
        except errors:
            if not self._resolver:
                raise
            for other in self._elsewhere(kind, copy.shard_id):
                if other.to_dict() == copy.to_dict():
                    continue
                try:
                    shard = opens(other)
                except errors:
                    continue
                path = self._sealed_path if kind == "sealed" else self._encrypted_path
                _atomic_write_text(path(copy.shard_id), other.to_json())
                self._index_add([(other.scope, copy.shard_id)])
                return shard
            raise

    def _elsewhere(self, kind: str, shard_id: str) -> Iterable[Any]:
        """The copies the resolver knows of. Not every kind of resolver can have more than one."""
        if hasattr(self._resolver, "copies"):
            return self._resolver.copies(kind, shard_id)
        one = getattr(self._resolver, f"resolve_{kind}")(shard_id)
        return [] if one is None else [one]

    # === Entitlement-Aware Hydration ===

    def vouched_by(self, shard: MemoryShard, trusted_keys: Iterable[bytes]) -> bytes | None:
        """Which of these Ed25519 public keys stands behind a shard, if any does.

        A key stands behind a shard it signed, or one it vouched for with a
        signed :meth:`attest` in this store. If any of the keys says the shard
        does not hold, or no longer does, that wins and nobody stands behind it.

        Only an own signature covers every field. An attestation covers what is
        in the ``shard_id``, so not ``tags`` or ``meta``.
        """
        keys = _public_keys(trusted_keys)
        # By the shard's own scope, which is in its address. What an envelope
        # says about scope is not signed.
        records = []
        for sid in self._load_index().get(f"{shard.scope}{_ATTEST}{shard.shard_id}", []):
            try:
                record = self.get(sid)
            except (ValueError, TypeError, KeyError):
                # It could be a withdrawal, so nobody counts as standing behind the shard.
                logger.warning("Could not read an attestation about shard %s", shard.shard_id)
                return None
            if record is not None:
                records.append(record)
        said = [(r, k) for r in records
                if r.origin is not None and any(a.entity == shard.shard_id and a.key == "holds" for a in r.atoms)
                for k in keys if _signed_by(r, k)]
        # A later word from the same voice replaces an earlier one.
        replaced = {(r.parent_shard_id, k) for r, k in said}
        standing = [(r, k) for r, k in said if (r.shard_id, k) not in replaced]
        if any(a.status is not None for r, _ in standing for a in r.atoms):
            return None
        return next((k for k in keys if _signed_by(shard, k)), standing[0][1] if standing else None)

    def read_entitled(
        self, token: EntitlementToken, shard_id: str, *, trusted_keys: Iterable[bytes] | None = None,
    ) -> MemoryShard | None:
        """One shard a token gives the key to, or ``None`` if it can't be found.

        Raises ``PermissionError`` if it is not what its address and envelope
        say, is in a scope the token doesn't allow, or has none of
        ``trusted_keys`` behind it. Expiry and capabilities are for the caller.
        """
        keys = None if trusted_keys is None else _public_keys(trusted_keys)
        encrypted = self.get_encrypted(shard_id)
        if encrypted is None:
            shard = self.get(shard_id)
            return None if shard is None else self._entitled(token, shard_id, shard.scope, shard, keys)

        def opened(copy: EncryptedShard) -> MemoryShard:
            # Before decrypting, so that a token learns nothing about a scope it can't have.
            if not validate_scope(token, copy.scope):
                raise PermissionError(f"Token not entitled to scope '{copy.scope}' (shard {shard_id})")
            return self._entitled(token, shard_id, copy.scope, decrypt_shard(copy, get_shard_key(token, shard_id)), keys)

        return self._opened("encrypted", encrypted, opened, (PermissionError, DecryptionError))

    def _entitled(
        self, token: EntitlementToken, shard_id: str, scope: str, shard: MemoryShard, keys: list[bytes] | None,
    ) -> MemoryShard:
        """What a shard has to pass once it can be read. Returns the parts that may be used."""
        if shard.shard_id != shard_id:
            raise PermissionError(f"Shard {shard_id} holds other content, {shard.shard_id}")
        if shard.scope != scope:
            raise PermissionError(f"Shard {shard_id} is in scope '{shard.scope}', not '{scope}' as its envelope says")
        if not validate_scope(token, shard.scope):
            raise PermissionError(f"Token not entitled to scope '{shard.scope}' (shard {shard_id})")
        if keys is None:
            return shard
        if self.vouched_by(shard, keys) is None:
            raise PermissionError(f"Nobody trusted stands behind shard {shard_id}")
        if any(_signed_by(shard, k) for k in keys):
            return shard
        # Vouched for by address only, so drop what the address does not cover:
        # anyone could have written the tags, and the first one is printed.
        return MemoryShard(atoms=shard.atoms, scope=shard.scope, origin=shard.origin, session=shard.session)

    def hydrate_with_entitlement(
        self, token: EntitlementToken, *, trusted_keys: Iterable[bytes] | None = None,
    ) -> str:
        """Hydrate all shards an entitlement token grants access to.

        Validates token expiry, scope access, and read capability.
        Decrypts each entitled shard and renders as injectable context.
        Raises on expired token or missing capability.

        Args:
            token: what grants the access.
            trusted_keys: Ed25519 public keys. If given, every shard has to have
                one of them behind it (see :meth:`vouched_by`), or this raises
                ``PermissionError`` and returns nothing. That includes a shard
                that can't be found, which is otherwise skipped. An empty list
                trusts nobody. Pass it whenever an agent will act on what it reads,
                such as a skill: a token says you may read something, not who
                wrote it, and ``origin`` is only a name.
        """
        keys = None if trusted_keys is None else _public_keys(trusted_keys)
        if is_expired(token):
            raise PermissionError("Entitlement token has expired")

        if not validate_capability(token, Capability.SHARD_READ):
            raise PermissionError("Token lacks shard:read capability")

        parts = []
        for shard_id in token.shard_keys:
            shard = self.read_entitled(token, shard_id, trusted_keys=keys)
            if shard is not None:
                parts.append(shard.hydrate_context())
            elif keys is not None:
                # What is missing may be the one that says "never do this".
                raise PermissionError(f"Shard {shard_id} not found")

        return "\n\n".join(parts)

    # === Sealed Shard Operations (zero-knowledge / owner-encrypted) ===

    def _sealed_path(self, shard_id: str) -> Path:
        """Path for sealed shard: same layout, .sealed.json suffix."""
        return self.shards_dir / shard_id[:2] / f"{shard_id[2:]}.sealed.json"

    def put_sealed(self, sealed) -> str:
        """Store a sealed shard. Returns shard_id.

        Accepts a SealedShard from spiritwriter.fabric.sealed.
        The sealed payload is opaque to the operator — only the
        owner (holder of the private key) can decrypt it.
        """
        path = self._sealed_path(sealed.shard_id)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(path, sealed.to_json())

        # Scope is visible even when sealed
        self._index_add([(sealed.scope, sealed.shard_id)])

        return sealed.shard_id

    def get_sealed(self, shard_id: str):
        """Retrieve a sealed shard by id. Returns SealedShard or None.

        Falls back to network if a resolver is configured.
        Requires PyNaCl to be installed (for deserialization).

        Returns ``None`` ONLY on genuine absence. A transport/config failure
        from the resolver (``NetworkUnavailable`` / ``NetworkTimeout``, or
        ``S3ConfigurationError`` from the S3 backend) PROPAGATES — it is never
        collapsed into ``None``, so a transient failure is not mistaken for
        "absent". See :meth:`get` for the full contract.
        """
        raw = _read_if_there(self._sealed_path(shard_id))
        if raw is not None:
            from spiritwriter.fabric.sealed import SealedShard
            return SealedShard.from_json(raw)

        if self._resolver:
            sealed = self._resolver.resolve_sealed(shard_id)
            if sealed:
                self.put_sealed(sealed)  # cache locally
                return sealed

        return None

    def has_sealed(self, shard_id: str) -> bool:
        """Check if a sealed shard exists."""
        return self._sealed_path(shard_id).exists()

    def seal_and_store(self, shard: MemoryShard, owner_pubkey: bytes):
        """Seal a shard for an owner and store it. Returns SealedShard.

        Requires PyNaCl to be installed.
        """
        from spiritwriter.fabric.sealed import seal_shard
        sealed = seal_shard(shard, owner_pubkey)
        self.put_sealed(sealed)
        return sealed

    def unseal_and_get(self, shard_id: str, owner_private_key: bytes) -> MemoryShard:
        """Retrieve and unseal a shard. Raises UnsealError on failure.

        Only the owner (holder of the private key) can call this.
        Requires PyNaCl to be installed.
        """
        from spiritwriter.fabric.sealed import unseal_shard, UnsealError
        sealed = self.get_sealed(shard_id)
        if sealed is None:
            raise KeyError(f"Sealed shard {shard_id} not found")
        return self._opened("sealed", sealed, lambda copy: unseal_shard(copy, owner_private_key), UnsealError)

    def stats(self) -> dict:
        """Summary statistics."""
        index = self._load_index()
        by_scope: dict[str, int] = {}
        by_decay: dict[str, int] = {}
        total_atoms = 0

        for shard in self.iter_all():
            by_scope[shard.scope] = by_scope.get(shard.scope, 0) + 1
            dc = shard.decay_class.value
            by_decay[dc] = by_decay.get(dc, 0) + 1
            total_atoms += len(shard.atoms)

        return {
            "total_shards": self.count(),
            "total_atoms": total_atoms,
            "scopes": by_scope,
            "by_decay_class": by_decay,
        }
