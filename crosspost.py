#!/usr/bin/env python3
"""Copy new TikTok posts to Instagram Reels, a Facebook Page and YouTube Shorts.

Runs on a timer in GitHub Actions. For every TikTok post it has not handled:
wait until the post is old enough, pull video + cover + caption, check them,
publish to the three platforms, then send ONE alert email.

All keys come from environment variables (GitHub encrypted secrets).
Nothing secret is ever printed.
"""
import imaplib
import json
import os
import re
import smtplib
import subprocess
import sys
import time
import traceback
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
import yt_dlp

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state.json"
WORK = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "crosspost"
COVERS = ROOT / "covers"

TIKTOK_USER = os.environ.get("TIKTOK_USER", "dahtint")
DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
if DRY_RUN:
    COVERS = WORK / "covers"  # a dry run leaves nothing behind in the repo
CHECK = os.environ.get("CHECK_CONNECTIONS", "").lower() in ("1", "true", "yes")
FORCE_POST_ID = os.environ.get("FORCE_POST_ID", "").strip()
NO_ALERTS = os.environ.get("NO_ALERTS", "").lower() in ("1", "true", "yes")
ONLY = [p for p in os.environ.get("ONLY_PLATFORMS", "").replace(" ", "").split(",") if p]

MIN_AGE = 15 * 60          # never touch a post younger than this
HD_WAIT = 25 * 60          # if no 1080p yet, keep waiting until the post is this old
GRAPH = "https://graph.facebook.com/v25.0"
SUBJECT = "DAHTint Social Media"
NAMES = {"ig": "Instagram", "fb": "Facebook", "yt": "YouTube"}

SECRET_NAMES = [
    "GMAIL_USER", "GMAIL_APP_PASSWORD", "ALERT_QUIET", "ALERT_LOUD", "ALERT_EMERGENCY",
    "YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN",
    "META_PAGE_TOKEN", "META_PAGE_ID", "IG_USER_ID",
]
ENV = {k: os.environ.get(k, "").strip() for k in SECRET_NAMES}


# ----------------------------------------------------------------- helpers
def scrub(text):
    """Remove any secret value from text before it is logged or emailed."""
    text = str(text)
    for k, v in ENV.items():
        if v and len(v) >= 6:
            text = text.replace(v, f"<{k}>")
    return re.sub(r"(access_token|refresh_token|client_secret)=[^&\s\"']+", r"\1=<hidden>", text)


def log(*parts):
    print(scrub(" ".join(str(p) for p in parts)), flush=True)


class StepError(Exception):
    pass


def check(resp, what):
    if resp.status_code >= 400:
        raise StepError(f"{what}: HTTP {resp.status_code} {scrub(resp.text)[:300]}")
    return resp


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"baseline_done": False, "posts": {}, "loud": None}


def save_state(state, message):
    """Write state.json and push it, so a crashed run can never post twice."""
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    if DRY_RUN or not os.environ.get("GITHUB_ACTIONS"):
        return
    ident = ["-c", "user.name=crosspost-bot", "-c", "user.email=crosspost-bot@users.noreply.github.com"]
    run = lambda *a: subprocess.run(["git", "-C", str(ROOT), *ident, *a], check=True, capture_output=True, text=True)
    run("add", "state.json")
    if (ROOT / "covers").is_dir() and any((ROOT / "covers").iterdir()):
        run("add", "covers")
    if not subprocess.run(["git", "-C", str(ROOT), "diff", "--cached", "--quiet"]).returncode:
        return
    run("commit", "-m", message)
    last = ""
    for attempt in range(4):
        r = subprocess.run(["git", "-C", str(ROOT), "push"], capture_output=True, text=True)
        if r.returncode == 0:
            return
        last = r.stderr.strip()[-200:]
        # someone else pushed in the meantime: replay our commit on top of theirs, then try again
        r2 = subprocess.run(["git", "-C", str(ROOT), *ident, "pull", "--rebase"], capture_output=True, text=True)
        if r2.returncode != 0:
            last = r2.stderr.strip()[-200:]
            subprocess.run(["git", "-C", str(ROOT), "rebase", "--abort"], capture_output=True)
        time.sleep(3)
    log("push problem:", last)
    raise StepError("could not save progress to the repo")


# ------------------------------------------------------------------ alerts
def send_alert(level, line):
    """One plain line, from Gmail, to the quiet / loud / emergency address."""
    line = scrub(" ".join(line.split()))[:400]
    to = ENV[{"quiet": "ALERT_QUIET", "loud": "ALERT_LOUD", "emergency": "ALERT_EMERGENCY"}[level]]
    if DRY_RUN or NO_ALERTS or not (ENV["GMAIL_USER"] and ENV["GMAIL_APP_PASSWORD"] and to):
        log(f"[alert not sent: {level}] {line}")
        return
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = ENV["GMAIL_USER"], to, SUBJECT
    msg.set_content(line)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(ENV["GMAIL_USER"], ENV["GMAIL_APP_PASSWORD"])
        s.send_message(msg)
    log(f"[alert sent: {level}] {line}")


