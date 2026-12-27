# spiritwriter Benchmarks

This directory has **two kinds of benchmarks**:

| | What it measures | Where it lives | Docs |
|---|---|---|---|
| **Perf benches** (`bench_*.py`) | ops/sec, latency, scale — "can it handle the load?" | this directory | continue reading this README |
| **Eval suites** ([`eval/`](eval/)) | precision, recall, false-merge rate, per-tier calibration — "is it correct?" | [`eval/`](eval/) | [`eval/README.md`](eval/README.md) and [`docs/benchmarks/`](../docs/benchmarks/) |

Newcomers looking for "what numbers do we cite in marketing or peer
review?" should start at [`docs/benchmarks/runs-log.md`](../docs/benchmarks/runs-log.md)
— that's the campaign report with citable per-corpus numbers, pinned
artifacts, and recommended marketing copy.

The rest of this README covers the perf benches only.

## Perf bench quick start

```bash
# Install with dev + sealed extras
pip install -e ".[dev,sealed]"

# Run all benchmarks (with timing output)
python -m pytest benchmarks/ -v -s

# Run a specific benchmark file
python -m pytest benchmarks/bench_shard_create.py -v -s
python -m pytest benchmarks/bench_store_ops.py -v -s
python -m pytest benchmarks/bench_encryption.py -v -s
python -m pytest benchmarks/bench_entity_resolution.py -v -s
python -m pytest benchmarks/bench_memory_recall.py -v -s

# Run only scale tests
python -m pytest benchmarks/bench_store_ops.py -v -s -k "scale"

# Run only frio/perseus/studio patterns
python -m pytest benchmarks/bench_memory_recall.py -v -s -k "Frio or Perseus or Studio"

# Skip the 1K/5K-shard scale benches — the slow part of a full run
python -m pytest benchmarks/ -v -s -k "not scale"
```

The `-s` flag is important — it shows the benchmark output (ops/sec, latency percentiles).

**Budget ~25 minutes for a full `benchmarks/` run** (95 benches). The nine
scale benches in `bench_store_ops.py` are about 20 of those minutes on their
own — `-k "not scale"` covers the other 86 in roughly 5. Two benches in
`bench_providers.py` skip unless a provider with both STORAGE and
SEMANTIC_SEARCH is configured.

Perf benches are named `bench_*.py`, not `test_*.py`, so a bare `pytest` at the
repo root runs the test suite without dragging the scale tier in behind it.
[`pytest.ini`](pytest.ini) in this directory teaches pytest that pattern, and
applies only when you point pytest at this directory.

## What's Measured

### docs_corpus.py — Real documentation

A script, not a pytest bench. It stores folders of markdown documentation, reads them back, and measures what a later copy adds. Results and how to get the pages: [`docs/benchmarks/docs-corpus.md`](../docs/benchmarks/docs-corpus.md).

### bench_shard_create.py — Shard Construction

- **MemoryShard creation** at 1-5, 20, 100 atoms
- **shard_id computation** (SHA-256 content addressing)
- **Serialization roundtrip** (to_json / from_json)
- **Content hash verification** overhead on deserialization
- **Hydration rendering** (XML-tagged context output)
- **Token estimation** (cost prediction)

### bench_store_ops.py — ShardStore Operations

- **put()** sequential, idempotent, many-scopes, large-atom
- **get()** by ID, miss path, has() check
- **by_scope()** query, list_scopes(), iter_all(), count(), stats()
- **Named refs** — set, get, resolve, list with prefix
- **Hydration pipeline** — 5 and 20 ref resolution
- **Scale behavior** — 100, 1K, 5K shards

### bench_encryption.py — Encryption & Sealed Boxes

- **AES-256-GCM** — key gen, encrypt, decrypt, roundtrip (small/large shards)
- **NaCl sealed boxes** — keypair gen, seal, unseal, raw throughput
- **Ed25519 signing** — keypair gen, sign, verify
- **Encrypted store ops** — encrypt_and_store, decrypt_and_get

### bench_entity_resolution.py — CMC-Lite (speed only)

- **ESS computation** — entity sense signature creation, overlap, equality
- **Normalization** — name, date, fuzzy score, age bucketing
- **resolve()** at 100, 1K, 5K entities (T1, NO_MATCH, fuzzy paths)
- **upsert()** — new entities, existing entities (T1 add-sighting)
- **Batch canonicalization** — 100 and 1000 records
- **Registry queries** — get_entity, find_fuzzy, stats

> **Note:** this file measures *speed* only. For *correctness*
> (precision, recall, false-merge rate, per-tier calibration), see the
> [`eval/ess_accuracy/`](eval/ess_accuracy/) suite and
> [`docs/benchmarks/runs-log.md`](../docs/benchmarks/runs-log.md).

### bench_memory_recall.py — End-to-End Patterns

Real-world workload simulations:

- **Frio patterns** — intake→store, active shard recall, match result write, full check cycle
- **Perseus patterns** — dual-scope write, URL dedup check, lineage chain traversal
- **Studio patterns** — hierarchy write+promote, context assembly from 4 levels
- **Encrypted recall** — store→recall roundtrip with AES-256
- **Entity resolution + shard linkage** — resolve→shard in one pipeline
- **Mixed workload** — 80% read / 20% write, scope query heavy

## Output Format

Each benchmark prints:

```
  benchmark_name:
    operations:  5,000
    total:       1.234s
    throughput:  4,050 ops/sec
    avg latency: 0.247ms
    p50 latency: 0.221ms
    p95 latency: 0.412ms
    p99 latency: 0.589ms
```

## Assertions

Some benchmarks include minimum throughput assertions (e.g., `>1000 ops/sec`). These are conservative targets for a modern machine. If your hardware is significantly slower, you can remove the assertions — the timing data is still collected.

## Adding Benchmarks

Use the shared fixtures from `conftest.py`:

```python
from conftest import BenchmarkResult, timed_op, make_shard

def test_my_benchmark(tmp_store):
    result = BenchmarkResult("my_operation")
    for i in range(1000):
        shard = make_shard(num_atoms=10, unique_id=i)
        with timed_op(result):
            tmp_store.put(shard)
    print(f"\n{result.report()}")
```
