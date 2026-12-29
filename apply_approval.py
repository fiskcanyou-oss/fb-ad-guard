import json
import os
import urllib.parse
import urllib.request
from pathlib import Path

PENDING_PATH = Path("pending_approvals.json")
OFFSET_PATH = Path("tg_update_offset.json")


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def fetch_tg_updates(token: str, offset: int) -> list:
    if not token:
        return []
    qs = urllib.parse.urlencode({"offset": offset, "timeout": 5})
    url = f"https://api.telegram.org/bot{token}/getUpdates?{qs}"
    with urllib.request.urlopen(url, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload.get("result", []) if payload.get("ok") else []


def answer_callback(token: str, callback_id: str, text: str) -> None:
    if not token or not callback_id:
        return
    url = f"https://api.telegram.org/bot{token}/answerCallbackQuery"
    data = urllib.parse.urlencode({"callback_query_id": callback_id, "text": text[:180]}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=15):
        pass


def main() -> None:
    tg_token = os.getenv("TG_BOT_TOKEN", "").strip()
    allow_write = os.getenv("ALLOW_WRITE", "0").strip() == "1"
    api_ver = os.getenv("GRAPH_API_VERSION", "v27.0").strip()

    pending = load_json(PENDING_PATH, [])
    offset_state = load_json(OFFSET_PATH, {"offset": 0})
    offset = int(offset_state.get("offset", 0))

    updates = fetch_tg_updates(tg_token, offset)
    max_update_id = offset - 1
    applied = 0

    for upd in updates:
        uid = int(upd.get("update_id", 0))
        if uid >= max_update_id:
            max_update_id = uid + 1

        cq = upd.get("callback_query")
        if not cq:
            continue

        cb_id = cq.get("id", "")
        cb_data = (cq.get("data") or "").strip()
        print(f"[INFO] callback received: {cb_data} allow_write={allow_write} api={api_ver}")

        if isinstance(pending, dict):
            items = pending.get("items", [])
        elif isinstance(pending, list):
            items = pending
        else:
            items = []

        matched = False
        for item in items:
            aid = str(item.get("id") or item.get("approval_id") or item.get("adset_id") or "")
            if aid and aid in cb_data:
                if cb_data.startswith("approve") or "approve" in cb_data:
                    item["status"] = "APPROVED_DRY_RUN" if not allow_write else "APPROVED"
                    matched = True
                    applied += 1
                elif cb_data.startswith("reject") or "reject" in cb_data:
                    item["status"] = "REJECTED"
                    matched = True
                    applied += 1

        answer_callback(tg_token, cb_id, "已记录（演练模式）" if not allow_write else "已处理")

    save_json(PENDING_PATH, pending)
    if updates:
        save_json(OFFSET_PATH, {"offset": max_update_id})

    print(f"[INFO] finish apply_approval updates={len(updates)} applied={applied} allow_write={allow_write}")


if __name__ == "__main__":
    main()
