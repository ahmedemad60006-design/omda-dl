"""عمدة — سيرفر تنزيل الملفات من اللينكات.

POST /api/resolve  {url} -> {ok, platform, title, items:[{type,name,ext,size,preview,download,direct}]}
GET  /api/file?t=<token>&dl=1  -> streams the file (signed, expires)
GET  /health
"""
import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

SECRET = (os.environ.get("APP_SECRET") or base64.urlsafe_b64encode(os.urandom(32)).decode()).encode()
TTL = 60 * 30  # روابط الملفات صالحة نص ساعة

UA_CRAWL = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
UA_DESK = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
UA_API = "omda-dl/1.0 (+https://omda-dl.vercel.app)"  # vxtwitter بيرفض UA بتاع متصفح

ALLOWED_SUFFIXES = (
    "cdninstagram.com", "fbcdn.net", "tiktokcdn.com", "tiktokcdn-us.com", "tiktok.com",
    "twimg.com", "video.twimg.com", "snapchat.com", "sc-cdn.net", "snap.com",
    "googlevideo.com", "ytimg.com", "sndcdn.com", "cdninstagram.net", "tiktokv.com",
)

MSG_GENERIC = "حصلت مشكلة وأنا بجيب الملف من اللينك ده. جرب تاني أو جرب لينك تاني."
MSG_NO_FILE = "مفيش ملف أقدر أنزّله من اللينك ده."

app = FastAPI(title="omda-downloader")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class UserError(Exception):
    """رسالة عربية بتوصل للمستخدم زي ما هي."""


class YtdlpError(Exception):
    """فشل yt-dlp — الرسالة إنجليزية للوج بس."""


# ---------------------------------------------------------------- helpers
def sign(payload: dict) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
    mac = hmac.new(SECRET, raw.encode(), hashlib.sha256).hexdigest()[:32]
    return raw + "." + mac


def unsign(token: str):
    try:
        raw, mac = token.rsplit(".", 1)
    except ValueError:
        return None
    if not hmac.compare_digest(hmac.new(SECRET, raw.encode(), hashlib.sha256).hexdigest()[:32], mac):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(raw.encode()).decode())
    except Exception:
        return None
    if payload.get("exp", 0) < time.time():
        return None
    return payload


