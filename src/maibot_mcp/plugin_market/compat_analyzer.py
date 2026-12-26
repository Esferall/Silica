"""Conservative three-state compatibility analyzer (Manifest L1 + On-Demand AST L2 + Override L3)."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Set, Tuple

import ast
import gzip
import io
import posixpath
import tarfile

from .sources import MarketError

CompatStatus = Literal["incompatible", "uncertain", "verified"]
CompatDecisionSource = Literal["override", "manifest", "ast", "unscanned"]

# Hooks that directly inspect/mutate Maisaka's raw LLM request items, model name, or raw output stream.
INCOMPATIBLE_MODEL_HOOKS: frozenset[str] = frozenset(
    {
        "maisaka.replyer.before_model_request",
        "maisaka.replyer.after_response",
        "maisaka.planner.after_response",
    }
)

PROMPT_BRIDGE_HOOKS: frozenset[str] = frozenset(
    {
        "maisaka.planner.before_request",
        "maisaka.replyer.before_request",
    }
)

PIPELINE_SAFE_HOOK_PREFIXES: Tuple[str, ...] = (
    "chat.",
    "send_service.",
    "emoji.",
    "expression.",
    "jargon.",
    "maisaka.reply.before_post_process",
    "maisaka.reply.after_split",
)

MAX_PY_FILES_PER_PLUGIN = 200
MAX_SINGLE_PY_BYTES = 1024 * 1024
MAX_TOTAL_EXTRACTED_PY_BYTES = 4 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 1000
MAX_TOTAL_ARCHIVE_UNCOMPRESSED_BYTES = 32 * 1024 * 1024


def _is_hard_incompatible_capability(cap: str) -> Optional[Tuple[str, str]]:
    token = cap.strip()
    if token.startswith("desktop_pet.") or token == "desktop_pet":
        return ("M-02", f"依赖原版独立桌宠客户端能力 ({token})")
    if token == "maisaka.reply.generate":
        return ("M-03", "调用 maisaka.reply.generate 要求服务端同步执行内部回复器，MCP 外部主脑架构不支持")
    if token.startswith("statistics.local."):
        return ("M-04", f"依赖原版主程序本地模型计费账本 ({token})")
    return None


def analyze_manifest_l1(
    manifest: Dict[str, Any],
    *,
    has_usable_release: bool = True,
    release_error: str = "",
) -> Tuple[List[Dict[str, str]], List[str]]:
    """Run zero-network L1 deterministic checks against a plugin's manifest."""
    reasons: List[Dict[str, str]] = []
    tags: List[str] = []

    manifest_version = int(manifest.get("manifest_version", 0) or 0)
    if manifest_version < 2:
        reasons.append({"code": "M-01", "message": f"旧版插件清单格式 (manifest_version={manifest_version} < 2)"})
    elif not has_usable_release:
        msg = release_error or "版本索引中无可用的未撤回发布版本"
        reasons.append({"code": "M-01", "message": msg})

    raw_caps = manifest.get("capabilities")
    caps = [str(c).strip() for c in raw_caps if str(c).strip()] if isinstance(raw_caps, list) else []

    seen_codes: Set[str] = {r["code"] for r in reasons}
    for cap in caps:
        hit = _is_hard_incompatible_capability(cap)
        if hit is not None and hit[0] not in seen_codes:
            seen_codes.add(hit[0])
            reasons.append({"code": hit[0], "message": hit[1]})

    # Objective feature tags (informational only, never promising compatibility)
    if any(c.startswith("llm.") for c in caps):
        tags.append("需外部 LLM API")
    if "custom_pages" in caps:
        tags.append("含插件专属页面")
    if "maisaka.proactive.trigger" in caps or "maisaka.context.append" in caps:
        tags.append("含主动触发/上下文追加")
    if "render.html2png" in caps:
        tags.append("含 HTML 渲染")
    if "api.call" in caps or any(c.startswith("component.") for c in caps):
        tags.append("跨插件 API")
    if any(c.startswith(("message_gateway", "gateway", "api:adapter.")) for c in caps):
        tags.append("平台适配器能力")
    if not caps:
        tags.append("清单未声明额外能力")

    return reasons, tags


