"""Standard OpenAI-compatible asynchronous LLM & embedding client for background tasks."""

from __future__ import annotations

from ssl import SSLContext
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

from openai import AsyncOpenAI, DefaultAsyncHttpxClient

import asyncio
import base64
import httpx
import json
import math
import re
import time

from .config import ConfigManager, ModelProviderConfig, ModelTaskConfig

_DASHSCOPE_WORKSPACE_RE = re.compile(r"[a-z0-9-]+\.[a-z0-9-]+\.maas\.aliyuncs\.com")
_DASHSCOPE_BASE_PATHS = {"/compatible-mode/v1", "/api/v1"}
_ARK_BASE_PATHS = {"/api/v3", "/api/plan/v3", "/api/coding/v3"}
_SILICONFLOW_HOSTS = {"api.siliconflow.cn", "api.siliconflow.com"}

_shared_ssl_context: Optional[SSLContext] = None
_ssl_context_lock = Lock()


def get_shared_ssl_context() -> SSLContext:
    """Create process-wide shared SSLContext once to avoid ~1.8s Windows certifi load per request."""
    global _shared_ssl_context
    if _shared_ssl_context is not None:
        return _shared_ssl_context
    with _ssl_context_lock:
        if _shared_ssl_context is None:
            _shared_ssl_context = httpx.create_ssl_context()
        return _shared_ssl_context


async def get_shared_ssl_context_async() -> SSLContext:
    if _shared_ssl_context is not None:
        return _shared_ssl_context
    return await asyncio.to_thread(get_shared_ssl_context)


