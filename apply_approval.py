import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

WIB_TZ = timezone(timedelta(hours=7))

PENDING_PATH = "pending_approvals.json"
STATE_PATH = "approval_state.json"

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
META_ACCESS_TOKEN = os.environ.get("META_ACCESS_TOKEN", "").strip()
ALLOW_WRITE = os.environ.get("ALLOW_WRITE", "0").strip() == "1"
WHITELIST_CAMPAIGNS = {
    x.strip()
    for x in os.environ.get("WHITELIST_CAMPAIGNS", "").split(",")
    if x.strip()
}
GRAPH_API_VERSION = os.environ.get("GRAPH_API_VERSION", "v27.0").strip()

APR_RE = re.compile(r"(apr_[0-9A-Za-z_-]+)")


def now_wib_str() -> str:
    return datetime.now(WIB_TZ).strftime("%Y%m%d_%H%M_WIB")


def log(msg: str) -> None:
    print(msg, flush=True)


def load_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except Exception as exc:
        log(f"[WARN] 读取 {path} 失败，使用默认值: {exc}")
        return default


def save_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def tg_api(method: str, payload: dict) -> dict:
    if not TG_BOT_TOKEN:
        raise RuntimeError("缺少 TG_BOT_TOKEN")
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/{method}"
    encoded = urllib.parse.urlencode(
        {k: v for k, v in payload.items() if v is not None}
    ).encode("utf-8")
    req = urllib.request.Request(url, data=encoded, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(body)
            if not parsed.get("ok"):
                raise RuntimeError(f"Telegram {method} 返回 ok=false: {body}")
            return parsed
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram {method} HTTP {exc.code}: {body}") from exc


def safe_answer_callback(callback_query_id: str, text: str = "已收到，等待执行") -> None:
    if not callback_query_id:
        return
    try:
        tg_api(
            "answerCallbackQuery",
            {
                "callback_query_id": callback_query_id,
                "text": text[:180],
                "show_alert": "false",
            },
        )
    except Exception as exc:
        log(f"[WARN] safe_answer_callback 跳过 ({callback_query_id}): {exc}")


def extract_approval_id(raw: str):
    m = APR_RE.search(raw or "")
    return m.group(1) if m else None


def parse_callback_data(raw_data: str):
    """
    兼容常见格式：
    - apr_xxx:PAUSE / apr_xxx:SCALE_20 / apr_xxx:REJECT
    - approve:apr_xxx / reject:apr_xxx / pause:apr_xxx
    - apr_xxx|approve / apr_xxx/reject
    - JSON 字符串 {"id": "...", "action": "..."}
    """
    data = (raw_data or "").strip()
    if not data:
        return None, None
    if data.startswith("{"):
        try:
            obj = json.loads(data)
            aid = obj.get("approval_id") or obj.get("id") or extract_approval_id(data)
            act = obj.get("action") or obj.get("decision") or "approve"
            return (aid.strip() if isinstance(aid, str) else aid), str(act).strip()
        except Exception:
            return extract_approval_id(data), None

    extracted = extract_approval_id(data)
    for sep in (":", "|", "/"):
        if sep in data:
            left, right = data.split(sep, 1)
            left, right = left.strip(), right.strip()
            if extracted == left:
                return left, right or "approve"
            if extracted == right:
                return right, left or "approve"
            return extracted or left, right or left

    return extracted or data, "approve"


def iter_pending_dicts(pending):
    if isinstance(pending, dict):
        if isinstance(pending.get("items"), dict):
            for k, v in pending["items"].items():
                if isinstance(v, dict):
                    yield str(k), v
        for k, v in pending.items():
            if k in ("items", "meta", "updated_at_wib"):
                continue
            if isinstance(v, dict):
                yield str(k), v
    elif isinstance(pending, list):
        for idx, v in enumerate(pending):
            if isinstance(v, dict):
                k = str(v.get("approval_id") or v.get("id") or idx)
                yield k, v


def find_approval_entry(pending, approval_id: str, raw_data: str = ""):
    candidates = []
    for cand in (
        (approval_id or "").strip(),
        extract_approval_id(approval_id or ""),
        extract_approval_id(raw_data or ""),
    ):
        if cand and cand not in candidates:
            candidates.append(cand)

    if isinstance(pending, dict):
        for cand in candidates:
            if cand in pending and isinstance(pending[cand], dict):
                return cand, pending[cand]
        items = pending.get("items")
        if isinstance(items, dict):
            for cand in candidates:
                if cand in items and isinstance(items[cand], dict):
                    return cand, items[cand]

    for k, v in iter_pending_dicts(pending):
        vid = str(v.get("approval_id") or v.get("id") or "").strip()
        if k in candidates or (vid and vid in candidates):
            return k, v

    return None, None


def execute_meta_action(entry: dict, decision: str) -> str:
    action_label = entry.get("action", "")
    campaign_id = str(entry.get("campaign_id", ""))
    adset_id = str(entry.get("adset_id", ""))
    account_id = str(entry.get("account_id", ""))
    is_whitelist = bool(entry.get("whitelist", False)) or (
        campaign_id in WHITELIST_CAMPAIGNS
    )

    decision_norm = (decision or "").strip().lower()
    if decision_norm in ("reject", "dismiss", "cancel", "驳回"):
        return f"[REJECTED] 已驳回/维持现状（动作: {action_label}）"

    is_pause = ("暂停" in action_label) or (decision_norm in ("pause", "stop"))
    if is_pause and is_whitelist:
        return f"[BLOCKED_WHITELIST] 白名单资产受保护，已拦截暂停（{account_id}/{campaign_id}）"

    if not ALLOW_WRITE:
        return f"[DRY-RUN] 演练模式未写库，拟执行: {decision} / {action_label}"

    if not META_ACCESS_TOKEN:
        return "[ERROR] ALLOW_WRITE=1 但缺少 META_ACCESS_TOKEN"

    if is_pause and adset_id and not adset_id.lower().startswith("adset_demo"):
        url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{adset_id}"
        payload = urllib.parse.urlencode(
            {"status": "PAUSED", "access_token": META_ACCESS_TOKEN}
        ).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            return f"[APPLIED] 已暂停 adset {adset_id}: {body[:120]}"
        except Exception as exc:
            return f"[ERROR] Meta 暂停失败 ({adset_id}): {exc}"

    return f"[SKIPPED] 暂未实现该写操作的自动执行（decision={decision}, action={action_label}）"


def update_card_and_receipt(
    msg_chat_id, msg_id, orig_text: str, approval_id: str, result_text: str
) -> None:
    stamp = now_wib_str()
    receipt_line = f"审批回执 ({stamp}):\n{result_text}"
    if not msg_chat_id or not msg_id:
        log(f"[WARN] 工单 {approval_id} 缺少 chat_id/message_id，跳过原卡回写")
        return

    updated_text = f"{orig_text}\n\n{receipt_line}" if orig_text else receipt_line
    try:
        tg_api(
            "editMessageText",
            {
                "chat_id": msg_chat_id,
                "message_id": msg_id,
                "text": updated_text[:4000],
                "reply_markup": json.dumps({"inline_keyboard": []}),
            },
        )
        log(f"[INFO] editMessageText 成功 ({approval_id})")
        return
    except Exception as exc:
        log(f"[WARN] editMessageText 失败 ({approval_id}): {exc}")

    try:
        tg_api(
            "editMessageReplyMarkup",
            {
                "chat_id": msg_chat_id,
                "message_id": msg_id,
                "reply_markup": json.dumps({"inline_keyboard": []}),
            },
        )
        log(f"[INFO] editMessageReplyMarkup 清钮成功 ({approval_id})")
    except Exception as rm_exc:
        log(f"[WARN] editMessageReplyMarkup 失败 ({approval_id}): {rm_exc}")

    try:
        tg_api(
            "sendMessage",
            {
                "chat_id": msg_chat_id,
                "reply_to_message_id": msg_id,
                "text": receipt_line[:4000],
            },
        )
        log(f"[INFO] reply 回执发送成功 ({approval_id})")
    except Exception as sm_exc:
        log(f"[WARN] reply 回执失败 ({approval_id}): {sm_exc}")


def main() -> int:
    if not TG_BOT_TOKEN:
        log("[ERROR] TG_BOT_TOKEN 为空，无法轮询回调")
        return 1

    pending = load_json(PENDING_PATH, {})
    state = load_json(STATE_PATH, {"offset": 0, "processed_callbacks": []})
    offset = int(state.get("offset") or 0)
    processed = set(state.get("processed_callbacks") or [])

    pending_count = sum(
        1 for _, v in iter_pending_dicts(pending) if v.get("status") == "PENDING"
    )
    log(
        f"[DEBUG] start apply_approval pending_type={type(pending).__name__} "
        f"pending_active={pending_count} offset={offset} allow_write={int(ALLOW_WRITE)}"
    )

    try:
        resp = tg_api(
            "getUpdates",
            {
                "offset": offset,
                "timeout": 0,
                "allowed_updates": json.dumps(["callback_query"]),
            },
        )
    except Exception as exc:
        log(f"[ERROR] getUpdates 失败: {exc}")
        return 1

    updates = resp.get("result") or []
    callbacks = [u for u in updates if isinstance(u, dict) and "callback_query" in u]
    log(f"[DEBUG] updates={len(updates)} callbacks={len(callbacks)}")

    summaries = []
    max_update_id = offset - 1

    for u in updates:
        uid = int(u.get("update_id", 0))
        if uid >= max_update_id:
            max_update_id = uid

        cq = u.get("callback_query")
        if not isinstance(cq, dict):
            continue

        cq_id = str(cq.get("id", ""))
        raw_data = str(cq.get("data", ""))
        safe_answer_callback(cq_id, "已接收审批指令")

        if cq_id and cq_id in processed:
            log(f"[INFO] 跳过已处理回调 callback_id={cq_id}")
            continue

        approval_id, decision = parse_callback_data(raw_data)
        key, entry = find_approval_entry(pending, approval_id or "", raw_data)
        log(
            f"[DEBUG] callback_id={cq_id} raw_data={raw_data!r} "
            f"matched_key={key!r} decision={decision!r}"
        )

        msg = cq.get("message") or {}
        msg_chat_id = msg.get("chat", {}).get("id") or TG_CHAT_ID
        msg_id = msg.get("message_id")
        orig_text = msg.get("text") or ""

        if not entry:
            keys_tail = [k for k, _ in iter_pending_dicts(pending)][-5:]
            log(
                f"[WARN] NOT_FOUND raw_data={raw_data!r} approval_id={approval_id!r} "
                f"keys_tail={keys_tail}"
            )
            line = f"• {approval_id or raw_data}: [NOT_FOUND] 未在 pending_approvals.json 找到工单"
            summaries.append(line)
            update_card_and_receipt(msg_chat_id, msg_id, orig_text, approval_id or cq_id, line)
            if cq_id:
                processed.add(cq_id)
            continue

        if entry.get("status") == "DONE":
            line = f"• {key}: [ALREADY_DONE] 已处理过，跳过重复执行"
            summaries.append(line)
            update_card_and_receipt(msg_chat_id, msg_id, orig_text, key, line)
            if cq_id:
                processed.add(cq_id)
            continue

        result_text = execute_meta_action(entry, decision or "approve")
        entry["status"] = "DONE"
        entry["decision"] = decision
        entry["result"] = result_text
        entry["handled_at_wib"] = now_wib_str()
        entry["callback_id"] = cq_id

        summary_line = f"• {key} ({entry.get('name', '')}): {result_text}"
        summaries.append(summary_line)
        update_card_and_receipt(msg_chat_id, msg_id, orig_text, key, result_text)

        if cq_id:
            processed.add(cq_id)

    if max_update_id >= offset:
        state["offset"] = max_update_id + 1
    state["processed_callbacks"] = sorted(processed)[-500:]
    state["updated_at_wib"] = now_wib_str()

    save_json(PENDING_PATH, pending)
    save_json(STATE_PATH, state)
    log(
        f"[DEBUG] saved state new_offset={state['offset']} "
        f"processed_count={len(state['processed_callbacks'])} summaries={len(summaries)}"
    )

    if summaries and TG_CHAT_ID:
        summary_msg = f"📋 审批执行汇总 ({now_wib_str()}):\n" + "\n".join(summaries)
        try:
            tg_api("sendMessage", {"chat_id": TG_CHAT_ID, "text": summary_msg[:4000]})
            log("[INFO] 审批执行汇总已推送")
        except Exception as exc:
            log(f"[WARN] 汇总推送失败: {exc}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
