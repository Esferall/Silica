"""Unit and API tests for MaiBot Plugin Market integration and conservative three-state analyzer."""

from __future__ import annotations

from pathlib import Path
from typing import Dict

from fastapi import FastAPI

import httpx
import io
import json
import pytest
import tarfile

from maibot_mcp.plugin_market.compat_analyzer import (
    analyze_manifest_l1,
    merge_compatibility,
    scan_tarball_bytes,
)
from maibot_mcp.plugin_market.service import PluginMarketService
from maibot_mcp.plugin_market.sources import GitSource, MarketError, cnb_repository_name
from maibot_mcp.webui.plugin_market_router import create_plugin_market_router


def _make_tar_gz(files: Dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, content in files.items():
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def test_cnb_mirror_and_archive_urls() -> None:
    assert cnb_repository_name("Mai-with-u", "plugin-repo") == "plugin-repo"
    mirror_name = cnb_repository_name("Alcpare", "identity")
    assert mirror_name.startswith("p-alcpare--identity-")

    cnb = GitSource.select("cnb")
    assert (
        cnb.raw_url("Mai-with-u", "plugin-repo", "main", "plugin_details.json")
        == "https://cnb.cool/Mai-with-u/plugin-repo/-/git/raw/main/plugin_details.json"
    )
    assert cnb.archive_url("Alcpare", "identity", "1.2.0") == (
        f"https://cnb.cool/Mai-with-u/{mirror_name}/-/git/archive/1.2.0.tar.gz"
    )

    gh = GitSource.select("github")
    assert gh.archive_url("Alcpare", "identity", "v1.2.0") == "https://codeload.github.com/Alcpare/identity/tar.gz/v1.2.0"


def test_manifest_l1_conservative_rules() -> None:
    # M-02, M-03, M-04 are hard blockers
    reasons_pet, _ = analyze_manifest_l1(
        {"manifest_version": 2, "capabilities": ["desktop_pet.motion"]},
        has_usable_release=True,
    )
    assert [r["code"] for r in reasons_pet] == ["M-02"]

    reasons_reply, _ = analyze_manifest_l1(
        {"manifest_version": 2, "capabilities": ["maisaka.reply.generate", "statistics.local.summary"]},
        has_usable_release=True,
    )
    assert [r["code"] for r in reasons_reply] == ["M-03", "M-04"]

    # custom_pages + llm.generate + proactive must NOT be marked incompatible; they stay uncertain with objective tags
    reasons_unc, tags_unc = analyze_manifest_l1(
        {
            "manifest_version": 2,
            "capabilities": ["custom_pages", "llm.generate", "maisaka.proactive.trigger"],
        },
        has_usable_release=True,
    )
    assert reasons_unc == []
    assert "含插件专属页面" in tags_unc
    assert "需外部 LLM API" in tags_unc
    assert "含主动触发/上下文追加" in tags_unc

    merged = merge_compatibility(
        l1_reasons=reasons_unc,
        l1_tags=tags_unc,
        ast_entry=None,
        override_entry=None,
        current_version="1.0.0",
    )
    assert merged["status"] == "uncertain"
    assert merged["decision_source"] == "unscanned"
    assert "待点开详情扫源码" in merged["tags"]


def test_ast_tarball_scanner_layouts_and_test_exclusion() -> None:
    # 1. GitHub-style top-level wrapper folder + test file with `src.` import should NOT false-positive S-01
    clean_tar = _make_tar_gz(
        {
            "demo-plugin-1.0.0/plugin.py": (
                "from maibot_sdk import Plugin, Command\n"
                "class Demo(Plugin):\n"
                "    @Command('ping')\n"
                "    async def on_ping(self, ctx):\n"
                "        await ctx.call_capability('send.text', text='pong')\n"
            ),
            "demo-plugin-1.0.0/tests/test_demo.py": "from src.common.logger import get_logger\n",
        }
    )
    scan_clean = scan_tarball_bytes(clean_tar)
    assert scan_clean["scanned_file_count"] == 1
    assert scan_clean["reasons"] == []
    assert scan_clean["decorators"] == ["Command"]
    assert "仅含 @Command" in scan_clean["tags"]

    # Merging clean AST still yields conservative `uncertain` (zero false promises)
    merged_clean = merge_compatibility(
        l1_reasons=[],
        l1_tags=[],
        ast_entry=scan_clean,
        override_entry=None,
        current_version="1.0.0",
    )
    assert merged_clean["status"] == "uncertain"
    assert merged_clean["decision_source"] == "ast"

    # 2. CNB root layout with S-01 (`from src...`), S-02 (`before_model_request`), S-03 (`desktop_pet.speak`)
    blocked_tar = _make_tar_gz(
        {
            "plugin.py": (
                "from src.chat.message_receive import ChatStream\n"
                "from maibot_sdk import HookHandler\n"
                "@HookHandler('maisaka.replyer.before_model_request')\n"
                "async def bad_hook(ctx):\n"
                "    await ctx.call_capability('desktop_pet.speak')\n"
            ),
        }
    )
    scan_blocked = scan_tarball_bytes(blocked_tar)
    codes = {r["code"] for r in scan_blocked["reasons"]}
    assert codes == {"S-01", "S-02", "S-03"}


@pytest.mark.asyncio
async def test_plugin_market_router_on_demand_scan_and_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    details_payload = [
        {
            "id": "market-alpha",
            "assets": {"icon_64": "icons/alpha.png"},
            "manifest": {
                "manifest_version": 2,
                "id": "demo.alpha",
                "name": "Alpha Clean",
                "version": "1.2.0",
                "description": "Clean command plugin with custom page",
                "author": {"name": "Alice", "url": ""},
                "license": "MIT",
                "urls": {"repository": "https://github.com/alice/alpha"},
                "categories": ["工具"],
                "keywords": ["utility"],
                "capabilities": ["send.text", "custom_pages"],
            },
        },
        {
            "id": "market-beta",
            "manifest": {
                "manifest_version": 2,
                "id": "demo.beta",
                "name": "Beta Pet",
                "version": "0.5.0",
                "description": "Desktop pet plugin",
                "author": {"name": "Bob", "url": ""},
                "license": "MIT",
                "urls": {"repository": "https://github.com/bob/beta"},
                "categories": ["娱乐"],
                "capabilities": ["desktop_pet.dance"],
            },
        },
        {
            "id": "market-gamma",
            "manifest": {
                "manifest_version": 2,
                "id": "demo.gamma",
                "name": "Gamma Hidden Hook",
                "version": "2.0.0",
                "description": "Looks clean in manifest, subscribes raw model hook in source",
                "author": {"name": "Carol", "url": ""},
                "license": "MIT",
                "urls": {"repository": "https://github.com/carol/gamma"},
                "categories": ["工具"],
                "capabilities": ["send.text"],
            },
        },
    ]

    commit_sha = "a" * 40
    versions_payload = {
        "schema_version": 1,
        "plugins": [
            {
                "id": "market-alpha",
                "manifest_id": "demo.alpha",
                "repositoryUrl": "https://github.com/alice/alpha",
                "mode": "releases",
                "versions": [
                    {
                        "version": "1.2.0",
                        "tag": "v1.2.0",
                        "commit": commit_sha,
                        "prerelease": False,
                        "yanked": False,
                        "manifest": details_payload[0]["manifest"],
                    }
                ],
            },
            {
                "id": "market-beta",
                "manifest_id": "demo.beta",
                "repositoryUrl": "https://github.com/bob/beta",
                "mode": "branch",
                "versions": [],
            },
            {
                "id": "market-gamma",
                "manifest_id": "demo.gamma",
                "repositoryUrl": "https://github.com/carol/gamma",
                "mode": "branch",
                "versions": [],
            },
        ],
    }

    stats_payload = {
        "success": True,
        "stats": {
            "demo.alpha": {
                "plugin_id": "demo.alpha",
                "downloads": 120,
                "likes": 15,
                "dislikes": 0,
                "rating": 4.8,
                "rating_count": 10,
                "comment_count": 2,
            },
            "demo.gamma": {
                "plugin_id": "demo.gamma",
                "downloads": 300,
                "likes": 4,
                "dislikes": 1,
                "rating": 3.9,
                "rating_count": 5,
                "comment_count": 0,
            },
        },
    }

    alpha_tar = _make_tar_gz(
        {
            "plugin.py": (
                "from maibot_sdk import Command\n"
                "@Command('hello')\n"
                "async def hello(ctx):\n"
                "    pass\n"
            )
        }
    )
    gamma_tar = _make_tar_gz(
        {
            "plugin.py": (
                "from maibot_sdk import HookHandler\n"
                "@HookHandler('maisaka.replyer.after_response')\n"
                "async def intercept(ctx):\n"
                "    pass\n"
            )
        }
    )

    archive_fetches: list[str] = []

    def _fake_read_bytes(url: str, *, timeout: float = 12.0, max_bytes: int = 16777216) -> bytes:
        if url.endswith("/plugin_details.json"):
            return json.dumps(details_payload).encode("utf-8")
        if url.endswith("/plugin_versions.json"):
            return json.dumps(versions_payload).encode("utf-8")
        if url.endswith("/stats/summary"):
            return json.dumps(stats_payload).encode("utf-8")
        if url.endswith(".tar.gz") or "/tar.gz/" in url:
            archive_fetches.append(url)
            if "alice--alpha" in url or "alice/alpha" in url:
                return alpha_tar
            if "carol--gamma" in url or "carol/gamma" in url:
                return gamma_tar
        if url.endswith("/README.md"):
            return b"# Alpha Plugin\nHello Silica!"
        raise MarketError(404, f"Mock 404: {url}")

    monkeypatch.setattr(GitSource, "read_bytes", staticmethod(_fake_read_bytes))

    svc = PluginMarketService(tmp_path)
    app = FastAPI()
    app.include_router(create_plugin_market_router(market_service=svc))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        # 1. Initial list search must perform ZERO archive downloads (Option B on-demand only)
        r_list = await client.get("/api/plugin-market/search?sort_by=downloads")
        assert r_list.status_code == 200
        body = r_list.json()
        assert archive_fetches == []
        assert body["status_counts"] == {"all": 3, "uncertain": 2, "incompatible": 1, "verified": 0}
        # Sorted by downloads: demo.gamma (300) -> demo.alpha (120); demo.beta has no stats so omitted from stats sort
        assert [p["id"] for p in body["plugins"]] == ["demo.gamma", "demo.alpha"]

        # 2. Opening gamma detail triggers on-demand AST scan and flips gamma from uncertain -> incompatible (S-02)
        r_gamma = await client.get("/api/plugin-market/plugins/demo.gamma")
        assert r_gamma.status_code == 200
        gamma_plugin = r_gamma.json()["plugin"]
        assert len(archive_fetches) == 1
        assert gamma_plugin["compatibility"]["status"] == "incompatible"
        assert gamma_plugin["compatibility"]["reasons"][0]["code"] == "S-02"

        # Opening gamma a second time hits persistent cache with zero extra archive downloads
        r_gamma2 = await client.get("/api/plugin-market/plugins/demo.gamma")
        assert r_gamma2.status_code == 200
        assert len(archive_fetches) == 1

        # 3. Opening alpha detail scans AST and keeps conservative `uncertain`
        r_alpha = await client.get("/api/plugin-market/plugins/demo.alpha")
        assert r_alpha.status_code == 200
        alpha_plugin = r_alpha.json()["plugin"]
        assert alpha_plugin["compatibility"]["status"] == "uncertain"
        assert "含插件专属页面" in alpha_plugin["compatibility"]["tags"]
        assert "仅含 @Command" in alpha_plugin["compatibility"]["tags"]

        # 4. Manual override promotes alpha to `verified`, then reset restores `uncertain`
        r_ov = await client.put(
            "/api/plugin-market/overrides/demo.alpha",
            json={"status": "verified", "note": "实测命令响应正常", "tested_version": "1.1.0"},
        )
        assert r_ov.status_code == 200
        ov_plugin = r_ov.json()["plugin"]
        assert ov_plugin["compatibility"]["status"] == "verified"
        assert any("实测版本 v1.1.0" in t for t in ov_plugin["compatibility"]["tags"])

        r_list_after_ov = await client.get("/api/plugin-market/search")
        assert r_list_after_ov.json()["status_counts"] == {
            "all": 3,
            "uncertain": 0,
            "incompatible": 2,
            "verified": 1,
        }

        r_del_ov = await client.delete("/api/plugin-market/overrides/demo.alpha")
        assert r_del_ov.status_code == 200
        assert r_del_ov.json()["plugin"]["compatibility"]["status"] == "uncertain"

        # 5. README endpoint and settings switch
        r_readme = await client.get("/api/plugin-market/plugins/demo.alpha/readme")
        assert r_readme.status_code == 200
        assert "Hello Silica!" in r_readme.json()["content"]

        r_settings = await client.put(
            "/api/plugin-market/settings",
            json={"information_source": "github", "download_source": "cnb"},
        )
        assert r_settings.status_code == 200
        assert r_settings.json()["information_source"] == "github"
