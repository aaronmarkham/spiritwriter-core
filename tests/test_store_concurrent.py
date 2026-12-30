"""Tests for ShardStore index durability under concurrent writers.

Parallel processes (e.g. one per agent hook) share one store root. Without
an atomic write and a cross-process lock, the index loses updates and can be
torn into valid JSON followed by leftover bytes.

  - many spawned processes `put` distinct shards; none may be lost
  - a failure while saving leaves the previous index intact
  - a corrupt index is rebuilt from the shard files
"""

from __future__ import annotations

import errno
import json
import multiprocessing as mp
import os
import stat
import threading
import time

import pytest

from spiritwriter.fabric import store as store_mod
from spiritwriter.fabric.shard import AtomKind, MemoryShard, ShardAtom
from spiritwriter.fabric.store import ShardStore

N_PROCS = 8
PER_PROC = 25


def _shard(text: str, scope: str = "project:test") -> MemoryShard:
    return MemoryShard(
        atoms=[ShardAtom(text=text, kind=AtomKind.FACT)],
        scope=scope,
        origin="agent:test",
    )


def _worker(root: str, proc: int, n: int) -> None:
    store = ShardStore(root)
    for i in range(n):
        store.put(_shard(f"proc {proc} fact {i}", scope=f"project:p{proc % 3}"))


class TestConcurrentPut:
    def test_many_processes_lose_no_shards(self, tmp_path):
        ctx = mp.get_context("spawn")
        procs = [
            ctx.Process(target=_worker, args=(str(tmp_path), p, PER_PROC))
            for p in range(N_PROCS)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=120)
            assert p.exitcode == 0

        store = ShardStore(tmp_path)
        index = json.loads(store.index_path.read_text(encoding="utf-8"))
        indexed = {sid for sids in index.values() for sid in sids}
        assert store.count() == N_PROCS * PER_PROC
        assert len(indexed) == N_PROCS * PER_PROC
        assert indexed == {s.shard_id for s in store.iter_all()}


class TestAtomicSave:
    def test_failed_dump_keeps_old_index(self, tmp_path, monkeypatch):
        store = ShardStore(tmp_path)
        store.put(_shard("first"))
        before = store.index_path.read_bytes()

        def boom(*args, **kwargs):
            raise RuntimeError("disk full")

        monkeypatch.setattr(store_mod.json, "dumps", boom)
        with pytest.raises(RuntimeError):
            store.put(_shard("second"))
        monkeypatch.undo()

        assert store.index_path.read_bytes() == before
        assert store.count() == 1
        assert [p.name for p in tmp_path.glob("index.json.*.tmp")] == []

    def test_failed_replace_keeps_old_index_and_cleans_temp(self, tmp_path, monkeypatch):
        store = ShardStore(tmp_path)
        store.put(_shard("first"))
        before = store.index_path.read_bytes()

        def boom(*args, **kwargs):
            raise OSError("replace failed")

        monkeypatch.setattr(store_mod.os, "replace", boom)
        with pytest.raises(OSError):
            store.put(_shard("second"))
        monkeypatch.undo()

        assert store.index_path.read_bytes() == before
        assert [p.name for p in tmp_path.glob("index.json.*.tmp")] == []


class TestIndexRecovery:
    def test_torn_index_is_rebuilt_from_shards(self, tmp_path, caplog):
        store = ShardStore(tmp_path)
        a = _shard("a", scope="project:a")
        b = _shard("b", scope="project:b")
        store.put(a)
        store.put(b)
        # Valid JSON followed by leftover bytes: the "Extra data" shape.
        store.index_path.write_text(
            store.index_path.read_text(encoding="utf-8") + "\n  ]\n}",
            encoding="utf-8",
        )

        with caplog.at_level("WARNING", logger=store_mod.logger.name):
            assert sorted(store.list_scopes()) == ["project:a", "project:b"]

        assert "rebuilding" in caplog.text
        assert store.count() == 2
        assert [s.shard_id for s in store.by_scope("project:a")] == [a.shard_id]

    def test_reentrant_lock(self, tmp_path):
        store = ShardStore(tmp_path)
        with store._index_lock():
            with store._index_lock():
                store.put(_shard("nested"))
        assert store.count() == 1


def _mixed_worker(root: str, proc: int, n: int) -> None:
    store = ShardStore(root)
    for i in range(n):
        shard = _shard(f"mixed {proc} fact {i}")
        store.put(shard)
        if i % 2:
            store.delete(shard.shard_id)


