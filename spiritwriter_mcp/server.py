#!/usr/bin/env python3
"""Spiritwriter MCP Server — shard store + trace over MCP.

Bare MCP server wrapping ShardStore methods with auto-tracing.
Every tool call emits a trace event automatically.

Usage (stdio, for CC integration):
    pip install "spiritwriter[mcp]"
    python3 -m spiritwriter_mcp.server --store /path/to/shards

Register with Claude Code:
    claude mcp add spiritwriter -- python3 -m spiritwriter_mcp.server --store /path/to/shards
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

try:
    from mcp.server.mcpserver import MCPServer          # mcp 2.x
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:
    try:
        from mcp.server.fastmcp import FastMCP as MCPServer  # mcp 1.x, same thing by its old name
        from mcp.server.fastmcp.exceptions import ToolError
    except ImportError as exc:
        raise ModuleNotFoundError(
            'The MCP server needs the mcp package, on Python 3.10 or newer: pip install "spiritwriter[mcp]"'
        ) from exc

from spiritwriter.fabric.shard import (
    AtomKind,
    DecayClass,
    MemoryShard,
    ShardAtom,
    _canonical_json,
    _sha256,
)
from spiritwriter.fabric.store import ShardStore
from spiritwriter.fabric.emitter import TraceEmitter


# === Globals (set in main) ===
store: ShardStore | None = None
emitter: TraceEmitter | None = None

# === Server ===
mcp = MCPServer("spiritwriter")


# === Auto-trace decorator ===

# mcp 2.x runs tools in threads, so two calls can land at once. One at a time
# keeps each call next to its result, and the trace's hash chain in one piece.
_one_at_a_time = threading.Lock()


def traced(fn):
    """Wrap an MCP tool handler with automatic trace events.

    The trace gets hashes of what went in and out, never the text: shards can
    hold secrets, and the trace file is not encrypted. A hash still lets someone
    with the file check a guess, so guard it if the values are easy to guess.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _one_at_a_time:
            return run(*args, **kwargs)

    def run(*args, **kwargs):
        tool_name = fn.__name__
        if emitter:
            emitter.emit("mcp_call",
                tool=tool_name,
                args_sha256=_digest(kwargs),
            )
        try:
            result = fn(*args, **kwargs)
            if emitter:
                emitter.emit("mcp_result",
                    tool=tool_name,
                    status="ok",
                    **_receipt(result),
                )
            return result
        except Exception as e:
            if emitter:
                emitter.emit("mcp_error",
                    tool=tool_name,
                    error_type=type(e).__name__,
                )
            if isinstance(e, (ValueError, KeyError, TypeError)):
                # A mistake in the arguments. mcp 2.x hides every other
                # message, and the caller needs this one to correct itself.
                raise ToolError(f"{type(e).__name__}: {e}") from e
            raise
    return wrapper


def _digest(value) -> str:
    return _sha256(_canonical_json(value))


def _receipt(result) -> dict:
    """What a result was, without what it said. Shard ids are hashes already."""
    out = {"result_sha256": _digest(result), "result_chars": len(str(result))}
    shard_id = result.get("shard_id") if isinstance(result, dict) else None
    # set_ref returns whatever it was given, so only copy a real id.
    if isinstance(shard_id, str) and re.fullmatch("[0-9a-f]{64}", shard_id):
        out["shard_id"] = shard_id
    return out


# === Shard Tools ===

@mcp.tool()
@traced
def get_shard(ref: str) -> dict:
    """Resolve a named ref or shard_id and return hydrated context.

    Args:
        ref: Named ref (e.g. 'project-csp') or full shard_id (sha256 hex).

    Returns:
        Dict with shard_id, scope, atom_count, token_estimate, and hydrated context.
    """
    # Try named ref first
    shard = store.resolve_ref(ref)
    if shard is None:
        # Try as raw shard_id
        shard = store.get(ref)
    if shard is None:
        return {"error": f"Shard not found: {ref}"}
    return {
        "shard_id": shard.shard_id,
        "scope": shard.scope,
        "atom_count": len(shard.atoms),
        "token_estimate": shard.token_estimate,
        "context": shard.hydrate_context(),
    }


