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
MAX_REJECTED_IDS = 300
BATCH_LIMIT = 15

# ===== 3-Tier Smart Sync Throttles =====
# Tier 1: RSS News + Cantonese Translation -> runs EVERY workflow run (every 15 mins in peak; 0 API calls if no new FC27 articles)
# Tier 2: Fast Live X Leaks Search (FutSheriff / AsyFutTrader / futfc.gg) -> decoupled so leaks stay super fresh!
X_SYNC_PEAK_MIN = 25       # Every ~25-30 mins during peak (HKT 18:00 - 03:45)
X_SYNC_OFFPEAK_MIN = 90    # Every ~90 mins off-peak
# Tier 3: Heavy SBCs + Objectives + Full Two-Tier Evo Catalog -> SBCs/Evos mostly drop at 02:00 HKT
META_SYNC_PEAK_MIN = 120   # Every 2 hours in peak (instant during 02:00-02:45 drop window or manual dispatch)
META_SYNC_OFFPEAK_MIN = 240  # Every 4 hours off-peak

VALID_POS_SET = {
    "GK", "RB", "RWB", "CB", "LB", "LWB",
    "CDM", "CM", "CAM", "RM", "LM", "RW", "LW", "CF", "ST", "ANY"
}

FEEDS = [
    (
        "Google News (FC 27 Leaks)",
        "https://news.google.com/rss/search?q=%22EA+FC+27%22+OR+%22FC+27+SBC%22+OR+%22FC+27+leak%22+OR+%22FC+27+evolution%22+when:4d&hl=en-GB&gl=GB&ceid=GB:en",
    ),
    (
        "Google News (FC 27 SBC & Evo)",
        "https://news.google.com/rss/search?q=%22FC+27%22+(SBC+OR+%22Winter+Wildcards%22+OR+%22Running+Riot%22+OR+TOTY+OR+Evolution)+when:3d&hl=en-GB&gl=GB&ceid=GB:en",
    ),
    (
        "Google News (EA FC UT)",
        "https://news.google.com/rss/search?q=%22EA+Sports+FC+27%22+(leak+OR+SBC+OR+TOTY+OR+evolution)+when:4d&hl=en-GB&gl=GB&ceid=GB:en",
    ),
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

FC_RELEVANCE_RE = re.compile(
    r"(\bfc\s*27\b|\bea\s*sports?\s*fc\b|\beafc\b|\bfut\s*27\b|\bultimate\s*team\b|"
    r"\bsbc\b|\btoty\b|\btotw\b|\bteam\s*of\s*the\s*year\b|\bwinter\s*wildcards?\b|"
    r"\brunning\s*riot\b|\bbarclaysmen\b|\bfut\s*sheriff\b|\bfutbin\b|\bfut\.gg\b|"
    r"\bplaystyle\+?\b|\bthunderstruck\b|\bflashback\b|\bpotm\b)",
    re.IGNORECASE,
)

GEMINI_ENDPOINTS = [
    ("AI Studio (gemini-3.5-flash-lite)", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"),
    ("AI Studio (gemini-3.5-flash)", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash:generateContent"),
    ("AI Studio (gemini-3-flash)", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash:generateContent"),
    ("AI Studio (gemini-2.5-flash-lite)", "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-lite:generateContent"),
]

_PREFERRED_ENDPOINT = None


def is_peak_hkt(now_hkt: datetime) -> bool:
    # Peak hours: HKT 18:00 - 03:59 (UK daytime leaks through 02:00 HKT drop and post-drop)
    return now_hkt.hour >= 18 or now_hkt.hour <= 3


def load_existing_data():
    default = {
        "version": "7.3",
        "updated_at": "",
        "last_x_sync": "",
        "last_meta_sync": "",
        "status": "",
        "rejected_ids": [],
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


def count_cjk(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", str(text or "")))


def count_latin(text: str) -> int:
    return len(re.findall(r"[A-Za-z]", str(text or "")))


def strip_news_source_suffix(text: str) -> str:
    """Strip trailing ' - SourceName' (e.g. ' - 懂球帝', ' - RealSport101') before checking Chinese ratio."""
    s = str(text or "").strip()
    s = re.sub(r"\s[-–—|]\s[^-–—|]{1,30}$", "", s).strip()
    return s


def has_cjk(text: str) -> bool:
    return count_cjk(text) > 0


def is_properly_translated_cn(title: str, summary: str = "") -> bool:
    """
    Strictly verifies an article is genuinely written in Chinese/Cantonese rather than
    an untranslated English RSS headline with a Chinese publisher suffix (e.g. '... - 懂球帝').
    """
    t_core = strip_news_source_suffix(title)
    s_core = strip_news_source_suffix(summary)
    t_cjk = count_cjk(t_core)
    t_lat = count_latin(t_core)
    s_cjk = count_cjk(s_core)
    s_lat = count_latin(s_core)

    # Raw Google News RSS fallback detection: summary is nearly identical to title and has tiny CJK
    t_norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", t_core.lower())
    s_norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", s_core.lower())
    if t_norm and s_norm and (t_norm == s_norm or (len(t_norm) > 20 and s_norm.startswith(t_norm[:25]))) and s_cjk < 8:
        return False

    # Title must have at least 2 CJK chars after stripping publisher suffix, and not be an English sentence
    if t_cjk < 2:
        return False
    if t_lat > 25 and t_cjk < 6:
        return False

    # If summary exists, must have genuine Chinese body (>= 8 CJK chars, not overwhelmingly English)
    if s_core:
        if s_cjk < 8:
            return False
        if s_lat > 40 and (s_cjk / max(1, s_cjk + s_lat)) < 0.15:
            return False

    return True


LOW_OVR_JUNK_RE = re.compile(r"\b([4-7][0-9])\s*(?:ovr|rated|rating)\b", re.IGNORECASE)


def is_low_ovr_junk(title: str, desc: str = "") -> bool:
    """Filter out automated database pages for random 40-79 OVR bronze/silver players."""
    t = f"{title or ''} {desc or ''}"
    if any(k in t.lower() for k in ("evo", "evolution", "進化", "sbc", "totw", "toty", "promo", "silver stars")):
        return False
    return bool(LOW_OVR_JUNK_RE.search(t))


def is_fc_relevant(title: str, desc: str = "") -> bool:
    if is_low_ovr_junk(title, desc):
        return False
    return bool(FC_RELEVANCE_RE.search(f"{title or ''} {desc or ''}"))


def needs_translation(item: dict) -> bool:
    if not isinstance(item, dict):
        return False
    title = (item.get("title") or "").strip()
    summary = (item.get("summary") or "").strip()
    if not title:
        return False
    return not is_properly_translated_cn(title, summary)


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


def _try_parse_json(candidate: str):
    if not candidate:
        return None
    try:
        return json.loads(candidate)
    except Exception:
        # Clean common LLM JSON glitches (trailing commas before } or ])
        cleaned = re.sub(r",\s*([}\]])", r"\1", candidate)
        try:
            return json.loads(cleaned)
        except Exception:
            return None


def extract_json_payload(raw_text: str):
    text = (raw_text or "").strip()
    if not text:
        return None
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if m:
        res = _try_parse_json(m.group(1).strip())
        if res is not None:
            return res
    res = _try_parse_json(text)
    if res is not None:
        return res
    for open_c, close_c in [("{", "}"), ("[", "]")]:
        start = text.find(open_c)
        end = text.rfind(close_c)
        if start != -1 and end != -1 and end > start:
            res = _try_parse_json(text[start : end + 1])
            if res is not None:
                return res
    print(f"[WARN] Could not parse JSON payload. Raw preview: {text[:240]!r}")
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
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 8192},
    }
    if use_search:
        payload["tools"] = [{"google_search": {}}]
    elif expect_json:
        payload["generationConfig"]["responseMimeType"] = "application/json"

    body = json.dumps(payload).encode("utf-8")

    last_err = None
    for ep in endpoints:
        label, url = ep
        for attempt in range(2):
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
                with urllib.request.urlopen(req, timeout=80) as resp:
                    res_json = json.loads(resp.read().decode("utf-8"))
                parts = res_json.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                text_out = "\n".join(p.get("text", "") for p in parts if "text" in p).strip()
                if text_out:
                    _PREFERRED_ENDPOINT = ep
                    print(f"[OK] Gemini responded via {label} (search={use_search}).")
                    return text_out
                break
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8", errors="ignore")[:300]
                last_err = f"{label} HTTP {e.code}: {err_body}"
                print(f"[WARN] {last_err}")
                if e.code == 429 and attempt == 0:
                    print("[INFO] Hit 429 rate limit; cooling down 10s before retry...")
                    time.sleep(10)
                    continue
                break
            except Exception as e:
                last_err = f"{label} error: {e}"
                print(f"[WARN] {last_err}")
                break

    print(f"[ERROR] All Gemini endpoints failed. Last error: {last_err}")
    return None


def fetch_page_hint(url: str, max_chars: int = 1400) -> str:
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

    for el in root.findall(".//item")[:18]:
        title = clean_html(el.findtext("title"))
        link = (el.findtext("link") or "").strip()
        desc = clean_html(el.findtext("description"))[:300]
        pub = parse_date(el.findtext("pubDate") or "")
        if not title or not link:
            continue
        if not is_fc_relevant(title, desc):
            continue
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
        "以下係一批最新抓取嘅英文新聞 JSON，請嚴格篩選同翻譯：\n"
        "1. 【嚴格過濾】只保留同 EA Sports FC 27 Ultimate Team（流出 Leaks、SBC、進化 Evo、新活動 Promo、黑卡 TOTW、Patch 更新）直接有關嘅新聞！任何現實足球花邊、無關專訪，以及冷門銅卡/銀卡（低於 80 OVR）嘅普通球員數值資料庫頁面一律設 keep 為 false。\n"
        "2. 【必須全廣東話】凡 keep=true 嘅項目，title（28字內）同 summary（45–85字，講清楚球員、評分、位置/金技/日期）都必須用香港廣東話撰寫（除球員/活動專有名詞外，絕不可照搬整句英文）。\n"
        "3. category 必須從 ['流出', 'SBC', '進化', '活動', '更新'] 揀一個。\n"
        "4. reliability 根據來源與內容判斷，必須從 ['官宣', '高可信流出', '社群傳聞'] 揀一個。\n"
        "5. players 提取文中提及嘅球員名或活動關鍵字（最多 4 個）。\n"
        "嚴格回傳純 JSON Array，每個輸入 id 都要回傳（keep true 或 false）：\n"
        '[{"id":"...", "keep":true, "category":"流出", "reliability":"高可信流出", "title":"...", "summary":"...", "players":["..."]}]\n\n'
        f"原始資料：\n{json.dumps(payload_input, ensure_ascii=False)}"
    )

    text_out = call_gemini(prompt, use_search=False, expect_json=True)
    parsed = extract_json_payload(text_out) if text_out else None

    if not isinstance(parsed, list):
        print("[WARN] Translation call failed/rate-limited; skipping raw English dump to keep feed clean.")
        return [], [], False

    by_id = {e["id"]: e for e in new_entries}
    translated = []
    rejected_ids = []
    valid_cats = {"流出", "SBC", "進化", "活動", "更新"}
    valid_rels = {"官宣", "高可信流出", "社群傳聞"}

    returned_ids = set()
    for row in parsed:
        if not isinstance(row, dict):
            continue
        rid = row.get("id")
        if rid not in by_id:
            continue
        returned_ids.add(rid)
        if not row.get("keep", False):
            rejected_ids.append(rid)
            continue

        orig = by_id[rid]
        title = (row.get("title") or "").strip()
        summary = (row.get("summary") or "").strip()
        if not is_properly_translated_cn(title, summary):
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
            "title": title,
            "summary": summary,
            "players": [str(p).strip() for p in (row.get("players") or [])[:4] if str(p).strip()],
            "source": orig["source"],
            "url": orig["url"],
            "published_at": orig["published_at"],
        })

    for eid in by_id:
        if eid not in returned_ids:
            rejected_ids.append(eid)

    print(f"[OK] Translated {len(translated)} FC 27 items, filtered out {len(rejected_ids)} unrelated items.")
    return translated, rejected_ids, True


def should_run_x_sync(last_x_sync: str, now_hkt: datetime) -> bool:
    if os.environ.get("FORCE_FULL_SYNC", "").lower() == "true":
        return True
    if not last_x_sync:
        return True
    try:
        diff_min = (now_hkt - datetime.fromisoformat(last_x_sync)).total_seconds() / 60.0
    except Exception:
        return True
    threshold = X_SYNC_PEAK_MIN if is_peak_hkt(now_hkt) else X_SYNC_OFFPEAK_MIN
    if diff_min >= threshold:
        print(f"[INFO] Tier-2 Live X Sync due ({diff_min:.0f}m >= {threshold}m).")
        return True
    print(f"[INFO] Tier-2 Live X Sync skipped ({diff_min:.0f}m < {threshold}m).")
    return False


def should_run_meta_sync(last_meta_sync: str, now_hkt: datetime) -> bool:
    if os.environ.get("FORCE_FULL_SYNC", "").lower() == "true":
        print("[INFO] FORCE_FULL_SYNC=true -> running full v7 metadata sync.")
        return True
    if not last_meta_sync:
        return True
    try:
        diff_min = (now_hkt - datetime.fromisoformat(last_meta_sync)).total_seconds() / 60.0
    except Exception:
        return True

    if now_hkt.hour == 2 and now_hkt.minute <= 45 and diff_min >= 25:
        print(f"[INFO] Daily 02:00 HKT drop window ({diff_min:.0f}m ago) -> running full meta sync.")
        return True

    threshold = META_SYNC_PEAK_MIN if is_peak_hkt(now_hkt) else META_SYNC_OFFPEAK_MIN
    if diff_min >= threshold:
        print(f"[INFO] Tier-3 Heavy Meta Sync due ({diff_min:.0f}m >= {threshold}m).")
        return True

    print(f"[INFO] Tier-3 Heavy Meta Sync skipped ({diff_min:.0f}m < {threshold}m).")
    return False


# ===== Tier 2: Fast Live X / Twitter Leaks Hunter (Runs every ~25-30m during peak!) =====
def fetch_fast_x_leaks(now_hkt: datetime):
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    hint = fetch_page_hint("https://www.futfc.gg/fc-27-leaks/", 1400)
    hint_block = f"\n參考即時聚合頁（futfc.gg）：\n{hint}\n" if hint else ""

    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請用 Google Search 迅速搜尋【過去 24 小時內】EA Sports FC 27 Ultimate Team 最新第一手流出與剛上架內容（重點查 X/Twitter 大料源 FutSheriff、AsyFutTrader、FutPoliceLeaks、DonkTrading、DetectiveFUT、EAFC Direct 及 futfc.gg / fut.gg / futbin 最新快訊），特別留意今晚或聽日即將推出嘅單卡球員 SBC、新進化同最新 Promo 流出。\n"
        "規則：\n"
        "1. 列出 4 至 8 條最即時、確定屬於過去 24 至 36 小時嘅 FC 27 情報（切勿編造或重提舊聞）。\n"
        "2. 全文必須用香港廣東話寫精簡標題（title，28字內）同重點懶人包（summary，45–85字，列明球員、球會、位置、預計評分／金技與預計時間）。\n"
        "3. category 從 ['流出','SBC','進化','活動','更新'] 揀；reliability 從 ['官宣','高可信流出','社群傳聞'] 揀。\n"
        "4. published_at 用 ISO 8601 香港時間（如無法確定確切分鐘，用貼近實際流出時間）。\n"
        "只輸出純 JSON Array：\n"
        '[{"category":"SBC","reliability":"高可信流出","title":"...","summary":"...","players":["PlayerA","Club"],"source":"X 流出 / FutSheriff","url":"https://www.futfc.gg/fc-27-leaks/","published_at":"2026-12-30T22:00:00+08:00"}]'
        f"{hint_block}"
    )

    text_out = call_gemini(prompt, use_search=True, expect_json=False)
    parsed = extract_json_payload(text_out) if text_out else None

    valid_cats = {"流出", "SBC", "進化", "活動", "更新"}
    valid_rels = {"官宣", "高可信流出", "社群傳聞"}
    results = []
    if isinstance(parsed, list):
        for row in parsed[:10]:
            if not isinstance(row, dict):
                continue
            title = (row.get("title") or "").strip()
            summary = (row.get("summary") or "").strip()
            if not title or not is_properly_translated_cn(title, summary):
                continue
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
                "summary": summary or title,
                "players": [str(p).strip() for p in (row.get("players") or [])[:4] if str(p).strip()],
                "source": (row.get("source") or "X 即時流出").strip(),
                "url": (row.get("url") or "https://www.futfc.gg/fc-27-leaks/").strip(),
                "published_at": pub_iso,
            })
        print(f"[OK] Tier-2 Live X Sync found {len(results)} Cantonese items.")
        return results, True

    return [], False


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
            if datetime.fromisoformat(due_iso) <= now_hkt:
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


