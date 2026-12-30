"""Tests for the memory shard system."""

import json
import tempfile
from pathlib import Path

import pytest

from spiritwriter.fabric.shard import (
    MemoryShard,
    ShardAtom,
    ShardRef,
    AtomKind,
    DecayClass,
    generate_signing_keypair,
    pubkey_thumbprint,
)
from spiritwriter.fabric.store import ShardStore
from spiritwriter.fabric.emitter import TraceEmitter
from spiritwriter.fabric.extract import (
    extract_decisions,
    extract_facts,
    extract_atoms,
    extract_from_conversation,
    classify_decay,
)


# === ShardAtom Tests ===

class TestShardAtom:
    def test_basic_creation(self):
        atom = ShardAtom(text="Aaron prefers dark mode", kind=AtomKind.PREFERENCE)
        assert atom.text == "Aaron prefers dark mode"
        assert atom.kind == AtomKind.PREFERENCE
        assert atom.confidence == 1.0

    def test_structured_atom(self):
        atom = ShardAtom(
            text="Aaron's birthday is November 13",
            kind=AtomKind.FACT,
            entity="Aaron",
            key="birthday",
            value="November 13",
        )
        assert atom.entity == "Aaron"
        assert atom.key == "birthday"
        assert atom.value == "November 13"

    def test_content_hash_deterministic(self):
        atom1 = ShardAtom(text="test", kind=AtomKind.FACT, entity="x", key="y", value="z")
        atom2 = ShardAtom(text="test", kind=AtomKind.FACT, entity="x", key="y", value="z")
        assert atom1.content_hash == atom2.content_hash

    def test_content_hash_changes_with_content(self):
        atom1 = ShardAtom(text="test1", kind=AtomKind.FACT)
        atom2 = ShardAtom(text="test2", kind=AtomKind.FACT)
        assert atom1.content_hash != atom2.content_hash

    def test_roundtrip_dict(self):
        atom = ShardAtom(
            text="We chose X over Y",
            kind=AtomKind.DECISION,
            entity="decision",
            key="X over Y",
            value="performance",
            confidence=0.9,
            source_ref="trace:abc123",
        )
        d = atom.to_dict()
        restored = ShardAtom.from_dict(d)
        assert restored.text == atom.text
        assert restored.kind == atom.kind
        assert restored.entity == atom.entity
        assert restored.confidence == 0.9
        assert restored.source_ref == "trace:abc123"

    def test_minimal_dict(self):
        """Minimal atom should not include None fields."""
        atom = ShardAtom(text="hello", kind=AtomKind.CONTEXT)
        d = atom.to_dict()
        assert "entity" not in d
        assert "key" not in d
        assert "value" not in d
        assert "confidence" not in d  # default 1.0 omitted


# === MemoryShard Tests ===