class TestMixedAndThreaded:
    def test_mixed_put_delete_across_processes(self, tmp_path):
        ctx = mp.get_context("spawn")
        procs = [
            ctx.Process(target=_mixed_worker, args=(str(tmp_path), p, 20))
            for p in range(4)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=120)
            assert p.exitcode == 0

        store = ShardStore(tmp_path)
        assert store.count() == 4 * 10
        assert store.verify_index() == {"missing": [], "dangling": []}

    def test_threads_in_one_process(self, tmp_path):
        store = ShardStore(tmp_path)
        errors = []

        def work(t):
            try:
                for i in range(20):
                    store.put(_shard(f"thread {t} fact {i}"))
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(t,)) for t in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not errors
        assert store.count() == 6 * 20
        assert store.verify_index() == {"missing": [], "dangling": []}

    def test_put_does_not_reindex_a_shard_deleted_before_the_index_update(self, tmp_path):
        store = ShardStore(tmp_path)
        shard = _shard("stored again while it is pruned")
        store.put(shard)
        wrote = threading.Event()
        resume = threading.Event()
        write = store._write

        def pause_after_write(item, keys):
            write(item, keys)
            wrote.set()
            assert resume.wait(5)

        store._write = pause_after_write
        errors = []

        def store_again():
            try:
                store.put(shard)
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        def remove():
            try:
                assert wrote.wait(5)
                store.delete(shard.shard_id)
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        putter = threading.Thread(target=store_again)
        deleter = threading.Thread(target=remove)
        putter.start()
        deleter.start()
        assert wrote.wait(5)
        # delete() waits for the index lock that put() holds across the write.
        deleter.join(timeout=0.3)
        assert deleter.is_alive()
        resume.set()
        putter.join(timeout=5)
        deleter.join(timeout=5)
        assert not errors
        assert not putter.is_alive() and not deleter.is_alive()
        assert not store.has(shard.shard_id)
        assert store.verify_index() == {"missing": [], "dangling": []}

    def test_two_instances_same_root_do_not_deadlock(self, tmp_path):
        a, b = ShardStore(tmp_path), ShardStore(tmp_path)
        result = []

        def run():
            with a._index_lock():
                b.put(_shard("from b"))
                result.append(b.count())

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(timeout=10)
        assert not t.is_alive(), "deadlocked"
        assert result == [1]


class TestCorruptLoad:
    @pytest.mark.parametrize(
        "payload",
        [
            '{"project:a": ["é'.encode("utf-8")[:-1],  # torn mid UTF-8 character
            b"null",
            b"[]",
        ],
        ids=["torn-utf8", "null", "list"],
    )
    def test_corrupt_index_is_healed(self, tmp_path, payload):
        store = ShardStore(tmp_path)
        shard = _shard("a", scope="project:a")
        store.put(shard)
        store.index_path.write_bytes(payload)

        assert store.list_scopes() == ["project:a"]
        # A write path persists the healed index.
        store.put(_shard("b", scope="project:a"))
        assert store.count() == 2
        assert isinstance(json.loads(store.index_path.read_text("utf-8")), dict)

    def test_read_of_corrupt_index_does_not_write(self, tmp_path):
        store = ShardStore(tmp_path)
        store.put(_shard("a"))
        store.index_path.write_bytes(b"null")
        store._lock_path.unlink()

        assert store.count() == 1
        assert store.index_path.read_bytes() == b"null"
        assert not store._lock_path.exists()


class TestReindex:
    def test_valid_but_incomplete_index_is_healed(self, tmp_path):
        store = ShardStore(tmp_path)
        shards = [_shard(f"s{i}") for i in range(4)]
        for s in shards:
            store.put(s)
        kept = [s.shard_id for s in shards[:2]]
        store.index_path.write_text(
            json.dumps({"project:test": [kept[1], kept[0], "deadbeef"]}),
            encoding="utf-8",
        )
        report = store.verify_index()
        assert len(report["missing"]) == 2 and report["dangling"] == ["deadbeef"]

        result = store.reindex()
        assert sorted(result["added"]) == sorted(s.shard_id for s in shards[2:])
        assert result["removed"] == ["deadbeef"]
        ids = json.loads(store.index_path.read_text("utf-8"))["project:test"]
        assert ids[:2] == [kept[1], kept[0]]  # existing order preserved
        assert store.count() == 4
        assert store.verify_index() == {"missing": [], "dangling": []}

    def test_put_of_existing_unindexed_shard_indexes_it(self, tmp_path):
        store = ShardStore(tmp_path)
        shard = _shard("crashed before index")
        path = store._shard_path(shard.shard_id)
        path.parent.mkdir(parents=True)
        path.write_text(shard.to_json(), encoding="utf-8")

        store.put(shard)
        assert store.count() == 1


