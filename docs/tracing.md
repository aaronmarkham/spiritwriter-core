# Tracing and Provenance

A **TraceEmitter** writes hash-chained JSONL event logs — a tamper-evident audit trail covering agent actions, shard lifecycle, and entitlement usage. Every event SHA-256s its own payload and links to the previous event's hash. Mutate any event after the fact, the chain breaks, and `verify_chain()` returns `False`.

This is not a database — there's no query layer, no indexing, no aggregation. It's a structured receipt log that an auditor or another agent can replay to answer "what happened, in what order, and prove nothing's been edited."

## Event Shape

Every event is a JSON object on its own line:

```json
{
  "type": "shard_created",
  "run_id": "run-001",
  "event_id": "550e8400-e29b-41d4-a716-446655440000",
  "ts": "2026-04-17T14:30:00Z",
  "agent_id": "orchestrator",
  "prev_event_hash": "abc123...",
  "shard_id": "def456...",
  "scope": "project:myapp",
  "atom_count": 5,
  "hash": "789xyz..."
}
```

The `hash` field covers everything except itself and `sig`. The `prev_event_hash` field links the chain — `null` for the first event, the previous event's `hash` thereafter. Optional `sig` adds an Ed25519 signature for non-repudiation.

## Quick Start

```python
from spiritwriter.fabric.emitter import TraceEmitter, verify_chain

emitter = TraceEmitter(
    run_id="run-2026-04-17-001",
    agent_id="orchestrator",
    out_path="/tmp/traces/run-001.jsonl",
)

# emit() takes the event type and arbitrary keyword fields
evt = emitter.emit("task_started", task="analyze documents", budget=5.0)
evt["hash"]            # SHA-256 of the event payload
evt["prev_event_hash"] # None for the first event, prior hash thereafter

emitter.emit("task_progress", step=1, status="fetching")
emitter.emit("task_completed", result="success", spent_usd=2.50)

events = emitter.get_events()
assert verify_chain(events)   # False on tamper, insertion, or removal
```

`emit()` writes the JSONL line synchronously and updates the in-memory `prev_hash` for the next event. The output file is append-only; the directory is created on `__init__` if missing.

## Shard Lifecycle Events

Helper methods produce well-known event shapes for the common shard operations:

```python
from spiritwriter.fabric.shard import MemoryShard, ShardAtom, AtomKind

shard = MemoryShard(
    atoms=[ShardAtom(text="Project context", kind=AtomKind.CONTEXT)],
    scope="project:myapp",
    origin="dev-agent",
)

emitter.shard_created(shard_id=shard.shard_id, scope=shard.scope, atom_count=len(shard.atoms))
emitter.shard_resolved(shard_id=shard.shard_id, by_agent="sub-agent-01")
emitter.shard_superseded(old_shard_id=shard.shard_id, new_shard_id="new_shard_abc...")
emitter.spawn_with_shards(
    child_agent_id="script-writer",
    shard_refs=[shard.ref.to_dict()],
    task="Write video script from project context",
)
```

The helpers are thin wrappers around `emit()` — they exist to give every well-known event a stable schema across producers, so a consumer can rely on `evt["type"] == "shard_created"` having `shard_id`, `scope`, `atom_count` no matter who emitted it.

## Entitlement and Budget Events

```python
emitter.entitlement_granted(
    token_id="tok-001",
    granted_to="script-writer",
    shard_ids=[shard.shard_id],
    scopes=["project:*"],
    capabilities=["shard:read", "web:search"],
    budget_usd=10.0,
)

emitter.shard_decrypted(shard_id=shard.shard_id, token_id="tok-001", scope="project:myapp")
emitter.capability_checked(token_id="tok-001", capability="shard:read", allowed=True)
emitter.budget_spent(
    token_id="tok-001",
    label="Claude API call",
    amount=0.15,
    total_spent=2.65,
    budget_usd=10.0,
)
```

`capability_checked` is worth emitting on *both* the allowed and denied paths — the audit trail then shows not only what an agent did, but what it tried to do and was prevented from doing.

## Job Events

Track delegated sub-agent jobs through their full lifecycle. See [jobs.md](jobs.md) for the issuer/runner pattern that emits these.

```python
emitter.job_packaged(
    content_shard_id="content-abc...",
    task_shard_id="task-def...",
    token_id="tok-001",
    budget_usd=5.0,
)
emitter.job_started(
    token_id="tok-001",
    content_shard_id="content-abc...",
    task_shard_id="task-def...",
    prompt="Summarize the source material",
)
emitter.job_completed(
    token_id="tok-001",
    result_shard_id="result-ghi...",
    spent_usd=3.50,
    outputs=[{"type": "summary", "ref": "..."}],
)
# or
emitter.job_failed(
    token_id="tok-001",
    error="Provider timeout after 30s",
    spent_usd=1.20,
)
```