def user_replied_since(ts):
    """True if a 'Re: DAHTint Social Media' mail exists in Gmail newer than ts."""
    try:
        m = imaplib.IMAP4_SSL("imap.gmail.com", timeout=30)
        m.login(ENV["GMAIL_USER"], ENV["GMAIL_APP_PASSWORD"])
        m.select('"[Gmail]/All Mail"', readonly=True)
        since = time.strftime("%d-%b-%Y", time.gmtime(ts - 86400))
        _, data = m.search(None, f'(SINCE {since} SUBJECT "Re: {SUBJECT}")')
        for num in data[0].split():
            _, d = m.fetch(num, "(BODY.PEEK[HEADER.FIELDS (DATE)])")
            when = parsedate_to_datetime(d[0][1].decode().split(":", 1)[1].strip()).timestamp()
            if when > ts:
                return True
        m.logout()
    except Exception as e:  # if we cannot check, assume no reply
        log("reply check failed:", type(e).__name__)
    return False


def follow_up_loud(state):
    """One hour after a loud alert: if still unanswered, ONE emergency mail, then stop."""
    loud = state.get("loud")
    if not loud or time.time() - loud["time"] < 3600:
        return
    if not user_replied_since(loud["time"]):
        send_alert("emergency", "No answer to the earlier alert: " + loud["line"])
    state["loud"] = None
    save_state(state, "alert follow-up done")


# ------------------------------------------------------------------ tiktok
def ydl(opts):
    base = {"quiet": True, "no_warnings": True, "noprogress": True}
    base.update(opts)
    return yt_dlp.YoutubeDL(base)


def list_post_ids(limit=12):
    with ydl({"extract_flat": True, "playlistend": limit}) as y:
        info = y.extract_info(f"https://www.tiktok.com/@{TIKTOK_USER}", download=False)
    ids = [e["id"] for e in info.get("entries") or [] if e and e.get("id")]
    if not ids:
        raise StepError("TikTok returned no posts for the account")
    return ids


def probe(path):
    import av
    with av.open(str(path)) as c:
        v = c.streams.video[0] if c.streams.video else None
        return {
            "width": v.codec_context.width if v else 0,
            "height": v.codec_context.height if v else 0,
            "codec": v.codec_context.name if v else None,
            "audio": bool(c.streams.audio),
            "seconds": round(float(c.duration or 0) / 1_000_000, 1),
            "bytes": path.stat().st_size,
        }


def pull_post(post_id):
    """Return a dict describing the post (video or slideshow) or raise StepError."""
    url = f"https://www.tiktok.com/@{TIKTOK_USER}/video/{post_id}"
    info, video_error = {}, None
    try:
        with ydl({}) as y:
            info = y.extract_info(url, download=False)
    except Exception as e:  # slideshows have no video, so the video lookup fails on them
        video_error = e

    formats = [f for f in info.get("formats") or []
               if f.get("vcodec") not in (None, "none") and f.get("format_id") != "download"
               and "watermark" not in (f.get("format_note") or "").lower()]
    if not formats:
        images, desc, posted = slideshow_data(url, post_id)
        if not images:
            if video_error:
                raise StepError("TikTok would not give the post: " + str(video_error)[-150:])
            raise StepError("no clean video version available")
        caption = (info.get("description") or desc).rstrip()
        if not caption.strip():
            raise StepError("caption came back empty")
        age = time.time() - (info.get("timestamp") or posted)
        return {"id": post_id, "url": url, "caption": caption, "age": age, "has_1080": True,
                "info": info, "kind": "photos", "image_urls": images}

    age = time.time() - (info.get("timestamp") or 0)
    caption = (info.get("description") or "").rstrip()
    if not caption.strip():
        raise StepError("caption came back empty")
    formats.sort(key=lambda f: (f.get("height") or 0, f.get("acodec") not in (None, "none"),
                                f.get("tbr") or 0), reverse=True)
    has_1080 = (formats[0].get("height") or 0) >= 1920
    out = {"id": post_id, "url": url, "caption": caption, "age": age, "has_1080": has_1080,
           "info": info, "formats": formats, "kind": "video"}
    return out


def slideshow_data(url, post_id):
    """For a TikTok slideshow (photo post), return (image links in order, caption, posted time).
    Returns ([], "", 0) if the post is not a slideshow."""
    try:
        with ydl({}) as y:
            data, _ = y.get_info_extractor("TikTok")._extract_web_data_and_status(url, post_id)
    except Exception as e:
        log("  slideshow lookup failed:", type(e).__name__)
        return [], "", 0
    data = data or {}
    out = []
    for im in (data.get("imagePost") or {}).get("images") or []:
        links = (im.get("imageURL") or {}).get("urlList") or []
        if links:
            out.append(links[0])
    try:
        posted = int(data.get("createTime") or 0)
    except (TypeError, ValueError):
        posted = 0
    return out, (data.get("desc") or ""), posted


