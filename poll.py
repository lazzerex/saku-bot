import datetime as dt
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin

import feedparser
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).parent
CFG = json.loads((ROOT / "config.json").read_text("utf-8"))
STATE_FILE = ROOT / "state" / "seen.json"
BASE = "https://sakurazaka46.com"
RSSHUB = (os.environ.get("RSSHUB_BASE") or CFG["rsshub_base"]).rstrip("/")
TIMEOUT = 20
KEEP = 300
WARN_AFTER = 12
BLOG_PREVIEW = int(CFG.get("blog_preview_chars", 55))
RUN_BUDGET = int(CFG.get("run_budget_seconds", 240))
PHOTOS_TTL_DAYS = 14
IS_COMPONENTS_V2 = 1 << 15
JST = dt.timezone(dt.timedelta(hours=9))

S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0 (compatible; S46FeedBot/1.0)"
_RETRY = Retry(
    total=3,
    backoff_factor=1.5,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=("GET", "HEAD"),
    raise_on_status=False,
)
_ADAPTER = HTTPAdapter(max_retries=_RETRY, pool_connections=10, pool_maxsize=10)
S.mount("https://", _ADAPTER)
S.mount("http://", _ADAPTER)

LABEL = {
    "blog": "📝 Member blog",
    "news": "📰 Official news",
    "youtube": "▶️ YouTube",
    "tiktok": "🎵 TikTok",
    "x": "𝕏 Post",
    "instagram": "📸 Instagram",
    "ticket": "🎫 Ticket",
    "fcnews": "💗 Fan club",
}
BIG_IMAGE = {"youtube", "tiktok", "x", "instagram"}
HUB = {
    "tiktok": ["/tiktok/user/@sakurazaka46.officialtk"],
    "x": ["/twitter/user/sakurazaka46"],
    "instagram": ["/instagram/user/sakurazaka46jp", "/instagram/user/sakurazaka46_info_official"],
}

ROSTER = [
    "浅井恋乃未", "石森璃花", "稲熊ひな", "遠藤光莉", "遠藤理子", "大園玲", "大沼晶保", "小田倉麗奈",
    "勝又春", "小池美波", "幸阪茉里乃", "小島凪紗", "佐藤愛桜", "谷口愛季", "田村保乃", "中川智尋",
    "中嶋優月", "藤吉夏鈴", "松田里奈", "松本和子", "的野美青", "向井純葉", "村井優", "村山美羽",
    "目黒陽色", "森田ひかる", "守屋麗奈", "山川宇衣", "山﨑天", "山下瞳月", "山田桃実",
]
ROMAJI = {
    "Matsuda Rina": "松田里奈",
    "Endo Hikari": "遠藤光莉", "Ozono Rei": "大園玲", "Onuma Akiho": "大沼晶保",
    "Kousaka Marino": "幸阪茉里乃", "Tamura Hono": "田村保乃", "Fujiyoshi Karin": "藤吉夏鈴",
    "Morita Hikaru": "森田ひかる", "Moriya Rena": "守屋麗奈", "Yamasaki Ten": "山﨑天",
    "Ishimori Rika": "石森璃花", "Endo Riko": "遠藤理子", "Odakura Reina": "小田倉麗奈",
    "Kojima Nagisa": "小島凪紗", "Taniguchi Airi": "谷口愛季", "Nakashima Yuzuki": "中嶋優月",
    "Matono Mio": "的野美青", "Mukai Itoha": "向井純葉", "Murai Yu": "村井優",
    "Murayama Miu": "村山美羽", "Yamashita Shizuki": "山下瞳月",
    "Asai Konomi": "浅井恋乃未", "Inaguma Hina": "稲熊ひな", "Katsumata Haru": "勝又春",
    "Sato Neo": "佐藤愛桜", "Nakagawa Chihiro": "中川智尋", "Matsumoto Wako": "松本和子",
    "Meguro Hiiro": "目黒陽色", "Yamakawa Ui": "山川宇衣", "Yamada Momomi": "山田桃実",
}


def norm(s):
    return s.replace("﨑", "崎").replace("\u3000", "").replace(" ", "").lower()


KNOWN = {norm(n) for n in ROSTER}


def resolve(name):
    n = norm(name)
    for r, k in ROMAJI.items():
        if n in (norm(r), norm(k)):
            return k
    return name.strip()


def display_name(name, state=None, romaji=None):
    r = romaji or ((state or {}).get("romaji", {})).get(norm(name))
    r = r or next((rm for rm, kj in ROMAJI.items() if norm(kj) == norm(name)), None)
    return f"{name} ({r})" if r else name


def now():
    return dt.datetime.now(JST)


def get(url):
    r = S.get(url, timeout=TIMEOUT)
    r.raise_for_status()
    return r.text


def item(src, id_, title, url, text=None, thumb=None, author=None, desc=None, tag=None):
    return {
        "source": src,
        "id": id_,
        "title": title[:256],
        "url": url,
        "text": text or title,
        "thumb": thumb,
        "author": author,
        "desc": desc,
        "tag": tag,
        "title_raw": None,
        "preview": desc,
        "fields": [],
        "icon": None,
        "ts": None,
        "tr": {},
        "images": [],
    }


DATE_SLASH = re.compile(r"(\d{4}/\d{1,2}/\d{1,2})")
NEWS_RE = re.compile(r"^(?P<cat>\S+)\s+(?P<date>\d{4}\.\d{2}\.\d{2})\s+(?P<title>.+)$", re.S)
_CT = {}


def fmt_date(s):
    y, m, d = (int(x) for x in s.split("/"))
    return f"{y}/{m:02d}/{d:02d}"


