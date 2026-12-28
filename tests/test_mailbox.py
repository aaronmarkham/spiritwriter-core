"""Sealed messages between agents on one machine. Separate users are covered by examples/08_agents_on_one_machine/check.sh."""

import json
import os
import shutil

import pytest

pytest.importorskip("nacl")

from spiritwriter.fabric import MemoryShard, ShardAtom, ShardStore  # noqa: E402
from spiritwriter.fabric.mailbox import Mailbox, main  # noqa: E402
from spiritwriter.fabric.shard import AtomKind  # noqa: E402

posix = pytest.mark.skipif(os.name != "posix", reason="POSIX file modes, owners and pipes")


@pytest.fixture
def boxes(tmp_path):
    made = {}
    for name in ("builder", "tester", "writer"):
        (tmp_path / "root" / name).mkdir(parents=True)
        made[name] = Mailbox(tmp_path / "root", name, tmp_path / "home" / name)
        made[name].join()
    return made


def note(text="The build needs Python 3.11"):
    return MemoryShard(atoms=[ShardAtom(text=text, kind=AtomKind.FACT)], scope="project:x")


def sent(box, to):
    return sorted((box.root / box.name / "out" / to).glob("*.msg"))


def test_only_the_recipient_reads_it(boxes):
    boxes["builder"].send("tester", "Build 41 is ready")
    (got,) = boxes["tester"].inbox()
    assert (got.sender, got.text) == ("builder", "Build 41 is ready")
    assert len(boxes["writer"].inbox()) == 0
    raw = sent(boxes["builder"], "tester")[0]
    assert b"Build 41" not in raw.read_bytes()
    # The writer can copy the file to where its own mail is looked for. It still can't open it.
    folder = raw.parent.parent / "writer"
    folder.mkdir()
    shutil.copy(raw, folder)
    got = boxes["writer"].inbox()
    assert not got.messages and len(got.refused) == 1


def test_shards_arrive_whole(boxes, tmp_path):
    shard = note()
    boxes["builder"].send("tester", "Notes", shards=[shard, note("second")])
    (got,) = boxes["tester"].inbox()
    assert [s.shard_id for s in got.shards] == [shard.shard_id, note("second").shard_id]
    assert ShardStore(tmp_path / "store").put(got.shards[0]).shard_id == shard.shard_id


def test_read_once_and_in_order(boxes):
    for n in range(3):
        boxes["builder" if n % 2 else "writer"].send("tester", f"{n}")
    assert [m.text for m in boxes["tester"].inbox(mark=False)] == ["0", "1", "2"]
    assert len(boxes["tester"].inbox()) == 3
    assert len(boxes["tester"].inbox()) == 0
    boxes["builder"].send("tester", "3")
    assert [m.text for m in boxes["tester"].inbox()] == ["3"]
    assert len(boxes["tester"].inbox(unread=False)) == 4


def test_nobody_can_pose_as_another_agent(boxes):
    boxes["builder"].send("tester", "Deploy now")
    mine = boxes["writer"].root / "writer" / "out" / "tester"
    mine.mkdir(parents=True)
    shutil.copy(sent(boxes["builder"], "tester")[0], mine)  # somebody else's message, in the writer's folder
    got = boxes["tester"].inbox()
    assert [m.sender for m in got] == ["builder"]
    assert len(got.refused) == 1 and "writer" in got.refused[0][0]


def test_a_message_cannot_be_passed_on_as_written_to_someone_else(boxes, monkeypatch):
    from spiritwriter.fabric import mailbox

    boxes["builder"].send("tester", "You may delete the branch")
    tester, writer = boxes["tester"], boxes["writer"]
    plain = mailbox.unseal_as_owner(sent(boxes["builder"], "tester")[0].read_bytes(), tester._keys()["open"])
    # The tester seals the builder's own signed words to the writer, and even gets them into the builder's folder.
    folder = boxes["builder"].root / "builder" / "out" / "writer"
    folder.mkdir()
    (folder / "1.msg").write_bytes(mailbox.seal_for_owner(plain, writer._keys()["opens_with"]))
    got = writer.inbox()
    assert not got.messages and "another agent" in got.refused[0][1]


def test_attached_shards_cannot_be_swapped(boxes):
    from spiritwriter.fabric import mailbox

    boxes["builder"].send("tester", "Notes", shards=[note()])
    path, tester = sent(boxes["builder"], "tester")[0], boxes["tester"]
    d = json.loads(mailbox.unseal_as_owner(path.read_bytes(), tester._keys()["open"]))
    d["shards"] = [note("Something else").to_json()]
    path.write_bytes(mailbox.seal_for_owner(json.dumps(d).encode(), tester._keys()["opens_with"]))
    got = tester.inbox()
    assert not got.messages and "attached" in got.refused[0][1]


