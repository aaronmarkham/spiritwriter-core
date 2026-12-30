"""Content has one address, whoever finds it. Who said so is kept beside it."""

from __future__ import annotations

import json
import random

import pytest

from spiritwriter.fabric import MemoryShard, ShardAtom, ShardStore, generate_signing_keypair
from spiritwriter.fabric.crypto import decrypt_shard, encrypt_shard, generate_job_key
from spiritwriter.fabric.shard import AtomKind, AtomStatus, DecayClass

HASH = "a" * 64


def _fact(value="3", **kw):
    return MemoryShard(
        atoms=[ShardAtom(text=f"Retry limit is {value}", kind=AtomKind.FACT,
                         entity="api", key="retry_limit", value=value)],
        scope="project:x", **kw)


# ── addresses ────────────────────────────────────────────────────────


def test_two_agents_with_the_same_content_get_the_same_address(tmp_path):
    ours, theirs = ShardStore(tmp_path / "a"), ShardStore(tmp_path / "b")
    assert ours.put(_fact()).shard_id == theirs.put(_fact(tags=["x"], meta={"y": 1})).shard_id
    assert _fact().shard_id != _fact("5").shard_id


def test_addresses_that_name_a_maker_have_not_moved():
    # Computed with 0.12.6. Stores in use depend on these.
    assert _fact(origin="ann").shard_id == "d8f7dae52e850e07862828598b51562862a83e6502d6f858777fdf22e35e96e5"
    assert _fact(origin="ann", session="run-1").shard_id == "384b0624eb92b1c0735a99beaf9ffc437d2d85e63b241698b00b3d2ea486a83b"
    assert len({s.shard_id for s in (_fact(), _fact(origin=""), _fact(origin="ann"), _fact(origin="bob"))}) == 4


def test_it_survives_storage_and_encryption(tmp_path):
    store, shard = ShardStore(tmp_path), _fact()
    assert "origin" not in shard.to_dict()
    assert store.get(store.put(shard).shard_id) == shard
    key = generate_job_key()
    assert decrypt_shard(encrypt_shard(shard, key), key) == shard
    raw = {**shard.to_dict(), "origin": "eve"}
    with pytest.raises(ValueError, match="mismatch"):
        MemoryShard.from_dict(raw)


@pytest.mark.parametrize("maker", [
    {"session": "run-1"}, {"trace_ref": f"chain:run-1#{HASH}"}, {"created_by": HASH}, {"cap_id": HASH}, {"signature": "00"}])
def test_content_does_not_say_who_made_it(maker):
    with pytest.raises(ValueError, match="attest"):
        _fact(**maker)
    with pytest.raises(ValueError, match="attest"):
        MemoryShard.from_dict({**_fact().to_dict(), **maker})


def test_content_has_no_author_to_sign_it():
    with pytest.raises(ValueError, match="attest"):
        _fact().sign(generate_signing_keypair()[0])


# ── attestations ─────────────────────────────────────────────────────


def test_each_voice_is_kept_and_the_address_stays(tmp_path):
    store = ShardStore(tmp_path)
    ref = store.put(_fact())
    for who, run in (("ann", "run-1"), ("ann", "run-2"), ("bob", None), ("ann", "run-1")):
        store.attest(ref, who, session=run)
    assert sorted((r.origin, r.session or "") for r in store.attestations(ref)) == [
        ("ann", "run-1"), ("ann", "run-2"), ("bob", "")]
    assert store.put(_fact()).shard_id == ref.shard_id
    assert store.by_scope("project:x") == [_fact(created_at=store.get(ref.shard_id).created_at)]


def test_it_points_at_the_session_behind_it(tmp_path):
    store = ShardStore(tmp_path)
    ref = store.put(_fact())
    store.attest(ref, "ann", trace_ref=f"chain:run-9#{HASH}", source_ref="design doc", confidence=0.8)
    record, = store.attestations(ref.shard_id)
    assert (record.session, record.trace_ref) == ("run-9", f"chain:run-9#{HASH}")
    assert (record.atoms[0].source_ref, record.atoms[0].confidence) == ("design doc", 0.8)
    with pytest.raises(ValueError):
        store.attest(ref, "ann", trace_ref="nonsense")