def fetch_blog():
    soup = BeautifulSoup(get(BASE + CFG["site"]["blog"]), "html.parser")
    for a in soup.select('a[href*="/diary/blog/list"][href*="ct="]'):
        mc = re.search(r"[?&]ct=(\d+)", a["href"])
        nm = " ".join(a.get_text().split())
        if mc and nm:
            _CT[norm(nm)] = mc.group(1)
    out = {}
    for a in soup.select('a[href*="/diary/detail/"]'):
        m_id = re.search(r"/diary/detail/(\d+)", a["href"])
        raw = a.get_text("\n", strip=True)
        flat = " ".join(raw.split())
        m = DATE_SLASH.search(flat)
        if not m_id or not m or m_id.group(1) in out:
            continue
        name = flat[:m.start()].strip()
        rest = re.sub(r"\s*MORE$", "", flat[m.end():].strip())
        lines = [x for x in raw.split("\n") if x.strip() and x.strip() != "MORE"]
        k = next((n for n, x in enumerate(lines) if m.group(1) in x), None)
        after = lines[k + 1:] if k is not None else []
        title, desc = (after[0], after[1]) if len(after) >= 2 else (rest[:60], rest)
        box = a.find_parent("li") or a
        img = box.find("img")
        out[m_id.group(1)] = item(
            "blog", m_id.group(1), f"{name}: {title}", urljoin(BASE, a["href"]), name, None,
            author=name, desc=desc[:BLOG_PREVIEW], tag=fmt_date(m.group(1)),
        )
        out[m_id.group(1)]["title_raw"] = title
        out[m_id.group(1)]["icon"] = urljoin(BASE, img["src"]) if img and img.get("src") else None
    if not out:
        raise RuntimeError("0 blog posts found; page layout may have changed")
    return list(out.values())


def fetch_month_list(kind, frag, id_re):
    t = now()
    months = [t.strftime("%Y%m")]
    if t.day <= 3:
        months.append((t.replace(day=1) - dt.timedelta(days=1)).strftime("%Y%m"))
    out = {}
    for ym in months:
        soup = BeautifulSoup(get(BASE + CFG["site"][kind].format(ym=ym)), "html.parser")
        for a in soup.select(f'a[href*="{frag}"]'):
            m_id = re.search(id_re, a["href"])
            if not m_id or m_id.group(1) in out:
                continue
            flat = " ".join(a.get_text(" ", strip=True).split())
            m = NEWS_RE.match(flat)
            cat, date, title = (m["cat"], m["date"], m["title"]) if m else (None, None, flat)
            out[m_id.group(1)] = item(
                kind, m_id.group(1), title, urljoin(BASE, a["href"]),
                tag=" · ".join(x for x in (cat, date) if x),
            )
    if not out:
        raise RuntimeError(f"0 {kind} items found; page layout may have changed")
    return list(out.values())


def fetch_news():
    return fetch_month_list("news", "/news/detail/", r"/news/detail/([A-Za-z0-9]+)")


def fetch_fcnews():
    return fetch_month_list("fcnews", "/group/detail/", r"/group/detail/([A-Za-z0-9]+)")


TICKET_RE = re.compile(r"^(?P<date>\d{4}\.\d{2}\.\d{2})\s*(?P<title>.+)$", re.S)


def fetch_ticket():
    soup = BeautifulSoup(get(BASE + CFG["site"]["ticket"]), "html.parser")
    out = {}
    for a in soup.select('a[href*="/ticket/detail/"]'):
        m_id = re.search(r"/ticket/detail/([^/?#]+)", a["href"])
        if not m_id or m_id.group(1) in out:
            continue
        flat = " ".join(a.get_text(" ", strip=True).split())
        m = TICKET_RE.match(flat)
        date, title = (m["date"], m["title"]) if m else (None, flat)
        out[m_id.group(1)] = item("ticket", m_id.group(1), title, urljoin(BASE, a["href"]), tag=date)
    if not out:
        raise RuntimeError("0 ticket items found; page layout may have changed")
    return list(out.values())


SCHED_DATE = re.compile(r"^(\d{4}\.\d{2}\.\d{2})(?:\s+(\d{1,2}:\d{2}.*))?$")
TIME_LINE = re.compile(r"^\d{1,2}:\d{2}")


def schedule_entries(t):
    html = get(BASE + CFG["site"]["schedule"].format(ymd=t.strftime("%Y%m%d")))
    lines = [x.strip() for x in BeautifulSoup(html, "html.parser").get_text("\n").split("\n") if x.strip()]
    entries, i = [], 0
    while i < len(lines):
        m = SCHED_DATE.match(lines[i])
        if not m:
            i += 1
            continue
        date, tm, j = m.group(1), m.group(2), i + 1
        if not tm and j < len(lines) and TIME_LINE.match(lines[j]):
            tm, j = lines[j], j + 1
        if j + 1 >= len(lines):
            break
        cat, title, k, members = lines[j], lines[j + 1], j + 2, []
        if k < len(lines) and lines[k] == "メンバー":
            k += 1
            while k < len(lines) and (norm(lines[k]) in KNOWN or lines[k] == "櫻坂46"):
                members.append(lines[k])
                k += 1
        entries.append({"date": date, "time": tm, "cat": cat, "title": title, "members": members})
        i = k
    return entries


def maybe_digest(state):
    cfg = CFG.get("schedule_digest", {})
    t = now()
    today = t.strftime("%Y-%m-%d")
    if not cfg.get("enabled") or t.hour < int(cfg.get("hour_jst", 8)) or state.get("digest_date") == today:
        return
    url = webhook_for("schedule")
    if not url:
        return
    try:
        todays = [e for e in schedule_entries(t) if e["date"] == t.strftime("%Y.%m.%d")]
        if todays:
            todays.sort(key=lambda e: (e["time"] is not None, (e["time"] or "").zfill(5)))
            rows = []
            for e in todays:
                who = f" — {', '.join(display_name(m, state) for m in e['members'])}" if e["members"] else ""
                rows.append(f"`{e['time'] or '終日'}` [{e['cat']}] **{e['title']}**{who}")
            desc = "\n".join(rows)[:4000]
            send(url, None, {
                "title": f"📅 Today's schedule · {t.strftime('%m/%d')}",
                "description": desc,
                "url": BASE + CFG["site"]["schedule"].format(ymd=t.strftime("%Y%m%d")),
                "color": 0xF19DB5,
            })
        state["digest_date"] = today
        print(f"[schedule] digest: {len(todays)} entries")
    except Exception as ex:
        print(f"[schedule] FAILED: {ex}")


