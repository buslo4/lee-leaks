import hashlib
import html
import json
import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

HKT = timezone(timedelta(hours=8))
DATA_FILE = "leaks.json"
MAX_ITEMS = 60
MAX_EXPIRING = 45
BATCH_LIMIT = 15

# Quota-smart meta sync interval: 150 mins off-peak, 85 mins peak (22:00-04:00 HKT), instant on 02:00-02:45 or manual dispatch
META_SYNC_OFFPEAK_MIN = 150
META_SYNC_PEAK_MIN = 85

VALID_POS_SET = {
    "GK", "RB", "RWB", "CB", "LB", "LWB",
    "CDM", "CM", "CAM", "RM", "LM", "RW", "LW", "CF", "ST", "ANY"
}

FEEDS = [
    (
        "Google News (FC 27 Leaks)",
        "https://news.google.com/rss/search?q=%22FC+27%22+(leak+OR+leaked+OR+SBC+OR+evolution+OR+promo)+when:5d&hl=en-GB&gl=GB&ceid=GB:en",
    ),
    (
        "Google News (FC 27 SBC & Evo)",
        "https://news.google.com/rss/search?q=%22FC+27%22+(SBC+OR+%22Winter+Wildcards%22+OR+%22Running+Riot%22+OR+TOTY+OR+Evo)+when:3d&hl=en-GB&gl=GB&ceid=GB:en",
    ),
    (
        "Google News (EA FC UT)",
        "https://news.google.com/rss/search?q=%22EA+Sports+FC%22+(leak+OR+SBC+OR+TOTY+OR+evolution)+when:4d&hl=en-GB&gl=GB&ceid=GB:en",
    ),
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

# Primary: gemini-3.5-flash-lite (recommended by AI Studio for current free-tier keys), with safe fallbacks
GEMINI_ENDPOINTS = [
    ("AI Studio (gemini-3.5-flash-lite)", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"),
    ("AI Studio (gemini-3.5-flash)", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash:generateContent"),
    ("AI Studio (gemini-3-flash)", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash:generateContent"),
    ("AI Studio (gemini-2.5-flash-lite)", "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-lite:generateContent"),
    ("Vertex Express (gemini-3.5-flash-lite)", "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-3.5-flash-lite:generateContent"),
]

_PREFERRED_ENDPOINT = None


def load_existing_data():
    default = {
        "version": "6.1",
        "updated_at": "",
        "last_meta_sync": "",
        "status": "",
        "events": [{"id": "evt-daily", "name": "EA 每日刷新", "type": "daily_0200"}],
        "maintenance": {"active": False, "title": "", "window": "", "note": "", "url": "https://x.com/EASFCDirect"},
        "daily_brief": {"date": "", "bullets": []},
        "items": [],
        "evos": [],
        "all_evos": [],
        "expiring": [],
    }
    if not os.path.exists(DATA_FILE):
        return default
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k, v in default.items():
            data.setdefault(k, v)
        data["items"] = [i for i in data.get("items", []) if i.get("id") != "init-001"]
        return data
    except Exception:
        return default


def clean_html(text: str) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", str(text or "")))


def needs_translation(item: dict) -> bool:
    """Detect untranslated raw English fallback entries saved during an earlier API outage."""
    if not isinstance(item, dict):
        return False
    title = (item.get("title") or "").strip()
    return bool(title) and not has_cjk(title)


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


def normalize_key(text: str) -> str:
    s = re.sub(r"\([^)]*\)", "", str(text or "")).lower()
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", s)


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


def guess_reliability(source: str, text: str) -> str:
    s = (source or "").lower()
    t = (text or "").lower()
    if "ea official" in s or "ea.com" in s or "official" in t or "pitch notes" in t or "live now" in t:
        return "官宣"
    if "reddit" in s or "rumor" in t or "rumour" in t or "prediction" in t:
        return "社群傳聞"
    return "高可信流出"


def parse_evo_constraints(row: dict, req_text: str):
    max_ovr = row.get("max_ovr")
    try:
        max_ovr = int(max_ovr) if max_ovr is not None else None
    except Exception:
        max_ovr = None
    if max_ovr is None:
        m_ovr = re.search(r"(?:≤|<=|max\s*ovr|總評[^0-9]{0,6})(\d{2})", req_text, re.IGNORECASE)
        max_ovr = int(m_ovr.group(1)) if m_ovr else 86

    raw_pos = row.get("positions")
    positions = []
    if isinstance(raw_pos, list):
        positions = [str(p).strip().upper() for p in raw_pos if str(p).strip().upper() in VALID_POS_SET]
    if not positions:
        if "任何" in req_text or "ANY" in req_text.upper():
            positions = ["ANY"]
        else:
            found_pos = re.findall(r"\b(GK|RWB|LWB|RB|CB|LB|CDM|CAM|CM|RM|LM|RW|LW|CF|ST)\b", req_text.upper())
            positions = list(dict.fromkeys(found_pos)) or ["ANY"]
    return max_ovr, positions


def extract_json_payload(raw_text: str):
    text = (raw_text or "").strip()
    if not text:
        return None
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except Exception:
            pass
    try:
        return json.loads(text)
    except Exception:
        pass
    for open_c, close_c in [("{", "}"), ("[", "]")]:
        start = text.find(open_c)
        end = text.rfind(close_c)
        if start != -1 and end != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except Exception:
                pass
    return None


def call_gemini(prompt: str, use_search: bool = False, expect_json: bool = True):
    global _PREFERRED_ENDPOINT
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[WARN] GEMINI_API_KEY is empty.")
        return None

    endpoints = list(GEMINI_ENDPOINTS)
    if _PREFERRED_ENDPOINT in endpoints:
        endpoints.remove(_PREFERRED_ENDPOINT)
        endpoints.insert(0, _PREFERRED_ENDPOINT)

    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2},
    }
    if use_search:
        payload["tools"] = [{"google_search": {}}]
    elif expect_json:
        payload["generationConfig"]["responseMimeType"] = "application/json"

    body = json.dumps(payload).encode("utf-8")

    last_err = None
    for ep in endpoints:
        label, url = ep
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
            with urllib.request.urlopen(req, timeout=75) as resp:
                res_json = json.loads(resp.read().decode("utf-8"))
            parts = res_json.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            text_out = "\n".join(p.get("text", "") for p in parts if "text" in p).strip()
            if text_out:
                _PREFERRED_ENDPOINT = ep
                print(f"[OK] Gemini responded via {label} (search={use_search}).")
                return text_out
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")[:300]
            last_err = f"{label} HTTP {e.code}: {err_body}"
            print(f"[WARN] {last_err}")
            if e.code == 429:
                time.sleep(3)
        except Exception as e:
            last_err = f"{label} error: {e}"
            print(f"[WARN] {last_err}")

    print(f"[ERROR] All Gemini endpoints failed. Last error: {last_err}")
    return None


def fetch_page_hint(url: str, max_chars: int = 1600) -> str:
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=10) as resp:
            cleaned = clean_html(resp.read().decode("utf-8", errors="ignore"))
        if any(k in cleaned for k in ("FC 27", "SBC", "Evolution", "Expiring", "Leak")):
            return cleaned[:max_chars]
    except Exception:
        pass
    return ""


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
        {"id": e["id"], "source": e["source"], "title": e["raw_title"], "desc": e["raw_desc"]}
        for e in new_entries
    ]
    prompt = (
        "你係香港 EA Sports FC 27 Ultimate Team 資深玩家兼情報編輯。\n"
        "以下係一批最新抓取嘅英文帖文／新聞 JSON，請幫手篩選同翻譯：\n"
        "1. 只保留同 EA FC（流出 Leaks、SBC、進化 Evo、新活動 Promo、黑卡 TOTW、Patch 更新）真正有關嘅內容，無關吹水請設 keep 為 false。\n"
        "2. 用地道香港廣東話口語寫出精簡標題（title，28字內）同重點懶人包（summary，45–85字，講清楚球員、評分、位置/金技/日期）。\n"
        "3. category 必須從 ['流出', 'SBC', '進化', '活動', '更新'] 揀一個。\n"
        "4. reliability 根據來源與內容判斷可信度，必須從 ['官宣', '高可信流出', '社群傳聞'] 揀一個。\n"
        "5. players 提取文中提及嘅球員名或活動關鍵字（最多 4 個）。\n"
        "嚴格回傳純 JSON Array：\n"
        '[{"id":"...", "keep":true, "category":"流出", "reliability":"高可信流出", "title":"...", "summary":"...", "players":["..."]}]\n\n'
        f"原始資料：\n{json.dumps(payload_input, ensure_ascii=False)}"
    )

    text_out = call_gemini(prompt, use_search=False, expect_json=True)
    parsed = extract_json_payload(text_out) if text_out else None

    if not isinstance(parsed, list):
        print("[WARN] Translation unavailable; falling back to raw RSS entries.")
        return [
            {
                "id": e["id"],
                "category": guess_category(f"{e['raw_title']} {e['raw_desc']}"),
                "reliability": guess_reliability(e["source"], e["raw_title"]),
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
    valid_rels = {"官宣", "高可信流出", "社群傳聞"}

    for row in parsed:
        if not isinstance(row, dict) or not row.get("keep", True):
            continue
        orig = by_id.get(row.get("id"))
        if not orig:
            continue
        cat = row.get("category", "流出")
        if cat not in valid_cats:
            cat = "流出"
        rel = row.get("reliability", "高可信流出")
        if rel not in valid_rels:
            rel = guess_reliability(orig["source"], orig["raw_title"])
        translated.append({
            "id": orig["id"],
            "category": cat,
            "reliability": rel,
            "title": row.get("title") or orig["raw_title"],
            "summary": row.get("summary") or orig["raw_desc"],
            "players": (row.get("players") or [])[:4],
            "source": orig["source"],
            "url": orig["url"],
            "published_at": orig["published_at"],
        })
    return translated, True


# ===== Live X / Twitter & Aggregator Leak Hunter (Catches fast single-card SBC leaks!) =====
def fetch_live_x_leaks(now_hkt: datetime):
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    hint = fetch_page_hint("https://www.futfc.gg/fc-27-leaks/", 1400)
    hint_block = f"\n參考最新聚合頁摘要（futfc.gg）：\n{hint}\n" if hint else ""

    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請用 Google Search 搜尋過去 24 小時內 EA Sports FC 27 Ultimate Team 最新第一手流出（重點查 X/Twitter 大料源如 FutSheriff、AsyFutTrader、FutPoliceLeaks、DonkTrading、DetectiveFUT 及 futfc.gg / fut.gg / futbin 最新快訊），特別係今晚或聽日即將推出嘅單卡球員 SBC、新進化、Promo 新卡同最新官方上架內容。\n"
        "規則：\n"
        "1. 列出 4 至 8 條最即時、確定係過去 24 至 48 小時內發生嘅情報（唔好捏造未證實嘅舊聞）。\n"
        "2. 用地道香港廣東話寫精簡標題（title，28字內）同重點懶人包（summary，45–85字，列明球員名、球會、位置、預計評分或金技同預計推出時間）。\n"
        "3. category 必須從 ['流出', 'SBC', '進化', '活動', '更新'] 揀一個；reliability 從 ['官宣', '高可信流出', '社群傳聞'] 揀一個。\n"
        "4. published_at 寫大概發佈時間嘅 ISO 8601 香港時間（如無法確定就用接近現在時間）。\n"
        "只輸出純 JSON Array：\n"
        '[{"category":"SBC","reliability":"高可信流出","title":"...","summary":"...","players":["PlayerA","Club"],"source":"X 流出 / FutSheriff","url":"https://www.futfc.gg/fc-27-leaks/","published_at":"2026-12-30T20:00:00+08:00"}]'
        f"{hint_block}"
    )

    text_out = call_gemini(prompt, use_search=True, expect_json=False)
    parsed = extract_json_payload(text_out) if text_out else None

    valid_cats = {"流出", "SBC", "進化", "活動", "更新"}
    valid_rels = {"官宣", "高可信流出", "社群傳聞"}
    results = []
    if isinstance(parsed, list):
        for row in parsed[:10]:
            if not isinstance(row, dict) or not row.get("title"):
                continue
            title = row["title"].strip()
            cat = row.get("category", "流出")
            if cat not in valid_cats:
                cat = "流出"
            rel = row.get("reliability", "高可信流出")
            if rel not in valid_rels:
                rel = "高可信流出"
            pub_iso = parse_date(row.get("published_at") or now_hkt.isoformat())
            uid = "x-" + hashlib.sha256(normalize_key(title).encode()).hexdigest()[:10]
            results.append({
                "id": uid,
                "category": cat,
                "reliability": rel,
                "title": title,
                "summary": (row.get("summary") or "").strip(),
                "players": [str(p).strip() for p in (row.get("players") or [])[:4] if str(p).strip()],
                "source": (row.get("source") or "即時流出搜尋").strip(),
                "url": (row.get("url") or "https://www.futfc.gg/fc-27-leaks/").strip(),
                "published_at": pub_iso,
            })
        print(f"[OK] Live X leak search found {len(results)} items.")
    return results


def should_run_meta_sync(last_meta_sync: str, now_hkt: datetime) -> bool:
    if os.environ.get("FORCE_FULL_SYNC", "").lower() == "true":
        print("[INFO] FORCE_FULL_SYNC=true -> running full v6.1 metadata sync.")
        return True
    if not last_meta_sync:
        return True
    try:
        last_dt = datetime.fromisoformat(last_meta_sync)
        diff_min = (now_hkt - last_dt).total_seconds() / 60.0
    except Exception:
        return True

    if now_hkt.hour == 2 and now_hkt.minute <= 45 and diff_min >= 25:
        print(f"[INFO] Daily 02:00 HKT drop window (last sync {diff_min:.0f}m ago) -> running full sync.")
        return True

    is_peak = now_hkt.hour >= 22 or now_hkt.hour <= 4
    threshold = META_SYNC_PEAK_MIN if is_peak else META_SYNC_OFFPEAK_MIN
    if diff_min >= threshold:
        print(f"[INFO] Last meta sync was {diff_min:.0f}m ago (threshold {threshold}m) -> running full sync.")
        return True

    print(f"[INFO] Quota-saver: skipping heavy search sync (last sync {diff_min:.0f}m ago, threshold {threshold}m).")
    return False


def clean_expiring_rows(raw_list, default_type: str, default_url: str, now_hkt: datetime):
    valid_types = {"SBC", "進化", "任務", "活動"}
    out = []
    if not isinstance(raw_list, list):
        return out
    for row in raw_list:
        if not isinstance(row, dict):
            continue
        title = (row.get("title") or "").strip()
        due_raw = (row.get("due") or "").strip()
        if not title or not due_raw:
            continue
        due_iso = parse_date(due_raw)
        try:
            if datetime.fromisoformat(due_iso) < now_hkt - timedelta(hours=6):
                continue
        except Exception:
            continue
        t = row.get("type", default_type)
        if t not in valid_types:
            t = default_type
        slug = row.get("id") or hashlib.sha256(f"{title}-{due_iso}".encode()).hexdigest()[:10]
        out.append({
            "id": f"auto-{slug}" if not str(slug).startswith(("auto-", "exp-", "evo-")) else str(slug),
            "title": title,
            "type": t,
            "due": due_iso,
            "note": (row.get("note") or "").strip()[:60],
            "url": (row.get("url") or default_url).strip(),
        })
    return out


# ===== Search Call 1: Maintenance + Major Events + Comprehensive Active SBCs =====
def fetch_maintenance_events_and_sbcs(existing_data, now_hkt: datetime):
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    hint = fetch_page_hint("https://www.fut.gg/sbc/category/expiring-soon/", 1400)
    hint_block = f"\n參考摘要（FUT.GG SBC）：\n{hint}\n" if hint else ""

    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請用 Google Search 幫 EA Sports FC 27 Ultimate Team 全面搜查並合併輸出 JSON Object：\n"
        "A) maintenance：查 @EASFCDirect 或 EA 官方未來 48 小時有冇宣布停機維護。冇就 active=false；有就填 active=true、title、window（香港時間）、note、url。\n"
        "B) events：列出 2 至 3 個最接近、尚未開始或即將切換嘅 FC 27 大型事件（如 TOTW、下個 Promo、TOTY 預熱／TOTY，target 用 ISO 8601 香港時間如 '2027-01-02T02:00:00+08:00'）。\n"
        "C) sbcs：盡量搜齊目前遊戲入面【尚未過期】嘅所有重要 SBC（目標 12 至 20 項），必須涵蓋：\n"
        "   - 進行中嘅球員 SBC（Promo 球員、POTM、Flashback、Showdown 等）\n"
        "   - Icon / Hero 球員或賭博升級包 SBC\n"
        "   - 限時挑戰包（Challenge）、可交易包同熱門升級 SBC（如 83x10、85+、TOTW 升級）\n"
        "   規則：due 換算成 ISO 8601 香港時間（EA 每日刷新多為英國 18:00 = 香港翌日 02:00）；用香港廣東話寫 title（含評分）同 30 字內簡短 note。\n"
        "只輸出純 JSON Object：\n"
        '{"maintenance":{"active":false,"title":"","window":"","note":"","url":"https://x.com/EASFCDirect"},'
        '"events":[{"id":"evt-1","name":"活動名","target":"2027-01-02T02:00:00+08:00"}],'
        '"sbcs":[{"id":"slug","title":"...","type":"SBC","due":"2027-01-04T02:00:00+08:00","note":"...","url":"https://www.fut.gg/sbc/category/expiring-soon/"}]}'
        f"{hint_block}"
    )

    text_out = call_gemini(prompt, use_search=True, expect_json=False)
    parsed = extract_json_payload(text_out) if text_out else None

    maintenance = existing_data.get("maintenance", {"active": False, "title": "", "window": "", "note": "", "url": "https://x.com/EASFCDirect"})
    events = existing_data.get("events", [{"id": "evt-daily", "name": "EA 每日刷新", "type": "daily_0200"}])
    sbcs = []
    ok = False

    if isinstance(parsed, dict):
        ok = True
        m_obj = parsed.get("maintenance")
        if isinstance(m_obj, dict):
            maintenance = {
                "active": bool(m_obj.get("active", False)),
                "title": (m_obj.get("title") or "").strip(),
                "window": (m_obj.get("window") or "").strip(),
                "note": (m_obj.get("note") or "").strip(),
                "url": (m_obj.get("url") or "https://x.com/EASFCDirect").strip(),
            }

        ev_raw = parsed.get("events")
        if isinstance(ev_raw, list) and ev_raw:
            new_events = [{"id": "evt-daily", "name": "EA 每日刷新", "type": "daily_0200"}]
            for ev in ev_raw[:4]:
                if not isinstance(ev, dict):
                    continue
                name = (ev.get("name") or "").strip()
                tgt = (ev.get("target") or "").strip()
                if not name or not tgt:
                    continue
                tgt_iso = parse_date(tgt)
                try:
                    if datetime.fromisoformat(tgt_iso) > now_hkt:
                        new_events.append({
                            "id": ev.get("id") or hashlib.sha256(name.encode()).hexdigest()[:8],
                            "name": name,
                            "target": tgt_iso,
                        })
                except Exception:
                    continue
            if len(new_events) > 1:
                events = new_events

        sbcs = clean_expiring_rows(parsed.get("sbcs"), "SBC", "https://www.fut.gg/sbc/category/expiring-soon/", now_hkt)
        print(f"[OK] Search Call 1 found {len(sbcs)} active SBCs.")

    pruned_ev = []
    for ev in events:
        if ev.get("type") == "daily_0200":
            pruned_ev.append(ev)
        else:
            try:
                if datetime.fromisoformat(ev["target"]) > now_hkt:
                    pruned_ev.append(ev)
            except Exception:
                continue
    if not any(e.get("type") == "daily_0200" for e in pruned_ev):
        pruned_ev.insert(0, {"id": "evt-daily", "name": "EA 每日刷新", "type": "daily_0200"})

    return maintenance, pruned_ev, sbcs, ok


