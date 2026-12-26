"""Run static checks, optionally with pytest evidence or a WebUI build comparison."""

from __future__ import annotations

from pathlib import Path
from typing import List, Sequence, Set

import argparse
import shutil
import subprocess
import sys
import tempfile

if __package__:
    from . import verify_turn
else:
    import verify_turn

ROOT = Path(__file__).resolve().parents[1]
VENV_SCRIPTS = ROOT / ".venv" / "Scripts"
PYTHON_EXE = VENV_SCRIPTS / "python.exe"
RUFF_EXE = VENV_SCRIPTS / "ruff.exe"
BASEDPYRIGHT_EXE = VENV_SCRIPTS / "basedpyright.exe"
EXCLUDED_PARTS = ("src/maibot_mcp/memory/a_memorix",)


def _is_excluded(rel_posix: str) -> bool:
    norm = rel_posix.strip().lstrip("./").lower()
    return any(norm == ex or norm.startswith(ex + "/") for ex in EXCLUDED_PARTS)


def _normalize_py_targets(raw_paths: Sequence[str]) -> List[str]:
    targets: List[str] = []
    seen: Set[str] = set()
    for raw in raw_paths:
        p = Path(raw)
        if not p.is_absolute():
            p = (ROOT / p).resolve()
        else:
            p = p.resolve()
        try:
            rel = p.relative_to(ROOT).as_posix()
        except ValueError:
            continue
        if _is_excluded(rel) or not p.exists() or (p.is_dir() and not any(p.rglob("*.py"))):
            continue
        if p.is_file() and p.suffix.lower() != ".py":
            continue
        if rel not in seen:
            seen.add(rel)
            targets.append(rel)
    return targets


