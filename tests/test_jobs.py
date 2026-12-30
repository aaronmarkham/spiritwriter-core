"""Tests for job packaging (Phase 4) and job runner (Phase 5)."""

import json
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from spiritwriter.fabric.emitter import TraceEmitter

from spiritwriter.fabric.shard import MemoryShard, ShardAtom, AtomKind, DecayClass
from spiritwriter.fabric.store import ShardStore
from spiritwriter.fabric.crypto import generate_job_key, encrypt_shard, serialize_key
from spiritwriter.fabric.entitlement import (
    Capability, create_entitlement, serialize_token, deserialize_token,
)
from spiritwriter.fabric.jobs import (
    JobSpec, PackagedJob, package_job,
)
from spiritwriter.fabric.runner import (
    JobRunnerError, JobContext, BudgetTracker,
    parse_job_block, hydrate_job, create_result_shard,
)


@pytest.fixture
def tmp_store(tmp_path):
    return ShardStore(tmp_path)


@pytest.fixture
def sample_atoms():
    return [
        ShardAtom(text="Ingrown hairs occur after waxing", kind=AtomKind.FACT,
                  entity="ingrown_hair", key="cause", value="waxing"),
        ShardAtom(text="Use salicylic acid to prevent", kind=AtomKind.INSTRUCTION,
                  key="prevention"),
        ShardAtom(text="Fur Ingrown Concentrate rated 4.8/5", kind=AtomKind.FACT,
                  entity="fur_concentrate", key="rating", value="4.8/5"),
    ]


@pytest.fixture
def sample_spec():
    return JobSpec(
        prompt="Summarize the source material in three bullet points",
        budget_usd=15.0,
        constraints={"max_words": "60", "tier": "standard"},
    )


@pytest.fixture
def agent_id():
    """Test orchestrator identity. Required by package_job() — gets
    recorded as the shards' origin and the entitlement's granted_by."""
    return "test-orchestrator"


# === Phase 4: Job Packaging ===

class TestJobSpec:
    def test_to_atoms_basic(self, sample_spec):
        atoms = sample_spec.to_atoms()
        # prompt + budget + 2 constraints = 4 atoms
        assert len(atoms) == 4
        prompts = [a for a in atoms if a.key == "production_prompt"]
        assert len(prompts) == 1
        assert "three bullet" in prompts[0].text

    def test_to_atoms_budget_atom(self, sample_spec):
        atoms = sample_spec.to_atoms()
        budget_atoms = [a for a in atoms if a.key == "budget_limit"]
        assert len(budget_atoms) == 1
        assert "15.00" in budget_atoms[0].text

    def test_to_atoms_constraints(self, sample_spec):
        atoms = sample_spec.to_atoms()
        constraint_atoms = [a for a in atoms if a.key and a.key.startswith("constraint.")]
        assert len(constraint_atoms) == 2

    def test_no_constraints(self):
        spec = JobSpec(prompt="test", budget_usd=5.0)
        atoms = spec.to_atoms()
        # prompt + budget only — no constraint atoms
        assert len(atoms) == 2
        assert {a.key for a in atoms} == {"production_prompt", "budget_limit"}

    def test_subclass_extends_atoms(self):
        """Subclasses can call super().to_atoms() and append their own."""
        @dataclass
        class ExtendedSpec(JobSpec):
            extra_field: str = "x"

            def to_atoms(self):
                atoms = super().to_atoms()
                atoms.append(ShardAtom(
                    text=self.extra_field,
                    kind=AtomKind.INSTRUCTION,
                    key="extra",
                ))
                return atoms

        spec = ExtendedSpec(prompt="p", budget_usd=1.0, extra_field="hello")
        atoms = spec.to_atoms()
        assert any(a.key == "extra" and a.text == "hello" for a in atoms)
        # Base atoms still there in the same positions
        assert atoms[0].key == "production_prompt"
        assert atoms[1].key == "budget_limit"

    def test_negative_budget_rejected(self):
        with pytest.raises(ValueError, match="budget_usd must be >= 0"):
            JobSpec(prompt="x", budget_usd=-5.0)

    def test_zero_budget_allowed(self):
        # Zero is a valid no-spend assertion (useful for lifecycle testing)
        spec = JobSpec(prompt="x", budget_usd=0.0)
        assert spec.budget_usd == 0.0

    def test_constraint_stringify_non_string_values(self):
        """Pin docs/jobs.md's documented behavior: constraint values
        are formatted via {v} f-string, so non-string values land as
        their str() repr. Keeps code and docs in sync. Includes the
        gotcha cases (True/None) where Python's str() differs from
        what a JSON-minded reader might expect."""
        spec = JobSpec(
            prompt="p",
            budget_usd=1.0,
            constraints={
                "items": [1, 2, 3],
                "config": {"nested": "value"},
                "count": 42,
                "feature": True,         # str(True) is "True", not "true"
                "fallback": None,         # str(None) is "None", not "null"
            },
        )
        constraint_atoms = {
            a.key: a.text
            for a in spec.to_atoms()
            if a.key.startswith("constraint.")
        }
        assert constraint_atoms["constraint.items"] == "items: [1, 2, 3]"
        assert constraint_atoms["constraint.config"] == "config: {'nested': 'value'}"
        assert constraint_atoms["constraint.count"] == "count: 42"
        assert constraint_atoms["constraint.feature"] == "feature: True"
        assert constraint_atoms["constraint.fallback"] == "fallback: None"


