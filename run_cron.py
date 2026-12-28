import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

WIB_TZ = timezone(timedelta(hours=7))

PENDING_PATH = os.environ.get("PENDING_PATH", "pending_approvals.json").strip()

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
META_ACCESS_TOKEN = os.environ.get("META_ACCESS_TOKEN", "").strip()
GRAPH_API_VERSION = os.environ.get("GRAPH_API_VERSION", "v27.0").strip()
USE_DEMO = os.environ.get("USE_DEMO", "0").strip() == "1"

TARGET_CPL = float(os.environ.get("TARGET_CPL", "6.0"))
NO_LEAD_PAUSE_SPEND = float(os.environ.get("NO_LEAD_PAUSE_SPEND", "10.0"))
SCALE_MIN_SPEND = float(os.environ.get("SCALE_MIN_SPEND", "20.0"))
MAX_PENDING_CARDS = int(os.environ.get("MAX_PENDING_CARDS", "12"))
TG_CHUNK_LIMIT = 3800

DEFAULT_ACCOUNT_ID = "act_435212854775114"
WHITELIST_CAMPAIGNS = {
    x.strip()
    for x in os.environ.get("WHITELIST_CAMPAIGNS", "").split(",")
    if x.strip()
}
WHITELIST_NAMES = {
    x.strip().lower()
    for x in os.environ.get("WHITELIST_NAMES", "evergreen,core").split(",")
    if x.strip()
}


def now_wib_str() -> str:
    return datetime.now(WIB_TZ).strftime("%Y%m%d_%H%M_WIB")


def log(msg: str) -> None:
    print(msg, flush=True)