class OpenAICompatClient:
    """Lightweight OpenAI-compatible client for background memory, learning, and VLM tasks."""

    def __init__(self, config_manager: ConfigManager) -> None:
        self._config_manager = config_manager
        self._loop_clients: WeakKeyDictionary[
            asyncio.AbstractEventLoop,
            Dict[Tuple[str, str, float], AsyncOpenAI],
        ] = WeakKeyDictionary()

    async def _get_openai_client(self, provider: ModelProviderConfig) -> AsyncOpenAI:
        loop = asyncio.get_running_loop()
        pool = self._loop_clients.get(loop)
        if pool is None:
            pool = {}
            self._loop_clients[loop] = pool
        key = (provider.base_url.rstrip("/"), provider.api_key or "EMPTY", float(provider.timeout_seconds))
        cached = pool.get(key)
        if cached is not None:
            return cached
        ssl_ctx = await get_shared_ssl_context_async()
        client = AsyncOpenAI(
            http_client=DefaultAsyncHttpxClient(verify=ssl_ctx),
            api_key=key[1],
            base_url=key[0],
            timeout=key[2],
            max_retries=0,
        )
        pool[key] = client
        return client

    async def close(self) -> None:
        loop = asyncio.get_running_loop()
        pool = self._loop_clients.pop(loop, None)
        if not pool:
            return
        for client in pool.values():
            await client.close()

    def _resolve_task(self, task_name: str) -> tuple[ModelProviderConfig, ModelTaskConfig]:
        models_cfg = self._config_manager.config.models
        task_map: Dict[str, ModelTaskConfig] = {
            "memory": models_cfg.memory,
            "embedding": models_cfg.embedding,
            "image_embedding": models_cfg.image_embedding,
            "vlm": models_cfg.vlm,
            "emoji": models_cfg.emoji,
            "learner": models_cfg.learner,
            "fast_model": models_cfg.fast_model,
            "voice": models_cfg.voice,
        }
        task = task_map.get(task_name)
        if task is None or not task.provider or not task.model:
            raise RuntimeError(f"后台模型任务 '{task_name}' 尚未配置 provider 或 model")
        provider = next((item for item in models_cfg.providers if item.name == task.provider), None)
        if provider is None:
            raise RuntimeError(f"后台模型任务 '{task_name}' 引用的 provider '{task.provider}' 不存在")
        return provider, task

    def is_task_configured(self, task_name: str) -> bool:
        try:
            self._resolve_task(task_name)
            return True
        except RuntimeError:
            return False

    async def chat_completion(
        self,
        task_name: str,
        messages: List[Dict[str, Any]],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> str:
        provider, task = self._resolve_task(task_name)
        client = await self._get_openai_client(provider)
        kwargs: Dict[str, Any] = {
            "model": task.model,
            "messages": messages,
            "temperature": task.temperature if temperature is None else temperature,
            "max_tokens": task.max_tokens if max_tokens is None else max_tokens,
        }
        effort = task.reasoning_effort.strip()
        if effort:
            kwargs["reasoning_effort"] = effort
        if response_format is not None:
            kwargs["response_format"] = response_format
        resp = await client.chat.completions.create(**kwargs)
        choice = resp.choices[0] if resp.choices else None
        return (choice.message.content or "").strip() if choice and choice.message else ""

    async def create_embeddings(self, task_name: str, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        provider, task = self._resolve_task(task_name)
        mem_cfg = self._config_manager.config.memory
        dim_mode = mem_cfg.embedding_dimension_request_mode
        client = await self._get_openai_client(provider)
        kwargs: Dict[str, Any] = {"model": task.model, "input": texts}
        if dim_mode == "always":
            target_dim = task.dimension if task.dimension > 0 else mem_cfg.embedding_dimension
            if target_dim > 0:
                kwargs["dimensions"] = target_dim
        elif dim_mode == "explicit" and task.dimension > 0:
            kwargs["dimensions"] = task.dimension
        resp = await client.embeddings.create(**kwargs)
        ordered = sorted(resp.data, key=lambda item: item.index)
        return [list(item.embedding) for item in ordered]

    async def create_image_embedding(self, task_name: str, image_bytes: bytes, mime_type: str = "image/jpeg") -> List[float]:
        provider, task = self._resolve_task(task_name)
        return await self.create_image_embedding_direct(
            base_url=provider.base_url,
            api_key=provider.api_key,
            model=task.model,
            image_bytes=image_bytes,
            mime_type=mime_type,
            dimension=task.dimension,
            timeout_seconds=provider.timeout_seconds,
        )

    async def create_image_embedding_direct(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        dimension: int = 0,
        timeout_seconds: float = 120.0,
    ) -> List[float]:
        """Auto-adapt image embedding protocol across SiliconFlow, DashScope, Volcengine Ark, and OpenAI-compatible."""
        data_uri = f"data:{mime_type};base64,{base64.b64encode(image_bytes).decode('ascii')}"
        clean_base = base_url.strip().rstrip("/")
        parsed = urlsplit(clean_base)
        host = (parsed.hostname or "").lower()
        path = parsed.path.rstrip("/")
        origin = f"{parsed.scheme}://{parsed.netloc}"

        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        protocol = "openai"
        if (host == "dashscope.aliyuncs.com" or _DASHSCOPE_WORKSPACE_RE.fullmatch(host)) and path in _DASHSCOPE_BASE_PATHS:
            protocol = "dashscope"
            url = f"{origin}/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding"
            payload: Dict[str, Any] = {
                "model": model,
                "input": {"contents": [{"image": data_uri}]},
            }
            if dimension > 0:
                payload["parameters"] = {"dimension": dimension}
        elif host == "ark.cn-beijing.volces.com" and path in _ARK_BASE_PATHS:
            protocol = "ark"
            url = f"{origin}{path}/embeddings/multimodal"
            payload = {
                "model": model,
                "input": [{"type": "image_url", "image_url": {"url": data_uri}}],
                "encoding_format": "float",
            }
            if dimension > 0:
                payload["dimensions"] = dimension
        elif host in _SILICONFLOW_HOSTS:
            protocol = "siliconflow"
            url = f"{clean_base}/embeddings"
            payload = {
                "model": model,
                "input": [{"image": data_uri}],
            }
            if dimension > 0:
                payload["dimensions"] = dimension
        else:
            url = f"{clean_base}/embeddings"
            payload = {
                "model": model,
                "input": [{"type": "image_url", "image_url": {"url": data_uri}}],
            }
            if dimension > 0:
                payload["dimensions"] = dimension

        ssl_ctx = await get_shared_ssl_context_async()
        async with httpx.AsyncClient(timeout=timeout_seconds, verify=ssl_ctx) as http:
            resp = await http.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                raise RuntimeError(f"图片向量请求失败 ({protocol}, HTTP {resp.status_code}): {resp.text[:300]}")
            body = resp.json()

        vector = _extract_image_embedding_vector(protocol, body)
        if not vector or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in vector):
            raise RuntimeError(f"图片向量响应非法 ({protocol})")
        return [float(v) for v in vector]

    async def describe_image(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = "image/jpeg",
        prompt: str = "请用简洁客观的中文描述这张图片中的主要主体、场景、文字和氛围（不超过120字）。",
        task_name: str = "vlm",
    ) -> str:
        data_uri = f"data:{mime_type};base64,{base64.b64encode(image_bytes).decode('ascii')}"
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_uri}},
                ],
            }
        ]
        return await self.chat_completion(task_name, messages)

    async def transcribe_audio(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "voice.mp3",
        mime_type: str = "audio/mpeg",
        task_name: str = "voice",
    ) -> str:
        """Transcribe audio bytes via OpenAI-compatible POST /audio/transcriptions (e.g. SiliconFlow SenseVoice)."""
        if not audio_bytes:
            return ""
        provider, task = self._resolve_task(task_name)
        url = f"{provider.base_url.strip().rstrip('/')}/audio/transcriptions"
        headers: Dict[str, str] = {}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        ssl_ctx = await get_shared_ssl_context_async()
        async with httpx.AsyncClient(timeout=provider.timeout_seconds, verify=ssl_ctx) as http:
            resp = await http.post(
                url,
                headers=headers,
                data={"model": task.model},
                files={"file": (filename, audio_bytes, mime_type)},
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"语音转文字请求失败 (HTTP {resp.status_code}): {resp.text[:300]}")
            body = resp.json()
        if isinstance(body, dict):
            return str(body.get("text") or "").strip()
        return str(body or "").strip()

    async def fetch_provider_models(
        self,
        *,
        base_url: str,
        api_key: str = "",
        timeout_seconds: float = 20.0,
        public_only: bool = False,
    ) -> List[str]:
        """Fetch available model IDs from an OpenAI-compatible GET /models endpoint with pinned IP & size cap."""
        from .net_guard import (
            build_pinned_async_client,
            has_unsafe_control_chars,
            request_bounded_bytes,
            resolve_outbound_endpoint,
        )

        clean_base = base_url.strip().rstrip("/")
        if not clean_base:
            raise ValueError("base_url 不能为空")
        url = f"{clean_base}/models"
        endpoint = await resolve_outbound_endpoint(url, require_public_network=public_only)
        headers: Dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        secrets = [*self._config_manager.collect_secrets(), *self._config_manager.collect_provider_keys(), api_key]

        def _redact(txt: str) -> str:
            out = txt
            for sec in secrets:
                if sec and len(sec) >= 4 and sec in out:
                    out = out.replace(sec, "***")
            return out

        async with await build_pinned_async_client(
            endpoint,
            timeout=timeout_seconds,
            allow_env_proxy=not public_only,
        ) as http:
            status_code, _, raw_bytes = await request_bounded_bytes(
                http,
                "GET",
                endpoint.url,
                max_bytes=2 * 1024 * 1024,
                headers=headers,
            )
            if status_code >= 400:
                err_summary = f"HTTP {status_code}"
                try:
                    err_json = json.loads(_redact(raw_bytes.decode("utf-8", errors="replace")))
                    if isinstance(err_json, dict):
                        err_inner = err_json.get("error")
                        if isinstance(err_inner, dict):
                            c_str = str(err_inner.get("code") or err_inner.get("type") or "").strip()
                            m_str = str(err_inner.get("message") or "").strip()
                            if c_str or m_str:
                                err_summary = _redact(f"{c_str}: {m_str}".strip(": "))[:160]
                        elif err_json.get("message") or err_json.get("detail"):
                            err_summary = _redact(str(err_json.get("message") or err_json.get("detail")).strip())[:160]
                except Exception:
                    pass
                raise RuntimeError(f"拉取模型列表失败 (HTTP {status_code}): {err_summary}")
            body = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        items = body.get("data") if isinstance(body, dict) else body
        if not isinstance(items, list):
            raise RuntimeError("服务商返回的模型列表格式不符合 OpenAI /models 规范")
        model_ids: List[str] = []
        seen = set()
        for item in items:
            raw_mid = str(item.get("id") or item.get("name") or "").strip() if isinstance(item, dict) else str(item).strip()
            mid = _redact(raw_mid)
            if not mid or len(mid) > 200 or has_unsafe_control_chars(mid) or mid in seen:
                continue
            seen.add(mid)
            model_ids.append(mid)
        model_ids.sort()
        return model_ids

    async def test_model_direct(
        self,
        *,
        provider_name: str,
        model_identifier: str,
        model_type: str = "text_embedding",
        dimension: int = 0,
    ) -> Dict[str, Any]:
        """Test a specific provider+model combination directly without requiring it to be assigned to a task."""
        providers = self._config_manager.config.models.providers
        provider = next((p for p in providers if p.name == provider_name), None)
        if provider is None:
            raise RuntimeError(f"供应商 '{provider_name}' 不存在，请先保存供应商")

        if model_type == "text_embedding":
            ssl_ctx = await get_shared_ssl_context_async()
            client = AsyncOpenAI(
                http_client=DefaultAsyncHttpxClient(verify=ssl_ctx),
                api_key=provider.api_key or "EMPTY",
                base_url=provider.base_url.rstrip("/"),
                timeout=provider.timeout_seconds,
            )
            try:
                sample_texts = ["今天天气真不错", "今天的阳光很好天气宜人", "线性代数矩阵特征值分解"]
                kwargs: Dict[str, Any] = {"model": model_identifier, "input": sample_texts}
                if dimension > 0:
                    kwargs["dimensions"] = dimension
                resp = await client.embeddings.create(**kwargs)
                ordered = sorted(resp.data, key=lambda item: item.index)
                vecs = [list(item.embedding) for item in ordered]
                dim = len(vecs[0]) if vecs else 0
                sim_close = _cosine_similarity(vecs[0], vecs[1]) if len(vecs) >= 2 else None
                sim_far = _cosine_similarity(vecs[0], vecs[2]) if len(vecs) >= 3 else None
                return {
                    "ok": True,
                    "model_type": model_type,
                    "dimension": dim,
                    "similar_pair_score": round(sim_close, 4) if sim_close is not None else None,
                    "unrelated_pair_score": round(sim_far, 4) if sim_far is not None else None,
                }
            finally:
                await client.close()

        if model_type == "image_embedding":
            from io import BytesIO
            from PIL import Image

            def _make_jpeg(rgb: Tuple[int, int, int]) -> bytes:
                buf = BytesIO()
                Image.new("RGB", (32, 32), rgb).save(buf, format="JPEG")
                return buf.getvalue()

            red_bytes = _make_jpeg((220, 40, 40))
            blue_bytes = _make_jpeg((40, 120, 220))
            vec1 = await self.create_image_embedding_direct(
                base_url=provider.base_url,
                api_key=provider.api_key,
                model=model_identifier,
                image_bytes=red_bytes,
                mime_type="image/jpeg",
                dimension=dimension,
                timeout_seconds=provider.timeout_seconds,
            )
            vec2 = await self.create_image_embedding_direct(
                base_url=provider.base_url,
                api_key=provider.api_key,
                model=model_identifier,
                image_bytes=blue_bytes,
                mime_type="image/jpeg",
                dimension=dimension,
                timeout_seconds=provider.timeout_seconds,
            )
            diff_sim = _cosine_similarity(vec1, vec2)
            return {
                "ok": True,
                "model_type": model_type,
                "dimension": len(vec1),
                "protocol": _detect_image_embedding_protocol(provider.base_url),
                "different_image_score": round(diff_sim, 4) if diff_sim is not None else None,
            }

        if model_type == "voice":
            from io import BytesIO
            import wave

            buf = BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b"\x00\x00" * 3200)
            url = f"{provider.base_url.rstrip('/')}/audio/transcriptions"
            headers: Dict[str, str] = {}
            if provider.api_key:
                headers["Authorization"] = f"Bearer {provider.api_key}"
            ssl_ctx = await get_shared_ssl_context_async()
            async with httpx.AsyncClient(timeout=min(30.0, provider.timeout_seconds), verify=ssl_ctx) as http:
                resp = await http.post(
                    url,
                    headers=headers,
                    data={"model": model_identifier},
                    files={"file": ("ping.wav", buf.getvalue(), "audio/wav")},
                )
                if resp.status_code >= 400:
                    raise RuntimeError(f"语音转写测试 HTTP {resp.status_code}: {resp.text[:240]}")
                body = resp.json() if "json" in resp.headers.get("content-type", "").lower() else {"text": resp.text}
                transcript = str(body.get("text") or "").strip() if isinstance(body, dict) else str(body).strip()
                return {"ok": True, "model_type": model_type, "reply": transcript[:120] or "(empty)"}

        # chat or vlm
        ssl_ctx = await get_shared_ssl_context_async()
        client = AsyncOpenAI(
            http_client=DefaultAsyncHttpxClient(verify=ssl_ctx),
            api_key=provider.api_key or "EMPTY",
            base_url=provider.base_url.rstrip("/"),
            timeout=provider.timeout_seconds,
        )
        try:
            resp = await client.chat.completions.create(
                model=model_identifier,
                messages=[{"role": "user", "content": "请仅回复 OK"}],
                max_tokens=16,
                temperature=0.0,
            )
            reply = (resp.choices[0].message.content or "").strip() if resp.choices else ""
            return {"ok": True, "model_type": model_type, "reply": reply[:120]}
        finally:
            await client.close()

    async def test_provider_connection(self, provider_name: str) -> Dict[str, Any]:
        """Two-step provider check: HTTP reachability + GET /models auth verification."""
        from .net_guard import build_pinned_async_client, request_bounded_bytes, resolve_outbound_endpoint

        provider = self.get_provider(provider_name)
        if provider is None:
            raise RuntimeError(f"供应商 '{provider_name}' 不存在")
        clean_base = provider.base_url.strip().rstrip("/")
        if not clean_base:
            raise RuntimeError(f"供应商 '{provider_name}' 未填写 Base URL")
        t0 = time.perf_counter()
        headers: Dict[str, str] = {}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        try:
            endpoint = await resolve_outbound_endpoint(f"{clean_base}/models", require_public_network=False)
            async with await build_pinned_async_client(
                endpoint,
                timeout=min(20.0, provider.timeout_seconds),
                allow_env_proxy=True,
            ) as http:
                status_code, _, raw_bytes = await request_bounded_bytes(
                    http,
                    "GET",
                    endpoint.url,
                    max_bytes=2 * 1024 * 1024,
                    headers=headers,
                )
        except Exception as exc:
            msg = str(exc)
            if provider.api_key and len(provider.api_key) >= 4:
                msg = msg.replace(provider.api_key, "***")
            return {
                "ok": False,
                "network_ok": False,
                "api_key_valid": False,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "error": f"无法连接到 {clean_base}: {msg}",
            }
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if status_code in (401, 403):
            return {
                "ok": False,
                "network_ok": True,
                "api_key_valid": False,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "error": f"鉴权失败 (HTTP {status_code})，请检查 API Key",
            }
        if status_code >= 400:
            return {
                "ok": True,
                "network_ok": True,
                "api_key_valid": None,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "note": f"服务可达，但 /models 返回 HTTP {status_code}（部分中转或原生端点不支持列表接口）",
            }
        model_count = 0
        try:
            body = json.loads(raw_bytes.decode("utf-8", errors="replace"))
            items = body.get("data") if isinstance(body, dict) else body
            if isinstance(items, list):
                model_count = len(items)
        except Exception:
            pass
        return {
            "ok": True,
            "network_ok": True,
            "api_key_valid": True,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "model_count": model_count,
        }

    def get_provider(self, provider_name: str) -> Optional[ModelProviderConfig]:
        return next((p for p in self._config_manager.config.models.providers if p.name == provider_name), None)

    def resolve_task_info(self, task_name: str) -> Optional[Tuple[ModelProviderConfig, ModelTaskConfig]]:
        try:
            return self._resolve_task(task_name)
        except RuntimeError:
            return None


