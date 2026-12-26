from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Dict


def coerce_metadata_dict(value: Any) -> Dict[str, Any]:
    """返回字典，如果输入值不是字典则返回空字典。"""
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def is_stable_person_id(value: str | None) -> bool:
    """平台限定 ID 只能按结构化身份匹配，禁止回退到名字或正文子串。"""
    return bool(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]*:[^:\s]+", str(value or "").strip()))


def paragraph_has_person(metadata: Any, person_id: str) -> bool:
    ids = coerce_metadata_dict(metadata).get("person_ids")
    return isinstance(ids, list) and person_id.strip() in ids
