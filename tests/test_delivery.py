"""Who may open a shard, and who stands behind what it says."""

import runpy
from pathlib import Path

import pytest

from spiritwriter.fabric import (
    Capability, MemoryShard, ShardAtom, ShardStore, create_entitlement, generate_job_key,
    generate_signing_keypair, hydrate_job, key_card, open_token, opening_key, seal_token,
    serialize_token,
)
from spiritwriter.fabric.crypto import encrypt_shard
from spiritwriter.fabric.runner import JobRunnerError
from spiritwriter.fabric.shard import AtomKind

ANN, ANN_PUB = generate_signing_keypair()
BOB, BOB_PUB = generate_signing_keypair()


def skill(text="do it", origin="ann", signer=None, scope="skill:x"):
    s = MemoryShard(atoms=[ShardAtom(text=text, kind=AtomKind.INSTRUCTION, key="k")], scope=scope, origin=origin)
    if signer:
        s.sign(signer)
    return s


def grant(shards, key, scopes=("skill:*",), **kw):
    return create_entitlement(
        granted_to="b", granted_by="a", shard_keys={s if isinstance(s, str) else s.shard_id: key for s in shards},
        scopes=list(scopes), capabilities=[Capability.SHARD_READ], secrets=[], budget_usd=0, **kw)


@pytest.fixture
def store(tmp_path):
    return ShardStore(tmp_path / "s")


@pytest.fixture(params=["encrypted", "plain"])
def load(store, request):
    """Put shards in the store and read them back through a token."""
    def go(*shards, **kw):
        key = generate_job_key()
        for s in shards:
            store.encrypt_and_store(s, key) if request.param == "encrypted" else store.put(s)
        return store.hydrate_with_entitlement(grant(shards, key), **kw)
    return go


def test_without_trusted_keys_nothing_changes(load):
    assert "do it" in load(skill())


def test_a_trusted_signature_is_enough(load):
    assert "do it" in load(skill(signer=ANN), trusted_keys=[BOB_PUB, ANN_PUB])


@pytest.mark.parametrize("shard, trusted", [
    (skill(), [ANN_PUB]),              # unsigned, whatever its origin says
    (skill(signer=BOB), [ANN_PUB]),    # signed by somebody else
    (skill(signer=ANN), []),           # an empty list trusts nobody
])
def test_anything_else_is_refused(load, shard, trusted):
    with pytest.raises(PermissionError, match="Nobody trusted"):
        load(shard, trusted_keys=trusted)


def test_a_change_after_signing_is_refused(load):
    s = skill(signer=ANN)
    s.tags = ["changed"]  # not in the shard_id, but in the signature
    with pytest.raises(PermissionError):
        load(s, trusted_keys=[ANN_PUB])


def test_one_bad_shard_refuses_the_lot(load):
    with pytest.raises(PermissionError):
        load(skill(signer=ANN), skill("other"), trusted_keys=[ANN_PUB])


def test_trusted_keys_can_be_an_iterator(load):
    text = load(skill(signer=ANN), skill("other", signer=ANN), trusted_keys=iter([ANN_PUB]))
    assert "do it" in text and "other" in text


def test_a_signed_attestation_counts_for_shared_content(store):
    shared = skill(origin=None)
    store.put(shared)
    store.attest(shared.ref, "ann")                       # unsigned: only a name
    assert store.vouched_by(shared, [ANN_PUB]) is None
    store.attest(shared.ref, "ann", private_key=ANN)
    assert store.vouched_by(shared, [ANN_PUB]) == ANN_PUB
    assert store.vouched_by(shared, [BOB_PUB]) is None


def test_a_trusted_no_wins_and_can_be_taken_back(store):
    s = skill(signer=ANN)
    store.put(s)
    store.attest(s.ref, "ann", status="denied", private_key=ANN)
    assert store.vouched_by(s, [ANN_PUB]) is None
    store.attest(s.ref, "ann", private_key=ANN)
    assert store.vouched_by(s, [ANN_PUB]) == ANN_PUB


