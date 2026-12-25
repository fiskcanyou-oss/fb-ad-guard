import datetime
import json
import os
from pathlib import Path
from urllib import error, parse, request

API_VERSION = "v27.0"
WIB = datetime.timezone(datetime.timedelta(hours=7))

TG_TOKEN = os.environ["TG_BOT_TOKEN"].strip()
TG_CHAT_ID = str(os.environ["TG_CHAT_ID"]).strip()
META_ACCESS_TOKEN = os.environ.get("META_ACCESS_TOKEN", "").strip()
FB_AD_ACCOUNT_ID = os.environ.get("FB_AD_ACCOUNT_ID", "").strip()
WHITELIST_CAMPAIGNS = {
    x.strip().lower()
    for x in os.environ.get("WHITELIST_CAMPAIGNS", "").split(",")
    if x.strip()
}
ALLOW_WRITE = os.environ.get("ALLOW_WRITE", "0").strip() == "1"

STATE_FILE = Path("approval_state.json")
PENDING_FILE = Path("pending_approvals.json")


def now_wib_str():
    return datetime.datetime.now(WIB).strftime("%Y%m%d_%H%M_WIB")


def load_json(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def tg_api(method, payload):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/{method}"
    data = parse.urlencode(payload).encode("utf-8")
    req = request.Request(url, data=data, method="POST")
    try:
        with request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"TG {method} HTTP {exc.code}: {body}") from exc


def normalize_act_id(raw_id):
    cleaned = raw_id.strip()
    if not cleaned:
        return ""
    return cleaned if cleaned.startswith("act_") else f"act_{cleaned}"


def is_whitelisted(ticket):
    if ticket.get("whitelist"):
        return True
    haystack = (
        f"{ticket.get('name', '')} "
        f"{ticket.get('campaign_id', '')} "
        f"{ticket.get('adset_id', '')}"
    ).lower()
    return any(tok in haystack for tok in WHITELIST_CAMPAIGNS)


def apply_meta_action(ticket, action):
    if not ALLOW_WRITE:
        return f"[DRY-RUN] 未修改 Meta（ALLOW_WRITE=0），拟执行 {action}"

    if not META_ACCESS_TOKEN or META_ACCESS_TOKEN.lower() in {"placeholder", "todo"}:
        raise RuntimeError("META_ACCESS_TOKEN 未配置为真实 Token")

    object_id = ticket.get("adset_id") or ticket.get("campaign_id")
    if not object_id:
        raise RuntimeError("工单缺少 adset_id / campaign_id")

    if action == "PAUSE":
        url = f"https://graph.facebook.com/{API_VERSION}/{object_id}"
        payload = parse.urlencode({"status": "PAUSED", "access_token": META_ACCESS_TOKEN}).encode("utf-8")
        req = request.Request(url, data=payload, method="POST")
        with request.urlopen(req, timeout=30) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        return f"已暂停 {object_id}: {res}"

    if action == "SCALE_20":
        info_url = (
            f"https://graph.facebook.com/{API_VERSION}/{object_id}?"
            + parse.urlencode({"fields": "daily_budget", "access_token": META_ACCESS_TOKEN})
        )
        with request.urlopen(info_url, timeout=30) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        current_budget = int(info["daily_budget"])
        new_budget = int(round(current_budget * 1.20))

        upd_url = f"https://graph.facebook.com/{API_VERSION}/{object_id}"
        payload = parse.urlencode(
            {"daily_budget": str(new_budget), "access_token": META_ACCESS_TOKEN}
        ).encode("utf-8")
        req = request.Request(upd_url, data=payload, method="POST")
        with request.urlopen(req, timeout=30) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        return f"已扩量 +20% ({current_budget} -> {new_budget}): {res}"

    raise RuntimeError(f"不支持的动作: {action}")