class TestMemoryShard:
    def _make_shard(self, **kwargs):
        defaults = dict(
            atoms=[
                ShardAtom(text="CSP uses Python CLI", kind=AtomKind.FACT),
                ShardAtom(
                    text="Chose namespace packages over submodules",
                    kind=AtomKind.DECISION,
                    entity="decision",
                    key="namespace packages over submodules",
                    value="git submodules are painful",
                ),
            ],
            scope="project:csp",
            origin="agent:main:main",
            tags=["CSP project context"],
        )
        defaults.update(kwargs)
        return MemoryShard(**defaults)

    def test_shard_id_deterministic(self):
        s1 = self._make_shard()
        s2 = self._make_shard()
        assert s1.shard_id == s2.shard_id

    def test_shard_id_changes_with_atoms(self):
        s1 = self._make_shard()
        s2 = self._make_shard(atoms=[ShardAtom(text="different")])
        assert s1.shard_id != s2.shard_id

    def test_ref_creation(self):
        shard = self._make_shard()
        ref = shard.ref
        assert isinstance(ref, ShardRef)
        assert ref.shard_id == shard.shard_id
        assert ref.scope == "project:csp"
        assert ref.label == "CSP project context"

    def test_token_estimate(self):
        shard = self._make_shard()
        estimate = shard.token_estimate
        assert estimate > 0
        assert isinstance(estimate, int)

    def test_roundtrip_json(self):
        shard = self._make_shard(
            trace_ref="chain:abc123#42",
            meta={"version": "0.7.0"},
        )
        raw = shard.to_json()
        restored = MemoryShard.from_json(raw)
        assert restored.shard_id == shard.shard_id
        assert len(restored.atoms) == 2
        assert restored.scope == "project:csp"
        assert restored.trace_ref == "chain:abc123#42"
        assert restored.meta == {"version": "0.7.0"}

    def test_content_verification_on_load(self):
        shard = self._make_shard()
        d = json.loads(shard.to_json())
        # Tamper with content
        d["atoms"][0]["text"] = "TAMPERED"
        with pytest.raises(ValueError, match="content mismatch"):
            MemoryShard.from_dict(d)

    def test_hydrate_context(self):
        shard = self._make_shard()
        ctx = shard.hydrate_context()
        assert '<shard scope="project:csp"' in ctx
        assert "[fact]" in ctx
        assert "[decision]" in ctx
        assert "namespace packages" in ctx
        assert "</shard>" in ctx

    def test_instruction_hydration_rendering(self):
        shard = MemoryShard(
            atoms=[
                ShardAtom(text="Use cs figures inject to add diagrams", kind=AtomKind.INSTRUCTION, key="inject figure"),
                ShardAtom(text="Generic instruction without key", kind=AtomKind.INSTRUCTION),
                ShardAtom(text="A regular fact", kind=AtomKind.FACT),
            ],
            scope="project:test",
            origin="agent:test",
            tags=["test"],
        )
        ctx = shard.hydrate_context()
        assert "**inject figure**:" in ctx  # keyed instruction
        assert "Generic instruction" in ctx  # unkeyed instruction
        assert "[fact]" in ctx  # regular fact unchanged

    def test_hydrate_compact(self):
        shard = MemoryShard(
            atoms=[
                ShardAtom(text="Project uses FastAPI", kind=AtomKind.FACT,
                          entity="myproject", key="framework", value="FastAPI"),
                ShardAtom(text="No Friday deploys", kind=AtomKind.CONVENTION,
                          entity="team", key="deploy_policy", value="no-friday"),
                ShardAtom(text="Some context", kind=AtomKind.CONTEXT),
            ],
            scope="project:test",
            origin="agent:test",
        )
        compact = shard.hydrate_compact()
        # No XML tags
        assert "<shard" not in compact
        assert "</shard>" not in compact
        # No atom kind labels
        assert "[fact]" not in compact
        assert "[convention]" not in compact
        # Key=value pairs present
        assert "myproject.framework=FastAPI" in compact
        assert "team.deploy_policy=no-friday" in compact
        # Freeform text included as-is
        assert "Some context" in compact

    def test_hydrate_compact_fewer_tokens(self):
        shard = MemoryShard(
            atoms=[
                ShardAtom(text="A", kind=AtomKind.FACT,
                          entity="e", key="k1", value="v1"),
                ShardAtom(text="B", kind=AtomKind.FACT,
                          entity="e", key="k2", value="v2"),
            ],
            scope="test",
            origin="test",
        )
        full = shard.hydrate_context()
        compact = shard.hydrate_compact()
        assert len(compact) < len(full)

    def test_parent_shard_tracking(self):
        s1 = self._make_shard()
        s2 = self._make_shard(
            atoms=[ShardAtom(text="updated fact")],
            parent_shard_id=s1.shard_id,
        )
        assert s2.parent_shard_id == s1.shard_id

    def test_last_checked_and_check_count_defaults(self):
        shard = self._make_shard()
        assert shard.last_checked is None
        assert shard.check_count == 0

    def test_last_checked_and_check_count_set(self):
        shard = self._make_shard(
            last_checked="2025-06-15T12:00:00Z",
            check_count=42,
        )
        assert shard.last_checked == "2025-06-15T12:00:00Z"
        assert shard.check_count == 42

    def test_last_checked_not_in_content_hash(self):
        """last_checked and check_count are operational metadata,
        not content — they must not affect shard_id."""
        s1 = self._make_shard()
        s2 = self._make_shard(
            last_checked="2025-06-15T12:00:00Z",
            check_count=99,
        )
        assert s1.shard_id == s2.shard_id

    def test_last_checked_roundtrip_json(self):
        shard = self._make_shard(
            last_checked="2025-06-15T12:00:00Z",
            check_count=7,
        )
        raw = shard.to_json()
        restored = MemoryShard.from_json(raw)
        assert restored.last_checked == "2025-06-15T12:00:00Z"
        assert restored.check_count == 7

    def test_last_checked_omitted_when_default(self):
        """Sparse serialization — don't include fields at defaults."""
        shard = self._make_shard()
        d = json.loads(shard.to_json())
        assert "last_checked" not in d
        assert "check_count" not in d

    def test_old_shard_json_without_new_fields(self):
        """Shards serialized before these fields existed still load fine."""
        old_json = json.dumps({
            "shard_id": None,  # will be recomputed
            "atoms": [{"text": "old fact", "kind": "fact"}],
            "scope": "project:legacy",
            "origin": "agent:old",
            "decay_class": "stable",
            "created_at": "2024-01-01T00:00:00Z",
        })
        # Remove shard_id so it doesn't try to verify against None
        d = json.loads(old_json)
        del d["shard_id"]
        shard = MemoryShard.from_dict(d)
        assert shard.last_checked is None
        assert shard.check_count == 0


# === ShardStore Tests ===