MAX_SLIDES = 10  # Instagram's API limit for one carousel


def download_slides(post):
    """Download a slideshow's images. Keeps the originals for Facebook and makes
    Instagram-safe copies (Instagram's API rejects images taller than 4:5)."""
    from PIL import Image, ImageFilter
    import io
    WORK.mkdir(parents=True, exist_ok=True)
    COVERS.mkdir(parents=True, exist_ok=True)
    urls = post["image_urls"]
    post["dropped"] = max(0, len(urls) - MAX_SLIDES)
    originals, ig_names = [], []
    for n, link in enumerate(urls[:MAX_SLIDES], 1):
        r = check(requests.get(link, headers={"Referer": "https://www.tiktok.com/"}, timeout=60), f"slide {n} download")
        img = Image.open(io.BytesIO(r.content))
        img.load()
        img = img.convert("RGB")
        w, h = img.size
        if w < 320 or h < 320:
            raise StepError(f"slide {n} looks wrong ({w}x{h})")
        orig = WORK / f"{post['id']}_{n}.jpg"
        img.save(orig, "JPEG", quality=95)
        originals.append(orig)
        ratio = w / h
        if ratio < 0.8 or ratio > 1.91:
            # Keep the whole slide: place it on a blurred copy of itself at an allowed shape.
            tw, th = (w, round(w / 1.91)) if ratio > 1.91 else (round(h * 0.8), h)
            tw, th = max(tw, w), max(th, h)
            canvas = img.resize((tw, th)).filter(ImageFilter.GaussianBlur(40))
            canvas.paste(img, ((tw - w) // 2, (th - h) // 2))
            img = canvas
        if max(img.size) > 1440:
            img.thumbnail((1440, 1440))
        name = f"{post['id']}_{n}.jpg"
        img.save(COVERS / name, "JPEG", quality=92)
        ig_names.append(name)
    if not originals:
        raise StepError("slideshow had no usable images")
    post.update(slides=originals, ig_slides=ig_names, cover=COVERS / ig_names[0])
    return post


def download_media(post):
    """Download best video that really has sound, plus the cover. Verify both."""
    if post.get("kind") == "photos":
        return download_slides(post)
    WORK.mkdir(parents=True, exist_ok=True)
    COVERS.mkdir(parents=True, exist_ok=True)
    post_id, tried, video, meta = post["id"], set(), None, None
    for f in post["formats"]:
        key = (f.get("height"), f.get("vcodec"))
        if key in tried:
            continue
        tried.add(key)
        target = WORK / f"{post_id}_{f['format_id']}.mp4"
        try:
            with ydl({"format": f["format_id"], "outtmpl": str(target), "overwrites": True}) as y:
                y.download([post["url"]])
            m = probe(target)
        except Exception as e:
            log("  version", f["format_id"], "failed:", type(e).__name__)
            continue
        log("  version", f["format_id"], m)
        if m["audio"] and m["width"] and m["seconds"] >= 3:
            video, meta = target, m
            break
    if not video:
        raise StepError("no version of the video had both picture and sound")

    thumbs = {t.get("id"): t.get("url") for t in post["info"].get("thumbnails") or []}
    cover_url = thumbs.get("cover") or post["info"].get("thumbnail")
    if not cover_url:
        raise StepError("no cover image found")
    r = check(requests.get(cover_url, headers={"Referer": "https://www.tiktok.com/"}, timeout=60), "cover download")
    from PIL import Image
    import io
    img = Image.open(io.BytesIO(r.content))
    img.load()
    w, h = img.size
    if w < 540 or h < 960 or abs(w / h - 9 / 16) > 0.02:
        raise StepError(f"cover image looks wrong ({w}x{h})")
    cover = COVERS / f"{post_id}.jpg"
    img.convert("RGB").save(cover, "JPEG", quality=95)
    post.update(video=video, probe=meta, cover=cover, cover_size=f"{w}x{h}")
    return post


# ----------------------------------------------------------------- youtube
def yt_title(caption):
    text = re.sub(r"[<>]", "", caption.split("\n")[0]).strip()
    text = re.sub(r"(\s*#\S+)+\s*$", "", text).strip() or re.sub(r"[<>]", "", caption).strip()
    if len(text) > 100:
        ends = [m.end() for m in re.finditer(r"[.!?](?=\s)", text[:100])]
        text = text[:ends[-1]] if ends else text[:100].rsplit(" ", 1)[0].rstrip(" ,.;:-")
    return text or "DAHTint"


def publish_youtube(post):
    tok = check(requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": ENV["YT_CLIENT_ID"], "client_secret": ENV["YT_CLIENT_SECRET"],
        "refresh_token": ENV["YT_REFRESH_TOKEN"], "grant_type": "refresh_token"}, timeout=30),
        "YouTube sign-in").json()["access_token"]
    auth = {"Authorization": f"Bearer {tok}"}
    body = {"snippet": {"title": yt_title(post["caption"]), "description": post["caption"], "categoryId": "22"},
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}}
    size = post["video"].stat().st_size
    start = check(requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        headers={**auth, "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)},
        json=body, timeout=60), "YouTube upload start")
    with open(post["video"], "rb") as fh:
        vid = check(requests.put(start.headers["Location"], headers={**auth, "Content-Type": "video/mp4"},
                                 data=fh, timeout=900), "YouTube upload").json()["id"]
    # Shorts thumbnails only stick once processing has finished.
    note = ""
    for _ in range(40):
        time.sleep(15)
        items = requests.get("https://www.googleapis.com/youtube/v3/videos",
                             params={"part": "processingDetails", "id": vid}, headers=auth, timeout=30).json().get("items") or []
        status = (items[0].get("processingDetails") or {}).get("processingStatus") if items else None
        if status == "succeeded":
            break
        if status in ("failed", "terminated"):
            raise StepError("YouTube could not process the video")
    r = requests.post("https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
                      params={"videoId": vid, "uploadType": "media"},
                      headers={**auth, "Content-Type": "image/jpeg"}, data=post["cover"].read_bytes(), timeout=120)
    if r.status_code >= 400:
        note = "cover not applied"
        log("  YouTube thumbnail:", r.status_code, r.text[:200])
    return {"id": vid, "link": f"https://youtube.com/shorts/{vid}", "note": note}


