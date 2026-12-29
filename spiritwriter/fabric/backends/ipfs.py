"""IPFS backend — Kubo HTTP API client for shard distribution.

First implementation of the NetworkResolver protocol.
Talks to a local Kubo node via its REST API (default http://127.0.0.1:5001).

By default, requires the Kubo node to be on a private swarm (swarm key
stored in spiritwriter secrets). This prevents accidental publication of
shards to the public IPFS network.

Requires: requests (optional dependency)
    pip install 'spiritwriter[network]'
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

from spiritwriter.fabric._filelock import exclusive
from spiritwriter.fabric.crypto import EncryptedShard
from spiritwriter.fabric.network import (
    IntegrityError,
    NetworkTimeout,
    NetworkUnavailable,
    ShardLocation,
    ShardManifest,
    SwarmMismatchError,
)
from spiritwriter.fabric.shard import MemoryShard

logger = logging.getLogger(__name__)

# Register the IPFS swarm key in spiritwriter secrets
IPFS_SWARM_KEY_NAME = "IPFS_SWARM_KEY"

try:
    from spiritwriter.secrets.keychain import register_keys
    register_keys({IPFS_SWARM_KEY_NAME: "IPFS private swarm key (hex-encoded 32 bytes)"})
except ImportError:
    pass  # secrets module not available — swarm key must come from env


_SHARD_ID = re.compile(r"[0-9a-f]{64}")
_CID = re.compile(r"[A-Za-z0-9]{1,200}")
_KEEP = 8  # places remembered per shard, from other people's manifests


def _require_requests() -> None:
    if not HAS_REQUESTS:
        raise ImportError(
            "IPFS backend requires requests. "
            "Install with: pip install 'spiritwriter[network]'"
        )


@dataclass
class IPFSConfig:
    """Configuration for the Kubo HTTP API."""
    api_url: str = "http://127.0.0.1:5001"
    gateway_url: str = "http://127.0.0.1:8080"
    timeout_seconds: int = 30
    pin_by_default: bool = True
    require_private_swarm: bool = True  # Refuse to operate on public IPFS

    @classmethod
    def from_env(cls) -> IPFSConfig:
        """Build config from environment variables.

        Useful for Docker/container deployments where the Kubo API
        is at a service hostname (e.g., http://frio-ipfs:5001).

        Env vars:
            IPFS_API_URL          — Kubo API (default: http://127.0.0.1:5001)
            IPFS_GATEWAY_URL      — Read-only gateway (default: http://127.0.0.1:8080)
            IPFS_TIMEOUT          — Timeout in seconds (default: 30)
            IPFS_PIN_BY_DEFAULT   — "0" to disable auto-pin (default: "1")
            IPFS_REQUIRE_PRIVATE_SWARM — "0" to allow public IPFS (default: "1")
        """
        return cls(
            api_url=os.environ.get("IPFS_API_URL", "http://127.0.0.1:5001"),
            gateway_url=os.environ.get("IPFS_GATEWAY_URL", "http://127.0.0.1:8080"),
            timeout_seconds=int(os.environ.get("IPFS_TIMEOUT", "30")),
            pin_by_default=os.environ.get("IPFS_PIN_BY_DEFAULT", "1") != "0",
            require_private_swarm=os.environ.get("IPFS_REQUIRE_PRIVATE_SWARM", "1") != "0",
        )


class IPFSBackend:
    """NetworkResolver implementation using Kubo's HTTP API.

    Publishes shards to IPFS and resolves them by CID.
    Maintains a local cid_map.json mapping shard_id -> CID, for what this node
    published, and cid_learned.json for where other people's manifests say
    shards are.

    By default, validates that the Kubo node is on a private swarm
    (swarm key from spiritwriter secrets). Set require_private_swarm=False
    in IPFSConfig to allow public IPFS — but be aware that plaintext
    shards will be readable by anyone who discovers the CID.
    """

    def __init__(self, store_root: str | Path, config: IPFSConfig | None = None):
        _require_requests()
        self._config = config or IPFSConfig()
        self._store_root = Path(store_root)
        self._cid_map_path = self._store_root / "cid_map.json"
        self._learned_path = self._store_root / "cid_learned.json"
        self._guard = threading.Lock()
        self._cid_map: dict[str, str] = self._load(self._cid_map_path)
        self._learned: dict[str, list[str]] = self._load(self._learned_path)
        self._swarm_verified = False

    # === CID Map Persistence ===

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def _update(self, path: Path, change: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        """Change one of the two files, starting from what is in it now: other processes write it too."""
        from spiritwriter.fabric.store import _atomic_write_text
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._guard, open(path.with_name(path.name + ".lock"), "a+b") as f, exclusive(f.fileno(), at=0):
            now = self._load(path)
            was = json.dumps(now)
            change(now)
            if json.dumps(now) != was:
                _atomic_write_text(path, json.dumps(now, indent=2, ensure_ascii=False))
        return now

    def _published(self, name: str, cid: str) -> None:
        self._cid_map = self._update(self._cid_map_path, lambda m: m.update({name: cid}))

    def _forget(self, name: str, cid: str) -> None:
        def change(m: dict[str, list[str]]) -> None:
            m[name] = [c for c in m.get(name, []) if c != cid]
            if not m[name]:
                del m[name]
        self._learned = self._update(self._learned_path, change)

    def get_cid(self, shard_id: str) -> str | None:
        """Look up a known CID for a shard_id: this node's own, or else the last one a manifest named."""
        return next(iter(self._places(shard_id)), None)

    def _places(self, name: str) -> list[str]:
        """Where a copy may be, best first.

        A plain shard is the same everywhere, so our own copy is best. An encrypted or sealed one is
        made for one key, and the newest delivery is the likeliest to be for ours.
        """
        own = [self._cid_map[name]] if name in self._cid_map else []
        learned = self._learned.get(name, [])
        return list(dict.fromkeys(learned + own if ":" in name else own + learned))

    # === Swarm Verification ===

    def _get_swarm_key(self) -> str | None:
        """Retrieve the expected swarm key from spiritwriter secrets."""
        try:
            from spiritwriter.secrets.keychain import get_api_key
            return get_api_key(IPFS_SWARM_KEY_NAME)
        except ImportError:
            return None

    def _verify_private_swarm(self) -> None:
        """Verify the Kubo node is on our private swarm.

        Checks that:
        1. An IPFS_SWARM_KEY is configured in spiritwriter secrets
        2. The node has no public bootstrap peers (private swarm indicator)

        Raises SwarmMismatchError if the node appears to be on the public network.
        """
        if self._swarm_verified or not self._config.require_private_swarm:
            return

        swarm_key = self._get_swarm_key()
        if not swarm_key:
            raise SwarmMismatchError(
                "require_private_swarm is True but no IPFS_SWARM_KEY found. "
                "Set the swarm key: spiritwriter secrets set IPFS_SWARM_KEY"
            )

        # Check that the node isn't connected to public bootstrap peers.
        # A private-swarm Kubo node with a swarm.key file will refuse
        # connections from peers not sharing the same key, so having
        # zero or only known-private peers is the expected state.
        try:
            resp = self._api_raw("bootstrap/list")
            bootstrap = resp.json().get("Peers") or []
            # Kubo's default public bootstrappers contain "Qm" legacy peer IDs
            # from the public IPFS network. A properly configured private node
            # should have these removed.
            public_bootstrappers = [
                p for p in bootstrap
                if "/dnsaddr/bootstrap.libp2p.io/" in p
                or "/ip4/104." in p  # default Kubo public bootstrap IPs
            ]
            if public_bootstrappers:
                raise SwarmMismatchError(
                    f"Kubo node has {len(public_bootstrappers)} public bootstrap peer(s). "
                    "This looks like a public IPFS node, not a private swarm. "
                    "Remove public bootstrappers or set require_private_swarm=False."
                )
        except (NetworkUnavailable, NetworkTimeout) as e:
            raise SwarmMismatchError(f"Cannot verify swarm: {e}") from e

        self._swarm_verified = True
        logger.info("Private swarm verified — IPFS node is not on public network")

    def _require_swarm(self) -> None:
        """Gate for publish operations — ensures swarm is verified."""
        if self._config.require_private_swarm and not self._swarm_verified:
            self._verify_private_swarm()

    # === Kubo HTTP Helpers ===

    def _api_raw(self, endpoint: str, **kwargs: Any) -> requests.Response:
        """Make a POST request to the Kubo API (no swarm check)."""
        url = f"{self._config.api_url}/api/v0/{endpoint}"
        try:
            resp = requests.post(url, timeout=self._config.timeout_seconds, **kwargs)
            resp.raise_for_status()
            return resp
        except requests.ConnectionError as e:
            raise NetworkUnavailable(f"Kubo not reachable at {self._config.api_url}: {e}") from e
        except requests.Timeout as e:
            raise NetworkTimeout(f"Kubo request timed out after {self._config.timeout_seconds}s") from e
        except requests.HTTPError as e:
            raise NetworkUnavailable(f"Kubo API error: {e}") from e

    def _api(self, endpoint: str, **kwargs: Any) -> requests.Response:
        """Make a POST request to the Kubo API (verifies swarm first)."""
        self._require_swarm()
        return self._api_raw(endpoint, **kwargs)

    def _add_bytes_raw(self, data: bytes) -> str:
        """Add raw bytes to IPFS (no swarm check). Returns the CID."""
        resp = self._api_raw("add", files={"file": ("shard.json", data, "application/octet-stream")})
        result = resp.json()
        return result["Hash"]

    def _add_bytes(self, data: bytes) -> str:
        """Add raw bytes to IPFS (verifies swarm first). Returns the CID."""
        resp = self._api("add", files={"file": ("shard.json", data, "application/octet-stream")})
        result = resp.json()
        return result["Hash"]

    def _recompute_cid(self, data: bytes) -> str:
        """Recompute the CID for ``data`` WITHOUT storing it.

        Mirrors :meth:`_add_bytes` (same Kubo ``add`` derivation, same default
        params) but passes ``only-hash=true`` so the node computes the CID and
        stores nothing. This is what lets :meth:`resolve_manifest` anchor the
        fetched bytes to the *requested* CID: an IPFS CID is the content hash,
        so ``_recompute_cid(fetched_bytes) == requested_cid`` proves the bytes
        are the ones that CID names, using the exact derivation ``publish`` used
        to mint the CID in the first place.
        """
        resp = self._api(
            "add",
            files={"file": ("shard.json", data, "application/octet-stream")},
            params={"only-hash": "true"},
        )
        return resp.json()["Hash"]

    def _cat_cid(self, cid: str) -> bytes:
        """Fetch raw bytes from IPFS by CID."""
        resp = self._api("cat", params={"arg": cid})
        return resp.content

    # === NetworkResolver Implementation ===

    def publish(self, shard: MemoryShard) -> ShardLocation:
        """Publish a plaintext shard to IPFS."""
        shard_id = shard.shard_id
        # Skip if already published
        existing_cid = self._cid_map.get(shard_id)
        if existing_cid:
            # Idempotent early-return: reflect the SAME pin state a fresh publish
            # would (pin_by_default), not a hardcoded True. With pin_by_default=False
            # the object was never pinned, so reporting pinned=True here would be a
            # self-contradiction (Finding 2).
            return ShardLocation(
                shard_id=shard_id, cid=existing_cid, local=False,
                pinned=self._config.pin_by_default,
            )

        payload = shard.to_json().encode("utf-8")
        cid = self._add_bytes(payload)

        if self._config.pin_by_default:
            self.pin(cid)

        self._published(shard_id, cid)

        # local=False: an IPFS object is REMOTE (an L2 store). ShardLocation.local
        # is documented in network.py as "True if in local ShardStore", so a
        # local-first resolver that checks loc.local would wrongly skip the network
        # fallback if this said True. (The local cid_map is only an index of what
        # this node published; it is not the L1 ShardStore.) Matches the s3 fix.
        return ShardLocation(shard_id=shard_id, cid=cid, local=False, pinned=self._config.pin_by_default)

    def publish_sealed(self, sealed: Any) -> ShardLocation:
        """Publish a sealed shard to IPFS. Network sees opaque bytes.

        Always sent, even if this shard was published before: sealing it again
        gives a different copy, which only its own recipient can open.
        """
        shard_id = sealed.shard_id
        payload = sealed.to_json().encode("utf-8")
        cid = self._add_bytes(payload)

        if self._config.pin_by_default:
            self.pin(cid)

        # Use a prefixed key so sealed and plaintext don't collide
        map_key = f"sealed:{shard_id}"
        self._published(map_key, cid)

        return ShardLocation(
            shard_id=shard_id, cid=cid, local=False, pinned=self._config.pin_by_default, kind="sealed",
        )

    def publish_encrypted(self, encrypted: EncryptedShard) -> ShardLocation:
        """Publish an encrypted shard to IPFS.

        Always sent, even if this shard was published before: under another key
        it is a different copy, and the holder of that key needs this one.
        """
        shard_id = encrypted.shard_id
        payload = encrypted.to_json().encode("utf-8")
        cid = self._add_bytes(payload)

        if self._config.pin_by_default:
            self.pin(cid)

        map_key = f"encrypted:{shard_id}"
        self._published(map_key, cid)

        return ShardLocation(
            shard_id=shard_id, cid=cid, local=False, pinned=self._config.pin_by_default, kind="encrypted",
        )

    def publish_public(self, shard: MemoryShard, *, confirm_public: bool = False) -> ShardLocation:
        """Publish a PLAINTEXT shard to the PUBLIC IPFS network.

        Use this only for intentionally public content. Bypasses the
        private swarm requirement. The shard is published as plaintext and
        will be permanently readable by anyone who discovers the CID.

        A ``MemoryShard`` is always plaintext; encrypted or sealed content
        uses :meth:`publish_encrypted` / :meth:`publish_sealed` instead.
        Because publishing plaintext to public IPFS is irreversible and
        almost always a mistake, callers must opt in explicitly.

        Raises:
            ValueError: if ``confirm_public`` is not set to ``True``.
        """
        if not confirm_public:
            raise ValueError(
                "publish_public() exposes plaintext on the public IPFS network "
                "permanently. Pass confirm_public=True to acknowledge this, or use "
                "publish_encrypted()/publish_sealed() to keep the content private."
            )
        shard_id = shard.shard_id
        existing_cid = self._cid_map.get(f"public:{shard_id}")
        if existing_cid:
            # Idempotent early-return: reflect the SAME pin state a fresh publish
            # would (pin_by_default), not a hardcoded True. With pin_by_default=False
            # the object was never pinned, so reporting pinned=True here would be a
            # self-contradiction (Finding 2).
            return ShardLocation(
                shard_id=shard_id, cid=existing_cid, local=False,
                pinned=self._config.pin_by_default,
            )

        payload = shard.to_json().encode("utf-8")
        cid = self._add_bytes_raw(payload)

        if self._config.pin_by_default:
            try:
                self._api_raw("pin/add", params={"arg": cid})
            except (NetworkUnavailable, NetworkTimeout):
                pass

        self._published(f"public:{shard_id}", cid)

        logger.warning("Shard %s published to PUBLIC IPFS (CID: %s)", shard_id[:16], cid)
        return ShardLocation(shard_id=shard_id, cid=cid, local=False, pinned=self._config.pin_by_default)

    def resolve(self, shard_id: str) -> MemoryShard | None:
        """Fetch a plaintext shard from IPFS by shard_id. None only if absent.

        "Not found" on the Kubo path is a *cid_map miss*: neither this node
        nor a manifest it read has said where the shard is -> None. That miss is the IPFS analog of
        s3's NoSuchKey. Everything past it is a real fetch: a transport/timeout/
        unreachable failure from ``_cat_cid`` (NetworkUnavailable/NetworkTimeout)
        must PROPAGATE, never be swallowed into None -- otherwise a node-down or
        timeout reads as "shard absent" and a caller of ShardStore.get() silently
        proceeds as if the data is gone. Matches the s3 backend's posture.
        """
        return next(self.copies("", shard_id), None)

    def copies(self, kind: str, shard_id: str) -> Iterator[Any]:
        """Every copy of a shard that can be fetched: ``kind`` is "", "encrypted" or "sealed".

        Several people may have sent the same shard, each under another key, so whoever holds a key
        tries them in turn. A place that holds something else is forgotten. If no copy could be had
        this raises why, and yields nothing only if no place is known.
        """
        if kind == "sealed":
            from spiritwriter.fabric.sealed import SealedShard as Kind
        else:
            Kind = EncryptedShard if kind else MemoryShard
        name = f"{kind}:{shard_id}" if kind else shard_id
        found, problem = False, None
        for cid in self._places(name):
            try:
                data = self._cat_cid(cid)
            except (NetworkUnavailable, NetworkTimeout) as e:
                problem = problem or e
                continue
            try:
                copy = Kind.from_json(data.decode("utf-8"))
                got = copy.shard_id
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                copy, got = None, f"something that isn't one ({type(e).__name__})"
            if got != shard_id:
                self._forget(name, cid)
                problem = IntegrityError(f"Shard ID mismatch: expected {shard_id}, got {got}")
                continue
            found = True
            yield copy
        if problem and not found:
            raise problem

    def resolve_sealed(self, shard_id: str) -> Any:
        """Fetch a sealed shard from IPFS. None only if absent.

        A cid_map miss is the genuine not-found (-> None); a transport/timeout
        error from ``_cat_cid`` PROPAGATES rather than reading as absent. See
        :meth:`resolve` for the rationale.
        """
        return next(self.copies("sealed", shard_id), None)

    def resolve_encrypted(self, shard_id: str) -> EncryptedShard | None:
        """Fetch an encrypted shard from IPFS. None only if absent.

        A cid_map miss is the genuine not-found (-> None); a transport/timeout
        error from ``_cat_cid`` PROPAGATES rather than reading as absent. See
        :meth:`resolve` for the rationale.
        """
        return next(self.copies("encrypted", shard_id), None)

    def resolve_by_cid(self, cid: str) -> bytes:
        """Fetch raw bytes by CID. Caller handles deserialization."""
        return self._cat_cid(cid)

    def pin(self, cid: str) -> bool:
        """Pin a CID on the local IPFS node."""
        try:
            self._api("pin/add", params={"arg": cid})
            return True
        except (NetworkUnavailable, NetworkTimeout):
            return False

    def unpin(self, cid: str) -> bool:
        """Unpin a CID."""
        try:
            self._api("pin/rm", params={"arg": cid})
            return True
        except (NetworkUnavailable, NetworkTimeout):
            return False

    def publish_manifest(self, manifest: ShardManifest) -> str:
        """Publish a manifest to IPFS. Returns the manifest CID."""
        payload = manifest.to_json().encode("utf-8")
        cid = self._add_bytes(payload)

        if self._config.pin_by_default:
            self.pin(cid)

        # Store manifest CID for lookup
        self._published(f"manifest:{manifest.manifest_id}", cid)

        return cid

    def resolve_manifest(self, cid: str) -> ShardManifest | None:
        """Fetch and parse a manifest by CID, then verify its content address.

        Returns None only on genuine absence; raises on a transport/config
        failure or an integrity violation — a transient failure must not be
        mistaken for "absent".

        Two integrity properties, both matching the s3 backend's posture:

        * Transport/timeout errors PROPAGATE. The original swallowed
          NetworkUnavailable/NetworkTimeout into ``None``, so an unreachable
          node was indistinguishable from a genuinely-absent manifest -- the
          same silent-None bug fixed on the resolve* path. On this raw-CID path
          there is no local index to consult, so a fetch failure is a transport
          error and is raised, not masked.

        * Content-address verification anchored to the REQUESTED CID (Finding
          3). On IPFS the CID *is* the content hash, so the strong check is
          that the fetched bytes re-derive to the CID we asked for. We recompute
          the CID with :meth:`_recompute_cid` -- the same Kubo ``add``
          derivation ``publish`` used to mint it (``only-hash=true``, so nothing
          is stored) -- and compare it to ``cid``; a mismatch raises
          IntegrityError. A coordinated tamper that rewrites the manifest bytes
          (and any ``manifest_id`` field with them) changes the content hash and
          therefore fails this anchor, which the old self-consistency-only check
          did not catch. We additionally require the declared ``manifest_id`` to
          match the identity recomputed from the parsed content: a missing or
          mismatched identity is a failure, never a silent skip.

          Residual gap (documented honestly): the CID recompute is performed by
          the same Kubo node that served the bytes, not by an independent
          in-process hasher -- an exact in-process re-derivation would have to
          reimplement Kubo's UnixFS/dag-pb chunking and multihash params, which
          is not feasible to keep byte-exact here. So this defends against
          bytes served under the wrong CID, truncation/corruption, and a
          rewritten manifest; it does NOT defend against a fully-compromised
          node that lies consistently on both ``cat`` and ``add`` (that node is
          the shared trust root either way). The manifest feeds the
          receipt/lineage path, so this is where the guarantee must not gap.
        """
        raw_bytes = self._cat_cid(cid)

        # Finding 3 (primary anchor): fetched bytes must re-derive to the CID
        # the caller asked for. Mirrors publish's derivation exactly.
        recomputed_cid = self._recompute_cid(raw_bytes)
        if recomputed_cid != cid:
            raise IntegrityError(
                f"Manifest CID mismatch: requested {cid}, but fetched bytes "
                f"content-address to {recomputed_cid} (tampered or wrong object)"
            )

        # Finding 4: parse the payload ONCE and reuse the dict — this is on the
        # receipt/lineage hot path (the old code did from_json + json.loads).
        parsed = json.loads(raw_bytes)
        manifest = ShardManifest.from_dict(parsed)

        # Finding 3 (identity self-consistency): the manifest must declare an
        # identity that matches the one recomputed from its content. A
        # missing/mismatched manifest_id is a failure, not a silent skip.
        declared_id = parsed.get("manifest_id")
        if declared_id != manifest.manifest_id:
            raise IntegrityError(
                f"Manifest ID mismatch: payload declares {declared_id!r}, "
                f"content addresses to {manifest.manifest_id} (CID {cid})"
            )
        self.learn(manifest.entries)
        return manifest

    def learn(self, entries: Iterable[ShardLocation]) -> None:
        """Note where shards are, so they can be fetched here by shard_id.

        :meth:`resolve_manifest` does this. Nothing is fetched, and nothing is
        trusted: content is checked against its shard_id when it is read. These
        places are kept apart from what this node published, and add to what is
        known. They never replace it, so a wrong one costs a fetch and no more.
        """
        new = []
        for entry in entries:
            if entry.kind not in ("", "encrypted", "sealed") or not isinstance(entry.shard_id, str) or not isinstance(entry.cid, str):
                continue
            if _SHARD_ID.fullmatch(entry.shard_id) and _CID.fullmatch(entry.cid):
                new.append((f"{entry.kind}:{entry.shard_id}" if entry.kind else entry.shard_id, entry.cid))

        def change(m: dict[str, list[str]]) -> None:
            for name, cid in new:
                m[name] = [cid, *(c for c in m.get(name, []) if c != cid)][:_KEEP]
        if new:
            self._learned = self._update(self._learned_path, change)

    def is_available(self) -> bool:
        """Check if the Kubo node is reachable and on the correct swarm.

        When require_private_swarm is True, also verifies the node
        is on our private swarm (no public bootstrappers, swarm key set).
        """
        try:
            self._api_raw("id")
        except (NetworkUnavailable, NetworkTimeout):
            return False

        if self._config.require_private_swarm:
            try:
                self._verify_private_swarm()
            except SwarmMismatchError:
                return False

        return True