def get_retry(url, tries=3, wait=4):
    for n in range(tries):
        try:
            return get(url)
        except requests.HTTPError as ex:
            code = ex.response.status_code if ex.response is not None else 0
            if n == tries - 1 or code not in (404, 429, 500, 502, 503, 504):
                raise
            time.sleep(wait * (n + 1))


VIDEO_RE = re.compile(r"^(\d{4})\.\s*(\d{1,2})\.\s*(\d{1,2})\s+UP\s+(.+)$", re.S)


def yt_thumb(vid, fallback=None):
    for variant in ("maxresdefault.jpg", "sddefault.jpg"):
        u = f"https://i.ytimg.com/vi/{vid}/{variant}"
        try:
            r = S.head(u, timeout=10)
            if r.status_code == 200:
                return u
        except Exception:
            pass
    return fallback or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"


def fetch_site_videos():
    soup = BeautifulSoup(get(BASE + CFG["site"]["video"]), "html.parser")
    heading = re.compile(r"櫻坂チャンネル|OFFICIAL YouTube CHANNEL")
    out = {}
    for a in soup.select('a[href*="/contents/"]'):
        m_id = re.search(r"/contents/([\w-]{11})(?:[?#]|$)", a["href"])
        if not m_id or m_id.group(1) in out:
            continue
        flat = " ".join(a.get_text(" ", strip=True).split())
        m = VIDEO_RE.match(flat)
        title = m.group(4) if m else flat
        sect = a.find_previous(string=heading)
        label = "variety" if sect and "チャンネル" in sect else "music"
        vid = m_id.group(1)
        out[vid] = item(
            "youtube", f"yt:video:{vid}", f"[{label}] {title}",
            f"https://www.youtube.com/watch?v={vid}", title,
            f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        )
    if not out:
        raise RuntimeError("0 videos found on the site video page")
    return list(out.values())


def fetch_youtube_rss(state):
    ids = state.setdefault("yt_ids", {})
    out, errors = [], []
    for label, handle in CFG["youtube_handles"].items():
        try:
            if handle not in ids:
                html = get(f"https://www.youtube.com/@{handle}")
                m = re.search(r'"channelId":"(UC[\w-]{22})"', html) or re.search(r"channel_id=(UC[\w-]{22})", html)
                if not m:
                    raise RuntimeError(f"channel id not found for @{handle}")
                ids[handle] = m.group(1)
            feed = feedparser.parse(get_retry(f"https://www.youtube.com/feeds/videos.xml?channel_id={ids[handle]}"))
            for e in feed.entries[:10]:
                th = e.media_thumbnail[0]["url"] if e.get("media_thumbnail") else None
                out.append(item("youtube", e.id, f"[{label}] {e.title}", e.link, e.title, th))
        except Exception as ex:
            errors.append(f"{label}: {ex}")
            print(f"[youtube] RSS {label} failed: {ex}")
    return out, errors


def fetch_youtube(state):
    out, errors = fetch_youtube_rss(state)
    if errors or not out:
        seen_ids = {i["id"] for i in out}
        try:
            for i in fetch_site_videos():
                if i["id"] not in seen_ids:
                    out.append(i)
                    seen_ids.add(i["id"])
        except Exception as ex:
            errors.append(f"site: {ex}")
            print(f"[youtube] site fallback failed: {ex}")
    if not out:
        raise RuntimeError("; ".join(errors)[:150] or "no videos returned")
    return out


def fetch_hub(src):
    out, errors = [], []
    for p in HUB[src]:
        try:
            feed = feedparser.parse(get(RSSHUB + p))
            if not feed.entries:
                raise RuntimeError("empty feed")
            for e in feed.entries[:10]:
                summ = e.get("summary", "")
                m = re.search(r'<img[^>]+src="([^"]+)"', summ)
                title = BeautifulSoup(e.get("title") or summ, "html.parser").get_text(" ", strip=True)[:200]
                out.append(item(src, e.get("id") or e.link, title, e.link, title, m.group(1) if m else None))
        except Exception as ex:
            errors.append(f"{p}: {ex}")
    if not out:
        raise RuntimeError("; ".join(errors)[:150])
    return out


def fetch(src, state):
    if src == "blog":
        return fetch_blog()
    if src == "news":
        return fetch_news()
    if src == "fcnews":
        return fetch_fcnews()
    if src == "ticket":
        return fetch_ticket()
    if src == "youtube":
        return fetch_youtube(state)
    return fetch_hub(src)


TR = CFG.get("translate", {})
PREVIEW = int(CFG.get("preview_chars", 300))
_ROMAJI_REV = {}
for _r, _k in ROMAJI.items():
    _ROMAJI_REV[_k] = _r
    _ROMAJI_REV[_k.replace("﨑", "崎")] = _r
_tr = {"ok": 0, "fail": 0, "streak": 0, "calls": 0, "p_streak": {}}
PROVIDER_FAIL_LIMIT = 2


def prep_jp(text):
    for kanji, romaji in _ROMAJI_REV.items():
        text = text.replace(kanji, f" {romaji} ")
    return text.replace("櫻坂46", "Sakurazaka46").replace("櫻坂", "Sakurazaka")


def _google(text, tgt):
    from deep_translator import GoogleTranslator
    return GoogleTranslator(source="ja", target=tgt).translate(text)


def _mymemory(text, tgt):
    from deep_translator import MyMemoryTranslator
    return MyMemoryTranslator(source="ja-JP", target={"en": "en-GB", "vi": "vi-VN"}[tgt]).translate(text)