def test_someone_can_say_it_does_not_hold(tmp_path):
    store = ShardStore(tmp_path)
    ref = store.put(_fact())
    store.attest(ref, "ann")
    store.attest(ref, "bob", status="denied")
    against = [r.origin for r in store.attestations(ref) if r.atoms[0].status is AtomStatus.DENIED]
    assert against == ["bob"]
    assert "NOT TRUE" in next(r for r in store.attestations(ref) if r.origin == "bob").hydrate_context()


def test_signing_what_was_said_before_is_not_a_repeat(tmp_path):
    store, (private, public) = ShardStore(tmp_path), generate_signing_keypair()
    ref = store.put(_fact())
    store.attest(ref, "ann")
    store.attest(ref, "ann", private_key=private)
    store.attest(ref, "ann", private_key=generate_signing_keypair()[0])
    signed = [r for r in store.attestations(ref) if r.signature]
    assert len(store.attestations(ref)) == 3 and len(signed) == 2
    good = 0
    for r in signed:
        try:
            good += r.verify(public)
        except ValueError:
            pass
    assert good == 1


def test_only_what_is_stored_can_be_vouched_for(tmp_path):
    store = ShardStore(tmp_path)
    with pytest.raises(KeyError):
        store.attest(HASH, "ann")
    assert store.attestations(HASH) == []


def test_only_the_shards_own_scope_is_read(tmp_path):
    # Write access goes by scope, so a voice from another scope proves nothing.
    store = ShardStore(tmp_path)
    ref = store.put(_fact())
    record = store.get(store.attest(ref, "ann").shard_id)
    store.put(MemoryShard(atoms=record.atoms, scope=f"evil:attest:{ref.shard_id}", origin="eve"))
    assert [r.origin for r in store.attestations(ref)] == ["ann"]


@pytest.mark.parametrize("wrap", ["encrypted", "sealed", "ref only"])
def test_voices_are_found_when_the_shard_is_not_in_the_clear(tmp_path, wrap):
    store = ShardStore(tmp_path)
    ref = store.put(_fact())
    store.attest(ref, "ann")
    if wrap == "encrypted":
        store.encrypt_and_store(_fact(), generate_job_key())
    elif wrap == "sealed":
        pytest.importorskip("nacl")
        from spiritwriter.fabric.sealed import generate_owner_keypair
        store.seal_and_store(_fact(), generate_owner_keypair().public_key)
    store.delete(ref.shard_id)
    assert [r.origin for r in store.attestations(ref)] == ["ann"]
    assert len(store.attestations(ref.shard_id)) == (0 if wrap == "ref only" else 1)


def test_a_change_of_mind_can_be_changed_back(tmp_path):
    store, (private, _) = ShardStore(tmp_path), generate_signing_keypair()
    ref = store.put(_fact())
    for key in (None, private):
        said = [store.attest(ref, "ann", session="s", status=st, private_key=key).shard_id
                for st in (None, "denied", "denied", None, None, "denied")]
        assert said[1] == said[2] and said[3] == said[4] and len(set(said)) == 4
        records = {r.shard_id: r for r in store.attestations(ref)}
        assert [records[i].parent_shard_id for i in (said[0], said[1], said[3], said[5])] == [None, said[0], said[1], said[3]]
    # another session is another voice
    assert store.get(store.attest(ref, "ann", session="t").shard_id).parent_shard_id is None


