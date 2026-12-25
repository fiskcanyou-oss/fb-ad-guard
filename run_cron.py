import datetime
import json
import os
from urllib import error, parse, request

API_VERSION = "v27.0"
WIB = datetime.timezone(datetime.timedelta(hours=7))

TG_TOKEN = os.environ["TG_BOT_TOKEN"].strip()
TG_CHAT_ID = os.environ["TG_CHAT_ID"].strip()
MODE = os.environ.get("MODE", "SHADOW").strip().upper()

META_ACCESS_TOKEN = os.environ.get("META_ACCESS_TOKEN", "").strip()
FB_AD_ACCOUNT_ID = os.environ.get("FB_AD_ACCOUNT_ID", "").strip()
WHITELIST_CAMPAIGNS = {
    x.strip().lower()
    for x in os.environ.get("WHITELIST_CAMPAIGNS", "").split(",")
    if x.strip()
}
USE_DEMO = os.environ.get("USE_DEMO", "0").strip() == "1"

# 印尼 Lead 默认阈值（USD）
CPL_TARGET = 6.00
BALANCE_DIVISOR = float(os.environ.get("META_BALANCE_DIVISOR", "100.0"))
DEFAULT_DAILY_BUDGET = float(os.environ.get("DEFAULT_DAILY_BUDGET", "0.0"))

now_wib = datetime.datetime.now(WIB)
run_id = now_wib.strftime("%Y%m%d_%H%M_WIB")


def evaluate_adset(row):
    spend = float(row.get("spend", 0.0))
    leads = int(row.get("leads", 0))
    budget = float(row.get("daily_budget", 0.0))
    balance = float(row.get("balance", 0.0))
    whitelist = bool(row.get("whitelist", False))

    cpl = (spend / leads) if leads > 0 else None
    spend_ratio = (spend / budget) if budget > 0 else 0.0
    alerts = []
    action = "维持"

    if budget > 0 and balance < budget * 1.5:
        alerts.append(f"余额不足1.5天(${balance:.2f})")
    if leads == 0 and spend >= 10.0:
        alerts.append(f"零转化花费${spend:.2f}")
        action = "白名单仅告警" if whitelist else "建议降预算/排查出价"
    elif cpl is not None and leads >= 4 and cpl > 7.20:
        alerts.append(f"CPL超$7.20(${cpl:.2f})")
        action = "白名单仅告警" if whitelist else "建议暂停换素材"
    elif cpl is not None and cpl <= 6.00 and spend_ratio >= 0.80:
        action = "建议扩量 +20%"
    elif (cpl is None or cpl <= 6.00) and budget >= 15 and spend_ratio < 0.30:
        alerts.append(f"疑似卡量({spend_ratio*100:.0f}%), 可测出价$6.5-$7.0")

    return {
        "name": row.get("name", "Unknown"),
        "account_id": row.get("account_id", ""),
        "spend": spend,
        "leads": leads,
        "cpl": cpl,
        "action": action,
        "alerts": alerts,
    }


def normalize_act_id(raw_id):
    cleaned = raw_id.strip()
    if not cleaned:
        raise ValueError("缺少 FB_AD_ACCOUNT_ID")
    return cleaned if cleaned.startswith("act_") else f"act_{cleaned}"


def http_get_json(url, params=None, timeout=30):
    if params:
        url = f"{url}?{parse.urlencode(params)}"
    req = request.Request(url, method="GET")
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc


def extract_leads(actions):
    if not actions:
        return 0
    total = 0
    for item in actions:
        if item.get("action_type") == "lead":
            total += int(float(item.get("value", 0)))
    return total


def is_whitelisted(name, campaign_id):
    haystack = f"{name} {campaign_id}".lower()
    return any(token in haystack for token in WHITELIST_CAMPAIGNS)


def fetch_meta_rows():
    if not META_ACCESS_TOKEN or META_ACCESS_TOKEN.lower() in {"placeholder", "todo"}:
        raise RuntimeError("META_ACCESS_TOKEN 未配置为真实 Token")
    act_id = normalize_act_id(FB_AD_ACCOUNT_ID)
    day_str = now_wib.strftime("%Y-%m-%d")

    acct_info = http_get_json(
        f"https://graph.facebook.com/{API_VERSION}/{act_id}",
        params={
            "access_token": META_ACCESS_TOKEN,
            "fields": "name,balance,currency,account_status",
        },
    )
    raw_balance = float(acct_info.get("balance", 0.0))
    balance = raw_balance / BALANCE_DIVISOR if BALANCE_DIVISOR > 0 else raw_balance

    insights = http_get_json(
        f"https://graph.facebook.com/{API_VERSION}/{act_id}/insights",
        params={
            "access_token": META_ACCESS_TOKEN,
            "level": "campaign",
            "time_range": json.dumps({"since": day_str, "until": day_str}),
            "fields": "campaign_id,campaign_name,spend,actions",
            "limit": 100,
        },
    ).get("data", [])

    if not insights:
        return [
            {
                "name": acct_info.get("name") or f"无花费({day_str})",
                "account_id": act_id,
                "spend": 0.0,
                "leads": 0,
                "daily_budget": DEFAULT_DAILY_BUDGET,
                "balance": balance,
                "whitelist": True,
            }
        ]

    rows = []
    for item in insights:
        cid = str(item.get("campaign_id", ""))
        cname = item.get("campaign_name") or cid or "Unnamed Campaign"
        rows.append(
            {
                "name": cname,
                "account_id": act_id,
                "spend": float(item.get("spend", 0.0)),
                "leads": extract_leads(item.get("actions")),
                "daily_budget": DEFAULT_DAILY_BUDGET,
                "balance": balance,
                "whitelist": is_whitelisted(cname, cid),
            }
        )
    return rows