def main():
    state = load_json(STATE_FILE, {"offset": 0, "processed_callbacks": []})
    processed = set(state.get("processed_callbacks", []))
    pending = load_json(PENDING_FILE, {})
    act_id = normalize_act_id(FB_AD_ACCOUNT_ID)

    updates = tg_api(
        "getUpdates",
        {
            "offset": state.get("offset", 0),
            "timeout": 0,
            "allowed_updates": json.dumps(["callback_query"]),
        },
    ).get("result", [])

    if not updates:
        print("没有待处理的 Telegram 回调。")
        return

    max_update_id = state.get("offset", 0)
    summary_lines = []

    for upd in updates:
        upd_id = upd["update_id"]
        max_update_id = max(max_update_id, upd_id + 1)

        cb = upd.get("callback_query")
        if not cb:
            continue

        cb_id = str(cb["id"])
        from_id = str(cb.get("from", {}).get("id", ""))
        data = str(cb.get("data", ""))
        msg = cb.get("message", {})
        msg_chat_id = str(msg.get("chat", {}).get("id", ""))
        msg_id = msg.get("message_id")

        if from_id != TG_CHAT_ID:
            tg_api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "无权限操作", "show_alert": "true"})
            continue

        if cb_id in processed:
            tg_api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "该回调已处理", "show_alert": "false"})
            continue

        parts = data.split(":")
        if len(parts) != 3:
            tg_api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "回调格式无效", "show_alert": "true"})
            processed.add(cb_id)
            continue

        decision, approval_id, action = parts
        ticket = pending.get(
            approval_id,
            {
                "approval_id": approval_id,
                "account_id": act_id,
                "name": approval_id,
                "whitelist": False,
                "status": "PENDING",
            },
        )

        if ticket.get("status") == "DONE":
            tg_api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "工单已完成，幂等跳过", "show_alert": "false"})
            processed.add(cb_id)
            continue

        if decision == "REJECT" or action == "NONE":
            ticket["status"] = "DONE"
            ticket["result"] = "已驳回/维持"
            pending[approval_id] = ticket
            tg_api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "已记录驳回/维持", "show_alert": "false"})
            result_text = f"❌ {approval_id} 已驳回/维持"
        elif action == "PAUSE" and is_whitelisted(ticket):
            ticket["status"] = "DONE"
            ticket["result"] = "命中白名单，已拦截暂停"
            pending[approval_id] = ticket
            tg_api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "白名单资产，禁止暂停", "show_alert": "true"})
            result_text = f"🛡️ {approval_id} 命中白名单，已拦截暂停"
        else:
            try:
                outcome = apply_meta_action(ticket, action)
                ticket["status"] = "DONE"
                ticket["result"] = outcome
                pending[approval_id] = ticket
                tg_api("answerCallbackQuery", {"callback_query_id": cb_id, "text": f"已处理: {action}", "show_alert": "false"})
                result_text = f"✅ {approval_id} ({action}) -> {outcome}"
            except Exception as exc:
                ticket["result"] = f"失败: {exc}"
                pending[approval_id] = ticket
                tg_api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "执行失败，请看消息", "show_alert": "true"})
                result_text = f"🚨 {approval_id} ({action}) 失败: {exc}"

        summary_lines.append(result_text)
        processed.add(cb_id)

        if msg_chat_id and msg_id:
            orig_text = msg.get("text", "")
            updated_text = f"{orig_text}\n\n审批回执 ({now_wib_str()}):\n{result_text}"
            try:
                tg_api(
                    "editMessageText",
                    {
                        "chat_id": msg_chat_id,
                        "message_id": msg_id,
                        "text": updated_text[:4000],
                    },
                )
            except Exception:
                pass

    state["offset"] = max_update_id
    state["processed_callbacks"] = list(processed)[-500:]
    save_json(STATE_FILE, state)
    save_json(PENDING_FILE, pending)

    if summary_lines:
        tg_api(
            "sendMessage",
            {
                "chat_id": TG_CHAT_ID,
                "text": f"📋 审批执行汇总 ({now_wib_str()})\n" + "\n".join(summary_lines),
            },
        )
        print("\n".join(summary_lines))


if __name__ == "__main__":
    main()
