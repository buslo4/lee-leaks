import hashlib
import html
import json
import os
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

HKT = timezone(timedelta(hours=8))
DATA_FILE = "leaks.json"
MAX_ITEMS = 60
BATCH_LIMIT = 15

FEEDS = [
    (
        "Google News (FC 27 Leaks)",
        "https://news.google.com/rss/search?q=%22FC+27%22+(leak+OR+leaked+OR+SBC+OR+evolution+OR+promo)+when:7d&hl=en-GB&gl=GB&ceid=GB:en",
    ),
    (
        "Google News (EA FC UT)",
        "https://news.google.com/rss/search?q=%22EA+Sports+FC%22+(leak+OR+SBC+OR+TOTY+OR+evolution)+when:5d&hl=en-GB&gl=GB&ceid=GB:en",
    ),
    (
        "Reddit r/EASportsFC",
        "https://www.reddit.com/r/EASportsFC/search.rss?q=leak+OR+SBC+OR+evo+OR+promo&restrict_sr=1&sort=new&t=week",
    ),
    (
        "Reddit r/fut",
        "https://www.reddit.com/r/fut/search.rss?q=leak+OR+SBC+OR+evo+OR+promo&restrict_sr=1&sort=new&t=week",
    ),
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}


def load_existing_data():
    if not os.path.exists(DATA_FILE):
        return [], []
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = [i for i in data.get("items", []) if i.get("id") != "init-001"]
        expiring = data.get("expiring", [])
        return items, expiring
    except Exception:
        return [], []


def clean_html(text: str) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_date(raw_date: str) -> str:
    if not raw_date:
        return datetime.now(HKT).isoformat()
    try:
        dt = parsedate_to_datetime(raw_date)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(HKT).isoformat()
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=HKT)
        return dt.astimezone(HKT).isoformat()
    except Exception:
        return datetime.now(HKT).isoformat()


def guess_category(text: str) -> str:
    t = (text or "").lower()
    if "sbc" in t:
        return "SBC"
    if "evo" in t or "evolution" in t:
        return "進化"
    if "patch" in t or "title update" in t or "maintenance" in t:
        return "更新"
    if "promo" in t or "toty" in t or "totw" in t or "wildcards" in t or "running riot" in t:
        return "活動"
    return "流出"


def extract_json_payload(raw_text: str):
    """Robustly extract a JSON array or object even when wrapped in markdown fences or extra prose."""
    text = (raw_text or "").strip()
    if not text:
        return None
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if m:
        candidate = m.group(1).strip()
        try:
            return json.loads(candidate)
        except Exception:
            pass
    try:
        return json.loads(text)
    except Exception:
        pass
    for open_c, close_c in [("[", "]"), ("{", "}")]:
        start = text.find(open_c)
        end = text.rfind(close_c)
        if start != -1 and end != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except Exception:
                pass
    return None


def call_gemini(prompt: str, use_search: bool = False, expect_json: bool = True):
    """
    Calls Gemini 2.5 Flash using x-goog-api-key header.
    Tries Google AI Studio endpoint first (supports BOTH new AQ. keys and legacy AIza keys),
    then automatically falls back to Vertex AI Express endpoint if needed.
    """
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[WARN] GEMINI_API_KEY is empty.")
        return None

    endpoints = [
        ("AI Studio", "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"),
        ("Vertex Express", "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-2.5-flash:generateContent"),
    ]

    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.25},
    }
    if use_search:
        payload["tools"] = [{"google_search": {}}]
    elif expect_json:
        payload["generationConfig"]["responseMimeType"] = "application/json"

    body = json.dumps(payload).encode("utf-8")

    last_err = None
    for label, url in endpoints:
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                res_json = json.loads(resp.read().decode("utf-8"))
            parts = res_json.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            text_out = "\n".join(p.get("text", "") for p in parts if "text" in p).strip()
            if text_out:
                print(f"[OK] Gemini responded via {label} (search={use_search}).")
                return text_out
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")[:300]
            last_err = f"{label} HTTP {e.code}: {err_body}"
            print(f"[WARN] {last_err}")
        except Exception as e:
            last_err = f"{label} error: {e}"
            print(f"[WARN] {last_err}")

    print(f"[ERROR] All Gemini endpoints failed. Last error: {last_err}")
    return None