class TestPackageJob:
    def test_package_roundtrip(self, tmp_store, sample_atoms, sample_spec, agent_id):
        pkg = package_job(
            store=tmp_store,
            content_atoms=sample_atoms,
            job_spec=sample_spec,
            agent_id=agent_id,
        )
        assert pkg.content_shard_id
        assert pkg.task_shard_id
        assert pkg.entitlement_token is not None
        assert len(pkg.job_key) == 32

    def test_encrypted_shards_stored(self, tmp_store, sample_atoms, sample_spec, agent_id):
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        assert tmp_store.has_encrypted(pkg.content_shard_id)
        assert tmp_store.has_encrypted(pkg.task_shard_id)

    def test_entitlement_has_both_keys(self, tmp_store, sample_atoms, sample_spec, agent_id):
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        token = pkg.entitlement_token
        assert pkg.content_shard_id in token.shard_keys
        assert pkg.task_shard_id in token.shard_keys

    def test_entitlement_capabilities(self, tmp_store, sample_atoms, sample_spec, agent_id):
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        token = pkg.entitlement_token
        assert Capability.SHARD_READ in token.capabilities
        assert Capability.KB_PRODUCE in token.capabilities

    def test_entitlement_budget(self, tmp_store, sample_atoms, sample_spec, agent_id):
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        assert pkg.entitlement_token.budget_usd == 15.0

    def test_spawn_task_text(self, tmp_store, sample_atoms, sample_spec, agent_id):
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        text = pkg.spawn_task_text()
        assert "<sw-job>" in text
        assert "<entitlement>" in text
        assert pkg.content_shard_id in text
        assert pkg.task_shard_id in text
        assert "job runner" in text.lower()

    def test_custom_capabilities(self, tmp_store, sample_atoms, sample_spec, agent_id):
        pkg = package_job(
            tmp_store, sample_atoms, sample_spec,
            agent_id=agent_id,
            capabilities=[Capability.SHARD_READ],
            secrets=["LUMA_API_KEY"],
        )
        assert pkg.entitlement_token.capabilities == [Capability.SHARD_READ]
        assert pkg.entitlement_token.secrets == ["LUMA_API_KEY"]


# === Phase 5: Studio Runner ===

class TestParseJobBlock:
    def test_parse_valid(self):
        text = (
            "<sw-job>\n"
            "<entitlement>{\"token_id\": \"abc\"}</entitlement>\n"
            "<content-shard>sha256_content</content-shard>\n"
            "<task-shard>sha256_task</task-shard>\n"
            "</sw-job>"
        )
        token_str, content_id, task_id = parse_job_block(text)
        assert "abc" in token_str
        assert content_id == "sha256_content"
        assert task_id == "sha256_task"

    def test_parse_missing_fields(self):
        with pytest.raises(JobRunnerError, match="Missing required"):
            parse_job_block("no job block here")