def _providers():
    if os.environ.get("GITHUB_ACTIONS"):
        return (_mymemory, _google)
    return (_google, _mymemory)


def translate(text, tgt):
    text = (text or "").strip()
    if not text or _tr["streak"] >= 3 or _tr["calls"] >= int(TR.get("max_calls_per_run", 24)):
        return None
    _tr["calls"] += 1
    src_text = prep_jp(text)[:int(TR.get("max_chars", 400))]
    for fn in _providers():
        pname = fn.__name__
        if _tr["p_streak"].get(pname, 0) >= PROVIDER_FAIL_LIMIT:
            continue
        try:
            out = fn(src_text, tgt)
            if out and out.strip():
                _tr["ok"] += 1
                _tr["streak"] = 0
                _tr["p_streak"][pname] = 0
                time.sleep(0.4)
                return " ".join(out.split())
        except Exception as ex:
            _tr["p_streak"][pname] = _tr["p_streak"].get(pname, 0) + 1
            print(f"[translate] {pname} {tgt} failed: {str(ex)[:80]}")
    _tr["fail"] += 1
    _tr["streak"] += 1
    return None


def add_translations(i):
    if not TR.get("enabled") or i["source"] not in TR.get("sources", []):
        return
    if i["source"] == "blog" and not (i.get("title_raw") or "").strip():
        return
    title = i.get("title_raw") or i["title"]
    for lg in TR.get("languages", ["en", "vi"]):
        t = translate(title, lg)
        if t:
            i["tr"][lg] = (t, None)


WD = {"月": "Mon", "火": "Tue", "水": "Wed", "木": "Thu", "金": "Fri", "土": "Sat", "日": "Sun", "祝": "Hol"}
GLOSS = [
    ("夕方以降", " evening or later"),
    ("オフィシャル先行", "Official presale"),
    ("イオンカード先行", "AEON Card presale"),
    ("ファンクラブ抽選先行", "FC lottery presale"),
    ("Leminoスペシャルシート", "Lemino Special Seat"),
    ("全席指定", "Reserved seats"),
    ("親子・女性エリア", "Parent-child / women's area"),
]
SECTIONS = [
    ("日程", "📅 Dates · Ngày"),
    ("会場", "📍 Venue · Địa điểm"),
    ("料金", "💴 Price · Giá vé"),
    ("受付期間", "📝 Application · Đăng ký"),
    ("先行受付スケジュール", "🎟 Presale · Bán trước"),
    ("チケット一般発売", "🛒 General sale · Bán đại trà"),
]
STOP_LINE = ("【", "※", "＜", "■", "―", "<", "●", "ファンクラブ", "受付URL", "以下")
BODY_STOP = ("NEW ENTRY", "RECENT TICKET NEWS", "TICKET 一覧へ", "お申し込みは会員のみ")
DATE_LINE = re.compile(r"^\d{4}\.\d{2}\.\d{2}$")
BLOG_TS_RE = re.compile(r"(\d{4})/(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})")


