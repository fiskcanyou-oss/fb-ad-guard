import os
import json
import datetime
from urllib import request, parse

TG_TOKEN = os.environ["TG_BOT_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]
MODE = os.environ.get("MODE", "SHADOW")

# 印尼 WIB 时区 (UTC+7)
WIB = datetime.timezone(datetime.timedelta(hours=7))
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
        alerts.append(f"疑似卡量({spend_ratio*100:.0f}%)，可测出价$6.5-$7.0")

    return {
        "name": row["adset_name"],
        "account": row["account_id"],
        "spend": spend,
        "leads": leads,
        "cpl": f"${cpl:.2f}" if cpl is not None else "-",
        "action": action,
        "alerts": alerts,
    }


def fetch_data():
    if MODE == "SHADOW":
        # 影子测试数据，跑通 Telegram 后可替换为 Meta Graph API 拉取逻辑
        return [
            {
                "account_id": "act_DEMO_01",
                "adset_name": "ID_Lead_Broad_01",
                "spend": 18.5,
                "leads": 4,
                "daily_budget": 20.0,
                "balance": 25.0,
                "whitelist": False,
            },
            {
                "account_id": "act_DEMO_02",
                "adset_name": "ID_Lead_Core_Evergreen",
                "spend": 11.2,
                "leads": 0,
                "daily_budget": 20.0,
                "balance": 120.0,
                "whitelist": True,
            },
        ]
    # TODO: 在此接入 Meta Marketing API (insights + balance)
    return []


def send_telegram(text):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    data = parse.urlencode({
        "chat_id": TG_CHAT_ID,
        "text": text,
        "parse_mode": "Markdown",
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    with request.urlopen(request.Request(url, data=data), timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    rows = fetch_data()
    if not rows:
        send_telegram(f"ℹ️ *FB巡检* (`{run_id}`)：未拉取到广告组数据。")
        return

    lines = [f"📊 *印尼 FB 广告定时巡检*\n时间：`{run_id}` | 目标 CPL：≤ `$6.00`\n"]
    for row in rows:
        res = evaluate_adset(row)
        alert_str = f"\n  ⚠️ {'；'.join(res['alerts'])}" if res["alerts"] else ""
        lines.append(
            f"• *{res['name']}* (`{res['account']}`)\n"
            f"  花费 `${res['spend']:.2f}` | Lead `{res['leads']}` | CPL `{res['cpl']}`\n"
            f"  动作：`{res['action']}`{alert_str}"
        )

    send_telegram("\n".join(lines))


if __name__ == "__main__":
    main()
