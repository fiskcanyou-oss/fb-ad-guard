from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ_CACHE_PATH = Path("account_timezones.json")
PENDING_PATH = Path("pending_approvals.json")
OFFSET_PATH = Path("tg_update_offset.json")

OFFSET_FALLBACK: dict[float, str] = {
    -8.0: "America/Los_Angeles",
    -7.0: "America/Denver",
    -6.0: "America/Chicago",
    -5.0: "America/New_York",
    -3.0: "America/Sao_Paulo",
    0.0: "UTC",
    1.0: "Europe/Berlin",
    2.0: "Africa/Johannesburg",
    5.5: "Asia/Kolkata",
    7.0: "Asia/Jakarta",
    8.0: "Asia/Singapore",
}


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data: Any) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def normalize_act_id(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    return s if s.startswith("act_") else f"act_{s}"


def parse_accounts() -> list[str]:
    raw = os.getenv("META_AD_ACCOUNTS", "").strip()
    if not raw:
        return []
    seen: list[str] = []
    for part in raw.split(","):
        aid = normalize_act_id(part)
        if aid and aid not in seen:
            seen.append(aid)
    return seen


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


def resolve_token_and_slot(act_id: str, token_map: dict[str, str]) -> tuple[str, str]:
    bm1 = os.getenv("META_TOKEN_BM1", "").strip()
    bm2 = os.getenv("META_TOKEN_BM2", "").strip()
    fallback = os.getenv("META_ACCESS_TOKEN", "").strip()

    slot = token_map.get(act_id) or token_map.get(act_id.replace("act_", "")) or ""
    slot_norm = slot.lower()

    if slot_norm in {"bm1", "meta_token_bm1"} and bm1:
        return bm1, "bm1"
    if slot_norm in {"bm2", "meta_token_bm2"} and bm2:
        return bm2, "bm2"
    if slot.startswith("EAA") or len(slot) > 40:
        return slot, "mapped"
    if bm1:
        return bm1, "bm1"
    if bm2:
        return bm2, "bm2"
    return fallback, "default"


def http_get_json(url: str, timeout: int = 25) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "fb-ad-guard/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body[:400]}") from exc


