from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

PENDING_PATH = Path("pending_approvals.json")
OFFSET_PATH = Path("tg_update_offset.json")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def parse_token_map() -> dict[str, str]:
    raw = os.getenv("META_ACCOUNT_TOKEN_MAP", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(v).strip()}
    except Exception as exc:
        print(f"[WARN] META_ACCOUNT_TOKEN_MAP parse failed: {exc}", file=sys.stderr)
    return {}


def resolve_token(act_id: str, slot: str, token_map: dict[str, str]) -> str:
    bm1 = os.getenv("META_TOKEN_BM1", "").strip()
    bm2 = os.getenv("META_TOKEN_BM2", "").strip()
    fallback = os.getenv("META_ACCESS_TOKEN", "").strip()

    mapped = (token_map.get(act_id) or token_map.get(act_id.replace("act_", "")) or slot or "").lower()
    if mapped in {"bm1", "meta_token_bm1"} and bm1:
        return bm1
    if mapped in {"bm2", "meta_token_bm2"} and bm2:
        return bm2
    if mapped.startswith("eaa") or len(token_map.get(act_id, "")) > 40:
        return token_map[act_id]
    return bm1 or bm2 or fallback


def fetch_tg_updates(token: str, offset: int) -> list[dict[str, Any]]:
    if not token:
        return []
    params = {
        "offset": offset,
        "timeout": 5,
        "allowed_updates": json.dumps(["callback_query"]),
    }
    url = f"https://api.telegram.org/bot{token}/getUpdates?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload.get("result", []) if payload.get("ok") else []


def tg_post(token: str, method: str, payload: dict[str, Any]) -> None:
    if not token:
        return
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(f"[WARN] {method} HTTP {exc.code}: {body[:200]}")
    except Exception as exc:
        print(f"[WARN] {method} error: {exc}")


def answer_callback(token: str, callback_id: str, text: str) -> None:
    if not callback_id:
        return
    tg_post(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:180]})


def finalize_telegram_card(token: str, cq: dict[str, Any], status_line: str) -> None:
    msg = cq.get("message") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    message_id = msg.get("message_id")
    if chat_id is None or message_id is None:
        return

    tg_post(
        token,
        "editMessageReplyMarkup",
        {
            "chat_id": str(chat_id),
            "message_id": str(message_id),
            "reply_markup": json.dumps({"inline_keyboard": []}, ensure_ascii=False),
        },
    )

    orig_text = str(msg.get("text") or "").strip()
    if orig_text and status_line not in orig_text:
        updated_text = f"{orig_text}\n\n{status_line}"[:4000]
        tg_post(
            token,
            "editMessageText",
            {
                "chat_id": str(chat_id),
                "message_id": str(message_id),
                "text": updated_text,
                "disable_web_page_preview": "true",
            },
        )


def scale_adset_budget_20(adset_id: str, token: str, api_ver: str) -> tuple[bool, str]:
    read_url = (
        f"https://graph.facebook.com/{api_ver}/{adset_id}?"
        + urllib.parse.urlencode({"fields": "daily_budget,status", "access_token": token})
    )
    try:
        with urllib.request.urlopen(read_url, timeout=20) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        raw_budget = info.get("daily_budget")
        if raw_budget is None:
            return False, "missing daily_budget (may be CBO/lifetime budget)"
        old_budget = int(raw_budget)
        new_budget = int(
            (Decimal(old_budget) * Decimal("1.20")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )

        post_url = f"https://graph.facebook.com/{api_ver}/{adset_id}"
        body = urllib.parse.urlencode({"daily_budget": str(new_budget), "access_token": token}).encode("utf-8")
        req = urllib.request.Request(post_url, data=body, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        if res.get("success") is True or "id" in res:
            return True, f"daily_budget {old_budget} -> {new_budget}"
        return False, f"unexpected response: {res}"
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        return False, f"HTTP {exc.code}: {err_body[:300]}"
    except Exception as exc:
        return False, str(exc)


def parse_callback(cb_data: str) -> tuple[str, str] | None:
    s = cb_data.strip()
    if s.startswith("ap:"):
        return "approve", s[3:].strip()
    if s.startswith("rj:"):
        return "reject", s[3:].strip()
    if s.startswith("approve:"):
        return "approve", s[len("approve:") :].strip()
    if s.startswith("reject:"):
        return "reject", s[len("reject:") :].strip()
    return None


def main() -> None:
    tg_token = os.getenv("TG_BOT_TOKEN", "").strip()
    allow_write = os.getenv("ALLOW_WRITE", "0").strip().lower() in {"1", "true", "yes"}
    api_ver = os.getenv("GRAPH_API_VERSION", "v27.0").strip()
    token_map = parse_token_map()

    pending = load_json(PENDING_PATH, [])
    if isinstance(pending, dict):
        items = pending.get("items")
        if not isinstance(items, list):
            items = []
            pending["items"] = items
    elif isinstance(pending, list):
        items = pending
    else:
        pending = []
        items = pending

    offset_state = load_json(OFFSET_PATH, {"offset": 0})
    offset = int(offset_state.get("offset", 0))

    updates = fetch_tg_updates(tg_token, offset)
    max_next_offset = offset
    applied = 0
    now_iso = datetime.now(timezone.utc).isoformat()

    for upd in updates:
        uid = int(upd.get("update_id", 0))
        if uid + 1 > max_next_offset:
            max_next_offset = uid + 1

        cq = upd.get("callback_query")
        if not cq:
            continue

        cb_id = str(cq.get("id") or "")
        cb_data = str(cq.get("data") or "").strip()
        parsed = parse_callback(cb_data)
        print(f"[INFO] callback received: {cb_data} allow_write={allow_write} api={api_ver}")

        if not parsed:
            answer_callback(tg_token, cb_id, "未知回调指令")
            continue

        decision, target_id = parsed
        matched_item: dict[str, Any] | None = None
        for item in items:
            if not isinstance(item, dict):
                continue
            aid = str(item.get("id") or item.get("approval_id") or "")
            adset_id = str(item.get("adset_id") or "")
            if target_id and (target_id == aid or target_id == adset_id):
                matched_item = item
                break

        if not matched_item:
            print(f"[WARN] no pending item matched target_id={target_id}")
            answer_callback(tg_token, cb_id, f"未找到待审批工单: {target_id}")
            continue

        current_status = str(matched_item.get("status") or "PENDING")

        if decision == "reject