def fmt_jp(text):
    text = re.sub(r"(\d{4})年(\d{1,2})月(\d{1,2})日", lambda m: f"{m[1]}/{int(m[2]):02d}/{int(m[3]):02d}", text)
    text = re.sub(r"(?<![\d/])(\d{1,2})月(\d{1,2})日", lambda m: f"{int(m[1]):02d}/{int(m[2]):02d}", text)
    text = re.sub(
        r"[(（]([月火水木金土日祝][月火水木金土日祝･・]*)[)）]",
        lambda m: " (" + "/".join(WD[c] for c in re.findall("[月火水木金土日祝]", m[1])) + ")",
        text,
    )
    text = text.replace("開場", "doors ").replace("開演", "start ").replace("〜", " – ").replace("～", " – ")
    text = re.sub(r"([\d,]+)円(?:[（(]税込[）)])?", lambda m: f"¥{m[1]}" + (" (tax incl.)" if "税込" in m[0] else ""), text)
    for jp, en in GLOSS:
        text = text.replace(jp, en)
    text = re.sub(r"\)(\d)", r") \1", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.rstrip("– ").strip()


def body_lines(url, title):
    soup = BeautifulSoup(get(url), "html.parser")
    root = soup.body or soup
    for t in root(["script", "style"]):
        t.decompose()
    lines = [x.strip() for x in root.get_text("\n").split("\n") if x.strip()]
    key = norm(title)
    start = next((n for n, x in enumerate(lines) if norm(x) == key), None)
    if start is None:
        start = next((n for n, x in enumerate(lines) if len(key) >= 12 and norm(x).startswith(key[:12])), None)
    if start is None:
        return []
    out = []
    for x in lines[start + 1:]:
        if x.startswith(BODY_STOP):
            break
        out.append(x)
    return out


def preview_from(lines, limit):
    out, n = [], 0
    for x in lines:
        if x.startswith(("―", "<", "＜", "【", "以下ご確認")) or DATE_LINE.match(x):
            break
        if x.startswith(("●", "※", "■")):
            continue
        out.append(x)
        n += len(x)
        if n >= limit:
            break
    return " ".join(out)[:limit]


def extract_sections(lines):
    found = {}
    for n, x in enumerate(lines):
        m = re.match(r"^【(.+?)】\s*(.*)$", x)
        if not m or m.group(1) not in dict(SECTIONS) or m.group(1) in found:
            continue
        label, vals = m.group(1), ([m.group(2)] if m.group(2) else [])
        stops = ("【", "※", "＜") if label == "料金" else STOP_LINE
        for y in lines[n + 1:n + 6]:
            if y.startswith(stops):
                break
            vals.append(y)
            if label == "会場":
                break
        vals = [v for v in vals if v]
        if vals:
            found[label] = vals[:4]
    return found


def enrich_detail(i):
    lines = body_lines(i["url"], i["title"])
    if not lines:
        return
    i["preview"] = preview_from(lines, PREVIEW) or i["preview"]
    sec = extract_sections(lines)
    for jp, name in SECTIONS:
        if jp in sec:
            i["fields"].append((name, "\n".join(fmt_jp(v) for v in sec[jp])))
    m = re.search(r"抽選結果の発表は、(.+?)を予定", "\n".join(lines))
    if m:
        i["fields"].append(("📣 Results · Kết quả", fmt_jp(m.group(1))))


def _photos_stale(state):
    day = state.get("photos_day")
    if not day:
        return True
    try:
        prev = dt.date.fromisoformat(day)
        return (now().date() - prev).days >= PHOTOS_TTL_DAYS
    except ValueError:
        return True


def member_photos(state, want):
    cache = state.setdefault("member_photos", {})
    today = now().strftime("%Y-%m-%d")
    if want in cache and not _photos_stale(state):
        return cache
    if state.get("photos_day") == today and want in cache:
        return cache
    state["photos_day"] = today
    soup = BeautifulSoup(get(BASE + CFG["site"]["news"].format(ym=now().strftime("%Y%m"))), "html.parser")
    for img in soup.select('img[src*="400_320_102400"]'):
        name = img.find_next(string=lambda s: isinstance(s, str) and s.strip())
        if name:
            cache[norm(name.strip())] = urljoin(BASE, img["src"])
    return cache


def prev_blog(i, state):
    author_key = norm(i.get("author") or "")
    cur = int(i["id"])
    cached = state.get("last_blog", {}).get(author_key)
    if cached and int(cached.get("id", 0)) < cur and cached.get("date"):
        try:
            return dt.date.fromisoformat(cached["date"])
        except ValueError:
            pass
    ct = _CT.get(author_key)
    if not ct:
        return None
    soup = BeautifulSoup(get(f"{BASE}/s/s46/diary/blog/list?ima=0000&ct={ct}"), "html.parser")
    for a in soup.select('a[href*="/diary/detail/"]'):
        m_id = re.search(r"/diary/detail/(\d+)", a["href"])
        flat = " ".join(a.get_text(" ", strip=True).split())
        m = DATE_SLASH.search(flat)
        if m_id and m and int(m_id.group(1)) < cur and author_key in norm(flat):
            y, mo, d = (int(x) for x in m.group(1).split("/"))
            return dt.date(y, mo, d)
    return None


def record_last_blog(i, state):
    author_key = norm(i.get("author") or "")
    if not author_key:
        return
    cur = int(i["id"])
    d = dt.datetime.fromisoformat(i["ts"]).date() if i.get("ts") else now().date()
    store = state.setdefault("last_blog", {})
    prev = store.get(author_key)
    if not prev or cur >= int(prev.get("id", 0)):
        store[author_key] = {"id": cur, "date": d.isoformat()}


def enrich_blog(i, state):
    soup = BeautifulSoup(get(i["url"]), "html.parser")

    h1 = soup.select_one("h1.title") or soup.select_one(".box-ttl h1")
    if not h1:
        for cand in soup.find_all("h1"):
            if cand.find("img"):
                continue
            h1 = cand
            break

    if h1 is not None:
        raw_title = " ".join(h1.get_text().split())
        i["title_raw"] = raw_title if raw_title else None
    else:
        i["title_raw"] = None

    romaji = None
    eigo = soup.select_one(".eigo-wrap .eigo") or soup.select_one("p.eigo")
    if eigo:
        s = " ".join(eigo.get_text().split())
        if re.match(r"^[A-Z][A-Z .'\-]+$", s):
            parts = s.title().split()
            romaji = " ".join(reversed(parts)) if len(parts) == 2 else s.title()

    article = soup.select_one("div.box-article")
    images = []
    if article is not None:
        for el in article.find_all("img"):
            raw = el.get("src") or el.get("data-src") or el.get("data-original") or ""
            if "/files/14/diary/" in raw:
                full = urljoin(BASE, raw)
                if full not in images:
                    images.append(full)
        body_copy = BeautifulSoup(str(article), "html.parser")
        for tag in body_copy(["script", "style"]):
            tag.decompose()
        body_text = " ".join(body_copy.get_text(" ", strip=True).split())
        if body_text:
            i["preview"] = body_text[:BLOG_PREVIEW].rstrip() + ("…" if len(body_text) > BLOG_PREVIEW else "")

    ts = None
    foot_date = soup.select_one(".blog-foot .date") or soup.select_one(".blog-foot")
    if foot_date:
        m = BLOG_TS_RE.search(foot_date.get_text(" ", strip=True))
        if m:
            ts = dt.datetime(*map(int, m.groups()), tzinfo=JST).isoformat()
    if not ts:
        m = BLOG_TS_RE.search(soup.get_text(" ", strip=True))
        if m:
            ts = dt.datetime(*map(int, m.groups()), tzinfo=JST).isoformat()
    i["ts"] = ts or i["ts"]

    try:
        pd = prev_blog(i, state)
        if pd:
            cur = dt.datetime.fromisoformat(i["ts"]).date() if i["ts"] else now().date()
            n = (cur - pd).days
            i["prev"] = (pd.strftime("%Y/%m/%d"), "same day" if n <= 0 else f"{n} day{'s' if n != 1 else ''} earlier")
    except Exception as ex:
        print(f"[blog] previous blog lookup failed: {ex}")

    if romaji and i.get("author"):
        state.setdefault("romaji", {})[norm(i["author"])] = romaji
    if i.get("author"):
        i["romaji"] = romaji or state.get("romaji", {}).get(norm(i["author"]))
        shown = display_name(i["author"], state, i["romaji"])
        title_label = i["title_raw"] or "無題 (Untitled)"
        i["title"] = f"{shown}: {title_label}"[:256]

    i["images"] = images
    if images:
        i["thumb"] = images[0]

    prof_img = soup.select_one(".blog-prof-r img")
    if i.get("author"):
        author_key = norm(i["author"])
        if prof_img and prof_img.get("src"):
            prof_url = urljoin(BASE, prof_img["src"])
            state.setdefault("member_photos", {})[author_key] = prof_url
            i["icon"] = prof_url
        else:
            i["icon"] = member_photos(state, author_key).get(author_key) or i.get("icon")


def enrich_youtube(i):
    m = re.search(r"yt:video:([\w-]{11})$", i["id"])
    if m:
        i["thumb"] = yt_thumb(m.group(1), i.get("thumb"))


def enrich(i, state):
    try:
        if i["source"] == "blog":
            enrich_blog(i, state)
        elif i["source"] in ("news", "ticket"):
            enrich_detail(i)
        elif i["source"] == "youtube":
            enrich_youtube(i)
    except Exception as ex:
        print(f"[{i['source']}] enrich failed: {ex}")


def webhook_for(src):
    return os.environ.get(f"WEBHOOK_{src.upper()}") or os.environ.get("DISCORD_WEBHOOK_URL")


def _with_query(url, param):
    return f"{url}&{param}" if "?" in url else f"{url}?{param}"


def send(url, content=None, embed=None, embeds=None, files=None, components=None):
    if components is not None:
        target = _with_query(url, "with_components=true")
        body = {
            "username": "SakuBot",
            "flags": IS_COMPONENTS_V2,
            "components": components,
            "allowed_mentions": {"parse": ["users", "roles"]},
        }
    else:
        target = url
        body = {
            "username": "SakuBot",
            "content": content or None,
            "allowed_mentions": {"parse": ["users", "roles"]},
        }
        if embeds:
            body["embeds"] = embeds
        elif embed:
            body["embeds"] = [embed]
    for _ in range(3):
        if files:
            r = S.post(
                target,
                data={"payload_json": json.dumps(body)},
                files={f"files[{n}]": f for n, f in enumerate(files)},
                timeout=60,
            )
        else:
            r = S.post(target, json=body, timeout=TIMEOUT)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        if r.status_code >= 400:
            print(f"[discord] HTTP {r.status_code}: {r.text[:300]}")
        r.raise_for_status()
        return
    raise RuntimeError("rate limited")


BP = CFG.get("blog_photos", {})
MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}