def demo_rows():
    return [
        {
            "name": "ID_Lead_Broad_01",
            "account_id": "act_DEMO_01",
            "spend": 18.50,
            "leads": 4,
            "daily_budget": 20.0,
            "balance": 25.0,
            "whitelist": False,
        },
        {
            "name": "ID_Lead_Core_Evergreen",
            "account_id": "act_DEMO_02",
            "spend": 11.20,
            "leads": 0,
            "daily_budget": 20.0,
            "balance": 60.0,
            "whitelist": True,
        },
    ]


def send_telegram(text):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    payload = parse.urlencode({"chat_id": TG_CHAT_ID, "text": text}).encode("utf-8")
    req = request.Request(url, data=payload, method="POST")
    with request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))

def load_json(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def build_approval_markup(approval_id, action):
    rows = []
    if action == "建议扩量 +20%":
        rows.append([
            {"text": "✅ 确认扩量 +20%", "callback_data": f"APPROVE:{approval_id}:SCALE_20"},
        ])
    elif action in {"建议暂停换素材", "建议降预算/排查出价"}:
        rows.append([
            {"text": "⏸ 确认暂停", "callback_data": f"APPROVE:{approval_id}:PAUSE"},
        ])
    rows.append([
        {"text": "❌ 驳回/维持", "callback_data": f"REJECT:{approval_id}:NONE"},
    ])
    return {"inline_keyboard": rows}


def send_telegram_with_markup(text, reply_markup=None):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    payload = {"chat_id": TG_CHAT_ID, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    data = parse.urlencode(payload).encode("utf-8")
    req = request.Request(url, data=data, method="POST")
    with request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def format_report(results, mode_label):
    lines = [
        "📊 印尼 FB 广告定时巡检",
        f"时间: {run_id} | 模式: {mode_label} | 目标 CPL: ≤ ${CPL_TARGET:.2f}",
    ]
    for r in results:
        cpl_str = f"${r['cpl']:.2f}" if r["cpl"] is not None else "-"
        lines.append("")
        lines.append(f"• {r['name']} ({r['account_id']})")
        lines.append(f"  花费 ${r['spend']:.2f} | Lead {r['leads']} | CPL {cpl_str}")
        lines.append(f"  动作: {r['action']}")
        for alert in r["alerts"]:
            lines.append(f"  ⚠️ {alert}")
    return "\n".join(lines)


def make_approval_id(account_id, name, action):
    raw = f"{run_id}|{account_id}|{name}|{action}".encode("utf-8")
    return "apr_" + hashlib.sha1(raw).hexdigest()[:10]


def dispatch_reports(rows, results):
    pending = load_json(PENDING_FILE, {})
    summary_msg = format_report(results, MODE)
    send_telegram_with_markup(summary_msg)
    print(summary_msg)

    for row, res in zip(rows, results):
        action = res["action"]
        if action not in {"建议扩量 +20%", "建议暂停换素材", "建议降预算/排查出价"}:
            continue

        approval_id = make_approval_id(res["account_id"], res["name"], action)
        pending[approval_id] = {
            "approval_id": approval_id,
            "account_id": res["account_id"],
            "campaign_id": row.get("campaign_id", ""),
            "adset_id": row.get("adset_id", ""),
            "name": res["name"],
            "action": action,
            "whitelist": bool(row.get("whitelist", False)),
            "created_at_wib": run_id,
            "status": "PENDING",
        }

        cpl_str = f"${res['cpl']:.2f}" if res["cpl"] is not None else "-"
        card_text = (
            f"🧾 待审批工单 ({approval_id})\n"
            f"账户: {res['account_id']} | 资产: {res['name']}\n"
            f"花费 ${res['spend']:.2f} | Lead {res['leads']} | CPL {cpl_str}\n"
            f"建议动作: {action}\n"
            f"模式: {MODE} | 手动触发 FB Ad Guard Apply Approval 处理"
        )
        send_telegram_with_markup(card_text, reply_markup=build_approval_markup(approval_id, action))

    save_json(PENDING_FILE, pending)


def main():
    try:
        rows = demo_rows() if USE_DEMO else fetch_meta_rows()
        results = [evaluate_adset(row) for row in rows]
        dispatch_reports(rows, results)
    except Exception as exc:
        err_msg = (
            "🚨 印尼 FB 广告巡检失败\n"
            f"时间: {run_id} | 账户: {FB_AD_ACCOUNT_ID or '未配置'}\n"
            f"原因: {exc}"
        )
        try:
            send_telegram(err_msg)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
