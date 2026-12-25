import io
import json

import pytest

from mergedoc import Doc
from mergedoc.editor import CommandError, Editor, digest
from mergedoc.net import EditorClient


@pytest.fixture
def editor():
    return Editor(EditorClient(1, doc=Doc(1)), "tester", jsonl=True)  # never connects


def test_insert_append_delete_show(editor):
    assert editor.execute("a Hello")["text"] == "Hello"
    assert editor.execute("i 0 >> ")["text"] == ">> Hello"
    assert editor.execute("a  world ")["text"] == ">> Hello world "  # spaces are kept
    assert editor.execute("d 0 3")["text"] == "Hello world "
    assert editor.execute("d 0")["text"] == "ello world "
    reply = editor.execute("show\r\n")  # a Windows line ending on the command
    assert reply["text"] == "ello world " and reply["online"] is False
    assert reply["digest"] == digest(editor.client.doc) and reply["pending"] == 0
    assert editor.execute("")["text"] == "ello world "


def test_escapes_and_unicode(editor):
    assert editor.execute("a line1\\nline2\\t😀")["text"] == "line1\nline2\t😀"


@pytest.mark.parametrize(
    "line, message",
    [
        ("i x text", "POS must be a whole number"),
        ("i -1 text", "must not be negative"),
        ("i 99 text", "past the end"),
        ("d 0", "past the end"),
        ("d", "usage: d POS"),
        ("d 1 2 3", "usage: d POS"),
        ("d 0 many", "COUNT must be a whole number"),
        ("save", "usage: save PATH"),
        ("frobnicate", "unknown command"),
    ],
)
def test_bad_commands_explain_themselves(editor, line, message):
    with pytest.raises(CommandError, match=message):
        editor.execute(line)


def test_quit_help_and_save(editor, tmp_path):
    assert editor.execute("quit") is None
    assert "commands:" in editor.execute("help")["message"]
    editor.execute("a persisted")
    path = tmp_path / "out.mdoc"
    assert "saved" in editor.execute(f"save {path}")["message"]
    assert Doc.load_file(str(path)).to_json() == {"text": "persisted"}
    with pytest.raises(CommandError, match="cannot write"):
        editor.execute(f"save {tmp_path / 'no-such-folder' / 'x.mdoc'}")


def test_on_without_a_relay_is_an_error_not_a_crash():
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    editor = Editor(EditorClient(port, doc=Doc(1)), "tester")
    with pytest.raises(CommandError, match="cannot reach the relay"):
        editor.execute("on")
    assert editor.execute("off")["online"] is False


def test_run_loop_speaks_json_lines(editor):
    stdin = io.StringIO("a hi\nbogus\nd 5\nshow\nquit\na never\n")
    stdout = io.StringIO()
    assert editor.run(stdin, stdout) == 0
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [r["ok"] for r in replies] == [True, False, False, True]
    assert replies[-1]["text"] == "hi"
    assert "unknown command" in replies[1]["error"]


def test_run_loop_human_output_and_end_of_input():
    editor = Editor(EditorClient(1, doc=Doc(1)), "sam")
    stdout = io.StringIO()
    editor.run(io.StringIO("a hi\nnope\n"), stdout)
    assert stdout.getvalue().splitlines() == [
        "[sam OFFLINE] 'hi'",
        "error: unknown command 'nope' (try: help)",
    ]