# -------------------------------------------------------------------- meta
def meta_headers():
    return {"Authorization": f"OAuth {ENV['META_PAGE_TOKEN']}"}


def public_cover_url(post):
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    ref = os.environ.get("GITHUB_REF_NAME", "main")
    return f"https://raw.githubusercontent.com/{repo}/{ref}/covers/{post['id']}.jpg"


def instagram_ready(post):
    """Instagram rejects TikTok's HEVC files, so give it an H.264 copy at the same size."""
    if post["probe"]["codec"] == "h264":
        return post["video"]
    import imageio_ffmpeg
    out = post["video"].with_name(post["video"].stem + "_h264.mp4")
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-i", str(post["video"]),
           "-c:v", "libx264", "-preset", "slow", "-crf", "19", "-pix_fmt", "yuv420p",
           "-g", "60", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise StepError("could not convert the video for Instagram: " + r.stderr.strip()[-150:])
    m = probe(out)
    if not (m["audio"] and m["width"] == post["probe"]["width"] and m["height"] == post["probe"]["height"]):
        raise StepError("converted Instagram video failed its check")
    log("  converted for Instagram:", m)
    return out


def _ig_wait(container_id, tries):
    """Poll an Instagram container. Returns True when FINISHED, False on error/timeout."""
    for _ in range(tries):
        time.sleep(10)
        st = requests.get(f"{GRAPH}/{container_id}", params={"fields": "status_code,status"},
                          headers=meta_headers(), timeout=30).json()
        if st.get("status_code") == "FINISHED":
            return True
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            log("  Instagram container:", st.get("status_code"), st.get("status"))
            return False
    return False


def _release_asset(path, name):
    """Put a file on this repo's public 'media' release and return (download_url, asset_id)."""
    repo, tok = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
    h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
    api = f"https://api.github.com/repos/{repo}/releases"
    r = requests.get(f"{api}/tags/media", headers=h, timeout=30)
    if r.status_code == 404:
        r = check(requests.post(api, headers=h, json={"tag_name": "media", "name": "media",
                  "body": "Temporary files for Instagram uploads. Safe to ignore."}, timeout=30), "release create")
    rel = check(r, "release lookup").json()
    for a in rel.get("assets", []):
        if a["name"] == name:
            requests.delete(f"{api}/assets/{a['id']}", headers=h, timeout=30)
    with open(path, "rb") as fh:
        a = check(requests.post(f"https://uploads.github.com/repos/{repo}/releases/{rel['id']}/assets",
                                params={"name": name}, headers={**h, "Content-Type": "video/mp4"},
                                data=fh, timeout=900), "release upload").json()
    return a["browser_download_url"], a["id"]


def _release_asset_delete(asset_id):
    repo, tok = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
    requests.delete(f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}",
                    headers={"Authorization": f"Bearer {tok}"}, timeout=30)