# ===== Search Call 2: Active Objectives, Live Cups, Rush & Promo Deadlines =====
def fetch_objectives_and_promos(now_hkt: datetime):
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請用 Google Search 專門搜查 EA Sports FC 27 Ultimate Team（包括 FUT.GG、FUTBIN、EA 官方）目前【尚未過期】嘅限時任務（Objectives）、友誼賽盃賽（Live Friendlies / Cup）、Rush 限時獎勵、賽季進度（Season Ladder）同主題活動下架時間（目標 8 至 14 項）。\n"
        "規則：\n"
        "1. 唔好重複普通 SBC，專注搵 Objectives 免費球員任務、登入獎勵、Cup 任務、Rush 獎勵、賽季結束及主題活動切換時間。\n"
        "2. type 必須係 '任務' 或 '活動'；due 換算成 ISO 8601 香港時間（如 '2027-01-02T02:00:00+08:00'）。\n"
        "3. 用香港廣東話寫 title 同 30 字內 note（講清獎勵係乜卡、卡包或進化代幣）。\n"
        "只輸出純 JSON Array：\n"
        '[{"id":"slug","title":"...","type":"任務","due":"2027-01-05T02:00:00+08:00","note":"...","url":"https://www.fut.gg/objectives/"}]'
    )
    text_out = call_gemini(prompt, use_search=True, expect_json=False)
    parsed = extract_json_payload(text_out) if text_out else None
    objs = clean_expiring_rows(parsed, "任務", "https://www.fut.gg/objectives/", now_hkt)
    print(f"[OK] Search Call 2 found {len(objs)} active Objectives/Promos.")
    return objs