class TestShardStore:
    @pytest.fixture
    def store(self, tmp_path):
        return ShardStore(tmp_path / "shards")

    def _make_shard(self, text="test fact", scope="project:test"):
        return MemoryShard(
            atoms=[ShardAtom(text=text, kind=AtomKind.FACT)],
            scope=scope,
            origin="agent:test",
        )

    def test_put_and_get(self, store):
        shard = self._make_shard()
        ref = store.put(shard)
        assert ref.shard_id == shard.shard_id

        retrieved = store.get(ref.shard_id)
        assert retrieved is not None
        assert retrieved.shard_id == shard.shard_id
        assert len(retrieved.atoms) == 1

    def test_idempotent_put(self, store):
        shard = self._make_shard()
        ref1 = store.put(shard)
        ref2 = store.put(shard)
        assert ref1.shard_id == ref2.shard_id
        assert store.count() == 1

    def test_has(self, store):
        shard = self._make_shard()
        assert not store.has(shard.shard_id)
        store.put(shard)
        assert store.has(shard.shard_id)

    def test_delete(self, store):
        shard = self._make_shard()
        store.put(shard)
        assert store.delete(shard.shard_id)
        assert not store.has(shard.shard_id)
        assert store.count() == 0

    def test_delete_nonexistent(self, store):
        assert not store.delete("nonexistent")

    def test_get_nonexistent(self, store):
        assert store.get("nonexistent") is None

    def test_resolve_ref(self, store):
        shard = self._make_shard()
        ref = store.put(shard)
        resolved = store.resolve(ref)
        assert resolved is not None
        assert resolved.shard_id == shard.shard_id

    def test_resolve_many(self, store):
        s1 = self._make_shard("fact 1", "project:a")
        s2 = self._make_shard("fact 2", "project:b")
        ref1 = store.put(s1)
        ref2 = store.put(s2)

        shards = store.resolve_many([ref1, ref2])
        assert len(shards) == 2

    def test_resolve_many_skips_missing(self, store):
        s1 = self._make_shard()
        ref1 = store.put(s1)
        fake_ref = ShardRef(shard_id="nonexistent", scope="test")

        shards = store.resolve_many([ref1, fake_ref])
        assert len(shards) == 1

    def test_hydrate(self, store):
        s1 = self._make_shard("CSP uses Python", "project:csp")
        s2 = self._make_shard("Aaron likes dark mode", "user:prefs")
        ref1 = store.put(s1)
        ref2 = store.put(s2)

        ctx = store.hydrate([ref1, ref2])
        assert "CSP uses Python" in ctx
        assert "Aaron likes dark mode" in ctx
        assert "<shard" in ctx

    def test_hydrate_empty(self, store):
        assert store.hydrate([]) == ""

    def test_by_scope(self, store):
        s1 = self._make_shard("fact 1", "project:csp")
        s2 = self._make_shard("fact 2", "project:csp")
        s3 = self._make_shard("other fact", "project:other")
        store.put(s1)
        store.put(s2)
        store.put(s3)

        csp_shards = store.by_scope("project:csp")
        assert len(csp_shards) == 2
        other_shards = store.by_scope("project:other")
        assert len(other_shards) == 1

    def test_list_scopes(self, store):
        store.put(self._make_shard("a", "project:csp"))
        store.put(self._make_shard("b", "user:prefs"))
        scopes = store.list_scopes()
        assert set(scopes) == {"project:csp", "user:prefs"}

    def test_by_entity_across_scopes(self, store):
        entity = "article:abc123"
        bias_shard = MemoryShard(
            atoms=[ShardAtom(text="left-leaning", kind=AtomKind.FACT,
                             entity=entity, key="bias", value="left")],
            scope="service:perseus",
            origin="agent:perseus",
        )
        rights_shard = MemoryShard(
            atoms=[ShardAtom(text="published in TX", kind=AtomKind.FACT,
                             entity=entity, key="jurisdiction", value="TX")],
            scope="service:frio",
            origin="agent:frio",
        )
        unrelated = MemoryShard(
            atoms=[ShardAtom(text="other", kind=AtomKind.FACT,
                             entity="article:zzz", key="bias", value="right")],
            scope="service:perseus",
            origin="agent:perseus",
        )
        store.put(bias_shard)
        store.put(rights_shard)
        store.put(unrelated)

        shards = store.by_entity(entity)
        assert len(shards) == 2
        assert {s.shard_id for s in shards} == {bias_shard.shard_id, rights_shard.shard_id}

    def test_by_entity_matches_any_atom(self, store):
        entity = "user:alice"
        multi = MemoryShard(
            atoms=[
                ShardAtom(text="unrelated", kind=AtomKind.FACT, entity="user:bob"),
                ShardAtom(text="alice's role", kind=AtomKind.FACT,
                          entity=entity, key="role", value="admin"),
            ],
            scope="project:test",
            origin="agent:test",
        )
        store.put(multi)

        shards = store.by_entity(entity)
        assert len(shards) == 1
        assert shards[0].shard_id == multi.shard_id

    def test_by_entity_no_match(self, store):
        store.put(self._make_shard("unrelated", "project:test"))
        assert store.by_entity("article:missing") == []

    def test_by_entity_skips_encrypted_shards(self, store):
        """Encrypted shards must not surface via entity scan — their
        atom contents are unreadable without the key."""
        from spiritwriter.fabric.crypto import generate_job_key

        entity = "article:secret"
        plaintext = MemoryShard(
            atoms=[ShardAtom(text="public atom", kind=AtomKind.FACT,
                             entity=entity, key="k", value="v")],
            scope="service:public",
            origin="agent:a",
        )
        encrypted_source = MemoryShard(
            atoms=[ShardAtom(text="private atom", kind=AtomKind.FACT,
                             entity=entity, key="k2", value="v2")],
            scope="service:private",
            origin="agent:b",
        )
        store.put(plaintext)
        store.encrypt_and_store(encrypted_source, generate_job_key())

        shards = store.by_entity(entity)
        assert len(shards) == 1
        assert shards[0].shard_id == plaintext.shard_id

    def test_named_refs(self, store):
        shard = self._make_shard()
        store.put(shard)
        store.set_ref("project-csp-latest", shard.shard_id)

        resolved_id = store.get_ref("project-csp-latest")
        assert resolved_id == shard.shard_id

        resolved_shard = store.resolve_ref("project-csp-latest")
        assert resolved_shard is not None
        assert resolved_shard.shard_id == shard.shard_id

    def test_named_ref_nonexistent(self, store):
        assert store.get_ref("nope") is None
        assert store.resolve_ref("nope") is None

    def test_stats(self, store):
        store.put(self._make_shard("a", "project:csp"))
        store.put(self._make_shard("b", "project:csp"))
        store.put(self._make_shard("c", "user:prefs"))

        stats = store.stats()
        assert stats["total_shards"] == 3
        assert stats["total_atoms"] == 3
        assert stats["scopes"]["project:csp"] == 2

    def test_iter_all(self, store):
        store.put(self._make_shard("a"))
        store.put(self._make_shard("b"))
        store.put(self._make_shard("c"))

        all_shards = list(store.iter_all())
        assert len(all_shards) == 3

    def test_prune_expired(self, store):
        # Create a session shard with old timestamp
        shard = MemoryShard(
            atoms=[ShardAtom(text="temp state")],
            scope="session:debug",
            origin="agent:test",
            decay_class=DecayClass.SESSION,
            created_at="2020-01-01T00:00:00Z",  # Very old
        )
        store.put(shard)
        assert store.count() == 1

        pruned = store.prune_expired()
        assert pruned == 1
        assert store.count() == 0

    def test_prune_keeps_permanent(self, store):
        shard = MemoryShard(
            atoms=[ShardAtom(text="permanent fact")],
            scope="core:identity",
            origin="agent:test",
            decay_class=DecayClass.PERMANENT,
            created_at="2020-01-01T00:00:00Z",
        )
        store.put(shard)
        pruned = store.prune_expired()
        assert pruned == 0
        assert store.count() == 1

    def test_prune_respects_last_checked(self, store):
        """A shard with old created_at but recent last_checked should survive."""
        from datetime import datetime, timezone
        recent = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        shard = MemoryShard(
            atoms=[ShardAtom(text="actively polled")],
            scope="monitor:active",
            origin="agent:test",
            decay_class=DecayClass.ACTIVE,  # 14-day TTL
            created_at="2020-01-01T00:00:00Z",  # very old
            last_checked=recent,  # but just checked
        )
        store.put(shard)
        pruned = store.prune_expired()
        assert pruned == 0
        assert store.count() == 1

    def test_prune_keeps_a_shard_stored_again_for_longer(self, store):
        """A put() between the prune read and the delete must not lose the shard."""
        shard = MemoryShard(
            atoms=[ShardAtom(text="Retry limit is 3")],
            scope="project:api",
            decay_class=DecayClass.SESSION,
            created_at="2026-01-01T00:00:00Z",
        )
        ref = store.put(shard)
        read = store.iter_all

        def stored_again_after_reading():
            shards = list(read())
            other = ShardStore(store.root)
            other.put(MemoryShard(
                atoms=[ShardAtom(text="Retry limit is 3")],
                scope="project:api",
                decay_class=DecayClass.PERMANENT,
            ))
            return iter(shards)

        store.iter_all = stored_again_after_reading
        assert store.prune_expired() == 0
        kept = store.get(ref.shard_id)
        assert kept is not None
        assert kept.decay_class is DecayClass.PERMANENT
        assert store.count() == 1


