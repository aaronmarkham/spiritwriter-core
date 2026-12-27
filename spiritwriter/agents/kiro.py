"""Record Kiro (IDE and CLI) hook events as a hash-chained trace.

Point Kiro's command hooks at the ``spiritwriter-kiro-hook`` command
(``spiritwriter-kiro-hook install`` writes the hook file for you) and
every session becomes one trace file (``<session_id>.jsonl``) in the
same frame schema as :mod:`spiritwriter.agents.claude_code`, so the
existing readers and verifiers work unchanged. Frames carry
``source: "kiro"`` so viewers can tell the two apart.

**The hook never gets in Kiro's way.**

- It always exits 0.
- It prints nothing to stdout. Kiro adds the stdout of a successful
  command hook to the agent's context for some triggers (Session Start
  at least), so stdout must stay empty.
- It prints nothing to stderr by default either: Kiro forwards stderr of
  a failing hook to the agent or the user. Failures go to a one-line log
  (``errors.log`` next to the traces' parent directory); set
  ``SPIRITWRITER_KIRO_DEBUG=1`` to also see them on stderr.
- A watchdog (:data:`WATCHDOG_SECONDS`) ends the process if recording
  stalls, for example on a lock held by a crashed writer.
- It never blocks a ``PreToolUse`` tool call: it has no decision output.

**Partly undocumented payloads.** The payload always has
``session_id``, ``hook_event_name`` and ``cwd``; the rest depends on the trigger (``prompt``,
``tool_name``/``tool_input``/``tool_response``, ``user_decision``, ``reason``, ``spec_name``/
``task_name``/``task_success``, ``file_path``). The shape of ``tool_response`` varies by tool.
Every field here is optional: unknown fields are ignored,
missing fields are omitted, an unknown trigger is recorded as
``hook_event``. To discover what Kiro really sends, turn on raw capture
(``SPIRITWRITER_KIRO_RAW=1`` or ``--raw``), which appends a redacted copy
of each payload to a local JSONL file.

**Session identity.** ``run_id`` is Kiro's ``session_id``. When a payload
has none, the fallback key is ``kiro-<sha256(cwd)[:12]>-<YYYYMMDD>``
(local date), so a workspace's events for one day still share a chain.
Events from one workspace on one day are therefore merged into one trace
when Kiro does not supply a session id.

**What is recorded, and what never is.** As in the Claude Code recorder,
tool inputs become ``args_sha256`` plus a short ``args_summary`` built
from an allowlist of low-risk fields and scrubbed of secret shapes.
Prompts are recorded as a hash and a length only. A tool's
``ok`` is derived from its response, but the response body is recorded only when you opt in
(``install --with-responses`` or ``SPIRITWRITER_KIRO_RESPONSES=1``), redacted and capped at
:data:`RESPONSE_MAX` characters.

**Call ids.** Kiro's payloads carry no tool call id, so the recorder mints a ``tool_use_id`` on each
``PreToolUse`` and gives it to the next ``PostToolUse`` of the same ``tool_name`` (first in, first
out, per session and agent), using a small state file beside the trace. Minted ids are marked
``tool_use_id_synthesized: true`` on both frames. The pairing assumes calls of one tool finish in
the order they started; a real id in the payload is used as is and skips the state.

**Lineage (unconfirmed for subagents).** Same naming as the Claude Code recorder. Kiro runs every
hook with ``KIRO_SESSION_ID`` set to the root conversation id. The trace's ``session_id`` (also
its ``run_id`` and file key) is that root, else the payload ``session_id``. When the payload
``session_id`` differs from the root, ``agent_id`` is the payload ``session_id`` (a child
conversation); otherwise ``agent_id`` is ``main``. No other field carries the root. A live run
did not show a subagent with a distinct ``session_id``, so this is unconfirmed.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import sys
import tempfile
import threading
import time
from typing import Any

from spiritwriter.agents.claude_code import (
    MAIN_AGENT,
    SUMMARY_MAX,
    _SECRET_PATTERNS,
    _bash_program,
    _digest,
    _project,
    _text_receipt,
    _url_summary,
    artifact_receipt,
    ref_argv,
    run_ref,
    scrub,
    session_ref,
)
from spiritwriter.fabric._filelock import exclusive
from spiritwriter.fabric.emitter import TraceEmitter

SOURCE = "kiro"
DEFAULT_TRACE_DIR = os.path.join("~", ".spiritwriter", "kiro", "traces")
TRACE_DIR_ENV = "SPIRITWRITER_KIRO_TRACE_DIR"
RAW_ENV = "SPIRITWRITER_KIRO_RAW"
RAW_FILE_ENV = "SPIRITWRITER_KIRO_RAW_FILE"
RAW_PROMPTS_ENV = "SPIRITWRITER_KIRO_RAW_PROMPTS"
DEBUG_ENV = "SPIRITWRITER_KIRO_DEBUG"
DEFAULT_RAW_FILE = os.path.join("~", ".spiritwriter", "kiro", "raw-capture.jsonl")
HOOK_FILE_NAME = "spiritwriter.json"
HOOK_NAME_PREFIX = "spiritwriter-"
WINDOWS = os.name == "nt"
HOOK_COMMAND_GUARD = " >/dev/null 2>&1 || true"
HOOK_TIMEOUT_SECONDS = 10     # Kiro-side timeout written into the hook file (Kiro's default is 60)
WATCHDOG_SECONDS = 5          # self-imposed; shorter than the Kiro-side timeout
STDIN_MAX_BYTES = 8 * 1024 * 1024
STDIN_DEADLINE_SECONDS = 2.0  # a host that never closes stdin must not stall the agent
RAW_STRING_MAX = 4000
RESPONSE_MAX = 2000           # cap on the stored (redacted) tool_response
RESPONSES_ENV = "SPIRITWRITER_KIRO_RESPONSES"  # opt in to recording the tool_response body
PENDING_TTL_SECONDS = 15 * 60  # an unpaired PreToolUse older than this is forgotten
PENDING_MAX = 200             # bound on the pending-call state file
KIRO_SESSION_ENV = "KIRO_SESSION_ID"  # Kiro sets this to the root conversation id
MCP_ID_MAX = 64               # Kiro caps tool ids at 64 characters
ERROR_LOG_MAX_BYTES = 256 * 1024

# Kiro trigger -> the Claude-style hook name the trace format uses. Keys are normalized with
# :func:`_norm_trigger` (lowercase, letters and digits only), so "Prompt Submit", "promptSubmit",
# "UserPromptSubmit" and "userpromptsubmit" are one key. Legacy CLI 2.x spellings are included.
_TRIGGER_ALIASES: dict[str, str] = {
    "sessionstart": "SessionStart",
    "agentspawn": "SessionStart",
    "userpromptsubmit": "UserPromptSubmit",
    "promptsubmit": "UserPromptSubmit",
    "pretooluse": "PreToolUse",
    "posttooluse": "PostToolUse",
    "stop": "Stop",
    "agentstop": "Stop",
    "sessionend": "SessionEnd",
    "pretaskexec": "PreTaskExec",
    "posttaskexec": "PostTaskExec",
    "postfilecreate": "PostFileCreate",
    "postfilesave": "PostFileSave",
    "postfiledelete": "PostFileDelete",
    "manual": "Manual",
}

# Triggers the installer registers, in Kiro's PascalCase spelling.
INSTALL_TRIGGERS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "SessionEnd")
# Triggers that are mapped to typed events but not installed by default; pass them to
# ``install --triggers``.
EXTRA_TRIGGERS = ("PreTaskExec", "PostTaskExec", "PostFileCreate", "PostFileSave", "PostFileDelete", "Manual")
_FILE_EVENTS = {"PostFileCreate": "file_created", "PostFileSave": "file_saved", "PostFileDelete": "file_deleted"}
_TOOL_TRIGGERS = frozenset({"PreToolUse", "PostToolUse"})

# Kiro built-in tool ids that the word hints cannot classify. ``spawn`` marks a subagent launch or
# its response (viewers use the same kind for the Claude Code recorder's Agent/Task tools).
# ``report_progress`` is deliberately not listed: it stays ``other``.
_EXACT_KINDS = {"invoke_sub_agent": "spawn", "subagent_response": "spawn"}
_BUILTIN_CATEGORIES = frozenset({"read", "write", "shell", "web", "spec"})
# Whole-word hints over the tokens of the tool id (split on case changes, digits and
# punctuation); first match wins. Built-in tool ids are not documented, so these cover the names
# seen in Kiro IDE and CLI (fsWrite, strReplace, executeBash, fs_read, grepSearch, webFetch,
# remote_web_search ...). Whole words, not substrings, so "codegen" or "credit" stay "other".
_KIND_HINTS: tuple[tuple[str, frozenset], ...] = (
    ("shell", frozenset({"bash", "shell", "execute", "exec", "terminal", "command"})),
    ("web", frozenset({"web", "http", "https", "fetch", "browse", "url"})),
    ("write", frozenset({"write", "replace", "edit", "delete", "create", "append", "rename", "patch", "remove", "move"})),
    ("read", frozenset({"read", "grep", "glob", "list", "find", "search", "view", "open", "ls", "code"})),
)
_PATH_KEYS = ("path", "file_path", "filePath", "filepath", "file", "target_file", "targetFile", "notebook_path")
_NESTED_KEYS = ("operations", "paths", "files", "edits", "ops")
_CONTENT_KEYS = ("content", "text", "fileText", "file_text", "new_str", "newStr", "new_string", "newString", "body")
_OLD_KEYS = ("old_str", "oldStr", "old_string", "oldString")
_SENSITIVE_KEY = re.compile(r"(pass(word|wd)?|secret|token|api[_-]?key|authorization|credential|private[_-]?key|cookie)", re.I)


# === Trigger and tool normalization ======================================


def _norm_trigger(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def scrub_name(name: str) -> str:
    """:func:`scrub` for identifiers. The secret patterns need a word boundary, and ``_`` is a word
    character, so ``mcp_<key>_tool`` would slip through; scrub each delimiter-separated piece."""
    return "".join(p if re.fullmatch(r"[_/@:\s]", p) else scrub(p) for p in re.split(r"([_/@:\s])", name))


def normalize_trigger(name: Any) -> str:
    """Kiro trigger/hook name -> Claude-style hook name. Unknown names pass through (scrubbed)."""
    if not isinstance(name, str) or not name.strip():
        return "unknown"
    return _TRIGGER_ALIASES.get(_norm_trigger(name), scrub_name(name))


def normalize_mcp_server(name: str) -> str:
    """A configured MCP server name as Kiro writes it into tool ids: whitespace and ``-`` become
    ``_``, anything outside ``[a-zA-Z0-9_]`` is dropped, then lowercase."""
    return re.sub(r"[^a-zA-Z0-9_]", "", re.sub(r"[\s-]", "_", name)).lower()


_MCP_CONFIG_CACHE: dict[str, tuple[Any, frozenset]] = {}


def _mcp_config_servers(path: str) -> frozenset:
    """Normalized server names in one ``mcp.json`` (cached by mtime and size). Fails soft: a
    missing, unreadable or malformed file gives an empty set."""
    try:
        st = os.stat(path)
    except OSError:
        return frozenset()
    stamp = (st.st_mtime_ns, st.st_size)
    cached = _MCP_CONFIG_CACHE.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    names: frozenset = frozenset()
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        servers = doc.get("mcpServers") if isinstance(doc, dict) else None
        if isinstance(servers, dict):
            names = frozenset(n for n in (normalize_mcp_server(str(k)) for k in servers) if n)
    except (OSError, ValueError):
        pass
    _MCP_CONFIG_CACHE[path] = (stamp, names)
    return names


def configured_mcp_servers(cwd: Any = None) -> frozenset:
    """Normalized MCP server names from ``<cwd>/.kiro/settings/mcp.json`` and
    ``~/.kiro/settings/mcp.json``. Never raises."""
    paths = []
    if isinstance(cwd, str) and cwd:
        paths.append(os.path.join(cwd, ".kiro", "settings", "mcp.json"))
    try:
        paths.append(os.path.join(os.path.expanduser("~"), ".kiro", "settings", "mcp.json"))
    except Exception:  # noqa: BLE001 - no home directory
        pass
    names: frozenset = frozenset()
    for p in paths:
        try:
            names |= _mcp_config_servers(p)
        except Exception:  # noqa: BLE001 - fail soft
            continue
    return names


def split_mcp_id(tool_id: str, servers: Any) -> tuple[str, str, bool] | None:
    """Split a Kiro ``mcp_<server>_<tool>`` id using the configured (normalized) server names.

    Kiro builds the id as ``mcp_`` + lowercase(``<server>_<tool>`` with whitespace and ``-``
    turned into ``_`` and other characters dropped), capped at 64 characters, with ``_1``, ``_2``
    ... appended on a collision. That is not reversible without the server list, so the longest
    configured server that prefixes the id wins. Returns ``(server, tool, exact)``, or None when
    no configured server matches. The server prefix is trustworthy even then, but the tool part is
    not when the id looks truncated (64 or more characters) or carries a collision suffix
    (``_<digits>`` at the end, which may be part of a real tool name such as ``get_page_2``);
    ``exact`` is False in those two cases.
    """
    rest = tool_id[len("mcp_"):]
    for server in sorted(servers or (), key=len, reverse=True):
        if rest.startswith(server + "_") and len(rest) > len(server) + 1:
            exact = not (len(tool_id) >= MCP_ID_MAX or re.search(r"_\d+$", tool_id))
            return server, rest[len(server) + 1:], exact
    return None


def classify_tool(tool_name: Any, payload: dict[str, Any] | None = None, mcp_servers: Any = None) -> dict[str, Any]:
    """Tool id -> ``{tool_kind, ...}``.

    ``tool_kind`` is one of ``read``, ``write``, ``shell``, ``web``, ``spec``, ``spawn``, ``mcp`` or ``other``.
    A Kiro ``mcp_<server>_<tool>`` id always yields ``mcp_id`` (the raw id). ``mcp_server`` and
    ``mcp_tool`` are set only when ``mcp_servers`` (normalized configured server names, see
    :func:`configured_mcp_servers`) contains a prefix of the id; see :func:`split_mcp_id`. When the id is 64 or more characters or ends
    in ``_<digits>`` the split is still made but ``mcp_tool_exact`` is False (the field is omitted
    when the tool part is trustworthy). The
    delimited ``mcp__server__tool`` and ``@server/tool`` spellings are unambiguous and are split
    directly. A Power is marked ``power: true`` only when the payload says so (``power``,
    ``power_name``, ``powerName`` or ``tool_source``); the id format does not show it.
    """
    out: dict[str, Any] = {}
    name = tool_name if isinstance(tool_name, str) else ""
    server = tool = None
    kiro_id = False
    if name.startswith("mcp__") and name.count("__") >= 2:
        _, server, tool = name.split("__", 2)
    elif name.startswith("mcp_") and "_" in name[4:]:
        kiro_id = True
    elif name.startswith("@") and "/" in name:
        server, tool = name[1:].split("/", 1)
    if kiro_id:
        out.update(tool_kind="mcp", mcp_id=scrub_name(name))
        split = split_mcp_id(name, mcp_servers)
        if split:
            out.update(mcp_server=scrub_name(split[0]), mcp_tool=scrub_name(split[1]))
            if not split[2]:
                out["mcp_tool_exact"] = False  # truncated id or collision suffix: the tool part may be off
    elif server and tool:
        out.update(tool_kind="mcp", mcp_id=scrub_name(name), mcp_server=scrub_name(server), mcp_tool=scrub_name(tool))
    else:
        words = {w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", name)}
        kind = "other"
        if name in _EXACT_KINDS:
            kind = _EXACT_KINDS[name]
        elif name.lower() in _BUILTIN_CATEGORIES:
            kind = name.lower()
        else:
            for k, hints in _KIND_HINTS:
                if words & hints:
                    kind = k
                    break
        out["tool_kind"] = kind
    p = payload or {}
    power = next((p[k] for k in ("power", "power_name", "powerName") if p.get(k)), None)
    if power or str(p.get("tool_source", "")).lower() in ("power", "powers"):
        out["power"] = True
        if isinstance(power, str):
            out["power_name"] = scrub(power)
    return out


def _first_path(ti: dict[str, Any]) -> str:
    for k in _PATH_KEYS:
        if isinstance(ti.get(k), str) and ti[k]:
            return ti[k]
    for k in _NESTED_KEYS:
        seq = ti.get(k)
        if isinstance(seq, list):
            for item in seq:
                if isinstance(item, str) and item:
                    return item
                if isinstance(item, dict):
                    found = _first_path(item)
                    if found:
                        return found
    return ""


def summarize_tool_input(tool_name: Any, tool_input: Any) -> str:
    """Short, low-risk description of a tool call from allowlisted fields.

    Shell: the program name. Read/write: the file path. Web: host and path without the query, or
    the search query. MCP and unknown tools: argument names only, never values.
    """
    ti = tool_input if isinstance(tool_input, dict) else {}
    kind = classify_tool(tool_name)["tool_kind"]
    if kind == "shell":
        desc = ti.get("description")
        return scrub(str(desc) if desc else _bash_program(str(ti.get("command", ""))))
    if kind in ("read", "write"):
        path = _first_path(ti)
        if path:
            return scrub(path, keep="tail")
        if ti.get("pattern") or ti.get("query"):
            return scrub(str(ti.get("pattern") or ti.get("query")))
    if kind == "web":
        if ti.get("url"):
            try:
                return scrub(_url_summary(str(ti["url"])))
            except ValueError:  # e.g. an out-of-range port
                return "(unparseable url)"
        if ti.get("query"):
            return scrub(str(ti["query"]))
    return scrub("(" + ", ".join(sorted(map(str, ti))) + ")")


def _count_lines(text: str) -> int:
    return len(text.splitlines()) if text else 0


def change_stats(tool_input: Any) -> dict[str, int]:
    """Size of a write from the tool input alone (counted, then discarded). Empty if no content."""
    ti = tool_input if isinstance(tool_input, dict) else {}
    new = next((ti[k] for k in _CONTENT_KEYS if isinstance(ti.get(k), str)), None)
    if new is None:
        return {}
    old = next((ti[k] for k in _OLD_KEYS if isinstance(ti.get(k), str)), "")
    return {
        "lines_added": _count_lines(new),
        "lines_removed": _count_lines(old),
        "bytes_written": len(new.encode("utf-8")),
    }


def _result_of(payload: dict[str, Any]) -> Any:
    for k in ("tool_response", "tool_result", "tool_output", "result", "response", "output"):
        if payload.get(k) is not None:
            return payload[k]
    return None


def _tool_ok(payload: dict[str, Any]) -> bool | None:
    """True/False when the payload says; None when it carries no result fields (undocumented)."""
    if payload.get("success") is False:
        return False
    result = _result_of(payload)
    if result is None:
        return None if payload.get("success") is None else True
    if isinstance(result, dict):
        if result.get("success") is False:
            return False
        if any(result.get(k) for k in ("is_error", "isError", "error", "interrupted")):
            return False
        for k in ("exit_code", "exitCode", "returncode", "return_code"):
            code = result.get(k)
            if isinstance(code, int) and not isinstance(code, bool):
                return code == 0
        status = result.get("status")
        if isinstance(status, str):
            if status.lower() in ("error", "failed", "failure", "fail", "timeout", "cancelled", "canceled"):
                return False
            if status.lower() in ("success", "succeeded", "ok", "completed"):
                return True
        return True
    return True


def responses_enabled(flag: bool = False, env: Any = None) -> bool:
    """Whether to record the ``tool_response`` body: the ``--responses`` flag or the env opt-in."""
    env = os.environ if env is None else env
    return bool(flag) or str(env.get(RESPONSES_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


def bounded_response(value: Any) -> Any:
    """A ``tool_response`` fit for a trace frame: secret shapes redacted, secret-named keys
    blanked, and at most :data:`RESPONSE_MAX` characters (longer values become a truncated text
    excerpt of their JSON form)."""
    red = redact_value(value)
    if isinstance(red, str):
        text = red
        return text if len(text) <= RESPONSE_MAX else text[:RESPONSE_MAX] + f"...<TRUNCATED:{len(text)} chars>"
    try:
        dumped = json.dumps(red, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return "<UNSERIALIZABLE>"
    if len(dumped) <= RESPONSE_MAX:
        return red
    return dumped[:RESPONSE_MAX] + f"...<TRUNCATED:{len(dumped)} chars>"


def _prompt_text(payload: dict[str, Any], env: Any = None) -> str | None:
    """The submitted prompt. Kiro's hook payload carries it as ``prompt`` (also accepted:
    ``user_prompt``); the ``USER_PROMPT`` environment variable is only set on Kiro's legacy hook
    path, so it is the fallback."""
    env = os.environ if env is None else env
    for v in (payload.get("prompt"), payload.get("user_prompt"), env.get("USER_PROMPT")):
        if isinstance(v, str):
            return v
    return None


# === Session identity =====================================================


def session_key(payload: dict[str, Any], today: _dt.date | None = None) -> str:
    """Kiro's ``session_id``, or ``kiro-<sha256(cwd)[:12]>-<YYYYMMDD>`` when it has none."""
    sid = payload.get("session_id")
    if isinstance(sid, (str, int)) and str(sid).strip():
        return str(sid)
    cwd = str(payload.get("cwd") or "")
    day = (today or _dt.date.today()).strftime("%Y%m%d")
    return f"kiro-{hashlib.sha256(cwd.encode('utf-8')).hexdigest()[:12]}-{day}"


