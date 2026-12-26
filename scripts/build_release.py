"""Build Silica from an explicit public file list. This script has no upload or git operation."""

from __future__ import annotations

import argparse
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import tomllib
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "scripts/release-files.txt"
BUNDLE = "maibot_mcp/_release/silica-source.zip"
TOP = frozenset({
    ".gitattributes", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md",
    ".github/workflows/ci.yml", ".github/ISSUE_TEMPLATE/config.yml",
    ".github/ISSUE_TEMPLATE/bug.yml", ".github/ISSUE_TEMPLATE/feature.yml",
    ".github/pull_request_template.md",
    ".gitignore", "README.md", "THIRD_PARTY_NOTICES.md", "LICENSE", "pyproject.toml",
    "uv.lock", "AGENTS.md", ".basedpyright/baseline.json", "webui-frontend/index.html",
    "webui-frontend/package.json", "webui-frontend/pnpm-lock.yaml", "webui-frontend/pnpm-workspace.yaml",
    "webui-frontend/tsconfig.json", "webui-frontend/vite.config.ts", MANIFEST,
    "src/maibot_mcp/memory/a_memorix/LICENSE", "src/maibot_mcp/memory/a_memorix/LICENSE-MAIBOT-GPL.md",
    "src/maibot_mcp/postprocess/typo_words.tsv", "src/maibot_mcp/postprocess/typo_words.LICENSE",
    "src/maibot_mcp/postprocess/typo_words.NOTICE", "src/maibot_mcp/webui/static/index.html",
    "src/maibot_mcp/webui/static/THIRD_PARTY_NOTICES.txt", "examples/config.example.toml",
})
SCOPE = {
    "src/maibot_mcp/": (".py",),
    "src/maibot_mcp/webui/static/assets/": (".css", ".js"),
    "src/maibot_mcp/memory/prompts/": (".prompt",),
    "scripts/": (".py",),
    "tests/": (".py",),
    "webui-frontend/src/": (".ts", ".tsx", ".css"),
    "webui-frontend/tests/": (".cjs",),
    "LICENSES/": (".txt",),
    "docs/": (".md",),
}
PATTERNS = {
    "private key": re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----"),
    "access token": re.compile(r"(?<![\w-])(?:mbmcp_|mbui_|sk-|ghp_|github_pat_|AIza)[A-Za-z0-9_.-]{24,}"),
    "bearer": re.compile(r"(?i)\bBearer\s+[a-z0-9_./+-]{32,}"),
    "JWT": re.compile(r"eyJ[A-Za-z0-9_-]{14,}\.eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{10,}"),
    "private profile": re.compile(r"(?i)[A-Z]:[\\/]+Users[\\/]+(?!Public\b|<)[\w.-]+[\\/]"),
    "embedded client": re.compile(
        r"""(?i)_(?:CLIENT_SECRET|CLIENT_ID|HASH_SALT)\s*=\s*['"][\w./+-]{20,}"""
    ),
    "literal credential": re.compile(r"""(?i)\b(?:api_key|access_token|refresh_token|client_secret|http_token|ws_token)["']?\s*[:=]\s*['"][a-z0-9_./+-]{24,}['"]"""),
    "credential in URL": re.compile(r"""(?i)https?://[A-Za-z0-9_.+-]{3,}:[^/\s"'@]{5,}@"""),
}


def allowed(name: str) -> bool:
    path = PurePosixPath(name)
    if path.is_absolute() or path.as_posix() != name or "\\" in name or ":" in name or ".." in path.parts:
        return False
    # Installed plugins are distributed independently, even if accidentally listed.
    if name.startswith("src/maibot_mcp/plugins/"):
        return name == "src/maibot_mcp/plugins/__init__.py"
    if name.startswith("webui-frontend/src/plugins/"):
        return name == "webui-frontend/src/plugins/registry.ts"
    if name in TOP:
        return True
    if name.startswith("src/maibot_mcp/migration/"):
        return name in {"src/maibot_mcp/migration/__init__.py", "src/maibot_mcp/migration/guard.py"}
    if name == "tests/test_silica_migration.py":
        return False
    if any(p.startswith(".") or p.lower() in {"node_modules", "__pycache__", "_release", "snowluma"} for p in path.parts):
        return False
    return any(name.startswith(base) and name.endswith(suffixes) for base, suffixes in SCOPE.items())


SECRET_KEYS = {
    "token",
    "auth_token",
    "api_key",
    "access_token",
    "refresh_token",
    "http_token",
    "ws_token",
    "client_secret",
    "password",
}
ID_KEYS = {
    "allow_sessions",
    "clear_context_admin_users",
    "allow_chats",
    "allow_users",
    "allow_groups",
    "bot_qq",
    "ban_user_ids",
    "sessions",
    "item_id",
}