def host_ok(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(host == s or host.endswith("." + s) or host.endswith(s) for s in ALLOWED_SUFFIXES)


def http_get(url: str, ua: str = UA_CRAWL, timeout: int = 25, headers: dict | None = None) -> str:
    h = {"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        charset = r.headers.get_content_charset() or "utf-8"
        return data.decode(charset, "ignore")


def ytdlp_json(url: str, timeout: int = 75) -> dict:
    cmd = ["yt-dlp", "-J", "--no-warnings", "--no-playlist", "--socket-timeout", "15",
           "--retries", "2", url]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    out = (p.stdout or "").strip()
    if out in ("", "null", "None"):
        err = (p.stderr or "")
        lines = [l.strip() for l in err.splitlines() if l.strip().startswith("ERROR")]
        raise YtdlpError(lines[-1] if lines else "yt-dlp returned nothing")
    try:
        data = json.loads(out)
    except Exception:
        raise YtdlpError("yt-dlp output is not json")
    if not isinstance(data, dict):
        raise YtdlpError("yt-dlp output is not an object")
    return data


def pick_video(info):
    """أعلى جودة mp4 مباشرة (مش HLS)، من غير أي سقف على الجودة."""
    if not isinstance(info, dict):
        return None
    best, best_score = None, -1
    for f in (info.get("formats") or []):
        if not isinstance(f, dict):
            continue
        u = f.get("url") or ""
        if not isinstance(u, str) or not u.startswith("http"):
            continue
        if str(f.get("protocol") or "https").startswith("m3u8"):
            continue
        if f.get("ext") not in ("mp4", "m4v", "webm"):
            continue
        if f.get("vcodec") == "none":
            continue
        h = f.get("height") or 0
        if not h and f.get("vcodec") in (None, ""):
            continue
        score = h + (60 if f.get("acodec") not in (None, "none") else 0) + (10 if f.get("ext") == "mp4" else 0)
        if score > best_score:
            best_score, best = score, f
    if best:
        return {"url": best["url"], "ext": best.get("ext") or "mp4",
                "size": best.get("filesize") or best.get("filesize_approx")}
    u = info.get("url")
    if isinstance(u, str) and u.startswith("http"):
        return {"url": u, "ext": info.get("ext") or "mp4", "size": info.get("filesize")}
    return None


def pick_image(info):
    """أكبر صورة من بيانات yt-dlp (لو اللينك صور بس)."""
    if not isinstance(info, dict):
        return None
    best, best_area = None, -1
    for t in (info.get("thumbnails") or []):
        if not isinstance(t, dict):
            continue
        u = t.get("url")
        if not isinstance(u, str) or not u.startswith("http"):
            continue
        area = (t.get("width") or 0) * (t.get("height") or 0)
        if area >= best_area:
            best_area, best = area, u
    return best


def slug(text: str, fallback: str = "file") -> str:
    text = re.sub(r"[^\w\u0600-\u06FF\- ]+", "", str(text or "")).strip()
    text = re.sub(r"\s+", "-", text)
    return (text[:40] or fallback).strip("-")


def item(url: str, kind: str, name: str, ext: str, size=None, thumb=None):
    payload = {"u": url, "n": f"{name}.{ext}" if not name.endswith("." + ext) else name}
    token = sign({**payload, "exp": int(time.time()) + TTL})
    base = "/api/file?t=" + urllib.parse.quote(token)
    return {
        "type": kind,
        "direct": url,
        "name": payload["n"],
        "ext": ext,
        "size": size,
        "preview": base + "&dl=0",
        "download": base + "&dl=1",
        "thumb": thumb,
    }


# ---------------------------------------------------------------- instagram
IG_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def ig_media_id(code: str) -> int:
    n = 0
    for ch in code:
        n = n * 64 + IG_ALPHABET.index(ch)
    return n


def ig_items_from_context(html, code, kind):
    m = re.search(r'"contextJSON":"((?:[^"\\]|\\.)*)"', html)
    if not m:
        return None
    try:
        data = json.loads(json.loads('"' + m.group(1) + '"'))
    except Exception:
        return None
    sm = (data.get("gql_data") or {}).get("shortcode_media")
    if not isinstance(sm, dict):
        return None
    author = (sm.get("owner") or {}).get("username") or ""
    cap = ""
    try:
        cap = sm["edge_media_to_caption"]["edges"][0]["node"]["text"]
    except Exception:
        pass
    base = slug(author) + "-" + code
    out = []

    def add(node, idx=None):
        if not isinstance(node, dict):
            return
        nm = f"{base}-{idx}" if idx else base
        if node.get("is_video") and node.get("video_url"):
            out.append(item(node["video_url"], "video", nm, "mp4", thumb=node.get("display_url")))
        elif node.get("display_url"):
            out.append(item(node["display_url"], "image", nm, "jpg"))

    side = sm.get("edge_sidecar_to_children")
    if isinstance(side, dict) and side.get("edges"):
        for i, e in enumerate(side["edges"], 1):
            if isinstance(e, dict):
                add(e.get("node"), i)
    else:
        add(sm)
    if not out:
        return None
    return {"platform": "instagram", "title": (cap[:120] or f"@{author}"), "author": author, "items": out}


IG_RE = re.compile(r"instagram\.com/(?:[^/]+/)?(p|reel|reels|tv)/([A-Za-z0-9_-]+)")


def ig_extract(code: str, kind: str):
    """embed مباشر → embed عبر r.jina.ai (بيتخطى حجب الـIP) → media?size=l → yt-dlp."""
    page = "p" if kind in ("p", "tv") else "reel"
    notes = []

    # 1) embed مباشر
    try:
        html = http_get(f"https://www.instagram.com/{page}/{code}/embed/captioned/")
        res = ig_items_from_context(html, code, page)
        if res:
            return res
        notes.append("embed empty")
    except Exception as e:
        notes.append(f"embed {e}")

    # 2) embed عبر r.jina.ai — بيقرا الصفحة من IP تاني فبيتخطى الحجب
    try:
        html = http_get(f"https://r.jina.ai/https://www.instagram.com/{page}/{code}/embed/captioned/",
                        ua=UA_DESK, headers={"x-return-format": "html"}, timeout=45)
        res = ig_items_from_context(html, code, page)
        if res:
            return res
        notes.append("jina empty")
    except Exception as e:
        notes.append(f"jina {e}")

    # 3) أكبر نسخة من صورة البوست
    try:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code_, msg, headers, newurl):
                return None

        op = urllib.request.build_opener(NoRedirect)
        rq = urllib.request.Request(f"https://www.instagram.com/{page}/{code}/media/?size=l",
                                    headers={"User-Agent": UA_DESK})
        loc = None
        try:
            op.open(rq, timeout=20)
        except urllib.error.HTTPError as he:
            loc = he.headers.get("Location")
        if loc and ("cdninstagram" in loc or "fbcdn" in loc):
            return {"platform": "instagram", "title": "صورة إنستجرام",
                    "items": [item(loc, "image", "instagram-" + code, "jpg")]}
        notes.append("media no redirect")
    except Exception as e:
        notes.append(f"media {e}")

    # 4) yt-dlp
    try:
        info = ytdlp_json(f"https://www.instagram.com/{page}/{code}/")
        v = pick_video(info)
        if v:
            name = slug(info.get("uploader_id") or info.get("uploader") or "instagram") + "-" + code
            return {"platform": "instagram", "title": (info.get("title") or "ريل إنستجرام")[:120],
                    "items": [item(v["url"], "video", name, v["ext"], v.get("size"))]}
        img = pick_image(info)
        if img:
            name = slug(info.get("uploader_id") or "instagram") + "-" + code
            return {"platform": "instagram", "title": (info.get("title") or "صورة إنستجرام")[:120],
                    "items": [item(img, "image", name, "jpg")]}
        notes.append("yt-dlp no media")
    except Exception as e:
        notes.append(f"yt-dlp {e}")

    print("IG fail", code, " | ".join(notes))
    raise UserError("مش قادر أجيب الملف ده من إنستجرام. اتأكد إن البوست عام (Public) وجرب تاني.")


# ---------------------------------------------------------------- facebook
def fb_video_id(url: str):
    m = re.search(r"/videos/(\d+)", url) or re.search(r"[?&]v=(\d+)", url) or re.search(r"/reel/(\d+)", url)
    return m.group(1) if m else None


def fb_extract(url: str):
    target = url
    if "fb.watch" in url or "/share/" in url:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA_DESK})
            target = urllib.request.urlopen(req, timeout=20).geturl()
        except Exception:
            target = url
    vid = fb_video_id(target)
    notes = []
    if vid:
        try:
            plug = ("https://www.facebook.com/plugins/video.php?show_text=false&href="
                    + urllib.parse.quote(f"https://www.facebook.com/facebook/videos/{vid}/", safe=""))
            html = http_get(plug)
            hd = re.search(r'"hd_src":"(.*?)"', html)
            sd = re.search(r'"sd_src":"(.*?)"', html)
            src = hd or sd
            if src:
                link = json.loads('"' + src.group(1) + '"')
                t = re.search(r'"title":"(.*?)"', html)
                title = json.loads('"' + t.group(1) + '"') if t else "فيديو فيسبوك"
                return {"platform": "facebook", "title": title[:120],
                        "items": [item(link, "video", f"facebook-{vid}", "mp4")]}
            notes.append("embed no src")
        except Exception as e:
            notes.append(f"embed {e}")
    try:
        info = ytdlp_json(target)
        v = pick_video(info)
        if v:
            vid2 = info.get("id") or vid or str(int(time.time()))
            return {"platform": "facebook", "title": (info.get("title") or "فيديو فيسبوك")[:120],
                    "items": [item(v["url"], "video", f"facebook-{vid2}", v["ext"], v.get("size"))]}
        img = pick_image(info)
        if img:
            return {"platform": "facebook", "title": "صورة فيسبوك",
                    "items": [item(img, "image", f"facebook-{vid or 'photo'}", "jpg")]}
        notes.append("yt-dlp no media")
    except Exception as e:
        notes.append(f"yt-dlp {e}")
    # آخر حل: قراءة البوست عبر r.jina.ai وسحب صور الـCDN
    try:
        body = http_get("https://r.jina.ai/" + url, ua=UA_DESK, headers={"x-return-format": "html"}, timeout=45)
        urls = re.findall(r"https://scontent[^\s\"')]+?\.(?:jpg|jpeg|png)", body)
        seen, picks = set(), []
        for u in urls:
            u = u.replace("\\u0026", "&").replace("&amp;", "&")
            base = u.split("?")[0]
            if base in seen:
                continue
            seen.add(base)
            picks.append(u)
        if picks:
            return {"platform": "facebook", "title": "صور فيسبوك",
                    "items": [item(u, "image", f"facebook-{i}", "jpg") for i, u in enumerate(picks[:10], 1)]}
        notes.append("jina no images")
    except Exception as e:
        notes.append(f"jina {e}")
    print("FB fail", url, " | ".join(notes))
    raise UserError("مش قادر أجيب الملف من فيسبوك. اتأكد إن البوست عام (Public) وجرب تاني.")


