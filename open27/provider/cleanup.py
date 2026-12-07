# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Clean up recent chat history (CR25): a one-time action for when CODIE keeps repeating something broken.

CODIE sends its recent chat history with every conversation request, so one bad reply (emoji or markdown read
aloud, an empty reply, the same reply again and again) keeps teaching the model the habit until it falls out of
the history. :func:`scan` reads the recent history of the current slot and lists the assistant replies likely to be
causing it, each with its reasons, and changes nothing. :func:`apply` saves the text of the chosen records to a local
file, then deletes them with CODIE's delete call. CODIE can't edit a saved message or put one back.
"""

from __future__ import annotations

import datetime
import difflib
import json
import os
import re
from pathlib import Path
from typing import Any

from ..transport import errors
from .relay import SpeakableText

RECENT = 60           # records read by default: about what CODIE sends with each conversation request (56 seen)
MAX_RECENT = 1000
REPEAT_RATIO = 0.9    # near-identical, not merely similar
REPEAT_MIN_CHARS = 25  # short stock replies ("Good night!") are fair to repeat
BATCH = 500           # CODIE's limit per delete call

REASONS = {
    "formatting": "Has emoji or markdown, which a voice reads out and the model copies",
    "empty": "Empty or no words",
    "repeat": "Nearly the same as an earlier reply",
}


async def recent_history(client: Any, slot: int, limit: int = RECENT) -> list[dict[str, Any]]:
    """The newest ``limit`` records (or a few more: pages hold whole turns) of ``slot``, oldest first."""
    pages: list[list[dict[str, Any]]] = []
    count, cursor = 0, None
    while count < limit:
        page = await client.chat_history_page(slot, limit=min(100, limit - count), cursor=cursor)
        items = [i for i in page.get("items") or [] if isinstance(i, dict)]
        pages.append(items)
        count += len(items)
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor or not items:
            break
    return [item for page in reversed(pages) for item in page]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", text.lower())).strip()


def find_problems(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The assistant text replies likely to keep teaching the model a bad habit, oldest first, each with
    ``reasons`` and the user message it answered (the user record just before it, if any)."""
    found: list[dict[str, Any]] = []
    earlier: list[str] = []
    last_user: dict[str, Any] | None = None
    for record in records:
        role, kind = record.get("role"), record.get("content_type") or "text"
        content = record.get("content") if isinstance(record.get("content"), str) else ""
        if kind != "text":
            continue
        if role == "user":
            last_user = record
            continue
        if role != "assistant":
            continue
        reasons = []
        speakable = SpeakableText()
        cleaned = speakable.feed(content)
        if speakable.removed:
            reasons.append("formatting")
        if not any(ch.isalnum() for ch in cleaned):
            reasons.append("empty")
        normal = _norm(cleaned)
        if len(normal) >= REPEAT_MIN_CHARS and any(
                difflib.SequenceMatcher(None, normal, before, autojunk=False).ratio() >= REPEAT_RATIO for before in earlier):
            reasons.append("repeat")
        if normal:
            earlier.append(normal)
        if reasons:
            found.append({"chat_id": record.get("chat_id"), "created_at": record.get("created_at", ""), "content": content,
                          "reasons": reasons, "why": [REASONS[r] for r in reasons],
                          "answered": {"chat_id": last_user.get("chat_id"), "content": last_user.get("content", "")} if last_user else None})
        last_user = None  # a user message answers to the first reply after it
    return found


async def scan(client: Any, limit: int = RECENT) -> dict[str, Any]:
    """The preview: changes nothing on CODIE."""
    limit = max(1, min(MAX_RECENT, int(limit)))
    slot = await client.current_slot()
    records = await recent_history(client, slot, limit)
    return {"slot": slot, "checked": len(records), "limit": limit, "found": find_problems(records)}


async def apply(client: Any, chat_ids: list[str], *, slot: int, limit: int, backup_dir: Path) -> dict[str, Any]:
    """Delete the chosen records of ``slot``. Each must still be in the recent history and the slot must still be
    the current one (else nothing is deleted: scan again). The text of every record is saved to ``backup_dir``
    before the first delete. Stops at the first refusal and reports what was and wasn't removed."""
    ids = list(dict.fromkeys(str(i) for i in chat_ids))
    if not ids:
        raise errors.InvalidRequest("Choose at least one message to remove")
    if await client.current_slot() != slot:
        raise errors.Conflict("CODIE switched character since the check; check again")
    records = {r.get("chat_id"): r for r in await recent_history(client, slot, max(1, min(MAX_RECENT, int(limit))))}
    missing = [i for i in ids if i not in records]
    if missing:
        raise errors.Conflict(f"{len(missing)} of the chosen messages are no longer in the recent history; check again")
    backup = _backup(backup_dir, slot, [records[i] for i in ids])
    removed: list[str] = []
    try:
        for start in range(0, len(ids), BATCH):
            batch = ids[start:start + BATCH]
            result = await client.delete_chat_items(slot, batch)
            gone = result.get("deleted_chat_ids")
            removed.extend(gone if isinstance(gone, list) else batch)
    except errors.Open27Error as exc:
        return {"removed": len(removed), "not_removed": len(ids) - len(removed), "backup": str(backup),
                "error": exc.to_dict()}
    return {"removed": len(removed), "not_removed": len(ids) - len(removed), "backup": str(backup)}


def _backup(folder: Path, slot: int, records: list[dict[str, Any]]) -> Path:
    """Save the records about to be removed (private conversation text: kept on this computer only)."""
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = folder / f"removed-{stamp}-slot{slot}.json"
    n = 1
    while path.exists():
        n += 1
        path = folder / f"removed-{stamp}-slot{slot}-{n}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"saved_at": stamp, "slot": slot, "records": records}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    if os.name == "posix":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path
