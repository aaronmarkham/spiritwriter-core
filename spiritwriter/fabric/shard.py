"""Memory shard format — the core unit of distributable agent memory.

A shard is a content-addressed bundle of knowledge atoms with:
- Provenance (who created it, from what trace)
- Scope (entitlement boundary for access control)
- Decay metadata (TTL class, freshness)
- Self-describing schema for hydration

Shards are the unit of storage in local cache and DHT.
Agents receive shard references (pointers), not full content.
Hydration is pull-based: agent resolves refs → fetches shards → injects context.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


class DecayClass(str, Enum):
    """How long a shard or atom should live."""
    PERMANENT = "permanent"    # Never expires (decisions, identities, architecture)
    STABLE = "stable"          # 90 days, refreshed on access (project details, relationships)
    ACTIVE = "active"          # 14 days, refreshed on access (current tasks, sprint goals)
    SESSION = "session"        # 24 hours (debugging context, temp state)
    CHECKPOINT = "checkpoint"  # 4 hours (pre-flight state saves)


class AtomKind(str, Enum):
    """What kind of knowledge this atom represents."""
    FACT = "fact"              # Structured entity/key/value
    DECISION = "decision"     # Choice + rationale
    CONVENTION = "convention"  # Always/never rules
    PREFERENCE = "preference"  # User preferences
    ENTITY = "entity"         # Named entity info
    CONTEXT = "context"       # Freeform contextual knowledge
    CHECKPOINT = "checkpoint"  # Pre-flight state snapshot
    INSTRUCTION = "instruction"  # How to do things (skills, workflows, commands)


class AtomStatus(str, Enum):
    """Marks an atom that must not be read as a current claim."""
    DENIED = "denied"  # this is not true
    ENDED = "ended"    # this was true and no longer is


# Printed in front of the statement, so it is read before the claim is.
_STATUS_MARKERS = {
    AtomStatus.DENIED: "NOT TRUE: ",
    AtomStatus.ENDED: "NO LONGER TRUE: ",
}

# The "<" of anything that reads as an opening or closing shard wrapper. The
# second \s* sits behind the "/": two adjacent ones backtrack quadratically.
_SHARD_TAG_RE = re.compile(r"<(?=\s*(?:/\s*)?shard(?![\w-]))", re.IGNORECASE)

# Control characters and Unicode line separators (tab is left alone).
_CONTROL_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]")


def _escape_control(match: re.Match) -> str:
    c = match.group(0)
    return {"\n": "\\n", "\r": "\\r"}.get(c, f"\\u{ord(c):04x}")


def _one_line(value: Any) -> str:
    """A field as it may appear in hydrated output: one line, no wrapper tags."""
    return _SHARD_TAG_RE.sub("&lt;", _CONTROL_RE.sub(_escape_control, str(value)))


def _block(value: Any) -> str:
    """Free text for hydrated output. Line breaks are kept, but continuation
    lines are indented so none of them can pass for a new atom."""
    return "\n  ".join(_SHARD_TAG_RE.sub("&lt;", str(value)).splitlines())


def _attribute(value: Any) -> str:
    """A scope or tag inside a quoted attribute of the <shard> wrapper."""
    text = _CONTROL_RE.sub(_escape_control, str(value))
    return text.replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


def _canonical_json(obj: Any) -> bytes:
    """Deterministic JSON for content addressing.

    Two properties matter wherever these bytes are compared rather than
    just hashed (see ``fabric.orbit``, which orders by them):

    * Ordering is lexicographic over the encoded bytes, so numbers sort
      as text — ``10`` precedes ``9``. Zero-pad, or use ISO-8601 for
      dates, when a value-ordered result is wanted.
    * JSON coerces dict keys to strings, so ``{1: "a"}`` and
      ``{"1": "a"}`` encode identically and share a content address.
    """
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _sha256(data: bytes) -> str:
    """SHA-256 hex digest."""
    return hashlib.sha256(data).hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def generate_signing_keypair() -> tuple[bytes, bytes]:
    """Generate an Ed25519 keypair for shard signing.

    Returns ``(private_key_seed, public_key)`` — both 32 bytes raw.
    The seed is the canonical Ed25519 private key form; pass it to
    :meth:`MemoryShard.sign`. Store with restricted permissions.

    Uses cryptography (already a hard dep) rather than PyNaCl so signed
    shards work without the optional ``[sealed]`` extra. Keys are
    interchangeable with PyNaCl-generated Ed25519 keys at the byte level.
    """
    sk = Ed25519PrivateKey.generate()
    sk_bytes = sk.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pk_bytes = sk.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return sk_bytes, pk_bytes


def public_key_of(private_key_bytes: bytes) -> bytes:
    """The raw public key that belongs to a 32-byte Ed25519 seed."""
    return Ed25519PrivateKey.from_private_bytes(private_key_bytes).public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)


def pubkey_thumbprint(pubkey_bytes: bytes) -> str:
    """sha256 hex digest of an Ed25519 public key.

    Used as the shard's ``created_by`` field to identify the signer
    without embedding the full key. Reproducible cross-language from
    raw key bytes — matches the project's hex-everywhere convention.
    """
    return hashlib.sha256(pubkey_bytes).hexdigest()


@dataclass
class ShardAtom:
    """A single knowledge atom within a shard.

    Atoms are the smallest unit of retrievable knowledge.
    Structured atoms have entity/key/value for exact lookup.
    All atoms have text for embedding/FTS.

    A structured atom hydrates as ``entity.key = value``, without its
    ``text``. Anything that limits or reverses the statement therefore
    belongs in ``qualifiers`` or ``status``, which are always printed.
    """
    text: str
    kind: AtomKind = AtomKind.CONTEXT
    entity: str | None = None
    key: str | None = None
    value: str | None = None
    confidence: float = 1.0
    source_ref: str | None = None  # trace event_id or doc reference
    qualifiers: list[str] = field(default_factory=list)  # e.g. "only when hour is noon"
    status: AtomStatus | None = None  # denied or ended; None means it is claimed

    def __post_init__(self) -> None:
        # A bare string would otherwise become one qualifier per character.
        if isinstance(self.qualifiers, str):
            raise TypeError("qualifiers must be a list of strings, not a string")
        self.qualifiers = list(self.qualifiers or [])
        for q in self.qualifiers:
            if not isinstance(q, str):
                raise TypeError(f"qualifier must be a string, got {type(q).__name__}")
            if not q.strip():
                raise ValueError("qualifier must not be blank")
        if self.status is not None:
            self.status = AtomStatus(self.status)

    @property
    def content_hash(self) -> str:
        """Content address of this atom.

        ``qualifiers`` and ``status`` are covered when set and left out
        when not, so atoms without them keep their earlier hashes.
        """
        payload: dict[str, Any] = {
            "text": self.text,
            "kind": self.kind.value,
            "entity": self.entity,
            "key": self.key,
            "value": self.value,
        }
        if self.qualifiers:
            payload["qualifiers"] = self.qualifiers
        if self.status is not None:
            payload["status"] = self.status.value
        return _sha256(_canonical_json(payload))

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "text": self.text,
            "kind": self.kind.value,
        }
        if self.entity is not None:
            d["entity"] = self.entity
        if self.key is not None:
            d["key"] = self.key
        if self.value is not None:
            d["value"] = self.value
        if self.confidence != 1.0:
            d["confidence"] = self.confidence
        if self.source_ref is not None:
            d["source_ref"] = self.source_ref
        if self.qualifiers:
            d["qualifiers"] = list(self.qualifiers)
        if self.status is not None:
            d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ShardAtom:
        return cls(
            text=d["text"],
            kind=AtomKind(d.get("kind", "context")),
            entity=d.get("entity"),
            key=d.get("key"),
            value=d.get("value"),
            confidence=d.get("confidence", 1.0),
            source_ref=d.get("source_ref"),
            qualifiers=d.get("qualifiers", []),
            status=d.get("status"),
        )

    def _marker(self) -> str:
        """Status marker printed before the statement, or ""."""
        return _STATUS_MARKERS[self.status] if self.status is not None else ""

    def _suffix(self) -> str:
        """Qualifiers and sub-1.0 confidence printed after the statement, or ""."""
        notes = [_one_line(q) for q in self.qualifiers]
        # Atoms loaded from JSON may carry null or a string here; neither may
        # break hydration, and a string is shown rather than guessed at.
        c = self.confidence
        if c is not None and not (isinstance(c, (int, float)) and c >= 1.0):
            notes.append(f"confidence {_one_line(c)}")
        return f" ({'; '.join(notes)})" if notes else ""


@dataclass
class ShardRef:
    """A lightweight pointer to a shard.

    This is what gets passed to sub-agents instead of full context.
    The agent resolves the ref via local cache or DHT to hydrate.
    """
    shard_id: str              # sha256 content address
    scope: str                 # entitlement boundary (e.g., "project:csp")
    label: str | None = None   # human-readable hint (e.g., "CSP project context")
    origin: str | None = None  # agent that created it

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"shard_id": self.shard_id, "scope": self.scope}
        if self.label:
            d["label"] = self.label
        if self.origin:
            d["origin"] = self.origin
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ShardRef:
        return cls(
            shard_id=d["shard_id"],
            scope=d["scope"],
            label=d.get("label"),
            origin=d.get("origin"),
        )


@dataclass
class MemoryShard:
    """A content-addressed bundle of knowledge atoms.

    The fundamental unit of distributable agent memory.
    Immutable once created — content changes produce a new shard.

    Without an ``origin`` it holds content only: whoever stores the same atoms in
    the same scope gets the same ``shard_id``. Say who vouches for it with
    :meth:`ShardStore.attest`. With an ``origin`` it records who said it, and the
    same content from someone else is another shard.
    """
    atoms: list[ShardAtom]
    scope: str                           # entitlement boundary
    origin: str | None = None            # agent that said it, or None for content only
    decay_class: DecayClass = DecayClass.STABLE
    created_at: str = field(default_factory=_now_iso)
    trace_ref: str | None = None         # link to trace chain
    parent_shard_id: str | None = None   # if this shard supersedes another
    tags: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    last_checked: str | None = None      # ISO timestamp — last time content was verified/polled
    check_count: int = 0                 # number of verification/poll cycles completed
    # Authorship / authorization (optional — unsigned shards still work)
    signature: str | None = None         # hex Ed25519 signature over signing_payload()
    created_by: str | None = None        # sha256 hex thumbprint of signer pubkey
    cap_id: str | None = None            # reference to the capability that authorized this
    # run_id of the trace this was learned in. Part of shard_id when set, unlike
    # trace_ref, so two sessions that learn the same thing keep two shards.
    session: str | None = None

    def __post_init__(self) -> None:
        self._check()

    def _check(self) -> None:
        """Refuse what could be written but never loaded again. Run on writing
        too, because fields can be set after construction."""
        if self.origin is None:
            # These say who made it. On content that anyone may arrive at, the
            # first writer's would stick and everyone else's would be lost.
            maker = [n for n in ("session", "trace_ref", "created_by", "signature", "cap_id")
                     if getattr(self, n) is not None]
            if maker:
                raise ValueError(
                    f"a shard without an origin can't carry {', '.join(maker)}; "
                    "give it an origin, or store it and use ShardStore.attest()")
        if self.session is not None:
            if not isinstance(self.session, str):
                raise TypeError(f"session must be a string, got {type(self.session).__name__}")
            if not self.session:
                raise ValueError("session must not be empty; use None for no session")

    @property
    def shard_id(self) -> str:
        """Content address — deterministic hash of atoms + scope, plus origin
        and session when set."""
        content: dict[str, Any] = {
            "atoms": [a.to_dict() for a in self.atoms],
            "scope": self.scope,
        }
        if self.origin is not None:
            content["origin"] = self.origin
        if self.session is not None:
            content["session"] = self.session
        return _sha256(_canonical_json(content))

    @property
    def ref(self) -> ShardRef:
        """Create a lightweight reference to this shard."""
        label = self.tags[0] if self.tags else None
        return ShardRef(
            shard_id=self.shard_id,
            scope=self.scope,
            label=label,
            origin=self.origin,
        )

    @property
    def token_estimate(self) -> int:
        """Rough token count for hydration cost estimation."""
        total_chars = sum(len(str(a.text)) for a in self.atoms)
        # Add overhead for structured fields
        for a in self.atoms:
            total_chars += len(a._marker()) + len(a._suffix())
            if a.entity:
                total_chars += len(str(a.entity)) + 10
            if a.key:
                total_chars += len(str(a.key)) + 10
            if a.value:
                total_chars += len(str(a.value)) + 10
        return total_chars // 4  # rough char-to-token ratio

    def to_dict(self) -> dict[str, Any]:
        """Serialize for storage/transport."""
        self._check()
        d: dict[str, Any] = {
            "shard_id": self.shard_id,
            "atoms": [a.to_dict() for a in self.atoms],
            "scope": self.scope,
            "decay_class": self.decay_class.value,
            "created_at": self.created_at,
        }
        if self.origin is not None:
            d["origin"] = self.origin
        if self.session is not None:
            d["session"] = self.session
        if self.trace_ref:
            d["trace_ref"] = self.trace_ref
        if self.parent_shard_id:
            d["parent_shard_id"] = self.parent_shard_id
        if self.tags:
            d["tags"] = self.tags
        if self.meta:
            d["meta"] = self.meta
        if self.last_checked is not None:
            d["last_checked"] = self.last_checked
        if self.check_count:
            d["check_count"] = self.check_count
        if self.cap_id is not None:
            d["cap_id"] = self.cap_id
        if self.created_by is not None:
            d["created_by"] = self.created_by
        if self.signature is not None:
            d["signature"] = self.signature
        return d

    def to_json(self) -> str:
        """Canonical JSON for storage."""
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> MemoryShard:
        shard = cls(
            atoms=[ShardAtom.from_dict(a) for a in d["atoms"]],
            scope=d["scope"],
            origin=d.get("origin"),
            decay_class=DecayClass(d.get("decay_class", "stable")),
            created_at=d.get("created_at", _now_iso()),
            trace_ref=d.get("trace_ref"),
            parent_shard_id=d.get("parent_shard_id"),
            tags=d.get("tags", []),
            meta=d.get("meta", {}),
            last_checked=d.get("last_checked"),
            check_count=d.get("check_count", 0),
            signature=d.get("signature"),
            created_by=d.get("created_by"),
            cap_id=d.get("cap_id"),
            session=d.get("session"),
        )
        # Verify content address if provided
        stored_id = d.get("shard_id")
        if stored_id and stored_id != shard.shard_id:
            raise ValueError(
                f"Shard content mismatch: stored={stored_id}, "
                f"computed={shard.shard_id}"
            )
        return shard

    @classmethod
    def from_json(cls, raw: str) -> MemoryShard:
        return cls.from_dict(json.loads(raw))

    # === Signing / Verification (Ed25519) ===

    def signing_payload(self) -> bytes:
        """Canonical bytes covered by the signature.

        Includes every envelope field except `signature` itself and the
        operational counters (`last_checked`, `check_count`) that change
        as a shard is polled. Excluding those means polling doesn't
        invalidate the signature.

        shard_id stays in the signed payload — it's recomputed in
        to_dict() from {atoms, scope, origin, session}, so the signature ends
        up binding the content address to the envelope.
        """
        d = self.to_dict()
        d.pop("signature", None)
        d.pop("last_checked", None)
        d.pop("check_count", None)
        return _canonical_json(d)

    def sign(
        self,
        private_key_bytes: bytes,
        *,
        pubkey_bytes: bytes | None = None,
    ) -> None:
        """Sign this shard in place with an Ed25519 private key.

        Sets `signature` (hex Ed25519) and `created_by` (sha256 hex of
        the public key). If `created_by` was already set, validates that
        it matches the signing key's pubkey thumbprint.

        Args:
            private_key_bytes: 32-byte Ed25519 seed (raw private key).
            pubkey_bytes: optional 32-byte raw public key. Derived from
                the private key if omitted.
        """
        if self.origin is None:
            raise ValueError("a shard without an origin has no author to sign it; use ShardStore.attest()")
        sk = Ed25519PrivateKey.from_private_bytes(private_key_bytes)
        derived_pk = sk.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        if pubkey_bytes is not None and pubkey_bytes != derived_pk:
            raise ValueError("Provided pubkey does not match private key")
        pk = pubkey_bytes or derived_pk
        thumbprint = pubkey_thumbprint(pk)
        if self.created_by is not None and self.created_by != thumbprint:
            raise ValueError(
                f"created_by mismatch: shard claims {self.created_by[:12]}…, "
                f"signing key thumbprint is {thumbprint[:12]}…"
            )
        self.created_by = thumbprint
        self.signature = sk.sign(self.signing_payload()).hex()

    def verify(self, pubkey_bytes: bytes) -> bool:
        """Verify the shard's signature against a public key.

        Returns True on success.

        Raises:
            ValueError: shard is unsigned, or the provided pubkey
                doesn't match the shard's `created_by` thumbprint.
            cryptography.exceptions.InvalidSignature: signature is bad.
        """
        if self.signature is None:
            raise ValueError("Shard has no signature to verify")
        if self.created_by is not None:
            thumbprint = pubkey_thumbprint(pubkey_bytes)
            if thumbprint != self.created_by:
                raise ValueError(
                    f"Pubkey thumbprint {thumbprint[:12]}… does not match "
                    f"created_by {self.created_by[:12]}…"
                )
        pk = Ed25519PublicKey.from_public_bytes(pubkey_bytes)
        pk.verify(bytes.fromhex(self.signature), self.signing_payload())
        return True

    def get_atom(self, key: str) -> ShardAtom | None:
        """Find the first atom with a matching key."""
        return next((a for a in self.atoms if a.key == key), None)

    def hydrate_context(self) -> str:
        """Render this shard as injectable agent context.

        Full XML-tagged format with atom kind labels. Use this when
        the consuming agent parses structured context.

        One entry per atom, by shape (first match wins):

        - ``INSTRUCTION`` kind: ``- **key**: text``, or ``- text``
        - entity, key and value: ``- [kind] entity.key = value``
        - entity and key: ``- [kind] entity.key: text``
        - anything else: ``- [kind] text``

        Every shape also prints ``status`` before the statement
        (``NOT TRUE:`` or ``NO LONGER TRUE:``), and after it the
        ``qualifiers`` and any ``confidence`` below 1.0, as
        ``(only when hour is noon; confidence 0.4)``.

        **Not printed:** ``text`` when the value is (entity, key and
        value), ``entity`` and ``key`` on a freeform entry, ``value``
        on an instruction, ``source_ref``, and every shard field except
        ``scope`` and the first tag.

        Fields are kept from forging entries or the wrapper: line breaks
        in an entity, key, value, qualifier, scope or tag print as
        ``\\n``; continuation lines of ``text`` are indented; a ``<`` that
        would open or close ``<shard>`` prints as ``&lt;``.

        For token-constrained scenarios, use hydrate_compact() instead.
        """
        lines = []
        for atom in self.atoms:
            mark, notes = atom._marker(), atom._suffix()
            if atom.kind == AtomKind.INSTRUCTION:
                # Instructions render as actionable steps
                if atom.key:
                    body = f"**{_one_line(atom.key)}**: {_block(atom.text)}"
                else:
                    body = _block(atom.text)
                lines.append(f"- {mark}{body}{notes}")
                continue
            if atom.entity and atom.key and atom.value:
                body = f"{_one_line(atom.entity)}.{_one_line(atom.key)} = {_one_line(atom.value)}"
            elif atom.entity and atom.key:
                body = f"{_one_line(atom.entity)}.{_one_line(atom.key)}: {_block(atom.text)}"
            else:
                body = _block(atom.text)
            lines.append(f"- [{atom.kind.value}] {mark}{body}{notes}")
        scope_label = self.tags[0] if self.tags else self.scope
        return (
            f"<shard scope=\"{_attribute(self.scope)}\" label=\"{_attribute(scope_label)}\">\n"
            + "\n".join(lines)
            + "\n</shard>"
        )

    def hydrate_compact(self) -> str:
        """Render this shard as minimal key=value pairs.

        No XML wrapper, no atom kind labels. Just the facts.
        Roughly 40-60% fewer characters than hydrate_context(),
        depending on atom structure.

        One entry per atom, by shape (first match wins):

        - entity, key and value: ``entity.key=value``
        - key and value: ``key=value``
        - key: ``key: text``
        - anything else: ``text``

        Every shape also prints ``status`` before the statement
        (``NOT TRUE:`` or ``NO LONGER TRUE:``), and after it the
        ``qualifiers`` and any ``confidence`` below 1.0, as
        ``(only when hour is noon; confidence 0.4)``.

        **Not printed:** ``text`` when the value is, ``entity`` without
        both a key and a value, the atom ``kind``, ``source_ref``, and
        every shard field, scope and tags included.

        Line breaks and ``<shard>`` tags are neutralized as in
        hydrate_context().

        Use this in token-constrained contexts where every token
        counts (large context assembly, budget-limited agents).
        """
        lines = []
        for atom in self.atoms:
            if atom.entity and atom.key and atom.value:
                body = f"{_one_line(atom.entity)}.{_one_line(atom.key)}={_one_line(atom.value)}"
            elif atom.key and atom.value:
                body = f"{_one_line(atom.key)}={_one_line(atom.value)}"
            elif atom.key:
                body = f"{_one_line(atom.key)}: {_block(atom.text)}"
            else:
                # Freeform text — entity (if any) is intentionally dropped
                # since there's no key to anchor it. The text alone is the content.
                body = _block(atom.text)
            lines.append(f"{atom._marker()}{body}{atom._suffix()}")
        return "\n".join(lines)