## Decision Extraction

Capture decisions extracted from conversations, attaching them to a shard for downstream provenance:

```python
emitter.decision_extracted(
    shard_id=shard.shard_id,
    decision_text="Use PostgreSQL for session storage",
    entity="myproject",
    rationale="Need ACID guarantees for concurrent writes",
)
```

## Chain Verification

```python
events = emitter.get_events()
assert verify_chain(events)   # True if intact, False if tampered
```

`verify_chain` checks three things, in order:

1. Each event's stored `hash` matches a freshly computed SHA-256 over its other fields.
2. Each event's `prev_event_hash` matches the previous event's `hash`.
3. The first event's `prev_event_hash` is `None`.

Any single-field edit, event insertion, mid-chain removal, or reordering breaks one of those three invariants. There's no signature on `verify_chain` itself — it's a pure function on a list of dicts, so you can verify chains produced by other agents or other runs by reading their JSONL and passing the result.

**One thing `verify_chain` cannot detect: tail-truncation.** Dropping events from the *end* of a chain leaves every remaining event still hashing correctly and linking to its predecessor. To detect a truncated tail, emit a terminal event (e.g. `pipeline_completed`, `run_completed`) and have your consumer assert it's present — or, for stronger guarantees, pin the chain length with an external commitment (a final hash-of-all-priors, or a length receipt to a separate log).

## Cap Context and Provenance Queries

When an agent operates under a delegated capability, pass the authorizing chain to the emitter's constructor and every event picks it up:

```python
from spiritwriter.fabric.emitter import TraceEmitter
from spiritwriter.fabric.shard import pubkey_thumbprint

emitter = TraceEmitter(
    run_id="run-abc",
    agent_id="worker:builder-2",
    out_path="/tmp/traces/builder-2.jsonl",
    cap_id=leaf_cap.cap_id,
    cap_chain=[c.cap_id for c in [root, orchestrator, leaf_cap]],
    subject_thumbprint=pubkey_thumbprint(worker_pubkey),
    role="builder",
)

emitter.emit("step_started", task="analyze")
# event now carries cap_id, cap_chain, subject_thumbprint, role
```