def normalize_act_id(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    return s if s.startswith("act_") else f"act_{s}"


def parse_accounts() -> list[str]:
    raw_list = os.environ.get("META_AD_ACCOUNTS", "").strip()
    accounts: list[str] = []
    if raw_list:
        for part in raw_list.split(","):
            acct = normalize_act_id(part)
            if acct and acct not in accounts:
                accounts.append(acct)
    if not accounts:
        fallback = normalize_act_id(os.environ.get("META_AD_ACCOUNT_ID", ""))
        if fallback:
            accounts.append(fallback)
    if not accounts:
        accounts.append(DEFAULT_ACCOUNT_ID)
    return accounts


def load_token_slots() -> dict[str, str]:
    slots: dict[str, str] = {}
    for key, val in os.environ.items():
        if key.startswith("META_TOKEN_") and val.strip():
            slot = key.replace("META_TOKEN_", "", 1).strip().lower()
            slots[slot] = val.strip()
    if META_ACCESS_TOKEN and "default" not in slots:
        slots["default"] = META_ACCESS_TOKEN
    return slots


def load_account_token_map() -> dict[str, str]:
    raw = os.environ.get("META_ACCOUNT_TOKEN_MAP", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            result: dict[str, str] = {}
            for k, v in parsed.items():
                acct = normalize_act_id(str(k))
                slot = str(v or "").strip().lower()
                if acct and slot:
                    result[acct] = slot
            return result
    except Exception as exc:
        log(f"[WARN] 解析 META_ACCOUNT_TOKEN_MAP 失败: {exc}")
    return {}


def resolve_account_token(
    account_id: str,
    slots: dict[str, str],
    token_map: dict[str, str],
) -> tuple[str, str]:
    mapped_slot = token_map.get(account_id, "")
    if mapped_slot:
        if slots.get(mapped_slot):
            return slots[mapped_slot], mapped_slot
        return "", f"missing:{mapped_slot}"
    if slots.get("bm1"):
        return slots["bm1"], "bm1"
    if slots.get("default"):
        return slots["default"], "default"
    return "", "missing:none"


def mask_token_tail(token: str) -> str:
    return token[-4:] if len(token) >= 4 else "****"


def load_pending(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        log(f"[WARN] 读取 {path} 失败，使用空字典: {exc}")
        return {}


def save_pending(path: str, data: dict) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, path)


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


def split_message(text: str, limit: int = TG_CHUNK_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            for i in range(0, len(line), limit):
                chunks.append(line[i : i + limit])
            continue
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = line
        else:
            current += line
    if current:
        chunks.append(current)
    return chunks


def send_tg_chunks(text: str) -> None:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        log("[WARN] 缺少 TG_BOT_TOKEN 或 TG_CHAT_ID，跳过推送")
        return
    chunks = split_message(text)
    total = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        prefix = f"({idx}/{total})\n" if total > 1 else ""
        tg_api("sendMessage", {"chat_id": TG_CHAT_ID, "text": (prefix + chunk)[:4096]})


def extract_leads(actions) -> int:
    if not isinstance(actions, list):
        return 0
    lead_types = {
        "lead",
        "onsite_conversion.lead_grouped",
        "offsite_conversion.fb_pixel_lead",
    }
    total = 0
    for item in actions:
        if isinstance(item, dict) and item.get("action_type") in lead_types:
            try:
                total += int(float(item.get("value", 0)))
            except Exception:
                pass
    return total


def fetch_account_insights(account_id: str, token: str, slot: str) -> list[dict]:
    if not token:
        raise RuntimeError(f"账户 {account_id} 缺少可用 Token (slot={slot})")
    params = urllib.parse.urlencode(
        {
            "level": "adset",
            "date_preset": "today",
            "limit": "200",
            "fields": (
                "campaign_id,campaign_name,adset_id,adset_name,"
                "spend,actions,cost_per_action_type"
            ),
            "access_token": token,
        }
    )
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{account_id}/insights?{params}"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Graph API HTTP {exc.code} ({account_id}, slot={slot}, tok=..{mask_token_tail(token)}): {body[:220]}"
        ) from exc

    rows = parsed.get("data") or []
    normalized = []
    for row in rows:
        spend = float(row.get("spend") or 0.0)
        leads = extract_leads(row.get("actions"))
        cpl = (spend / leads) if leads > 0 else None
        name = (
            row.get("adset_name")
            or row.get("campaign_name")
            or row.get("adset_id")
            or "unknown"
        )
        normalized.append(
            {
                "account_id": account_id,
                "token_slot": slot,
                "campaign_id": str(row.get("campaign_id") or ""),
                "adset_id": str(row.get("adset_id") or ""),
                "name": str(name),
                "spend": spend,
                "leads": leads,
                "cpl": cpl,
            }
        )
    return normalized


def demo_rows(accounts: list[str]) -> list[dict]:
    rows = []
    for idx, acct in enumerate(accounts):
        rows.append(
            {
                "account_id": acct,
                "token_slot": "demo",
                "campaign_id": f"cmp_demo_{idx}_core",
                "adset_id": f"adset_demo_{idx}_core",
                "name": "ID_Lead_Core_Evergreen",
                "spend": 11.20,
                "leads": 0,
                "cpl": None,
            }
        )
        rows.append(
            {
                "account_id": acct,
                "token_slot": "demo",
                "campaign_id": f"cmp_demo_{idx}_scale",
                "adset_id": f"adset_demo_{idx}_scale",
                "name": "ID_Lead_Scale_Test",
                "spend": 42.00,
                "leads": 10,
                "cpl": 4.20,
            }
        )
    return rows


def is_whitelisted(row: dict) -> bool:
    cid = row.get("campaign_id", "")
    if cid and cid in WHITELIST_CAMPAIGNS:
        return True
    name_l = (row.get("name") or "").lower()
    return any(tok in name_l for tok in WHITELIST_NAMES if tok)


def evaluate_row(row: dict):
    spend = row["spend"]
    leads = row["leads"]
    cpl = row["cpl"]
    whitelist = is_whitelisted(row)

    if leads == 0 and spend >= NO_LEAD_PAUSE_SPEND:
        return "建议暂停换素材", "PAUSE", f"花费 ${spend:.2f} 无 Lead", whitelist
    if cpl is not None and cpl <= TARGET_CPL and spend >= SCALE_MIN_SPEND:
        return "建议扩量 +20%", "SCALE_20", None, whitelist
    return "保持观察", None, None, whitelist


def make_approval_id(row: dict, action_code: str) -> str:
    raw = (
        f"{row['account_id']}|{row['campaign_id']}|"
        f"{row['adset_id']}|{action_code}"
    )
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
    return f"apr_{digest}"


def send_approval_card(entry: dict, action_code: str, mode_label: str) -> None:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return
    cpl_str = f"${entry['cpl']:.2f}" if entry.get("cpl") is not None else "-"
    aid = entry["approval_id"]
    wl_text = "是（建议人工复核）" if entry.get("whitelist") else "否"
    text = (
        f"待审批工单 ({aid})\n"
        f"账户: {entry['account_id']} (slot: {entry.get('token_slot', 'default')})\n"
        f"资产: {entry['name']} | AdSet: {entry.get('adset_id') or '-'}\n"
        f"花费 ${entry['spend']:.2f} | Lead {entry['leads']} | CPL {cpl_str}\n"
        f"建议动作: {entry['action']} | 白名单保护: {wl_text}\n"
        f"模式: {mode_label} | 手动触发 FB Ad Guard Apply Approval 处理"
    )
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "确认执行", "callback_data": f"{aid}:{action_code}"[:64]},
                {"text": "驳回维持", "callback_data": f"{aid}:REJECT"[:64]},
            ]
        ]
    }
    tg_api(
        "sendMessage",
        {
            "chat_id": TG_CHAT_ID,
            "text": text[:4000],
            "reply_markup": json.dumps(keyboard, ensure_ascii=False),
        },
    )