# ===== Search Call 3: Featured Evos (Upper Tier: 5-7 hot Evos with multi-step chain routes) =====
def fetch_featured_evos(existing_evos, now_hkt: datetime):
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請用 Google Search 查詢 EA Sports FC 27 Ultimate Team（如 FUT.GG Evolutions / FUTBIN）目前未過期、最值得做嘅 5 至 7 個【重點熱門進化（Featured Evolutions）】（同時涵蓋免費同付費大熱進化）。\n"
        "為每個重點進化提供 2 至 3 條推薦路線（routes）：\n"
        "- 第 1 條係最理想嘅連進鏈（如 Step 1 → Step 2）或最佳單進；\n"
        "- 第 2 條必須係『如果玩家已用走其中一個中途 Evo』嘅單食或替代路線；\n"
        "- 2 步以上必須寫防呆警句 order_warning（提醒先後次序免鎖死 0 金技或總評上限）；\n"
        "- 同一條進化鏈用到嘅同一個進化保持相同 evo_id（小寫英文連字號）；\n"
        "- 必須提供準確 max_ovr（整數如 83、85、86）同 positions（英文位置陣列如 ['CB']、['LB','RB','CB']、不限寫 ['ANY']）；\n"
        "- 全文用香港廣東話、全服大眾通用寫法（勿針對特定個人陣容）。\n"
        "只輸出純 JSON Array：\n"
        '[{"id":"evo-slug","name":"中文名 (English Name)","is_free":true,"cost":"免費 或 50,000 幣","max_ovr":83,"positions":["CB"],"requirements":"總評/位置/金技條件","upgrades":"主要提升與金技","due":"2027-01-10T02:00:00+08:00","url":"https://www.fut.gg/evolutions/","routes":[{"id":"r-1","label":"路線名稱","steps":[{"evo_id":"evo-slug","name":"簡稱"}],"order_warning":"⚠️ 先後次序提醒（單步留空）","players":["82 普金 PlayerA","84 特殊 PlayerB"],"note":"簡短廣東話點評"}]}]'
    )

    text_out = call_gemini(prompt, use_search=True, expect_json=False)
    parsed = extract_json_payload(text_out) if text_out else None

    if isinstance(parsed, list) and parsed:
        valid_evos = []
        for row in parsed[:8]:
            if not isinstance(row, dict) or not row.get("name"):
                continue
            evo_id = (row.get("id") or hashlib.sha256(row["name"].encode()).hexdigest()[:10]).strip()
            routes = []
            for idx, r in enumerate(row.get("routes") or []):
                if not isinstance(r, dict) or not r.get("steps"):
                    continue
                steps = []
                for s in r["steps"]:
                    if isinstance(s, dict) and s.get("name"):
                        steps.append({
                            "evo_id": (s.get("evo_id") or hashlib.sha256(s["name"].encode()).hexdigest()[:8]).strip(),
                            "name": s["name"].strip(),
                        })
                if not steps:
                    continue
                routes.append({
                    "id": (r.get("id") or f"{evo_id}-r{idx}").strip(),
                    "label": (r.get("label") or f"推薦路線 {idx+1}").strip(),
                    "steps": steps,
                    "order_warning": (r.get("order_warning") or "").strip(),
                    "players": [str(p).strip() for p in (r.get("players") or [])[:5] if str(p).strip()],
                    "note": (r.get("note") or "").strip(),
                })
            if not routes:
                continue
            req_text = (row.get("requirements") or "").strip()
            max_ovr, positions = parse_evo_constraints(row, req_text)
            due_iso = parse_date(row.get("due") or "") if row.get("due") else ""
            if due_iso:
                try:
                    if datetime.fromisoformat(due_iso) < now_hkt - timedelta(hours=6):
                        continue
                except Exception:
                    pass
            valid_evos.append({
                "id": evo_id,
                "name": row["name"].strip(),
                "is_free": bool(row.get("is_free", True)),
                "cost": (row.get("cost") or ("免費" if row.get("is_free", True) else "付費")).strip(),
                "max_ovr": max_ovr,
                "positions": positions,
                "requirements": req_text,
                "upgrades": (row.get("upgrades") or "").strip(),
                "due": due_iso,
                "url": (row.get("url") or "https://www.fut.gg/evolutions/").strip(),
                "routes": routes,
            })
        if valid_evos:
            print(f"[OK] Search Call 3 found {len(valid_evos)} featured Evos.")
            return valid_evos

    print(f"[INFO] Keeping {len(existing_evos or [])} existing featured Evos.")
    return existing_evos or []