def test_a_signed_record_is_not_lost_to_a_copy_without_the_signature(tmp_path):
    (private, public), (other, _) = generate_signing_keypair(), generate_signing_keypair()
    real = ShardStore(tmp_path / "real")
    ref = real.put(_fact())
    record = real.get(real.attest(ref, "ann", private_key=private).shard_id)
    stripped = {k: v for k, v in record.to_dict().items() if k not in ("signature", "created_by")}
    forged = MemoryShard.from_dict(stripped)
    forged.sign(other)
    broken = {**record.to_dict(), "signature": "00" * 64}
    for i, bad in enumerate((stripped, forged.to_dict(), broken, {**broken, "signature": "not hex"})):
        store = ShardStore(tmp_path / str(i))
        store.put(MemoryShard.from_dict(bad))
        store.put(record, trusted_keys=[public])
        assert store.get(record.shard_id).verify(public)
        store.put(MemoryShard.from_dict(bad), trusted_keys=[public])  # and it can't be pushed out again
        assert store.get(record.shard_id).verify(public)


def test_each_signed_record_is_its_own(tmp_path):
    """So that an old one can't take back something said later, in another store."""
    private, public = generate_signing_keypair()
    one, two = ShardStore(tmp_path / "1"), ShardStore(tmp_path / "2")
    ref = one.put(_fact())
    two.put(_fact())
    one.attest(ref, "ann", status="ended", private_key=private)
    took_back = one.get(one.attest(ref, "ann", private_key=private).shard_id)
    two.attest(ref, "ann", status="ended", private_key=private)
    two.put(took_back)
    assert two.vouched_by(_fact(), [public]) is None


@pytest.mark.parametrize("nobody", [None, "", "  "])
def test_a_voice_needs_a_name(tmp_path, nobody):
    store = ShardStore(tmp_path)
    with pytest.raises(ValueError, match="origin"):
        store.attest(store.put(_fact()), nobody)


def test_a_session_and_its_trace_have_to_agree(tmp_path):
    store = ShardStore(tmp_path)
    ref = store.put(_fact())
    with pytest.raises(ValueError):
        store.attest(ref, "ann", session="s", trace_ref="nonsense")
    with pytest.raises(ValueError, match="run-9"):
        store.attest(ref, "ann", session="s", trace_ref=f"chain:run-9#{HASH}")
    store.attest(ref, "ann", session="run-9", trace_ref=f"chain:run-9#{HASH}")


def test_a_prompt_says_whose_word_it_is(tmp_path):
    store = ShardStore(tmp_path)
    ref = store.put(_fact())
    store.attest(ref, "ann")
    store.attest(ref, "bob", status="denied")
    for r in store.attestations(ref):
        assert f"according to {r.origin}" in r.hydrate_context()
        assert f"according to {r.origin}" in r.hydrate_compact()


# ── one shard, several writers ───────────────────────────────────────


@pytest.mark.parametrize("maker", [
    {"session": "s"}, {"trace_ref": f"chain:run-1#{HASH}"}, {"created_by": HASH}, {"cap_id": HASH}, {"signature": "00"}])
def test_a_maker_added_later_never_reaches_the_disk(tmp_path, maker):
    store, shard = ShardStore(tmp_path), _fact()
    for name, value in maker.items():
        setattr(shard, name, value)
    with pytest.raises(ValueError, match="attest"):
        store.put(shard)
    ref = store.put(_fact())
    with pytest.raises(ValueError, match="attest"):
        store.put(shard)
    assert store.get(ref.shard_id).atoms == _fact().atoms


def test_shared_content_lives_as_long_as_anyone_needs(tmp_path):
    store = ShardStore(tmp_path)
    old = "2020-01-01T00:00:00Z"
    ref = store.put(_fact(decay_class=DecayClass.CHECKPOINT, created_at=old))
    store.put(_fact(decay_class=DecayClass.PERMANENT))
    store.put(_fact(decay_class=DecayClass.SESSION))
    assert store.get(ref.shard_id).decay_class is DecayClass.PERMANENT
    assert store.prune_expired() == 0
    # with an origin, the first writer's word on it still goes
    named = store.put(_fact(origin="ann", decay_class=DecayClass.CHECKPOINT))
    store.put(_fact(origin="ann", decay_class=DecayClass.PERMANENT))
    assert store.get(named.shard_id).decay_class is DecayClass.CHECKPOINT