def fetch_rss(source_name: str, url: str):
    items = []
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            xml_bytes = resp.read()
    except Exception as e:
        print(f"[WARN] Failed to fetch {source_name}: {e}")
        return items

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        print(f"[WARN] XML parse error for {source_name}: {e}")
        return items

    rss_entries = root.findall(".//item")
    if rss_entries:
        for el in rss_entries[:15]:
            title = clean_html(el.findtext("title"))
            link = (el.findtext("link") or "").strip()
            desc = clean_html(el.findtext("description"))[:300]
            pub = parse_date(el.findtext("pubDate") or "")
            if title and link:
                uid = hashlib.sha256(link.encode()).hexdigest()[:12]
                items.append({
                    "id": uid,
                    "raw_title": title,
                    "raw_desc": desc,
                    "source": source_name,
                    "url": link,
                    "published_at": pub,
                })
    else:
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        for el in root.findall(".//atom:entry", ns)[:15]:
            title = clean_html(el.findtext("atom:title", default="", namespaces=ns))
            link_el = el.find("atom:link", ns)
            link = link_el.attrib.get("href", "").strip() if link_el is not None else ""
            desc = clean_html(el.findtext("atom:content", default="", namespaces=ns))[:300]
            pub = parse_date(el.findtext("atom:updated", default="", namespaces=ns))
            if title and link:
                uid = hashlib.sha256(link.encode()).hexdigest()[:12]
                items.append({
                    "id": uid,
                    "raw_title": title,
                    "raw_desc": desc,
                    "source": source_name,
                    "url": link,
                    "published_at": pub,
                })
    return items


def translate_with_gemini(new_entries):
    payload_input = [
        {"id": e["id"], "title": e["raw_title"], "desc": e["raw_desc"]}
        for e in new_entries
    ]
    prompt = (
        "你係香港 EA Sports FC 27 Ultimate Team 資深玩家兼情報編輯。\n"
        "以下係一批最新抓取嘅英文帖文／新聞 JSON，請幫手篩選同翻譯：\n"
        "1. 只保留同 EA FC（流出 Leaks、SBC、進化 Evo、新活動 Promo、黑卡 TOTW、Patch 更新）真正有關嘅內容，無關吹水請設 keep 為 false。\n"
        "2. 用地道香港廣東話口語寫出精簡標題（title，28字內）同重點懶人包（summary，45–85字，講清楚球員、評分、位置/金技/日期）。\n"
        "3. category 必須從 ['流出', 'SBC', '進化', '活動', '更新'] 揀一個。\n"
        "4. players 提取文中提及嘅球員名或活動關鍵字（最多 4 個）。\n"
        "嚴格回傳純 JSON Array：\n"
        '[{"id":"...", "keep":true, "category":"流出", "title":"...", "summary":"...", "players":["..."]}]\n\n'
        f"原始資料：\n{json.dumps(payload_input, ensure_ascii=False)}"
    )

    text_out = call_gemini(prompt, use_search=False, expect_json=True)
    parsed = extract_json_payload(text_out) if text_out else None

    if not isinstance(parsed, list):
        print("[WARN] Translation unavailable; falling back to raw RSS entries so feed is never empty.")
        return [
            {
                "id": e["id"],
                "category": guess_category(f"{e['raw_title']} {e['raw_desc']}"),
                "title": e["raw_title"],
                "summary": e["raw_desc"] or "（暫未能自動翻譯，點擊右下角睇原文）",
                "players": [],
                "source": e["source"],
                "url": e["url"],
                "published_at": e["published_at"],
            }
            for e in new_entries[:8]
        ], False

    by_id = {e["id"]: e for e in new_entries}
    translated = []
    valid_cats = {"流出", "SBC", "進化", "活動", "更新"}

    for row in parsed:
        if not isinstance(row, dict) or not row.get("keep", True):
            continue
        orig = by_id.get(row.get("id"))
        if not orig:
            continue
        cat = row.get("category", "流出")
        if cat not in valid_cats:
            cat = "流出"
        translated.append({
            "id": orig["id"],
            "category": cat,
            "title": row.get("title") or orig["raw_title"],
            "summary": row.get("summary") or orig["raw_desc"],
            "players": (row.get("players") or [])[:4],
            "source": orig["source"],
            "url": orig["url"],
            "published_at": orig["published_at"],
        })
    return translated, True


