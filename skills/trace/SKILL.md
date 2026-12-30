# Skill: Spiritwriter Trace

Hash-chained event logging for agent provenance and audit trails.

## When to Use

- You need to **log agent actions** with tamper-evident chain integrity
- You need to **track shard access**, encryption, entitlement grants
- You need to **visualize workflows** from trace event logs
- You need **provenance** — who did what, when, linked to what

## Install

```bash
pip install -e /path/to/spiritwriter-core
```

## Concepts

| Concept | What it is |
|---------|-----------|
| **TraceEvent** | A single logged action: event_id (UUID), type, ts, run_id, agent_id, and the fields passed to `emit` |
| **TraceEmitter** | Append-only writer that maintains hash chain. Each event's `prev_event_hash` is the previous event's `hash`. |
| **Hash chain** | SHA-256 chain linking events. Tampering with any event breaks the chain. |

## Python API

### Emit trace events

```python
from spiritwriter.fabric.emitter import TraceEmitter

emitter = TraceEmitter(run_id="run-001", agent_id="lilit", out_path="trace.jsonl")

# Log any event type with keyword fields
emitter.emit("task_started", task="build feature X")
emitter.emit("shard_read", shard_id="abc123", scope="project:csp")
emitter.emit("task_completed", result="success")
```

### Built-in event types

The emitter has convenience methods for common events:

```python
emitter.entitlement_granted(
    token_id="tok-001",
    granted_to="lilit",
    shard_ids=["abc123"],
    scopes=["project:csp"],
    capabilities=["shard:read"],
    budget_usd=10.0,
)
emitter.shard_decrypted(shard_id="abc123", token_id="tok-001", scope="project:csp")
emitter.capability_checked(token_id="tok-001", capability="shard:read", allowed=True)
emitter.budget_spent(
    token_id="tok-001",
    label="model call",
    amount=0.15,
    total_spent=0.15,
    budget_usd=10.0,
)
emitter.job_packaged(
    content_shard_id="content-abc",
    task_shard_id="task-def",
    token_id="tok-001",
    budget_usd=5.0,
)
emitter.job_started(
    token_id="tok-001",
    content_shard_id="content-abc",
    task_shard_id="task-def",
)
emitter.job_completed(
    token_id="tok-001",
    result_shard_id="result-ghi",
    spent_usd=3.50,
)
emitter.job_failed(token_id="tok-001", error="Provider timeout")
```

### Verify chain integrity

```python
from spiritwriter.fabric.emitter import verify_chain

events = emitter.get_events()
is_valid = verify_chain(events)  # True if no tampering
```

### Visualize traces

```python
from spiritwriter.fabric.visualize import load_trace, render_trace

# render_trace takes events, not a path
events = load_trace("trace.jsonl")
mermaid_code = render_trace(
    events,
    diagram_type="workflow"  # or "genealogy" or "multi-agent"
)
```

## Trace Event Schema

```json
{
  "type": "task_started",
  "run_id": "run-001",
  "event_id": "uuid",
  "ts": "ISO-8601",
  "agent_id": "string",
  "task": "build feature X",
  "prev_event_hash": "sha256-of-previous-event",
  "hash": "sha256-of-this-event"
}
```

Events are stored as newline-delimited JSON (JSONL). Each line is one event.

## Source Files

- `spiritwriter/fabric/emitter.py` — TraceEmitter, verify_chain
- `spiritwriter/fabric/visualize.py` — Mermaid diagram generation from traces