def _git_changed_py_files() -> List[str]:
    res = subprocess.run(
        ["git", "-C", str(ROOT), "status", "--porcelain", "-z", "--no-renames", "-uall"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git status failed: {res.stderr.strip()}")
    paths: List[str] = []
    for line in res.stdout.split("\0"):
        if len(line) < 4:
            continue
        raw = line[3:]
        if raw.lower().endswith(".py"):
            if _is_excluded(raw) or not (ROOT / raw).is_file():
                print(f"[check] Outside static scope or removed: {raw}")
                continue
            paths.append(raw)
    return _normalize_py_targets(paths)


def _map_tests_for_targets(targets: Sequence[str]) -> List[str]:
    tests_dir = ROOT / "tests"
    if not tests_dir.is_dir():
        return []
    selected: Set[str] = set()
    all_tests = sorted(p.relative_to(ROOT).as_posix() for p in tests_dir.glob("test_*.py"))
    for rel in targets:
        if rel in {"scripts/check.py", "scripts/verify_tests.py", "scripts/verify_turn.py"}:
            selected.add("tests/test_verification_gate.py")
            continue
        if rel.startswith("tests/") and rel.endswith(".py"):
            selected.add(rel)
            continue
        parts = Path(rel).parts
        # e.g. src/maibot_mcp/bridge/runner.py -> keywords {"bridge", "runner"}
        keywords: Set[str] = set()
        if len(parts) >= 3 and parts[0] == "src" and parts[1] == "maibot_mcp":
            keywords.add(parts[2].replace(".py", "").lower())
            stem = Path(rel).stem.lower()
            if stem not in ("__init__", "service", "models", "utils", "manager", "client", "runner"):
                keywords.add(stem)
        for t in all_tests:
            t_low = Path(t).stem.lower()
            if any(kw and kw in t_low for kw in keywords):
                selected.add(t)
    return sorted(selected)


def _run_step(label: str, cmd: Sequence[str]) -> int:
    print(f"[check] {label}: {' '.join(cmd)}", flush=True)
    res = subprocess.run(cmd, cwd=str(ROOT))
    return int(res.returncode)


def _snapshot() -> dict[str, str]:
    return verify_turn.snapshot("python")


def _webui() -> int:
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm:
        print("[check] npm unavailable", file=sys.stderr)
        return 2
    before = verify_turn.snapshot("webui")
    with tempfile.TemporaryDirectory(prefix="maibot-webui-") as temp:
        rc = _run_step("temporary build", [npm, "--prefix", "webui-frontend", "run", "build", "--", "--outDir", temp])
        if rc:
            return rc
        built = Path(temp)
        if not _matches_bundle(built, ROOT / "src/maibot_mcp/webui/static"):
            return 1
    if before != verify_turn.snapshot("webui"):
        print("[check] WebUI inputs changed. Rerun verification.", file=sys.stderr)
        return 1
    verify_turn.record("webui", before, [], [])
    print("[check] WebUI typecheck, build and bundled files match. Browser interaction not tested.")
    return 0


def _matches_bundle(built: Path, served: Path) -> bool:
    if not (built / "index.html").is_file():
        print("[check] Missing build output", file=sys.stderr)
        return False
    for path in built.rglob("*"):
        if path.is_file():
            target = served / path.relative_to(built)
            if not target.is_file() or target.read_bytes() != path.read_bytes():
                print(f"[check] WebUI build differs from {target}", file=sys.stderr)
                return False
    return True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run ruff + basedpyright (+ optional pytest) gate for Silica.")
    parser.add_argument("paths", nargs="*", help="Specific .py files or directories to check.")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--changed", action="store_true", help="Check git-modified and untracked Python files.")
    scope.add_argument("--all", action="store_true", help="Check project Python sources, tests and verification tools.")
    scope.add_argument("--webui", action="store_true", help="Build in a temporary folder and compare bundled assets.")
    parser.add_argument("--test", action="store_true", help="Also run mapped pytest files (or full suite with --all).")
    parser.add_argument("--case", action="append", default=[], help="Select a pytest file or node ID. Repeatable.")
    parser.add_argument("--hit", action="append", default=[], help="Require a passing test to reach file:line.")
    args = parser.parse_args(list(argv) if argv is not None else None)
    run_tests = bool(args.test or args.case or args.hit)
    if args.webui or run_tests:
        verify_turn.invalidate("webui" if args.webui else "python")
    if args.webui:
        if args.paths or run_tests:
            parser.error("--webui runs separately from Python checks")
        return _webui()
    if args.paths and (args.changed or args.all):
        parser.error("Use paths or --changed/--all, not both")
    if args.all and args.case:
        parser.error("--case cannot narrow --all")
    for case in args.case:
        case_file = (ROOT / case.split("::", 1)[0]).resolve()
        if case.startswith("-") or not case_file.is_relative_to(ROOT / "tests") or not case_file.is_file():
            parser.error(f"Invalid test file or node ID: {case}")

    if not RUFF_EXE.is_file():
        print(f"[check] ERROR: ruff executable not found at {RUFF_EXE}", file=sys.stderr)
        return 2
    if not BASEDPYRIGHT_EXE.is_file():
        print(f"[check] ERROR: basedpyright executable not found at {BASEDPYRIGHT_EXE}", file=sys.stderr)
        return 2

    if args.all:
        targets = ["src/maibot_mcp", "tests", "scripts/check.py", "scripts/verify_tests.py", "scripts/verify_turn.py"]
        print(f"[check] Static exclusions: {EXCLUDED_PARTS}")
    elif args.paths:
        invalid = [raw for raw in args.paths if not _normalize_py_targets([raw])]
        if invalid:
            parser.error(f"Missing, excluded or invalid Python targets: {invalid}")
        targets = _normalize_py_targets(args.paths)
    else:
        targets = _git_changed_py_files()

    if not targets:
        print("[check] No eligible Python targets to check.")
        return 2 if run_tests else 0

    cases = list(args.case)
    if run_tests and not cases:
        if args.all:
            cases = ["tests"]
        else:
            for target in targets:
                mapped = _map_tests_for_targets([target])
                if not mapped:
                    parser.error(f"No mapped tests for {target}. Specify --case tests/test_x.py[::test_name].")
                cases.extend(mapped)
            cases = sorted(set(cases))
    before = _snapshot() if run_tests else {}

    rc_ruff = _run_step("ruff", [str(RUFF_EXE), "check", *targets])
    # Keep the baseline read-only, while still failing on every new error.
    rc_bp = _run_step(
        "basedpyright",
        [
            str(BASEDPYRIGHT_EXE),
            "--baselinemode=discard",
            "--project",
            str(ROOT),
            "--pythonpath",
            str(PYTHON_EXE),
            "--level",
            "error",
            *targets,
        ],
    )
    if rc_ruff or rc_bp:
        print(f"[check] FAILED (ruff={rc_ruff}, basedpyright={rc_bp}, pytest=not run)", file=sys.stderr)
        return 1
    if not run_tests:
        print("[check] Static checks passed. Pytest not run.")
        return 0
    hits = [arg for value in args.hit for arg in ("--hit", value)]
    rc = _run_step("pytest", [str(PYTHON_EXE), "-m", "scripts.verify_tests", *hits, *cases])
    if rc:
        print(f"[check] Test verification failed (exit={rc})", file=sys.stderr)
        return rc
    after = _snapshot()
    if before != after:
        changed = [p for p in before.keys() | after.keys() if before.get(p) != after.get(p)]
        print(f"[check] Inputs changed during verification. Rerun after edits: {changed}", file=sys.stderr)
        return 1
    verify_turn.record("python", before, args.hit, cases)
    scope_label = "tests/ suite" if args.all else "selected tests"
    print(f"[check] Static checks + {scope_label} passed. Required lines: {len(args.hit)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