# ===== Search Call 4: Full Active Evos Catalog (Lower Tier: 12-22 lightweight active Evos) =====
def fetch_all_active_evos_catalog(featured_evos, existing_all_evos, now_hkt: datetime):
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    hint = fetch_page_hint("https://www.fut.gg/evolutions/", 1500)
    hint_block = f"\n參考摘要（FUT.GG Evolutions）：\n{hint}\n" if hint else ""

    featured_names = [e.get("name", "") for e in (featured_evos or [])]
    skip_note = f"以下重點 Evo 已經喺上層列出，請盡量補充其餘未過期嘅進化：{', '.join(featured_names)}\n" if featured_names else ""

    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請用 Google Search 全面列出 EA Sports FC 27 Ultimate Team（FUT.GG / FUTBIN）目前所有【進行中、未過期】嘅實戰進化（Evolutions），目標 12 至 22 個，涵蓋免費、付費、閃電（Flash）、金銀技（PlayStyle / PlayStyle+）、花式/逆足、任務解鎖等（純外觀換色 Cosmetic 可省略或只列免費）。\n"
        f"{skip_note}"
        "採用輕量格式（唔需要 routes 陣列）以確保輸出齊全：\n"
        "- 每個項目必填：id、name（中英對照）、tag（從 '強化'/'金銀技'/'閃電'/'任務進化'/'升級' 揀）、is_free、cost、max_ovr（整數）、positions（英文代碼陣列，不限寫 ['ANY']）、requirements（精簡條件）、upgrades（精簡提升與金銀技）、due（ISO 8601 香港時間）、url。\n"
        "只輸出純 JSON Array：\n"
        '[{"id":"evo-slug","name":"中文名 (English Name)","tag":"強化","is_free":true,"cost":"免費","max_ovr":85,"positions":["CM","CDM"],"requirements":"總評 ≤ 85 · CM/CDM · 最多 1 金技","upgrades":"升至 87 · 補強傳球與體力 · 加銀直塞","due":"2027-01-12T02:00:00+08:00","url":"https://www.fut.gg/evolutions/"}]'
        f"{hint_block}"
    )

    text_out = call_gemini(prompt, use_search=True, expect_json=False)
    parsed = extract_json_payload(text_out) if text_out else None

    feat_ids = {e.get("id") for e in (featured_evos or [])}
    feat_keys = {normalize_key(e.get("name", "")) for e in (featured_evos or [])}

    if isinstance(parsed, list) and parsed:
        catalog = []
        seen_keys = set(feat_keys)
        for row in parsed[:25]:
            if not isinstance(row, dict) or not row.get("name"):
                continue
            name = row["name"].strip()
            nk = normalize_key(name)
            evo_id = (row.get("id") or hashlib.sha256(name.encode()).hexdigest()[:10]).strip()
            if evo_id in feat_ids or nk in seen_keys:
                continue
            due_iso = parse_date(row.get("due") or "") if row.get("due") else ""
            if due_iso:
                try:
                    if datetime.fromisoformat(due_iso) < now_hkt - timedelta(hours=6):
                        continue
                except Exception:
                    pass
            seen_keys.add(nk)
            req_text = (row.get("requirements") or "").strip()
            max_ovr, positions = parse_evo_constraints(row, req_text)
            catalog.append({
                "id": evo_id,
                "name": name,
                "tag": (row.get("tag") or "強化").strip(),
                "is_free": bool(row.get("is_free", True)),
                "cost": (row.get("cost") or ("免費" if row.get("is_free", True) else "付費")).strip(),
                "max_ovr": max_ovr,
                "positions": positions,
                "requirements": req_text,
                "upgrades": (row.get("upgrades") or "").strip(),
                "due": due_iso,
                "url": (row.get("url") or "https://www.fut.gg/evolutions/").strip(),
            })
        if catalog:
            catalog.sort(key=lambda x: (not x["is_free"], x.get("due") or "9999"))
            print(f"[OK] Search Call 4 found {len(catalog)} additional active Evos for full catalog.")
            return catalog

    kept = []
    for ev in existing_all_evos or []:
        if ev.get("id") in feat_ids or normalize_key(ev.get("name", "")) in feat_keys:
            continue
        if ev.get("due"):
            try:
                if datetime.fromisoformat(ev["due"]) < now_hkt - timedelta(hours=6):
                    continue
            except Exception:
                pass
        kept.append(ev)
    print(f"[INFO] Kept {len(kept)} existing catalog Evos.")
    return kept


