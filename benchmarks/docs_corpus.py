"""Store real documentation in a ShardStore and measure it. No database, no network.

    python benchmarks/docs_corpus.py PAGES [--later PAGES] [--store DIR] [--json OUT]

``PAGES`` is a folder with markdown somewhere under it. Each folder directly inside it becomes
one scope. ``--later`` is the same documentation at a later date: it is stored on top, and only
what changed takes new space.

Each unit of understanding is a shard (see ``docs_units.py``), and so is each page: the ordered list of its
units. Two pages with the same passage share the shard.

To get two dates of documentation kept in Git, see ``benchmarks/README.md``.
"""

from __future__ import annotations

import argparse
import json
import platform
import random
import statistics
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from docs_units import tokens, units  # noqa: E402

from spiritwriter.fabric import MemoryShard, ShardAtom, ShardStore  # noqa: E402
from spiritwriter.fabric.shard import AtomKind  # noqa: E402


def pages(root: Path) -> Iterator[tuple[str, str, str]]:
    """``(scope, page, text)`` for every markdown file, in a fixed order."""
    for path in sorted(root.rglob("*.md")):
        if path.is_file() and not path.is_symlink():
            where = path.relative_to(root)
            yield f"docs:{where.parts[0]}", where.as_posix(), path.read_text("utf-8", "replace")


def passage(text: str, scope: str) -> MemoryShard:
    return MemoryShard(atoms=[ShardAtom(text=text, kind=AtomKind.FACT)], scope=scope)


def contents(page: str, ids: list[str], scope: str) -> MemoryShard:
    return MemoryShard(atoms=[ShardAtom(text=f"{n:05d} {i}", kind=AtomKind.FACT, entity=page) for n, i in enumerate(ids)],
                       scope=scope + ":pages")


def store_all(store: ShardStore, root: Path) -> tuple[dict, dict[str, str]]:
    """Store every page. Returns the counts, and each page's shard id."""
    seen = {"pages": 0, "units": 0, "tokens": 0, "source_bytes": 0, "cutting_seconds": 0.0}
    made: dict[str, str] = {}

    def shards() -> Iterator[MemoryShard]:
        for scope, page, text in pages(root):
            t = time.perf_counter()
            cut = units(text)
            seen["cutting_seconds"] += time.perf_counter() - t
            seen["pages"] += 1
            seen["units"] += len(cut)
            seen["tokens"] += sum(map(tokens, cut))
            seen["source_bytes"] += len(text.encode())
            ids = []
            for piece in cut:
                shard = passage(piece, scope)
                ids.append(shard.shard_id)
                yield shard
            if ids:
                whole = contents(page, ids, scope)
                made[page] = whole.shard_id
                yield whole

    start = time.perf_counter()
    store.put_many(shards())
    seen["seconds"] = round(time.perf_counter() - start, 1)
    seen["cutting_seconds"] = round(seen["cutting_seconds"], 1)
    return seen, made


def on_disk(store: ShardStore) -> dict:
    files = [p.stat() for p in store.shards_dir.glob("*/*.json")]
    return {"shards": len(files), "bytes": sum(f.st_size for f in files),
            "disk_bytes": sum(getattr(f, "st_blocks", 0) * 512 for f in files), "index_bytes": store.index_path.stat().st_size}


def spread(ms: list[float]) -> dict:
    ms = sorted(ms)
    return {"median_ms": round(statistics.median(ms), 3), "p95_ms": round(ms[int(len(ms) * .95)], 3), "max_ms": round(ms[-1], 3)}


def timed(calls) -> dict:
    ms = []
    for call in calls:
        t = time.perf_counter()
        call()
        ms.append((time.perf_counter() - t) * 1000)
    return spread(ms)


def read_page(store: ShardStore, page_id: str) -> list[str]:
    """A page's units, in order. Each one is checked against its address as it is read."""
    whole = store.get(page_id)
    ids = [a.text.split()[1] for a in sorted(whole.atoms, key=lambda a: a.text)]
    return [store.get(i).atoms[0].text for i in ids]


def check(store: ShardStore) -> dict:
    """Read every shard back. Reading fails if the content no longer matches its address."""
    start, good = time.perf_counter(), 0
    for path in store.shards_dir.glob("*/*.json"):
        good += store.get(path.parent.name + path.stem) is not None
    return {"checked": good, "seconds": round(time.perf_counter() - start, 1)}


def measure(root: Path, later: Path | None, home: Path) -> dict:
    store = ShardStore(home)
    if store.index_path.exists():
        sys.exit(f"{home} already holds a store. Use an empty folder.")
    first, made = store_all(store, root)
    out = {"python": platform.python_version(), "system": platform.system(), "first": {**first, **on_disk(store)}}

    pick = random.Random(0)
    some = pick.sample(sorted(made), min(1000, len(made)))
    ids = pick.sample([p.parent.name + p.stem for p in store.shards_dir.glob("*/*.json")], min(2000, len(made)))
    out["read_one_shard"] = timed(lambda i=i: store.get(i) for i in ids)
    out["read_one_page"] = timed(lambda p=p: read_page(store, made[p]) for p in some)
    if "".join(read_page(store, made[some[0]])) != "".join(units((root / some[0]).read_text("utf-8", "replace"))):
        raise AssertionError(f"{some[0]} did not come back as it went in")

    if later:
        before = on_disk(store)
        texts = {page: text for _, page, text in pages(root)}
        now = {page: text for _, page, text in pages(later)}
        second, made_later = store_all(store, later)
        after = on_disk(store)
        changed = [p for p, t in now.items() if texts.get(p) != t]
        out["later"] = {**second, "new_shards": after["shards"] - before["shards"], "new_bytes": after["bytes"] - before["bytes"],
                        "pages_added": sum(p not in texts for p in now), "pages_changed": sum(p in texts for p in changed),
                        "pages_removed": sum(p not in now for p in texts),
                        "units_in_changed_pages": sum(len(units(now[p])) for p in changed)}
        out["both"] = after
        # The old pages are still there: read one that has since changed.
        old = next((p for p in changed if p in made and made_later.get(p) != made[p]), None)
        if old and "".join(read_page(store, made[old])) != "".join(units(texts[old])):
            raise AssertionError(f"The earlier {old} is gone")
    out["check"] = check(store)
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("pages", type=Path)
    p.add_argument("--later", type=Path)
    p.add_argument("--store", type=Path, help="keep the store here (default: a temporary folder)")
    p.add_argument("--json", type=Path, help="also write the numbers here")
    a = p.parse_args()
    if a.store:
        result = measure(a.pages, a.later, a.store)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            result = measure(a.pages, a.later, Path(tmp))
    text = json.dumps(result, indent=2)
    print(text)
    if a.json:
        a.json.write_text(text + "\n", "utf-8")


if __name__ == "__main__":
    main()