def publish_instagram(post):
    video = instagram_ready(post)
    ig, size = ENV["IG_USER_ID"], video.stat().st_size
    cover_url = public_cover_url(post)
    for _ in range(12):  # the cover was just pushed; wait until it is reachable
        if requests.get(cover_url, timeout=30).status_code == 200:
            break
        time.sleep(10)
    else:
        raise StepError("cover image is not publicly reachable yet (is the repo public?)")
    base = {"media_type": "REELS", "caption": post["caption"], "cover_url": cover_url, "share_to_feed": "true"}

    # Way 1: send the file straight to Meta.
    c = check(requests.post(f"{GRAPH}/{ig}/media", headers=meta_headers(),
                            data={**base, "upload_type": "resumable"}, timeout=60), "Instagram start").json()
    with open(video, "rb") as fh:
        up = requests.post(f"https://rupload.facebook.com/ig-api-upload/v25.0/{c['id']}",
                           headers={**meta_headers(), "offset": "0", "file_size": str(size)}, data=fh, timeout=900)
    if up.status_code >= 400:
        # Meta often answers 400 on longer reels even though it received the file; check before giving up.
        log("  Instagram direct upload answered", up.status_code, "- checking whether it was received anyway")
    ready = _ig_wait(c["id"], 60 if up.status_code < 400 else 18)

    # Way 2: let Meta fetch the file from a public link (a temporary file on this repo's release page).
    asset_id = None
    if not ready:
        log("  Instagram: switching to the public-link method")
        url, asset_id = _release_asset(video, f"{post['id']}.mp4")
        c = check(requests.post(f"{GRAPH}/{ig}/media", headers=meta_headers(),
                                data={**base, "video_url": url}, timeout=60), "Instagram start (link)").json()
        ready = _ig_wait(c["id"], 60)
    try:
        if not ready:
            raise StepError("Instagram could not process the video by either method")
        m = check(requests.post(f"{GRAPH}/{ig}/media_publish", headers=meta_headers(),
                                data={"creation_id": c["id"]}, timeout=120), "Instagram publish").json()
    finally:
        if asset_id:
            _release_asset_delete(asset_id)
    link = requests.get(f"{GRAPH}/{m['id']}", params={"fields": "permalink"},
                        headers=meta_headers(), timeout=30).json().get("permalink", "")
    return {"id": m["id"], "link": link, "note": ""}


def publish_facebook(post):
    page, size = ENV["META_PAGE_ID"], post["video"].stat().st_size
    s = check(requests.post(f"{GRAPH}/{page}/video_reels", headers=meta_headers(),
                            json={"upload_phase": "start"}, timeout=60), "Facebook start").json()
    vid = s["video_id"]
    with open(post["video"], "rb") as fh:
        check(requests.post(f"https://rupload.facebook.com/video-upload/v25.0/{vid}",
                            headers={**meta_headers(), "offset": "0", "file_size": str(size),
                                     "Content-Type": "application/octet-stream"},
                            data=fh, timeout=900), "Facebook upload")

    def set_cover():
        with open(post["cover"], "rb") as fh:
            return requests.post(f"{GRAPH}/{vid}/thumbnails", headers=meta_headers(),
                                 data={"is_preferred": "true"},
                                 files={"source": ("cover.jpg", fh, "image/jpeg")}, timeout=120)

    cover_ok = set_cover().status_code < 400
    check(requests.post(f"{GRAPH}/{page}/video_reels", headers=meta_headers(), data={
        "upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED",
        "description": post["caption"]}, timeout=120), "Facebook publish")
    for _ in range(60):
        time.sleep(10)
        st = requests.get(f"{GRAPH}/{vid}", params={"fields": "status"}, headers=meta_headers(), timeout=30).json().get("status", {})
        phase = (st.get("publishing_phase") or {}).get("status")
        if phase == "complete" or st.get("video_status") == "ready":
            break
        for p in ("uploading_phase", "processing_phase", "publishing_phase"):
            if (st.get(p) or {}).get("status") == "error":
                raise StepError(f"Facebook rejected the video: {(st.get(p) or {}).get('error')}")
    else:
        raise StepError("Facebook took too long to publish the video")
    if not cover_ok:
        cover_ok = set_cover().status_code < 400
    return {"id": vid, "link": f"https://www.facebook.com/reel/{vid}", "note": "" if cover_ok else "cover not applied"}


def _public_file_url(name):
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    ref = os.environ.get("GITHUB_REF_NAME", "main")
    return f"https://raw.githubusercontent.com/{repo}/{ref}/covers/{name}"