def get_account_timezone(
    act_id: str,
    token: str,
    api_ver: str,
    cache: dict[str, Any],
    force_refresh: bool = False,
) -> str:
    if not force_refresh:
        cached = cache.get(act_id, {})
        if isinstance(cached, dict) and cached.get("timezone_name"):
            return str(cached["timezone_name"])

    qs = urllib.parse.urlencode(
        {
            "fields": "id,name,timezone_name,timezone_offset_hours_utc",
            "access_token": token,
        }
    )
    url = f"https://graph.facebook.com/{api_ver}/{act_id}?{qs}"
    tz_name = "Asia/Jakarta"
    offset: Any = None

    try:
        data = http_get_json(url)
        tz_name = (data.get("timezone_name") or "").strip()
        offset = data.get("timezone_offset_hours_utc")
        if not tz_name and offset is not None:
            tz_name = OFFSET_FALLBACK.get(float(offset), "Asia/Jakarta")
        if not tz_name:
            tz_name = "Asia/Jakarta"
    except Exception as exc:
        print(f"[WARN] timezone lookup failed for {act_id}: {exc}", file=sys.stderr)
        tz_name = str(cache.get(act_id, {}).get("timezone_name") or "Asia/Jakarta")

    cache[act_id] = {
        "timezone_name": tz_name,
        "timezone_offset_hours_utc": offset,
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    return tz_name


def account_local_window(tz_name: str, now_utc: datetime) -> dict[str, str]:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz_name = "Asia/Jakarta"
        tz = ZoneInfo(tz_name)
    local_dt = now_utc.astimezone(tz)
    ymd = local_dt.strftime("%Y-%m-%d")
    return {
        "tz_name": tz_name,
        "ymd": ymd,
        "local_str": local_dt.strftime("%Y-%m-%d %H:%M %Z"),
        "time_range_json": json.dumps({"since": ymd, "until": ymd}, separators=(",", ":")),
    }


def extract_leads(row: dict[str, Any]) -> int:
    actions = row.get("actions") or []
    total = 0
    for act in actions:
        if not isinstance(act, dict):
            continue
        action_type = str(act.get("action_type") or "")
        if action_type in {"lead", "onsite_conversion.lead_grouped", "offsite_conversion.fb_pixel_lead"}:
            try:
                total += int(float(act.get("value") or 0))
            except Exception:
                pass
    return total


def fetch_adset_insights_all_pages(
    act_id: str,
    token: str,
    api_ver: str,
    time_range_json: str,
) -> list[dict[str, Any]]:
    params = {
        "level": "adset",
        "fields": "adset_id,adset_name,spend,actions",
        "time_range": time_range_json,
        "limit": "500",
        "access_token": token,
    }
    url: str | None = f"https://graph.facebook.com/{api_ver}/{act_id}/insights?{urllib.parse.urlencode(params)}"
    rows: list[dict[str, Any]] = []
    pages = 0

    while url and pages < 50:
        payload = http_get_json(url)
        data = payload.get("data") or []
        if isinstance(data, list):
            rows.extend(data)
        paging = payload.get("paging") or {}
        next_url = paging.get("next")
        url = str(next_url) if next_url else None
        pages += 1

    return rows


def decide_action(spend: float, leads: int, target_cpl: float) -> tuple[str, str]:
    if leads == 0 and spend >= 10.0:
        return "PAUSE_CREATIVE", f"建议暂停换素材（花费 ${spend:.2f} 无 Lead）"
    if leads >= 5:
        cpl = spend / leads
        if cpl <= target_cpl * 0.75:
            return "SCALE_20", f"建议扩量 +20%（CPL ${cpl:.2f}）"
    return "HOLD", "保持观察"


def build_demo_accounts(accounts: list[str], now_utc: datetime, tz_cache: dict[str, Any]) -> list[dict[str, Any]]:
    results = []
    for idx, act_id in enumerate(accounts):
        slot = "bm1" if idx < 4 else "bm2"
        tz_name = str(tz_cache.get(act_id, {}).get("timezone_name") or "Asia/Jakarta")
        win = account_local_window(tz_name, now_utc)
        rows = [
            {
                "adset_id": f"adset_demo_{idx}_core",
                "adset_name": "ID_Lead_Core_Evergreen",
                "spend": 11.20,
                "leads": 0,
                "cpl": None,
                "action": "PAUSE_CREATIVE",
                "action_text": "建议暂停换素材",
                "alert": "⚠️ 花费 $11.20 无 Lead",
            },
            {
                "adset_id": f"adset_demo_{idx}_scale",
                "adset_name": "ID_Lead_Scale_Test",
                "spend": 42.00,
                "leads": 10,
                "cpl": 4.20,
                "action": "SCALE_20",
                "action_text": "建议扩量 +20%",
                "alert": "",
            },
        ]
        results.append(
            {
                "act_id": act_id,
                "slot": slot,
                "window": win,
                "rows": rows,
                "error": "",
            }
        )
    return results


def short_approval_id(act_id: str, adset_id: str, ymd: str) -> str:
    digest = hashlib.sha1(f"{act_id}:{adset_id}:{ymd}".encode("utf-8")).hexdigest()[:12]
    return f"a_{digest}"


def send_telegram_message(token: str, chat_id: str, text: str, reply_markup: dict[str, Any] | None = None) -> None:
    if not token or not chat_id:
        return
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)

    data = urllib.parse.urlencode(payload).encode("utf-8")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            if not body.get("ok"):
                print(f"[WARN] Telegram sendMessage failed: {body}", file=sys.stderr)
    except Exception as exc:
        print(f"[WARN] Telegram request error: {exc}", file=sys.stderr)


def split_chunks(lines: list[str], max_chars: int = 3500) -> list[str]:
    chunks: list[str] = []
    buf: list[str] = []
    size = 0
    for line in lines:
        add = len(line) + 1
        if buf and size + add > max_chars:
            chunks.append("\n".join(buf))
            buf = [line]
            size = add
        else:
            buf.append(line)
            size += add
    if buf:
        chunks.append("\n".join(buf))
    return chunks


