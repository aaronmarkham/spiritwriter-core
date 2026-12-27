"""spiritwriter.fabric — The foundational infrastructure layer.

Storage, encryption, distribution, access control, and provenance —
the "fabric" through which all agent memory flows.

Content-addressed memory shards with DHT-ready distribution,
provenance tracking, and scoped entitlements.

Note on chain-verification naming: two different "chains" live in this
package. ``verify_trace_chain`` (alias of ``verify_chain`` from the
emitter module) walks a hash-linked trace event log. ``verify_cap_chain``
walks a signed capability delegation chain. They serve different
purposes; pick the name that matches your chain type. The plain
``verify_chain`` is preserved for back-compat with existing callers.
"""

from spiritwriter.fabric.shard import (
    MemoryShard,
    ShardAtom,
    ShardRef,
    AtomStatus,
    generate_signing_keypair,
    pubkey_thumbprint,
)
from spiritwriter.fabric.store import ShardStore
from spiritwriter.fabric.emitter import (
    TraceEmitter,
    TraceChainError,
    ChainVerifier,
    read_events_since,
    follow_events,
    verify_chain,
    verify_chain as verify_trace_chain,
    events_by_cap,
    events_by_signer,
    events_by_role,
    events_under_chain,
    TraceRef,
    parse_trace_ref,
    latest_trace_ref,
)
from spiritwriter.fabric.crypto import (
    EncryptedShard, DecryptionError,
    generate_job_key, encrypt_shard, decrypt_shard,
    serialize_key, deserialize_key,
)
from spiritwriter.fabric.entitlement import (
    EntitlementToken, Capability,
    create_entitlement, validate_capability, validate_scope,
    is_expired, get_shard_key, serialize_token, deserialize_token,
    Caveat, CaveatType, KNOWN_CAVEAT_TYPES, UnknownCaveatError,
    validate_caveat, validate_caveats,
    verify_cap_chain, authorize_chain, issue_delegated,
)
from spiritwriter.fabric.delivery import key_card, opening_key, seal_token, open_token
from spiritwriter.fabric.jobs import (
    JobSpec, PackagedJob, package_job,
)
from spiritwriter.fabric.runner import (
    JobRunnerError, JobContext, BudgetTracker,
    parse_job_block, hydrate_job, create_result_shard,
)
from spiritwriter.fabric.network import (
    NetworkResolver, ShardLocation, ShardManifest,
    NetworkUnavailable, NetworkTimeout, IntegrityError,
    SwarmMismatchError,
)
from spiritwriter.fabric.visualize import render_trace
from spiritwriter.fabric.canonicalize import (
    EntitySenseSig,
    ResolutionTier,
    ResolutionResult,
    CanonicalSchema,
    CanonicalRegistry,
    canonicalize_batch,
    # Attribute folding — what an entity's stored fields look like after a
    # T1/T2 match. fold_entity_fields() is pure; field_conflicts() is its
    # non-mutating dry-run twin, and CanonicalRegistry.plan() exposes the
    # same computation without writing. See docs/entity-resolution.md.
    ResolutionPolicy,
    DEFAULT_POLICY,
    FieldConflict,
    FoldResult,
    ResolutionReport,
    fold_entity_fields,
    field_conflicts,
    scalars_equivalent,
    normalize_name,
    normalize_date,
    age_to_bucket,
    fuzzy_score,
    # Pre-resolution normalization helpers (the registry does NOT
    # auto-apply normalizers; pre-process candidates with these before
    # calling resolve()/upsert()). See docs/entity-resolution.md.
    first_initial,
    strip_punctuation,
    strip_accents,
    apply_normalizers,
    pipeline,
)
from spiritwriter.fabric.orbit import (
    padded,
    least_rotation,
    canonical_cycle,
    anchor_cycle,
    cycle_digest,
    apply_permutation,
    permutation_closure,
    canonical_under,
    orbit_digest,
)

__all__ = [
    "MemoryShard",
    "ShardAtom",
    "ShardRef",
    "AtomStatus",
    "TraceRef",
    "parse_trace_ref",
    "latest_trace_ref",
    "generate_signing_keypair",
    "pubkey_thumbprint",
    "ShardStore",
    "key_card",
    "opening_key",
    "seal_token",
    "open_token",
    "TraceEmitter",
    "EncryptedShard",
    "DecryptionError",
    "generate_job_key",
    "encrypt_shard",
    "decrypt_shard",
    "serialize_key",
    "deserialize_key",
    "EntitlementToken",
    "Capability",
    "create_entitlement",
    "validate_capability",
    "validate_scope",
    "is_expired",
    "get_shard_key",
    "serialize_token",
    "deserialize_token",
    "Caveat",
    "CaveatType",
    "KNOWN_CAVEAT_TYPES",
    "UnknownCaveatError",
    "validate_caveat",
    "validate_caveats",
    "verify_cap_chain",
    "authorize_chain",
    "issue_delegated",
    "JobSpec",
    "PackagedJob",
    "package_job",
    "JobRunnerError",
    "JobContext",
    "BudgetTracker",
    "parse_job_block",
    "hydrate_job",
    "create_result_shard",
    "NetworkResolver",
    "ShardLocation",
    "ShardManifest",
    "NetworkUnavailable",
    "NetworkTimeout",
    "IntegrityError",
    "SwarmMismatchError",
    "EntitySenseSig",
    "ResolutionTier",
    "ResolutionResult",
    "CanonicalSchema",
    "CanonicalRegistry",
    "canonicalize_batch",
    "ResolutionPolicy",
    "DEFAULT_POLICY",
    "FieldConflict",
    "FoldResult",
    "ResolutionReport",
    "fold_entity_fields",
    "field_conflicts",
    "scalars_equivalent",
    "normalize_name",
    "normalize_date",
    "age_to_bucket",
    "fuzzy_score",
    "first_initial",
    "strip_punctuation",
    "strip_accents",
    "apply_normalizers",
    "pipeline",
    # Exact canonical forms under declared symmetry (orbit). The
    # counterpart to the fuzzy, confidence-tiered canonicalize path
    # above: here the symmetry is declared and the answer is exact.
    "padded",
    "least_rotation",
    "canonical_cycle",
    "anchor_cycle",
    "cycle_digest",
    "apply_permutation",
    "permutation_closure",
    "canonical_under",
    "orbit_digest",
    "TraceChainError",
    "ChainVerifier",
    "read_events_since",
    "follow_events",
    "verify_chain",
    "verify_trace_chain",
    "events_by_cap",
    "events_by_signer",
    "events_by_role",
    "events_under_chain",
    "render_trace",
]