# ===== Tier 3A: Maintenance + Major Events + Active SBCs & Objectives =====
def fetch_maintenance_events_and_expiring(existing_data, now_hkt: datetime):
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    hint_sbc = fetch_page_hint("https://www.fut.gg/sbc/category/expiring-soon/", 1200)
    hints = f"\n參考摘要（FUT.GG SBC）：\n{hint_sbc}\n" if hint_sbc else ""

    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請用 Google Search 幫 EA Sports FC 27 Ultimate Team 全面搜查以下三項並合併輸出成純 JSON Object（全文香港廣東話）：\n"
        "1) maintenance：查 @EASFCDirect 未來 48 小時有冇宣布停機維護（冇就 active=false）。\n"
        "2) events：2 至 3 個最接近、尚未開始或切換嘅 FC 27 大活動（target 用 ISO 香港時間如 '2027-01-02T02:00:00+08:00'）。\n"
        "3) expiring：盡量搜齊目前遊戲入面【尚未過期】嘅 16 至 26 項重要 SBC（球員 SBC、Icon/Hero 升級、挑戰包、83x10 等）與限時任務／盃賽／Rush／活動下架時間（due 用 ISO 香港時間，EA 刷新為香港翌日 02:00；type 從 'SBC'/'任務'/'活動' 揀；廣東話 title 與 30 字內 note）。\n"
        "只輸出純 JSON Object：\n"
        '{"maintenance":{"active":false,"title":"","window":"","note":"","url":"https://x.com/EASFCDirect"},'
        '"events":[{"id":"evt-1","name":"活動名","target":"2027-01-02T02:00:00+08:00"}],'
        '"expiring":[{"id":"slug","title":"...","type":"SBC","due":"2027-01-04T02:00:00+08:00","note":"...","url":"https://www.fut.gg/expiring-soon/"}]}'
        f"{hints}"
    )

    text_out = call_gemini(prompt, use_search=True, expect_json=False)
    parsed = extract_json_payload(text_out) if text_out else None

    maintenance = existing_data.get("maintenance", {"active": False, "title": "", "window": "", "note": "", "url": "https://x.com/EASFCDirect"})
    events = existing_data.get("events", [{"id": "evt-daily", "name": "EA 每日刷新", "type": "daily_0200"}])
    exp_items = []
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

        exp_items = clean_expiring_rows(parsed.get("expiring"), "SBC", "https://www.fut.gg/expiring-soon/", now_hkt)
        print(f"[OK] Tier-3A found {len(exp_items)} expiring SBCs/Objectives.")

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

    return maintenance, pruned_ev, exp_items, ok