def merge_expiring_lists(sbcs, objectives, featured_evos, catalog_evos, existing_expiring, now_hkt: datetime):
    combined = []
    seen_keys = set()

    def add_item(item):
        nk = normalize_key(item.get("title", ""))
        if not nk or nk in seen_keys:
            return
        try:
            if datetime.fromisoformat(item["due"]) < now_hkt - timedelta(hours=6):
                return
        except Exception:
            return
        seen_keys.add(nk)
        combined.append(item)

    for item in sbcs:
        add_item(item)
    for item in objectives:
        add_item(item)

    for ev in (featured_evos or []) + (catalog_evos or []):
        due_iso = ev.get("due")
        if not due_iso:
            continue
        cost_prefix = "免費" if ev.get("is_free") else ev.get("cost", "付費")
        note = f"{cost_prefix}｜{ev.get('requirements', '')}"
        add_item({
            "id": f"evo-exp-{ev.get('id')}",
            "title": f"{ev.get('name', '')} 進化",
            "type": "進化",
            "due": due_iso,
            "note": note[:60],
            "url": ev.get("url") or "https://www.fut.gg/evolutions/",
        })

    if not sbcs and not objectives:
        for item in existing_expiring or []:
            add_item(item)

    combined.sort(key=lambda x: x.get("due", "9999"))
    return combined[:MAX_EXPIRING]


