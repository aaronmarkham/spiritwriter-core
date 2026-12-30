"""Saving many shards at once: the same store as one at a time, with one index update."""

import pytest

from spiritwriter.fabric import MemoryShard, ShardAtom, ShardStore
from spiritwriter.fabric.shard import AtomKind


def shard(n: int, scope: str = "docs:a") -> MemoryShard:
    return MemoryShard(atoms=[ShardAtom(text=f"fact {n}", kind=AtomKind.FACT)], scope=scope)


def saves(store: ShardStore, monkeypatch) -> list:
    seen, real = [], store._save_index
    monkeypatch.setattr(store, "_save_index", lambda index: (seen.append(1), real(index))[1])
    return seen


def test_same_store_as_one_at_a_time(tmp_path):
    shards = [shard(n, f"docs:{n % 3}") for n in range(20)] + [shard(4, "docs:1")]
    one, many = ShardStore(tmp_path / "one"), ShardStore(tmp_path / "many")
    assert many.put_many(iter(shards)) == [one.put(s) for s in shards]
    assert many._read_index() == one._read_index()
    assert many.count() == 20
    assert many.verify_index() == {"missing": [], "dangling": []}


def test_the_index_is_written_once(tmp_path, monkeypatch):
    store = ShardStore(tmp_path)
    seen = saves(store, monkeypatch)
    store.put_many(shard(n) for n in range(50))
    assert len(seen) == 1
    store.put_many(shard(n) for n in range(50))  # nothing new
    assert len(seen) == 1


def test_nothing_to_store_writes_nothing(tmp_path):
    store = ShardStore(tmp_path)
    assert store.put_many([]) == []
    assert not store.index_path.exists()


def test_what_was_written_before_an_error_is_indexed(tmp_path):
    def broken():
        yield shard(1)
        yield shard(2)
        raise RuntimeError("the source went away")

    store = ShardStore(tmp_path)
    with pytest.raises(RuntimeError, match="went away"):
        store.put_many(broken())
    assert len(store.by_scope("docs:a")) == 2


def test_a_second_run_indexes_what_a_killed_one_left(tmp_path):
    store = ShardStore(tmp_path)
    store.put_many([shard(1), shard(2)])
    store.index_path.unlink()  # as if killed before the index was written
    assert {s.shard_id for s in store.by_scope("docs:a")} == {shard(1).shard_id, shard(2).shard_id}
    store.put_many([shard(1), shard(2)])
    assert len(store.by_scope("docs:a")) == 2