# ---------------------------------------------------------------- x / twitter
def _fx_tweet_media(tw, author_fallback="x"):
    """ميديا تغريدة واحدة من شكل fxtwitter. بيرجّع (items, has_quote, quote_has_media)."""
    items = []
    if not isinstance(tw, dict):
        return items, None, False
    tid = tw.get("id") or "x"
    author = ((tw.get("author") or {}).get("screen_name")) or author_fallback
    media = tw.get("media") or {}
    for i, ph in enumerate(media.get("photos") or [], 1):
        u = ph.get("url") if isinstance(ph, dict) else None
        if u:
            items.append(item(u, "image", f"x-{author}-{tid}-{i}", "jpg"))
    for i, vd in enumerate(media.get("videos") or [], 1):
        if not isinstance(vd, dict):
            continue
        variants = [v for v in (vd.get("variants") or []) if isinstance(v, dict) and v.get("url")]
        best = max(variants, key=lambda v: v.get("bitrate") or 0) if variants else None
        u = (best or {}).get("url") or vd.get("url")
        if u:
            items.append(item(u, "video", f"x-{author}-{tid}-v{i}", "mp4"))
    for i, gf in enumerate(media.get("gifs") or [], 1):
        if not isinstance(gf, dict):
            continue
        u = gf.get("url")
        if u:
            items.append(item(u, "video", f"x-{author}-{tid}-g{i}", "mp4"))
    quote = tw.get("quote")
    quote_has = False
    if isinstance(quote, dict):
        q_items, _, _ = _fx_tweet_media(quote, author)
        quote_has = bool(q_items)
        items.extend(q_items)
    return items, quote, quote_has