# ===== Tier 3B: Featured Evos (with routes) + Full Active Evos Catalog =====
def fetch_all_evos_combined(existing_evos, existing_all_evos, now_hkt: datetime):
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    hint = fetch_page_hint("https://www.fut.gg/evolutions/", 1200)
    hint_block = f"\n參考摘要（FUT.GG Evolutions）：\n{hint}\n" if hint else ""

    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請用 Google Search 全面查詢 EA Sports FC 27 Ultimate Team（FUT.GG / FUTBIN）目前所有【未過期、進行中】嘅實戰進化（Evolutions），並以香港廣東話（全服大眾通用寫法）輸出一個純 JSON Object，分為兩層：\n"
        "1) featured：4 至 6 個最熱門重點進化（涵蓋免費同付費），每個附 2 條推薦路線（routes：第 1 條最佳連進或單進，第 2 條為已用中途 Evo 時嘅單食替代線；2 步以上寫次序防呆 order_warning），並提供準確 max_ovr（整數）同 positions（英文陣列如 ['CB'] 或 ['ANY']）。\n"
        "2) catalog：其餘 10 至 18 個目前進行中未過期嘅免費／付費／閃電／金銀技／任務進化（唔重複 featured，輕量格式無須 routes），一樣提供 tag、is_free、cost、max_ovr、positions、requirements、upgrades、due（ISO 香港時間）、url。\n"
        "只輸出純 JSON Object：\n"
        '{"featured":[{"id":"evo-slug","name":"中文名 (English)","is_free":true,"cost":"免費","max_ovr":83,"positions":["CB"],"requirements":"總評 ≤ 83 · CB · 0 金技","upgrades":"升至 84","due":"2027-01-10T02:00:00+08:00","url":"https://www.fut.gg/evolutions/","routes":[{"id":"r-1","label":"路線名","steps":[{"evo_id":"evo-slug","name":"簡稱"}],"order_warning":"","players":["82 普金 PlayerA","83 普金 PlayerB"],"note":"簡評"}]}],'
        '"catalog":[{"id":"evo-slug2","name":"中文名 (English)","tag":"強化","is_free":true,"cost":"免費","max_ovr":85,"positions":["CM"],"requirements":"總評 ≤ 85 · CM","upgrades":"升至 87","due":"2027-01-12T02:00:00+08:00","url":"https://www.fut.gg/evolutions/"}]}'
        f"{hint_block}"
    )

    text_out = call_gemini(prompt, use_search=True, expect_json=False)
    parsed = extract_json_payload(text_out) if text_out else None

    featured_out = existing_evos or []
    catalog_out = existing_all_evos or []
    ok = False

    if isinstance(parsed, dict):
        ok = True
        raw_feat = parsed.get("featured") or []
        valid_feat = []
        for row in raw_feat[:7]:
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
                    if datetime.fromisoformat(due_iso) <= now_hkt:
                        continue
                except Exception:
                    pass
            valid_feat.append({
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
        if valid_feat:
            featured_out = valid_feat

        feat_ids = {e.get("id") for e in featured_out}
        feat_keys = {normalize_key(e.get("name", "")) for e in featured_out}

        raw_cat = parsed.get("catalog") or []
        valid_cat = []
        seen_keys = set(feat_keys)
        for row in raw_cat[:22]:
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
                    if datetime.fromisoformat(due_iso) <= now_hkt:
                        continue
                except Exception:
                    pass
            seen_keys.add(nk)
            req_text = (row.get("requirements") or "").strip()
            max_ovr, positions = parse_evo_constraints(row, req_text)
            valid_cat.append({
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
        if valid_cat:
            valid_cat.sort(key=lambda x: (not x["is_free"], x.get("due") or "9999"))
            catalog_out = valid_cat

        print(f"[OK] Tier-3B found {len(featured_out)} featured Evos, {len(catalog_out)} catalog Evos.")

    return featured_out, catalog_out, ok


def is_not_expired(due_iso: str, now_hkt: datetime) -> bool:
    if not due_iso:
        return True
    try:
        return datetime.fromisoformat(due_iso) > now_hkt
    except Exception:
        return True


def prune_expired_items(rows, now_hkt: datetime, require_due: bool = False):
    kept = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        due_iso = (row.get("due") or "").strip()
        if require_due and not due_iso:
            continue
        if due_iso and not is_not_expired(due_iso, now_hkt):
            continue
        kept.append(row)
    return kept


def prune_expired_events(events, now_hkt: datetime):
    kept = []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "daily_0200":
            kept.append(ev)
        else:
            tgt = (ev.get("target") or "").strip()
            if tgt and is_not_expired(tgt, now_hkt):
                kept.append(ev)
    if not any(e.get("type") == "daily_0200" for e in kept):
        kept.insert(0, {"id": "evt-daily", "name": "EA 每日刷新", "type": "daily_0200"})
    return kept


def merge_expiring_lists(fresh_exp, featured_evos, catalog_evos, existing_expiring, now_hkt: datetime):
    combined = []
    seen_keys = set()

    def add_item(item):
        nk = normalize_key(item.get("title", ""))
        if not nk or nk in seen_keys:
            return
        try:
            if datetime.fromisoformat(item["due"]) <= now_hkt:
                return
        except Exception:
            return
        seen_keys.add(nk)
        combined.append(item)

    for item in fresh_exp:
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

    if not fresh_exp:
        for item in existing_expiring or []:
            add_item(item)

    combined.sort(key=lambda x: x.get("due", "9999"))
    return combined[:MAX_EXPIRING]


def build_daily_brief(items, expiring, now_hkt: datetime, existing_brief):
    if not items and not expiring:
        return existing_brief

    today_str = now_hkt.strftime("%Y-%m-%d")
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    top_items = [
        {"cat": i.get("category"), "rel": i.get("reliability"), "title": i.get("title"), "sum": i.get("summary")}
        for i in items[:8]
    ]
    top_exp = [
        {"title": e.get("title"), "type": e.get("type"), "due": e.get("due")}
        for e in expiring[:8]
    ]

    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請根據以下【尚未過期】嘅最新 FC 27 流出、剛上架新卡同即將到期清單，用香港廣東話寫出今日『30 秒懶人日報』：\n"
        "- 嚴禁再提及任何已經過期或截數嘅舊 SBC／活動！所有時間字眼（今晚／聽晚／仲剩幾多日）必須以現在時間為準。\n"
        "- 剛好 3 句重點（每句 35–55 字），分別涵蓋：1) 最新流出或剛上架嘅焦點新卡/活動；2) 接下來最急要清嘅未過期 SBC/任務；3) 進化或市場/囤包建議。\n"
        "- 只輸出純 JSON Object：{\"bullets\": [\"句1\", \"句2\", \"句3\"]}\n\n"
        f"最新流出：{json.dumps(top_items, ensure_ascii=False)}\n"
        f"未過期即將到期：{json.dumps(top_exp, ensure_ascii=False)}"
    )

    text_out = call_gemini(prompt, use_search=False, expect_json=True)
    parsed = extract_json_payload(text_out) if text_out else None
    if isinstance(parsed, dict) and isinstance(parsed.get("bullets"), list):
        bullets = [str(b).strip() for b in parsed["bullets"] if str(b).strip() and has_cjk(b)][:3]
        if bullets:
            return {"date": today_str, "bullets": bullets}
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
        title = (item.get("title") or "").strip()
        tk = normalize_key(title)
        if not uid or not tk or not is_properly_translated_cn(title, item.get('summary', '')):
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

    rejected_list = list(data.get("rejected_ids") or [])
    rejected_set = set(rejected_list)

    # Auto-clean any old raw English junk
    kept_existing = []
    retranslate_entries = []
    purged_junk = 0
    for item in data["items"]:
        if is_low_ovr_junk(item.get("title", ""), item.get("summary", "")):
            purged_junk += 1
            if item.get("id"):
                rejected_set.add(item["id"])
                rejected_list.append(item["id"])
            continue
        if needs_translation(item):
            if is_fc_relevant(item.get("title", ""), item.get("summary", "")) and len(retranslate_entries) < 8:
                retranslate_entries.append({
                    "id": item["id"],
                    "raw_title": item.get("title", ""),
                    "raw_desc": item.get("summary", ""),
                    "source": item.get("source", "Google News"),
                    "url": item.get("url", ""),
                    "published_at": item.get("published_at", now_hkt.isoformat()),
                })
            else:
                purged_junk += 1
                if item.get("id"):
                    rejected_set.add(item["id"])
                    rejected_list.append(item["id"])
        else:
            kept_existing.append(item)

    if purged_junk or retranslate_entries:
        print(f"[INFO] Auto-clean: purged {purged_junk} unrelated English items, re-queued {len(retranslate_entries)} relevant items.")

    seen_ids = {item["id"] for item in kept_existing} | {e["id"] for e in retranslate_entries} | rejected_set

    # ===== Tier 1: Fast RSS News + Cantonese Translation (Runs every 15 mins in peak!) =====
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

    print(f"[INFO] Tier-1 RSS: {len(new_entries)} relevant new entries (skipped {len(rejected_set)} blocked).")
    ai_ok = True
    processed = []
    if new_entries:
        processed, new_rejected, ai_ok = translate_with_gemini(new_entries)
        for rid in new_rejected:
            if rid not in rejected_set:
                rejected_set.add(rid)
                rejected_list.append(rid)
        merged_items = merge_feed_items(processed, kept_existing)
        if ai_ok and processed:
            notify_discord(processed)
        time.sleep(5)
    else:
        merged_items = merge_feed_items([], kept_existing)

    # ===== Tier 2: Fast Live X Leaks Sync (Every ~25m in peak / 90m off-peak) =====
    last_x_sync = data.get("last_x_sync", "")
    new_x_items = []
    if should_run_x_sync(last_x_sync, now_hkt):
        live_x, x_ok = fetch_fast_x_leaks(now_hkt)
        if x_ok:
            last_x_sync = now_hkt.isoformat()
            if live_x:
                prev_ids = {i["id"] for i in merged_items}
                new_x_items = [x for x in live_x if x["id"] not in prev_ids]
                merged_items = merge_feed_items(live_x, merged_items)
                if new_x_items:
                    notify_discord(new_x_items)
        time.sleep(5)

    # ===== Tier 3: Heavy SBCs / Objectives / Full Two-Tier Evo Catalog =====
    maintenance = data["maintenance"]
    events = data["events"]
    expiring = data["expiring"]
    evos = data["evos"]
    all_evos = data.get("all_evos", [])
    daily_brief = data["daily_brief"]
    last_meta_sync = data.get("last_meta_sync", "")

    meta_updated = False
    if should_run_meta_sync(last_meta_sync, now_hkt):
        maintenance, events, fresh_exp, ok_a = fetch_maintenance_events_and_expiring(data, now_hkt)
        time.sleep(6)
        evos, all_evos, ok_b = fetch_all_evos_combined(evos, all_evos, now_hkt)
        expiring = merge_expiring_lists(fresh_exp, evos, all_evos, expiring, now_hkt)
        if ok_a or ok_b:
            last_meta_sync = now_hkt.isoformat()
            meta_updated = True
            ai_ok = True

    # Always prune expired SBCs / Evos / Events on EVERY run BEFORE building daily_brief
    events = prune_expired_events(events, now_hkt)
    evos = prune_expired_items(evos, now_hkt, require_due=False)
    all_evos = prune_expired_items(all_evos, now_hkt, require_due=False)
    expiring = prune_expired_items(expiring, now_hkt, require_due=True)

    # Always refresh daily_brief when date changed (new day!), or when meta/new leaks updated
    brief_is_stale = (daily_brief or {}).get("date", "") != now_hkt.strftime("%Y-%m-%d")
    if brief_is_stale or meta_updated or ((processed or new_x_items) and ai_ok):
        time.sleep(4)
        daily_brief = build_daily_brief(merged_items, expiring, now_hkt, daily_brief)

    output = {
        "version": "7.3",
        "updated_at": now_hkt.isoformat(),
        "last_x_sync": last_x_sync,
        "last_meta_sync": last_meta_sync,
        "status": "v7.3 高峰 15 分鐘高頻追蹤、每日自動換新日報、過濾低評分雜訊正常" if ai_ok else "已保留最新廣東話情報（本輪短暫限流，下輪自動重試）",
        "rejected_ids": rejected_list[-MAX_REJECTED_IDS:],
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