@mcp.tool()
@traced
def put_shard(
    atoms_json: str,
    scope: str,
    origin: str = "mcp-client",
    decay_class: str = "stable",
    tags: str = "",
    session: str = "",
    trace_ref: str = "",
) -> dict:
    """Store a new shard.

    Args:
        atoms_json: JSON array of atom objects. Each atom needs at minimum
                    {"text": "..."}. Optional: kind, entity, key, value,
                    confidence, qualifiers (list of short strings) and
                    status ("denied" or "ended"). With entity, key and
                    value set, hydration prints those and not text, so
                    put any condition or negation in qualifiers or status.
        scope: Entitlement scope (e.g. 'project:csp', 'jobs:queued').
        origin: Agent/process that created this shard.
        decay_class: One of: permanent, stable, active, session, checkpoint.
        tags: Comma-separated tags (e.g. 'checkpoint,my-pipeline').
        session: run_id of the session that learned this. Part of the
                 shard_id, so two sessions keep two shards.
        trace_ref: 'chain:<run_id>#<event hash>' of the exact trace event.

    Returns:
        Dict with shard_id and atom_count.
    """
    raw_atoms = json.loads(atoms_json)
    atoms = [ShardAtom.from_dict(a) for a in raw_atoms]
    shard = MemoryShard(
        atoms=atoms,
        scope=scope,
        origin=origin,
        decay_class=DecayClass(decay_class),
        tags=[t.strip() for t in tags.split(",") if t.strip()],
        session=session or None,
        trace_ref=trace_ref or None,
    )
    ref = store.put(shard)
    return {
        "shard_id": ref.shard_id,
        "atom_count": len(atoms),
    }


@mcp.tool()
@traced
def set_ref(name: str, shard_id: str) -> dict:
    """Set a named reference pointing to a shard.

    Args:
        name: Ref name (e.g. 'project-csp', 'job:pipeline:checkpoint').
        shard_id: SHA-256 shard content address.

    Returns:
        Confirmation dict.
    """
    store.set_ref(name, shard_id)
    return {"ref": name, "shard_id": shard_id, "status": "set"}


@mcp.tool()
@traced
def delete_ref(name: str) -> dict:
    """Remove a named reference.

    Args:
        name: Ref name to delete.

    Returns:
        Dict with existed=true/false.
    """
    existed = store.delete_ref(name)
    return {"ref": name, "existed": existed}


@mcp.tool()
@traced
def list_refs(prefix: str = "") -> dict:
    """List all named refs, optionally filtered by prefix.

    Args:
        prefix: Only return refs starting with this string (e.g. 'job:').

    Returns:
        Dict with refs list and count.
    """
    refs = store.list_refs(prefix)
    return {"refs": refs, "count": len(refs)}


@mcp.tool()
@traced
def list_scopes() -> dict:
    """List all scopes that have shards.

    Returns:
        Dict with scopes list.
    """
    scopes = store.list_scopes()
    return {"scopes": scopes}


@mcp.tool()
@traced
def store_stats() -> dict:
    """Get summary statistics for the shard store.

    Returns:
        Dict with total_shards, total_atoms, scopes breakdown, decay class breakdown.
    """
    return store.stats()


# === Checkpoint Tools ===

@mcp.tool()
@traced
def write_checkpoint(
    pipeline: str,
    stage: str,
    refs_json: str = "{}",
    origin: str = "cc-worker",
) -> dict:
    """Write a checkpoint shard after completing a pipeline stage.

    Args:
        pipeline: Pipeline name (e.g. 'bias-pipeline', 'podcast').
        stage: Stage name (e.g. 'extract', 'generate').
        refs_json: JSON dict of additional key→shard_id references to store.
        origin: Agent that completed this stage.

    Returns:
        Dict with checkpoint shard_id.
    """
    extra_refs = json.loads(refs_json)
    atoms = [
        ShardAtom(
            text=f"Stage {stage} complete",
            kind=AtomKind.CHECKPOINT,
            entity=f"job:{pipeline}",
            key="stage",
            value=f"{stage}_complete",
        ),
    ]
    for k, v in extra_refs.items():
        atoms.append(ShardAtom(
            text=k,
            kind=AtomKind.CONTEXT,
            entity=f"job:{pipeline}",
            key=k,
            value=str(v),
        ))

    shard = MemoryShard(
        atoms=atoms,
        scope="jobs:in-progress",
        origin=origin,
        decay_class=DecayClass.CHECKPOINT,
        tags=["checkpoint", pipeline],
    )
    ref = store.put(shard)
    store.set_ref(f"job:{pipeline}:checkpoint", ref.shard_id)
    return {"shard_id": ref.shard_id, "stage": f"{stage}_complete"}


