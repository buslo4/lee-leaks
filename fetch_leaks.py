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
META_SYNC_INTERVAL_MIN = 115  # Full search sync every ~2 hours (instant during 02:00-02:45 HKT or manual dispatch)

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
    default = {
        "version": "5.0",
        "updated_at": "",
        "last_meta_sync": "",
        "status": "",
        "events": [{"id": "evt-daily", "name": "EA 每日刷新", "type": "daily_0200"}],
        "maintenance": {"active": False, "title": "", "window": "", "note": "", "url": "https://x.com/EASFCDirect"},
        "daily_brief": {"date": "", "bullets": []},
        "items": [],
        "evos": [],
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


def guess_reliability(source: str, text: str) -> str:
    s = (source or "").lower()
    t = (text or "").lower()
    if "ea official" in s or "ea.com" in s or "official" in t or "pitch notes" in t or "live now" in t:
        return "官宣"
    if "reddit" in s or "rumor" in t or "rumour" in t or "prediction" in t:
        return "社群傳聞"
    return "高可信流出"


def extract_json_payload(raw_text: str):
    """Robustly extract JSON array or object even when wrapped in markdown fences or prose."""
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
            with urllib.request.urlopen(req, timeout=65) as resp:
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


def should_run_meta_sync(last_meta_sync: str, now_hkt: datetime) -> bool:
    if os.environ.get("FORCE_FULL_SYNC", "").lower() == "true":
        print("[INFO] FORCE_FULL_SYNC=true -> running full metadata sync.")
        return True
    if not last_meta_sync:
        return True
    try:
        last_dt = datetime.fromisoformat(last_meta_sync)
        diff_min = (now_hkt - last_dt).total_seconds() / 60.0
    except Exception:
        return True

    # Right after EA daily 02:00 HKT drop (02:00 - 02:45), refresh if > 25 mins old
    if now_hkt.hour == 2 and now_hkt.minute <= 45 and diff_min >= 25:
        print(f"[INFO] Daily 02:00 HKT drop window (last sync {diff_min:.0f}m ago) -> running full metadata sync.")
        return True

    if diff_min >= META_SYNC_INTERVAL_MIN:
        print(f"[INFO] Last meta sync was {diff_min:.0f}m ago -> running full metadata sync.")
        return True

    print(f"[INFO] Quota-saver: skipping heavy search sync (last sync {diff_min:.0f}m ago).")
    return False


def fetch_maintenance_events_and_expiring(existing_data, now_hkt: datetime):
    """Single combined Google Search call to update EA maintenance alert, major promo countdowns, and expiring SBC/Evo/Objectives."""
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")

    extra_hint = ""
    try:
        req = urllib.request.Request("https://www.fut.gg/expiring-soon/", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=10) as resp:
            cleaned = clean_html(resp.read().decode("utf-8", errors="ignore"))[:2500]
        if "FC 27" in cleaned or "SBC" in cleaned:
            extra_hint = f"\n參考摘要（FUT.GG）：\n{cleaned[:1400]}\n"
    except Exception:
        pass

    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請用 Google Search 幫 EA Sports FC 27 Ultimate Team 查三件事並合併輸出一個 JSON Object：\n"
        "A) maintenance：查 @EASFCDirect 或 EA 官方喺未來 48 小時內有冇宣布停機維護（Scheduled Maintenance）。冇就設 active=false；有就填 active=true、title、window（香港時間段）、note、url。\n"
        "B) events：列出 2 個最接近且尚未開始或即將切換嘅 FC 27 大型主題活動倒數（例如下一個 Promo、TOTY 預熱／TOTY，target 用 ISO 8601 香港時間如 '2027-01-02T02:00:00+08:00'）。\n"
        "C) expiring：列出未來 1 至 21 日內未過期、最值得留意嘅 6 至 12 個 SBC、進化、任務或活動（due 用 ISO 8601 香港時間；type 從 ['SBC','進化','任務','活動'] 揀；用香港廣東話寫 title 同 35 字內 note）。\n"
        "只輸出純 JSON Object，格式嚴格如下：\n"
        '{"maintenance":{"active":false,"title":"","window":"","note":"","url":"https://x.com/EASFCDirect"},'
        '"events":[{"id":"evt-1","name":"活動名","target":"2027-01-02T02:00:00+08:00"}],'
        '"expiring":[{"id":"slug","title":"...","type":"SBC","due":"2027-01-04T02:00:00+08:00","note":"...","url":"https://www.fut.gg/expiring-soon/"}]}'
        f"{extra_hint}"
    )

    text_out = call_gemini(prompt, use_search=True, expect_json=False)
    parsed = extract_json_payload(text_out) if text_out else None

    maintenance = existing_data.get("maintenance", {"active": False, "title": "", "window": "", "note": "", "url": "https://x.com/EASFCDirect"})
    events = existing_data.get("events", [{"id": "evt-daily", "name": "EA 每日刷新", "type": "daily_0200"}])
    expiring = existing_data.get("expiring", [])

    if isinstance(parsed, dict):
        # 1. Maintenance
        m_obj = parsed.get("maintenance")
        if isinstance(m_obj, dict):
            maintenance = {
                "active": bool(m_obj.get("active", False)),
                "title": (m_obj.get("title") or "").strip(),
                "window": (m_obj.get("window") or "").strip(),
                "note": (m_obj.get("note") or "").strip(),
                "url": (m_obj.get("url") or "https://x.com/EASFCDirect").strip(),
            }

        # 2. Events (always prepend daily 02:00 refresh)
        ev_raw = parsed.get("events")
        if isinstance(ev_raw, list) and ev_raw:
            new_events = [{"id": "evt-daily", "name": "EA 每日刷新", "type": "daily_0200"}]
            for ev in ev_raw[:3]:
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

        # 3. Expiring
        exp_raw = parsed.get("expiring")
        valid_types = {"SBC", "進化", "任務", "活動"}
        if isinstance(exp_raw, list) and exp_raw:
            cleaned_exp = []
            seen = set()
            for row in exp_raw:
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
                t = row.get("type", "SBC")
                if t not in valid_types:
                    t = "SBC"
                slug = row.get("id") or hashlib.sha256(f"{title}-{due_iso}".encode()).hexdigest()[:10]
                if slug in seen:
                    continue
                seen.add(slug)
                cleaned_exp.append({
                    "id": f"auto-{slug}",
                    "title": title,
                    "type": t,
                    "due": due_iso,
                    "note": (row.get("note") or "").strip(),
                    "url": (row.get("url") or "https://www.fut.gg/expiring-soon/").strip(),
                })
            if cleaned_exp:
                cleaned_exp.sort(key=lambda x: x["due"])
                expiring = cleaned_exp[:15]

    # Always prune already expired items from fallback list
    pruned_exp = []
    for item in expiring:
        try:
            if datetime.fromisoformat(item["due"]) >= now_hkt - timedelta(hours=6):
                pruned_exp.append(item)
        except Exception:
            continue
    pruned_exp.sort(key=lambda x: x.get("due", ""))

    # Prune expired events while keeping daily_0200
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

    return maintenance, pruned_ev, pruned_exp