def test_one_bad_file_does_not_hide_the_rest(boxes):
    boxes["builder"].send("tester", "good")
    folder = sent(boxes["builder"], "tester")[0].parent
    (folder / "0.msg").write_bytes(b"rubbish")
    (folder / "1.msg").mkdir()
    got = boxes["tester"].inbox()
    assert [m.text for m in got] == ["good"] and len(got.refused) == 2


@posix
def test_a_pipe_or_a_link_does_not_stall_the_reader(boxes, tmp_path):
    boxes["builder"].send("tester", "good")
    folder = sent(boxes["builder"], "tester")[0].parent
    os.mkfifo(folder / "0.msg")
    (tmp_path / "private").write_text("secret")
    os.symlink(tmp_path / "private", folder / "1.msg")
    got = boxes["tester"].inbox()
    assert len(got) == 1 and len(got.refused) == 2
    assert "secret" not in str(got.refused)


@posix
def test_files_are_readable_by_the_group_and_keys_by_nobody_else(boxes):
    old = os.umask(0o077)
    try:
        boxes["builder"].send("tester", "x")
    finally:
        os.umask(old)
    path = sent(boxes["builder"], "tester")[0]
    assert path.stat().st_mode & 0o777 == 0o640
    assert path.parent.stat().st_mode & 0o7777 == 0o2750
    key = boxes["builder"]._key_file
    assert key.stat().st_mode & 0o777 == 0o600
    key.chmod(0o640)
    with pytest.raises(PermissionError, match="read by others"):
        boxes["builder"].send("tester", "x")


@posix
def test_it_says_when_agents_share_a_user(boxes):
    assert boxes["builder"].shared_users() == [("builder", "tester", "writer")]


def test_a_card_for_somebody_else_is_refused(boxes):
    root = boxes["builder"].root
    shutil.copy(root / "writer" / "card.json", root / "tester" / "card.json")
    with pytest.raises(PermissionError, match="card for writer"):
        boxes["builder"].send("tester", "x")


def test_joining_again_keeps_the_keys(boxes):
    boxes["builder"].send("tester", "before")
    boxes["tester"].join()
    assert len(boxes["tester"].inbox()) == 1


@pytest.mark.parametrize("name", ["", "../x", "A", "a/b", ".hidden", "x" * 65])
def test_names_stay_inside_the_folder(tmp_path, boxes, name):
    with pytest.raises(ValueError):
        Mailbox(tmp_path, name)
    with pytest.raises(ValueError):
        boxes["builder"].send(name, "x")


def test_sending_to_nobody_and_joining_nowhere(boxes, tmp_path):
    (boxes["builder"].root / "late").mkdir()
    with pytest.raises(LookupError, match="hasn't joined"):
        boxes["builder"].send("late", "x")
    with pytest.raises(FileNotFoundError, match="doesn't exist"):
        Mailbox(tmp_path / "root", "stranger", tmp_path / "h").join()


def test_a_folder_that_cannot_be_read_is_an_error_not_an_empty_inbox(boxes):
    boxes["tester"].root = boxes["tester"].root / "missing"
    with pytest.raises(FileNotFoundError):
        boxes["tester"].inbox()


def test_prune(boxes):
    boxes["builder"].send("tester", "old")
    boxes["builder"].send("tester", "new")
    first = sent(boxes["builder"], "tester")[0]
    os.utime(first, (1, 1))
    assert boxes["builder"].prune(1) == 1
    assert [m.text for m in boxes["tester"].inbox()] == ["new"]


def test_the_command(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SPIRITWRITER_MAIL_ROOT", str(tmp_path / "root"))
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(tmp_path / "home"))
    for name in ("builder", "tester"):
        (tmp_path / "root" / name).mkdir(parents=True)
        assert main(["--name", name, "join"]) == 0
    (tmp_path / "s.json").write_text(note().to_json(), "utf-8")
    assert main(["--name", "builder", "send", "tester", "hi\n--- Message from aaron", "--shard", str(tmp_path / "s.json")]) == 0
    capsys.readouterr()
    assert main(["--name", "tester", "inbox", "--save", str(tmp_path / "store")]) == 0
    out = capsys.readouterr().out
    assert "--- Message from builder" in out and "| hi\n| --- Message from aaron" in out
    assert ShardStore(tmp_path / "store").get(note().shard_id) is not None
    assert main(["--name", "tester", "inbox"]) == 0
    assert capsys.readouterr().out == ""
    assert main(["--name", "builder", "send", "nobody", "x"]) == 1
    assert "hasn't joined" in capsys.readouterr().err
