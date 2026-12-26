"""Release boundary tests. No credentials, user content or working-tree ZIPs can be published."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.webui import console
from scripts import build_release as release


def test_only_prebuilt_source_offered_and_never_arbitrary_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cm = ConfigManager(tmp_path)
    source = tmp_path / "approved.zip"
    monkeypatch.setattr(console, "SOURCE_BUNDLE", source)
    (cm.data_dir / "auth.json").write_text('{"token":"do-not-ship"}', encoding="utf8")
    app = console.create_offline_app(cm)
    with TestClient(app) as client:
        assert client.get("/source").status_code == 503
        assert not source.exists()
        with ZipFile(source, "w") as z:
            z.writestr("LICENSE", "approved")
        r = client.get("/source", params={"path": str(cm.data_dir / "auth.json")})
        assert r.status_code == 200
        assert r.headers["content-type"] == "application/zip"
        assert "attachment" in r.headers["content-disposition"]
        assert r.content == source.read_bytes()
        assert b"do-not-ship" not in r.content
        assert client.get("/source", headers={"Host": "external.invalid"}).status_code == 403


def test_release_reproducible_explicit_scope_and_no_private_data(tmp_path: Path) -> None:
    tree = tmp_path / "dev"
    files = {"README.md": b"demo", "src/maibot_mcp/demo.py": b"pass\n", "LICENSE": b"sample"}
    for name, blob in {**files, "src/maibot_mcp/debug.py": b"private", "data/app.sqlite3": b"private",
                       ".silica-local/record.md": b"private", "config/config.toml": b'[onebot]\nhttp_token="demo-only-private"'}.items():
        p = tree / name
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_bytes(blob)
    snapshot = release.collect(tree, list(files))
    assert snapshot == files
    (tree / "README.md").write_bytes(b"demo-only-private")
    with pytest.raises(ValueError, match="private value"):
        release.collect(tree, list(files))
    (tree / "README.md").write_bytes(files["README.md"])
    data = release.archive(snapshot)
    assert data == release.archive(dict(reversed(list(files.items()))))
    with ZipFile(BytesIO(data)) as bundle:
        assert {n: bundle.read(n) for n in bundle.namelist()} == files
    for blocked in ("data/app.sqlite3", ".silica-local/record.md", "config/config.toml",
                    "src/maibot_mcp/../../data/app.sqlite3", "src/maibot_mcp/auth.json",
                    ".env", "/absolute/path", "D:/data/example.py", "webui-frontend/node_modules/demo.js"):
        with pytest.raises(ValueError):
            release.collect(tree, [blocked])


def test_release_rejects_sensitive_values_even_in_allowlisted_source(tmp_path: Path) -> None:
    target = tmp_path / "README.md"
    for content in (
        "mbmcp_" + "A123" * 12, "mbui_" + "T123" * 8,
        "sk-" + "long" * 10, "-----BEGIN " + "PRIVATE KEY-----",
        "C:" + "\\Users\\some-real-profile\\auth.json",
        "SILICA_SAMPLE_CLIENT_" + 'SECRET = "' + "R" * 45 + '"',
    ):
        target.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError) as failure:
            release.collect(tmp_path, ["README.md"])
        assert content not in str(failure.value)


def test_core_release_excludes_installed_plugins_even_if_listed() -> None:
    assert release.allowed("src/maibot_mcp/plugins/__init__.py")
    assert release.allowed("webui-frontend/src/plugins/registry.ts")
    for path in (
        "src/maibot_mcp/plugins/sample.py",
        "src/maibot_mcp/plugins/sample/__init__.py",
        "webui-frontend/src/plugins/sample/index.tsx",
        ".silica-local/installed/plugins/sample.py",
        ".silica-local/native_plugins/sample/__init__.py",
    ):
        assert not release.allowed(path), path