def fetch_evo_recommendations(existing_evos, now_hkt: datetime):
    """Uses Google Search to refresh active FC 27 Evolutions with multi-step chain + fallback routes."""
    now_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    prompt = (
        f"現在香港時間係 {now_str} (UTC+8)。\n"
        "請用 Google Search 查詢 EA Sports FC 27 Ultimate Team（如 FUT.GG Evolutions / FUTBIN）目前未過期、最熱門嘅 4 至 6 個進化（Evolutions），同時包含免費同付費進化。\n"
        "為每個進化提供 2 至 3 條推薦路線（routes）：\n"
        "- 第 1 條係最理想嘅連進鏈（例如 Step 1 → Step 2）或最佳單進；\n"
        "- 第 2 條必須係『如果玩家已用走其中一個中途 Evo』嘅單食或替代路線，方便 App 剔走已用 Evo 後自動切換最佳替代！\n"
        "- 若路線有 2 步以上，必須寫出防呆警句 order_warning（提醒先後次序免鎖死 0 金技或評分上限）。\n"
        "- 同一條進化鏈用到嘅同一個進化，請保持相同 evo_id（小寫英文加連字號，例如 'evo-frost-layer'）。\n"
        "- 全文用香港廣東話，只輸出純 JSON Array：\n"
        "- 必須為每個進化準確提供 max_ovr（整數上限，如 83、85、86）同 positions（英文位置代碼陣列，如 ['CB']、['LB','RB','CB']、['ST','LW','RW']，不限位置寫 ['ANY']），方便 App 照倉篩選。\n"
        '[{"id":"evo-slug","name":"中文名 (English Name)","is_free":true,"cost":"免費 或 50,000 幣","max_ovr":83,"positions":["CB"],"requirements":"總評/位置/金技條件","upgrades":"主要提升與金技","due":"2027-01-10T02:00:00+08:00","url":"https://www.fut.gg/evolutions/","routes":[{"id":"r-1","label":"路線名稱","steps":[{"evo_id":"evo-slug","name":"簡稱"}],"order_warning":"⚠️ 先後次序提醒（單步留空）","players":["球員1","球員2","球員3"],"note":"簡短廣東話點評"}]}]'
    )

    text_out = call_gemini(prompt, use_search=True, expect_json=False)
    parsed = extract_json_payload(text_out) if text_out else None

    if isinstance(parsed, list) and parsed:
        valid_evos = []
        for row in parsed[:6]:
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
            due_iso = parse_date(row.get("due") or "") if row.get("due") else ""
            req_text = (row.get("requirements") or "").strip()
            max_ovr = row.get("max_ovr")
            try:
                max_ovr = int(max_ovr) if max_ovr is not None else None
            except Exception:
                max_ovr = None
            if max_ovr is None:
                m_ovr = re.search(r"(?:≤|<=|max\s*ovr|總評[^0-9]{0,6})(\d{2})", req_text, re.IGNORECASE)
                max_ovr = int(m_ovr.group(1)) if m_ovr else 86
            raw_pos = row.get("positions")
            valid_pos_set = {"GK", "RB", "RWB", "CB", "LB", "LWB", "CDM", "CM", "CAM", "RM", "LM", "RW", "LW", "CF", "ST", "ANY"}
            positions = []
            if isinstance(raw_pos, list):
                positions = [str(p).strip().upper() for p in raw_pos if str(p).strip().upper() in valid_pos_set]
            if not positions:
                if "任何" in req_text or "ANY" in req_text.upper():
                    positions = ["ANY"]
                else:
                    found_pos = re.findall(r"\b(GK|RWB|LWB|RB|CB|LB|CDM|CAM|CM|RM|LM|RW|LW|CF|ST)\b", req_text.upper())
                    positions = list(dict.fromkeys(found_pos)) or ["ANY"]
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
            print(f"[OK] Refreshed {len(valid_evos)} Evo recommendations.")
            return valid_evos

    print(f"[INFO] Keeping {len(existing_evos or [])} existing Evo recommendations.")
    return existing_evos or []