def publish_instagram_photos(post):
    """Slideshow -> Instagram carousel (or a single image post if there is one slide)."""
    ig = ENV["IG_USER_ID"]
    links = [_public_file_url(n) for n in post["ig_slides"]]
    for _ in range(12):  # the images were just pushed; wait until they are reachable
        if requests.get(links[-1], timeout=30).status_code == 200:
            break
        time.sleep(10)
    else:
        raise StepError("slide images are not publicly reachable yet")
    if len(links) == 1:
        c = check(requests.post(f"{GRAPH}/{ig}/media", headers=meta_headers(),
                                data={"image_url": links[0], "caption": post["caption"]}, timeout=60), "Instagram image").json()
    else:
        kids = []
        for n, link in enumerate(links, 1):
            k = check(requests.post(f"{GRAPH}/{ig}/media", headers=meta_headers(),
                                    data={"image_url": link, "is_carousel_item": "true"}, timeout=60), f"Instagram slide {n}").json()
            kids.append(k["id"])
        c = check(requests.post(f"{GRAPH}/{ig}/media", headers=meta_headers(), data={
            "media_type": "CAROUSEL", "children": ",".join(kids), "caption": post["caption"]}, timeout=60), "Instagram carousel").json()
    if not _ig_wait(c["id"], 30):
        raise StepError("Instagram could not process the slideshow")
    m = check(requests.post(f"{GRAPH}/{ig}/media_publish", headers=meta_headers(),
                            data={"creation_id": c["id"]}, timeout=120), "Instagram publish").json()
    link = requests.get(f"{GRAPH}/{m['id']}", params={"fields": "permalink"},
                        headers=meta_headers(), timeout=30).json().get("permalink", "")
    return {"id": m["id"], "link": link, "note": ""}


def publish_facebook_photos(post):
    """Slideshow -> one Facebook Page post with all the photos, in order."""
    page, ids = ENV["META_PAGE_ID"], []
    for n, path in enumerate(post["slides"], 1):
        with open(path, "rb") as fh:
            r = check(requests.post(f"{GRAPH}/{page}/photos", headers=meta_headers(), data={"published": "false"},
                                    files={"source": (path.name, fh, "image/jpeg")}, timeout=180), f"Facebook slide {n}").json()
        ids.append(r["id"])
    data = {"message": post["caption"]}
    for n, pid in enumerate(ids):
        data[f"attached_media[{n}]"] = json.dumps({"media_fbid": pid})
    r = check(requests.post(f"{GRAPH}/{page}/feed", headers=meta_headers(), data=data, timeout=120), "Facebook post").json()
    return {"id": r["id"], "link": f"https://www.facebook.com/{r['id']}", "note": ""}


PUBLISHERS = {"ig": publish_instagram, "fb": publish_facebook, "yt": publish_youtube}
PHOTO_PUBLISHERS = {"ig": publish_instagram_photos, "fb": publish_facebook_photos}  # YouTube has no public API for image posts yet
NEEDS = {"ig": ["META_PAGE_TOKEN", "IG_USER_ID"], "fb": ["META_PAGE_TOKEN", "META_PAGE_ID"],
         "yt": ["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN"]}


# -------------------------------------------------------------------- main
def process(post_id, post, state):
    """Publish one post everywhere. Returns (ok_names, problems)."""
    already = (state["posts"].get(post_id) or {}).get("done", {})  # platforms finished on an earlier run
    entry = state["posts"][post_id] = {"status": "in_progress", "started": int(time.time()), "done": dict(already)}
    download_media(post)
    save_state(state, f"claim {post_id}")  # pushed BEFORE publishing: no double posts, cover is public
    ok, problems = [], []
    photos = post.get("kind") == "photos"
    publishers = PHOTO_PUBLISHERS if photos else PUBLISHERS
    if photos:
        problems_note = f"only the first {MAX_SLIDES} slides were posted" if post.get("dropped") else ""
    elif not post["has_1080"]:
        problems_note = "720p only (TikTok has no 1080p copy)"
    else:
        problems_note = ""
    for key in [k for k in (ONLY or ["ig", "fb", "yt"]) if k in publishers]:
        if key in entry["done"]:  # never post the same video to a platform twice
            ok.append(NAMES[key])
            continue
        missing = [n for n in NEEDS[key] if not ENV[n]]
        if missing:
            problems.append(f"{NAMES[key]} is not connected yet")
            continue
        try:
            res = publishers[key](post)
            entry["done"][key] = {"id": res["id"], "link": res["link"]}
            ok.append(NAMES[key])
            if res["note"]:
                problems.append(f"{NAMES[key]} is up but its {res['note']}")
            log(f"  {NAMES[key]} ok:", res["link"])
        except Exception as e:
            log(f"  {NAMES[key]} FAILED:", e if isinstance(e, StepError) else traceback.format_exc()[-600:])
            reason = str(e) if isinstance(e, StepError) else type(e).__name__
            problems.append(f"{NAMES[key]} failed ({scrub(reason)[:120]})")
        save_state(state, f"{post_id} {key}")
    entry["status"] = "done" if not problems else "needs_attention"
    save_state(state, f"finish {post_id}")
    return ok, problems, problems_note