def build_daily_brief(items, expiring, now_hkt: datetime, existing_brief):
    if not items and not expiring:
        return existing_brief

    top_items = [{"cat": i.get("category"), "rel": i.get("reliability"), "title": i.get("title"), "sum": i.get("summary")} for i in items[:10]]
    top_exp = [{"title": e.get("title"), "type": e.get("type"), "due": e.get("due")} for e in expiring[:8]]

    prompt = (
        f"今天香港日期係 {now_hkt.strftime('%Y-%m-%d')}。\n"
        "請根據以下最新 FC 27 流出同即將到期清單，用香港廣東話寫出『30 秒懶人日報』：\n"
        "- 剛好 3 句重點（每句 35–55 字），分別涵蓋：1) 最大熱流出/新活動；2) 最急要清嘅 SBC/任務；3) 進化或市場/囤包建議。\n"
        "- 只輸出純 JSON Object：{\"bullets\": [\"句1\", \"句2\", \"句3\"]}\n\n"
        f"最新流出：{json.dumps(top_items, ensure_ascii=False)}\n"
        f"即將到期：{json.dumps(top_exp, ensure_ascii=False)}"
    )

    text_out = call_gemini(prompt, use_search=False, expect_json=True)
    parsed = extract_json_payload(text_out) if text_out else None
    if isinstance(parsed, dict) and isinstance(parsed.get("bullets"), list):
        bullets = [str(b).strip() for b in parsed["bullets"] if str(b).strip()][:3]
        if bullets:
            return {"date": now_hkt.strftime("%Y-%m-%d"), "bullets": bullets}
    return existing_brief


