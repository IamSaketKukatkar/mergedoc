import os
import random
import sys

import pytest

from mergedoc import DecodeError, Doc, UpdateError
from mergedoc.codec import Writer
from mergedoc.encoding import MAGIC_UPDATE, R_CONTAINER, R_INC, R_MAPSET, R_TEXT

from .test_sync import scripted_doc


def two_writer_doc():
    a, _ = scripted_doc(1)
    b = Doc(2)
    b.apply_update(a.encode_update())
    b.get_text().insert(2, "BBB")
    a.get_text().insert(2, "AAA")
    b.get_text().delete(0, 2)
    b.get_map()["body"].append("!")
    a.apply_update(b.encode_update(a.state_vector()))
    return a


def test_snapshot_round_trip_is_byte_identical():
    doc = two_writer_doc()
    data = doc.save()
    loaded = Doc.load(data)
    assert loaded.to_json() == doc.to_json()
    assert loaded.save() == data
    assert loaded.state_vector() == doc.state_vector()
    assert loaded.delete_set() == doc.delete_set()
    loaded.check()


def test_loaded_document_keeps_working_and_syncing():
    doc = two_writer_doc()
    loaded = Doc.load(doc.save(), replica_id=7)
    loaded.get_text().append(" more")
    loaded.get_counter().increment()
    doc.apply_update(loaded.encode_update(doc.state_vector()))
    assert doc.to_json() == loaded.to_json()
    assert doc.save() == loaded.save()


def test_loading_with_the_same_replica_id_continues_its_numbering():
    doc = Doc(5)
    doc.get_text().insert(0, "abc")
    again = Doc.load(doc.save(), replica_id=5)
    again.get_text().append("d")
    assert again.state_vector() == {5: 4}
    doc.apply_update(again.encode_update(doc.state_vector()))
    assert str(doc.get_text()) == "abcd"


def test_snapshot_drops_the_text_of_deleted_characters():
    doc = Doc(1)
    doc.get_text().insert(0, "SECRET-" * 200)
    doc.get_text().delete(0, 1400)
    for data in (doc.save(), doc.encode_update()):
        assert b"SECRET" not in data
        assert len(data) < 40
    assert Doc.load(doc.save()).state_vector() == {1: 1400}


def test_every_single_byte_flip_in_a_snapshot_is_detected():
    data = two_writer_doc().save()
    for i in range(len(data)):
        damaged = bytearray(data)
        damaged[i] ^= 0x01
        with pytest.raises(DecodeError):
            Doc.load(bytes(damaged))


def test_truncated_snapshots_are_rejected():
    data = two_writer_doc().save()
    for cut in range(len(data)):
        with pytest.raises(DecodeError):
            Doc.load(data[:cut])


def test_wrong_kind_of_bytes():
    doc = two_writer_doc()
    with pytest.raises(DecodeError, match="not a mergedoc snapshot"):
        Doc.load(doc.encode_update())
    with pytest.raises(DecodeError, match="not a mergedoc update"):
        Doc(9).apply_update(doc.save())
    with pytest.raises(DecodeError, match="version"):
        Doc(9).apply_update(b"MDu\x02")
    with pytest.raises(DecodeError):
        Doc(9).apply_update(b"")
    with pytest.raises(TypeError):
        Doc(9).apply_update("a string")


def test_truncated_updates_are_rejected_and_leave_the_doc_usable():
    data = two_writer_doc().encode_update()
    target = Doc(9)
    for cut in range(len(data)):
        with pytest.raises(DecodeError):
            target.apply_update(data[:cut])
    assert target.to_json() == {}
    target.apply_update(data)
    assert target.save() == two_writer_doc().save()


def test_random_corruption_never_escapes_as_an_unexpected_exception():
    """Fuzz: flipped, inserted and removed bytes may only raise our two errors."""
    source = two_writer_doc()
    data = source.encode_update()
    rng = random.Random(1234)
    rejected = 0
    for _ in range(4000):
        damaged = bytearray(data)
        for _ in range(rng.randint(1, 3)):
            action = rng.random()
            at = rng.randrange(len(damaged))
            if action < 0.6:
                damaged[at] = rng.randrange(256)
            elif action < 0.8:
                del damaged[at]
            else:
                damaged.insert(at, rng.randrange(256))
        target = Doc(9)
        try:
            target.apply_update(bytes(damaged))
        except (DecodeError, UpdateError):
            rejected += 1
        target.check()  # whatever was accepted must leave a consistent document
        target.save()
    assert rejected > 1000


def _update(records: bytes, count: int, rid: int = 1, start: int = 0) -> bytes:
    w = Writer()
    w.raw(MAGIC_UPDATE)
    w.uint(1)
    w.uint(rid)
    w.uint(1)  # one section
    w.uint(0)
    w.uint(start)
    w.uint(count)
    w.raw(records)
    w.uint(0)  # no deletions
    return w.getvalue()


