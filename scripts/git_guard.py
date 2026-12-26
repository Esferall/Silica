"""Check the staged snapshot or all commits reachable from Git's proposed updates."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import build_release as release

ROOT = release.ROOT
GIT = ["git", "--no-replace-objects"]
MARKER = "# Silica public file guard v1"
OID = re.compile(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})")


def git(*args: str) -> bytes:
    return subprocess.run([*GIT, *args], cwd=ROOT, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def install() -> None:
    if Path(os.fsdecode(git("rev-parse", "--show-toplevel").strip())).resolve() != ROOT:
        raise ValueError("Run the installer inside the Silica repository")
    path = Path(os.fsdecode(git("rev-parse", "--git-path", "hooks").strip()))
    hooks = (ROOT / path).resolve()
    common = Path(os.fsdecode(git("rev-parse", "--git-common-dir").strip()))
    if hooks != (ROOT / common).resolve() / "hooks":
        raise ValueError("Custom hooks directory detected; no hooks were replaced")
    hooks.mkdir(exist_ok=True)
    targets = [hooks / name for name in ("pre-commit", "pre-push")]
    for target in targets:
        if target.is_symlink() or (target.exists() and MARKER not in target.read_text("utf8").splitlines()):
            raise ValueError(f"Existing {target.name} hook retained; merge manually")
    python = shlex.quote(Path(sys.executable).as_posix())
    for target in targets:
        body = f"#!/bin/sh\n{MARKER}\nexec {python} -I -S scripts/git_guard.py {target.name}\n"
        target.write_text(body, encoding="utf8", newline="\n")
        target.chmod(target.stat().st_mode | stat.S_IXUSR)
    print("Silica pre-commit and pre-push installed locally")


@contextmanager
def objects() -> Iterator[subprocess.Popen[bytes]]:
    with subprocess.Popen(
        [*GIT, "cat-file", "--batch"],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            yield proc
        finally:
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            if proc.wait() != 0:
                raise ValueError("Git object reader failed")


class Guard:
    def __init__(self, proc: subprocess.Popen[bytes]):
        self.proc = proc
        self.secrets = release.private_values(ROOT)
        self.checked: set[bytes] = set()
        self.trees: set[bytes] = set()

    def read(self, oid: bytes) -> tuple[bytes, bytes]:
        if not OID.fullmatch(oid) or self.proc.stdin is None or self.proc.stdout is None:
            raise ValueError("Invalid object identifier")
        self.proc.stdin.write(oid + b"\n")
        self.proc.stdin.flush()
        header = self.proc.stdout.readline().split()
        if len(header) != 3 or header[0] != oid:
            raise ValueError("Incomplete Git history or missing object")
        size = int(header[2])
        data = self.proc.stdout.read(size)
        if len(data) != size or self.proc.stdout.read(1) != b"\n":
            raise ValueError("Incomplete Git object")
        return header[1], data

    def blob(self, oid: bytes) -> bytes:
        kind, data = self.read(oid)
        if kind != b"blob":
            raise ValueError("Non-file object in the public tree")
        return data

    def scan(self, label: str, data: bytes) -> None:
        release.scan(label, data, self.secrets)

    def snapshot(self, listing: bytes, index: bool = False) -> None:
        entries: dict[str, bytes] = {}
        for item in listing.split(b"\0"):
            if not item:
                continue
            info, raw = item.split(b"\t", 1)
            self.scan("file name", raw)
            name = raw.decode("utf8")
            first, second, third = info.split()
            if first not in (b"100644", b"100755") or (index and third != b"0"):
                raise ValueError(f"Not a regular resolved file: {name!r}")
            if not release.allowed(name) or name in entries:
                raise ValueError(f"Non-public path: {name!r}")
            entries[name] = second if index else third
        if release.MANIFEST not in entries:
            raise ValueError(f"Missing {release.MANIFEST}")
        manifest = self.blob(entries[release.MANIFEST])
        self.scan(release.MANIFEST, manifest)
        names = manifest.decode("utf-8-sig").splitlines()
        if len({n.casefold() for n in names}) != len(names):
            raise ValueError("Duplicate path in the public file list")
        removed = set(names) - entries.keys()
        if removed:
            raise ValueError(f"File removed or unstaged: {min(removed)!r}. Update and stage {release.MANIFEST} too.")
        added = entries.keys() - set(names)
        if added:
            raise ValueError(f"Unlisted file: {min(added)!r}. Review and stage {release.MANIFEST} too.")
        for name, oid in entries.items():
            if oid not in self.checked or name == release.EXAMPLE:
                self.scan(name, self.blob(oid))
                self.checked.add(oid)

    def push(self, updates: Iterator[bytes]) -> None:
        pending: list[bytes] = []
        for line in updates:
            _, oid, ref, _remote = line.split()
            if not OID.fullmatch(oid):
                raise ValueError("Invalid Git update")
            if not oid.strip(b"0"):
                continue  # deleting a ref sends no new objects
            if not ref.startswith((b"refs/heads/", b"refs/tags/")):
                raise ValueError("Only public branch and tag updates are supported")
            self.scan("ref name", ref)
            pending.append(oid)
        seen: set[bytes] = set()
        while pending:
            oid = pending.pop()
            if oid in seen:
                continue
            seen.add(oid)
            kind, raw = self.read(oid)
            if kind not in (b"commit", b"tag"):
                raise ValueError("A public ref must resolve to a commit")
            try:
                self.scan(kind.decode(), raw)
                header = raw.split(b"\n\n", 1)[0].splitlines()
                if kind == b"tag":
                    pending.append(header[0].removeprefix(b"object "))
                    continue
                # Follow actual parents, even on a first push or after a force update.
                pending.extend(row[7:] for row in header if row.startswith(b"parent "))
                tree = header[0].removeprefix(b"tree ")
                if not OID.fullmatch(tree):
                    raise ValueError("Malformed commit")
                if tree not in self.trees:
                    self.snapshot(git("ls-tree", "-rz", "--full-tree", tree.decode()))
                    self.trees.add(tree)
            except ValueError as exc:
                raise ValueError(f"{oid[:12].decode()}: {exc}") from exc


def main(action: str) -> int:
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    try:
        if action == "install":
            install()
            return 0
        with objects() as reader:
            guard = Guard(reader)
            if action == "pre-commit":
                guard.snapshot(git("ls-files", "--stage", "-z"), index=True)
            elif action == "pre-push":
                guard.push(iter(sys.stdin.buffer))
            else:
                raise ValueError("Use install, pre-commit or pre-push")
        print(f"Silica {action} OK")
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        detail = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(f"Silica {action} blocked: {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) == 2 else ""))
