import json
import socket
import subprocess
import sys

import pytest

from mergedoc import Doc, __version__
from mergedoc.cli import main


def run(capsys, *argv):
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_version(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"mergedoc {__version__}"


def test_no_command_prints_help_and_exits_2(capsys):
    code, out, _ = run(capsys)
    assert code == 2 and "COMMAND" in out


def test_sim_passes_and_reports_both_profiles(capsys):
    code, out, err = run(capsys, "sim", "--seeds", "15")
    assert code == 0 and err == ""
    assert "lossy" in out and "reorder" in out and "all checks passed" in out


def test_sim_json(capsys):
    code, out, _ = run(capsys, "sim", "--seeds", "5", "--profile", "lossy", "--json")
    report = json.loads(out)
    assert code == 0 and report["failed"] == 0
    assert list(report["profiles"]) == ["lossy"] and report["profiles"]["lossy"]["seeds"] == 5


def test_sim_with_a_planted_bug_exits_1_and_names_seeds(capsys):
    code, out, _ = run(capsys, "sim", "--seeds", "10", "--bug", "arrival-order")
    assert code == 1
    assert "CHECKS FAILED" in out and "seed 0:" in out


def test_sim_options_change_the_run(capsys):
    code, out, _ = run(
        capsys, "sim", "--seeds", "3", "--replicas", "5", "--steps", "50", "--first-seed", "9"
    )
    assert code == 0 and "3 stories" in out


@pytest.mark.parametrize(
    "argv",
    [
        ["sim", "--seeds", "0"],
        ["sim", "--seeds", "-3"],
        ["sim", "--seeds", "many"],
        ["sim", "--replicas", "1"],
        ["sim", "--replicas", "99"],
        ["sim", "--steps", "0"],
        ["sim", "--first-seed", "-1"],
        ["sim", "--profile", "calm"],
        ["mutants", "--max-seeds", "0"],
        ["interleave", "--sessions", "0"],
        ["bench", "--trace", "x.js", "--repeats", "0"],
        ["bench"],
        ["relay", "--port", "70000"],
        ["relay", "--port", "-1"],
        ["edit", "--port", "http"],
        ["demo", "--editors", "1"],
        ["demo", "--editors", "7"],
        ["fetch-trace", "--timeout", "0"],
        ["frobnicate"],
    ],
)
def test_invalid_arguments_exit_2_with_a_usage_line(capsys, argv):
    with pytest.raises(SystemExit) as exit_info:
        main(argv)
    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err and "Traceback" not in err


def test_unknown_bug_name(capsys):
    code, _, err = run(capsys, "sim", "--bug", "nope")
    assert code == 2 and "unknown bug 'nope'" in err and "arrival-order" in err


def test_mutants_gate_fails_when_a_bug_survives(capsys):
    # One seed is not enough to catch the rare plain-Fugue anomaly.
    code, out, _ = run(capsys, "mutants", "--max-seeds", "1")
    assert code == 1 and "8 of 9 planted bugs caught" in out and "NO" in out


def test_mutants_json_with_enough_seeds(capsys):
    code, out, _ = run(capsys, "mutants", "--max-seeds", "300", "--json")
    report = json.loads(out)
    assert code == 0 and report["survivors"] == 0 and len(report["mutants"]) == 9


def test_interleave(capsys):
    code, out, _ = run(capsys, "interleave", "--sessions", "150")
    assert code == 0
    assert "textbook RGA:        ['plums', 'bread'" in out and "fuguemax" in out
    code, out, _ = run(capsys, "interleave", "--sessions", "50", "--json")
    assert json.loads(out)["trials"]["fuguemax"]["backward"] == 0


def test_bench_text_and_json(capsys, trace_path, tmp_path):
    code, out, _ = run(capsys, "bench", "--trace", trace_path, "--repeats", "1", "--no-memory")
    assert code == 0 and "3,000 edits" in out and "check replay" in out
    saved = tmp_path / "result.json"
    code, out, _ = run(
        capsys, "bench", "--trace", trace_path, "--repeats", "1", "--json", "--out", str(saved)
    )
    assert code == 0 and json.loads(out)["ok"] is True
    assert json.loads(saved.read_text(encoding="utf-8"))["trace"]["edits"] == 3000
    code, out, _ = run(capsys, "bench", "--trace", trace_path, "--repeats", "1", "--out", "-")
    assert code == 0 and json.loads(out)["ok"] is True


def test_bench_input_errors(capsys, tmp_path):
    code, _, err = run(capsys, "bench", "--trace", str(tmp_path / "missing.js"))
    assert code == 2 and "trace file not found" in err and "fetch-trace" in err
    code, _, err = run(capsys, "bench", "--trace", str(tmp_path))
    assert code == 2 and "folder" in err
    bad = tmp_path / "bad.js"
    bad.write_text("this is not a trace\r\n", encoding="utf-8")
    code, _, err = run(capsys, "bench", "--trace", str(bad))
    assert code == 2 and "cannot use" in err
    binary = tmp_path / "binary.js"
    binary.write_bytes(b"\xff\xfe\xfd")
    code, _, err = run(capsys, "bench", "--trace", str(binary))
    assert code == 2 and err.count("\n") == 1
    empty = tmp_path / "empty.js"
    empty.write_text('const edits = [];\nconst finalText = "";\n', encoding="utf-8")
    code, _, err = run(capsys, "bench", "--trace", str(empty))
    assert code == 2 and "no edits" in err
    wild = tmp_path / "wild.js"
    wild.write_text('const edits = [[5, 0, "x"]];\nconst finalText = "x";\n', encoding="utf-8")
    code, _, err = run(capsys, "bench", "--trace", str(wild))
    assert code == 2 and "outside the text" in err


def test_bench_out_to_unwritable_place(capsys, trace_path, tmp_path):
    target = tmp_path / "no-such-folder" / "result.json"
    code, _, err = run(
        capsys,
        "bench",
        "--trace",
        trace_path,
        "--repeats",
        "1",
        "--no-memory",
        "--out",
        str(target),
    )
    assert code == 2 and "cannot write" in err


def test_inspect(capsys, tmp_path):
    doc = Doc(3)
    doc.get_text("notes").insert(0, "héllo 😀 " * 100)
    doc.get_text("notes").delete(0, 5)
    doc.get_map("meta").set("blob", b"\x01\x02")
    path = tmp_path / "doc.mdoc"
    doc.save_file(str(path))
    code, out, _ = run(capsys, "inspect", str(path))
    assert code == 0 and "1 replica(s)" in out and "(5 deleted)" in out and "notes:" in out
    code, out, _ = run(capsys, "inspect", str(path), "--json")
    info = json.loads(out)
    assert info["state_vector"] == {"3": 801}
    assert info["content"]["meta"] == {"blob": {"bytes": "0102"}}


def test_inspect_errors_are_one_line_on_stderr(capsys, tmp_path):
    code, out, err = run(capsys, "inspect", str(tmp_path / "missing.mdoc"))
    assert (code, out) == (2, "") and "file not found" in err
    code, _, err = run(capsys, "inspect", str(tmp_path))
    assert code == 2 and "folder" in err
    junk = tmp_path / "junk.mdoc"
    junk.write_bytes(b"MDs\x01 definitely not a snapshot")
    code, _, err = run(capsys, "inspect", str(junk))
    assert code == 2 and "checksum" in err and "Traceback" not in err


def test_relay_refuses_non_loopback_hosts(capsys):
    code, _, err = run(capsys, "relay", "--host", "0.0.0.0")
    assert code == 2 and "loopback" in err


def test_edit_without_a_relay_explains_what_to_do(capsys):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    code, _, err = run(capsys, "edit", "--port", str(port))
    assert code == 2 and "no relay is listening" in err and "--offline" in err


def test_fetch_trace_refuses_a_folder_and_reports_network_failure(capsys, tmp_path, monkeypatch):
    code, _, err = run(capsys, "fetch-trace", "--out", str(tmp_path))
    assert code == 2 and "folder" in err

    from mergedoc import trace

    def no_network(request, timeout):
        raise TimeoutError("timed out")

    monkeypatch.setattr(trace.urllib.request, "urlopen", no_network)
    monkeypatch.setattr(trace.time, "sleep", lambda seconds: None)
    code, _, err = run(capsys, "fetch-trace", "--out", str(tmp_path / "t.js"))
    assert code == 2 and "download failed" in err


def test_ctrl_c_exits_130(capsys, monkeypatch):
    from mergedoc import cli

    def interrupted(args):
        raise KeyboardInterrupt

    monkeypatch.setitem(cli.COMMANDS, "sim", interrupted)
    code, _, err = run(capsys, "sim")
    assert code == 130 and "interrupted" in err


@pytest.mark.tcp
def test_offline_editor_process_saves_and_reloads_its_file(tmp_path):
    path = str(tmp_path / "notes.mdoc")
    base = [sys.executable, "-m", "mergedoc", "edit", "--offline", "--jsonl", "--file", path]
    first = subprocess.run(
        base,
        input="a first session ☕\nquit\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert first.returncode == 0, first.stderr
    second = subprocess.run(
        base,
        input="a , second session\nshow\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout.splitlines()[-1])["text"] == "first session ☕, second session"
    assert len(Doc.load_file(path).state_vector()) == 2  # two sessions, two replica IDs


@pytest.mark.tcp
def test_demo_runs_real_processes_and_converges(capsys):
    code, out, err = run(capsys, "demo", "--editors", "3", "--json")
    result = json.loads(out)
    assert code == 0 and result["converged"] is True
    # "red " and "brown " were typed at the same spot while offline: either order
    # is fine (random replica IDs break the tie), mixing their letters is not.
    assert result["final_text"] in (
        "Look! The quick red brown fox jumps over the lazy cat. Twice.",
        "Look! The quick brown red fox jumps over the lazy cat. Twice.",
    )
    assert "byte-identical" in err