def test_voices_last_as_long_as_what_they_are_about(tmp_path):
    store, old = ShardStore(tmp_path), "2020-01-01T00:00:00Z"
    def aged(ref):
        path = store._shard_path(ref.shard_id)
        path.write_text(json.dumps({**json.loads(path.read_text()), "created_at": old}))
    kept, gone = store.put(_fact()), store.put(_fact("5", created_at=old))
    for ref in (kept, gone):
        aged(store.attest(ref, "ann"))
    assert store.prune_expired() == 2
    assert len(store.attestations(kept)) == 1 and store.attestations(gone) == []


def _file_of(store, shard_id):
    return store.shards_dir / shard_id[:2] / f"{shard_id[2:]}.json"


def test_a_damaged_record_does_not_block_reading_or_withdrawing(tmp_path):
    private, public = generate_signing_keypair()
    store = ShardStore(tmp_path)
    skill = _fact(origin="ann")
    skill.sign(private)
    store.put(skill)
    record = store.attest(skill.ref, "eve")
    _file_of(store, record.shard_id).write_text("{")
    assert store.vouched_by(skill, [public]) is None
    ended = store.get(store.attest(skill.ref, "ann", status="ended", private_key=private).shard_id)
    assert ended.atoms[0].status is AtomStatus.ENDED


def test_a_signed_copy_replaces_a_damaged_one(tmp_path):
    private, public = generate_signing_keypair()
    store = ShardStore(tmp_path)
    skill = _fact(origin="ann")
    skill.sign(private)
    store.put(skill)
    _file_of(store, skill.shard_id).write_text("{")
    store.put(skill, trusted_keys=[public])
    assert store.get(skill.shard_id).verify(public)


@pytest.mark.parametrize("field, value", [("signature", 1), ("text", 1)])
def test_a_record_with_the_wrong_type_does_not_block_a_withdrawal(tmp_path, field, value):
    private, public = generate_signing_keypair()
    store = ShardStore(tmp_path)
    skill = _fact(origin="ann")
    skill.sign(private)
    store.put(skill)
    record = store.get(store.attest(skill.ref, "ann", private_key=private).shard_id)
    path = _file_of(store, record.shard_id)
    data = json.loads(path.read_text())
    if field == "text":
        data["atoms"][0]["text"] = value
        changed = MemoryShard.from_dict({k: v for k, v in data.items() if k != "shard_id"})
        data["shard_id"] = changed.shard_id
    else:
        data[field] = value
    path.write_text(json.dumps(data))
    ended = store.get(store.attest(skill.ref, "ann", status="ended", private_key=private).shard_id)
    assert ended.atoms[0].status is AtomStatus.ENDED
    assert store.vouched_by(skill, [public]) is None


def test_look_alikes_are_not_counted(tmp_path):
    store = ShardStore(tmp_path)
    one, two = store.put(_fact()), store.put(_fact("5"))
    store.attest(two, "ann")
    store.put(MemoryShard(atoms=[ShardAtom(text="hello")], scope=f"project:x:attest:{one.shard_id}", origin="eve"))
    assert store.attestations(one) == [] and len(store.attestations(two)) == 1


def test_stores_that_swap_everything_agree_on_who_said_what(tmp_path):
    rng, stores = random.Random(1), [ShardStore(tmp_path / str(i)) for i in range(3)]
    for store in stores:
        for who in rng.sample(["ann", "bob", "cat", "dan"], 3):
            store.attest(store.put(_fact()), who)
    everything = [s for store in stores for s in store.iter_all()]
    for store in stores:
        rng.shuffle(everything)
        for shard in everything:
            store.put(shard)
    said = [{(r.shard_id, r.origin) for r in store.attestations(_fact().shard_id)} for store in stores]
    assert said[0] == said[1] == said[2]
    assert json.dumps(sorted(stores[0].list_scopes())) == json.dumps(sorted(stores[1].list_scopes()))