def download(url, n):
    r = S.get(url, timeout=30, headers={"Referer": BASE + "/"})
    r.raise_for_status()
    ext = url.split("?")[0].rsplit(".", 1)[-1].lower()
    ext = ext if ext in MIME else "jpg"
    return (f"{n:02d}.{ext}", r.content, MIME[ext])


def _download_indexed(args):
    n, u = args
    try:
        return n, download(u, n)
    except Exception as ex:
        print(f"[blog] photo {n} download failed: {ex}")
        return n, None


def prepare_photos(i):
    if BP.get("mode", "upload") != "upload" or not i.get("images"):
        return []
    limit = int(BP.get("max_mb_per_message", 9)) * 1024 * 1024
    urls = list(enumerate(i["images"][:int(BP.get("max", 10))], 1))
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(urls)))) as pool:
        fetched = list(pool.map(_download_indexed, urls))
    fetched.sort(key=lambda pair: pair[0])
    groups, cur, size = [], [], 0
    for n, f in fetched:
        if f is None:
            continue
        if len(f[1]) > limit:
            print(f"[blog] photo {n} skipped ({len(f[1]) / (1024 * 1024):.2f} MiB > {limit // (1024 * 1024)} MiB limit)")
            continue
        if cur and (len(cur) >= 10 or size + len(f[1]) > limit):
            groups.append(cur)
            cur, size = [], 0
        cur.append(f)
        size += len(f[1])
    if cur:
        groups.append(cur)
    return groups


def send_post(url, content, embed, groups):
    send(url, content, embed)
    for idx, g in enumerate(groups, 1):
        time.sleep(1)
        try:
            send(url, None, files=g)
        except Exception as ex:
            print(f"[blog] attachment batch {idx}/{len(groups)} failed after main embed: {ex}")


FLAG = {"en": "🇬🇧 English · Title", "vi": "🇻🇳 Tiếng Việt · Tiêu đề"}


def build_blog_components(i, pings="", first_group=None):
    author_jp = i.get("author") or "Sakurazaka46 Member"
    romaji = i.get("romaji") or next((rm for rm, kj in ROMAJI.items() if norm(kj) == norm(author_jp)), None)
    raw_title = (i.get("title_raw") or "").strip()
    title_text = f"「{raw_title}」" if raw_title else "「無題」 (Untitled Post)"

    header_lines = [
        f"**🌸 {author_jp}**",
        f"-# {romaji} · Blog" if romaji else "-# Sakurazaka46 · Blog",
        f"### [{title_text}]({i['url']})",
    ]
    header_block = {"type": 10, "content": "\n".join(header_lines)[:1000]}

    container_children = []
    if i.get("icon"):
        container_children.append({
            "type": 9,
            "components": [header_block],
            "accessory": {"type": 11, "media": {"url": i["icon"]}},
        })
    else:
        container_children.append(header_block)

    body_parts = []
    if i.get("preview"):
        body_parts.append(f"> {i['preview']}")

    meta_lines = []
    if i.get("ts"):
        ts_dt = dt.datetime.fromisoformat(i["ts"])
        dt_str = ts_dt.strftime("%Y/%m/%d %H:%M JST")
        meta_lines.append(f"🕒 **{dt_str}** (<t:{int(ts_dt.timestamp())}:R>)")
    if i.get("prev"):
        prev_date, gap = i["prev"]
        meta_lines.append(f"↩️ Last post: **{prev_date}** ({gap})")
    if meta_lines:
        body_parts.append("\n".join(meta_lines))

    short_flag = {"en": "🇬🇧 EN", "vi": "🇻🇳 VI"}
    tr_lines = []
    for lg, (t, _) in i.get("tr", {}).items():
        if t:
            tr_lines.append(f"{short_flag.get(lg, FLAG[lg])}: **{t}**")
    if tr_lines:
        body_parts.append("\n".join(tr_lines))

    if body_parts:
        container_children.append({"type": 10, "content": "\n\n".join(body_parts)[:2500]})

    gallery_items = None
    if first_group:
        gallery_items = [{"media": {"url": f"attachment://{f[0]}"}} for f in first_group]
    elif i.get("thumb") and BP.get("mode", "upload") != "upload":
        gallery_items = [{"media": {"url": i["thumb"]}}]

    if gallery_items:
        container_children.append({"type": 14, "divider": True, "spacing": 1})
        container_children.append({"type": 12, "items": gallery_items})

    photo_count = len(i.get("images") or [])
    footer_bits = ["SakuBot"]
    if photo_count:
        footer_bits.append(f"{photo_count} photo{'s' if photo_count != 1 else ''}")
    if i.get("tr"):
        footer_bits.append("auto-translated")
    footer_bits.append(f"[Read full post ↗]({i['url']})")
    container_children.append({"type": 10, "content": "-# " + " · ".join(footer_bits)})

    top = []
    if pings:
        top.append({"type": 10, "content": pings})
    top.append({
        "type": 17,
        "accent_color": 0xF19DB5,
        "components": container_children,
    })
    return top