def check_connections():
    """Sign in to each service and print whose account it is. Posts and sends nothing."""
    def attempt(name, fn):
        try:
            log(f"{name}: OK -", fn())
        except Exception as e:
            log(f"{name}: FAILED -", e if isinstance(e, StepError) else type(e).__name__)

    def gmail():
        if not (ENV["GMAIL_USER"] and ENV["GMAIL_APP_PASSWORD"]):
            raise StepError("not set up yet")
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(ENV["GMAIL_USER"], ENV["GMAIL_APP_PASSWORD"])
        missing = [k for k in ("ALERT_QUIET", "ALERT_LOUD", "ALERT_EMERGENCY") if not ENV[k]]
        return "signed in, all three alert addresses saved" if not missing else "signed in, but missing " + ", ".join(missing)

    def youtube():
        if not all(ENV[n] for n in NEEDS["yt"]):
            raise StepError("not set up yet")
        tok = check(requests.post("https://oauth2.googleapis.com/token", data={
            "client_id": ENV["YT_CLIENT_ID"], "client_secret": ENV["YT_CLIENT_SECRET"],
            "refresh_token": ENV["YT_REFRESH_TOKEN"], "grant_type": "refresh_token"}, timeout=30), "sign-in").json()
        ch = check(requests.get("https://www.googleapis.com/youtube/v3/channels", params={"part": "snippet", "mine": "true"},
                                headers={"Authorization": f"Bearer {tok['access_token']}"}, timeout=30), "channel lookup").json()
        items = ch.get("items") or []
        if not items:
            raise StepError("signed in, but this Google account has no YouTube channel")
        return "channel: " + items[0]["snippet"]["title"] + " | scopes: " + tok.get("scope", "")

    def facebook():
        if not all(ENV[n] for n in NEEDS["fb"]):
            raise StepError("not set up yet")
        r = requests.get(f"{GRAPH}/{ENV['META_PAGE_ID']}", params={"fields": "name"}, headers=meta_headers(), timeout=30)
        if r.status_code >= 400:
            # Say exactly why Meta refuses the key (expired, permissions removed, app removed...).
            d = requests.get(f"{GRAPH}/debug_token", params={"input_token": ENV["META_PAGE_TOKEN"]}, headers=meta_headers(), timeout=30).json()
            d = d.get("data") or d
            keep = {k: d.get(k) for k in ("is_valid", "type", "error", "scopes", "granular_scopes", "expires_at",
                                          "data_access_expires_at", "message", "code", "error_subcode") if k in d}
            e = (r.json().get("error") or {}) if r.headers.get("content-type", "").startswith("application/json") else {}
            raise StepError(scrub(f"page lookup refused: code {e.get('code')} subcode {e.get('error_subcode')} | key details: {json.dumps(keep)[:900]}"))
        d = requests.get(f"{GRAPH}/debug_token", params={"input_token": ENV["META_PAGE_TOKEN"]}, headers=meta_headers(), timeout=30).json().get("data", {})
        exp = d.get("expires_at")
        life = "never expires" if exp == 0 else ("EXPIRES " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(exp)) if exp else "expiry unknown")
        return f"page: {r.json().get('name', '?')} | token type: {d.get('type', '?')} | {life} | permissions: {', '.join(d.get('scopes', []))}"

    def instagram():
        if not all(ENV[n] for n in NEEDS["ig"]):
            raise StepError("not set up yet")
        r = check(requests.get(f"{GRAPH}/{ENV['IG_USER_ID']}", params={"fields": "username"}, headers=meta_headers(), timeout=30), "account lookup")
        return "account: @" + r.json().get("username", "?")

    log("===== CONNECTION CHECK: nothing is posted or sent =====")
    for name, fn in (("Gmail alerts", gmail), ("YouTube", youtube), ("Facebook", facebook), ("Instagram", instagram)):
        attempt(name, fn)


def success_line(post, ok, note):
    names = ", ".join(ok[:-1]) + (" and " if len(ok) > 1 else "") + ok[-1]
    what = "TikTok slideshow" if post.get("kind") == "photos" else "TikTok post"
    return f"{what} is up on {names}." + (f" Note: {note}." if note else "")


def dry_run():
    ids = list_post_ids()
    post = download_media(pull_post(FORCE_POST_ID or ids[0]))
    log("\n===== DRY RUN: nothing was published =====")
    log("Post:          ", post["url"])
    log("Posts found:   ", len(ids))
    if post.get("kind") == "photos":
        from PIL import Image
        log("Type:          ", f"slideshow, {len(post['image_urls'])} slides" + (f" (first {MAX_SLIDES} used)" if post["dropped"] else ""))
        for a, b in zip(post["slides"], post["ig_slides"]):
            log("  slide:", "original", Image.open(a).size, "| Instagram copy", Image.open(COVERS / b).size)
        log("Goes to:        Instagram (carousel) and Facebook (photo post). YouTube is skipped for slideshows.")
    else:
        p = post["probe"]
        log("Video:         ", f"{p['width']}x{p['height']}, {p['seconds']}s, {p['codec']}, {round(p['bytes'] / 1e6, 2)} MB")
        log("Has sound:     ", "yes" if p["audio"] else "NO")
        log("Cover:         ", post["cover_size"])
        log("YouTube title: ", yt_title(post["caption"]))
    log("Caption (exact, between the lines):\n-----\n" + post["caption"] + "\n-----")
    log("Connected:     ", ", ".join(f"{NAMES[k]}={'yes' if all(ENV[n] for n in NEEDS[k]) else 'no'}" for k in NEEDS),
        "| alerts=" + ("yes" if ENV["GMAIL_APP_PASSWORD"] and ENV["ALERT_QUIET"] else "no"))


