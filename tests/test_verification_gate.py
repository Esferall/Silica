"""Regression tests for the repository's verification commands. No bot services needed."""

from pathlib import Path
import subprocess
import sys

import pytest

from scripts import check, verify_turn


@pytest.fixture(autouse=True)
def _isolate_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(verify_turn, "CACHE", tmp_path / "cache")


def test_webui_requires_matching_output(tmp_path: Path) -> None:
    built, served = tmp_path / "built", tmp_path / "served"
    built.mkdir()
    served.mkdir()
    assert not check._matches_bundle(built, served)
    for folder in (built, served):
        (folder / "index.html").write_bytes(b"app.js")
    (built / "app.js").write_bytes(b"updated")
    assert not check._matches_bundle(built, served)
    (served / "app.js").write_bytes(b"stale")
    assert not check._matches_bundle(built, served)
    (served / "app.js").write_bytes(b"updated")
    assert check._matches_bundle(built, served)


@pytest.mark.parametrize("target", ["does-not-exist.py", "README.md", "src/maibot_mcp/core/win_process.py"])
def test_invalid_or_unmapped_target_cannot_pass(target: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "RUFF_EXE", Path(sys.executable))
    monkeypatch.setattr(check, "BASEDPYRIGHT_EXE", Path(sys.executable))
    monkeypatch.setattr(check, "_map_tests_for_targets", lambda targets: [])
    with pytest.raises(SystemExit) as exc:
        check.main(["--test", target])
    assert exc.value.code == 2


def test_failed_lint_survives_successful_type_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "RUFF_EXE", Path(sys.executable))
    monkeypatch.setattr(check, "BASEDPYRIGHT_EXE", Path(sys.executable))
    calls: list[str] = []

    def fake_step(label: str, cmd: list[str]) -> int:
        calls.append(label)
        return int(label == "ruff")

    monkeypatch.setattr(check, "_run_step", fake_step)
    verify_turn.record("python", {}, [], ["tests"])
    assert check.main(["--test", "scripts/check.py"]) == 1
    assert calls == ["ruff", "basedpyright"]
    assert not (verify_turn.CACHE / "python.json").exists()


def test_concurrent_change_invalidates_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check, "RUFF_EXE", Path(sys.executable))
    monkeypatch.setattr(check, "BASEDPYRIGHT_EXE", Path(sys.executable))
    monkeypatch.setattr(check, "_run_step", lambda label, cmd: 0)
    versions = iter([{"test.py": "old"}, {"test.py": "new"}])
    monkeypatch.setattr(check, "_snapshot", lambda: next(versions))
    assert check.main(["--test", "scripts/check.py"]) == 1


def test_passing_test_must_reach_requested_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise the real pytest hooks in a clean child process, not this test's own tracer.
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    test_file = tmp_path / "test_entry.py"
    test_file.write_text(
        "import pytest\n"
        "def entry():\n"
        "    return 42\n"
        "entry()\n"
        "def test_helper(): assert 42 == 42\n"
        "def test_entry(): assert entry() == 42\n"
        "def test_skip(): pytest.skip('unavailable')\n"
        "def test_failure(): assert entry() == 0\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "scripts.verify_tests", "--hit", f"{test_file}:3"]
    for cases, expected, marker in [
        (["test_helper"], 1, "NOT HIT"),
        (["test_entry"], 0, "::test_entry"),
        (["test_entry", "test_skip"], 1, "skipped/xfail=1"),
        (["test_failure"], 1, "NOT HIT"),
    ]:
        proc = subprocess.run(
            [*command, *(f"{test_file}::{name}" for name in cases)],
            cwd=check.ROOT, capture_output=True, text=True, timeout=30,
        )
        assert (proc.returncode, marker in proc.stdout) == (expected, True), (proc.stdout, proc.stderr)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k 'not test_helper'")
    proc = subprocess.run(
        [*command, f"{test_file}::test_entry", f"{test_file}::test_helper"],
        cwd=check.ROOT, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 1 and "deselected=1" in proc.stdout, (proc.stdout, proc.stderr)


def test_turn_reminder_requires_current_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify_turn, "ROOT", tmp_path)
    base = {"cwd": str(tmp_path), "conversationId": "local-test"}
    start = dict(base, hookEventName="PreInvocation", invocationNum=0)
    stop = dict(base, hookEventName="Stop", terminationReason="NO_TOOL_CALL")
    handle = verify_turn.handle
    handle(start)
    assert handle(stop)["decision"] == "allow"
    (tmp_path / "src").mkdir()
    target = tmp_path / "src/entry.py"
    target.write_bytes(b"x = 1")
    handle(dict(start, invocationNum=1))
    assert handle(stop)["decision"] == "continue"
    assert handle(dict(stop, continuationActive=True))["decision"] == "allow"
    assert handle(dict(stop, cwd=str(tmp_path / "data/agy_bridge"))) == {}
    assert handle(dict(stop, terminationReason="USER_CANCELED")) == {}
    files = verify_turn.snapshot("python")
    verify_turn.record("python", files, [], ["tests"])
    assert "--hit" in handle(stop)["reason"]
    verify_turn.record("python", files, ["src/entry.py:1"], ["tests"])
    assert handle(stop)["decision"] == "allow"
    target.write_bytes(b"x = 2")
    assert handle(stop)["decision"] == "continue"
    handle(start)
    (tmp_path / "webui-frontend").mkdir()
    (tmp_path / "webui-frontend/index.html").write_bytes(b"new")
    assert "--webui" in handle(stop)["reason"]
    verify_turn.record("webui", verify_turn.snapshot("webui"), [], [])
    assert handle(stop)["decision"] == "allow"
