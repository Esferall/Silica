"""Workspace hook installer & pure evaluator for agy Path-B turn termination (K=2 -> K=1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import json
import os
import sys

HOOK_NAME = "maibot-turn-settle"
HOOK_SCRIPT_FILENAME = "turn_settle_hook.py"
HOOK_STATE_FILENAME = "turn_settle_state.json"

_GUARDRAIL_RETRYABLE_ERRORS = frozenset({"sensitive_leak", "draft_leak", "empty_reply"})


def _parse_json_maybe(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    idx = text.find("{")
    if idx < 0:
        return None
    try:
        parsed, _end = json.JSONDecoder().raw_decode(text, idx)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def evaluate_hook_event(
    event_data: Dict[str, Any],
    state: Dict[str, Any],
    *, settlement_tools: tuple[str, ...] = (),
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Evaluate one agy hook stdin payload against persisted turn state.

    Returns (hook_stdout_dict, next_state_dict). Kept in lockstep with the
    stdlib-only standalone script written into each workspace's `.agents/`.
    """
    next_state: Dict[str, Any] = {
        "expected_batch_id": str(state.get("expected_batch_id") or "").strip(),
        "accepted_batch_ids": [
            str(b).strip() for b in (state.get("accepted_batch_ids") or []) if str(b or "").strip()
        ],
        "settled": bool(state.get("settled", False)),
        "tool": str(state.get("tool") or ""),
    }
    ev = str(event_data.get("hookEventName") or "").strip()

    if ev == "PreInvocation":
        inv_num = int(event_data.get("invocationNum") or 0)
        if inv_num <= 0:
            next_state["settled"] = False
            next_state["tool"] = ""
            return {}, next_state
        if next_state["settled"]:
            next_state["settled"] = False
            return {"terminationBehavior": "terminate"}, next_state
        return {}, next_state

    if ev == "Stop":
        next_state["settled"] = False
        return {"decision": "allow"}, next_state

    if ev != "PostToolUse":
        return {}, next_state

    if event_data.get("error"):
        return {}, next_state

    tool_call = event_data.get("toolCall") if isinstance(event_data.get("toolCall"), dict) else {}
    raw_name = str(tool_call.get("name") or "").strip()
    raw_args = (
        tool_call.get("args")
        if isinstance(tool_call.get("args"), dict)
        else (tool_call.get("arguments") if isinstance(tool_call.get("arguments"), dict) else {})
    )

    effective_tool = raw_name
    tool_args: Dict[str, Any] = raw_args
    if raw_name == "call_mcp_tool":
        server_name = str(raw_args.get("ServerName") or raw_args.get("server_name") or "").strip()
        if server_name and server_name != "maibot-mcp":
            return {}, next_state
        effective_tool = str(raw_args.get("ToolName") or raw_args.get("tool_name") or "").strip()
        inner_args = (
            raw_args.get("Arguments")
            if isinstance(raw_args.get("Arguments"), dict)
            else raw_args.get("arguments")
        )
        if isinstance(inner_args, dict):
            tool_args = inner_args

    if effective_tool not in ("execute_reply", "send_and_wait", "plan_reply", "send_voice", *settlement_tools):
        return {}, next_state

    out_obj = _parse_json_maybe(event_data.get("result"))
    if out_obj is None:
        return {}, next_state

    if out_obj.get("stale") is True:
        updated_chat = out_obj.get("updated_chat")
        if isinstance(updated_chat, dict):
            rec_bid = str(updated_chat.get("batch_id") or "").strip()
            if rec_bid and rec_bid not in next_state["accepted_batch_ids"]:
                next_state["accepted_batch_ids"].append(rec_bid)
        return {}, next_state

    wait_res = out_obj.get("wait_result") if isinstance(out_obj.get("wait_result"), dict) else None
    if (
        out_obj.get("rotate_context") is True
        or out_obj.get("clear_context_triggered") is True
        or (
            wait_res is not None
            and (wait_res.get("rotate_context") is True or wait_res.get("clear_context_triggered") is True)
        )
    ):
        next_state["settled"] = True
        next_state["tool"] = effective_tool
        return {}, next_state

    valid_bids = set(next_state["accepted_batch_ids"])
    if next_state["expected_batch_id"]:
        valid_bids.add(next_state["expected_batch_id"])
    arg_bid = str(tool_args.get("batch_id") or "").strip()
    if valid_bids and arg_bid and arg_bid not in valid_bids:
        return {}, next_state

    settled = False
    if out_obj.get("ok") is True or out_obj.get("already_settled") is True:
        if effective_tool in ("execute_reply", "send_and_wait"):
            settled = True
        elif effective_tool in ("send_voice", *settlement_tools):
            if out_obj.get("batch_settled") is True or out_obj.get("already_settled") is True:
                settled = True
        elif effective_tool == "plan_reply":
            action = str(tool_args.get("action") or "reply").strip().lower()
            if action in ("silence", "wait") or out_obj.get("already_settled") is True:
                settled = True
    elif (
        effective_tool in ("execute_reply", "send_and_wait")
        and out_obj.get("ok") is False
        and isinstance(out_obj.get("send_receipt"), dict)
        and out_obj.get("error")
        and str(out_obj.get("error_type") or "") not in _GUARDRAIL_RETRYABLE_ERRORS
    ):
        settled = True

    if settled:
        next_state["settled"] = True
        next_state["tool"] = effective_tool
    return {}, next_state


