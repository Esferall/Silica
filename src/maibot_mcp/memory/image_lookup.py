"""Resolve a camera/upload digest to the scoped asset saved after normalization."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .a_memorix.core.storage.metadata_store import MetadataStore


class AmbiguousImage(ValueError):
    """A partial digest identifies more than one visible image."""


def visible_hash(
    store: MetadataStore,
    prefix: str,
    chats: list[str],
    *,
    current_ref: str = "",
) -> str:
    """Only follow an explicit occurrence link. Multiple images can share a message."""
    if not chats or not re.fullmatch("[0-9a-f]{16,64}", prefix):
        return ""
    if current_ref:
        current = store.get_image_occurrence_by_ref(current_ref)
        if (
            current and current.get("status") == "active" and current.get("scope_type") == "chat"
            and current.get("chat_id") == chats[0]
        ):
            asset = store.get_image_asset(str(current["asset_id"]))
            if asset and asset.get("status") == "active":
                return str(asset["content_hash"])

    # Match either the actual stored bytes or a source SHA saved with a
    # caption. Use the indexed external ID prefix, then verify the full SHA
    # and the chat on both ends of the link. Never guess by message ID.
    # Keep SQLite on the narrow prefix indexes. CROSS JOIN fixes the loop
    # order so a large chat never becomes the starting point for this lookup.
    slots = ",".join("?" for _ in chats)
    rows = store.query(
        f"""
        WITH stored AS MATERIALIZED (
          SELECT asset_id,content_hash,status FROM image_assets WHERE content_hash GLOB ?
        ), caption_refs AS MATERIALIZED (
          SELECT paragraph_hash,source_type FROM external_memory_refs WHERE external_id GLOB ?
        ), candidates(request_hash,digest) AS (
          SELECT a.content_hash,a.content_hash FROM stored a
          WHERE a.status='active'
            AND EXISTS (
              SELECT 1 FROM image_occurrences o
              WHERE o.asset_id=a.asset_id AND o.status='active'
                AND (o.scope_type='global' OR (o.scope_type='chat' AND o.chat_id IN ({slots})))
            )
          UNION
          SELECT json_extract(p.metadata,'$.image_sha256'),a.content_hash FROM caption_refs r
          CROSS JOIN paragraphs p ON p.hash=r.paragraph_hash
          CROSS JOIN image_occurrences o ON o.external_ref=json_extract(
            CASE WHEN json_valid(p.metadata) THEN p.metadata ELSE '{{}}' END, '$.external_ref')
          CROSS JOIN image_assets a ON a.asset_id=o.asset_id
          WHERE r.source_type='image_caption'
            AND COALESCE(p.is_deleted,0)=0 AND a.status='active' AND o.status='active'
            AND o.scope_type='chat' AND o.chat_id IN ({slots})
            AND CASE WHEN json_valid(p.metadata) THEN
              json_extract(p.metadata,'$.chat_id')=o.chat_id
              AND json_extract(p.metadata,'$.image_sha256') GLOB ?
              AND length(json_extract(p.metadata,'$.image_sha256'))=64
            ELSE 0 END
        )
        SELECT request_hash,digest FROM candidates
        """,
        (prefix + "*", "img_" + prefix[:16] + "_*", *chats, *chats, prefix + "*"),
    )
    if len({row["request_hash"] for row in rows}) > 1:
        raise AmbiguousImage("有多张图片符合这个前缀，请提供完整的图片哈希。")
    if len(rows) > 1:
        # A single upload may have both full-resolution and resized copies.
        # Prefer its byte-exact asset. Never pick an arbitrary resized copy.
        for row in rows:
            if row["request_hash"] == row["digest"]:
                return str(row["digest"])
        raise AmbiguousImage("这张图片有多个处理版本，请使用具体版本的图片哈希。")
    return str(rows[0]["digest"]) if rows else ""