# === TraceEmitter Tests ===

class TestTraceEmitter:
    def test_emit_chain(self, tmp_path):
        out = str(tmp_path / "trace.jsonl")
        emitter = TraceEmitter(
            run_id="run-1",
            agent_id="agent:main",
            out_path=out,
        )

        evt1 = emitter.emit("shard_created", shard_id="sha:abc", scope="project:csp")
        assert evt1["prev_event_hash"] is None
        assert evt1["hash"] is not None

        evt2 = emitter.emit("shard_resolved", shard_id="sha:abc", resolved_by="agent:sub1")
        assert evt2["prev_event_hash"] == evt1["hash"]

        # Verify JSONL
        lines = Path(out).read_text().strip().split("\n")
        assert len(lines) == 2

    def test_shard_lifecycle_events(self, tmp_path):
        out = str(tmp_path / "trace.jsonl")
        emitter = TraceEmitter(run_id="run-1", agent_id="agent:main", out_path=out)

        evt = emitter.shard_created(shard_id="sha:abc", scope="project:csp", atom_count=5)
        assert evt["type"] == "shard_created"
        assert evt["atom_count"] == 5

        evt = emitter.shard_resolved(shard_id="sha:abc", by_agent="agent:sub1")
        assert evt["type"] == "shard_resolved"

        evt = emitter.shard_superseded(old_shard_id="sha:abc", new_shard_id="sha:def")
        assert evt["type"] == "shard_superseded"

    def test_spawn_with_shards(self, tmp_path):
        out = str(tmp_path / "trace.jsonl")
        emitter = TraceEmitter(run_id="run-1", agent_id="agent:main", out_path=out)

        refs = [
            {"shard_id": "sha:abc", "scope": "project:csp"},
            {"shard_id": "sha:def", "scope": "user:prefs"},
        ]
        evt = emitter.spawn_with_shards(
            child_agent_id="agent:sub1",
            shard_refs=refs,
            task="verify AssetRecord fields",
        )
        assert evt["type"] == "spawn_with_shards"
        assert len(evt["shard_refs"]) == 2
        assert evt["task"] == "verify AssetRecord fields"


# === Extraction Tests ===