def build_daily_brief(items, expiring, now_hkt: datetime, existing_brief):
    """Generates a 3-bullet 30-second Cantonese daily summary without using Google Search."""
    if not items and not expiring:
        return existing_brief

    top_items = [{"cat": i.get("category"), "rel": i.get("reliability"), "title": i.get("title"), "sum": i.get("summary")} for i in items[:10]]
    top_exp = [{"title": e.get("title"), "type": e.get("type"), "due": e.get("due")} for e in expiring[:5]]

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


def main():
    now_hkt = datetime.now(HKT)
    data = load_existing_data()
    existing_items = data["items"]
    seen_ids = {item["id"] for item in existing_items}

    # 1. Fetch RSS feeds & incrementally translate only unseen items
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

    print(f"[INFO] Found {len(new_entries)} new RSS entries.")
    ai_ok = True
    processed = []
    if new_entries:
        processed, ai_ok = translate_with_gemini(new_entries)
        merged_items = processed + existing_items
        if ai_ok and processed:
            notify_discord(processed)
    else:
        merged_items = existing_items

    merged_items.sort(key=lambda x: x.get("published_at", ""), reverse=True)
    merged_items = merged_items[:MAX_ITEMS]

    # 2. Quota-smart metadata sync (Maintenance + Major Events + Expiring + Evo Routes + Daily Brief)
    maintenance = data["maintenance"]
    events = data["events"]
    expiring = data["expiring"]
    evos = data["evos"]
    daily_brief = data["daily_brief"]
    last_meta_sync = data.get("last_meta_sync", "")

    run_meta = should_run_meta_sync(last_meta_sync, now_hkt)
    if run_meta:
        maintenance, events, expiring = fetch_maintenance_events_and_expiring(data, now_hkt)
        evos = fetch_evo_recommendations(evos, now_hkt)
        daily_brief = build_daily_brief(merged_items, expiring, now_hkt, daily_brief)
        last_meta_sync = now_hkt.isoformat()
    elif processed and ai_ok:
        # Refresh 30s daily brief lightly whenever new translated leaks arrive
        daily_brief = build_daily_brief(merged_items, expiring, now_hkt, daily_brief)

    output = {
        "version": "5.0",
        "updated_at": now_hkt.isoformat(),
        "last_meta_sync": last_meta_sync,
        "status": "AI 自動翻譯、進化路線與到期偵測運作正常" if ai_ok else "已保留最新情報（請檢查 GEMINI_API_KEY 額度或狀態）",
        "events": events,
        "maintenance": maintenance,
        "daily_brief": daily_brief,
        "items": merged_items,
        "evos": evos,
        "expiring": expiring,
    }

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f"[OK] Saved {len(merged_items)} leaks, {len(evos)} evos, {len(expiring)} expiring items.")


if __name__ == "__main__":
    main()
