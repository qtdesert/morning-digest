"""Copy one newsletter's sections into the digest, word for word.

Which newsletter, and the headings that mark its sections, come from the private
settings (digest.verbatim): the opening piece, a news section with promos removed,
and a closing one-paragraph section are kept; other sections, links and legal
notices are dropped.
"""
import datetime as dt
import os
import html
import re
import unicodedata

from bs4 import BeautifulSoup

import settings

V = settings.get("digest", "verbatim", default={}) or {}
M = V.get("markers", {})
SENDER = V.get("sender", "")
FR = V.get("color", "#76604d")
CREAM = V.get("background", "#f6f4ef")
SANS = "-apple-system,'Helvetica Neue',Helvetica,Arial,sans-serif"
P = f"font-family:{SANS};font-size:16px;line-height:1.5;margin:0 0 8px;color:#17181b"
LI = f"font-family:{SANS};font-size:16px;line-height:1.45;margin:0 0 4px;color:#17181b"


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s.replace("’", "'")).strip().upper()


def is_caps(line):
    letters = [c for c in line if c.isalpha()]
    return len(letters) >= 3 and line == line.upper()


def find(lines, prefix, start=0):
    p = norm(prefix)
    for i in range(start, len(lines)):
        if norm(lines[i]).startswith(p):
            return i
    return None


def blocks(lines):
    """Split into sub-items, each starting at an ALL-CAPS heading line."""
    out, cur = [], None
    for ln in lines:
        if is_caps(ln):
            cur = {"head": ln, "body": []}
            out.append(cur)
        elif cur is None:
            cur = {"head": None, "body": [ln]}
            out.append(cur)
        else:
            cur["body"].append(ln)
    return out


def clean(lines):
    keep = []
    for ln in lines:
        if ln.startswith("http") or ln.startswith(">>") or any(norm(ln).startswith(norm(x)) for x in M.get("skip", [])):
            continue
        keep.append(ln)
    return keep


def extract(text, focus_title):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not M:
        return None
    a = find(lines, M["news"])
    if a is None:
        return None
    # The title also appears in the preheader at the very top: use its last occurrence before "À part ça".
    t, k = None, find(lines, focus_title)
    while k is not None and k < a:
        t, k = k, find(lines, focus_title, k + 1)
    if t is None:
        return None
    nxt = [i for i in [find(lines, h, a) for h in M.get("drop", [])] + [find(lines, M["closing"], a)] if i is not None]
    a_end = min(nxt) if nxt else len(lines)
    o = find(lines, M["closing"], a)
    o_end = len(lines)
    for marker in M.get("end", []):
        k = find(lines, marker, o or a)
        if k is not None:
            o_end = min(o_end, k)
    def promo(b):
        t = norm(" ".join([b["head"] or ""] + b["body"]))
        return (any(w in t for w in V.get("promo_words", []))
                or len(" ".join(b["body"])) < 40)
    apart = [b for b in blocks(clean(lines[a + 1:a_end])) if not promo(b)]
    osf = " ".join(clean(lines[o + 1:o_end])) if o is not None else ""
    return {"title": lines[t], "focus": blocks(clean(lines[t + 1:a])), "apart": apart,
            "osf": [s.strip() for s in osf.split(" ; ") if s.strip() and not any(x.lower() in s.lower() for x in M.get("end", []))]}


def _block(b):
    """His ALL-CAPS heading in brown with a left bar; when his sentence runs on from it, the text follows below."""
    e = html.escape
    out = []
    if b["head"]:
        out.append(f'<p style="font-family:{SANS};font-size:16px;font-weight:bold;color:{FR};'
                   f'border-left:4px solid {FR};padding-left:8px;margin:14px 0 4px">{e(b["head"])}</p>')
    if b["body"]:
        out.append(f'<p style="{P}">{e(" ".join(b["body"]))}</p>')
    return out


def to_html(d, markets_md=""):
    e = html.escape
    band = (f"font-family:{SANS};font-size:18px;font-weight:bold;line-height:1.25;color:#ffffff;"
            f"background:{FR};text-align:center;padding:10px 14px;margin:14px 0 0")
    out = [f'<p style="{band}">{e(d["title"])}</p>',
           f'<div style="background:{CREAM};padding:12px 16px 4px;margin:0 0 6px">']
    first = d["focus"][0] if d["focus"] and not d["focus"][0]["head"] else None
    if first:
        out.append(f'<p style="{P}">{e(" ".join(first["body"]))}</p>')
    out.append("</div>")
    for b in d["focus"][1 if first else 0:]:
        out += _block(b)
    if d["apart"]:
        out.append(f'<p style="{band}">{e(V.get("news_title", ""))}</p>')
        for b in d["apart"]:
            out += _block(b)
    if markets_md:
        out.append(markets_md)
    if d["osf"]:
        out.append(f'<p style="{band}">{e(V.get("closing_title", ""))}</p>'
                   f'<div style="background:{CREAM};padding:12px 16px 4px;margin:0 0 6px">'
                   f'<p style="{P}">{e(" ; ".join(d["osf"]))}</p></div>')
    return "\n".join(out)


def fetch_text(j, hours=30):
    hours = int(os.environ.get("FIO_HOURS") or hours)
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not SENDER:
        return None
    ids = j.query({"from": SENDER, "after": since, "subject": V.get("subject", "")})
    for e in j.get_emails(ids, html=True):
        soup = BeautifulSoup(j.body(e, "html"), "html.parser")
        for br in soup.find_all("br"):
            br.replace_with("\n")
        return soup.get_text("\n")
    return None
