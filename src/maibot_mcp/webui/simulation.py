"""Read-only transcript simulation; no Focus ingestion, tools, memory writes or OneBot transport."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from maibot_mcp.core.config import AppConfig
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.wait_delivery import build_authorized_chat_prompt


class SimulatedMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class SimulationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    session_id: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=4000)
    mode: Literal["preview", "generate"] = "preview"
    history: list[SimulatedMessage] = Field(default_factory=list, max_length=20)


def session_messages(
    cfg: AppConfig, req: SimulationRequest, kind: str, rows: list[dict[str, Any]], *, agent: bool = False,
) -> list[dict[str, Any]]:
    scope, _, _ = build_authorized_chat_prompt(
        cfg, scope_sid=req.session_id, scope_type=kind, compact=True
    )
    persona = {
        k: scope[k] for k in (
            "nickname", "alias_names", "personality", "behavior_style", "reply_style", "chat_prompts",
            "group_chat_prompt", "private_chat_prompt",
        ) if k in scope
    }
    override = cfg.chat_overrides.get(req.session_id)
    if override and override.custom_prompt:
        persona["custom_prompt"] = override.custom_prompt
    messages: list[dict[str, Any]] = [{
        "role": "system",
        "content": (
            ("在 WebUI 会话中按以下角色设定回复。" if agent else "在本地对话模拟中按以下角色设定回复。")
            + "仅返回聊天文本。没有工具、发信或记忆写入能力。"
            + json.dumps(persona, ensure_ascii=False)
        ),
    }]
    for row in rows:
        text = row["text"][:1500]
        if not row["is_self"] and kind == "group":
            text = f"[{row['sender_name'][:64]}] {text}"
        messages.append({"role": "assistant" if row["is_self"] else "user", "content": text})
    messages.extend(item.model_dump() for item in req.history)
    messages.append({"role": "user", "content": req.message})
    return messages


async def run_simulation(
    req: SimulationRequest,
    config: AppConfig,
    protocol: McpProtocolService,
    llm: OpenAICompatClient | None,
) -> dict[str, Any]:
    context = await asyncio.to_thread(protocol.simulation_context_sync, req.session_id)
    if context is None:
        raise HTTPException(status_code=404, detail="没有该会话")
    kind, rows = context
    messages = session_messages(config, req, kind, rows)
    task = "fast_model" if llm and llm.is_task_configured("fast_model") else "memory"
    selected = llm.resolve_task_info(task) if llm else None
    model = selected[1].model if selected else ""
    if req.mode == "preview":
        text = json.dumps(messages, ensure_ascii=False, indent=2)
    else:
        if llm is None or not selected:
            raise HTTPException(status_code=409, detail="请先设置快速模型或记忆任务使用的直连模型")
        try:
            async with asyncio.timeout(120):
                text = await llm.chat_completion(task, messages)
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail="模拟请求超时") from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail="模拟模型调用失败，请核对连接和模型配置") from exc
    return {"ok": True, "reply": text, "context_count": len(rows), "model": model}