def fetch_auto_expiring(existing_expiring):
    """
    Uses Gemini 2.5 Flash + Google Search grounding to automatically find
    EA Sports FC 27 SBCs, Evolutions, Objectives & Promos expiring soon.
    Falls back to keeping non-expired existing entries if search fails.
    """
    now_hkt = datetime.now(HKT)
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")

    extra_hint = ""
    try:
        req = urllib.request.Request("https://www.fut.gg/expiring-soon/", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw_html = resp.read().decode("utf-8", errors="ignore")
        cleaned = clean_html(raw_html)[:3000]
        if "FC 27" in cleaned or "SBC" in cleaned:
            extra_hint = f"\n參考網頁摘要（FUT.GG）：\n{cleaned[:1800]}\n"
    except Exception:
        pass

    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請用 Google Search 搜尋 EA Sports FC 27 Ultimate Team（包括 FUT.GG、FUTBIN、EA 官方）目前即將到期（未來 1 至 21 日內未過期）嘅重要 SBC、進化（Evolutions）、限時任務（Objectives）及主題活動（Promo）。\n"
        "規則：\n"
        "1. 只列出確定有明確到期日期、而且喺現在時間之後先到期嘅項目（6 至 12 項，最重要同熱門優先，例如球員 SBC、升級包 SBC、免費進化、活動完結時間）。\n"
        "2. EA FC 每日刷新時間係英國 18:00（香港時間翌日 02:00，冬令時間 UTC+8），請將 due 換算為標準 ISO 8601 香港時間，例如 '2027-01-04T02:00:00+08:00'。\n"
        "3. 用香港廣東話寫 title 同簡短實用嘅 note（35字內，講清評分、位置、值唔值得做或刷新規則）。\n"
        "4. type 必須從 ['SBC', '進化', '任務', '活動'] 揀一個。\n"
        "5. 只輸出純 JSON Array，唔好加任何開場白或解說文字：\n"
        '[{"id":"unique-slug", "title":"...", "type":"SBC", "due":"2027-01-04T02:00:00+08:00", "note":"...", "url":"https://www.fut.gg/expiring-soon/"}]'
        f"{extra_hint}"
    )

    text_out = call_gemini(prompt, use_search=True, expect_json=False)
    parsed = extract_json_payload(text_out) if text_out else None

    valid_types = {"SBC", "進化", "任務", "活動"}
    if isinstance(parsed, list) and parsed:
        cleaned_list = []
        seen = set()
        for row in parsed:
            if not isinstance(row, dict):
                continue
            title = (row.get("title") or "").strip()
            due_raw = (row.get("due") or "").strip()
            if not title or not due_raw:
                continue
            due_iso = parse_date(due_raw)
            try:
                due_dt = datetime.fromisoformat(due_iso)
                if due_dt < now_hkt - timedelta(hours=6):
                    continue
            except Exception:
                continue
            item_type = row.get("type", "SBC")
            if item_type not in valid_types:
                item_type = "SBC"
            slug = row.get("id") or hashlib.sha256(f"{title}-{due_iso}".encode()).hexdigest()[:10]
            if slug in seen:
                continue
            seen.add(slug)
            cleaned_list.append({
                "id": f"auto-{slug}",
                "title": title,
                "type": item_type,
                "due": due_iso,
                "note": (row.get("note") or "").strip(),
                "url": (row.get("url") or "https://www.fut.gg/expiring-soon/").strip(),
            })
        if cleaned_list:
            cleaned_list.sort(key=lambda x: x["due"])
            print(f"[OK] Auto-detected {len(cleaned_list)} expiring SBC/Evo/Promo items.")
            return cleaned_list[:15]

    kept = []
    for item in existing_expiring or []:
        try:
            if datetime.fromisoformat(item["due"]) >= now_hkt - timedelta(hours=6):
                kept.append(item)
        except Exception:
            continue
    kept.sort(key=lambda x: x.get("due", ""))
    print(f"[INFO] Kept {len(kept)} existing expiring items.")
    return kept


def notify_discord(new_items):
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook or not new_items:
        return
    embeds = []
    for item in new_items[:5]:
        embeds.append({
            "title": f"[{item['category']}] {item['title']}",
            "description": item["summary"],
            "url": item["url"],
            "color": 0x00CA98,
            "footer": {"text": f"李 LEAKS · {item['source']}"},
        })
    body = json.dumps({"embeds": embeds}).encode("utf-8")
    req = urllib.request.Request(
        webhook,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "LeeLeaksBot/1.0"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=15)
        print(f"[OK] Sent {len(embeds)} items to Discord.")
    except Exception as e:
        print(f"[WARN] Discord push failed: {e}")


def main():
    existing_items, existing_expiring = load_existing_data()
    seen_ids = {item["id"] for item in existing_items}

    fetched = []
    for name, url in FEEDS:
        fetched.extend(fetch_rss(name, url))

    fetched.sort(key=lambda x: x["published_at"], reverse=True)
    new_entries = []
    local_seen = set()
    for item in fetched:
        if item["id"] not in seen_ids and item["id"] not in local_seen:
            local_seen.add(item["id"])
            new_entries.append(item)
        if len(new_entries) >= BATCH_LIMIT:
            break

    print(f"[INFO] Found {len(new_entries)} new RSS entries to process.")
    ai_ok = True
    processed = []
    if new_entries:
        processed, ai_ok = translate_with_gemini(new_entries)
        merged = processed + existing_items
        if ai_ok and processed:
            notify_discord(processed)
    else:
        merged = existing_items

    expiring_list = fetch_auto_expiring(existing_expiring)

    merged.sort(key=lambda x: x.get("published_at", ""), reverse=True)
    status_msg = "AI 自動翻譯與到期偵測運作正常" if ai_ok else "已抓取原文情報（請檢查 GEMINI_API_KEY 狀態）"

    output = {
        "updated_at": datetime.now(HKT).isoformat(),
        "status": status_msg,
        "items": merged[:MAX_ITEMS],
        "expiring": expiring_list,
    }

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f"[OK] Saved {len(output['items'])} leaks and {len(output['expiring'])} expiring items to {DATA_FILE}.")


if __name__ == "__main__":
    main()