_STANDALONE_HOOK_SCRIPT = r'''"""Stdlib-only agy workspace hook for Silica turn settlement (K=2 -> K=1)."""
import json
import os
import sys
from pathlib import Path

settlement_tools = ()  # plugin receipts
STATE_FILE = Path(__file__).resolve().parent / "turn_settle_state.json"
RETRYABLE_ERRORS = frozenset({"sensitive_leak", "draft_leak", "empty_reply"})


def _parse_json_maybe(raw):
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    idx = text.find("{")
    if idx < 0:
        return None
    try:
        parsed, _ = json.JSONDecoder().raw_decode(text, idx)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _load_state():
    try:
        if STATE_FILE.is_file():
            raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {}


def _save_state(state):
    try:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


def main():
    raw_in = sys.stdin.buffer.read()
    try:
        data = json.loads(raw_in) if raw_in.strip() else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}

    state = _load_state()
    expected_bid = str(state.get("expected_batch_id") or "").strip()
    accepted_bids = [str(b).strip() for b in (state.get("accepted_batch_ids") or []) if str(b or "").strip()]
    settled = bool(state.get("settled", False))
    tool_rec = str(state.get("tool") or "")

    ev = str(data.get("hookEventName") or "").strip()
    out = {}

    if ev == "PreInvocation":
        inv_num = int(data.get("invocationNum") or 0)
        if inv_num <= 0:
            settled = False
            tool_rec = ""
        elif settled:
            settled = False
            out = {"terminationBehavior": "terminate"}
    elif ev == "Stop":
        settled = False
        out = {"decision": "allow"}
    elif ev == "PostToolUse" and not data.get("error"):
        tc = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
        raw_name = str(tc.get("name") or "").strip()
        raw_args = (
            tc.get("args")
            if isinstance(tc.get("args"), dict)
            else (tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {})
        )
        eff_tool = raw_name
        tool_args = raw_args
        valid_server = True
        if raw_name == "call_mcp_tool":
            srv = str(raw_args.get("ServerName") or raw_args.get("server_name") or "").strip()
            if srv and srv != "maibot-mcp":
                valid_server = False
            eff_tool = str(raw_args.get("ToolName") or raw_args.get("tool_name") or "").strip()
            inner = raw_args.get("Arguments") if isinstance(raw_args.get("Arguments"), dict) else raw_args.get("arguments")
            if isinstance(inner, dict):
                tool_args = inner

        if valid_server and eff_tool in ("execute_reply", "send_and_wait", "plan_reply", "send_voice", *settlement_tools):
            out_obj = _parse_json_maybe(data.get("result"))
            if out_obj is not None:
                if out_obj.get("stale") is True:
                    uc = out_obj.get("updated_chat")
                    if isinstance(uc, dict):
                        rbid = str(uc.get("batch_id") or "").strip()
                        if rbid and rbid not in accepted_bids:
                            accepted_bids.append(rbid)
                else:
                    wres = out_obj.get("wait_result") if isinstance(out_obj.get("wait_result"), dict) else None
                    if (
                        out_obj.get("rotate_context") is True
                        or out_obj.get("clear_context_triggered") is True
                        or (
                            wres is not None
                            and (wres.get("rotate_context") is True or wres.get("clear_context_triggered") is True)
                        )
                    ):
                        settled = True
                        tool_rec = eff_tool
                    else:
                        valid_bids = set(accepted_bids)
                        if expected_bid:
                            valid_bids.add(expected_bid)
                        arg_bid = str(tool_args.get("batch_id") or "").strip()
                        if (not valid_bids) or (not arg_bid) or (arg_bid in valid_bids):
                            if out_obj.get("ok") is True or out_obj.get("already_settled") is True:
                                if eff_tool in ("execute_reply", "send_and_wait"):
                                    settled = True
                                    tool_rec = eff_tool
                                elif eff_tool in ("send_voice", *settlement_tools):
                                    if out_obj.get("batch_settled") is True or out_obj.get("already_settled") is True:
                                        settled = True
                                        tool_rec = eff_tool
                                elif eff_tool == "plan_reply":
                                    action = str(tool_args.get("action") or "reply").strip().lower()
                                    if action in ("silence", "wait") or out_obj.get("already_settled") is True:
                                        settled = True
                                        tool_rec = eff_tool
                            elif (
                                eff_tool in ("execute_reply", "send_and_wait")
                                and out_obj.get("ok") is False
                                and isinstance(out_obj.get("send_receipt"), dict)
                                and out_obj.get("error")
                                and str(out_obj.get("error_type") or "") not in RETRYABLE_ERRORS
                            ):
                                settled = True
                                tool_rec = eff_tool

    _save_state(
        {
            "expected_batch_id": expected_bid,
            "accepted_batch_ids": accepted_bids,
            "settled": settled,
            "tool": tool_rec,
        }
    )
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
'''