def build_gallery_components(group):
    return [{
        "type": 17,
        "accent_color": 0xF19DB5,
        "components": [{
            "type": 12,
            "items": [{"media": {"url": f"attachment://{f[0]}"}} for f in group],
        }],
    }]


def send_blog_post(url, pings, i, groups):
    first_group = groups[0] if groups else None
    rest_groups = groups[1:] if len(groups) > 1 else []
    try:
        send(url, files=first_group, components=build_blog_components(i, pings, first_group))
    except requests.HTTPError as ex:
        code = ex.response.status_code if ex.response is not None else 0
        if code in (400, 403):
            print(f"[blog] Components V2 rejected ({code}), falling back to legacy embed")
            send_post(url, pings, build_embed(i, attach=bool(groups)), groups)
            return
        raise
    for idx, g in enumerate(rest_groups, 2):
        time.sleep(1)
        try:
            send(url, files=g, components=build_gallery_components(g))
        except Exception as ex:
            print(f"[blog] photo batch {idx}/{len(groups)} failed after main message: {ex}")


def build_embed(i, attach=False):
    label = LABEL[i["source"]] + (f" · {i['tag']}" if i.get("tag") else "")
    e = {
        "title": (i["title"] or "New post")[:256],
        "url": i["url"],
        "color": 0xF19DB5,
        "author": {"name": label[:256]},
    }
    if i.get("icon") and i["source"] != "blog":
        e["author"]["icon_url"] = i["icon"]

    fields = []

    if i["source"] == "blog":
        who = display_name(i["author"], romaji=i.get("romaji")) if i.get("author") else "Sakurazaka46 Member"
        raw_title = (i.get("title_raw") or "").strip()

        e["author"] = {"name": f"🌸 {who} • Blog Update"[:256]}
        if i.get("icon"):
            e["author"]["icon_url"] = i["icon"]

        e["title"] = f"「{raw_title}」"[:256] if raw_title else "「無題」 (Untitled Post)"

        desc_parts = []
        if i.get("preview"):
            desc_parts.append(f"### > {i['preview']}")

        meta_lines = []
        if i.get("ts"):
            dt_str = dt.datetime.fromisoformat(i["ts"]).strftime("%Y/%m/%d %H:%M JST")
            meta_lines.append(f"🕒 **{dt_str}**")
        if i.get("prev"):
            prev_date, gap = i["prev"]
            meta_lines.append(f"↩️ Last post: **{prev_date}** ({gap})")

        if meta_lines:
            prefix = "\u200b\n" if desc_parts else ""
            desc_parts.append(prefix + "\n".join(meta_lines))

        if desc_parts:
            e["description"] = "\n".join(desc_parts)[:2000]

        short_flag = {"en": "🇬🇧 EN", "vi": "🇻🇳 VI"}
        for lg, (t, pv) in i.get("tr", {}).items():
            if t:
                fields.append({"name": short_flag.get(lg, FLAG[lg]), "value": f"**{t}**"[:1024], "inline": True})

        if i.get("thumb") and not attach:
            e["image"] = {"url": i["thumb"]}

    else:
        if i.get("preview"):
            e["description"] = i["preview"][:1000]
        for lg, (t, pv) in i.get("tr", {}).items():
            val = "\n".join(x for x in (f"**{t}**" if t else None, pv) if x)
            fields.append({"name": FLAG[lg], "value": val[:1024], "inline": pv is None})
        if i["thumb"]:
            e["image" if i["source"] in BIG_IMAGE else "thumbnail"] = {"url": i["thumb"]}

    fields += [{"name": n[:256], "value": v[:1024], "inline": False} for n, v in i.get("fields", [])]

    size = len(e["title"]) + len(e.get("description", "")) + 100
    kept = []
    for f in fields[:25]:
        size += len(f["name"]) + len(f["value"])
        if size > 5500:
            break
        kept.append(f)
    if kept:
        e["fields"] = kept

    photo_count = len(i.get("images") or [])
    footer_bits = ["SakuBot"]
    if i["source"] == "blog" and photo_count:
        footer_bits.append(f"{photo_count} photo{'s' if photo_count != 1 else ''}")
    if i.get("tr"):
        footer_bits.append("auto-translated")

    e["footer"] = {"text": " · ".join(footer_bits)}
    e["timestamp"] = i.get("ts") or dt.datetime.now(dt.timezone.utc).isoformat()
    return e


PH = CFG.get("photos", {})


