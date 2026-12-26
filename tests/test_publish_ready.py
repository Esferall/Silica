"""Publication checks for the repository, installation and local source offer."""

from __future__ import annotations

from pathlib import Path
import tomllib

from fastapi.testclient import TestClient
import pytest

from maibot_mcp import __version__
from maibot_mcp.core.config import ConfigManager
from maibot_mcp.webui import console
from scripts import build_release as release


def test_public_tree_is_complete() -> None:
    names = (release.ROOT / release.MANIFEST).read_text("utf8").splitlines()
    assert all(release.allowed(name) for name in names)
    snapshot = {name: (release.ROOT / name).read_bytes() for name in names}
    assert set(snapshot) >= {
        ".gitattributes", ".github/workflows/ci.yml",
        ".github/ISSUE_TEMPLATE/bug.yml", ".github/ISSUE_TEMPLATE/feature.yml",
        ".github/ISSUE_TEMPLATE/config.yml", ".github/pull_request_template.md",
        "CHANGELOG.md", "SECURITY.md", "CONTRIBUTING.md",
    }
    assert b"eol=lf" in snapshot[".gitattributes"]
    assert not any(k.startswith("src/maibot_mcp/migration/") and not k.endswith(("/__init__.py", "/guard.py"))
                   for k in snapshot)
    project = tomllib.loads(snapshot["pyproject.toml"].decode())["project"]
    assert project["version"] == __version__
    assert "silica-migrate" not in project["scripts"]
    assert "silica-import-maibot" in project["scripts"]
    for path in (".github/workflows/extra.yml", ".github/private.env", ".agents/hooks.json",
                 "src/maibot_mcp/migration/extra.py", "tests/test_silica_migration.py"):
        assert not release.allowed(path)


@pytest.mark.parametrize("offline", [True, False])
def test_source_offer_tracks_generated_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offline: bool) -> None:
    target = tmp_path / "approved.zip"
    monkeypatch.setattr(console, "SOURCE_BUNDLE", target)
    cm = ConfigManager(tmp_path / "instance")
    with TestClient(console.create_console_app(cm, offline=offline)) as c:
        response = c.get("/api/about")
        assert response.status_code == 200
        assert response.json() == {"version": __version__, "source_available": False}
        assert response.headers["cache-control"] == "no-store"
        assert c.get("/api/config").status_code == 401
        assert c.get("/api/about", headers={"Host": "untrusted.invalid"}).status_code == 403
        assert c.get("/source").status_code == 503
        assert not target.exists()
        blob = release.archive({"LICENSE": b"fixture"})
        target.write_bytes(blob)
        assert c.get("/api/about").json()["source_available"] is True
        assert c.get("/source").content == blob
        target.unlink()
        assert c.get("/api/about").json()["source_available"] is False


def test_incomplete_install_does_not_create_an_empty_database(tmp_path: Path) -> None:
    marker = tmp_path / ".silica-local/transfer/state.json"
    marker.parent.mkdir(parents=True)
    marker.write_text('{"phase":"copying"}', encoding="utf8")
    with pytest.raises(RuntimeError, match="未完成"):
        ConfigManager(tmp_path)
    assert not (tmp_path / "config").exists()
    assert not (tmp_path / "data").exists()