def private_values(root: Path) -> set[bytes]:
    # Read local data only. Never import the runtime or generate a configuration.
    values: set[bytes] = set()

    # Local native code is never a release input. Reject copies, including compiled UI text.
    extensions = root / ".silica-local/native_plugins"
    if extensions.exists():
        markers = extensions / "nonpublic.txt"
        if not markers.is_file() or markers.resolve() != markers:
            raise ValueError("Missing or redirected local extension publication rules")
        values.update(x.strip().encode() for x in markers.read_text("utf-8-sig").splitlines() if x.strip())
        if not values:
            raise ValueError("Empty local extension publication rules")

    def visit(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                visit(v, k)
        elif isinstance(value, list):
            for v in value:
                visit(v, key)
        elif isinstance(value, (str, int)):
            txt = str(value).strip()
            if (
                key in SECRET_KEYS
                and len(txt) >= 8
                and txt.lower() not in {"changeme", "your_api_key", "your-api-key", "password", "local_token"}
            ):
                values.add(txt.encode())
            elif key in {"masked_email", "account", "masked_account", "email"} and ("@" in txt or "***" in txt):
                values.add(txt.encode())
            elif (
                key in {"path", "server_python_path", "server_script_path", "server_gsv_root", "server_voices_config"}
                and len(txt) >= 10
            ):
                values.update(v.encode() for v in (txt, txt.replace("\\", "/"), txt.replace("\\", "\\\\")))
            elif key in ID_KEYS:
                values.update(re.findall(rb"(?<!\d)\d{6,}(?!\d)", txt.encode()))

    files = [root / "config/config.toml", root / "data/webui_auth.json", root / "data/learning_codex_pool.json"]
    files.extend(root.glob("data/plugins/*/data/config.toml"))
    for file in files:
        if file.is_file() and not file.is_symlink() and file.resolve().is_relative_to(root):
            parse = tomllib.loads if file.suffix == ".toml" else json.loads
            try:
                visit(parse(file.read_text("utf-8-sig")))
            except (ValueError, OSError) as exc:
                raise ValueError(f"Cannot read {file.name} for local checks") from exc
    return values


EXAMPLE = "examples/config.example.toml"


def check_example(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if (
                key in (SECRET_KEYS | ID_KEYS | {"allow_all_users", "allow_all_groups", "providers", "directories"})
                and item
            ):
                if key != "item_id" or item != "*":
                    raise ValueError(f"Personal setting not allowed in {EXAMPLE}: {key}")
            check_example(item)
    elif isinstance(value, list):
        for item in value:
            check_example(item)


def scan(name: str, blob: bytes, private: set[bytes] | None = None) -> None:
    if private:
        for needle in private:
            pos = blob.find(needle)
            if pos >= 0:
                line_number = 1 + blob.count(b"\n", 0, pos)
                raise ValueError(f"Blocked private value in {name} line {line_number}")
    text = blob.decode("utf-8-sig")
    if "\x00" in text:
        raise ValueError(f"Unexpected binary content in {name}")
    if name == EXAMPLE:
        check_example(tomllib.loads(text))
    for label, pattern in PATTERNS.items():
        match = pattern.search(text)
        if match:
            line = 1 + text.count("\n", 0, match.start())
            raise ValueError(f"Blocked {label} at {name} line {line}")


def collect(root: Path, names: list[str]) -> dict[str, bytes]:
    root = root.resolve(strict=True)
    entries: dict[str, bytes] = {}
    seen = set()
    private = private_values(root)
    for name in names:
        scan("release path", name.encode(), private)
        if not allowed(name) or name.casefold() in seen:
            raise ValueError(f"Unapproved or duplicate release path {name!r}")
        seen.add(name.casefold())
        item = root
        for part in PurePosixPath(name).parts:
            item = item / part
            if item.is_symlink() or item.is_junction():
                raise ValueError(f"Links forbidden in release path {name}")
        if not item.resolve(strict=True).is_relative_to(root) or not item.is_file():
            raise ValueError(f"Invalid release path {name}")
        blob = item.read_bytes()
        scan(name, blob, private)
        entries[name] = blob
    return entries


def archive(files: dict[str, bytes]) -> bytes:
    data = BytesIO()
    with ZipFile(data, "w") as z:
        for name in sorted(files):
            info = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            z.writestr(info, files[name], compress_type=ZIP_DEFLATED, compresslevel=9)
    return data.getvalue()


def snapshot() -> dict[str, bytes]:
    names = (ROOT / MANIFEST).read_text(encoding="utf-8-sig").splitlines()
    files = collect(ROOT, names)
    required = set(TOP)
    for folder in SCOPE:
        if not (ROOT / folder).is_dir():
            raise ValueError(f"Missing required directory {folder}")
        # Detect edits that would make the snapshot incomplete. Never automatically
        # add files discovered here, including files ignored by Git.
        for path in (ROOT / folder).rglob("*"):
            key = path.relative_to(ROOT).as_posix()
            if path.is_file() and allowed(key):
                required.add(key)
    missing = required - files.keys()
    if missing:
        raise ValueError(f"Review missing public paths in {MANIFEST}: {sorted(missing)}")
    if files[MANIFEST].decode("utf-8-sig").splitlines() != names:
        raise ValueError("Release manifest changed during collection")
    return files


def verify_wheel(wheel: Path, files: dict[str, bytes], source: bytes) -> None:
    wanted = {k.removeprefix("src/"): v for k, v in files.items() if k.startswith("src/maibot_mcp/")}
    wanted[BUNDLE] = source
    with ZipFile(wheel) as z:
        members = set(z.namelist())
        if len(members) != len(z.namelist()) or z.testzip():
            raise ValueError("Duplicate or corrupt wheel member")
        actual = {name for name in members if name.startswith("maibot_mcp/")}
        if actual != wanted.keys():
            raise ValueError(f"Wheel content mismatch {sorted(actual ^ wanted.keys())}")
        for name, blob in wanted.items():
            if z.read(name) != blob:
                raise ValueError(f"Wheel member differs from approved input {name}")
        metadata = {name.split("/")[0] for name in members - actual}
        if len(metadata) != 1 or not next(iter(metadata)).endswith(".dist-info"):
            raise ValueError("Unexpected non-package wheel contents")
        root = next(iter(metadata)) + "/"
        for member in members - actual:
            rel = member.removeprefix(root)
            if rel.startswith("licenses/"):
                key = rel.removeprefix("licenses/")
                if key not in files or z.read(member) != files[key]:
                    raise ValueError(f"Unexpected license contents {member}")
            elif rel not in {"METADATA", "RECORD", "WHEEL", "entry_points.txt", "top_level.txt"}:
                raise ValueError(f"Unexpected metadata {member}")
            scan(member, z.read(member))
        mandatory = tomllib.loads(files["pyproject.toml"].decode())["project"]["license-files"]
        for spec in mandatory:
            for match in (key for key in files if PurePosixPath(key).match(spec)):
                if root + "licenses/" + match not in members:
                    raise ValueError(f"Missing license in wheel {match}")


def write_verified(dest: Path, data: bytes) -> None:
    if dest.parent.is_symlink() or dest.parent.is_junction() or dest.is_symlink():
        raise ValueError("Release output cannot be a link")
    dest.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as temp:
        temp.write(data)
        temp.flush()
        os.fsync(temp.fileno())
    os.replace(temp.name, dest)
    if dest.read_bytes() != data:
        raise OSError("Release output verification failed")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build and verify local Silica artifacts. No publish step.")
    parser.add_argument("--source-only", action="store_true", help="Generate only the approved source package")
    parser.add_argument("--offline", action="store_true", help="Require an already populated uv cache")
    args = parser.parse_args()
    files = snapshot()
    source = archive(files)
    with ZipFile(BytesIO(source)) as z:
        if z.testzip() or {name: z.read(name) for name in z.namelist()} != files:
            raise ValueError("Source archive verification failed")
    out = ROOT / "dist"
    outputs = {"silica-source.zip": source}
    if not args.source_only:
        with tempfile.TemporaryDirectory(prefix="silica-build-") as tmp:
            stage = Path(tmp) / "public"
            for name, blob in {**files, "src/" + BUNDLE: source}.items():
                path = stage / name
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(blob)
            env = {**os.environ, "SOURCE_DATE_EPOCH": "315532800", "PYTHONDONTWRITEBYTECODE": "1"}
            cmd = ["uv", "build", "--wheel", "--no-sources"]
            if args.offline:
                cmd.append("--offline")
            subprocess.run(cmd, cwd=stage, env=env, check=True)
            wheel, = (stage / "dist").glob("*.whl")
            verify_wheel(wheel, files, source)
            outputs[wheel.name] = wheel.read_bytes()
    if snapshot() != files:
        raise ValueError("Source files changed while building. Rebuild before distribution.")
    manifest = {
        "artifacts": {k: sha256(v).hexdigest() for k, v in outputs.items()},
        "files": {k: sha256(v).hexdigest() for k, v in sorted(files.items())},
    }
    for name, blob in outputs.items():
        write_verified(out / name, blob)
    receipt = "source-manifest.json" if args.source_only else "release-manifest.json"
    write_verified(out / receipt, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode())
    write_verified(ROOT / "src" / BUNDLE, source)
    print(json.dumps({"public_file_count": len(files), "artifacts": manifest["artifacts"]}, indent=2))


if __name__ == "__main__":
    main()