def _is_test_or_ignored_path(rel_path: str) -> bool:
    norm = posixpath.normpath(rel_path).lstrip("/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return True
    for part in parts[:-1]:
        low = part.lower()
        if low.startswith(".") or low in {"__pycache__", "tests", "test", "testing", "venv", ".venv", "node_modules"}:
            return True
    filename = parts[-1].lower()
    if filename in {"conftest.py", "setup.py"}:
        return True
    return filename.startswith("test_") or filename.endswith("_test.py")


def _extract_decorator_name(node: ast.expr) -> Tuple[str, List[ast.expr], List[ast.keyword]]:
    if isinstance(node, ast.Call):
        base_name, _, _ = _extract_decorator_name(node.func)
        return base_name, list(node.args), list(node.keywords)
    if isinstance(node, ast.Name):
        return node.id, [], []
    if isinstance(node, ast.Attribute):
        return node.attr, [], []
    return "", [], []


def _const_str(node: Optional[ast.expr]) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.strip()
    return ""


class _PluginAstVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.src_imports: Set[str] = set()
        self.sdk_imports: Set[str] = set()
        self.decorators: Set[str] = set()
        self.hooks: Set[str] = set()
        self.called_capabilities: Set[str] = set()

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            name = alias.name.strip()
            if name == "src" or name.startswith("src."):
                self.src_imports.add(name)
            elif name == "maibot_sdk" or name.startswith("maibot_sdk."):
                self.sdk_imports.add(name)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level == 0 and node.module:
            mod = node.module.strip()
            if mod == "src" or mod.startswith("src."):
                self.src_imports.add(mod)
            elif mod == "maibot_sdk" or mod.startswith("maibot_sdk."):
                self.sdk_imports.add(mod)
        self.generic_visit(node)

    def _inspect_decorators(self, decorator_list: List[ast.expr]) -> None:
        known = {
            "Command": "Command",
            "command": "Command",
            "Tool": "Tool",
            "tool": "Tool",
            "Action": "Action",
            "action": "Action",
            "EventHandler": "EventHandler",
            "event_handler": "EventHandler",
            "HookHandler": "HookHandler",
            "hook_handler": "HookHandler",
            "ReplyExtension": "ReplyExtension",
            "reply_extension": "ReplyExtension",
            "MessageGateway": "MessageGateway",
            "message_gateway": "MessageGateway",
        }
        for dec in decorator_list:
            dec_name, args, keywords = _extract_decorator_name(dec)
            canon = known.get(dec_name)
            if canon:
                self.decorators.add(canon)
            if canon == "HookHandler":
                hook_val = _const_str(args[0]) if args else ""
                if not hook_val:
                    for kw in keywords:
                        if kw.arg in {"name", "hook", "hook_name"}:
                            hook_val = _const_str(kw.value)
                            if hook_val:
                                break
                if hook_val:
                    self.hooks.add(hook_val)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._inspect_decorators(node.decorator_list)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._inspect_decorators(node.decorator_list)
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._inspect_decorators(node.decorator_list)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func_name = ""
        if isinstance(node.func, ast.Name):
            func_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            func_name = node.func.attr
        if func_name == "call_capability":
            cap_val = _const_str(node.args[0]) if node.args else ""
            if not cap_val:
                for kw in node.keywords:
                    if kw.arg in {"capability", "name"}:
                        cap_val = _const_str(kw.value)
                        if cap_val:
                            break
            if cap_val:
                self.called_capabilities.add(cap_val)
        self.generic_visit(node)


def scan_python_sources_ast(files: Dict[str, str]) -> Dict[str, Any]:
    """Statically parse non-test Python files of a plugin without executing any code."""
    visitor = _PluginAstVisitor()
    scanned_files: List[str] = []
    syntax_errors: List[str] = []

    for rel_path, source in sorted(files.items()):
        if _is_test_or_ignored_path(rel_path):
            continue
        scanned_files.append(rel_path)
        try:
            tree = ast.parse(source, filename=rel_path)
        except SyntaxError as exc:
            syntax_errors.append(f"{rel_path}: line {exc.lineno}")
            continue
        visitor.visit(tree)

    reasons: List[Dict[str, str]] = []
    tags: List[str] = []

    if visitor.src_imports:
        sample = ", ".join(sorted(visitor.src_imports)[:3])
        reasons.append(
            {
                "code": "S-01",
                "message": f"源码直接导入原版主程序私有模块 ({sample})",
            }
        )

    bad_hooks = sorted(h for h in visitor.hooks if h in INCOMPATIBLE_MODEL_HOOKS)
    if bad_hooks:
        reasons.append(
            {
                "code": "S-02",
                "message": f"订阅了原版模型底层切面 Hook ({', '.join(bad_hooks)})，MCP 外部主脑下无此切面",
            }
        )

    seen_s03: Set[str] = set()
    for cap in sorted(visitor.called_capabilities):
        hit = _is_hard_incompatible_capability(cap)
        if hit is not None and hit[0] not in seen_s03:
            seen_s03.add(hit[0])
            reasons.append({"code": "S-03", "message": f"源码调用了不兼容宿主能力: {cap}"})

    # Objective AST tags
    decs = visitor.decorators
    if decs == {"Command"} and not visitor.hooks:
        tags.append("仅含 @Command")
    else:
        if "Command" in decs:
            tags.append("含 @Command")
        if "Tool" in decs or "Action" in decs:
            tags.append("含 @Tool")
        if "MessageGateway" in decs:
            tags.append("含 @MessageGateway")
        if "ReplyExtension" in decs:
            tags.append("含 @ReplyExtension")

    if any(h in PROMPT_BRIDGE_HOOKS for h in visitor.hooks):
        tags.append("含提示词切面")
    if any(h.startswith(PIPELINE_SAFE_HOOK_PREFIXES) for h in visitor.hooks):
        tags.append("含入站/发送/学习 Hook")
    if any(c.startswith("llm.") for c in visitor.called_capabilities):
        tags.append("需外部 LLM API")
    if "maisaka.proactive.trigger" in visitor.called_capabilities or "maisaka.context.append" in visitor.called_capabilities:
        tags.append("含主动触发/上下文追加")

    return {
        "scanned_file_count": len(scanned_files),
        "scanned_files": scanned_files[:40],
        "syntax_errors": syntax_errors,
        "decorators": sorted(visitor.decorators),
        "hooks": sorted(visitor.hooks),
        "called_capabilities": sorted(visitor.called_capabilities),
        "src_imports": sorted(visitor.src_imports),
        "sdk_imports": sorted(visitor.sdk_imports),
        "reasons": reasons,
        "tags": tags,
    }


class _BoundedDecompressStream:
    """Enforces a strict byte ceiling on decompressed TAR stream bytes (including PAX/GNU metadata)."""

    def __init__(self, inner: Any, max_bytes: int) -> None:
        self._inner = inner
        self._max_bytes = max_bytes
        self._read_bytes = 0

    def read(self, size: int = -1) -> bytes:
        chunk_req = size if (size is not None and size >= 0) else (self._max_bytes - self._read_bytes + 1)
        data: bytes = self._inner.read(chunk_req)
        self._read_bytes += len(data)
        if self._read_bytes > self._max_bytes:
            raise MarketError(
                413,
                f"插件归档实际解压字节流超出安全上限 ({self._max_bytes // (1024 * 1024)} MiB)",
            )
        return data


def scan_tarball_bytes(archive_bytes: bytes, *, strip_top_dir: bool = True) -> Dict[str, Any]:
    """Extract non-test .py files in memory from a .tar.gz archive and run AST analysis."""
    if len(archive_bytes) > MAX_TOTAL_ARCHIVE_UNCOMPRESSED_BYTES:
        raise MarketError(413, "插件源码压缩包体积超出安全上限")
    raw_entries: List[Tuple[str, str]] = []
    first_segments: set[str] = set()
    has_root_files = False
    member_count = 0
    total_declared_bytes = 0
    total_extracted = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(archive_bytes), mode="rb") as gz:
            bounded_stream = _BoundedDecompressStream(gz, MAX_TOTAL_ARCHIVE_UNCOMPRESSED_BYTES)
            with tarfile.open(fileobj=bounded_stream, mode="r|") as tf:  # type: ignore[arg-type]
                for member in tf:
                    member_count += 1
                    if member_count > MAX_ARCHIVE_MEMBERS:
                        raise MarketError(413, f"插件归档条目数量超出安全上限 ({MAX_ARCHIVE_MEMBERS})")
                    total_declared_bytes += max(0, int(member.size))
                    if total_declared_bytes > MAX_TOTAL_ARCHIVE_UNCOMPRESSED_BYTES:
                        raise MarketError(
                            413,
                            f"插件归档展开总字节数超出安全上限 ({MAX_TOTAL_ARCHIVE_UNCOMPRESSED_BYTES // (1024 * 1024)} MiB)",
                        )
                    stripped = member.name.lstrip("/")
                    if stripped and "/" in stripped:
                        first_segments.add(stripped.split("/", 1)[0])
                    elif member.isfile() and stripped:
                        has_root_files = True
                    if not member.isfile() or not stripped.endswith(".py"):
                        continue
                    if member.size > MAX_SINGLE_PY_BYTES:
                        continue
                    if len(raw_entries) >= MAX_PY_FILES_PER_PLUGIN:
                        continue
                    fobj = tf.extractfile(member)
                    if fobj is None:
                        continue
                    raw_chunk = fobj.read(MAX_SINGLE_PY_BYTES + 1)
                    if len(raw_chunk) > MAX_SINGLE_PY_BYTES:
                        continue
                    total_extracted += len(raw_chunk)
                    if total_extracted > MAX_TOTAL_EXTRACTED_PY_BYTES:
                        raise MarketError(
                            413,
                            f"插件归档源码解压总字节数超出安全上限 ({MAX_TOTAL_EXTRACTED_PY_BYTES // (1024 * 1024)} MiB)",
                        )
                    raw_entries.append((stripped, raw_chunk.decode("utf-8", errors="replace")))
    except MarketError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise MarketError(502, f"解压插件源码归档失败: {exc}") from exc

    common_prefix = (
        next(iter(first_segments)) + "/"
        if (strip_top_dir and len(first_segments) == 1 and not has_root_files)
        else ""
    )
    py_files: Dict[str, str] = {}
    for raw_name, source_text in raw_entries:
        rel_name = raw_name[len(common_prefix) :] if common_prefix and raw_name.startswith(common_prefix) else raw_name
        if _is_test_or_ignored_path(rel_name):
            continue
        py_files[rel_name] = source_text

    return scan_python_sources_ast(py_files)