def send_photos(i):
    url = os.environ.get("WEBHOOK_PHOTOS")
    imgs = i.get("images") or []
    if not (PH.get("enabled") and url and imgs):
        return 0
    imgs = imgs[:int(PH.get("max_photos", 8))]
    per = max(1, min(4, int(PH.get("per_message", 4))))
    for n in range(0, len(imgs), per):
        embeds = []
        for k, src in enumerate(imgs[n:n + per]):
            e = {"url": i["url"], "color": 0xF19DB5, "image": {"url": src}}
            if n == 0 and k == 0:
                title_lbl = i.get("title_raw") or "無題 (Untitled)"
                e["title"] = f"📷 {title_lbl}"[:256]
                e["author"] = {"name": display_name(i["author"], romaji=i.get("romaji")) if i.get("author") else "Member blog"}
                if i.get("icon"):
                    e["author"]["icon_url"] = i["icon"]
                e["footer"] = {"text": f"SakuBot · {len(imgs)} photo(s)"}
                e["timestamp"] = i.get("ts") or dt.datetime.now(dt.timezone.utc).isoformat()
            embeds.append(e)
        send(url, None, embeds=embeds)
        time.sleep(1)
    return len(imgs)


def post_status(report, state):
    url = os.environ.get("WEBHOOK_STATUS")
    if not url:
        return
    fields, bad = [], False
    for src, r in report["src"].items():
        if r.get("ok"):
            val = f"{r['items']} items · {r['new']} new" + (f" · {r['posted']} sent" if r["new"] else "")
            if r.get("seeded"):
                val = f"seeded {r['items']} items"
        else:
            bad = True
            val = f"failed ×{r['fails']}: {r['err']}"
        fields.append({"name": ("✅ " if r.get("ok") else "⚠️ ") + src, "value": val[:200], "inline": True})
    if PH.get("enabled") and os.environ.get("WEBHOOK_PHOTOS"):
        fields.append({"name": "📷 Photos", "value": f"{report.get('photos', 0)} sent", "inline": True})
    if TR.get("enabled"):
        fields.append({
            "name": "🌐 Translation",
            "value": f"{_tr['ok']} ok · {_tr['fail']} failed" if _tr["calls"] else "idle",
            "inline": True,
        })
    embed = {
        "title": "SakuBot status",
        "color": 0xE67E22 if bad else 0x2ECC71,
        "fields": fields[:25],
        "description": f"Last run <t:{int(time.time())}:R> · took {time.time() - report['t0']:.0f}s",
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    mid = state.get("status_msg")
    if mid:
        r = S.patch(f"{url}/messages/{mid}", json={"embeds": [embed]}, timeout=TIMEOUT)
        if r.ok:
            return
    r = S.post(
        _with_query(url, "wait=true"),
        json={"username": "SakuBot", "embeds": [embed]},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    state["status_msg"] = r.json()["id"]


def pings_for(i):
    p = []
    if CFG.get("ping_role_id"):
        p.append(f"<@&{CFG['ping_role_id']}>")
    if i["source"] == "blog" and i.get("author"):
        for member, users in CFG.get("member_pings", {}).items():
            if norm(resolve(member)) == norm(i["author"]):
                p += [f"<@{u}>" for u in users]
    return " ".join(dict.fromkeys(p))


def main():
    if not os.environ.get("DISCORD_WEBHOOK_URL"):
        sys.exit("DISCORD_WEBHOOK_URL is not set")
    state = json.loads(STATE_FILE.read_text("utf-8")) if STATE_FILE.exists() else {}
    seen, fails = state.setdefault("seen", {}), state.setdefault("fails", {})
    limit = int(CFG.get("max_posts_per_run", 5))
    report = {"t0": time.time(), "src": {}}

    for src, enabled in CFG["sources"].items():
        if not enabled or not webhook_for(src):
            continue
        try:
            items = fetch(src, state)
        except Exception as ex:
            fails[src] = fails.get(src, 0) + 1
            report["src"][src] = {"ok": False, "err": str(ex)[:100], "fails": fails[src]}
            print(f"[{src}] FAILED ({fails[src]}): {ex}")
            if fails[src] == WARN_AFTER and src not in CFG.get("quiet_sources", []):
                try:
                    send(
                        os.environ["DISCORD_WEBHOOK_URL"],
                        f"⚠️ **{src}** has failed {WARN_AFTER} runs in a row: {str(ex)[:150]}",
                    )
                except Exception:
                    pass
            continue
        fails[src] = 0
        known = seen.get(src)
        if known is None:
            seen[src] = [i["id"] for i in items][:KEEP]
            report["src"][src] = {"ok": True, "items": len(items), "new": 0, "posted": 0, "seeded": True}
            print(f"[{src}] seeded {len(items)} items")
            continue
        known_set = set(known)
        new = [i for i in items if i["id"] not in known_set]
        added = []
        posted = 0
        for i in reversed(new[:limit]):
            if time.time() - report["t0"] > RUN_BUDGET:
                print(f"[{src}] time budget reached, remaining posts wait for the next run")
                break
            try:
                enrich(i, state)
                add_translations(i)
                if src == "blog":
                    groups = prepare_photos(i)
                    send_blog_post(webhook_for(src), pings_for(i), i, groups)
                    record_last_blog(i, state)
                else:
                    send_post(webhook_for(src), pings_for(i), build_embed(i), [])
                added.append(i["id"])
                posted += 1
                time.sleep(1)
                if src == "blog":
                    try:
                        report["photos"] = report.get("photos", 0) + send_photos(i)
                    except Exception as ex:
                        print(f"[photos] failed: {ex}")
            except Exception as ex:
                print(f"[{src}] post failed, will retry next run: {ex}")
        seen[src] = (known + added)[-KEEP:]
        report["src"][src] = {"ok": True, "items": len(items), "new": len(new), "posted": posted}
        print(f"[{src}] {len(new)} new")

    maybe_digest(state)
    try:
        post_status(report, state)
    except Exception as ex:
        print(f"[status] failed: {ex}")
    state["heartbeat"] = now().strftime("%Y-%m")
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), "utf-8")


if __name__ == "__main__":
    main()
