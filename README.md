# spiritwriter

**Prove where a fact came from, what an agent did, and who allowed it, without relying on anyone else's system.**

spiritwriter is a Python library that keeps the proof with the data. You already trust Git to name a commit without asking a server, and this does the same for facts, permissions and history. Whoever holds the files can check them: offline, years later, with no account and no service to call.

If something is signed, and you already trust the key, it can show who signed it and whether it has changed since. Without a signature, a name is only a name. It can't show whether anyone was right.

---

## You've written this before

Look through a few of your services. Some of these are probably in there, each one slightly different:

| What you wrote | Where it goes wrong | What this does instead |
|---|---|---|
| A function that tidies records before comparing them | Two services tidy them differently, so one customer ends up with two IDs | [One signature](#the-bear-problem) for services that normalize their records the same way |
| A run ID and a table of log rows | Anyone who can write to the table can change what happened | [Each step is chained](#what-happened) to the last. Keep the latest hash somewhere else, and an edit shows |
| A token that says what a job may do | Whoever receives it has to call you to check it, and passing on part of it takes a new one from you | [A signed chain of tokens](#who-was-allowed-to-do-it) carries its own proof, and each one can allow no more than the one before |
| A bucket or folder keyed by hash | You build it again for the next project, with a different layout | [One store](#what-did-we-learn) on disk, with S3 or IPFS to share from it |

So somebody builds a platform. One service hands out the IDs, keeps the log and checks the permissions, and it works well while everyone is inside it. Then an agent turns up from outside, a vendor's or a customer's. It can't see your tables, and it has no reason to take your word for what's in them.

If the answer can be checked from the data, nobody has to own the middle. Each side keeps its own files and does its own checking, and they still agree.

If all your agents work for one team, behind one database, use the database. This is for when they don't.

## Install

```bash
pip install spiritwriter                # core
pip install "spiritwriter[sealed]"      # + NaCl sealed boxes (zero-knowledge)
pip install "spiritwriter[network]"     # + IPFS backend
pip install "spiritwriter[s3]"          # + S3 backend
pip install "spiritwriter[mcp]"         # + MCP server (Python 3.10+)
```

Python 3.9+, or 3.10+ for the MCP server. To work on it: `pip install -e ".[dev,sealed,network,pdf,mcp]"`.

## Is this the same thing?

Two catalogues record the same loop of see-also references. Nothing in a loop says where to start, so they write it down differently. They have never been in touch, and they still get the same identifier:

```python
from spiritwriter.fabric import cycle_digest

ours   = ["Cartography", "Map projections", "Geodesy", "Surveying", "Topographic mapping"]
theirs = ["Geodesy", "Surveying", "Topographic mapping", "Cartography", "Map projections"]

assert cycle_digest(ours) == cycle_digest(theirs)
```

There is only one value to arrive at, so there is no registry to ask. You say which differences don't matter (where a loop starts, which way it runs, what order a group is listed in), and those are the only ones it ignores.

Similarity scores can't do this. Over **200 pairs** of structures, this rule settled **114 of the 114 that match, with 0 wrong merges**. The best similarity cutoff that makes no wrong merges caught **0 of the 114**, because changing what a structure *means* often changes its text less than rewriting it does. [How it was measured](benchmarks/eval/structural_accuracy/).

**Deeper:** [Canonical Forms](docs/canonical-forms.md), and [Computed, Not Assigned](https://spiritwriter.ai/computed-not-assigned.html), with the demonstrations running live.

### The Bear Problem

Records about people and things are messier. One document says "Bear is Aaron's favorite." Another says "Aaron's dog Bear, a Borador." A third mentions Bear, the beer. Match on the name and the dog becomes a beer. Match on embeddings and you can't say why.

The resolver hashes the *defining fields* instead (name, kind, owner) into an **Entity Sense Signature**. Two sources that know the same defining fields get the same signature. Where a field differs, it compares the rest, merges only on a strong match, and flags the weaker ones for a person.

```python
from spiritwriter.fabric.canonicalize import CanonicalRegistry, CanonicalSchema

schema = CanonicalSchema(
    name="person",
    ess_fields=["last_name", "first_name", "dob"],
    fuzzy_fields={"last_name": 0.90, "first_name": 0.80},
)

candidate = {"last_name": "Smith", "first_name": "John", "dob": "1990-05-12"}
with CanonicalRegistry("people.db", schema) as registry:      # one SQLite file that you own
    result = registry.resolve(candidate)
    entity_id = registry.upsert(candidate, result, "source_a", "001")
```

| Tier | Match | Action |
|------|-------|--------|
| T1 | Exact signature | Merge |
| T2 | Strong fuzzy match and strong field overlap | Merge |
| T3 | Fuzzy, with a lower combined score | Flag |
| T4 | Weak overlap | Flag |

**0 wrong merges across 5 benchmark corpora**, with every true match either merged or flagged. No embeddings and no LLM decide a merge. [Measurements, and how we tried to break it](docs/benchmarks/runs-log.md).

Three things to know:

- **Sparse records wait for review.** A record that only says "Bear" is flagged, not merged into the dog. But two records that both say only "Smith" are identical, so they count as one.
- **It only evens out case and spacing,** so [normalize before you resolve](docs/entity-resolution.md#normalize-before-you-resolve).
- **`entity_id` is local** to your registry file. What two registries share without talking is the signature, not the ID.

**Deeper:** [Entity Resolution](docs/entity-resolution.md), [Shingled Extraction](docs/shingled-extraction.md).

## What happened?

An agent's own summary of its work isn't evidence. A trace is: each event carries the hash of the one before, so changing one breaks every link after it.

```python
from spiritwriter.fabric import TraceEmitter, read_events_since, verify_chain

# one file per run
trace = TraceEmitter(run_id="run-001", agent_id="builder", out_path="run-001.jsonl")
trace.emit("task_started", task="migrate the schema")
trace.emit("task_completed", result="success")

events, _ = read_events_since("run-001.jsonl")
assert verify_chain(events)

events[0]["task"] = "drop the schema"
assert not verify_chain(events)
```

Someone who controls the file could still rewrite the whole chain, or cut events off the end. Keep the latest hash somewhere else to catch both. Events can also be signed with Ed25519. That catches a rewrite if you check the signatures, which `verify_chain` doesn't, but never a cut.

**Record your coding agents.** Hooks turn sessions into traces: the main agent, its subagents, every tool call. A prompt is kept as a hash and a length. A tool's input becomes a hash and a short summary, which can include search terms, file paths, web addresses and the agent's own description of a command, so treat a trace as private. In Kiro, recording tool calls is off until you run `spiritwriter-kiro-hook on`, and telling subagents apart is unconfirmed. Kiro can also store tool responses as text, if you ask for it when you install the hooks.

| | Command | Setup |
|---|---|---|
| Claude Code | `spiritwriter-claude-hook` | [skills/claude-code](skills/claude-code/SKILL.md) |
| Kiro (IDE and CLI) | `spiritwriter-kiro-hook install` | [docs/kiro.md](docs/kiro.md) |

Both record on Linux, macOS and Windows. The Kiro install command needs Linux or macOS. A shard can cite the session it was learned in, so a claim leads back to the work behind it.

**Deeper:** [Tracing](docs/tracing.md), [Traced Workflows](docs/traced-workflows.md), and [Android APK audits](docs/audit.md), where anyone with the APK can check the findings offline.

## Who was allowed to do it?

Handing work to another agent shouldn't mean handing over the keys to everything. A token carries the decryption keys, scopes, capabilities and budget for one job. Before it decrypts anything, the store checks that the token hasn't expired, may read, and covers the scope.

```python
from spiritwriter.fabric import (
    Capability, MemoryShard, ShardAtom, ShardStore, create_entitlement, generate_job_key)
from spiritwriter.fabric.shard import AtomKind

store = ShardStore("./shards")
brief = MemoryShard(atoms=[ShardAtom(text="Q3 numbers are final", kind=AtomKind.FACT)],
                    scope="project:report", origin="orchestrator")
key = generate_job_key()
locked = store.encrypt_and_store(brief, key)

token = create_entitlement(
    granted_to="summarizer", granted_by="orchestrator",
    shard_keys={locked.shard_id: key},
    scopes=["project:report"],
    capabilities=[Capability.SHARD_READ],
    secrets=[],
    budget_usd=0.50,
)

print(store.hydrate_with_entitlement(token))    # all the summarizer can read
```

That token isn't signed, so it is only as good as the way you hand it over. Sign it with `token.sign(...)`, and with `issue_delegated` an agent can pass on part of what it was given, signing with its own key. Each step can only narrow what's allowed, and anyone who trusts the first key can check the whole chain. The budget is a limit for each token, not for all of them together.

The rest is checked by whoever runs the work: `BudgetTracker` for spending, and `verify_cap_chain` and `authorize_chain` for a chain that was passed on. The store doesn't do those for you.

**Privacy is a setting.** The same shard can be public and signed, encrypted for the people you name, or sealed so that even whoever runs the server can't read it. That choice is its [posture](docs/shard-postures.md).

**Deeper:** [Entitlements](docs/entitlements.md), [Jobs](docs/jobs.md), [Encryption](docs/encryption.md).

## What did we learn?

Memory is what the rest rests on. A shard is a small bundle of facts, decisions or instructions, stored under the hash of its contents.

```python
from spiritwriter.fabric import MemoryShard, ShardAtom, ShardStore
from spiritwriter.fabric.shard import AtomKind, DecayClass

store = ShardStore("./shards")
ref = store.put(MemoryShard(
    atoms=[
        ShardAtom(text="Project uses FastAPI", kind=AtomKind.FACT,
                  entity="myproject", key="framework", value="FastAPI"),
        ShardAtom(text="Always run migrations before deploying", kind=AtomKind.CONVENTION,
                  entity="myproject", key="deploy_rule", value="migrations-first"),
    ],
    scope="project:myproject", decay_class=DecayClass.STABLE,
))

print(store.hydrate([ref]))     # ready to go in a prompt
```

The address comes from the content alone, so another agent that stores the same thing gets the same one, on any machine. Who said so is kept beside it, as small records that point at it:

```python
from spiritwriter.fabric import MemoryShard, ShardAtom, ShardStore

store = ShardStore("./shards")
fact = MemoryShard(atoms=[ShardAtom(text="Retry limit is 3")], scope="project:myproject")
ref = store.put(fact)

store.attest(ref, "ann", session="run-001")
store.attest(ref, "bob", source_ref="design doc")

assert store.put(fact).shard_id == ref.shard_id                     # still one fact
assert {r.origin for r in store.attestations(ref)} == {"ann", "bob"}  # two voices behind it
```

"The same thing" means the same words in the same scope. Matching different words for one fact is up to you, or to [Nautilus](https://github.com/aaronmarkham/nautilus).

- **Nothing is overwritten.** A new shard can point back to the one it replaces. Named refs give you "the latest" without losing what came before.
- **Conditions stay attached.** An atom can say it only holds at noon, is disputed, or is no longer true, and the prompt says so too.
- **Old things expire** when you want them to: 90 days, 14 days, a day, a few hours, or never.
- **It is files.** Plain JSON on disk, laid out like Git. Share it over a private IPFS swarm or S3 if you need to. [39,625 pages of documentation](docs/benchmarks/docs-corpus.md) went in in 76 seconds, with no database.

**Deeper:** [Memory Shards](docs/memory-shards.md), [Shard Store](docs/shard-store.md), [Network Distribution](docs/network-distribution.md).

## Where it fits

```
  your orchestrator   (LangGraph / CrewAI / a raw loop)     ← bring your own
  your retriever      (vector DB / RAG / full-text search)  ← bring your own
  ─────────────────────────────────────────────────────────
  spiritwriter        identity · provenance · delegation    ← files you own
                      · memory
```

It is **not** an agent framework, a vector database, or a consensus protocol. It settles what can be computed or proven. It won't tell you that Twain and Clemens are one person, or which of two honest sources is right. Refs are local too: if two machines each move "latest", they will differ until you decide.

**From Python,** as above. **From an agent,** by reading a skill: each capability has one in [`skills/`](skills/). **Over MCP,** for any client that speaks it:

```bash
pip install "spiritwriter[mcp]"          # Python 3.10+
python -m spiritwriter_mcp.server --store ./shards --trace ./mcp-trace.jsonl
```

The server has ten tools for shards, refs, checkpoints and results. With `--trace` it records every call.

## Built on it

Two live products run on the same library, at opposite ends of the privacy setting:

| | [news.spiritwriter.ai](https://news.spiritwriter.ai) | [frio.help](https://frio.help) |
|---|---|---|
| **Posture** | maximum transparency | maximum privacy |
| **What it does** | articles atomized, rewritten across the spectrum, every variant linked back to its source | families searching for an incarcerated relative; rosters matched, alerts sent |
| **What you can see** | the full lineage: follow a fact as it mutates | nothing: searches are sealed from the operator |

And two open projects take on questions the library leaves open. Both are early:

- **[Nautilus](https://github.com/aaronmarkham/nautilus): what is still true?** Observers make claims, and claims are never edited. What enough independent voices agree on stays on the surface, and what was replaced sinks but can be dug up. [See a field become a town](https://aaronmarkham.github.io/nautilus/).
- **[semantic-ruler](https://github.com/aaronmarkham/semantic-ruler): what got lost in the retelling?** It breaks a document into facts, writes it again from those facts, and measures what went missing. [Walk through Drift](https://aaronmarkham.github.io/semantic-ruler/drift.html).

Also: [podcasts.spiritwriter.ai](https://podcasts.spiritwriter.ai), [texascrime.org](https://texascrime.org), and [Claude Studio Producer](https://github.com/aaronmarkham/claude-studio-producer), the worked example in [Traced Workflows](docs/traced-workflows.md).

**Other memory systems** can store into it through a [provider protocol](spiritwriter/integrations/base.py). There is one adapter so far, for [mempalace](https://github.com/aaronmarkham/mempalace).

## Examples

Self-contained demos that exercise the fabric APIs end-to-end: no LLM calls, no network. Each runs with `python examples/NN_xxx/run.py` and exits 0.

| Demo | What it shows |
|------|---------------|
| [01_simple_trace](examples/01_simple_trace/) | Parent packages a job, spawns a subagent, receives a result shard — two independent hash-chained traces |
| [02_todo_fanout](examples/02_todo_fanout/) | Compound request split into 4 subagents, each writing a result shard with `source_ref` lineage, assembled by the parent |
| [03_skills_and_tools](examples/03_skills_and_tools/) | Agent uses skills and tools to plan a trip; every invocation recorded with input/output hashes |
| [04_governance_divergence](examples/04_governance_divergence/) | Same job run twice — Run A behaves, Run B exceeds budget and capabilities; parent detects violations via trace |
| [05_delegation_with_trace](examples/05_delegation_with_trace/) | Per-key delegation: root → orchestrator → 3 workers, each with its own Ed25519 leaf cap; signed shards trace back to the event that produced them |
| [06_phalanx_flow](examples/06_phalanx_flow/) | Full pipeline — paper → shingled chunking → atoms → memory shard → delegated job → entity resolution, all under one trace |
| [07_deliver_a_skill](examples/07_deliver_a_skill/) | Publish a skill where anyone can fetch it, for one agent to open; a second agent, a forged skill and a withdrawn one are refused |
| [08_agents_on_one_machine](examples/08_agents_on_one_machine/) | Agents on one Linux machine, each as its own user, send each other sealed messages and shards |

Run them under test with `python -m pytest tests/test_demos.py tests/test_delivery.py -v`.

## Documentation

| Guide | Description |
|-------|-------------|
| [Getting Started](docs/getting-started.md) | installation, the layered model, use-case reading paths |
| [Memory Shards](docs/memory-shards.md) | atoms, decay classes, hydration, content addressing |
| [Atoms](docs/atoms.md) | what's flexible vs not, worked examples for every AtomKind |
| [Shard Store](docs/shard-store.md) | storage layout, named refs, scope queries, maintenance |
| [Shard Postures](docs/shard-postures.md) | the trust dial — encryption, signing, scope, decay, distribution as one setting |
| [Encryption](docs/encryption.md) | AES-GCM, NaCl sealed boxes, threat model |
| [Entitlements](docs/entitlements.md) | bearer tokens, capabilities, budget, scope enforcement |
| [Jobs](docs/jobs.md) | packaging delegated sub-agent work; issuer / runner sides |
| [Entity Resolution](docs/entity-resolution.md) | ESS, tiered matching, normalization, batch processing |
| [Canonical Forms](docs/canonical-forms.md) | exact forms under declared symmetry — rings, cycles, groupings, digests |
| [Shingled Extraction](docs/shingled-extraction.md) | overlapping-window extraction with multi-pass consensus |
| [Kiro Sessions](docs/kiro.md) | recording Kiro IDE and CLI sessions: install, event mapping, known gaps |
| [Tracing](docs/tracing.md) | hash-chained provenance, chain verification, signed traces |
| [Traced Workflows](docs/traced-workflows.md) | multi-stage pipelines with checkpoint/resume |
| [Network Distribution](docs/network-distribution.md) | IPFS and S3 backends, choosing between them, manifests, private swarm, L1/L2 resolution |
| [Substrate Flavor](docs/substrate-flavor.md) | wire format + verification rules for library-free implementers in any language |
| [Audit](docs/audit.md) | tamper-evident Android APK security audits |
| [Integration Guide](docs/integration-guide.md) | how frio, perseus-news, and Claude Studio Producer use it |
| [API Reference](docs/api-reference.md) | complete public API surface |

## Architecture

```
spiritwriter/
├── audit/          # Tamper-evident Android APK security audits
├── classify/       # Content/theme classification
├── fabric/         # Shards, store, encryption, entitlements, jobs, traces, network
│   ├── shard.py         # MemoryShard, ShardAtom, ShardRef
│   ├── store.py         # ShardStore (Git-style content addressing)
│   ├── crypto.py        # AES-256-GCM encryption
│   ├── sealed.py        # NaCl sealed boxes, Ed25519 signing
│   ├── entitlement.py   # Scoped access tokens
│   ├── orbit.py         # Canonical forms and digests under declared symmetry
│   ├── canonicalize.py  # Entity resolution (CanonicalRegistry, ESS, tiers)
│   ├── emitter.py       # Hash-chained trace events
│   ├── extract.py       # Atom extraction utilities
│   ├── visualize.py     # Mermaid diagram rendering
│   ├── network.py       # NetworkResolver protocol
│   ├── jobs.py          # JobSpec, package_job
│   ├── runner.py        # hydrate_job, BudgetTracker, create_result_shard
│   └── backends/
│       ├── ipfs.py      # IPFS / Kubo backend
│       └── s3.py        # S3 backend (AWS object storage)
├── geo/            # Geographic types and view shards (experimental)
├── agents/         # Agent-harness recorders (Claude Code, Kiro hooks to traces)
├── ingest/         # Document ingestion (PDF)
├── integrations/   # Third-party memory-provider adapters (mempalace, ...)
├── kb/             # Knowledge base CRUD
├── llm/            # LLM provider abstraction (Anthropic)
├── models/         # DocumentAtom, KnowledgeProject
├── secrets/        # OS keychain API key management
├── sw_vocab/       # Terminology canonicalization for spiritwriter's own docs
└── stopwords.py    # Centralized stopword list
spiritwriter_mcp/   # MCP server over the shard store
```

## Tests

```bash
python -m pytest tests/ -v                              # full suite
python -m pytest tests/test_demos.py -v                 # the demos above
python -m pytest tests/test_ipfs_backend.py -v -m ipfs  # IPFS integration (requires Kubo)
python -m pytest tests/test_s3_backend.py -v             # S3 backend (in-memory fake, no AWS)
```

## Benchmarks

```bash
python -m pytest benchmarks/ -v -s
```

See [benchmarks/README.md](benchmarks/README.md) for what's measured and how to read it, and [docs/benchmarks/runs-log.md](docs/benchmarks/runs-log.md) for the tracked measurements over time.

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for release notes (0.8.0+). Pre-1.0 SemVer: **minor** for breaking changes, **patch** for additive/non-breaking changes.

## License

Apache 2.0
