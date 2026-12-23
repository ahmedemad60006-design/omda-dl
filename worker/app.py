"""عمدة — سيرفر تنزيل الملفات من اللينكات.

POST /api/resolve  {url} -> {ok, platform, title, items:[{type,name,ext,size,preview,download}]}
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
import urllib.parse
import urllib.request

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse

SECRET = (os.environ.get("APP_SECRET") or base64.urlsafe_b64encode(os.urandom(32)).decode()).encode()
TTL = 60 * 30  # روابط الملفات صالحة نص ساعة

UA_CRAWL = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
UA_DESK = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

ALLOWED_SUFFIXES = (
    "cdninstagram.com", "fbcdn.net", "tiktokcdn.com", "tiktokcdn-us.com", "tiktok.com",
    "twimg.com", "video.twimg.com", "snapchat.com", "sc-cdn.net", "snap.com",
    "googlevideo.com", "ytimg.com", "sndcdn.com", "cdninstagram.net",
)

app = FastAPI(title="omda-downloader")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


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
    if not out:
        raise RuntimeError((p.stderr or "yt-dlp failed").strip().splitlines()[-1][:200])
    return json.loads(out)


def pick_video(info: dict):
    """أفضل ملف mp4 مباشر (مش HLS) بجودة لحد 1080."""
    best, best_score = None, -1
    for f in info.get("formats") or []:
        u = f.get("url") or ""
        if not u.startswith("http"):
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
        # أعلى جودة متاحة، من غير أي سقف
        score = h + (60 if f.get("acodec") not in (None, "none") else 0) + (10 if f.get("ext") == "mp4" else 0)
        if score > best_score:
            best_score, best = score, f
    if best:
        return {"url": best["url"], "ext": best.get("ext") or "mp4",
                "size": best.get("filesize") or best.get("filesize_approx")}
    if (info.get("url") or "").startswith("http"):
        return {"url": info["url"], "ext": info.get("ext") or "mp4", "size": info.get("filesize")}
    return None


def slug(text: str, fallback: str = "file") -> str:
    text = re.sub(r"[^\w\u0600-\u06FF\- ]+", "", text or "").strip()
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


IG_RE = re.compile(r"instagram\.com/(?:[^/]+/)?(p|reel|reels|tv)/([A-Za-z0-9_-]+)")


def ig_extract(code: str, kind: str):
    """مسار الـ embed الأول (أسرع وأدق)، ولو إنستجرام رفض من IP السيرفر نروح لـ yt-dlp."""
    url = f"https://www.instagram.com/{'reel' if kind in ('reel', 'reels') else kind}/{code}/embed/captioned/"
    detail = ""
    try:
        html = http_get(url)
        m = re.search(r'"contextJSON":"((?:[^"\\]|\\.)*)"', html)
        if m:
            data = json.loads(json.loads('"' + m.group(1) + '"'))
            sm = (data.get("gql_data") or {}).get("shortcode_media")
            if sm:
                author = (sm.get("owner") or {}).get("username") or ""
                cap = ""
                try:
                    cap = sm["edge_media_to_caption"]["edges"][0]["node"]["text"]
                except Exception:
                    pass
                base = slug(author) + "-" + code
                items = []

                def add(node, idx=None):
                    suffix = f"-{idx}" if idx else ""
                    nm = f"{base}{suffix}"
                    if node.get("is_video") and node.get("video_url"):
                        items.append(item(node["video_url"], "video", nm, "mp4", thumb=node.get("display_url")))
                    elif node.get("display_url"):
                        items.append(item(node["display_url"], "image", nm, "jpg"))

                side = sm.get("edge_sidecar_to_children")
                if side and side.get("edges"):
                    for i, e in enumerate(side["edges"], 1):
                        add(e["node"], i)
                else:
                    add(sm)
                if items:
                    return {"platform": "instagram", "title": (cap[:120] if cap else f"@{author}"),
                            "author": author, "items": items}
                detail = "embed: no media"
        else:
            detail = "embed: no contextJSON"
    except Exception as e:
        detail = f"embed: {e}"

    # ---- fallback: media/?size=l (أكبر نسخة من صورة البوست — بيرجّع redirect للـCDN)
    try:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        op = urllib.request.build_opener(NoRedirect)
        rq = urllib.request.Request(f"https://www.instagram.com/{kind}/{code}/media/?size=l",
                                    headers={"User-Agent": UA_DESK})
        try:
            op.open(rq, timeout=20)
            loc = None
        except urllib.error.HTTPError as he:
            loc = he.headers.get("Location")
        if loc and ("cdninstagram" in loc or "fbcdn" in loc):
            return {"platform": "instagram", "title": "صورة إنستجرام",
                    "items": [item(loc, "image", "instagram-" + code, "jpg")]}
        detail += " | media: no redirect"
    except Exception as e:
        detail += f" | media: {str(e)[:60]}"

    # ---- fallback 2: oEmbed (بيرجّع أكبر صورة للبوستات العامة)
    try:
        u = f"https://api.instagram.com/oembed/?url=https://www.instagram.com/{kind}/{code}/"
        d = json.loads(http_get(u, ua=UA_DESK))
        thumb = d.get("thumbnail_url")
        if thumb:
            author = (d.get("author_name") or "").strip()
            title = (d.get("title") or "").strip()
            name = slug(author) + "-" + code
            return {"platform": "instagram", "title": (title[:120] or f"@{author}"),
                    "author": author,
                    "items": [item(thumb, "image", name, "jpg")]}
        detail += " | oembed: no image"
    except Exception as e:
        detail += f" | oembed: {str(e)[:60]}"

    # ---- fallback: yt-dlp (بيشتغل من IP السيرفر لبعض البوستات العامة)
    try:
        info = ytdlp_json(url.replace("/embed/captioned/", "/"))
        v = pick_video(info)
        if v:
            name = slug(info.get("uploader_id") or "instagram") + "-" + code
            return {"platform": "instagram", "title": (info.get("title") or "ريل إنستجرام")[:120],
                    "items": [item(v["url"], "video", name, v["ext"], v.get("size"))]}
        thumbs = [t for t in (info.get("thumbnails") or []) if t.get("url")]
        if thumbs:
            name = slug(info.get("uploader_id") or "instagram") + "-" + code
            return {"platform": "instagram", "title": (info.get("title") or "صورة إنستجرام")[:120],
                    "items": [item(thumbs[-1]["url"], "image", name, "jpg")]}
        detail += " | yt-dlp: no media"
    except Exception as e:
        detail += f" | yt-dlp: {str(e)[:100]}"

    raise RuntimeError("إنستجرام مش راجع الملف ده (يمكن الحساب خاص أو البوست مش عام). " + detail[:160])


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
    errors = []
    if vid:
        try:
            plug = ("https://www.facebook.com/plugins/video.php?show_text=false&href="
                    + urllib.parse.quote(f"https://www.facebook.com/facebook/videos/{vid}/", safe=""))
            html = http_get(plug)
            hd = re.search(r'"hd_src":"(.*?)"', html)
            sd = re.search(r'"sd_src":"(.*?)"', html)
            src = (hd or sd)
            if src:
                link = json.loads('"' + src.group(1) + '"')
                t = re.search(r'"title":"(.*?)"', html)
                title = json.loads('"' + t.group(1) + '"') if t else "فيديو فيسبوك"
                return {"platform": "facebook", "title": title[:120],
                        "items": [item(link, "video", f"facebook-{vid}", "mp4")]}
            errors.append("embed: no src")
        except Exception as e:
            errors.append(f"embed: {e}")
    try:
        info = ytdlp_json(target)
        v = pick_video(info)
        if v:
            vid2 = info.get("id") or vid or str(int(time.time()))
            return {"platform": "facebook", "title": (info.get("title") or "فيديو فيسبوك")[:120],
                    "items": [item(v["url"], "video", f"facebook-{vid2}", v["ext"], v.get("size"))]}
        errors.append("yt-dlp: no direct mp4")
    except Exception as e:
        errors.append(f"yt-dlp: {e}")
    raise RuntimeError("فيسبوك مارجعش ملف للينك ده. " + " | ".join(errors)[:200])


# ---------------------------------------------------------------- x / twitter
def x_extract(url: str):
    info = ytdlp_json(url)
    v = pick_video(info)
    if not v:
        raise RuntimeError("التغريدة دي مفيهاش فيديو أو الصور مش متاحة.")
    tid = info.get("id") or "x"
    name = slug(info.get("uploader_id") or "x") + "-" + str(tid)
    return {"platform": "x", "title": (info.get("title") or "فيديو من X")[:120],
            "items": [item(v["url"], "video", name, v["ext"], v.get("size"))]}


# ---------------------------------------------------------------- tiktok
def tt_extract(url: str):
    errors = []
    try:
        api = "https://www.tikwm.com/api/?hd=1&url=" + urllib.parse.quote(url, safe="")
        raw = http_get(api, ua=UA_DESK, timeout=25)
        d = json.loads(raw)
        if d.get("code") == 0 and d.get("data"):
            data = d["data"]
            link = data.get("hdplay") or data.get("play")
            if link:
                vid = data.get("id") or "tt"
                title = (data.get("title") or "فيديو تيك توك")[:120]
                return {"platform": "tiktok", "title": title,
                        "items": [item(link, "video", f"tiktok-{vid}", "mp4",
                                       size=data.get("hd_size") or data.get("size"),
                                       thumb=data.get("cover"))]}
        errors.append("tikwm: " + str(d.get("msg"))[:80])
    except Exception as e:
        errors.append(f"tikwm: {e}")
    try:
        info = ytdlp_json(url)
        v = pick_video(info)
        if v:
            return {"platform": "tiktok", "title": (info.get("title") or "فيديو تيك توك")[:120],
                    "items": [item(v["url"], "video", f"tiktok-{info.get('id', 'tt')}", v["ext"], v.get("size"))]}
        errors.append("yt-dlp: no direct mp4")
    except Exception as e:
        errors.append(f"yt-dlp: {e}")
    raise RuntimeError("تيك توك مش مضمون ومجابش الملف دلوقتي. " + " | ".join(errors)[:160])


# ---------------------------------------------------------------- snapchat
def snap_extract(url: str):
    try:
        info = ytdlp_json(url) or {}
        v = pick_video(info)
        if v:
            sid = info.get("id") or "snap"
            return {"platform": "snapchat", "title": (info.get("title") or "فيديو سناب")[:120],
                    "items": [item(v["url"], "video", f"snap-{sid}", v["ext"], v.get("size"))]}
    except Exception as e:
        raise RuntimeError("سناب شات بيرفض الطلب من السيرفر (Spotlight بس، ومش مضمون). " + str(e)[:100])
    raise RuntimeError("سناب شات: مفيش ملف مباشر في اللينك ده (Spotlight بس، ومش مضمون).")


# ---------------------------------------------------------------- generic
def generic_extract(url: str):
    info = ytdlp_json(url)
    v = pick_video(info)
    if v:
        return {"platform": "generic", "title": (info.get("title") or "ملف")[:120],
                "items": [item(v["url"], "video", slug(info.get("title") or "file"), v["ext"], v.get("size"))]}
    thumbs = info.get("thumbnails") or []
    if thumbs:
        return {"platform": "generic", "title": (info.get("title") or "صورة")[:120],
                "items": [item(thumbs[-1]["url"], "image", slug(info.get("title") or "image"), "jpg")]}
    raise RuntimeError("مش عارف أطلع ملف من اللينك ده.")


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
    url = (body.get("url") or "").strip()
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
                raise RuntimeError("لينك إنستجرام مش مفهوم. انسخ اللينك من زرار المشاركة.")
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
        res["ok"] = True
        return res
    except subprocess.TimeoutExpired:
        return JSONResponse({"ok": False, "error": "الموقع اتأخر في الرد. جرب تاني."}, status_code=200)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:300]}, status_code=200)


@app.get("/api/file")
def file_proxy(t: str, dl: int = 0):
    payload = unsign(t)
    if not payload:
        return JSONResponse({"ok": False, "error": "اللينك انتهت صلاحيته. اطلب الملف تاني."}, status_code=403)
    src = payload["u"]
    name = payload.get("n") or "file"
    if not host_ok(src):
        return JSONResponse({"ok": False, "error": "مصدر غير مسموح."}, status_code=400)
    up = None
    last_err = None
    referers = [None, "https://www.instagram.com/", "https://x.com/", "https://www.facebook.com/"]
    for ref in referers:
        headers = {"User-Agent": UA_DESK}
        if ref:
            headers["Referer"] = ref
        try:
            up = urllib.request.urlopen(urllib.request.Request(src, headers=headers), timeout=30)
            break
        except Exception as e:
            last_err = e
            up = None
    if up is None:
        return JSONResponse({"ok": False, "error": f"الملف مش راضي ينزل: {str(last_err)[:120]}"}, status_code=502)
    ctype = up.headers.get("Content-Type") or ("video/mp4" if name.endswith(".mp4") else "image/jpeg")
    headers = {
        "Content-Type": ctype,
        "Cache-Control": "no-store",
    }
    if dl:
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{urllib.parse.quote(name)}"
    else:
        headers["Content-Disposition"] = f"inline; filename*=UTF-8''{urllib.parse.quote(name)}"
    length = up.headers.get("Content-Length")
    if length:
        headers["Content-Length"] = length

    def stream():
        try:
            while True:
                chunk = up.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            up.close()

    return StreamingResponse(stream(), media_type=ctype, headers=headers)
