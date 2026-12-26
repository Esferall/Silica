"""Read-only MaiBot Plugin Market service with conservative compatibility tagging and manual overrides."""

from __future__ import annotations

from pathlib import Path
from threading import RLock
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

import json
import re
import time

from maibot_mcp.core.logging import get_logger

from .compat_analyzer import (
    analyze_manifest_l1,
    merge_compatibility,
    scan_tarball_bytes,
)
from .sources import (
    ARCHIVE_TIMEOUT_SECONDS,
    CATALOG_TTL_SECONDS,
    MARKET_BASE_URL,
    README_TTL_SECONDS,
    STATS_TTL_SECONDS,
    VERSIONS_TTL_SECONDS,
    GitSource,
    MarketError,
    MarketTTLCache,
    PluginSourceSettings,
    SourceId,
    atomic_write_json,
    parse_github_owner_repo,
)

logger = get_logger("plugin_market")

MarketSort = Literal[
    "name",
    "downloads",
    "likes",
    "rating",
    "downloads_growth_7d",
    "likes_growth_7d",
    "downloads_growth_30d",
    "likes_growth_30d",
]

PLUGIN_STATS_SORTS: Tuple[str, ...] = (
    "downloads",
    "likes",
    "rating",
    "downloads_growth_7d",
    "likes_growth_7d",
    "downloads_growth_30d",
    "likes_growth_30d",
)