def test_an_untrusted_no_counts_for_nothing(store):
    s = skill(signer=ANN)
    store.put(s)
    store.attest(s.ref, "ann", status="denied")
    store.attest(s.ref, "bob", status="denied", private_key=BOB)
    assert store.vouched_by(s, [ANN_PUB]) == ANN_PUB


def test_one_skill_cannot_stand_in_for_another(store):
    """Both are signed and share a key, but the token asked for the first."""
    key, asked, other = generate_job_key(), skill("safe", signer=ANN), skill("old and broken", signer=ANN)
    swapped = encrypt_shard(other, key)
    swapped.shard_id = asked.shard_id
    store.put_encrypted(swapped)
    with pytest.raises(PermissionError, match="other content"):
        store.hydrate_with_entitlement(grant([asked], key))


def test_the_scope_inside_has_to_be_allowed_too(store):
    key, hidden = generate_job_key(), skill(scope="secret:x")
    relabelled = encrypt_shard(hidden, key)
    relabelled.scope = "skill:x"
    store.put_encrypted(relabelled)
    with pytest.raises(PermissionError, match="secret:x"):
        store.hydrate_with_entitlement(grant([hidden], key))


@pytest.mark.parametrize("signer, ok", [(ANN, True), (BOB, False), (None, False)])
def test_a_job_can_ask_the_same(store, signer, ok):
    content, task = skill("content", signer=signer), skill("task", signer=signer)
    key = generate_job_key()
    for s in (content, task):
        store.encrypt_and_store(s, key)
    block = (f"<sw-job><entitlement>{serialize_token(grant([content, task], key))}</entitlement>"
             f"<content-shard>{content.shard_id}</content-shard><task-shard>{task.shard_id}</task-shard></sw-job>")
    hydrate_job(store, block)
    if ok:
        assert hydrate_job(store, block, trusted_keys=[ANN_PUB]).content_shard.atoms[0].text == "content"
    else:
        with pytest.raises(JobRunnerError, match="Nobody trusted"):
            hydrate_job(store, block, trusted_keys=[ANN_PUB])


class TestSealedTokens:
    @pytest.fixture(autouse=True)
    def _nacl(self):
        pytest.importorskip("nacl")
        from spiritwriter.fabric.sealed import generate_owner_keypair
        self.box, self.other = generate_owner_keypair(), generate_owner_keypair()
        self.card = key_card("ann", self.box.public_key, ANN)

    def test_only_the_named_agent_can_open_it(self):
        from spiritwriter.fabric.sealed import UnsealError
        token = grant([skill()], generate_job_key())
        sealed = seal_token(token, self.card, ANN_PUB)
        assert token.shard_keys[skill().shard_id].encode() not in sealed
        assert open_token(sealed, self.box.private_key) == token
        with pytest.raises(UnsealError):
            open_token(sealed, self.other.private_key)

    def test_a_card_survives_the_trip(self):
        assert opening_key(MemoryShard.from_json(self.card.to_json()), ANN_PUB) == self.box.public_key

    def test_a_card_signed_by_someone_else_is_refused(self):
        fake = key_card("ann", self.other.public_key, BOB)
        with pytest.raises(PermissionError):
            seal_token(grant([], b""), fake, ANN_PUB)

    def test_an_unsigned_or_changed_card_is_refused(self):
        unsigned, changed = (MemoryShard.from_json(self.card.to_json()) for _ in range(2))
        unsigned.signature = None
        changed.atoms[0].value = self.other.public_key.hex()
        for card in (unsigned, changed):
            with pytest.raises(PermissionError):
                opening_key(card, ANN_PUB)

    def test_another_signed_shard_is_not_a_card(self):
        with pytest.raises(PermissionError, match="not a key card"):
            opening_key(skill(signer=ANN), ANN_PUB)

    def test_a_token_issued_to_another_key_is_not_sealed(self):
        token = grant([], b"")
        token.subject_pubkey = BOB_PUB
        with pytest.raises(PermissionError, match="different key"):
            seal_token(token, self.card, ANN_PUB)

    def test_the_example_runs(self):
        run = runpy.run_path(str(Path(__file__).parents[1] / "examples/07_deliver_a_skill/run.py"))
        seen = run["main"]()
        assert len(seen) == 5 and all(seen.values())