def x_media_fx(url: str):
    """بيجرب fxtwitter ثم vxtwitter ثم syndication. بيرجّع (result, statuses)."""
    m = re.search(r"/status/(\d+)", url)
    if not m:
        return None, ["error"]
    tid = m.group(1)
    statuses = []

    def from_fx():
        try:
            raw = http_get(f"https://api.fxtwitter.com/i/status/{tid}", ua=UA_DESK,
                           headers={"Accept": "application/json"}, timeout=25)
        except urllib.error.HTTPError as he:
            return "deleted" if he.code == 404 else ("protected" if he.code in (401, 403) else "error"), None
        except Exception:
            return "error", None
        try:
            d = json.loads(raw)
        except Exception:
            return "error", None
        code = d.get("code")
        if code == 404:
            return "deleted", None
        if code in (401, 403):
            return "protected", None
        tw = d.get("tweet")
        if not isinstance(tw, dict):
            return "error", None
        items, quote, quote_has = _fx_tweet_media(tw)
        if items:
            text = (tw.get("text") or "")[:120]
            return "media", {"platform": "x", "title": text or "تويتر", "items": items}
        if isinstance(quote, dict) and not quote_has:
            return "quote_no_media", None
        return "no_media", None

    def from_vx():
        try:
            raw = http_get(f"https://api.vxtwitter.com/i/status/{tid}", ua=UA_API,
                           headers={"Accept": "application/json"}, timeout=25)
        except urllib.error.HTTPError as he:
            return "deleted" if he.code == 404 else ("protected" if he.code in (401, 403) else "error"), None
        except Exception:
            return "error", None
        try:
            d = json.loads(raw)
        except Exception:
            low = raw[:800].lower()
            if "failed to scan your link" in low or "deleted tweet" in low:
                return "deleted", None
            if "private/suspended" in low:
                return "protected", None
            return "error", None
        if not isinstance(d, dict):
            return "error", None
        author = d.get("user_screen_name") or "x"
        items = []
        for i, ext in enumerate(d.get("media_extended") or [], 1):
            if not isinstance(ext, dict):
                continue
            u = ext.get("url")
            if not u:
                continue
            kind = "video" if ext.get("type") in ("video", "gif") else "image"
            items.append(item(u, kind, f"x-{author}-{tid}-{i}", "mp4" if kind == "video" else "jpg"))
        if not items:
            for i, u in enumerate(d.get("mediaURLs") or [], 1):
                if isinstance(u, str) and u.startswith("http"):
                    items.append(item(u, "image", f"x-{author}-{tid}-{i}", "jpg"))
        if items:
            return "media", {"platform": "x", "title": (d.get("text") or "تويتر")[:120], "items": items}
        return "no_media", None

    def from_synd():
        try:
            raw = http_get(f"https://cdn.syndication.twimg.com/tweet-result?id={tid}&lang=en&token=a",
                           ua=UA_DESK, headers={"Referer": "https://x.com/"}, timeout=12)
            d = json.loads(raw)
        except Exception:
            return "error", None
        if not isinstance(d, dict):
            return "error", None
        items = []
        for i, ph in enumerate(d.get("photos") or [], 1):
            if isinstance(ph, dict) and ph.get("url"):
                items.append(item(ph["url"], "image", f"x-{tid}-{i}", "jpg"))
        mv = d.get("video") if isinstance(d.get("video"), dict) else None
        if mv and mv.get("variants"):
            vs = [v for v in mv["variants"] if isinstance(v, dict) and v.get("src")]
            best = max(vs, key=lambda v: v.get("bitrate") or 0) if vs else None
            if best:
                items.append(item(best["src"], "video", f"x-{tid}-v", "mp4"))
        if items:
            return "media", {"platform": "x", "title": (d.get("text") or "تويتر")[:120], "items": items}
        return "no_media", None

    for fn in (from_fx, from_vx, from_synd):
        st, res = fn()
        statuses.append(st)
        if st == "media" and res:
            return res, statuses
        if st == "quote_no_media":
            statuses.append("quote_no_media")
    return None, statuses