def merge_compatibility(
    *,
    l1_reasons: List[Dict[str, str]],
    l1_tags: List[str],
    ast_entry: Optional[Dict[str, Any]],
    override_entry: Optional[Dict[str, Any]],
    current_version: str,
) -> Dict[str, Any]:
    """Combine Override (L3) > Hard Incompatible (L1 + L2) > Uncertain into final CompatReport."""
    merged_tags: List[str] = []
    for t in l1_tags:
        if t not in merged_tags:
            merged_tags.append(t)
    if ast_entry is not None:
        for t in ast_entry.get("tags") or []:
            if t not in merged_tags:
                merged_tags.append(str(t))
    else:
        merged_tags.append("待点开详情扫源码")

    auto_reasons: List[Dict[str, str]] = list(l1_reasons)
    if ast_entry is not None:
        existing_codes = {(r["code"], r["message"]) for r in auto_reasons}
        for r in ast_entry.get("reasons") or []:
            key = (str(r.get("code", "")), str(r.get("message", "")))
            if key not in existing_codes:
                existing_codes.add(key)
                auto_reasons.append({"code": key[0], "message": key[1]})

    status: CompatStatus
    decision_source: CompatDecisionSource
    reasons: List[Dict[str, str]]

    if override_entry is not None and override_entry.get("status") in ("verified", "incompatible"):
        ov_status = str(override_entry["status"])
        tested_ver = str(override_entry.get("tested_version") or "").strip()
        note = str(override_entry.get("note") or "").strip()
        if ov_status == "verified":
            status = "verified"
            decision_source = "override"
            if tested_ver and current_version and tested_ver != current_version:
                merged_tags.insert(0, f"实测版本 v{tested_ver}（当前 v{current_version}）")
            reasons = [{"code": "MANUAL-OK", "message": note or "人工实测确认可用"}]
        else:
            status = "incompatible"
            decision_source = "override"
            reasons = [{"code": "MANUAL-BLOCK", "message": note or "人工实测确认不可用"}, *auto_reasons]
    elif auto_reasons:
        status = "incompatible"
        decision_source = "manifest" if l1_reasons else "ast"
        reasons = auto_reasons
    else:
        status = "uncertain"
        decision_source = "ast" if ast_entry is not None else "unscanned"
        reasons = []

    return {
        "status": status,
        "decision_source": decision_source,
        "reasons": reasons,
        "tags": merged_tags,
        "ast_scanned": ast_entry is not None,
        "ast_detail": ast_entry,
        "override": override_entry,
    }