class TestHydrateJob:
    def test_full_roundtrip(self, tmp_store, sample_atoms, sample_spec, agent_id):
        """Package → spawn text → parse → hydrate → get content back."""
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        task_text = pkg.spawn_task_text()

        job = hydrate_job(tmp_store, task_text)

        assert job.prompt is not None
        assert "three bullet" in job.prompt
        assert len(job.content_shard.atoms) == 3
        assert job.budget_usd == 15.0

    def test_config_extraction(self, tmp_store, sample_atoms, sample_spec, agent_id):
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        job = hydrate_job(tmp_store, pkg.spawn_task_text())
        config = job.config
        assert "production_prompt" in config
        assert "budget_limit" in config

    def test_content_text(self, tmp_store, sample_atoms, sample_spec, agent_id):
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        job = hydrate_job(tmp_store, pkg.spawn_task_text())
        text = job.content_text
        assert "ingrown" in text.lower() or "salicylic" in text.lower()

    def test_wrong_store_fails(self, tmp_store, sample_atoms, sample_spec, agent_id):
        """Hydrating from a different store should fail."""
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        task_text = pkg.spawn_task_text()

        empty_store = ShardStore(tmp_store.root / "empty")
        with pytest.raises(JobRunnerError, match="not found"):
            hydrate_job(empty_store, task_text)

    def test_a_plain_shard_the_token_does_not_list_is_refused(self, tmp_store, sample_spec, agent_id):
        other = MemoryShard(atoms=[ShardAtom(text="not in the token")], scope="job:content", origin="me")
        tmp_store.put(other)
        pkg = package_job(tmp_store, [ShardAtom(text="content")], sample_spec, agent_id=agent_id)
        tag = "<content-shard>"
        text = pkg.spawn_task_text().replace(tag + pkg.content_shard_id, tag + other.shard_id)
        with pytest.raises(JobRunnerError, match="does not list"):
            hydrate_job(tmp_store, text)
        with pytest.raises(PermissionError, match="does not list"):
            tmp_store.read_entitled(pkg.entitlement_token, other.shard_id)

    def test_a_wrong_key_is_a_job_error(self, tmp_store, sample_spec, agent_id, tmp_path):
        pkg = package_job(tmp_store, [ShardAtom(text="content")], sample_spec, agent_id=agent_id)
        pkg.entitlement_token.shard_keys[pkg.content_shard_id] = serialize_key(generate_job_key())
        tracer = TraceEmitter(run_id="bad-key", agent_id=agent_id, out_path=str(tmp_path / "bad-key.jsonl"))
        with pytest.raises(JobRunnerError, match="Content shard"):
            hydrate_job(tmp_store, pkg.spawn_task_text(), tracer=tracer)
        events = [json.loads(line) for line in Path(tracer.out_path).read_text().splitlines() if line.strip()]
        assert any(e["type"] == "capability_checked" and e["allowed"] is False for e in events)

    def test_a_missing_key_is_a_job_error(self, tmp_path, sample_spec, agent_id):
        store = ShardStore(tmp_path / "store")
        pkg = package_job(store, [ShardAtom(text="content")], sample_spec, agent_id=agent_id)
        del pkg.entitlement_token.shard_keys[pkg.task_shard_id]
        tracer = TraceEmitter(run_id="no-key", agent_id=agent_id, out_path=str(tmp_path / "no-key.jsonl"))
        with pytest.raises(JobRunnerError, match="does not list"):
            hydrate_job(store, pkg.spawn_task_text(), tracer=tracer)


class TestBudgetTracker:
    def test_basic_tracking(self):
        bt = BudgetTracker(budget_usd=10.0)
        bt.record("luma_gen", 4.32)
        bt.record("tts", 0.02)
        assert bt.spent == pytest.approx(4.34)
        assert bt.remaining == pytest.approx(5.66)

    def test_over_budget(self):
        bt = BudgetTracker(budget_usd=5.0)
        bt.record("luma_gen", 4.32)
        with pytest.raises(JobRunnerError, match="Budget exceeded"):
            bt.record("more_luma", 4.32)

    def test_summary(self):
        bt = BudgetTracker(budget_usd=10.0)
        bt.record("test", 1.50)
        s = bt.summary()
        assert s["budget_usd"] == 10.0
        assert s["spent_usd"] == 1.5
        assert len(s["entries"]) == 1