def x_extract(url: str):
    res, statuses = x_media_fx(url)
    if res:
        return res

    if "no_media" in statuses:
        raise UserError("مفيش ميديا في التغريدة دي (لا صور ولا فيديو).")
    if "quote_no_media" in statuses:
        raise UserError("مفيش ميديا في التغريدة دي ولا في التغريدة اللي بتقتبسها.")
    if "protected" in statuses:
        raise UserError("الحساب ده محمي (Protected) — مش مسموح أنزّل منه.")
    if "deleted" in statuses:
        raise UserError("التغريدة مش موجودة أو اتحذفت.")

    # احتياطي أخير: yt-dlp
    try:
        info = ytdlp_json(url)
    except YtdlpError as e:
        low = str(e).lower()
        print("X ytdlp fail", url, e)
        if "not found" in low or "404" in low:
            raise UserError("التغريدة مش موجودة أو اتحذفت.")
        if "protected" in low or "private" in low or "login" in low or "authorization" in low or "nsfw" in low:
            raise UserError("الحساب ده محمي أو محتاج تسجيل دخول، مش هقدر أجيبه.")
        raise UserError("مفيش ميديا في التغريدة دي (لا صور ولا فيديو).")
    except subprocess.TimeoutExpired:
        raise UserError("X اتأخر في الرد. جرب تاني.")

    items = []
    entries = info.get("entries") or []
    if isinstance(entries, list) and entries:
        for i, e in enumerate(entries, 1):
            if not isinstance(e, dict):
                continue
            v = pick_video(e)
            if v:
                nm = slug(e.get("uploader_id") or "x") + "-" + str(e.get("id") or i)
                items.append(item(v["url"], "video", nm, v["ext"], v.get("size")))
    else:
        v = pick_video(info)
        if v:
            nm = slug(info.get("uploader_id") or info.get("uploader") or "x") + "-" + str(info.get("id") or "x")
            items.append(item(v["url"], "video", nm, v["ext"], v.get("size")))
    if not items:
        raise UserError("مفيش ميديا في التغريدة دي (لا صور ولا فيديو).")
    return {"platform": "x", "title": (info.get("title") or "فيديو من X")[:120], "items": items}


# ---------------------------------------------------------------- tiktok
def tt_extract(url: str):
    notes = []
    try:
        api = "https://www.tikwm.com/api/?hd=1&url=" + urllib.parse.quote(url, safe="")
        d = json.loads(http_get(api, ua=UA_DESK, timeout=25))
        data = d.get("data") if isinstance(d, dict) else None
        if isinstance(data, dict):
            link = data.get("hdplay") or data.get("play")
            if link:
                vid = data.get("id") or "tt"
                return {"platform": "tiktok", "title": (data.get("title") or "فيديو تيك توك")[:120],
                        "items": [item(link, "video", f"tiktok-{vid}", "mp4",
                                       size=data.get("hd_size") or data.get("size"),
                                       thumb=data.get("cover"))]}
        notes.append("tikwm empty")
    except Exception as e:
        notes.append(f"tikwm {e}")
    try:
        info = ytdlp_json(url)
        v = pick_video(info)
        if v:
            return {"platform": "tiktok", "title": (info.get("title") or "فيديو تيك توك")[:120],
                    "items": [item(v["url"], "video", f"tiktok-{info.get('id', 'tt')}", v["ext"], v.get("size"))]}
        notes.append("yt-dlp no media")
    except Exception as e:
        notes.append(f"yt-dlp {e}")
    print("TT fail", url, " | ".join(notes))
    raise UserError("تيك توك مش مضمون ومجابش الملف دلوقتي. جرب تاني بعد شوية.")


