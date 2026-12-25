import datetime
import hashlib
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
CPL_TARGET = float(os.environ.get("CPL_TARGET", "6.0"))
USE_DEMO = os.environ.get("USE_DEMO", "0").strip() == "1"
WHITELIST_CAMPAIGNS = {
    x.strip().lower()
    for x in os.environ.get("WHITELIST_CAMPAIGNS", "").split(",")
    if x.strip()
}

PENDING_FILE = Path("pending_approvals.json")
MODE = "DEMO" if USE_DEMO else "LIVE"
run_id = datetime.datetime.now(WIB).strftime("%Y%m%d_%H%M_WIB")


def normalize_act_id(raw_id):
    cleaned = raw_id.strip()
    if not cleaned:
        return ""
    return cleaned if cleaned.startswith("act_") else f"act_{cleaned}"


def load_json(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def demo_rows():
    return [
        {
            "campaign_id": "cmp_demo_01",
            "adset_id": "adset_demo_01",
            "name": "ID_Lead_Core_Evergreen",
            "account_id": "act_DEMO_02",
            "spend": 11.20,
            "leads": 0,
            "daily_budget": 20.0,
            "balance": 60.0,
            "whitelist": True,
        },
        {
            "campaign_id": "cmp_demo_02",
            "adset_id": "adset_demo_02",
            "name": "ID_Lead_Scale_Test",
            "account_id": "act_DEMO_02",
            "spend": 42.00,
            "leads": 10,
            "daily_budget": 50.0,
            "balance": 180.0,
            "whitelist": False,
        },
    ]


def fetch_meta_rows():
    act_id = normalize_act_id(FB_AD_ACCOUNT_ID)
    if not act_id:
        raise RuntimeError("FB_AD_ACCOUNT_ID 未配置")
    if not META_ACCESS_TOKEN:
        raise RuntimeError("META_ACCESS_TOKEN 未配置")

    query = parse.urlencode(
        {
            "level": "adset",
            "date_preset": "today",
            "fields": "campaign_id,adset_id,adset_name,spend,actions",
            "limit": "200",
            "access_token": META_ACCESS_TOKEN,
        }
    )
    url = f"https://graph.facebook.com/{API_VERSION}/{act_id}/insights?{query}"
    req = request.Request(url, method="GET")
    try:
        with request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Meta API HTTP {exc.code}: {body}") from exc

    rows = []
    for item in payload.get("data", []):
        leads = 0
        for act in item.get("actions", []) or []:
            if act.get("action_type") in {"lead", "onsite_conversion.lead_grouped"}:
                leads += int(float(act.get("value", 0)))
        name = item.get("adset_name") or item.get("adset_id") or "Unnamed"
        campaign_id = str(item.get("campaign_id", ""))
        adset_id = str(item.get("adset_id", ""))
        haystack = f"{name} {campaign_id} {adset_id}".lower()
        is_wl = any(tok in haystack for tok in WHITELIST_CAMPAIGNS)
        rows.append(
            {
                "campaign_id": campaign_id,
                "adset_id": adset_id,
                "name": name,
                "account_id": act_id,
                "spend": float(item.get("spend", 0.0)),
                "leads": leads,
                "whitelist": is_wl,
            }
        )
    return rows


def evaluate_adset(row):
    spend = float(row.get("spend", 0.0))
    leads = int(row.get("leads", 0))
    cpl = (spend / leads) if leads > 0 else None
    alerts = []

    if leads == 0 and spend >= CPL_TARGET * 1.5:
        action = "建议暂停换素材"
        alerts.append(f"花费 ${spend:.2f} 无 Lead")
    elif cpl is not None and cpl > CPL_TARGET * 1.3:
        action = "建议降预算/排查出价"
        alerts.append(f"CPL ${cpl:.2f} 超目标线")
    elif cpl is not None and cpl <= CPL_TARGET * 0.75 and leads >= 5:
        action = "建议扩量 +20%"
    else:
        action = "维持"

    return {
        "account_id": row.get("account_id", ""),
        "name": row.get("name", ""),
        "spend": spend,
        "leads": leads,
        "cpl": cpl,
        "action": action,
        "alerts": alerts,
    }


def send_telegram(text):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    payload = parse.urlencode({"chat_id": TG_CHAT_ID, "text": text}).encode("utf-8")
    req = request.Request(url, data=payload, method="POST")
    with request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def build_approval_markup(approval_id, action):
    rows = []
    if action == "建议扩量 +20%":
        rows.append(
            [{"text": "✅ 确认扩量 +20%", "callback_data": f"APPROVE:{approval_id}:SCALE_20"}]
        )
    elif action in {"建议暂停换素材", "建议降预算/排查出价"}:
        rows.append(
            [{"text": "⏸ 确认暂停", "callback_data": f"APPROVE:{approval_id}:PAUSE"}]
        )
    rows.append([{"text": "❌ 驳回/维持", "callback_data": f"REJECT:{approval_id}:NONE"}])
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