class TestExtraction:
    def test_extract_decision_because(self):
        atoms = extract_decisions("We decided to use SQLite because it's faster")
        assert len(atoms) == 1
        assert atoms[0].kind == AtomKind.DECISION
        assert atoms[0].entity == "decision"
        assert "SQLite" in atoms[0].key

    def test_extract_decision_chose(self):
        atoms = extract_decisions("Chose namespace packages over submodules because git submodules are painful")
        assert len(atoms) >= 1
        assert atoms[0].kind in (AtomKind.DECISION, AtomKind.CONVENTION)

    def test_extract_convention_always(self):
        atoms = extract_decisions("Always use the librarian path")
        assert len(atoms) == 1
        assert atoms[0].kind == AtomKind.CONVENTION
        assert atoms[0].value == "always"

    def test_extract_convention_never(self):
        atoms = extract_decisions("Never use the legacy fallback")
        assert len(atoms) == 1
        assert atoms[0].kind == AtomKind.CONVENTION
        assert atoms[0].value == "never"

    def test_extract_fact_possessive(self):
        atoms = extract_facts("Aaron's birthday is November 13")
        assert len(atoms) == 1
        assert atoms[0].kind == AtomKind.FACT
        assert atoms[0].entity == "Aaron"
        assert atoms[0].key == "birthday"
        assert atoms[0].value == "November 13"

    def test_extract_fact_my(self):
        atoms = extract_facts("My timezone is America/Los_Angeles")
        assert len(atoms) == 1
        assert atoms[0].entity == "user"
        assert atoms[0].key == "timezone"

    def test_extract_preference(self):
        atoms = extract_facts("I prefer dark mode")
        assert len(atoms) == 1
        assert atoms[0].kind == AtomKind.PREFERENCE
        assert atoms[0].entity == "user"
        assert atoms[0].value == "dark mode"

    def test_extract_atoms_decisions_take_priority(self):
        atoms = extract_atoms("We decided to use Opus because it's smarter")
        assert len(atoms) >= 1
        assert atoms[0].kind == AtomKind.DECISION

    def test_extract_atoms_fallback_to_facts(self):
        atoms = extract_atoms("Aaron's email is aaron@example.com")
        assert len(atoms) >= 1

    def test_extract_from_conversation(self):
        messages = [
            {"role": "user", "text": "We decided to use namespace packages because submodules are painful"},
            {"role": "assistant", "text": "Got it, I'll track that decision."},
            {"role": "user", "text": "My timezone is Pacific"},
            {"role": "user", "text": "hi"},  # Too short, should be skipped
        ]
        atoms = extract_from_conversation(messages, source_ref="trace:abc")
        assert len(atoms) >= 1
        # At least the decision should be extracted
        decision_atoms = [a for a in atoms if a.kind == AtomKind.DECISION]
        assert len(decision_atoms) >= 1
        assert atoms[0].source_ref == "trace:abc"

    def test_extract_deduplication(self):
        messages = [
            {"role": "user", "text": "We decided to use X because Y"},
            {"role": "user", "text": "We decided to use X because Y"},  # duplicate
        ]
        atoms = extract_from_conversation(messages)
        assert len(atoms) == 1

    def test_classify_decay_decision(self):
        atom = ShardAtom(text="chose X", kind=AtomKind.DECISION)
        assert classify_decay(atom) == DecayClass.PERMANENT

    def test_classify_decay_convention(self):
        atom = ShardAtom(text="always use X", kind=AtomKind.CONVENTION)
        assert classify_decay(atom) == DecayClass.PERMANENT

    def test_classify_decay_session(self):
        atom = ShardAtom(text="currently debugging the build", kind=AtomKind.CONTEXT)
        assert classify_decay(atom) == DecayClass.SESSION

    def test_classify_decay_active(self):
        atom = ShardAtom(text="working on the figures CLI", kind=AtomKind.CONTEXT)
        assert classify_decay(atom) == DecayClass.ACTIVE

    def test_classify_decay_permanent_by_key(self):
        atom = ShardAtom(text="Aaron's birthday", kind=AtomKind.FACT, key="birthday")
        assert classify_decay(atom) == DecayClass.PERMANENT

    def test_classify_decay_default_stable(self):
        atom = ShardAtom(text="spiritwriter uses Apache 2.0", kind=AtomKind.FACT)
        assert classify_decay(atom) == DecayClass.STABLE


# === Integration Test ===

class TestIntegration:
    """End-to-end: extract → shard → store → hydrate."""

    def test_full_pipeline(self, tmp_path):
        # 1. Extract from conversation
        messages = [
            {"role": "user", "text": "We decided to use namespace packages because submodules suck"},
            {"role": "user", "text": "Always use the librarian path in CSP"},
            {"role": "user", "text": "My timezone is America/Los_Angeles"},
        ]
        atoms = extract_from_conversation(messages, source_ref="session:abc")
        assert len(atoms) >= 2

        # 2. Create shard
        shard = MemoryShard(
            atoms=atoms,
            scope="project:csp",
            origin="agent:main:main",
            tags=["CSP decisions"],
        )
        assert shard.shard_id  # has content address
        assert shard.token_estimate > 0

        # 3. Store
        store = ShardStore(tmp_path / "store")
        ref = store.put(shard)
        assert store.has(ref.shard_id)

        # 4. Hydrate (simulate sub-agent receiving refs)
        ctx = store.hydrate([ref])
        assert "namespace packages" in ctx or "librarian" in ctx
        assert '<shard scope="project:csp"' in ctx

        # 5. Verify stats
        stats = store.stats()
        assert stats["total_shards"] == 1
        assert stats["total_atoms"] == len(atoms)


class TestGetAtom:
    def test_get_atom_found(self):
        shard = MemoryShard(
            atoms=[
                ShardAtom(text="v1", kind=AtomKind.FACT, key="stage", value="extract_complete"),
                ShardAtom(text="v2", kind=AtomKind.FACT, key="other"),
            ],
            scope="test", origin="t",
        )
        atom = shard.get_atom("stage")
        assert atom is not None
        assert atom.value == "extract_complete"

    def test_get_atom_missing(self):
        shard = MemoryShard(atoms=[], scope="test", origin="t")
        assert shard.get_atom("nope") is None


class TestDeleteRef:
    def test_delete_existing(self, tmp_path):
        store = ShardStore(tmp_path / "store")
        shard = MemoryShard(
            atoms=[ShardAtom(text="x")], scope="test", origin="t",
        )
        ref = store.put(shard)
        store.set_ref("my-ref", ref.shard_id)
        assert store.get_ref("my-ref") is not None
        assert store.delete_ref("my-ref") is True
        assert store.get_ref("my-ref") is None

    def test_delete_nonexistent(self, tmp_path):
        store = ShardStore(tmp_path / "store")
        assert store.delete_ref("nope") is False


class TestListRefs:
    def test_list_all(self, tmp_path):
        store = ShardStore(tmp_path / "store")
        store.set_ref("job:pipe:current", "abc")
        store.set_ref("job:pipe:checkpoint", "def")
        store.set_ref("project-csp", "ghi")
        refs = store.list_refs()
        assert refs == ["job:pipe:checkpoint", "job:pipe:current", "project-csp"]

    def test_list_prefix(self, tmp_path):
        store = ShardStore(tmp_path / "store")
        store.set_ref("job:pipe:current", "abc")
        store.set_ref("job:pipe:checkpoint", "def")
        store.set_ref("project-csp", "ghi")
        refs = store.list_refs(prefix="job:")
        assert refs == ["job:pipe:checkpoint", "job:pipe:current"]