def install_turn_settle_hook(workspace_dir: Path, *, enabled: bool = True, settlement_tools: tuple[str, ...] = ()) -> None:
    """Install or remove the workspace `.agents/hooks.json` driver for single-invocation turn settlement."""
    agents_dir = workspace_dir.resolve() / ".agents"
    hooks_json_path = agents_dir / "hooks.json"
    hook_py_path = agents_dir / HOOK_SCRIPT_FILENAME
    state_path = agents_dir / HOOK_STATE_FILENAME

    if not enabled:
        state_path.unlink(missing_ok=True)
        if hooks_json_path.is_file():
            try:
                existing = json.loads(hooks_json_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and HOOK_NAME in existing:
                    existing.pop(HOOK_NAME, None)
                    if existing:
                        tmp = hooks_json_path.with_suffix(".tmp")
                        tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
                        os.replace(tmp, hooks_json_path)
                    else:
                        hooks_json_path.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
        return

    agents_dir.mkdir(parents=True, exist_ok=True)
    tmp_py = hook_py_path.with_suffix(".tmp")
    script = _STANDALONE_HOOK_SCRIPT.replace(
        "settlement_tools = ()  # plugin receipts", f"settlement_tools = {settlement_tools!r}"
    )
    tmp_py.write_text(script, encoding="utf-8")
    os.replace(tmp_py, hook_py_path)

    py_exe = sys.executable.replace("\\", "/")
    script_posix = hook_py_path.resolve().as_posix()
    cmd_str = f'"{py_exe}" "{script_posix}"'
    # Only tool events use matcher groups. agy expects lifecycle commands directly
    # in the event list and rejects all hooks in the file for an invalid entry.
    command = {"type": "command", "command": cmd_str, "timeout": 10}
    hook_entry: Dict[str, List[Dict[str, Any]]] = {
        "PostToolUse": [
            {
                "matcher": "|".join(("call_mcp_tool", "execute_reply", "send_and_wait", "plan_reply", "send_voice", *settlement_tools)),
                "hooks": [command],
            }
        ],
        "PreInvocation": [command],
        "Stop": [command],
    }

    merged_hooks: Dict[str, Any] = {}
    if hooks_json_path.is_file():
        try:
            loaded = json.loads(hooks_json_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                merged_hooks = loaded
        except (OSError, ValueError):
            merged_hooks = {}
    merged_hooks[HOOK_NAME] = hook_entry
    tmp_json = hooks_json_path.with_suffix(".tmp")
    tmp_json.write_text(json.dumps(merged_hooks, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_json, hooks_json_path)
    reset_turn_settle_state(workspace_dir, expected_batch_id="")


def reset_turn_settle_state(workspace_dir: Path, *, expected_batch_id: str = "") -> None:
    """Reset the per-turn hook state file before writing a new user turn to agy stdin."""
    agents_dir = workspace_dir.resolve() / ".agents"
    if not agents_dir.is_dir():
        return
    state_path = agents_dir / HOOK_STATE_FILENAME
    payload = {
        "expected_batch_id": expected_batch_id.strip(),
        "accepted_batch_ids": [expected_batch_id.strip()] if expected_batch_id.strip() else [],
        "settled": False,
        "tool": "",
    }
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, state_path)