See [entitlements.md](entitlements.md#delegation) for issuing the cap and [substrate-flavor.md](substrate-flavor.md#3-capabilities) for the wire format.

Per-event keyword arguments override the sticky defaults when one event runs under a different cap. Cap context is inside the event's hash, so tampering with cap_id or chain after the fact breaks `verify_chain`.

To link a produced shard to the trace event that emitted it:

```python
shard = MemoryShard(
    atoms=[...],
    scope="sw:article:run-abc:builder-2",
    origin="worker:builder-2",
    cap_id=leaf_cap.cap_id,
    trace_ref=emitter.current_trace_ref(),
)
shard.sign(worker_private_key)
```

`current_trace_ref()` returns `"chain:<run_id>#<last_event_hash>"` — a stable pointer to the most recent event. Parse the ref to answer "which trace event was this shard emitted under?":

```python
from spiritwriter.fabric import parse_trace_ref, latest_trace_ref

run_id, event_hash = parse_trace_ref(shard.trace_ref)   # ValueError if malformed
latest_trace_ref("/tmp/traces/builder-2.jsonl")         # ref of a trace file written elsewhere
```

`trace_ref` is not part of `shard_id`. To keep the same knowledge from two sessions apart, also set `session=run_id` (see [memory-shards.md](memory-shards.md#which-session-learned-it)).

For sessions recorded by the Claude Code or Kiro hooks, ask the recorder instead of reading the trace by hand:

```bash
spiritwriter-claude-hook ref                 # session from CLAUDE_CODE_SESSION_ID
spiritwriter-kiro-hook ref <session_id>      # or from KIRO_SESSION_ID
```

Once events carry cap context, four filter helpers turn the log into a queryable provenance store:

```python
from spiritwriter.fabric.emitter import (
    events_by_cap, events_by_signer, events_by_role, events_under_chain,
)

merged = []
for path in trace_dir.glob("*.jsonl"):
    merged.extend(json.loads(line) for line in path.read_text().splitlines() if line)

events_by_cap(merged, builder_cap.cap_id)          # everything builder #4 did
events_by_role(merged, "inspector")                # everything any inspector did
events_by_signer(merged, key_thumbprint)           # everything signed by a specific key
events_under_chain(merged, user_root_cap.cap_id)   # everything under user X's authority
```

`events_under_chain` is the powerful one: it returns every event whose `cap_chain` contains the given ancestor, surfacing every descendant worker's activity regardless of role. If events have `cap_id` but no `cap_chain`, it falls back to a direct leaf-id match.

See [`examples/05_delegation_with_trace/`](../examples/05_delegation_with_trace/run.py) for the full pattern: root → orchestrator → 3 workers, each producing signed shards under its leaf cap, with chain + signature verification and provenance queries demonstrated.

For a visual of the cap structure rather than the event timeline, render the delegation tree:

```python
from spiritwriter.fabric.visualize import render_trace

mermaid = render_trace(merged_events, diagram_type="delegation")
Path("delegation.mmd").write_text(mermaid, encoding="utf-8")
```

The output reconstructs the tree from `cap_chain` across all events — root cap at the top, branches for intermediate delegators, leaves labeled with their `role` and event count. `render_trace(events, diagram_type="multi-agent")` complements this with per-worker event timelines.

## Signed Traces

For non-repudiation — proving the chain came from a specific keypair holder — pass an Ed25519 signer to the emitter:

```python
from spiritwriter.fabric.sealed import generate_signing_keypair, sign_data

signing_key, verify_key = generate_signing_keypair()

class Signer:
    def __init__(self, key):
        self._key = key
    def sign(self, data):
        # emitter passes the event hash as bytes; signer returns a hex string
        return sign_data(data, self._key).hex()

emitter = TraceEmitter(
    run_id="run-signed",
    agent_id="audited-agent",
    out_path="/tmp/signed-trace.jsonl",
    signer=Signer(signing_key),
)

evt = emitter.emit("action", detail="signed event")
evt["sig"]   # Ed25519 signature hex
```

The emitter calls `signer.sign(hash_bytes)` and stores the result as the `sig` field. The `sig` field is excluded from the chain hash (so signing one event doesn't change what subsequent events link to). To verify, read the events, recompute each `hash`, and verify each `sig` against the corresponding `verify_key` — `verify_chain` only checks structural integrity, not signatures.

## A Typical Chain

A complete delegated job, end to end:

```
entitlement_granted
  job_packaged
    capability_checked (shard:read, allowed=True)
    shard_decrypted (content shard)
    shard_decrypted (task shard)
    job_started
      budget_spent (LLM call)
      budget_spent (provider call)
      shard_created (result shard)
    job_completed
```

Render this as a [Mermaid diagram](traced-workflows.md#provenance-reports) — the trace JSONL is the source of truth for both the audit log *and* the human-readable provenance report.

## Multiple Writers and Live Following

By default an emitter keeps the chain head in memory, so it must be the only writer to its file. When many short-lived processes append to one trace — one process per agent-hook event, say — pass `concurrent=True`:

```python
from spiritwriter.fabric import TraceEmitter

# Each hook invocation builds a fresh emitter; the file stays one chain.
TraceEmitter("session-abc", agent_id, "/var/trace/session-abc.jsonl", concurrent=True).emit(
    "tool_call", tool_use_id=tool_use_id, tool=tool_name
)
```

Each `emit()` takes an exclusive `flock` on the file, reads the chain head from the last line, appends, and fsyncs before releasing. A concurrent emitter pointed at an existing file continues that file's chain rather than starting a second one. If the last line is torn (a writer died mid-append) or isn't a hashed event, `emit()` raises `TraceChainError` instead of forking the chain. Concurrent mode is POSIX-only; on Windows it raises `NotImplementedError`, so give each writer its own file there.

Live consumers tail a trace by byte offset:

```python
from spiritwriter.fabric import ChainVerifier, follow_events, read_events_since

events, offset = read_events_since(path)            # one-shot; pass offset back next time
verifier = ChainVerifier()
for evt, offset in follow_events(path, offset):      # blocks, polling every 0.25s
    if not verifier.feed(evt):
        raise RuntimeError(f"chain broken at {evt['event_id']}")
    render(evt)                                      # persist offset to resume after a restart
```

Offsets always land on a line boundary: a final line still being written is left unconsumed until its newline arrives. Both readers raise `TraceChainError` if the file shrinks below the offset or disappears after being read, because an append-only log that got shorter was rewritten. `ChainVerifier` is the incremental form of `verify_chain`. To resume verification mid-file, pass the hash of the event just before the resume point as `prev_hash`.

## What Tracing Is Not

- **Not a database.** No query layer, no indexing, no aggregation across runs. Read the JSONL (or tail it with `follow_events`), filter in Python.
- **Not authorization.** A trace event records what happened; it doesn't gate what's allowed. Use [entitlements](entitlements.md) for that.
- **Not multi-writer by default.** A default emitter owns its file; two default emitters on the same `out_path` produce interleaved lines that can't be chain-verified. Use `concurrent=True` (above) or give each producer its own file.
- **Not encrypted.** Trace events are plaintext JSONL. If event payloads contain sensitive data (decrypted shard content, raw user input), the file itself needs filesystem-level protection.