class TestCreateResultShard:
    def test_basic_result(self, tmp_store, sample_atoms, sample_spec, agent_id):
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        job = hydrate_job(tmp_store, pkg.spawn_task_text())

        result = create_result_shard(job, {
            "budget": {"spent_usd": 4.34, "budget_usd": 15.0},
            "outputs": [
                {"type": "video", "ref": "/path/to/video.mp4"},
                {"type": "youtube", "ref": "https://youtu.be/abc123"},
            ],
            "warnings": ["QA verifier skipped due to known bug"],
        })

        assert result.scope == "job:result"
        assert len(result.atoms) >= 4  # summary + cost + 2 outputs + 1 warning
        assert result.meta["content_shard_id"] == pkg.content_shard_id

    def test_default_parent_shard_id_is_none(self, tmp_store, sample_atoms, sample_spec, agent_id):
        """No parent_shard_id passed → result has no recorded parent.
        Documents the backwards-compatible default."""
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        job = hydrate_job(tmp_store, pkg.spawn_task_text())
        result = create_result_shard(job, {"outputs": []})
        assert result.parent_shard_id is None

    def test_parent_shard_id_kwarg_pins_lineage(self, tmp_store, sample_atoms, sample_spec, agent_id):
        """Passing parent_shard_id makes lineage first-class — no need
        to mutate-then-re-put. The shard_id must reflect the parent at
        construction time (proves the kwarg actually reaches the
        MemoryShard constructor before content addressing happens).
        See docs/jobs.md § 'Lineage through encryption'."""
        # An arbitrary upstream shard the orchestrator wants to pin as parent
        upstream = MemoryShard(
            atoms=[ShardAtom(text="source paragraph", kind=AtomKind.FACT)],
            scope="paper:source",
            origin="orchestrator",
        )
        tmp_store.put(upstream)

        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        job = hydrate_job(tmp_store, pkg.spawn_task_text())

        with_parent = create_result_shard(
            job, {"outputs": []}, parent_shard_id=upstream.shard_id,
        )
        without_parent = create_result_shard(job, {"outputs": []})

        # Lineage pinned correctly
        assert with_parent.parent_shard_id == upstream.shard_id
        # And it survives store round-trip
        tmp_store.put(with_parent)
        back = tmp_store.get(with_parent.shard_id)
        assert back is not None
        assert back.parent_shard_id == upstream.shard_id
        # parent_shard_id is NOT part of the shard_id (it's metadata),
        # so the only difference between with/without is the parent field
        # itself — same shard_id either way.
        assert with_parent.shard_id == without_parent.shard_id


# === Phase 3: Entitlement-Aware Hydration on Store ===

class TestEntitlementHydration:
    def test_hydrate_encrypted_shards(self, tmp_store):
        """Store encrypted shards, hydrate via entitlement token."""
        key = generate_job_key()
        shard = MemoryShard(
            atoms=[ShardAtom(text="secret research", kind=AtomKind.FACT)],
            scope="project:secret",
            origin="test",
        )
        enc = tmp_store.encrypt_and_store(shard, key)

        token = create_entitlement(
            granted_to="runner",
            granted_by="test",
            shard_keys={shard.shard_id: key},
            scopes=["project:*"],
            capabilities=[Capability.SHARD_READ],
            secrets=[],
            budget_usd=10.0,
        )

        result = tmp_store.hydrate_with_entitlement(token)
        assert "secret research" in result

    def test_wrong_scope_rejected(self, tmp_store):
        key = generate_job_key()
        shard = MemoryShard(
            atoms=[ShardAtom(text="secret", kind=AtomKind.FACT)],
            scope="project:secret",
            origin="test",
        )
        tmp_store.encrypt_and_store(shard, key)

        token = create_entitlement(
            granted_to="runner",
            granted_by="test",
            shard_keys={shard.shard_id: key},
            scopes=["other:*"],  # Wrong scope
            capabilities=[Capability.SHARD_READ],
            secrets=[],
            budget_usd=10.0,
        )

        with pytest.raises(PermissionError, match="not entitled"):
            tmp_store.hydrate_with_entitlement(token)

    def test_expired_token_rejected(self, tmp_store):
        key = generate_job_key()
        shard = MemoryShard(
            atoms=[ShardAtom(text="secret", kind=AtomKind.FACT)],
            scope="project:x",
            origin="test",
        )
        tmp_store.encrypt_and_store(shard, key)

        token = create_entitlement(
            granted_to="runner",
            granted_by="test",
            shard_keys={shard.shard_id: key},
            scopes=["project:*"],
            capabilities=[Capability.SHARD_READ],
            secrets=[],
            budget_usd=10.0,
            expires_at="2020-01-01T00:00:00Z",
        )

        with pytest.raises(PermissionError, match="expired"):
            tmp_store.hydrate_with_entitlement(token)

    def test_missing_capability_rejected(self, tmp_store):
        key = generate_job_key()
        shard = MemoryShard(
            atoms=[ShardAtom(text="secret", kind=AtomKind.FACT)],
            scope="project:x",
            origin="test",
        )
        tmp_store.encrypt_and_store(shard, key)

        token = create_entitlement(
            granted_to="runner",
            granted_by="test",
            shard_keys={shard.shard_id: key},
            scopes=["project:*"],
            capabilities=[Capability.SHARD_WRITE],  # No READ
            secrets=[],
            budget_usd=10.0,
        )

        with pytest.raises(PermissionError, match="shard:read"):
            tmp_store.hydrate_with_entitlement(token)

    def test_hydrate_plaintext_fallback(self, tmp_store):
        """Entitlement can hydrate unencrypted shards too."""
        shard = MemoryShard(
            atoms=[ShardAtom(text="public info", kind=AtomKind.FACT)],
            scope="project:public",
            origin="test",
        )
        tmp_store.put(shard)
        key = generate_job_key()  # Dummy key (won't be used for decryption)

        token = create_entitlement(
            granted_to="runner",
            granted_by="test",
            shard_keys={shard.shard_id: serialize_key(key).encode()},
            scopes=["project:*"],
            capabilities=[Capability.SHARD_READ],
            secrets=[],
            budget_usd=10.0,
        )

        result = tmp_store.hydrate_with_entitlement(token)
        assert "public info" in result