def kiro_root_session(env: Any = None) -> str:
    """The root conversation id Kiro puts in ``KIRO_SESSION_ID``, or "" if unset."""
    env = os.environ if env is None else env
    v = env.get(KIRO_SESSION_ENV)
    return v.strip() if isinstance(v, str) and v.strip() else ""


def lineage(payload: dict[str, Any], env: Any = None) -> tuple[str, str]:
    """``(session_id, agent_id)`` for one hook call, named as in the Claude Code recorder.

    ``session_id`` (the trace key and ``run_id``) is the root conversation id from
    ``KIRO_SESSION_ID`` when set, else the payload ``session_id`` (:func:`session_key`).
    ``agent_id`` is the payload ``session_id`` when it differs from the root, so a child
    conversation nests under its root, and ``main`` otherwise. Unconfirmed for subagents: it assumes Kiro gives a subagent's hooks a ``session_id``
    different from the root id, which needs a raw capture of a real subagent call to confirm.
    """
    root = kiro_root_session(env)
    own = payload.get("session_id")
    own = str(own) if isinstance(own, (str, int)) and not isinstance(own, bool) and str(own).strip() else ""
    if root and own and own != root:
        return root, _id_str(own) or MAIN_AGENT
    if root and not own:
        return root, MAIN_AGENT
    return session_key(payload), MAIN_AGENT


