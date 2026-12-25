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


def safe_answer_callback(cb_id, text, show_alert="false"):
    try:
        return tg_api(
            "answerCallbackQuery",
            {
                "callback_query_id": cb_id,
                "text": str(text)[:200],
                "show_alert": str(show_alert).lower(),
            },
        )
    except RuntimeError as exc:
        msg = str(exc)
        if "query is too old" in msg or "query ID is invalid" in msg:
            print(f"[WARN] 跳过过期回调回执 ({cb_id}): {msg}")
            return None
        raise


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
        payload = parse.urlencode(
            {"status": "PAUSED", "access_token": META_ACCESS_TOKEN}
        ).encode("utf-8")
        req = request.Request(url, data=payload, method="POST")
        with request.urlopen(req, timeout=30) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        return f"已暂停 {object_id}: {res}"

    if action == "SCALE_20":
        info_url = (
            f"https://graph.facebook.com/{API_VERSION}/{object_id}?"
            + parse.urlencode(
                {"fields": "daily_budget", "access_token": META_ACCESS_TOKEN}
            )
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