def _select_text(name: str = "text") -> bytes:
    w = Writer()
    w.byte(R_CONTAINER | 0x08)
    w.byte(0)
    w.text(name)
    return w.getvalue()


def test_hand_built_update_is_accepted():
    rec = _select_text() + bytes([R_TEXT | 0x10 | 0x40 | 0x80]) + b"\x02hi"
    doc = Doc(9)
    doc.apply_update(_update(rec, 2))
    assert str(doc.get_text()) == "hi"


@pytest.mark.parametrize(
    "records, count, message",
    [
        (bytes([R_TEXT | 0x10 | 0x40 | 0x80]) + b"\x02hi", 1, "before any container"),
        (_select_text() + bytes([R_TEXT | 0x08]) + b"\x02hi", 2, "continuation"),
        (_select_text() + bytes([R_TEXT | 0x40]) + b"\x02hi", 2, "left child of the list start"),
        (_select_text() + bytes([R_TEXT | 0x10 | 0x40 | 0x80]) + b"\x00", 2, "run length"),
        (_select_text() + bytes([R_TEXT | 0x10 | 0x80, 0x00]) + b"\x01x", 2, "itself"),
        (
            _select_text() + bytes([R_TEXT | 0x10 | 0x80, 0x0B, 0x00]) + b"\x01x",
            2,
            "not in the table",
        ),
        (_select_text() + bytes([7]), 2, "unknown record kind"),
        (bytes([R_CONTAINER | 0x08, 9]) + b"\x01x", 1, "unknown container kind"),
        (_select_text() + bytes([R_MAPSET | 0x10]), 2, "bad flags"),
    ],
)
def test_malformed_records_are_rejected(records, count, message):
    with pytest.raises(DecodeError, match=message):
        Doc(9).apply_update(_update(records, count))


def test_item_sent_to_the_wrong_kind_of_container():
    w = Writer()
    w.raw(_select_text("shared"))
    w.byte(R_INC)  # a counter increment aimed at a text
    w.sint(1)
    with pytest.raises(UpdateError, match="wrong type"):
        Doc(9).apply_update(_update(w.getvalue(), 2))


def test_deleting_something_that_cannot_be_deleted():
    doc = Doc(1)
    doc.get_counter().increment()
    w = Writer()
    w.raw(MAGIC_UPDATE)
    w.uint(1)
    w.uint(1)
    w.uint(0)  # no item sections
    w.uint(1)  # one deletion section
    w.uint(0)
    w.uint(1)
    w.uint(0)
    w.uint(1)  # delete item (1, 0), which is a counter increment
    with pytest.raises(UpdateError, match="cannot be deleted"):
        doc.apply_update(w.getvalue())
    assert doc.get_counter().value == 1


def test_absurd_counts_do_not_allocate():
    w = Writer()
    w.raw(MAGIC_UPDATE)
    w.uint(2**40)  # claims a trillion replicas in a 9-byte message
    with pytest.raises(DecodeError, match="count"):
        Doc(9).apply_update(w.getvalue())


def test_deletion_of_items_that_never_arrive_is_harmless():
    doc = Doc(1)
    w = Writer()
    w.raw(MAGIC_UPDATE)
    w.uint(1)
    w.uint(77)
    w.uint(0)
    w.uint(1)
    w.uint(0)
    w.uint(1)
    w.uint(0)
    w.uint(2**60)  # a range of 2**60 IDs must not be walked one by one
    doc.apply_update(w.getvalue())
    assert doc.to_json() == {}


def test_save_file_and_load_file(tmp_path):
    doc = two_writer_doc()
    path = tmp_path / "doc.mdoc"
    size = doc.save_file(str(path))
    assert size == path.stat().st_size
    doc.get_text().append("v2")
    doc.save_file(str(path))  # overwriting an existing file works
    assert Doc.load_file(str(path)).to_json() == doc.to_json()
    assert [p.name for p in tmp_path.iterdir()] == ["doc.mdoc"]  # no temp file left behind


def test_load_file_errors(tmp_path):
    with pytest.raises(FileNotFoundError):
        Doc.load_file(str(tmp_path / "missing.mdoc"))
    with pytest.raises(IsADirectoryError):
        Doc.load_file(str(tmp_path))
    empty = tmp_path / "empty.mdoc"
    empty.write_bytes(b"")
    with pytest.raises(DecodeError):
        Doc.load_file(str(empty))
    text = tmp_path / "notes.txt"
    text.write_text("just some notes\r\n", encoding="utf-8")
    with pytest.raises(DecodeError, match="not a mergedoc snapshot"):
        Doc.load_file(str(text))


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX permission bits; not meaningful on Windows or as root",
)
def test_save_into_a_read_only_folder_fails_cleanly(tmp_path):
    folder = tmp_path / "locked"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            Doc(1).save_file(str(folder / "doc.mdoc"))
    finally:
        folder.chmod(0o700)
    assert list(folder.iterdir()) == []