class PluginReleaseItem(BaseModel):
    version: str = Field(pattern=r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
    tag: str = Field(min_length=1)
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    prerelease: bool
    yanked: bool = False
    manifest: Dict[str, Any]
    published_at: Optional[str] = None
    release_url: Optional[str] = None
    release_notes: str = ""


class PluginReleaseEntry(BaseModel):
    id: str
    manifest_id: Optional[str] = None
    repositoryUrl: str = Field(pattern=r"^https://github\.com/[\w.-]+/[\w.-]+/?$")
    mode: Literal["releases", "branch"]
    versions: List[PluginReleaseItem]
    sync_error: Optional[str] = None
    rejected_releases: List[Dict[str, str]] = Field(default_factory=list)


class PluginStatisticsRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    plugin_id: str = Field(strict=True, min_length=1)
    downloads: int = Field(strict=True, ge=0)
    likes: int = Field(strict=True, ge=0)
    dislikes: int = Field(strict=True, ge=0)
    rating: float = Field(strict=True, ge=0, le=5)
    rating_count: int = Field(strict=True, ge=0)
    comment_count: int = Field(strict=True, ge=0)


def _semver_tuple(version: str) -> Tuple[int, int, int]:
    parts = version.strip().split(".")
    if len(parts) != 3:
        return (0, 0, 0)
    try:
        return (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        return (0, 0, 0)


def _safe_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _str_list(val: Any) -> List[str]:
    if not isinstance(val, list):
        return []
    return [_safe_str(x) for x in val if _safe_str(x)]


def _resolve_icon_url(icon: str, target: GitSource) -> str:
    parsed = urlsplit(icon)
    if not parsed.scheme and not parsed.netloc:
        return target.raw_url("Mai-with-u", "plugin-repo", "main", icon)
    prefixes = {
        "raw.githubusercontent.com": "/Mai-with-u/plugin-repo/",
        "cnb.cool": "/Mai-with-u/plugin-repo/-/git/raw/",
    }
    prefix = prefixes.get(parsed.hostname)
    if prefix is None or not parsed.path.lower().startswith(prefix.lower()):
        return icon
    ref, sep, path = parsed.path[len(prefix) :].partition("/")
    if not ref or not sep or not path:
        return icon
    resolved_ref = "main" if target.id == "cnb" else unquote(ref)
    resolved = target.raw_url("Mai-with-u", "plugin-repo", resolved_ref, unquote(path))
    return urlsplit(resolved)._replace(query=parsed.query, fragment=parsed.fragment).geturl()


def _parse_release_entries(raw_text: str) -> Dict[str, PluginReleaseEntry]:
    try:
        payload = json.loads(raw_text)
    except ValueError as exc:
        raise MarketError(502, f"plugin_versions.json 格式无效: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != 1 or not isinstance(payload.get("plugins"), list):
        raise MarketError(502, "plugin_versions.json 顶层结构不符合 schema_version=1")

    entries: Dict[str, PluginReleaseEntry] = {}
    for raw_item in payload["plugins"]:
        try:
            entry = PluginReleaseEntry.model_validate(raw_item)
        except ValidationError as exc:
            logger.warning(f"跳过无效的插件版本索引条目: {exc}")
            continue
        entries[entry.id] = entry
    return entries


def _evaluate_release_entry(entry: Optional[PluginReleaseEntry]) -> Dict[str, Any]:
    if entry is None:
        return {
            "mode": "releases",
            "has_usable_release": False,
            "release_error": "插件尚未收录到版本索引",
            "recommended_version": None,
            "target_ref": "",
            "resolved_commit": "",
            "sync_error": "插件尚未收录到版本索引",
            "versions": [],
        }

    sorted_versions = sorted(entry.versions, key=lambda item: _semver_tuple(item.version), reverse=True)
    serialized_versions: List[Dict[str, Any]] = []
    recommended_release: Optional[PluginReleaseItem] = None
    fallback_non_yanked: Optional[PluginReleaseItem] = None

    for rel in sorted_versions:
        rel_mf_ver = _safe_int(rel.manifest.get("manifest_version"), 0)
        usable = (not rel.yanked) and (rel_mf_ver >= 2) and (not entry.sync_error)
        if usable:
            if fallback_non_yanked is None:
                fallback_non_yanked = rel
            if recommended_release is None and not rel.prerelease:
                recommended_release = rel
        serialized_versions.append(
            {
                "version": rel.version,
                "tag": rel.tag,
                "commit": rel.commit,
                "prerelease": rel.prerelease,
                "yanked": rel.yanked,
                "published_at": rel.published_at,
                "release_url": rel.release_url,
                "release_notes": rel.release_notes,
                "usable": usable,
            }
        )

    chosen = recommended_release or fallback_non_yanked
    if entry.mode == "branch":
        has_usable = not bool(entry.sync_error)
        err = f"版本同步失败: {entry.sync_error}" if entry.sync_error else ""
        return {
            "mode": "branch",
            "has_usable_release": has_usable,
            "release_error": err,
            "recommended_version": None,
            "target_ref": "main" if has_usable else "",
            "resolved_commit": "",
            "sync_error": entry.sync_error,
            "versions": serialized_versions,
        }

    if chosen is None:
        if entry.sync_error:
            err = f"版本同步失败: {entry.sync_error}"
        elif entry.versions and all(v.yanked for v in entry.versions):
            err = "所有已发布 Release 均已撤回 (yanked)"
        else:
            err = "暂无可用的正式 Release 版本"
        return {
            "mode": "releases",
            "has_usable_release": False,
            "release_error": err,
            "recommended_version": None,
            "target_ref": "",
            "resolved_commit": "",
            "sync_error": entry.sync_error,
            "versions": serialized_versions,
        }

    return {
        "mode": "releases",
        "has_usable_release": True,
        "release_error": "",
        "recommended_version": chosen.version,
        "target_ref": chosen.tag,
        "resolved_commit": chosen.commit,
        "chosen_manifest": chosen.manifest,
        "sync_error": entry.sync_error,
        "versions": serialized_versions,
    }


def _normalize_base_plugin(
    item: Dict[str, Any],
    release_info: Dict[str, Any],
    dl_source: GitSource,
) -> Optional[Dict[str, Any]]:
    chosen_manifest = release_info.get("chosen_manifest")
    manifest = chosen_manifest if isinstance(chosen_manifest, dict) else item.get("manifest")
    if not isinstance(manifest, dict):
        return None

    marketplace_id = _safe_str(item.get("id"))
    plugin_id = _safe_str(manifest.get("id")) or marketplace_id
    name = _safe_str(manifest.get("name"))
    version = _safe_str(manifest.get("version"))
    if not plugin_id or not name or not version:
        return None

    manifest_version = _safe_int(manifest.get("manifest_version"), 0)
    urls = manifest.get("urls") if isinstance(manifest.get("urls"), dict) else {}
    repository_url = _safe_str(manifest.get("repository_url") or urls.get("repository"))
    homepage_url = _safe_str(manifest.get("homepage_url") or urls.get("homepage"))
    author_raw = manifest.get("author") if isinstance(manifest.get("author"), dict) else {}
    i18n_raw = manifest.get("i18n") if isinstance(manifest.get("i18n"), dict) else {}
    icon_raw = _safe_str((item.get("assets") or {}).get("icon_64")) if isinstance(item.get("assets"), dict) else ""

    l1_reasons, l1_tags = analyze_manifest_l1(
        manifest,
        has_usable_release=bool(release_info["has_usable_release"]),
        release_error=_safe_str(release_info.get("release_error")),
    )

    clean_releases = {k: v for k, v in release_info.items() if k != "chosen_manifest"}

    return {
        "id": plugin_id,
        "marketplace_id": marketplace_id,
        "manifest_version": manifest_version,
        "name": name,
        "version": version,
        "description": _safe_str(manifest.get("description")),
        "author": {
            "name": _safe_str(author_raw.get("name")) or "Unknown",
            "url": _safe_str(author_raw.get("url")),
        },
        "license": _safe_str(manifest.get("license")) or "Unknown",
        "repository_url": repository_url,
        "homepage_url": homepage_url,
        "documentation_url": _safe_str(urls.get("documentation")),
        "issues_url": _safe_str(urls.get("issues")),
        "keywords": _str_list(manifest.get("keywords")),
        "categories": _str_list(manifest.get("categories")),
        "capabilities": _str_list(manifest.get("capabilities")),
        "dependencies": manifest.get("dependencies") if isinstance(manifest.get("dependencies"), list) else [],
        "host_application": manifest.get("host_application") if isinstance(manifest.get("host_application"), dict) else {},
        "sdk": manifest.get("sdk") if isinstance(manifest.get("sdk"), dict) else {},
        "default_locale": _safe_str(i18n_raw.get("default_locale")) or "zh-CN",
        "assets": {"icon_64": _resolve_icon_url(icon_raw, dl_source)} if icon_raw else None,
        "published_at": item.get("published_at"),
        "updated_at": item.get("updated_at"),
        "releases": clean_releases,
        "manifest": manifest,
        "_l1_reasons": l1_reasons,
        "_l1_tags": l1_tags,
    }


def _search_haystack(plugin: Dict[str, Any]) -> str:
    parts: List[str] = [
        _safe_str(plugin.get("id")),
        _safe_str(plugin.get("marketplace_id")),
        _safe_str(plugin.get("name")),
        _safe_str(plugin.get("description")),
        _safe_str(plugin.get("repository_url")),
        _safe_str(plugin["author"].get("name")),
        *plugin.get("keywords", []),
        *plugin.get("categories", []),
        *plugin.get("capabilities", []),
    ]
    compat = plugin.get("compatibility")
    if isinstance(compat, dict):
        parts.extend(_str_list(compat.get("tags")))
        for reason in compat.get("reasons") or []:
            if isinstance(reason, dict):
                parts.append(_safe_str(reason.get("code")))
                parts.append(_safe_str(reason.get("message")))
    return " ".join(p for p in parts if p).casefold()


def _sort_by_stats(plugins: List[Dict[str, Any]], sort_by: str) -> List[Dict[str, Any]]:
    if sort_by not in PLUGIN_STATS_SORTS:
        raise MarketError(400, f"不支持的排序字段: {sort_by}")
    growth = "_growth_" in sort_by
    field = sort_by.replace("_growth_", "_growth_rank_") if growth else sort_by
    if growth and plugins and not any(field in (p.get("stats") or {}) for p in plugins):
        raise MarketError(502, f"官方统计接口未提供榜单字段 {field}")
    candidates = [
        p
        for p in plugins
        if isinstance(p.get("stats"), dict)
        and isinstance(p["stats"].get(field), (int, float))
        and not isinstance(p["stats"][field], bool)
        and (not growth or p["stats"][field] > 0)
    ]
    return sorted(
        candidates,
        key=lambda p: (p["stats"][field] if growth else -p["stats"][field], p["id"]),
    )


class PluginMarketService:
    """Thread-safe service managing MaiBot market index, on-demand AST scan cache, and manual overrides."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()
        self.settings_path = self.data_dir / "plugin_market_settings.json"
        self.compat_cache_path = self.data_dir / "plugin_compat_cache.json"
        self.overrides_path = self.data_dir / "plugin_compat_overrides.json"

        self._lock = RLock()
        self._http_cache = MarketTTLCache()
        self._settings = self._load_settings_from_disk()
        self._compat_cache: Dict[str, Dict[str, Any]] = self._load_dict_file(self.compat_cache_path)
        self._overrides: Dict[str, Dict[str, Any]] = self._load_dict_file(self.overrides_path)

    @staticmethod
    def _load_dict_file(path: Path) -> Dict[str, Dict[str, Any]]:
        if not path.is_file():
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"配置文件顶层必须是 JSON 对象: {path}")
        return {str(k): v for k, v in raw.items() if isinstance(v, dict)}

    def _load_settings_from_disk(self) -> PluginSourceSettings:
        if not self.settings_path.is_file():
            return PluginSourceSettings()
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        return PluginSourceSettings.model_validate(raw)

    def get_settings_sync(self) -> Dict[str, Any]:
        with self._lock:
            current = self._settings.model_dump()
        return {
            **current,
            "sources": [
                {"id": "cnb", "name": "CNB 国内镜像源（推荐）"},
                {"id": "github", "name": "GitHub 官方源"},
            ],
        }

    def update_settings_sync(self, *, information_source: SourceId, download_source: SourceId) -> Dict[str, Any]:
        validated = PluginSourceSettings(
            information_source=information_source,
            download_source=download_source,
        )
        with self._lock:
            self._settings = validated
            atomic_write_json(self.settings_path, validated.model_dump())
            self._http_cache.clear()
        return self.get_settings_sync()

    def _ast_cache_key(self, plugin_id: str, target_ref: str) -> str:
        return f"{plugin_id}@{target_ref or 'none'}"

    def _decorate_plugin_sync(self, base_plugin: Dict[str, Any], *, include_manifest: bool = False) -> Dict[str, Any]:
        plugin_id = base_plugin["id"]
        target_ref = _safe_str(base_plugin["releases"].get("target_ref"))
        cache_key = self._ast_cache_key(plugin_id, target_ref)

        with self._lock:
            ast_entry = self._compat_cache.get(cache_key) if target_ref else None
            override_entry = self._overrides.get(plugin_id)

        compat = merge_compatibility(
            l1_reasons=base_plugin["_l1_reasons"],
            l1_tags=base_plugin["_l1_tags"],
            ast_entry=ast_entry,
            override_entry=override_entry,
            current_version=base_plugin["version"],
        )

        excluded = {"_l1_reasons", "_l1_tags"}
        if not include_manifest:
            excluded.add("manifest")
            excluded.add("releases")
        result = {k: v for k, v in base_plugin.items() if k not in excluded}
        if not include_manifest:
            result["release_summary"] = {
                "mode": base_plugin["releases"]["mode"],
                "recommended_version": base_plugin["releases"]["recommended_version"],
                "target_ref": target_ref,
            }
        result["compatibility"] = compat
        return result

    def _load_base_catalog_sync(self, *, force_refresh: bool = False) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        with self._lock:
            settings = self._settings
        info_git = GitSource.select(settings.information_source)
        dl_git = GitSource.select(settings.download_source)

        details_url = info_git.raw_url("Mai-with-u", "plugin-repo", "main", "plugin_details.json")
        versions_url = info_git.raw_url("Mai-with-u", "plugin-repo", "main", "plugin_versions.json")

        details_text, details_cache_state = self._http_cache.get(
            f"details:{details_url}",
            lambda: GitSource.read_text(details_url),
            CATALOG_TTL_SECONDS,
            force_refresh=force_refresh,
        )
        versions_text, versions_cache_state = self._http_cache.get(
            f"versions:{versions_url}",
            lambda: GitSource.read_text(versions_url),
            VERSIONS_TTL_SECONDS,
            force_refresh=force_refresh,
        )

        def _build_normalized() -> List[Dict[str, Any]]:
            try:
                raw_items = json.loads(details_text)
            except ValueError as exc:
                raise MarketError(502, f"plugin_details.json 格式无效: {exc}") from exc
            if not isinstance(raw_items, list):
                raise MarketError(502, "plugin_details.json 顶层不是数组")

            release_entries = _parse_release_entries(versions_text)
            records: Dict[str, Dict[str, Any]] = {
                str(item["id"]): item for item in raw_items if isinstance(item, dict) and item.get("id")
            }

            # Keep plugins whose branch manifest was outdated if a valid release manifest exists in plugin_versions.json
            for entry_id, entry in release_entries.items():
                existing = records.get(entry_id)
                existing_mf = existing.get("manifest") if isinstance(existing, dict) else None
                if not isinstance(existing_mf, dict) or _safe_int(existing_mf.get("manifest_version"), 0) < 2:
                    rel_eval = _evaluate_release_entry(entry)
                    chosen_mf = rel_eval.get("chosen_manifest")
                    if isinstance(chosen_mf, dict):
                        records[entry_id] = {**(existing or {}), "id": entry_id, "manifest": chosen_mf}

            normalized_list: List[Dict[str, Any]] = []
            for m_id, raw_item in records.items():
                rel_eval = _evaluate_release_entry(release_entries.get(m_id))
                norm = _normalize_base_plugin(raw_item, rel_eval, dl_git)
                if norm is not None:
                    normalized_list.append(norm)
            return normalized_list

        catalog_key = f"parsed_catalog:{settings.information_source}:{settings.download_source}"
        if force_refresh or details_cache_state == "miss" or versions_cache_state == "miss":
            plugins, _ = self._http_cache.get(catalog_key, _build_normalized, VERSIONS_TTL_SECONDS, force_refresh=True)
        else:
            plugins, _ = self._http_cache.get(catalog_key, _build_normalized, VERSIONS_TTL_SECONDS, force_refresh=False)

        metadata = {
            "information_source": settings.information_source,
            "download_source": settings.download_source,
            "source_url": details_url,
            "cache": "hit" if (details_cache_state == "hit" and versions_cache_state == "hit") else "miss",
        }
        return plugins, metadata

    def _load_stats_summary_sync(self, *, force_refresh: bool = False) -> Dict[str, Dict[str, Any]]:
        url = f"{MARKET_BASE_URL}/stats/summary"

        def _fetch() -> Dict[str, Dict[str, Any]]:
            payload = GitSource.read_json(url)
            if not isinstance(payload, dict) or payload.get("success") is not True or not isinstance(payload.get("stats"), dict):
                raise MarketError(502, "官方统计汇总接口返回结构无效")
            parsed_stats: Dict[str, Dict[str, Any]] = {}
            for pid, rec in payload["stats"].items():
                if not isinstance(rec, dict):
                    continue
                validated = PluginStatisticsRecord.model_validate(rec).model_dump()
                if validated["plugin_id"] != pid:
                    raise MarketError(502, f"官方统计记录 ID 不一致: {pid} != {validated['plugin_id']}")
                parsed_stats[pid] = validated
            return parsed_stats

        stats_map, _ = self._http_cache.get(
            f"stats_summary:{url}",
            _fetch,
            STATS_TTL_SECONDS,
            force_refresh=force_refresh,
        )
        return stats_map

    def search_sync(
        self,
        *,
        query: str = "",
        category: str = "",
        compat_status: Literal["all", "uncertain", "incompatible", "verified"] = "all",
        sort_by: MarketSort = "name",
        page: int = 1,
        limit: int = 24,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        bounded_page = max(1, int(page))
        bounded_limit = max(1, min(int(limit), 60))

        base_plugins, metadata = self._load_base_catalog_sync(force_refresh=force_refresh)
        decorated = [self._decorate_plugin_sync(p, include_manifest=False) for p in base_plugins]

        stats_error: Optional[str] = None
        stats_map: Dict[str, Dict[str, Any]] = {}
        try:
            stats_map = self._load_stats_summary_sync(force_refresh=force_refresh)
        except (MarketError, ValidationError) as exc:
            if sort_by != "name":
                if isinstance(exc, MarketError):
                    raise
                raise MarketError(502, f"官方统计数据校验失败: {exc}") from exc
            stats_error = exc.message if isinstance(exc, MarketError) else str(exc)

        for item in decorated:
            item["stats"] = stats_map.get(item["id"])

        available_categories = sorted({cat for p in decorated for cat in p["categories"]})

        query_terms = [t.casefold() for t in re.split(r"\s+", query.strip()) if t.strip()]
        norm_cat = category.strip().casefold()

        text_filtered: List[Dict[str, Any]] = []
        for p in decorated:
            if norm_cat and not any(norm_cat == c.casefold() or norm_cat in c.casefold() for c in p["categories"]):
                continue
            if query_terms:
                haystack = _search_haystack(p)
                if not all(term in haystack for term in query_terms):
                    continue
            text_filtered.append(p)

        status_counts = {
            "all": len(text_filtered),
            "uncertain": sum(1 for p in text_filtered if p["compatibility"]["status"] == "uncertain"),
            "incompatible": sum(1 for p in text_filtered if p["compatibility"]["status"] == "incompatible"),
            "verified": sum(1 for p in text_filtered if p["compatibility"]["status"] == "verified"),
        }

        if compat_status != "all":
            status_filtered = [p for p in text_filtered if p["compatibility"]["status"] == compat_status]
        else:
            status_filtered = text_filtered

        if sort_by != "name":
            ordered = _sort_by_stats(status_filtered, sort_by)
        else:
            ordered = sorted(status_filtered, key=lambda p: (p["name"].casefold(), p["id"]))

        total_matched = len(ordered)
        total_pages = (total_matched + bounded_limit - 1) // bounded_limit if total_matched > 0 else 0
        start = (bounded_page - 1) * bounded_limit
        slice_items = ordered[start : start + bounded_limit]

        with self._lock:
            ast_cached_total = len(self._compat_cache)
            overrides_total = len(self._overrides)

        return {
            "ok": True,
            **metadata,
            "stats_error": stats_error,
            "query": query,
            "category": category,
            "compat_status": compat_status,
            "sort_by": sort_by,
            "total_catalog": len(decorated),
            "matched": total_matched,
            "page": bounded_page,
            "limit": bounded_limit,
            "pagination": {
                "total_pages": total_pages,
                "has_next": bounded_page < total_pages,
                "has_previous": bounded_page > 1 and total_pages > 0,
            },
            "status_counts": status_counts,
            "ast_cached_count": ast_cached_total,
            "overrides_count": overrides_total,
            "available_categories": available_categories,
            "plugins": slice_items,
        }

    def _resolve_base_plugin_sync(
        self,
        plugin_id: str,
        *,
        force_refresh: bool = False,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        needle = plugin_id.strip()
        if not needle:
            raise MarketError(400, "plugin_id 不能为空")
        base_plugins, metadata = self._load_base_catalog_sync(force_refresh=force_refresh)
        exact = [
            p
            for p in base_plugins
            if needle.casefold() in {p["id"].casefold(), p["marketplace_id"].casefold()}
        ]
        if len(exact) == 1:
            return exact[0], metadata
        if len(exact) > 1:
            raise MarketError(409, f"匹配到多个同 ID 插件: {', '.join(p['id'] for p in exact)}")
        raise MarketError(404, f"插件市场中不存在插件: {needle}")

    def _run_ast_scan_for_base_sync(self, base_plugin: Dict[str, Any]) -> Dict[str, Any]:
        plugin_id = base_plugin["id"]
        target_ref = _safe_str(base_plugin["releases"].get("target_ref"))
        if not target_ref:
            release_err = _safe_str(base_plugin["releases"].get("release_error")) or "该插件无可用的发布分支或标签"
            raise MarketError(400, f"无法扫描源码：{release_err}")

        repo_url = _safe_str(base_plugin.get("repository_url"))
        if not repo_url:
            raise MarketError(400, "插件清单未声明 repository_url，无法拉取源码")
        owner, repo = parse_github_owner_repo(repo_url)

        with self._lock:
            dl_source_id = self._settings.download_source
        dl_git = GitSource.select(dl_source_id)
        resolved_commit = _safe_str(base_plugin["releases"].get("resolved_commit"))
        download_ref = resolved_commit or target_ref
        archive_url = dl_git.archive_url(owner, repo, download_ref)
        archive_bytes = GitSource.read_bytes(archive_url, timeout=ARCHIVE_TIMEOUT_SECONDS)
        scan_result = scan_tarball_bytes(archive_bytes)
        entry = {
            **scan_result,
            "plugin_id": plugin_id,
            "target_ref": target_ref,
            "download_source": dl_source_id,
            "archive_url": archive_url,
            "scanned_at": time.time(),
        }
        cache_key = self._ast_cache_key(plugin_id, target_ref)
        with self._lock:
            self._compat_cache[cache_key] = entry
            atomic_write_json(self.compat_cache_path, self._compat_cache)
        return entry

    def get_detail_sync(
        self,
        plugin_id: str,
        *,
        auto_scan: bool = True,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        base_plugin, metadata = self._resolve_base_plugin_sync(plugin_id, force_refresh=force_refresh)
        target_ref = _safe_str(base_plugin["releases"].get("target_ref"))
        cache_key = self._ast_cache_key(base_plugin["id"], target_ref)
        with self._lock:
            already_scanned = bool(target_ref and cache_key in self._compat_cache)

        scan_error: Optional[str] = None
        if auto_scan and not already_scanned and target_ref and base_plugin.get("repository_url"):
            try:
                self._run_ast_scan_for_base_sync(base_plugin)
            except MarketError as exc:
                scan_error = exc.message

        detail = self._decorate_plugin_sync(base_plugin, include_manifest=True)
        try:
            stats_map = self._load_stats_summary_sync(force_refresh=False)
            detail["stats"] = stats_map.get(detail["id"])
        except (MarketError, ValidationError):
            detail["stats"] = None

        return {
            "ok": True,
            **metadata,
            "scan_error": scan_error,
            "plugin": detail,
        }

    def download_plugin_archive_sync(
        self,
        *,
        repository_url: str,
        target_ref: str = "main",
    ) -> Tuple[bytes, str, str]:
        owner, repo = parse_github_owner_repo(repository_url)
        with self._lock:
            dl_source_id = self._settings.download_source
        dl_git = GitSource.select(dl_source_id)
        archive_url = dl_git.archive_url(owner, repo, target_ref or "main")
        archive_bytes = GitSource.read_bytes(archive_url, timeout=ARCHIVE_TIMEOUT_SECONDS)
        return archive_bytes, archive_url, dl_source_id

    def scan_plugin_sync(self, plugin_id: str) -> Dict[str, Any]:
        base_plugin, metadata = self._resolve_base_plugin_sync(plugin_id, force_refresh=False)
        self._run_ast_scan_for_base_sync(base_plugin)
        detail = self._decorate_plugin_sync(base_plugin, include_manifest=True)
        return {
            "ok": True,
            **metadata,
            "plugin": detail,
        }

    def get_readme_sync(
        self,
        plugin_id: str,
        *,
        force_refresh: bool = False,
        max_chars: int = 120000,
    ) -> Dict[str, Any]:
        base_plugin, _ = self._resolve_base_plugin_sync(plugin_id, force_refresh=False)
        repo_url = _safe_str(base_plugin.get("repository_url"))
        if not repo_url:
            raise MarketError(400, "插件清单未提供仓库地址")
        owner, repo = parse_github_owner_repo(repo_url)
        target_ref = _safe_str(base_plugin["releases"].get("target_ref")) or "main"

        with self._lock:
            dl_source_id = self._settings.download_source
        dl_git = GitSource.select(dl_source_id)

        candidates = ["README.md", "readme.md"]
        last_404_url = ""
        for filename in candidates:
            raw_url = dl_git.raw_url(owner, repo, target_ref, filename)
            try:
                content, cache_state = self._http_cache.get(
                    f"readme:{raw_url}",
                    lambda u=raw_url: GitSource.read_text(u),
                    README_TTL_SECONDS,
                    force_refresh=force_refresh,
                )
                clipped = content[:max_chars]
                return {
                    "ok": True,
                    "plugin_id": base_plugin["id"],
                    "ref": target_ref,
                    "source": raw_url,
                    "source_type": "remote",
                    "cache": cache_state,
                    "content": clipped,
                    "truncated": len(content) > max_chars,
                }
            except MarketError as exc:
                if exc.status_code == 404:
                    last_404_url = raw_url
                    continue
                raise

        return {
            "ok": True,
            "plugin_id": base_plugin["id"],
            "ref": target_ref,
            "source": last_404_url,
            "source_type": "missing",
            "cache": "miss",
            "content": "",
            "truncated": False,
        }

    def set_override_sync(
        self,
        plugin_id: str,
        *,
        status: Literal["verified", "incompatible"],
        note: str = "",
        tested_version: str = "",
    ) -> Dict[str, Any]:
        if status not in ("verified", "incompatible"):
            raise MarketError(400, f"手动归档状态仅支持 verified 或 incompatible，收到: {status}")
        base_plugin, _ = self._resolve_base_plugin_sync(plugin_id, force_refresh=False)
        canonical_id = base_plugin["id"]
        entry = {
            "plugin_id": canonical_id,
            "status": status,
            "tested_version": tested_version.strip() or base_plugin["version"],
            "note": note.strip(),
            "updated_at": time.time(),
        }
        with self._lock:
            self._overrides[canonical_id] = entry
            atomic_write_json(self.overrides_path, self._overrides)
        return {
            "ok": True,
            "override": entry,
            "plugin": self._decorate_plugin_sync(base_plugin, include_manifest=True),
        }

    def delete_override_sync(self, plugin_id: str) -> Dict[str, Any]:
        base_plugin, _ = self._resolve_base_plugin_sync(plugin_id, force_refresh=False)
        canonical_id = base_plugin["id"]
        with self._lock:
            removed = self._overrides.pop(canonical_id, None) is not None
            atomic_write_json(self.overrides_path, self._overrides)
        return {
            "ok": True,
            "removed": removed,
            "plugin": self._decorate_plugin_sync(base_plugin, include_manifest=True),
        }
