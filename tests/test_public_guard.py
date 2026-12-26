"""Distribution defaults and local Git guard acceptance tests."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

import pytest
from pydantic_core import to_jsonable_python
from scripts import build_release as release

from maibot_mcp.core.config import AppConfig, ConfigManager, ModulesConfig
from maibot_mcp.source_extensions import setting_hooks

ROOT = Path(__file__).resolve().parents[1]


def test_public_defaults(tmp_path: Path) -> None:
    example = tomllib.loads((ROOT / "examples/config.example.toml").read_text("utf8"))
    # Only host fields belong in the published example. A developer's checkout
    # can also install extensions that declare their own defaults.
    assert set(example["modules"]) == set(ModulesConfig.model_fields)
    for key, hook in setting_hooks().items():
        assert key not in example["modules"]
        example["modules"][key] = to_jsonable_python(hook.validate(None), exclude_none=True)
    fresh = ConfigManager(tmp_path)
    assert (
        example
        == tomllib.loads(fresh.config_path.read_text("utf8"))
        == AppConfig().model_dump(mode="json", exclude_none=True)
    )
    assert fresh.config.server.webui_auth_enabled and fresh.config.server.mcp_enabled
    assert not fresh.config.onebot.enabled and not fresh.config.bridge.enabled
    assert (
        not fresh.config.onebot.bot_qq and not fresh.config.onebot.allow_users and not fresh.config.onebot.allow_groups
    )
    assert not fresh.collect_secrets()
    old = fresh.config
    old.personality.nickname = "OnlyHere"
    fresh.save_sync(old)
    assert ConfigManager(tmp_path).config.personality.nickname == "OnlyHere"
    assert "OnlyHere" not in (ROOT / "examples/config.example.toml").read_text("utf8")


def git(root: Path, *args: str, ok: bool = True) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0"
    )
    r = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=30,
    )
    msg = r.stdout.decode("utf8", "replace")
    assert (r.returncode == 0) == ok, msg
    return msg


def init(tmp_path: Path) -> Path:
    root = tmp_path / "repo with space"
    root.mkdir()
    git(root, "init", "-b", "main")
    (root / "scripts").mkdir()
    for file in (".gitignore", "scripts/git_guard.py", "scripts/build_release.py"):
        shutil.copyfile(ROOT / file, root / file)
    (root / "README.md").write_text("clean\n")
    (root / "scripts/release-files.txt").write_text(
        ".gitignore\nREADME.md\nscripts/build_release.py\nscripts/git_guard.py\nscripts/release-files.txt\n"
    )
    git(root, "add", ".")
    return root


def install(root: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    subprocess.run([sys.executable, "scripts/git_guard.py", "install"], cwd=root, env=env, timeout=20, check=True)


def test_git_checks_index_not_worktree(tmp_path: Path) -> None:
    root = init(tmp_path)
    install(root)
    install(root)
    git(root, "check-ignore", ".agents/hooks.json")
    git(root, "check-ignore", "my-instance/config/config.toml")
    git(root, "check-ignore", "another/data/webui_auth.json")
    git(root, "commit", "-m", "initial")
    secret = "sk-" + "z8" * 20
    md = root / "README.md"
    md.write_text(secret)
    git(root, "add", "README.md")
    md.write_text("already removed from disk")
    msg = git(root, "commit", "-m", "blocked", ok=False)
    assert "access token" in msg and secret not in msg
    git(root, "add", "README.md")
    md.write_text(secret)
    git(root, "commit", "-m", "clean staged bytes")
    git(root, "restore", "README.md")
    (root / "config").mkdir()
    local = "local-" + "u3" * 10
    (root / "config/config.toml").write_text(f'[onebot]\nhttp_token="{local}"\n')
    md.write_text(local)
    git(root, "add", "README.md")
    msg = git(root, "commit", "-m", "blocked", ok=False)
    assert "private value" in msg and local not in msg
    git(root, "restore", "--staged", "--worktree", "README.md")
    git(root, "add", "-f", "config/config.toml")
    assert "config/config.toml" in git(root, "commit", "-m", "private file", ok=False)
    with (root / "scripts/release-files.txt").open("a") as out:
        out.write("config/config.toml\n")
    git(root, "add", "scripts/release-files.txt")
    assert "config/config.toml" in git(root, "commit", "-m", "private even if listed", ok=False)


def test_private_examples_and_deletions(tmp_path: Path) -> None:
    for setting in ('http_token = "short"', 'allow_users = ["555"]', 'bot_qq = "777"'):
        with pytest.raises(ValueError, match="Personal setting"):
            release.scan(release.EXAMPLE, ("[onebot]\n" + setting).encode())
    with pytest.raises(ValueError, match="literal credential"):
        release.scan("sample.py", b'api_key = "' + b"q" * 32 + b'"')
    root = init(tmp_path)
    install(root)
    extra = root / "docs/sample.md"
    extra.parent.mkdir()
    extra.write_text("example")
    listing = root / release.MANIFEST
    old = listing.read_text()
    listing.write_text(old + "docs/sample.md\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "example")
    git(root, "rm", "docs/sample.md")
    assert "File removed or unstaged" in git(root, "commit", "-m", "delete", ok=False)
    listing.write_text(old)
    git(root, "add", release.MANIFEST)
    git(root, "commit", "-m", "delete example with its list entry")


def test_git_push_checks_history_and_tags(tmp_path: Path) -> None:
    root = init(tmp_path)
    install(root)
    dest = tmp_path / "local.git"
    git(tmp_path, "init", "--bare", str(dest))
    git(root, "remote", "add", "fixture", str(dest))
    git(root, "commit", "-m", "first")
    git(root, "tag", "-a", "v1", "-m", "version")
    git(root, "push", "fixture", "main", "v1")
    git(root, "push", "fixture", ":refs/tags/v1")
    secret = "ghp_" + "m4" * 16
    (root / "README.md").write_text(secret)
    git(root, "commit", "-am", "leaky", "--no-verify")
    git(root, "tag", "-a", "unsafe", "-m", "old")
    (root / "README.md").write_text("fixed")
    git(root, "commit", "-am", "clean again")
    for ref in ["main", "unsafe"]:
        msg = git(root, "push", "fixture", ref, ok=False)
        assert "access token" in msg and secret not in msg
    assert git(dest, "rev-parse", "refs/heads/main").strip() == git(root, "rev-parse", "HEAD~2").strip()
    git(root, "tag", "-a", "badmsg", "HEAD~2", "-m", secret)
    msg = git(root, "push", "fixture", "badmsg", ok=False)
    assert "access token" in msg and secret not in msg


def test_local_plugins_stay_local_even_if_copied(tmp_path: Path) -> None:
    repo = init(tmp_path)
    install(repo)
    plugin = repo / ".silica-local/native_plugins/demo"
    plugin.mkdir(parents=True)
    secret = "local_feature_example"
    (plugin / "__init__.py").write_text(secret)
    git(repo, "check-ignore", ".silica-local/native_plugins/demo/__init__.py")
    assert "publication rules" in git(repo, "commit", "-m", "missing marker file", ok=False)
    (plugin.parent / "nonpublic.txt").write_text(secret + "\n")
    git(repo, "commit", "-m", "clean")
    (repo / "README.md").write_text(secret)
    git(repo, "add", "README.md")
    assert "Blocked private value" in git(repo, "commit", "-m", "bad copy", ok=False)
    with pytest.raises(ValueError, match="Blocked private value"):
        release.collect(repo, ["README.md"])