# ---------------------------------------------------------------- snapchat
def snap_extract(url: str):
    try:
        info = ytdlp_json(url)
        v = pick_video(info)
        if v:
            return {"platform": "snapchat", "title": (info.get("title") or "فيديو سناب")[:120],
                    "items": [item(v["url"], "video", f"snap-{info.get('id', 'snap')}", v["ext"], v.get("size"))]}
    except Exception as e:
        print("SNAP fail", url, e)
    raise UserError("سناب شات مش مدعوم من السيرفر (Spotlight بس وبيرفض الطلبات).")


# ---------------------------------------------------------------- generic
def generic_extract(url: str):
    try:
        info = ytdlp_json(url)
    except YtdlpError as e:
        print("GEN fail", url, e)
        raise UserError("مش عارف أطلع ملف من اللينك ده.")
    v = pick_video(info)
    if v:
        return {"platform": "generic", "title": (info.get("title") or "ملف")[:120],
                "items": [item(v["url"], "video", slug(info.get("title") or "file"), v["ext"], v.get("size"))]}
    img = pick_image(info)
    if img:
        return {"platform": "generic", "title": (info.get("title") or "صورة")[:120],
                "items": [item(img, "image", slug(info.get("title") or "image"), "jpg")]}
    raise UserError("مش عارف أطلع ملف من اللينك ده.")


# ---------------------------------------------------------------- routes
@app.get("/health")
def health():
    return {"ok": True, "service": "omda-downloader"}


@app.post("/api/resolve")
async def resolve(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "ابعت اللينك في json."}, status_code=400)
    url = (str(body.get("url") or "")).strip() if isinstance(body, dict) else ""
    if not url:
        return JSONResponse({"ok": False, "error": "مفيش لينك."}, status_code=400)
    if not url.startswith("http"):
        url = "https://" + url
    low = url.lower()
    if "youtube.com" in low or "youtu.be" in low:
        return JSONResponse({"ok": False, "unsupported": True,
                             "error": "يوتيوب مش مدعوم هنا (سيرفرات يوتيوب بترفض التنزيل من السيرفر)."},
                            status_code=200)
    try:
        if "instagram.com" in low:
            m = IG_RE.search(url)
            if not m:
                raise UserError("لينك إنستجرام مش مفهوم. انسخ اللينك من زرار المشاركة.")
            res = ig_extract(m.group(2), m.group(1))
        elif "facebook.com" in low or "fb.watch" in low or "fb.me" in low:
            res = fb_extract(url)
        elif "twitter.com" in low or "x.com" in low:
            res = x_extract(url)
        elif "tiktok.com" in low:
            res = tt_extract(url)
        elif "snapchat.com" in low:
            res = snap_extract(url)
        else:
            res = generic_extract(url)
        if not res.get("items"):
            raise UserError(MSG_NO_FILE)
        res["ok"] = True
        return res
    except UserError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=200)
    except subprocess.TimeoutExpired:
        return JSONResponse({"ok": False, "error": "الموقع اتأخر في الرد. جرب تاني."}, status_code=200)
    except Exception as e:
        print("UNEXPECTED", url, repr(e))
        return JSONResponse({"ok": False, "error": MSG_GENERIC}, status_code=200)