class TestDeleteAndModes:
    def test_delete_failure_keeps_shard_and_index(self, tmp_path, monkeypatch):
        store = ShardStore(tmp_path)
        shard = _shard("keep me")
        store.put(shard)

        def boom(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(store, "_save_index", boom)
        with pytest.raises(OSError):
            store.delete(shard.shard_id)
        monkeypatch.undo()

        assert store.has(shard.shard_id)
        assert store.count() == 1

    def test_delete_of_unindexed_shard_is_graceful(self, tmp_path):
        store = ShardStore(tmp_path)
        shard = _shard("x")
        store.put(shard)
        store.index_path.write_text("{}", encoding="utf-8")
        assert store.delete(shard.shard_id) is True
        assert not store.has(shard.shard_id)

    @pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
    def test_index_and_shard_modes_follow_umask(self, tmp_path):
        old = os.umask(0o022)
        try:
            store = ShardStore(tmp_path)
            shard = _shard("m")
            store.put(shard)
            assert stat.S_IMODE(store.index_path.stat().st_mode) == 0o644
            assert stat.S_IMODE(store._shard_path(shard.shard_id).stat().st_mode) == 0o644

            # An existing mode is preserved across rewrites.
            os.chmod(store.index_path, 0o664)
            store.put(_shard("m2"))
            assert stat.S_IMODE(store.index_path.stat().st_mode) == 0o664
        finally:
            os.umask(old)

    def test_stale_temp_files_are_swept_fresh_ones_kept(self, tmp_path):
        store = ShardStore(tmp_path)
        old = tmp_path / "index.json.1.deadbeef.tmp"
        fresh = tmp_path / "index.json.2.cafef00d.tmp"
        old.write_text("x")
        fresh.write_text("x")
        past = time.time() - store_mod._STALE_TMP_SECS - 60
        os.utime(old, (past, past))

        store.put(_shard("sweep"))
        assert not old.exists()
        assert fresh.exists()


def _flip_ref(root: str, started, stop) -> None:
    store = ShardStore(root)
    i = 0
    while not stop.is_set():
        store.set_ref("head", "ab"[i % 2] * 64)
        i += 1
        started.set()


class TestRefs:
    """A ref is a pointer that other processes read while it moves (#110)."""

    def test_a_reader_never_sees_an_empty_ref(self, tmp_path):
        ctx = mp.get_context("spawn")
        store = ShardStore(tmp_path)
        store.set_ref("head", "a" * 64)
        started, stop = ctx.Event(), ctx.Event()
        writer = ctx.Process(target=_flip_ref, args=(str(tmp_path), started, stop))
        writer.start()
        try:
            assert started.wait(60)
            seen = {store.get_ref("head") for _ in range(20_000)}
        finally:
            stop.set()
            writer.join(timeout=60)
        assert writer.exitcode == 0
        assert seen <= {"a" * 64, "b" * 64}

    def test_a_failed_update_keeps_the_old_value(self, tmp_path, monkeypatch):
        store = ShardStore(tmp_path)
        store.set_ref("head", "old")

        def fail(src, dst):
            raise OSError("disk trouble")

        monkeypatch.setattr(store_mod.os, "replace", fail)
        with pytest.raises(OSError):
            store.set_ref("head", "new")
        assert store.get_ref("head") == "old"
        assert [p.name for p in store.refs_dir.iterdir()] == ["head.ref"]

    def test_a_ref_deleted_while_being_read_is_simply_gone(self, tmp_path, monkeypatch):
        store = ShardStore(tmp_path)
        monkeypatch.setattr(type(tmp_path), "exists", lambda self, **kw: True)
        assert store.get_ref("head") is None
        assert store.delete_ref("head") is False

    @pytest.mark.skipif(os.name == "nt", reason="path length limits differ")
    def test_a_name_that_only_just_fits_still_does(self, tmp_path):
        store = ShardStore(tmp_path)
        name = "x" * (255 - len(".ref"))
        store.set_ref(name, "a")
        store.set_ref(name, "b")
        assert store.get_ref(name) == "b" and store.list_refs() == [name]

    def test_reindex_clears_old_temp_files_from_refs(self, tmp_path):
        store = ShardStore(tmp_path)
        store.set_ref("head", "a")
        old, new = store.refs_dir / "head.ref.1.dead.tmp", store.refs_dir / "head.ref.2.live.tmp"
        for f in (old, new):
            f.write_text("x")
        os.utime(old, (0, 0))
        store.reindex()
        assert not old.exists() and new.exists()
        assert store.list_refs() == ["head"]

    def test_a_file_in_use_is_tried_again_where_that_helps(self, tmp_path, monkeypatch):
        store = ShardStore(tmp_path)
        store.set_ref("head", "old")
        real, refused = os.replace, []

        def busy(src, dst):
            if len(refused) < 3:
                refused.append(1)
                raise PermissionError("in use")
            real(src, dst)

        monkeypatch.setattr(store_mod.os, "replace", busy)
        monkeypatch.setattr(store_mod, "_IN_USE_RETRIES", 0)
        with pytest.raises(PermissionError):
            store.set_ref("head", "new")
        monkeypatch.setattr(store_mod, "_IN_USE_RETRIES", 5)
        store.set_ref("head", "new")
        assert store.get_ref("head") == "new" and len(refused) == 3

    def test_reads_and_deletes_wait_for_a_file_in_use(self, tmp_path, monkeypatch):
        store = ShardStore(tmp_path)
        store.set_ref("head", "a")
        shard_id = store.put(_shard("x")).shard_id
        monkeypatch.setattr(store_mod, "_IN_USE_RETRIES", 5)
        refused = []

        def busy_first(real):
            tries = []

            def call(self, *args, **kwargs):
                if self.suffix in (".ref", ".json") and self.name != "index.json" and not tries:
                    tries.append(1)
                    refused.append(real.__name__)
                    raise PermissionError("in use")
                return real(self, *args, **kwargs)
            return call

        cls = type(tmp_path)
        for name, action in [
            ("read_text", lambda: store.get_ref("head") == "a"),
            ("read_text", lambda: store.get(shard_id) is not None),
            ("unlink", lambda: store.delete_ref("head")),
            ("unlink", lambda: store.delete(shard_id)),
        ]:
            with monkeypatch.context() as m:
                m.setattr(cls, name, busy_first(getattr(cls, name)))
                assert action()
        assert refused == ["read_text", "read_text", "unlink", "unlink"]

    @pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges")
    def test_a_symlinked_ref_still_updates_its_target(self, tmp_path):
        store = ShardStore(tmp_path)
        store.set_ref("real", "old")
        (store.refs_dir / "alias.ref").symlink_to("real.ref")
        store.set_ref("alias", "new")
        assert store.get_ref("real") == store.get_ref("alias") == "new"
        assert (store.refs_dir / "alias.ref").is_symlink()


def test_a_shard_deleted_while_being_read_falls_through_to_the_network(tmp_path, monkeypatch):
    shard = _shard("elsewhere")

    class Resolver:
        def resolve(self, shard_id):
            return shard

        def resolve_encrypted(self, shard_id):
            return None

        resolve_sealed = resolve_encrypted

    store = ShardStore(tmp_path, resolver=Resolver())
    with monkeypatch.context() as m:
        m.setattr(type(tmp_path), "exists", lambda self, **kw: True)
        assert store.get_encrypted("b" * 64) is None
        assert store.get_sealed("b" * 64) is None
        monkeypatch.setattr(store, "put", lambda s: None)
        assert store.get(shard.shard_id) == shard


def test_a_name_that_windows_refuses_is_simply_absent(tmp_path, monkeypatch):
    def refuse(self, *a, **kw):
        raise OSError(errno.EINVAL, "Invalid argument")

    monkeypatch.setattr(type(tmp_path), "read_text", refuse)
    assert store_mod._read_if_there(tmp_path / "job:x") is None


def test_other_read_errors_are_not_hidden(tmp_path, monkeypatch):
    def fail(self, *a, **kw):
        raise OSError(errno.EIO, "disk trouble")

    monkeypatch.setattr(type(tmp_path), "read_text", fail)
    with pytest.raises(OSError):
        store_mod._read_if_there(tmp_path / "x")