def main() -> None:
    now_utc = datetime.now(timezone.utc)
    api_ver = os.getenv("GRAPH_API_VERSION", "v27.0").strip()
    target_cpl = float(os.getenv("TARGET_CPL", "6.0"))
    use_demo = os.getenv("USE_DEMO", "0").strip() == "1"
    force_tz_refresh = os.getenv("FORCE_TZ_REFRESH", "0").strip() == "1"
    disable_buttons = os.getenv("TG_DISABLE_BUTTONS", "0").strip() == "1"

    tg_token = os.getenv("TG_BOT_TOKEN", "").strip()
    tg_chat_id = os.getenv("TG_CHAT_ID", "").strip()

    accounts = parse_accounts()
    if not accounts:
        print("[ERROR] META_AD_ACCOUNTS is empty", file=sys.stderr)
        sys.exit(1)

    token_map = parse_token_map()
    tz_cache = load_json(TZ_CACHE_PATH, {})
    if not isinstance(tz_cache, dict):
        tz_cache = {}

    account_reports: list[dict[str, Any]] = []
    if use_demo:
        account_reports = build_demo_accounts(accounts, now_utc, tz_cache)
    else:
        for act_id in accounts:
            token, slot = resolve_token_and_slot(act_id, token_map)
            if not token:
                tz_name = str(tz_cache.get(act_id, {}).get("timezone_name") or "Asia/Jakarta")
                account_reports.append(
                    {
                        "act_id": act_id,
                        "slot": slot,
                        "window": account_local_window(tz_name, now_utc),
                        "rows": [],
                        "error": "missing token",
                    }
                )
                continue

            tz_name = get_account_timezone(act_id, token, api_ver, tz_cache, force_refresh=force_tz_refresh)
            win = account_local_window(tz_name, now_utc)
            rows_out: list[dict[str, Any]] = []
            err_msg = ""

            try:
                raw_rows = fetch_adset_insights_all_pages(act_id, token, api_ver, win["time_range_json"])
                for r in raw_rows:
                    adset_id = str(r.get("adset_id") or "")
                    adset_name = str(r.get("adset_name") or adset_id)
                    spend = float(r.get("spend") or 0.0)
                    leads = extract_leads(r)
                    cpl = (spend / leads) if leads > 0 else None
                    action, action_text = decide_action(spend, leads, target_cpl)
                    alert = f"⚠️ 花费 ${spend:.2f} 无 Lead" if (leads == 0 and spend >= 10.0) else ""
                    rows_out.append(
                        {
                            "adset_id": adset_id,
                            "adset_name": adset_name,
                            "spend": spend,
                            "leads": leads,
                            "cpl": cpl,
                            "action": action,
                            "action_text": action_text,
                            "alert": alert,
                        }
                    )
            except Exception as exc:
                err_msg = str(exc)
                print(f"[WARN] insights failed for {act_id} ({win['tz_name']}): {err_msg}", file=sys.stderr)

            account_reports.append(
                {
                    "act_id": act_id,
                    "slot": slot,
                    "window": win,
                    "rows": rows_out,
                    "error": err_msg,
                }
            )

    save_json(TZ_CACHE_PATH, tz_cache)

    # 汇总与审批工单生成
    existing_pending = load_json(PENDING_PATH, [])
    if isinstance(existing_pending, dict):
        pending_items = list(existing_pending.get("items") or [])
    elif isinstance(existing_pending, list):
        pending_items = list(existing_pending)
    else:
        pending_items = []

    existing_by_id = {str(it.get("id")): it for it in pending_items if isinstance(it, dict) and it.get("id")}

    total_spend = 0.0
    total_leads = 0
    actionable_items: list[dict[str, Any]] = []
    report_lines: list[str] = [
        "📊 印尼 FB 广告定时巡检",
        f"基准时间: {now_utc.strftime('%Y-%m-%d %H:%M UTC')} | 模式: {'DEMO' if use_demo else 'LIVE'} | 目标 CPL: ≤ ${target_cpl:.2f} | 账户数: {len(account_reports)}",
    ]

    for rep in account_reports:
        act_id = rep["act_id"]
        slot = rep["slot"]
        win = rep["window"]
        report_lines.append("")
        report_lines.append(f"【{act_id} | {slot} | {win['tz_name']} | 本地 {win['local_str']}】")

        if rep["error"]:
            report_lines.append(f"- 拉取失败: {rep['error']}")
            continue

        rows = rep["rows"]
        if not rows:
            report_lines.append("- 当地自然日暂无 insights")
            continue

        for r in rows:
            spend = float(r["spend"])
            leads = int(r["leads"])
            total_spend += spend
            total_leads += leads
            cpl_str = f"${r['cpl']:.2f}" if r["cpl"] is not None else "-"
            report_lines.append(f"- {r['adset_name']} ({r['adset_id']})")
            report_lines.append(f"  花费 ${spend:.2f} | Lead {leads} | CPL {cpl_str}")
            report_lines.append(f"  动作: {r['action_text']}")
            if r["alert"]:
                report_lines.append(f"  {r['alert']}")

            if not use_demo and r["action"] in {"SCALE_20", "PAUSE_CREATIVE"}:
                aid = short_approval_id(act_id, r["adset_id"], win["ymd"])
                item = {
                    "id": aid,
                    "is_demo": use_demo,
                    "act_id": act_id,
                    "slot": slot,
                    "tz_name": win["tz_name"],
                    "local_date": win["ymd"],
                    "adset_id": r["adset_id"],
                    "adset_name": r["adset_name"],
                    "action": r["action"],
                    "spend": round(spend, 2),
                    "leads": leads,
                    "status": existing_by_id.get(aid, {}).get("status", "PENDING"),
                    "updated_at_utc": now_utc.isoformat(),
                }
                existing_by_id[aid] = item
                if item["status"] == "PENDING":
                    actionable_items.append(item)

        if not use_demo:
            save_json(PENDING_PATH, list(existing_by_id.values()))
        else:
            print("[INFO] DEMO mode: skip writing pending_approvals.json")

    total_cpl_str = f"${(total_spend / total_leads):.2f}" if total_leads > 0 else "-"
    report_lines.insert(
        2,
        f"各户本地自然日合计(参考): 花费 ${total_spend:.2f} | Lead {total_leads} | CPL {total_cpl_str}",
    )

    chunks = split_chunks(report_lines)
    total_chunks = len(chunks)
    for i, chunk in enumerate(chunks, start=1):
        prefix = f"({i}/{total_chunks})\n" if total_chunks > 1 else ""
        send_telegram_message(tg_token, tg_chat_id, prefix + chunk)

    # 仅对 LIVE 下的 PENDING 工单发审批按钮卡片（单条 callback_data <= 64 字节）
    if not use_demo and not disable_buttons:
        for item in actionable_items[:10]:
            label = "扩量 +20%" if item["action"] == "SCALE_20" else "暂停换素材"
            msg = (
                f"审批请求 [{item['id']}]\n"
                f"账户: {item['act_id']} ({item['slot']} | {item['tz_name']} {item['local_date']})\n"
                f"广告组: {item['adset_name']} ({item['adset_id']})\n"
                f"花费 ${item['spend']:.2f} | Lead {item['leads']} | 建议: {label}"
            )
            markup = {
                "inline_keyboard": [
                    [
                        {"text": f"✅ 批准 {label}", "callback_data": f"ap:{item['id']}"},
                        {"text": "❌ 驳回", "callback_data": f"rj:{item['id']}"},
                    ]
                ]
            }
            send_telegram_message(tg_token, tg_chat_id, msg, reply_markup=markup)

    print(
        f"[INFO] cron done mode={'DEMO' if use_demo else 'LIVE'} accounts={len(account_reports)} "
        f"spend={total_spend:.2f} leads={total_leads} pending_live={len(actionable_items)}"
    )


if __name__ == "__main__":
    main()