def main():
    if CHECK:
        return check_connections()
    if DRY_RUN:
        return dry_run()
    state = load_state()
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and not state.get("timer_confirmed"):
        # First run started by GitHub's own timer: tell the owner once that hands-free mode is live.
        send_alert("quiet", "The automatic timer is running. New TikTok posts will now be copied without anyone starting it.")
        state["timer_confirmed"] = int(time.time())
        save_state(state, "timer confirmed")
    follow_up_loud(state)
    ids = list_post_ids()

    if not state["baseline_done"]:
        # First real run: everything already on TikTok is marked as old, never reposted.
        for i in ids:
            state["posts"][i] = {"status": "existing_before_setup"}
        state["baseline_done"] = True
        state["baseline_time"] = int(time.time())
        save_state(state, "baseline: existing posts will not be reposted")
        log(f"Baseline saved. {len(ids)} existing posts ignored. New posts from now on get copied.")
        return

    if FORCE_POST_ID:
        # Run by hand for one specific post (used for testing, or to finish a post that failed).
        log("Processing by request:", FORCE_POST_ID)
        post = pull_post(FORCE_POST_ID)
        ok, problems, note = process(FORCE_POST_ID, post, state)
        label = post["caption"][:40].strip()
        if problems:
            up = f" Up on: {', '.join(ok)}." if ok else " Nothing was posted."
            line = f'"{label}...": ' + "; ".join(problems) + "." + up
            send_alert("loud", line)
            state["loud"] = {"time": int(time.time()), "line": line[:300]}
        else:
            state["loud"] = None  # the problem that alert was about is resolved
            send_alert("quiet", success_line(post, ok, note))
        save_state(state, f"manual run {FORCE_POST_ID}")
        return

    loud_lines = []
    for i, e in state["posts"].items():
        if e.get("status") == "in_progress":  # a previous run died mid-post: never auto-retry
            e["status"] = "needs_attention"
            where = ", ".join(NAMES[k] for k in e.get("done", {})) or "nowhere yet"
            loud_lines.append(f"A run stopped halfway on TikTok post {i} (up on: {where}); not retried, to avoid doubles")

    good, notes = 0, []
    for post_id in reversed([i for i in ids if i not in state["posts"]]):  # oldest first
        try:
            post = pull_post(post_id)
            if time.time() - post["age"] < state.get("baseline_time", 0):
                # posted before this was set up (e.g. it surfaced after a newer post was deleted)
                state["posts"][post_id] = {"status": "existing_before_setup"}
                continue
            if post["age"] < MIN_AGE or (not post["has_1080"] and post["age"] < HD_WAIT):
                log(post_id, "is too new, will pick it up on a later run")
                continue
            log("Processing", post_id)
            ok, problems, note = process(post_id, post, state)
        except Exception as e:
            log("FAILED", post_id, e if isinstance(e, StepError) else traceback.format_exc()[-800:])
            state["posts"].setdefault(post_id, {})["status"] = "needs_attention"
            reason = str(e) if isinstance(e, StepError) else type(e).__name__
            loud_lines.append(f"TikTok post {post_id} was not copied: {scrub(reason)[:150]}")
            continue
        label = post["caption"][:40].strip()
        if problems:
            up = f" Up on: {', '.join(ok)}." if ok else " Nothing was posted."
            loud_lines.append(f'"{label}...": ' + "; ".join(problems) + "." + up)
        else:
            good += 1
            notes.append(success_line(post, ok, note))

    if loud_lines:
        line = " | ".join(loud_lines)
        if good:
            line += f" | {good} other post(s) went up everywhere."
        send_alert("loud", line)
        state["loud"] = {"time": int(time.time()), "line": line[:300]}
    elif good:
        send_alert("quiet", notes[0] if good == 1 else f"{good} TikTok posts went up: " + " ".join(notes))
    save_state(state, "run complete")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log("RUN FAILED:", exc if isinstance(exc, StepError) else traceback.format_exc()[-1500:])
        if not DRY_RUN:
            try:
                st = load_state()
                # one loud alert per outage, not one every 10 minutes
                if not st.get("loud"):
                    reason = str(exc) if isinstance(exc, StepError) else type(exc).__name__
                    line = f"The cross-post check itself is failing: {scrub(reason)[:200]}"
                    send_alert("loud", line)
                    st["loud"] = {"time": int(time.time()), "line": line}
                    save_state(st, "run failed")
            except Exception:
                log("could not send failure alert")
        sys.exit(1)
