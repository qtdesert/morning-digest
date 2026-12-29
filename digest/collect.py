"""Step 1: index the images of the last day's newsletters.

For each newsletter in the source labels, write a small plain-text "image index"
email into the "Digest Sources" mailbox: every real image (not pixels, logos,
ads or icons) with its caption and URL. The Claude task reads those emails
through the Fastmail connector (which only exposes text) to pick images.
"""
import argparse
import datetime as dt
import re
from urllib.parse import urlparse

import io
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from bs4 import BeautifulSoup, Comment
from PIL import Image

from jmap import Jmap

import settings

SKIP_EXTRA = tuple(settings.get("digest", "image_skip", default=[]))  # newsletter-specific ad/tracker hosts

SOURCE_LABELS = settings.get("digest", "source_labels", default=[])
INDEX_MAILBOX = settings.get("digest", "index_mailbox", default="Digest Sources")
KEEP_DAYS = 4

SKIP_HOSTS = ("liadm.com", "doubleclick.net", "googlesyndication.com", "list-manage.com", "google-analytics.com",
              "sailthru.com", "facebook.com", "twitter.com", "x.com", "instagram.com", "linkedin.com")
SKIP_WORDS = ("logo", "icon", "pixel", "spacer", "beacon", "track", "open.", "/open", "adchoices",
              "headshot", "avatar", "badge", "button", "social", "sponsor", "advert", "banner",
              "share on", "96x96", "/imp?")
SKIP_ALTS = ("ad", "twitter", "facebook", "linkedin", "instagram", "youtube", "tiktok", "whatsapp")


def _num(v):
    m = re.match(r"\s*(\d+)", str(v or ""))
    return int(m.group(1)) if m else None


def _caption(img):
    """alt text plus the first bit of text that follows the image (credits, captions)."""
    alt = (img.get("alt") or "").strip()
    nxt = ""
    node = img
    for _ in range(6):
        node = node.find_next(string=True)
        if node is None:
            break
        if isinstance(node, Comment):
            continue
        t = " ".join(node.split())
        if len(t) > 3:
            nxt = t
            break
    cap = alt if alt and alt.lower() not in ("alt", "image", "article image") else ""
    if nxt and nxt not in cap:
        cap = f"{cap} — {nxt}" if cap else nxt
    return cap[:300]


def extract_images(html):
    soup = BeautifulSoup(html, "html.parser")
    seen, out = set(), []
    for img in soup.find_all("img"):
        src = (img.get("src") or "").strip()
        if not src.startswith("http") or src in seen:
            continue
        host = urlparse(src).netloc.lower()
        low = (src + " " + (img.get("alt") or "")).lower()
        w, h = _num(img.get("width")), _num(img.get("height"))
        if any(host.endswith(s) for s in SKIP_HOSTS) or any(s in low for s in SKIP_WORDS + SKIP_EXTRA):
            continue
        if (img.get("alt") or "").strip().lower() in SKIP_ALTS:
            continue
        if (w is not None and w < 120) or (h is not None and h < 80):
            continue
        if "display:none" in (img.get("style") or "").replace(" ", ""):
            continue
        seen.add(src)
        link = img.find_parent("a")
        href = link.get("href") if link else ""
        caption = _caption(img)
        if href:
            # The headline of the article the image links to beats nearby text
            # (in the Revue de presse, the photo sits next to the following story).
            for a in soup.find_all("a", href=href):
                t = " ".join(a.get_text(" ", strip=True).split())
                if len(t) > 25 and not a.find("img"):
                    caption = (img.get("alt") or "").strip() + (" — " if img.get("alt") else "") + t
                    break
        out.append({"src": src, "caption": caption, "link": href})
    return out


MIN_WIDTH = 480  # narrower images look blurry once stretched to the email's 640px column


def image_size(url):
    """Real pixel size of an image (newsletters often serve small thumbnails), or None if unknown."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = r.read(3_000_000)
        return Image.open(io.BytesIO(data)).size
    except Exception:
        return None


def keep_sharp(imgs):
    with ThreadPoolExecutor(8) as pool:
        sizes = list(pool.map(lambda im: image_size(im["src"]), imgs))
    out = []
    for im, size in zip(imgs, sizes):
        if size and size[0] < MIN_WIDTH:
            continue
        im["size"] = f"{size[0]}x{size[1]}" if size else "unknown"
        out.append(im)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=26)
    ap.add_argument("--rebuild", action="store_true", help="redo the indexes of this window (after changing the rules)")
    args = ap.parse_args()

    j = Jmap()
    boxes = {mb["name"]: mb["id"] for mb in j.mailboxes()}
    src_ids = [boxes[n] for n in SOURCE_LABELS if n in boxes]
    index_box = j.mailbox_id(name=INDEX_MAILBOX, create=True)
    me = j.call("Identity/get", {"ids": None})["list"][0]["email"]

    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=args.hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ids = j.query({"operator": "AND", "conditions": [
        {"after": since},
        {"operator": "OR", "conditions": [{"inMailbox": b} for b in src_ids]},
    ]})
    emails = j.get_emails(ids, html=True)

    # Skip newsletters already indexed (re-runs).
    existing = [e for e in j.get_emails(j.query({"inMailbox": index_box, "after": since}), html=False)
                if (e.get("subject") or "").startswith("IMG · ")]  # the mailbox also holds settings and state
    if args.rebuild and existing:
        j.call("Email/set", {"destroy": [e["id"] for e in existing]})
        existing = []
    done = {e["subject"] for e in existing}

    created = 0
    for e in emails:
        title = f"IMG · {e['subject']}"
        if title in done or e["subject"].startswith("The Morning Digest"):
            continue
        imgs = keep_sharp(extract_images(j.body(e, "html")))
        sender = (e.get("from") or [{}])[0]
        lines = [f"Image index for: {e['subject']}",
                 f"From: {sender.get('name') or ''} <{sender.get('email') or ''}>",
                 f"Received: {e['receivedAt']}", f"Email id: {e['id']}", ""]
        if not imgs:
            lines.append("(no usable images)")
        for n, im in enumerate(imgs, 1):
            lines += [f"{n}. {im['caption'] or '(no caption)'}", f"   IMAGE: {im['src']}", f"   SIZE: {im['size']}"]
            if im["link"]:
                lines.append(f"   LINKS TO: {im['link']}")
        j.call("Email/set", {"create": {"i": {
            "mailboxIds": {index_box: True},
            "keywords": {"$seen": True},
            "from": [{"email": me, "name": "Morning Digest bot"}],
            "to": [{"email": me}],
            "subject": title,
            "bodyValues": {"t": {"value": "\n".join(lines)}},
            "textBody": [{"partId": "t", "type": "text/plain"}],
        }}})
        created += 1

    # Housekeeping: drop index emails older than KEEP_DAYS.
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale = [e["id"] for e in j.get_emails(j.query({"inMailbox": index_box, "before": old}), html=False)
             if (e.get("subject") or "").startswith("IMG · ")]
    if stale:
        j.call("Email/set", {"destroy": stale})
    print(f"{len(emails)} newsletters, {created} new image indexes, {len(stale)} old ones removed")


if __name__ == "__main__":
    main()