class TestRefNameEncoding:
    """Refs containing Windows-illegal chars round-trip via on-disk encoding."""

    def test_roundtrip_colon(self, tmp_path):
        store = ShardStore(tmp_path / "store")
        store.set_ref("job:pipe:current", "abc")
        assert store.get_ref("job:pipe:current") == "abc"
        assert store.list_refs() == ["job:pipe:current"]
        assert store.delete_ref("job:pipe:current") is True

    def test_roundtrip_all_illegal_chars(self, tmp_path):
        store = ShardStore(tmp_path / "store")
        # Windows forbids < > : " / \ | ? *
        tricky = 'weird<>:"/\\|?*name'
        store.set_ref(tricky, "xyz")
        assert store.get_ref(tricky) == "xyz"
        assert store.list_refs() == [tricky]

    def test_percent_sign_is_escaped(self, tmp_path):
        """A literal `%` in a ref name must roundtrip (not be read as encoding)."""
        store = ShardStore(tmp_path / "store")
        store.set_ref("already%3Aencoded", "one")
        store.set_ref("already:encoded", "two")
        assert store.get_ref("already%3Aencoded") == "one"
        assert store.get_ref("already:encoded") == "two"
        assert sorted(store.list_refs()) == ["already%3Aencoded", "already:encoded"]

    def test_safe_names_stored_unencoded(self, tmp_path):
        """Portable names must not be rewritten on disk (backward compat)."""
        store = ShardStore(tmp_path / "store")
        store.set_ref("project-csp", "abc")
        store.set_ref("snake_case.v2", "def")
        on_disk = sorted(p.name for p in (tmp_path / "store" / "refs").glob("*.ref"))
        assert on_disk == ["project-csp.ref", "snake_case.v2.ref"]

    def test_roundtrip_windows_reserved_device_names(self, tmp_path):
        """CON, PRN, COM1, ... are illegal on Windows even with an extension."""
        store = ShardStore(tmp_path / "store")
        for name in ["CON", "con", "PRN", "COM1", "lpt9", "AUX.log"]:
            store.set_ref(name, f"val-{name}")
            assert store.get_ref(name) == f"val-{name}", f"roundtrip failed for {name!r}"
        listed = store.list_refs()
        assert "CON" in listed and "PRN" in listed and "COM1" in listed
        # The on-disk filename must not start with the reserved token.
        on_disk = sorted(p.name for p in (tmp_path / "store" / "refs").glob("*.ref"))
        for fname in on_disk:
            head = fname.split(".", 1)[0].upper()
            assert head not in {"CON", "PRN", "AUX", "NUL", "COM1", "LPT9"}, (
                f"on-disk {fname!r} still uses reserved device name"
            )

    def test_roundtrip_trailing_dot_and_space(self, tmp_path):
        """Windows silently strips trailing dots / spaces at the FS layer."""
        store = ShardStore(tmp_path / "store")
        store.set_ref("trailing-dot.", "a")
        store.set_ref("trailing-space ", "b")
        assert store.get_ref("trailing-dot.") == "a"
        assert store.get_ref("trailing-space ") == "b"
        assert sorted(store.list_refs()) == ["trailing-dot.", "trailing-space "]