def _detect_image_embedding_protocol(base_url: str) -> str:
    clean_base = base_url.strip().rstrip("/")
    parsed = urlsplit(clean_base)
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    if (host == "dashscope.aliyuncs.com" or _DASHSCOPE_WORKSPACE_RE.fullmatch(host)) and path in _DASHSCOPE_BASE_PATHS:
        return "dashscope"
    if host == "ark.cn-beijing.volces.com" and path in _ARK_BASE_PATHS:
        return "ark"
    if host in _SILICONFLOW_HOSTS:
        return "siliconflow"
    return "openai"


def _cosine_similarity(a: List[float], b: List[float]) -> Optional[float]:
    if not a or len(a) != len(b):
        return None
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return None
    return dot / (na * nb)


def _extract_image_embedding_vector(protocol: str, body: Any) -> List[Any]:
    if not isinstance(body, dict):
        raise RuntimeError("图片向量响应不是 JSON 对象")
    if protocol == "dashscope":
        embeddings = (body.get("output") or {}).get("embeddings") or []
        if embeddings and isinstance(embeddings[0], dict) and "embedding" in embeddings[0]:
            return list(embeddings[0]["embedding"])
        raise RuntimeError(f"百炼图片向量响应缺少 output.embeddings[0].embedding: {str(body)[:200]}")
    if protocol == "ark":
        data = body.get("data")
        if isinstance(data, dict) and "embedding" in data:
            return list(data["embedding"])
        if isinstance(data, list) and data and isinstance(data[0], dict) and "embedding" in data[0]:
            return list(data[0]["embedding"])
        raise RuntimeError(f"火山方舟图片向量响应缺少 data.embedding: {str(body)[:200]}")
    data = body.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict) and "embedding" in data[0]:
        return list(data[0]["embedding"])
    if isinstance(data, dict) and "embedding" in data:
        return list(data["embedding"])
    raise RuntimeError(f"图片向量响应缺少 embedding 字段: {str(body)[:200]}")