# ---------------------------------------------------------------- debug (مؤقت)
@app.post("/api/debug")
async def debug(request: Request):
    body = await request.json()
    url = (body.get("url") or "").strip()
    out = []

    def rec(name, fn):
        try:
            out.append({"name": name, **fn()})
        except Exception as e:
            out.append({"name": name, "err": f"{type(e).__name__}: {str(e)[:120]}"})

    def probe(u, ua, extra=None):
        h = {"User-Agent": ua}
        if extra:
            h.update(extra)
        try:
            r = urllib.request.urlopen(urllib.request.Request(u, headers=h), timeout=20)
            body = r.read(400000).decode("utf-8", "ignore")
            return r.status, body
        except urllib.error.HTTPError as e:
            return e.code, e.read(2000).decode("utf-8", "ignore")

    low = url.lower()
    if "instagram.com" in low:
        m = IG_RE.search(url)
        code = m.group(2) if m else ""
        kind = ("p" if m and m.group(1) in ("p", "tv") else "reel") if m else "p"

        def s_embed_bot():
            st, b = probe(f"https://www.instagram.com/{kind}/{code}/embed/captioned/", UA_CRAWL)
            return {"status": st, "len": len(b), "ctx": '"contextJSON"' in b, "login": "login" in b[:5000].lower()}

        def s_embed_desk():
            st, b = probe(f"https://www.instagram.com/{kind}/{code}/embed/captioned/?cr=1&v=14", UA_DESK)
            return {"status": st, "len": len(b), "ctx": '"contextJSON"' in b, "og": b.count('property="og:image"')}

        def s_a1():
            st, b = probe(f"https://www.instagram.com/{kind}/{code}/?__a=1&__d=dis", UA_DESK, {"Accept": "application/json"})
            return {"status": st, "len": len(b), "json": b.strip().startswith("{"), "head": b[:80]}

        def s_graphql():
            variables = urllib.parse.quote(json.dumps({"shortcode": code}))
            u = f"https://www.instagram.com/graphql/query/?doc_id=8845758582119845&variables={variables}"
            st, b = probe(u, UA_DESK, {"Accept": "*/*", "X-IG-App-ID": "936619743392459"})
            return {"status": st, "len": len(b), "json": b.strip().startswith("{"), "head": b[:100]}

        def s_oembed():
            st, b = probe("https://api.instagram.com/oembed/?url=https://www.instagram.com/%s/%s/" % (kind, code), UA_DESK)
            return {"status": st, "len": len(b), "json": b.strip().startswith("{"), "head": b[:100]}

        def s_api():
            med = ig_media_id(code) if code else 0
            st, b = probe(f"https://i.instagram.com/api/v1/media/{med}/info/",
                          "Instagram 219.0.0.12.117 Android (33/13; 420dpi; 1080x2400; samsung; SM-G991B; o1s; exynos2100; en_US; 346145796)",
                          {"X-IG-App-ID": "936619743392459"})
            return {"status": st, "len": len(b), "items": b.count('"pk"'), "head": b[:100]}

        def s_media():
            try:
                class NR(urllib.request.HTTPRedirectHandler):
                    def redirect_request(self, req, fp, code_, msg, headers, newurl):
                        return None
                op = urllib.request.build_opener(NR)
                op.open(urllib.request.Request(f"https://www.instagram.com/{kind}/{code}/media/?size=l",
                                               headers={"User-Agent": UA_DESK}), timeout=20)
                return {"loc": None}
            except urllib.error.HTTPError as he:
                return {"loc": (he.headers.get("Location") or "")[:120]}

        def s_ddi():
            for host in ("ddinstagram.com", "kkinstagram.com"):
                st, b = probe(f"https://www.{host}/{kind}/{code}/", UA_DESK)
                if st == 200 and len(b) > 1000:
                    return {"host": host, "status": st, "len": len(b),
                            "ogimg": b.count('property="og:image"'), "ogvid": b.count('property="og:video"'),
                            "head": b[:120]}
            return {"host": None}

        def s_jina():
            st, b = probe(f"https://r.jina.ai/https://www.instagram.com/{kind}/{code}/embed/captioned/",
                          UA_DESK, {"x-return-format": "html"})
            return {"status": st, "len": len(b), "ctx": "contextJSON" in b, "head": b[:120]}

        rec("ig_ddinstagram", s_ddi)
        rec("ig_jina", s_jina)
        rec("ig_embed_googlebot", s_embed_bot)
        rec("ig_embed_desktop", s_embed_desk)
        rec("ig_a1", s_a1)
        rec("ig_graphql", s_graphql)
        rec("ig_oembed", s_oembed)
        rec("ig_api", s_api)
        rec("ig_media", s_media)

    elif "x.com" in low or "twitter.com" in low:
        tid = re.search(r"/status/(\d+)", url)
        tid = tid.group(1) if tid else ""

        def s_synd():
            st, b = probe(f"https://cdn.syndication.twimg.com/tweet-result?id={tid}&lang=en&token=a", UA_DESK, {"Referer": "https://x.com/"})
            return {"status": st, "len": len(b), "json": b.strip().startswith("{"), "head": b[:100]}

        def s_page_bot():
            st, b = probe(f"https://x.com/i/status/{tid}", UA_CRAWL)
            return {"status": st, "len": len(b), "ogimg": b.count('property="og:image"'), "ogvid": b.count('property="og:video"')}

        def s_page_desk():
            st, b = probe(f"https://x.com/i/status/{tid}", UA_DESK)
            return {"status": st, "len": len(b), "ogimg": b.count('property="og:image"'), "ogvid": b.count('property="og:video"')}

        def s_ytdlp():
            info = ytdlp_json(url)
            return {"video": bool(pick_video(info)), "thumbs": len(info.get("thumbnails") or []),
                    "ext": info.get("ext")}

        def s_fx():
            st, b = probe(f"https://api.fxtwitter.com/i/status/{tid}", UA_DESK, {"Accept": "application/json"})
            ok = b.strip().startswith("{")
            media = {}
            if ok:
                try:
                    d = json.loads(b)
                    m = ((d.get("tweet") or {}).get("media") or {})
                    media = {"photos": len(m.get("photos") or []), "videos": len(m.get("videos") or []),
                             "all": len(m.get("all") or [])}
                except Exception:
                    media = {"parse": "fail"}
            return {"status": st, "len": len(b), "json": ok, "media": media, "head": b[:100]}

        rec("x_fxtwitter", s_fx)
        rec("x_syndication", s_synd)
        rec("x_page_googlebot", s_page_bot)
        rec("x_page_desktop", s_page_desk)
        rec("x_ytdlp", s_ytdlp)

    elif "facebook.com" in low or "fb.watch" in low:
        def s_post_plugin():
            st, b = probe("https://www.facebook.com/plugins/post.php?show_text=false&href=" + urllib.parse.quote(url, safe=""), UA_CRAWL)
            return {"status": st, "len": len(b), "img": b.count("scontent"), "og": b.count('property="og:image"')}

        def s_page_bot():
            st, b = probe(url, UA_CRAWL)
            return {"status": st, "len": len(b), "ogimg": b.count('property="og:image"'), "scontent": b.count("scontent")}

        def s_ytdlp():
            info = ytdlp_json(url)
            return {"video": bool(pick_video(info)), "thumbs": len(info.get("thumbnails") or [])}

        rec("fb_post_plugin", s_post_plugin)
        rec("fb_page_googlebot", s_page_bot)
        rec("fb_ytdlp", s_ytdlp)

    return {"url": url, "results": out}