def main() -> int:
    stamp = now_wib_str()
    mode_label = "DEMO" if USE_DEMO else "LIVE"
    accounts = parse_accounts()
    token_slots = load_token_slots()
    token_map = load_account_token_map()

    log(
        f"[INFO] start run_cron mode={mode_label} accounts={accounts} "
        f"slots={sorted(token_slots.keys())} mapped={len(token_map)} "
        f"whitelist_campaigns={len(WHITELIST_CAMPAIGNS)}"
    )

    pending = load_pending(PENDING_PATH)
    account_sections: list[str] = []
    new_entries: list[tuple[dict, str]] = []
    failed_accounts: list[str] = []
    failed_set: set[str] = set()

    if USE_DEMO:
        grouped = {
            acct: [r for r in demo_rows(accounts) if r["account_id"] == acct]
            for acct in accounts
        }
    else:
        grouped = {}
        for acct in accounts:
            token, slot = resolve_account_token(acct, token_slots, token_map)
            try:
                grouped[acct] = fetch_account_insights(acct, token, slot)
            except Exception as exc:
                log(f"[ERROR] 拉取账户 {acct} (slot={slot}) 失败: {exc}")
                failed_accounts.append(f"• {acct} [{slot}]: {exc}")
                failed_set.add(acct)
                grouped[acct] = []

    for acct in accounts:
        if acct in failed_set:
            continue
        rows = grouped.get(acct) or []
        slot = token_map.get(acct) or ("bm1" if token_slots.get("bm1") else "default")
        lines = [f"【{acct} | {slot}】"]
        if not rows:
            lines.append("• 今日暂无 insights 数据")
        for row in rows:
            action_label, action_code, warn_text, whitelist = evaluate_row(row)
            cpl_str = f"${row['cpl']:.2f}" if row["cpl"] is not None else "-"
            lines.append(
                f"• {row['name']} ({row['adset_id'] or acct})\n"
                f"  花费 ${row['spend']:.2f} | Lead {row['leads']} | CPL {cpl_str}\n"
                f"  动作: {action_label}"
            )
            if warn_text:
                lines.append(f"  ⚠️ {warn_text}")
            if whitelist and action_code:
                lines.append("  🛡️ 白名单保护命中")

            if action_code:
                aid = make_approval_id(row, action_code)
                existing = pending.get(aid) or {}
                existing_status = existing.get("status")

                entry = {
                    "approval_id": aid,
                    "account_id": acct,
                    "token_slot": row.get("token_slot", slot),
                    "campaign_id": row["campaign_id"],
                    "adset_id": row["adset_id"],
                    "name": row["name"],
                    "spend": row["spend"],
                    "leads": row["leads"],
                    "cpl": row["cpl"],
                    "action": action_label,
                    "action_code": action_code,
                    "whitelist": whitelist,
                    "last_seen_wib": stamp,
                    "created_at_wib": existing.get("created_at_wib", stamp),
                    "status": existing_status if existing_status in {"APPLIED", "REJECTED"} else "PENDING",
                }
                pending[aid] = entry

                # 仅在首次生成 PENDING 工单时发审批卡，避免每小时刷重单
                if existing_status is None:
                    new_entries.append((entry, action_code))

        account_sections.append("\n".join(lines))

    header = (
        f"📊 印尼 FB 广告定时巡检\n"
        f"时间: {stamp} | 模式: {mode_label} | 目标 CPL: ≤ ${TARGET_CPL:.2f} | 账户数: {len(accounts)}"
    )
    body_parts = [header] + account_sections
    if failed_accounts:
        body_parts.append("❌ 拉取失败账户:\n" + "\n".join(failed_accounts))

    try:
        send_tg_chunks("\n\n".join(body_parts))
    except Exception as exc:
        log(f"[ERROR] 巡检汇总推送失败: {exc}")

    sent_cards = 0
    for entry, action_code in new_entries:
        if sent_cards >= MAX_PENDING_CARDS:
            log(
                f"[WARN] 达到单轮工单上限 MAX_PENDING_CARDS={MAX_PENDING_CARDS}，"
                f"其余已落盘待下轮"
            )
            break
        try:
            send_approval_card(entry, action_code, mode_label)
            sent_cards += 1
        except Exception as exc:
            log(f"[WARN] 发送工单卡片失败 ({entry['approval_id']}): {exc}")

    save_pending(PENDING_PATH, pending)
    log(
        f"[INFO] finish run_cron accounts={len(accounts)} failed={len(failed_accounts)} "
        f"new_approvals={len(new_entries)} sent_cards={sent_cards}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
