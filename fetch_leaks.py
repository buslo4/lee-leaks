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


def load_existing():
    if not os.path.exists(DATA_FILE):
        return []
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return [i for i in data.get("items", []) if i.get("id") != "init-001"]
    except Exception:
        return []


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
        return dt.astimezone(HKT).isoformat()
    except Exception:
        return datetime.now(HKT).isoformat()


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
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[WARN] GEMINI_API_KEY not set, storing raw English items.")
        return [
            {
                "id": e["id"],
                "category": "流出",
                "title": e["raw_title"],
                "summary": e["raw_desc"] or "（未設定 GEMINI_API_KEY，暫顯示原文）",
                "players": [],
                "source": e["source"],
                "url": e["url"],
                "published_at": e["published_at"],
            }
            for e in new_entries
        ]

    payload_input = [
        {"id": e["id"], "title": e["raw_title"], "desc": e["raw_desc"]}
        for e in new_entries
    ]

    prompt = (
        "你係香港 EA Sports FC Ultimate Team 資深玩家兼情報編輯。\n"
        "以下係一批最新抓取嘅英文帖文／新聞 JSON，請幫手篩選同翻譯：\n"
        "1. 只保留同 EA FC（流出 Leaks、SBC、進化 Evo、新活動 Promo、黑卡 TOTW、Patch 更新）真正有關嘅內容，無關吹水或純抱怨文請設 keep 為 false。\n"
        "2. 用地道香港廣東話口語寫出精簡標題（title，25字內）同重點懶人包（summary，40–80字，講清楚球員、評分、預測位置/金技/活動時間）。\n"
        "3. category 必須從 ['流出', 'SBC', '進化', '活動', '更新'] 揀一個。\n"
        "4. players 提取文中提及嘅球員名或活動關鍵字陣列（最多 4 個，英文或常用港譯皆可）。\n"
        "請嚴格回傳 JSON Array，格式為：\n"
        '[{"id":"...", "keep":true, "category":"流出", "title":"...", "summary":"...", "players":["..."]}]\n\n'
        f"原始資料：\n{json.dumps(payload_input, ensure_ascii=False)}"
    )

    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.3,
        },
    }).encode("utf-8")

    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            res_json = json.loads(resp.read().decode("utf-8"))
        text_out = res_json["candidates"][0]["content"]["parts"][0]["text"].strip()
        text_out = re.sub(r"^```(?:json)?\s*|\s*```$", "", text_out)
        parsed = json.loads(text_out)
    except Exception as e:
        print(f"[ERROR] Gemini API failed: {e}")
        return []

    by_id = {e["id"]: e for e in new_entries}
    translated = []
    valid_cats = {"流出", "SBC", "進化", "活動", "更新"}

    for row in parsed:
        if not row.get("keep", True):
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
    return translated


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
    existing = load_existing()
    seen_ids = {item["id"] for item in existing}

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

    print(f"[INFO] Found {len(new_entries)} new entries to process.")
    processed = []
    if new_entries:
        processed = translate_with_gemini(new_entries)
        merged = processed + existing
        notify_discord(processed)
    else:
        merged = existing

    merged.sort(key=lambda x: x.get("published_at", ""), reverse=True)
    output = {
        "updated_at": datetime.now(HKT).isoformat(),
        "items": merged[:MAX_ITEMS],
    }

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f"[OK] Saved {len(output['items'])} items to {DATA_FILE}.")


if __name__ == "__main__":
    main()