class TestShardSigning:
    """Ed25519 signing for shard authorship attribution.

    These tests cover the leaf-attestation half of the cap-shard model:
    every produced shard can carry a signature from its producer's key,
    plus a created_by thumbprint and a cap_id linking to authority.
    Signing is opt-in — unsigned shards continue to work unchanged.
    """

    def _make_shard(self, **kwargs):
        defaults = dict(
            atoms=[ShardAtom(text="signed fact", kind=AtomKind.FACT)],
            scope="project:test",
            origin="agent:test",
        )
        defaults.update(kwargs)
        return MemoryShard(**defaults)

    # === Keypair / thumbprint helpers ===

    def test_generate_signing_keypair_lengths(self):
        sk, pk = generate_signing_keypair()
        assert len(sk) == 32
        assert len(pk) == 32

    def test_generate_signing_keypair_unique(self):
        sk1, pk1 = generate_signing_keypair()
        sk2, pk2 = generate_signing_keypair()
        assert sk1 != sk2
        assert pk1 != pk2

    def test_pubkey_thumbprint_deterministic(self):
        _, pk = generate_signing_keypair()
        assert pubkey_thumbprint(pk) == pubkey_thumbprint(pk)

    def test_pubkey_thumbprint_format(self):
        _, pk = generate_signing_keypair()
        tp = pubkey_thumbprint(pk)
        assert len(tp) == 64
        int(tp, 16)  # valid hex

    def test_pubkey_thumbprint_differs_for_different_keys(self):
        _, pk1 = generate_signing_keypair()
        _, pk2 = generate_signing_keypair()
        assert pubkey_thumbprint(pk1) != pubkey_thumbprint(pk2)

    # === Signing ===

    def test_sign_sets_signature_and_created_by(self):
        sk, pk = generate_signing_keypair()
        shard = self._make_shard()
        assert shard.signature is None
        assert shard.created_by is None
        shard.sign(sk)
        assert shard.signature is not None
        assert len(shard.signature) == 128  # 64-byte sig as hex
        assert shard.created_by == pubkey_thumbprint(pk)

    def test_sign_is_deterministic(self):
        """Ed25519 is deterministic — same key + same payload = same signature.

        Pin created_at so the two shards have byte-identical signing payloads;
        the default factory uses wall-clock time and drifts between calls.
        """
        sk, _ = generate_signing_keypair()
        ts = "2026-05-10T12:00:00Z"
        s1 = self._make_shard(created_at=ts)
        s2 = self._make_shard(created_at=ts)
        s1.sign(sk)
        s2.sign(sk)
        assert s1.signature == s2.signature

    def test_sign_different_keys_yield_different_signatures(self):
        sk1, _ = generate_signing_keypair()
        sk2, _ = generate_signing_keypair()
        s1 = self._make_shard()
        s2 = self._make_shard()
        s1.sign(sk1)
        s2.sign(sk2)
        assert s1.signature != s2.signature

    def test_sign_with_explicit_pubkey(self):
        sk, pk = generate_signing_keypair()
        shard = self._make_shard()
        shard.sign(sk, pubkey_bytes=pk)
        assert shard.created_by == pubkey_thumbprint(pk)

    def test_sign_rejects_mismatched_pubkey(self):
        sk, _ = generate_signing_keypair()
        _, wrong_pk = generate_signing_keypair()
        shard = self._make_shard()
        with pytest.raises(ValueError, match="does not match"):
            shard.sign(sk, pubkey_bytes=wrong_pk)

    def test_sign_rejects_mismatched_created_by(self):
        """If created_by is preset, signing key must match it."""
        sk1, _ = generate_signing_keypair()
        _, pk2 = generate_signing_keypair()
        shard = self._make_shard(created_by=pubkey_thumbprint(pk2))
        with pytest.raises(ValueError, match="created_by mismatch"):
            shard.sign(sk1)

    def test_sign_accepts_matching_preset_created_by(self):
        sk, pk = generate_signing_keypair()
        shard = self._make_shard(created_by=pubkey_thumbprint(pk))
        shard.sign(sk)  # no error
        assert shard.signature is not None

    # === Verification ===

    def test_verify_valid_signature(self):
        sk, pk = generate_signing_keypair()
        shard = self._make_shard()
        shard.sign(sk)
        assert shard.verify(pk) is True

    def test_verify_unsigned_raises(self):
        _, pk = generate_signing_keypair()
        shard = self._make_shard()
        with pytest.raises(ValueError, match="no signature"):
            shard.verify(pk)

    def test_verify_wrong_pubkey_raises(self):
        sk, _ = generate_signing_keypair()
        _, wrong_pk = generate_signing_keypair()
        shard = self._make_shard()
        shard.sign(sk)
        with pytest.raises(ValueError, match="does not match"):
            shard.verify(wrong_pk)

    def test_verify_tampered_signature_fails(self):
        from cryptography.exceptions import InvalidSignature
        sk, pk = generate_signing_keypair()
        shard = self._make_shard()
        shard.sign(sk)
        # Flip a byte in the signature
        sig_bytes = bytearray(bytes.fromhex(shard.signature))
        sig_bytes[0] ^= 0xFF
        shard.signature = sig_bytes.hex()
        with pytest.raises(InvalidSignature):
            shard.verify(pk)

    def test_verify_tampered_envelope_field_fails(self):
        """Mutating a signed envelope field after signing breaks verification."""
        from cryptography.exceptions import InvalidSignature
        sk, pk = generate_signing_keypair()
        shard = self._make_shard(created_at="2026-01-01T00:00:00Z")
        shard.sign(sk)
        shard.created_at = "2099-12-31T23:59:59Z"
        with pytest.raises(InvalidSignature):
            shard.verify(pk)

    def test_verify_tampered_cap_id_fails(self):
        from cryptography.exceptions import InvalidSignature
        sk, pk = generate_signing_keypair()
        shard = self._make_shard(cap_id="cap:original")
        shard.sign(sk)
        shard.cap_id = "cap:swapped"
        with pytest.raises(InvalidSignature):
            shard.verify(pk)

    # === Operational metadata is excluded from signing ===

    def test_last_checked_change_does_not_break_signature(self):
        """last_checked is mutable poll metadata — must not invalidate sig."""
        sk, pk = generate_signing_keypair()
        shard = self._make_shard()
        shard.sign(sk)
        shard.last_checked = "2026-05-10T12:00:00Z"
        shard.check_count = 5
        assert shard.verify(pk) is True

    # === Content address vs. signature ===

    def test_signature_does_not_affect_shard_id(self):
        """shard_id is over {atoms, scope, origin} only — signing must not change it."""
        sk, _ = generate_signing_keypair()
        unsigned = self._make_shard()
        signed = self._make_shard()
        signed.sign(sk)
        assert signed.shard_id == unsigned.shard_id

    def test_cap_id_does_not_affect_shard_id(self):
        """cap_id is envelope metadata, not content. Same content = same id."""
        s1 = self._make_shard(cap_id="cap:abc")
        s2 = self._make_shard(cap_id="cap:def")
        assert s1.shard_id == s2.shard_id

    # === Serialization ===

    def test_signed_shard_roundtrip(self):
        sk, pk = generate_signing_keypair()
        shard = self._make_shard(cap_id="cap:run-x:builder-2")
        shard.sign(sk)
        raw = shard.to_json()
        restored = MemoryShard.from_json(raw)
        assert restored.signature == shard.signature
        assert restored.created_by == shard.created_by
        assert restored.cap_id == "cap:run-x:builder-2"
        assert restored.verify(pk) is True

    def test_unsigned_shard_omits_new_fields(self):
        """Sparse serialization — don't include None fields."""
        shard = self._make_shard()
        d = json.loads(shard.to_json())
        assert "signature" not in d
        assert "created_by" not in d
        assert "cap_id" not in d

    def test_old_shard_loads_without_signing_fields(self):
        """Pre-signing shards still load cleanly."""
        d = {
            "atoms": [{"text": "old fact", "kind": "fact"}],
            "scope": "project:legacy",
            "origin": "agent:old",
            "decay_class": "stable",
            "created_at": "2024-01-01T00:00:00Z",
        }
        shard = MemoryShard.from_dict(d)
        assert shard.signature is None
        assert shard.created_by is None
        assert shard.cap_id is None

    def test_cap_id_alone_roundtrips_without_signature(self):
        """cap_id can be set without signing (e.g., during construction)."""
        shard = self._make_shard(cap_id="cap:abc")
        raw = shard.to_json()
        restored = MemoryShard.from_json(raw)
        assert restored.cap_id == "cap:abc"
        assert restored.signature is None

    def test_verify_after_json_roundtrip_with_extra_fields(self):
        """Signed shards with optional fields (cap_id, parent_shard_id, meta,
        tags) must verify after round-tripping through JSON."""
        sk, pk = generate_signing_keypair()
        shard = self._make_shard(
            cap_id="cap:abc",
            parent_shard_id="parent:xyz",
            tags=["alpha", "beta"],
            meta={"k": "v"},
            trace_ref="chain:abc#1",
        )
        shard.sign(sk)
        restored = MemoryShard.from_json(shard.to_json())
        assert restored.verify(pk) is True