# === Mapping ==============================================================


def _id_str(value: Any) -> str:
    """An identifier from a payload: a scrubbed string, or "" for anything that is not str/int."""
    if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
        return ""
    return scrub_name(str(value))


def hook_to_event(payload: dict[str, Any], event: str | None = None, env: Any = None,
                  responses: bool = False) -> tuple[str, dict[str, Any]]:
    """Map one Kiro hook payload to ``(event_type, fields)`` for :meth:`TraceEmitter.emit`.

    ``event`` is the trigger name the hook command was registered with (``--event``); it is used
    when the payload has no ``hook_event_name``. ``fields`` always has ``hook_event`` (the
    Claude-style name), ``kiro_trigger`` (what Kiro called it), ``source`` and ``agent_id``.
    Absent fields are left out, never written as null.
    """
    raw_name = payload.get("hook_event_name") or event
    hook = normalize_trigger(raw_name)
    _, lineage_agent = lineage(payload, env)
    fields: dict[str, Any] = {
        "source": SOURCE,
        "hook_event": hook,
        "agent_id": _id_str(payload.get("agent_id")) or lineage_agent,
    }
    if isinstance(raw_name, str) and raw_name:
        fields["kiro_trigger"] = scrub_name(raw_name)
    if _id_str(payload.get("agent_type")):
        fields["agent_type"] = _id_str(payload["agent_type"])
    dur = payload.get("duration_ms")
    if isinstance(dur, (int, float)) and not isinstance(dur, bool):
        fields["duration_ms"] = dur
    for key in ("tool_use_id", "toolUseId", "tool_call_id"):
        if _id_str(payload.get(key)):
            fields["tool_use_id"] = _id_str(payload[key])
            break
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if isinstance(tool, str) and tool:
        fields["tool_name"] = scrub_name(tool)
        servers = configured_mcp_servers(payload.get("cwd")) if tool.startswith("mcp_") else None
        fields.update(classify_tool(tool, payload, servers))

    if hook == "PreToolUse":
        if tool_input is not None:
            fields["args_sha256"] = _digest(tool_input)
        fields["args_summary"] = summarize_tool_input(tool, tool_input)
        if fields.get("tool_kind") == "write":
            fields.update(change_stats(tool_input))
        return "tool_call", fields
    if hook == "PostToolUse":
        ok = _tool_ok(payload)
        if ok is None:
            fields["ok_unknown"] = True  # the response shape did not say whether the tool worked
        else:
            fields["ok"] = ok
        response = _result_of(payload)
        if response is not None and responses_enabled(responses, env):
            fields["tool_response"] = bounded_response(response)
        if tool_input is not None:
            fields["args_sha256"] = _digest(tool_input)  # lets readers pair a result with its call
        return "tool_result", fields
    if hook == "UserPromptSubmit":
        prompt = _prompt_text(payload, env)
        if prompt is None:
            fields["prompt_present"] = False
        else:
            fields["prompt_present"] = True
            fields.update(_text_receipt("prompt", prompt))
        fields.update(_project(payload))
        return "prompt_submitted", fields
    if hook == "SessionStart":
        fields.update(_project(payload))
        return "session_started", fields
    if hook == "SessionEnd":
        if isinstance(payload.get("reason"), str):
            fields["reason"] = scrub(payload["reason"])
        return "session_ended", fields
    if hook == "Stop":
        decision = payload.get("user_decision")
        if isinstance(decision, bool):
            fields["user_decision"] = decision
        elif isinstance(decision, str):
            fields["user_decision"] = scrub(decision)
        return "turn_completed", fields
    if hook in ("PreTaskExec", "PostTaskExec"):
        fields["tool_kind"] = "spec"
        for key in ("spec_name", "task_name"):
            if isinstance(payload.get(key), str) and payload[key]:
                fields[key] = scrub(payload[key])
        if isinstance(payload.get("task_success"), bool):
            fields["task_success"] = payload["task_success"]
        return ("spec_task_started" if hook == "PreTaskExec" else "spec_task_completed"), fields
    if hook in _FILE_EVENTS:
        if isinstance(payload.get("file_path"), str) and payload["file_path"]:
            fields["file_path"] = scrub(payload["file_path"], keep="tail")
        return _FILE_EVENTS[hook], fields
    if hook == "Manual":
        fields.update(_project(payload))
        return "manual_trigger", fields
    return "hook_event", fields