@mcp.tool()
@traced
def write_result(
    pipeline: str,
    outputs_json: str = "{}",
    origin: str = "cc-worker",
) -> dict:
    """Write final result shard for a completed pipeline. Cleans up checkpoint.

    Args:
        pipeline: Pipeline name.
        outputs_json: JSON dict of output key→value pairs to store.
        origin: Agent that completed the pipeline.

    Returns:
        Dict with result shard_id.
    """
    outputs = json.loads(outputs_json)
    atoms = [
        ShardAtom(
            text="complete",
            kind=AtomKind.DECISION,
            entity=f"job:{pipeline}",
            key="status",
            value="complete",
        ),
    ]
    for k, v in outputs.items():
        atoms.append(ShardAtom(
            text=k,
            kind=AtomKind.CONTEXT,
            entity=f"job:{pipeline}",
            key=k,
            value=str(v),
        ))

    shard = MemoryShard(
        atoms=atoms,
        scope="jobs:complete",
        origin=origin,
        decay_class=DecayClass.STABLE,
        tags=["result", pipeline],
    )
    ref = store.put(shard)
    store.set_ref(f"job:{pipeline}:result", ref.shard_id)
    store.delete_ref(f"job:{pipeline}:checkpoint")
    return {"shard_id": ref.shard_id, "status": "complete"}


@mcp.tool()
@traced
def get_resume_stage(pipeline: str) -> dict:
    """Check where a pipeline should resume from.

    Args:
        pipeline: Pipeline name.

    Returns:
        Dict with status ('not_started', 'in_progress', 'complete') and current stage.
    """
    # Check for result first
    result = store.resolve_ref(f"job:{pipeline}:result")
    if result is not None:
        return {"status": "complete", "result_shard_id": result.shard_id}

    # Check for checkpoint
    checkpoint = store.resolve_ref(f"job:{pipeline}:checkpoint")
    if checkpoint is not None:
        atom = checkpoint.get_atom("stage")
        if atom:
            completed = atom.value.replace("_complete", "")
            return {
                "status": "in_progress",
                "last_completed_stage": completed,
                "checkpoint_shard_id": checkpoint.shard_id,
            }

    return {"status": "not_started"}


# === Entry Point ===

def _ends_with_torn_line(path: Path) -> bool:
    """True when ``path`` exists and its last line has no newline."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                return False
            handle.seek(-1, os.SEEK_END)
            return handle.read(1) != b"\n"
    except FileNotFoundError:
        return False


def _trace_path_for_start(requested: Path) -> Path:
    """Keep a torn trace file and continue in a new file beside it.

    A concurrent emitter refuses to extend a torn chain. Leaving the broken
    file untouched keeps that evidence, and a new file lets the server start.
    A later start with the same ``--trace`` path reuses the new file while
    the original is still torn.
    """
    if not _ends_with_torn_line(requested):
        return requested
    candidate = requested.with_name(f"{requested.stem}-recovered{requested.suffix}")
    index = 2
    while candidate.exists() and _ends_with_torn_line(candidate):
        candidate = requested.with_name(f"{requested.stem}-recovered-{index}{requested.suffix}")
        index += 1
    print(
        f"{requested}: last line is incomplete (torn append); "
        f"leaving it unchanged and writing the trace to {candidate}",
        file=sys.stderr,
    )
    return candidate


def main():
    global store, emitter

    parser = argparse.ArgumentParser(description="Spiritwriter MCP Server")
    parser.add_argument(
        "--store",
        default=os.environ.get(
            "SHARD_STORE_PATH",
            str(Path.home() / ".openclaw" / "workspace" / "shards"),
        ),
        help="Path to shard store directory",
    )
    parser.add_argument(
        "--trace",
        default=os.environ.get("TRACE_PATH", None),
        help="Path to trace JSONL output (optional)",
    )
    args = parser.parse_args()

    store = ShardStore(args.store)

    if args.trace:
        import uuid
        run_id = str(uuid.uuid4())[:8]
        trace = _trace_path_for_start(Path(args.trace))
        emitter = TraceEmitter(
            run_id=run_id,
            agent_id="mcp-server",
            out_path=str(trace),
            concurrent=True,
        )
        emitter.emit("mcp_server_started",
            store_path=args.store,
            trace_path=str(trace),
        )

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