class TestMoveScope:
    def test_move_creates_new_shard(self, tmp_path):
        store = ShardStore(tmp_path / "store")
        shard = MemoryShard(
            atoms=[ShardAtom(text="task", key="stage", value="queued")],
            scope="jobs:queued", origin="orchestrator",
        )
        ref = store.put(shard)
        new_shard = store.move_scope(ref.shard_id, "jobs:in-progress")
        assert new_shard.scope == "jobs:in-progress"
        assert new_shard.shard_id != shard.shard_id
        assert new_shard.parent_shard_id == shard.shard_id
        # Both exist
        assert store.has(shard.shard_id)
        assert store.has(new_shard.shard_id)

    def test_move_not_found(self, tmp_path):
        store = ShardStore(tmp_path / "store")
        import pytest
        with pytest.raises(KeyError):
            store.move_scope("nonexistent", "jobs:done")


# ── wire stability (golden vectors) ──────────────────────────────────
#
# shard_id is a content address other systems store and compare. It
# holds only while these bytes are stable, so these pin the whole
# chain: atom serialization, canonical JSON encoding, digest.
#
# Both fabric.canonicalize and fabric.orbit import _canonical_json and
# _sha256 from this module, so a change made to suit either of them
# silently re-addresses every shard already emitted anywhere. If one of
# these fails, that is a versioned break, not a refactor: bump a domain
# tag, do not update the constant in place.

GOLDEN_MINIMAL = "5bcde99a2b777943e7e669a3ad8c81ea7d2e13f2cb7d7ad8c2fff349d776130c"
GOLDEN_REPORT = "d38019501716f867e981a353f6468ca90ea7598babf2a013455210f0f3e28f0b"


def _report_atoms():
    """A key/value report shard — the shape a caller builds from a dict.

    Deliberately exercises what a single-atom vector cannot: several
    atoms in sorted-key order, and bool / int / float / None / list /
    dict / non-ASCII values routed through the same ``json.dumps`` the
    callers use.
    """
    report = {
        "checked": True,
        "complete": False,
        "counted": 42,
        "labels": ["alpha", "beta"],
        "missing": None,
        "name": "sample",
        "nested": {"b": 2, "a": 1},
        "ratio": 0.5,
        "unicode": "café",
    }
    return [
        ShardAtom(
            text=f"{key}={value}",
            key=key,
            value=json.dumps(value, sort_keys=True)
            if isinstance(value, (list, dict))
            else str(value),
        )
        for key, value in sorted(report.items())
    ]


def test_golden_minimal_shard_id():
    shard = MemoryShard(
        atoms=[ShardAtom(text="k=v", key="k", value="v")], scope="s", origin="o"
    )
    assert shard.shard_id == GOLDEN_MINIMAL


def test_golden_report_shard_id():
    shard = MemoryShard(
        atoms=_report_atoms(), scope="report:sample:v1", origin="agent:example"
    )
    assert shard.shard_id == GOLDEN_REPORT


def test_shard_id_excludes_meta_and_time():
    """The address covers atoms + scope + origin only.

    Which is what makes a golden vector possible: no clock to freeze,
    and incidental bookkeeping cannot move an address.
    """
    base = dict(
        atoms=[ShardAtom(text="k=v", key="k", value="v")], scope="s", origin="o"
    )
    assert (
        MemoryShard(**base, meta={}).shard_id
        == MemoryShard(**base, meta={"atom_count": 1}).shard_id
        == GOLDEN_MINIMAL
    )


def test_shard_id_covers_atom_order_scope_and_origin():
    """Guards that the vectors above would actually catch a drift.

    A golden constant nobody proves is sensitive can quietly stop
    guarding anything, so assert each covered input moves the address.
    """
    atoms = _report_atoms()
    assert (
        MemoryShard(
            atoms=atoms, scope="report:sample:v1", origin="agent:example"
        ).shard_id
        == GOLDEN_REPORT
    )
    assert (
        MemoryShard(
            atoms=list(reversed(atoms)),
            scope="report:sample:v1",
            origin="agent:example",
        ).shard_id
        != GOLDEN_REPORT
    )
    assert (
        MemoryShard(
            atoms=atoms, scope="report:sample:v2", origin="agent:example"
        ).shard_id
        != GOLDEN_REPORT
    )
    assert (
        MemoryShard(
            atoms=atoms, scope="report:sample:v1", origin="agent:other"
        ).shard_id
        != GOLDEN_REPORT
    )
