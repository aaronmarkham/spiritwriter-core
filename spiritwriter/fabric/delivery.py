"""Hand an entitlement to one agent, so that nobody else can use it.

An entitlement token carries decryption keys in the clear, and ``granted_to``
is only a name, so whoever holds a token can use it. Sealed to an agent's
public key, it can travel over any channel.

An agent has two keys: Ed25519 to sign with, X25519 to open sealed things
with. A *key card* ties them together. It is an ordinary shard, signed with the
first key, that names the second. Without one, anybody could offer their own
opening key as somebody else's.

    card = key_card("builder", box.public_key, signing_key)      # the agent, once
    sealed = seal_token(token, card, builder_public_key)         # the granter
    token = open_token(sealed, box.private_key)                  # the agent

Pair it with ``trusted_keys`` on
:meth:`~spiritwriter.fabric.store.ShardStore.hydrate_with_entitlement`, which
checks who wrote what the token unlocks.

Sealing needs PyNaCl: ``pip install 'spiritwriter[sealed]'``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidSignature

from spiritwriter.fabric.entitlement import EntitlementToken, deserialize_token, serialize_token
from spiritwriter.fabric.sealed import UnsealError, seal_for_owner, unseal_as_owner
from spiritwriter.fabric.shard import AtomKind, DecayClass, MemoryShard, ShardAtom

if TYPE_CHECKING:
    from spiritwriter.fabric.store import ShardStore

KEY_CARD_SCOPE = "agent:keys"
_OPENS_WITH = "opens_with"


def key_card(agent: str, opening_key: bytes, private_key: bytes) -> MemoryShard:
    """A shard, signed by ``agent``, that names the public key to seal things to.

    Args:
        agent: the agent's name.
        opening_key: its 32-byte X25519 public key (``OwnerKeypair.public_key``).
        private_key: its Ed25519 seed, which signs the card.
    """
    if len(opening_key) != 32:
        raise ValueError(f"opening_key must be 32 bytes, got {len(opening_key)}")
    card = MemoryShard(
        atoms=[ShardAtom(
            text=f"{agent} opens what is sealed to {opening_key.hex()}",
            kind=AtomKind.FACT, entity=agent, key=_OPENS_WITH, value=opening_key.hex(),
        )],
        scope=KEY_CARD_SCOPE, origin=agent, decay_class=DecayClass.PERMANENT,
    )
    card.sign(private_key)
    return card


def opening_key(card: MemoryShard, public_key: bytes, *, store: ShardStore | None = None) -> bytes:
    """The key to seal to, once the card proves to be signed by ``public_key``.

    ``public_key`` is the Ed25519 key you already know the agent by. Raises
    ``PermissionError`` if the card is not a key card signed with it.

    A card has no end date. An agent that changes its opening key withdraws the
    old card with ``store.attest(card, agent, status="ended", private_key=...)``.
    Pass a ``store`` that has such records to refuse a withdrawn card.
    """
    try:
        card.verify(public_key)
    except (ValueError, TypeError, InvalidSignature) as e:
        raise PermissionError(f"Key card is not signed by the expected key: {e or type(e).__name__}") from e
    atom = card.atoms[0] if len(card.atoms) == 1 else None
    if card.scope != KEY_CARD_SCOPE or atom is None or atom.key != _OPENS_WITH or atom.status is not None:
        raise PermissionError("Signed, but not a key card")
    if store is not None and store.vouched_by(card, [public_key]) is None:
        raise PermissionError("Key card was withdrawn")
    try:
        key = bytes.fromhex(atom.value)
    except (ValueError, TypeError):
        key = b""
    if len(key) != 32:
        raise PermissionError("Key card does not name a 32-byte key")
    return key


def seal_token(
    token: EntitlementToken, card: MemoryShard, public_key: bytes, *, store: ShardStore | None = None,
) -> bytes:
    """Seal ``token`` so that only the agent known by ``public_key`` can open it.

    If the token names its holder in ``subject_pubkey``, it has to be this agent.
    With a ``store``, a card withdrawn there is refused (see :func:`opening_key`).
    """
    if token.subject_pubkey is not None and token.subject_pubkey != public_key:
        raise PermissionError("Token was issued to a different key")
    return seal_for_owner(serialize_token(token).encode("utf-8"), opening_key(card, public_key, store=store))


def open_token(sealed: bytes, private_key: bytes) -> EntitlementToken:
    """Open a token sealed to you, with your X25519 private key.

    Sealing is anonymous: it proves who can read the token, not who sent it.
    :meth:`EntitlementToken.verify` shows who granted the scopes and
    capabilities, but it does not cover ``shard_keys``, so it says nothing about
    the shards. Pass ``trusted_keys`` when you read them.

    Raises ``UnsealError`` if it was sealed to another key, or is not a token.
    """
    try:
        plain = unseal_as_owner(sealed, private_key)
    except ImportError:
        raise
    except Exception as e:  # PyNaCl's errors, which are not importable without it
        raise UnsealError(f"Token was not sealed to this key, or was changed: {e}") from e
    try:
        return deserialize_token(plain.decode("utf-8"))
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise UnsealError(f"What was sealed is not a token: {type(e).__name__}") from e
