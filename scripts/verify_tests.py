"""Run pytest with explicit evidence of which passing tests reached selected lines."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from types import CodeType

import pytest


class Evidence:
    def __init__(self, lines: set[tuple[Path, int]]) -> None:
        self.lines = lines
        self.files = {p for p, _ in lines}
        self.observed: set[tuple[Path, int]] = set()
        self.hits: dict[tuple[Path, int], str] = {}
        self.passed = self.skipped = self.deselected = 0
        self.paths: dict[str, Path] = {}

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self.deselected += len(items)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self, item: pytest.Item) -> None:
        # Do not credit module imports, collection or fixture setup.
        self.observed.clear()

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.skipped or hasattr(report, "wasxfail"):
            self.skipped += 1
        elif report.when == "call" and report.passed:
            self.passed += 1
            for key in self.observed:
                self.hits.setdefault(key, report.nodeid)

    def trace(self, code: CodeType, lineno: int) -> object:
        filename = code.co_filename
        if filename not in self.paths:
            path = Path(filename)
            self.paths[filename] = path.resolve() if path.is_absolute() else path
        path = self.paths[filename]
        if path not in self.files or (path, lineno) not in self.lines:
            return sys.monitoring.DISABLE
        self.observed.add((path, lineno))
        return None

    def verify(self, rc: int) -> int:
        for (path, line) in sorted(self.lines):
            print(f"[check] {path}:{line} -> {self.hits.get((path, line), 'NOT HIT')}")
        print(f"[check] passed={self.passed} skipped/xfail={self.skipped} deselected={self.deselected}")
        if rc:
            return rc
        return int(not self.passed or self.skipped > 0 or self.deselected > 0 or self.lines != self.hits.keys())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hit", action="append", default=[])
    parser.add_argument("cases", nargs="+")
    args = parser.parse_args()
    lines: set[tuple[Path, int]] = set()
    for target in args.hit:
        name, _, number = target.rpartition(":")
        if not name or not Path(name).is_file() or not number.isdecimal() or int(number) < 1:
            parser.error(f"Expected an existing file:line, got {target}")
        lines.add((Path(name).resolve(), int(number)))
    evidence = Evidence(lines)
    mon = sys.monitoring
    tool = mon.COVERAGE_ID
    if lines:
        if mon.get_tool(tool) is not None:
            parser.error("Coverage tracing already active. Run the line check separately.")
        mon.use_tool_id(tool, "verify_tests")
        mon.register_callback(tool, mon.events.LINE, evidence.trace)
        mon.set_events(tool, mon.events.LINE)
    try:
        rc = pytest.main(["-q", "-ra", *args.cases], plugins=[evidence])
    finally:
        if lines:
            mon.set_events(tool, 0)
            mon.register_callback(tool, mon.events.LINE, None)
            mon.free_tool_id(tool)
    return evidence.verify(rc)


if __name__ == "__main__":
    raise SystemExit(main())