def notify_discord(new_items):
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook or not new_items:
        return
    embeds = []
    for item in new_items[:5]:
        embeds.append({
            "title": f"[{item['category']} · {item.get('reliability', '流出')}] {item['title']}",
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


def merge_feed_items(new_items, existing_items):
    merged = []
    seen_ids = set()
    seen_titles = set()
    for item in (new_items or []) + (existing_items or []):
        uid = item.get("id")
        tk = normalize_key(item.get("title", ""))
        if not uid or not tk:
            continue
        if uid in seen_ids or tk in seen_titles:
            continue
        seen_ids.add(uid)
        seen_titles.add(tk)
        merged.append(item)
    merged.sort(key=lambda x: x.get("published_at", ""), reverse=True)
    return merged[:MAX_ITEMS]


def main():
    now_hkt = datetime.now(HKT)
    data = load_existing_data()

    # Auto-heal: re-queue any untranslated raw English items from earlier API errors
    kept_existing = []
    retranslate_entries = []
    for item in data["items"]:
        if needs_translation(item) and len(retranslate_entries) < 8:
            retranslate_entries.append({
                "id": item["id"],
                "raw_title": item.get("title", ""),
                "raw_desc": item.get("summary", ""),
                "source": item.get("source", "Google News"),
                "url": item.get("url", ""),
                "published_at": item.get("published_at", now_hkt.isoformat()),
            })
        else:
            kept_existing.append(item)

    if retranslate_entries:
        print(f"[INFO] Re-queuing {len(retranslate_entries)} previously untranslated English items for Cantonese translation.")

    seen_ids = {item["id"] for item in kept_existing} | {e["id"] for e in retranslate_entries}

    # 1. Fetch RSS feeds & translate unseen + previously untranslated items
    fetched = []
    for name, url in FEEDS:
        fetched.extend(fetch_rss(name, url))

    fetched.sort(key=lambda x: x["published_at"], reverse=True)
    new_entries = list(retranslate_entries)
    local_seen = {e["id"] for e in new_entries}
    for item in fetched:
        if item["id"] not in seen_ids and item["id"] not in local_seen:
            local_seen.add(item["id"])
            new_entries.append(item)
        if len(new_entries) >= BATCH_LIMIT:
            break

    print(f"[INFO] Processing {len(new_entries)} RSS entries (including {len(retranslate_entries)} healed).")
    ai_ok = True
    processed = []
    if new_entries:
        processed, ai_ok = translate_with_gemini(new_entries)
        merged_items = merge_feed_items(processed, kept_existing)
        if ai_ok and processed:
            notify_discord(processed)
    else:
        merged_items = kept_existing

    # 2. Quota-smart split metadata + live X leak hunter sync
    maintenance = data["maintenance"]
    events = data["events"]
    expiring = data["expiring"]
    evos = data["evos"]
    all_evos = data.get("all_evos", [])
    daily_brief = data["daily_brief"]
    last_meta_sync = data.get("last_meta_sync", "")

    if should_run_meta_sync(last_meta_sync, now_hkt):
        live_x = fetch_live_x_leaks(now_hkt)
        if live_x:
            merged_items = merge_feed_items(live_x, merged_items)
        time.sleep(2)
        maintenance, events, sbcs, sbc_ok = fetch_maintenance_events_and_sbcs(data, now_hkt)
        time.sleep(2)
        objectives = fetch_objectives_and_promos(now_hkt)
        time.sleep(2)
        evos = fetch_featured_evos(evos, now_hkt)
        time.sleep(2)
        all_evos = fetch_all_active_evos_catalog(evos, all_evos, now_hkt)
        expiring = merge_expiring_lists(sbcs, objectives, evos, all_evos, expiring, now_hkt)
        time.sleep(1)
        daily_brief = build_daily_brief(merged_items, expiring, now_hkt, daily_brief)
        if sbc_ok or live_x or objectives:
            last_meta_sync = now_hkt.isoformat()
            ai_ok = True
    elif processed and ai_ok:
        daily_brief = build_daily_brief(merged_items, expiring, now_hkt, daily_brief)

    output = {
        "version": "6.1",
        "updated_at": now_hkt.isoformat(),
        "last_meta_sync": last_meta_sync,
        "status": "v6.1 即時 X 流出、廣東話翻譯與齊料同步正常" if ai_ok else "已保留最新情報（請檢查 GEMINI_API_KEY 狀態）",
        "events": events,
        "maintenance": maintenance,
        "daily_brief": daily_brief,
        "items": merged_items,
        "evos": evos,
        "all_evos": all_evos,
        "expiring": expiring,
    }

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(
        f"[OK] Saved {len(merged_items)} leaks, {len(evos)} featured evos, "
        f"{len(all_evos)} catalog evos, {len(expiring)} expiring items."
    )


if __name__ == "__main__":
    main()