@app.get("/api/file")
def file_proxy(t: str, dl: int = 0, request: Request = None):
    payload = unsign(t)
    if not payload:
        return JSONResponse({"ok": False, "error": "اللينك انتهت صلاحيته. اطلب الملف تاني."}, status_code=403)
    src = payload.get("u") or ""
    name = payload.get("n") or "file"
    if not host_ok(src):
        return JSONResponse({"ok": False, "error": "مصدر غير مسموح."}, status_code=400)

    rng = None
    if request is not None:
        rng = request.headers.get("range")

    up = None
    last_err = None
    for ref in (None, "https://www.instagram.com/", "https://x.com/", "https://www.facebook.com/"):
        headers = {"User-Agent": UA_DESK}
        if ref:
            headers["Referer"] = ref
        if rng:
            headers["Range"] = rng
        try:
            up = urllib.request.urlopen(urllib.request.Request(src, headers=headers), timeout=30)
            break
        except urllib.error.HTTPError as he:
            if he.code == 416:
                return JSONResponse({"ok": False, "error": "الجزء المطلوب مش موجود."}, status_code=416)
            last_err = he
            up = None
        except Exception as e:
            last_err = e
            up = None
    if up is None:
        print("FILE fail", src[:80], last_err)
        return JSONResponse({"ok": False, "error": "الملف مش راضي ينزل دلوقتي. جرب تاني."}, status_code=502)

    ctype = up.headers.get("Content-Type") or ("video/mp4" if name.endswith(".mp4") else "image/jpeg")
    headers = {
        "Content-Type": ctype,
        "Cache-Control": "no-store",
        "Accept-Ranges": "bytes",
        "Content-Disposition": f"{'attachment' if dl else 'inline'}; filename*=UTF-8''{urllib.parse.quote(name)}",
    }
    status = 200
    length = up.headers.get("Content-Length")
    if length:
        headers["Content-Length"] = length
    cr = up.headers.get("Content-Range")
    if cr:
        headers["Content-Range"] = cr
        status = 206

    def stream():
        try:
            while True:
                chunk = up.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            up.close()

    return StreamingResponse(stream(), status_code=status, media_type=ctype, headers=headers)