# === Recording ============================================================


def _base_dir(trace_dir: str | None) -> str:
    return os.path.expanduser(trace_dir or os.environ.get(TRACE_DIR_ENV) or DEFAULT_TRACE_DIR)


def trace_path(session_id: str, trace_dir: str | None = None) -> str:
    """Where a session's trace lives. ``session_id`` is reduced to a safe filename."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id).lstrip(".")
    if safe != session_id or len(safe) > 150:
        # Sanitized or truncated: add a hash so distinct ids never share a file (and a chain).
        safe = (safe[:150] or "unknown") + "-" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:8]
    return os.path.join(_base_dir(trace_dir), safe + ".jsonl")


def record(
    payload: dict[str, Any],
    trace_dir: str | None = None,
    signer: Any | None = None,
    event: str | None = None,
    env: Any = None,
    responses: bool = False,
) -> dict[str, Any]:
    """Append one hook payload to its session's trace. Returns the emitted event.

    Tool events without a real ``tool_use_id`` get a minted one (see :func:`assign_tool_use_id`);
    the pending-call state is updated under a per-session lock held across the trace write."""
    session_id, _ = lineage(payload, env)
    path = trace_path(session_id, trace_dir)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if not os.path.exists(path):
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
    event_type, fields = hook_to_event(payload, event, env, responses)
    if event_type == "tool_result" and fields.get("ok") and fields.get("tool_kind") == "write":
        path_arg = _first_path(payload["tool_input"]) if isinstance(payload.get("tool_input"), dict) else ""
        if path_arg:
            fields.update(artifact_receipt({"cwd": payload.get("cwd"), "tool_input": {"file_path": path_arg}}))
    agent_id = fields.pop("agent_id")
    emitter = TraceEmitter(session_id, agent_id, path, signer=signer, concurrent=True)
    if event_type in ("tool_call", "tool_result") and "tool_use_id" not in fields:
        with _state_lock(path):
            try:
                assign_tool_use_id(path, event_type, agent_id, fields)
            except (OSError, ValueError):  # unreadable state: still emit, with a fresh id
                fields.update(tool_use_id=secrets.token_hex(8), tool_use_id_synthesized=True)
            return emitter.emit(event_type, **fields)
    return emitter.emit(event_type, **fields)


def current_trace_ref(session_id: str | None = None, trace_dir: str | None = None) -> str | None:
    """The ref of the latest recorded event in a session, for a shard's ``trace_ref``.

    ``session_id`` defaults to ``KIRO_SESSION_ID``, the root conversation id. A child
    conversation's id resolves to the root session that recorded it. Returns None when
    there is no id or nothing was recorded for it.
    """
    session_id = session_id or kiro_root_session()
    if not session_id:
        return None
    return session_ref(session_id, trace_path(session_id, trace_dir))


# === Synthesized tool call ids ============================================


def _now() -> float:
    return time.time()


def _pending_path(trace_file: str) -> str:
    return (trace_file[:-len(".jsonl")] if trace_file.endswith(".jsonl") else trace_file) + ".pending.json"


@contextlib.contextmanager
def _state_lock(trace_file: str):
    """Exclusive lock for one session's pending-call state, held across the state update and the
    trace write so concurrent hooks pair and append in one order. Always taken before the
    emitter's own trace-file lock."""
    fd = os.open(_pending_path(trace_file) + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        with exclusive(fd):
            yield
    finally:
        os.close(fd)


def _load_pending(path: str, now: float) -> dict[str, list[dict[str, Any]]]:
    """Pending ``PreToolUse`` ids per agent, oldest first, minus entries past the TTL. A missing or
    corrupt file is an empty state."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    if isinstance(raw, dict):
        for agent, items in raw.items():
            if not isinstance(items, list):
                continue
            keep = [i for i in items if isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("tool"), str)
                    and isinstance(i.get("ts"), (int, float)) and now - i["ts"] <= PENDING_TTL_SECONDS]
            if keep:
                out[str(agent)] = keep
    return out


def _save_pending(path: str, state: dict[str, list[dict[str, Any]]]) -> None:
    total = sum(len(v) for v in state.values())
    while total > PENDING_MAX:  # drop the oldest entry overall
        agent = min(state, key=lambda a: state[a][0]["ts"])
        state[agent].pop(0)
        if not state[agent]:
            del state[agent]
        total -= 1
    if not state:
        with contextlib.suppress(OSError):
            os.unlink(path)
        return
    fd, tmp = tempfile.mkstemp(prefix=".pending-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def assign_tool_use_id(trace_file: str, event_type: str, agent_id: str, fields: dict[str, Any],
                       now: float | None = None) -> None:
    """Give a tool frame a ``tool_use_id`` (mutates ``fields``). Call under :func:`_state_lock`.

    ``tool_call``: mint an id and queue it for this agent and ``tool_name``. ``tool_result``: pop
    the oldest queued id for the same agent and ``tool_name``; if none is queued (an orphaned
    result, or the call was purged), mint a fresh one. Ids are always marked
    ``tool_use_id_synthesized``. Assumes calls of one tool finish in the order they started.
    """
    now = _now() if now is None else now
    path = _pending_path(trace_file)
    state = _load_pending(path, now)
    tool = str(fields.get("tool_name") or "")
    queue = state.setdefault(agent_id, [])
    if event_type == "tool_call":
        tid = secrets.token_hex(8)
        queue.append({"tool": tool, "id": tid, "ts": now})
    else:
        idx = next((i for i, item in enumerate(queue) if item["tool"] == tool), None)
        tid = queue.pop(idx)["id"] if idx is not None else secrets.token_hex(8)
    if not queue:
        del state[agent_id]
    fields.update(tool_use_id=tid, tool_use_id_synthesized=True)
    _save_pending(path, state)


# === Raw capture ==========================================================


def redact_text(text: str) -> str:
    """Replace secret-shaped substrings with ``<REDACTED:class fp:...>``. No truncation."""
    for cls, pat in _SECRET_PATTERNS:
        text = pat.sub(lambda m, _c=cls: f"<REDACTED:{_c} fp:{hashlib.sha256(m.group(0).encode()).hexdigest()[:12]}>", text)
    return text


_PROMPT_KEY = re.compile(r"^(user[_-]?)?prompt$", re.I)


def redact_value(value: Any, depth: int = 0, prompts: bool = True) -> Any:
    """Deep copy of a JSON value with secret shapes redacted, secret-named keys blanked, strings capped.

    With ``prompts=False``, values under ``prompt`` / ``user_prompt`` keys are replaced by a length marker.
    """
    if depth > 20:
        return "<TRUNCATED:depth>"
    if isinstance(value, str):
        text = redact_text(value)
        return text if len(text) <= RAW_STRING_MAX else text[:RAW_STRING_MAX] + f"...<TRUNCATED:{len(text)} chars>"
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _SENSITIVE_KEY.search(str(k)) and not isinstance(v, (dict, list)):
                out[str(k)] = "<REDACTED:key>"
            elif not prompts and _PROMPT_KEY.match(str(k)) and isinstance(v, str):
                out[str(k)] = f"<OMITTED:prompt {len(v)} chars>"
            else:
                out[str(k)] = redact_value(v, depth + 1, prompts)
        return out
    if isinstance(value, list):
        return [redact_value(v, depth + 1, prompts) for v in value[:200]]
    return value


def raw_enabled(flag: bool = False, env: Any = None) -> bool:
    env = os.environ if env is None else env
    return flag or str(env.get(RAW_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


def raw_path(raw_file: str | None = None) -> str:
    return os.path.expanduser(raw_file or os.environ.get(RAW_FILE_ENV) or DEFAULT_RAW_FILE)


def capture_raw(
    stdin_text: str,
    event: str | None = None,
    raw_file: str | None = None,
    env: Any = None,
    argv: list[str] | None = None,
) -> dict[str, Any]:
    """Append one redacted raw record to the capture file (JSONL, 0600, written under a lock). Returns it.

    Holds: the redacted stdin JSON (or, if it did not parse, a redacted text excerpt), the trigger
    name, whether a prompt arrived (the payload ``prompt`` field, else the legacy ``USER_PROMPT``
    variable; ``prompt_source`` says which) and its length, and the names (never values) of
    ``KIRO*`` environment variables. Prompt text (``prompt`` / ``user_prompt`` payload fields and
    the ``USER_PROMPT`` variable) is included, redacted, only when ``SPIRITWRITER_KIRO_RAW_PROMPTS=1``.
    Tool inputs are captured (redacted and capped), so the file is private.
    """
    env = os.environ if env is None else env
    rec: dict[str, Any] = {
        "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "event_arg": event,
        "argv": [redact_text(a) for a in (argv or [])],
        "env_keys": sorted(k for k in env if k.upper().startswith("KIRO")),
        KIRO_SESSION_ENV: redact_value(env.get(KIRO_SESSION_ENV)),  # as received, for diagnosis
    }
    with_prompts = str(env.get(RAW_PROMPTS_ENV, "")).strip().lower() in ("1", "true", "yes", "on")
    payload_obj: Any = None
    try:
        payload = payload_obj = json.loads(stdin_text or "{}")
        rec["payload"] = redact_value(payload, prompts=with_prompts)
        if isinstance(payload, dict):
            rec["payload_keys"] = sorted(map(str, payload))
            rec["hook_event_name"] = redact_value(payload.get("hook_event_name"))
    except ValueError as exc:
        rec["parse_error"] = type(exc).__name__
        rec["stdin_excerpt"] = redact_value((stdin_text or "")[:2000])
    prompt, source = None, None
    if isinstance(payload_obj, dict):
        for key in ("prompt", "user_prompt"):
            if isinstance(payload_obj.get(key), str):
                prompt, source = payload_obj[key], "payload"
                break
    if prompt is None and isinstance(env.get("USER_PROMPT"), str):
        prompt, source = env["USER_PROMPT"], "env"
    rec["prompt_present"] = prompt is not None
    rec["prompt_source"] = source
    if prompt is not None:
        rec["prompt_chars"] = len(prompt)
        if with_prompts and source == "env":  # a payload prompt is already in rec["payload"]
            rec["prompt_redacted"] = redact_value(prompt)
    path = raw_path(raw_file)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        with exclusive(fd):
            os.write(fd, line)
    finally:
        os.close(fd)
    return rec


# === Hook entry point =====================================================


def _log_error(message: str, trace_dir: str | None = None) -> None:
    """Best-effort one-line error log in the trace directory in use (else the default Kiro
    directory); never raises, never touches stdout."""
    try:
        text = f"{_dt.datetime.now(_dt.timezone.utc).isoformat(timespec='seconds')} {redact_text(message)[:500]}\n".encode("utf-8")
        for d in (_base_dir(trace_dir), os.path.dirname(_base_dir(None))):
            try:
                os.makedirs(d, mode=0o700, exist_ok=True)
                path = os.path.join(d, "errors.log")
                if os.path.exists(path) and os.path.getsize(path) > ERROR_LOG_MAX_BYTES:
                    break
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    os.write(fd, text)
                finally:
                    os.close(fd)
                break
            except OSError:
                continue
    except BaseException:
        pass
    if os.environ.get(DEBUG_ENV):
        try:
            print(f"spiritwriter-kiro-hook: {message}", file=sys.stderr)
        except BaseException:
            pass


def _opt(args: list[str], name: str) -> str | None:
    if name in args:
        i = args.index(name)
        value = args[i + 1] if i + 1 < len(args) else None
        return None if value is None or value.startswith("--") else value
    return None


def _arm_watchdog(seconds: int) -> None:
    try:
        import signal

        def _expired(signum, frame):  # noqa: ARG001
            raise TimeoutError(f"watchdog expired after {seconds}s")

        signal.signal(signal.SIGALRM, _expired)
        signal.alarm(seconds)
    except (ImportError, AttributeError, ValueError):  # no SIGALRM (Windows) or not the main thread
        pass


def _read_stdin() -> str:
    """Read stdin to EOF, but give up after :data:`STDIN_DEADLINE_SECONDS` and use what arrived."""
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):  # not a real file (tests)
        data = sys.stdin.read(STDIN_MAX_BYTES + 1)
        if len(data) > STDIN_MAX_BYTES:
            raise ValueError("stdin payload too large")
        return data
    # A thread does the reading, because select() takes only sockets on Windows. It calls os.read,
    # not sys.stdin.read, so it holds no lock that the interpreter needs on the way out, and as a
    # daemon it is dropped if the pipe is never closed.
    chunks: list[bytes] = []
    failed: list[OSError] = []

    def pump() -> None:
        size = 0
        try:
            while size <= STDIN_MAX_BYTES and (chunk := os.read(fd, 1 << 16)):
                chunks.append(chunk)
                size += len(chunk)
        except OSError as exc:
            failed.append(exc)

    reader = threading.Thread(target=pump, daemon=True, name="spiritwriter-kiro-stdin")
    reader.start()
    reader.join(STDIN_DEADLINE_SECONDS)
    data = b"".join(list(chunks))
    if len(data) > STDIN_MAX_BYTES:
        raise ValueError("stdin payload too large")
    if failed and not data:
        raise failed[0]
    return data.decode("utf-8", errors="replace")


def run_hook(argv: list[str]) -> int:
    """Record the hook payload on stdin. Always returns 0 and writes nothing to stdout."""
    try:
        _run_hook(argv)
    except BaseException:  # e.g. the watchdog firing while an error is being handled
        pass
    finally:
        _disarm_watchdog()
    return 0


def _disarm_watchdog() -> None:
    try:
        import signal

        signal.alarm(0)
    except BaseException:
        pass


def _run_hook(argv: list[str]) -> None:
    event = _opt(argv, "--event")
    trace_dir = _opt(argv, "--dir")
    raw_file = _opt(argv, "--raw-file")
    _arm_watchdog(WATCHDOG_SECONDS)
    try:
        stdin_text = _read_stdin()
        # The watchdog bounds only the stdin read. Once the payload is in, nothing may interrupt a
        # write: a SIGALRM inside os.write could leave a torn final line and break the hash chain.
        _disarm_watchdog()
        if raw_enabled("--raw" in argv):
            try:
                capture_raw(stdin_text, event, raw_file, argv=argv)
            except Exception as exc:
                _log_error(f"raw capture failed: {type(exc).__name__}: {exc}", trace_dir)
        payload = json.loads(stdin_text or "{}")
        if not isinstance(payload, dict):
            raise ValueError("hook payload is not a JSON object")
        record(payload, trace_dir, event=event, responses="--responses" in argv)
    except BaseException as exc:  # never fail the hook (includes the watchdog's TimeoutError)
        _disarm_watchdog()
        _log_error(f"{type(exc).__name__}: {exc}", trace_dir)


# === Installer ============================================================


def hook_command(command: str | None = None, event: str | None = None, raw: bool = False,
                 responses: bool = False) -> str:
    """The shell command a hook runs. Uses an absolute path to the executable.

    The command is guarded with ``>/dev/null 2>&1 || true`` so the shell always exits 0 and prints
    nothing, even when Python cannot start or import this module (a removed interpreter, a
    half-uninstalled package). Kiro reads a ``Stop`` hook that exits 1 as "keep working" and hands
    the agent its stderr as the reason.
    """
    parts = command or default_executable()
    if event:
        parts += f" --event {event}"
    if raw:
        parts += " --raw"
    if responses:
        parts += " --responses"
    return parts + HOOK_COMMAND_GUARD


def default_executable() -> str:
    """Shell-ready command: the quoted absolute path to ``spiritwriter-kiro-hook``, else
    ``<python> -m spiritwriter.agents.kiro`` with an absolute interpreter path."""
    here = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "spiritwriter-kiro-hook")
    for cand in (here, shutil.which("spiritwriter-kiro-hook")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return shlex.quote(os.path.abspath(cand))
    return f"{shlex.quote(os.path.abspath(sys.executable))} -m spiritwriter.agents.kiro"


def build_hooks(command: str | None = None, raw: bool = False, triggers: tuple[str, ...] = INSTALL_TRIGGERS,
                timeout: int = HOOK_TIMEOUT_SECONDS, responses: bool = False) -> list[dict[str, Any]]:
    """One command hook per trigger. An empty matcher on tool triggers means all tools.

    The tool hooks are written disabled (``enabled: false``): the Kiro IDE shows a card for every
    tool call that fires one, so they are turned on only for a session you want traced, with
    ``spiritwriter-kiro-hook on``. The other hooks fire once per session or turn and stay enabled."""
    hooks = []
    for trig in triggers:
        hook: dict[str, Any] = {
            "name": HOOK_NAME_PREFIX + trig,
            "description": f"Managed by spiritwriter: record {trig} to a local hash-chained trace.",
            "trigger": trig,
        }
        if trig in _TOOL_TRIGGERS:
            hook["matcher"] = ""
        hook.update(action={"type": "command", "command": hook_command(command, trig, raw, responses)}, timeout=timeout,
                    enabled=trig not in _TOOL_TRIGGERS)
        hooks.append(hook)
    return hooks


def hook_file_path(workspace: str | None = None, global_: bool = False) -> str:
    if global_:
        return os.path.join(os.path.expanduser("~"), ".kiro", "hooks", HOOK_FILE_NAME)
    ws = os.path.abspath(os.path.expanduser(workspace or os.getcwd()))
    return os.path.join(ws, ".kiro", "hooks", HOOK_FILE_NAME)


def _is_ours(hook: Any) -> bool:
    return isinstance(hook, dict) and str(hook.get("name", "")).startswith(HOOK_NAME_PREFIX)


def plan_install(path: str, uninstall: bool = False, command: str | None = None, raw: bool = False,
                 triggers: tuple[str, ...] = INSTALL_TRIGGERS, responses: bool = False) -> tuple[str, str | None]:
    """Decide what to do for ``path``. Returns ``(action, new_text)``.

    ``action`` is ``create``, ``update``, ``unchanged``, ``remove`` or ``absent``; ``new_text`` is
    the file content to write (None for ``remove``/``absent``/``unchanged``). Only hooks named
    ``spiritwriter-*`` are touched; other hooks in the same file are preserved. Raises
    ``ValueError`` if the existing file is not a valid Kiro hook file, rather than overwrite it.
    """
    existing_text = None
    doc: dict[str, Any] = {"version": "v1", "hooks": []}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            existing_text = f.read()
        try:
            loaded = json.loads(existing_text)
        except ValueError as exc:
            raise ValueError(f"{path} is not valid JSON ({exc}); not touching it") from exc
        if not isinstance(loaded, dict) or not isinstance(loaded.get("hooks", []), list):
            raise ValueError(f"{path} is not a Kiro hook file (expected an object with a 'hooks' list); not touching it")
        doc = loaded
        doc.setdefault("version", "v1")
        doc.setdefault("hooks", [])
    others = [h for h in doc["hooks"] if not _is_ours(h)]
    if uninstall:
        if existing_text is None or len(others) == len(doc["hooks"]):
            return "absent", None
        if not others:
            return "remove", None
        doc["hooks"] = others
    else:
        # Keep the on/off state a user (or `on` / `off`) already set on a hook of ours.
        prev = {h["name"]: h["enabled"] for h in doc["hooks"] if _is_ours(h) and isinstance(h.get("enabled"), bool)}
        new = build_hooks(command, raw, triggers, responses=responses)
        for h in new:
            if h["name"] in prev:
                h["enabled"] = prev[h["name"]]
        doc["hooks"] = others + new
    new_text = json.dumps(doc, indent=2) + "\n"
    if existing_text is None:
        return "create", new_text
    return ("unchanged", None) if new_text == existing_text else ("update", new_text)


def _atomic_write(path: str, text: str) -> None:
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".spiritwriter-", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def run_install(argv: list[str], out: Any = None) -> int:
    """``spiritwriter-kiro-hook install [WORKSPACE] [--global] [--dry-run] [--uninstall] [--raw]
    [--command CMD] [--triggers A,B]``. Returns a process exit code (0 ok, 1 refused, 2 usage)."""
    import argparse

    out = out or sys.stdout
    ap = argparse.ArgumentParser(prog="spiritwriter-kiro-hook install", description="Install the spiritwriter hooks for Kiro.")
    ap.add_argument("workspace", nargs="?", help="workspace directory (default: the current directory)")
    ap.add_argument("--global", dest="global_", action="store_true", help="install to ~/.kiro/hooks (Kiro CLI V3)")
    ap.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    ap.add_argument("--uninstall", action="store_true", help="remove the spiritwriter hooks")
    ap.add_argument("--raw", action="store_true", help="register hooks with raw capture on")
    ap.add_argument("--with-responses", action="store_true",
                    help="also record the redacted tool_response body (default: only ok)")
    ap.add_argument("--command", help="hook command to register (default: absolute path of this executable)")
    ap.add_argument("--triggers", help=f"comma-separated triggers (default: {', '.join(INSTALL_TRIGGERS)}); "
                    f"also accepted, off by default: {', '.join(EXTRA_TRIGGERS)}")
    try:
        ns = ap.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0) if exc.code != 0 else 0
    if WINDOWS:
        print("error: install writes hooks for a POSIX shell (Linux or macOS), and Kiro on Windows has none. "
              "The recorder itself works there: register `spiritwriter-kiro-hook --event TRIGGER` by hand.",
              file=sys.stderr)
        return 1
    if ns.global_ and ns.workspace:
        print("error: give a workspace or --global, not both", file=sys.stderr)
        return 2
    triggers = INSTALL_TRIGGERS
    if ns.triggers:
        triggers = tuple(t.strip() for t in ns.triggers.split(",") if t.strip())
        bad = [t for t in triggers if t not in INSTALL_TRIGGERS + EXTRA_TRIGGERS]
        if bad or not triggers:
            print(f"error: unknown trigger(s) {bad}; choose from {', '.join(INSTALL_TRIGGERS + EXTRA_TRIGGERS)}", file=sys.stderr)
            return 2
    if ns.workspace and not os.path.isdir(os.path.expanduser(ns.workspace)):
        print(f"error: workspace {ns.workspace!r} is not a directory", file=sys.stderr)
        return 2
    path = hook_file_path(ns.workspace, ns.global_)
    try:
        action, text = plan_install(path, ns.uninstall, ns.command, ns.raw, triggers, ns.with_responses)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    verb = {"create": "would create", "update": "would update", "unchanged": "already up to date",
            "remove": "would remove", "absent": "nothing to remove"}[action]
    if not ns.dry_run:
        try:
            if text is not None:
                _atomic_write(path, text)
            elif action == "remove":
                os.unlink(path)
        except OSError as exc:
            print(f"error: cannot write {path}: {exc}", file=sys.stderr)
            return 1
        verb = {"create": "created", "update": "updated", "unchanged": "already up to date",
                "remove": "removed", "absent": "nothing to remove"}[action]
    print(f"{verb}: {path}", file=out)
    if ns.dry_run and text is not None:
        print(text, file=out, end="")
    return 0


def plan_toggle(path: str, state: str) -> tuple[str, str | None]:
    """Decide what ``on`` / ``off`` does to the tool hooks in ``path``. Returns ``(action, new_text)``
    with action ``changed`` or ``unchanged``. Only hooks of ours for the tool triggers are touched.
    Raises ``ValueError`` if the file is missing, unparseable, or has no tool hooks of ours."""
    if not os.path.exists(path):
        raise ValueError(f"{path} does not exist; run `spiritwriter-kiro-hook install` first")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON ({exc}); not touching it") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("hooks"), list):
        raise ValueError(f"{path} is not a Kiro hook file (expected an object with a 'hooks' list); not touching it")
    tool_hooks = [h for h in doc["hooks"] if _is_ours(h) and h.get("trigger") in _TOOL_TRIGGERS]
    if not tool_hooks:
        raise ValueError(f"{path} has no spiritwriter tool hooks (PreToolUse / PostToolUse); install them with --triggers")
    want = state == "on"
    if all(h.get("enabled") is want for h in tool_hooks):
        return "unchanged", None
    for h in tool_hooks:
        h["enabled"] = want
    return "changed", json.dumps(doc, indent=2) + "\n"


def tool_hook_state(path: str) -> list[tuple[str, bool]]:
    """``[(trigger, enabled)]`` for our hooks in ``path``; raises ``ValueError`` as :func:`plan_toggle`."""
    if not os.path.exists(path):
        raise ValueError(f"{path} does not exist; run `spiritwriter-kiro-hook install` first")
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON ({exc})") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("hooks"), list):
        raise ValueError(f"{path} is not a Kiro hook file")
    return [(str(h.get("trigger")), h.get("enabled") is not False) for h in doc["hooks"] if _is_ours(h)]


def run_toggle(action: str, argv: list[str], out: Any = None) -> int:
    """``spiritwriter-kiro-hook on|off|status [--global | --workspace PATH]``.

    ``on`` / ``off`` set ``enabled`` on the spiritwriter tool hooks (PreToolUse, PostToolUse) in
    our own hook file; nothing else in that file or any other file is touched. ``status`` reports
    them. Exit codes: 0 ok, 1 refused or not installed, 2 usage."""
    import argparse

    out = out or sys.stdout
    ap = argparse.ArgumentParser(prog=f"spiritwriter-kiro-hook {action}",
                                 description="Show tool tracing state." if action == "status" else f"Turn tool tracing {action}.")
    ap.add_argument("--global", dest="global_", action="store_true", help="the hooks in ~/.kiro/hooks")
    ap.add_argument("--workspace", metavar="PATH", help="the workspace directory (default: the current directory)")
    try:
        ns = ap.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0) if exc.code != 0 else 0
    if ns.global_ and ns.workspace:
        print("error: give --workspace or --global, not both", file=sys.stderr)
        return 2
    if ns.workspace and not os.path.isdir(os.path.expanduser(ns.workspace)):
        print(f"error: workspace {ns.workspace!r} is not a directory", file=sys.stderr)
        return 2
    path = hook_file_path(ns.workspace, ns.global_)
    try:
        if action == "status":
            states = tool_hook_state(path)
            tools = [e for t, e in states if t in _TOOL_TRIGGERS]
            word = "on" if tools and all(tools) else "off" if tools and not any(tools) else "mixed" if tools else "not installed"
            print(f"tool tracing: {word} ({path})", file=out)
            for trig, enabled in states:
                print(f"  {trig}: {'enabled' if enabled else 'disabled'}", file=out)
            return 0
        _, text = plan_toggle(path, action)
        if text is not None:
            _atomic_write(path, text)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"tool tracing {action}: {'updated' if text is not None else 'already ' + action}: {path}", file=out)
    return 0


def main(argv: list[str] | None = None) -> int:
    """``spiritwriter-kiro-hook [install ... | on | off | status | ref ...]``.

    ``ref [SESSION_ID] [--dir DIR]`` prints a session's current trace ref.

    Without a subcommand: record the hook payload on stdin (always exits 0, prints nothing).
    Options: ``--event NAME`` (trigger, used when the payload lacks ``hook_event_name``),
    ``--dir DIR``, ``--raw``, ``--raw-file FILE``.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "install":
        return run_install(args[1:])
    if args and args[0] in ("on", "off", "status"):
        return run_toggle(args[0], args[1:])
    ref_args = ref_argv(args)
    if ref_args is not None:
        return run_ref(ref_args, "spiritwriter-kiro-hook", KIRO_SESSION_ENV, current_trace_ref)
    return run_hook(args)


if __name__ == "__main__":
    sys.exit(main())