# === Phase 6: Trace Integration ===

class TestTraceIntegration:
    @pytest.fixture
    def tracer(self, tmp_path):
        return TraceEmitter(
            run_id="test-run",
            agent_id="test-agent",
            out_path=str(tmp_path / "trace.jsonl"),
        )

    def _read_events(self, tracer):
        with open(tracer.out_path) as f:
            return [json.loads(line) for line in f]

    def test_package_job_emits_traces(self, tmp_store, sample_atoms, sample_spec, agent_id, tracer):
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id, tracer=tracer)
        events = self._read_events(tracer)
        types = [e["type"] for e in events]
        assert "entitlement_granted" in types
        assert "job_packaged" in types
        # Verify entitlement event has correct fields
        grant_evt = next(e for e in events if e["type"] == "entitlement_granted")
        assert grant_evt["token_id"] == pkg.entitlement_token.token_id
        assert grant_evt["budget_usd"] == 15.0
        assert len(grant_evt["shard_ids"]) == 2

    def test_hydrate_job_emits_traces(self, tmp_store, sample_atoms, sample_spec, agent_id, tracer):
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id)
        job = hydrate_job(tmp_store, pkg.spawn_task_text(), tracer=tracer)
        events = self._read_events(tracer)
        types = [e["type"] for e in events]
        assert "capability_checked" in types
        assert types.count("shard_decrypted") == 2  # content + task
        assert "job_started" in types
        # Verify chain integrity
        for i, evt in enumerate(events):
            if i == 0:
                assert evt["prev_event_hash"] is None
            else:
                assert evt["prev_event_hash"] == events[i - 1]["hash"]

    def test_budget_tracker_emits_traces(self, tracer):
        bt = BudgetTracker(
            budget_usd=10.0, token_id="tok-123", tracer=tracer,
        )
        bt.record("luma_gen", 4.32)
        bt.record("tts", 0.02)
        events = self._read_events(tracer)
        assert len(events) == 2
        assert all(e["type"] == "budget_spent" for e in events)
        assert events[0]["amount"] == 4.32
        assert events[1]["total_spent"] == pytest.approx(4.34)

    def test_full_pipeline_trace_chain(self, tmp_store, sample_atoms, sample_spec, agent_id, tmp_path):
        """Full pipeline: package → hydrate → spend → complete — all traced in one chain."""
        trace_path = str(tmp_path / "full-trace.jsonl")
        tracer = TraceEmitter(run_id="full-test", agent_id=agent_id, out_path=trace_path)

        # Package (main agent)
        pkg = package_job(tmp_store, sample_atoms, sample_spec, agent_id=agent_id, tracer=tracer)

        # Hydrate (sub-agent)
        job = hydrate_job(tmp_store, pkg.spawn_task_text(), tracer=tracer)

        # Work (sub-agent spends budget)
        bt = BudgetTracker(
            budget_usd=job.budget_usd,
            token_id=job.token.token_id,
            tracer=tracer,
        )
        bt.record("luma_gen", 4.32)

        # Complete
        tracer.job_completed(
            token_id=job.token.token_id,
            result_shard_id="result-abc",
            spent_usd=bt.spent,
            outputs=[{"type": "video", "ref": "/path/to/out.mp4"}],
        )

        # Verify full chain
        with open(trace_path) as f:
            events = [json.loads(line) for line in f]

        types = [e["type"] for e in events]
        assert types == [
            "entitlement_granted",
            "job_packaged",
            "capability_checked",
            "shard_decrypted",
            "shard_decrypted",
            "job_started",
            "budget_spent",
            "job_completed",
        ]

        # Every event chains to previous
        for i in range(1, len(events)):
            assert events[i]["prev_event_hash"] == events[i - 1]["hash"]

        # All share same run_id
        assert all(e["run_id"] == "full-test" for e in events)
