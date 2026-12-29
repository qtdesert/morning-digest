"""Step 3: turn Claude's markdown draft into the HTML newsletter and send it.

The 7am Claude task saves the digest as a Fastmail draft whose subject starts with
"Morning Digest —"; its plain-text part is the markdown. This script renders it
with the newspaper template, sends it to the account owner, and deletes the draft.
"""
import argparse
import json
import re
import datetime as dt
import pathlib
import sys
import time
import unicodedata

import markdown
from bs4 import BeautifulSoup

import html as htmlmod

import settings
import verbatim
from jmap import USING, Jmap

FIO = re.compile(r"^[ \t]*\{\{[A-Z]+:[ \t]*(.+?)[ \t]*(?:\|[ \t]*MARKETS:[ \t]*(.+?))?[ \t]*\}\}[ \t]*$", re.M)

PREFIX = "Morning Digest —"
HERE = pathlib.Path(__file__).parent

INK, MUTE, LINE, ACC, SOFT, FR, FRSOFT = "#17181b", "#5d6068", "#e3e1dc", "#a3122a", "#f2f4f7", "#76604d", "#f6f4ef"
SERIF = "Georgia,'Times New Roman',serif"
SANS = "-apple-system,'Helvetica Neue',Helvetica,Arial,sans-serif"
STYLES = {
    "h1": f"font-family:{SERIF};font-size:38px;line-height:1.1;margin:0 0 6px;color:{INK}",
    "h2": f"font-family:{SERIF};font-size:30px;line-height:1.15;margin:34px 0 12px;padding-top:12px;border-top:3px solid {INK};color:{INK}",
    "h3": f"font-family:{SERIF};font-size:22px;line-height:1.2;margin:22px 0 8px;color:{INK}",
    "p": f"font-family:{SANS};font-size:17px;line-height:1.6;margin:0 0 14px;color:{INK}",
    "li": f"font-family:{SANS};font-size:17px;line-height:1.6;margin:0;padding:11px 0;border-bottom:1px solid {LINE};color:{INK}",
    "ul": "list-style:none;padding:0;margin:0 0 14px",
    "ol": "padding-left:22px;margin:0 0 14px",
    "a": f"color:{INK};text-decoration:underline;text-decoration-color:{ACC}",
    "img": "display:block;width:100%;max-width:640px;height:auto;border-radius:8px;margin:0",
    "hr": f"border:0;border-top:1px solid {LINE};margin:24px 0",
    "em": f"color:{MUTE}",
    "table": f"border-collapse:collapse;width:100%;font-family:{SANS};font-size:15px;margin:0 0 14px",
    "th": f"text-align:left;border-bottom:2px solid {INK};padding:6px 8px",
    "td": f"border-bottom:1px solid {LINE};padding:6px 8px",
    "blockquote": f"margin:16px 0;padding:14px 16px;border-left:3px solid {ACC};background:{SOFT};border-radius:8px",
}


SERIF = settings.get("digest", "serif_box", default={}) or {}
NYT_KEYS = tuple(SERIF.get("keys", []))
VB = settings.get("digest", "verbatim", default={}) or {}
VB_SECTION = (VB.get("section") or "\x00").lower()
NYT_SERIF = "Georgia,'Times New Roman',Times,serif"


def nyt_box(el, first, label):
    """Black-and-white newspaper look (for the sources listed in settings): serif type, rules, no tint."""
    el["style"] = ("margin:22px 0;padding:12px 0 4px;background:#ffffff;border:0;border-radius:0;"
                   "border-top:3px solid #000000;border-bottom:1px solid #000000")
    rest = label.split("·", 1)[1].strip() if "·" in label else ""
    name = SERIF.get("name", "")
    if name and name.lower() not in rest.lower():
        rest = f"{name} · {rest}" if rest else name
    first.string = rest
    first["style"] = f"font-family:{NYT_SERIF};font-size:14px;font-style:italic;font-weight:normal;color:#000000"
    for p in el.find_all(["p", "li"]):
        p["style"] = f"font-family:{NYT_SERIF};font-size:17px;line-height:1.55;margin:0 0 10px;color:#121212"
    for b in el.find_all("strong")[1:2]:  # the piece's title
        b["style"] = f"font-family:{NYT_SERIF};font-size:21px;font-weight:bold;color:#000000"
    for a in el.find_all("a"):
        a["style"] = "color:#326891;text-decoration:none"


def style(html):
    soup = BeautifulSoup(html, "html.parser")
    for hr in soup.find_all("hr"):  # h2 already draws its own rule
        nxt = hr.find_next_sibling()
        if nxt is not None and nxt.name == "h2":
            hr.decompose()
    for tag, css in STYLES.items():
        for el in soup.find_all(tag):
            el["style"] = css
    # The verbatim section in its own color; echo quotes and "Worth savoring" boxes.
    in_fr = False
    for el in soup.find_all(["h2", "blockquote"]):
        if el.name == "h2":
            head = el.get_text(strip=True).lower()
            in_fr = head.startswith(VB_SECTION)
            if head.startswith("à la une") or head.startswith("a la une"):
                # French front page: a thin blue-white-red rule instead of the black one.
                bar = BeautifulSoup(
                    '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
                    'style="margin:34px 0 0;border-collapse:collapse"><tr>'
                    '<td style="height:4px;background:#002654;width:33%"></td>'
                    f'<td style="height:4px;background:{LINE};width:34%"></td>'
                    '<td style="height:4px;background:#ce1126;width:33%"></td></tr></table>',
                    "html.parser")
                el.insert_before(bar)
                el["style"] = STYLES["h2"].replace(f"border-top:3px solid {INK}", "border-top:0").replace("margin:34px", "margin:8px")
            if in_fr:
                el["style"] = STYLES["h2"].replace(f"border-top:3px solid {INK}", f"border-top:3px solid {FR}")
            continue
        text = el.get_text(" ", strip=True)
        if VB.get("section") and text.lower().startswith(VB_SECTION) and text[len(VB_SECTION):].lstrip().startswith(":"):
            el["style"] = f"margin:10px 0 18px;padding:10px 14px;border-left:3px solid {FR};background:{FRSOFT};border-radius:8px"
        elif text.startswith("Vu de France"):
            el["style"] = "margin:10px 0 18px;padding:10px 14px;border-left:3px solid #002654;background:#f1f4f9;border-radius:8px"
        elif in_fr:
            el["style"] = STYLES["blockquote"].replace(ACC, FR).replace(SOFT, FRSOFT)
        for p in el.find_all(["p", "li"]):
            p["style"] = p["style"].replace("margin:0 0 14px", "margin:0 0 10px")
        first = el.find("strong")
        if first and first.get_text().lower().startswith(("worth savoring", "à savourer", "a savourer")):
            label = first.get_text()
            if not in_fr and any(k in label.lower() for k in NYT_KEYS):
                nyt_box(el, first, label)
            else:
                first["style"] = f"font-family:{SANS};font-size:13px;color:{FR if in_fr else ACC};text-transform:none"
    for li in soup.find_all("li"):  # loose lists wrap items in <p>: keep them tight
        for p in li.find_all("p"):
            p["style"] = p["style"].replace("margin:0 0 14px", "margin:0")
    for ul in soup.find_all("ul"):
        items = ul.find_all("li", recursive=False)
        if items:
            items[-1]["style"] = items[-1]["style"].replace(f"border-bottom:1px solid {LINE}", "border-bottom:0")
    for em in soup.find_all("em"):  # source tags like "(NYT)": small and muted, as in the web edition
        if em.get_text().strip().startswith("(") and em.find_parent("blockquote") is None:
            em["style"] = f"color:{MUTE};font-style:normal;font-size:14px"
            for a in em.find_all("a"):
                a["style"] = f"color:{MUTE};text-decoration:underline;text-decoration-color:{LINE}"
    captions(soup)
    for h2 in soup.find_all("h2"):
        name = h2.get_text(strip=True).lower()
        if name.startswith(("front page", "à la une", "a la une", "la une du monde")):
            front_layout(soup, h2)
    return str(soup)


def captions(soup):
    """Each photo gets its caption underneath, and sits close to the story below it, apart from the one above."""
    for img in soup.find_all("img"):
        holder = img.parent if img.parent and img.parent.name == "p" else img
        if holder.name == "p" and holder.get_text(strip=True):
            continue  # an image inside running text: leave it
        holder["style"] = f"margin:26px 0 0;font-size:0;line-height:0"
        alt = (img.get("alt") or "").strip()
        if alt:
            cap = soup.new_tag("p", style=f"font-family:{SANS};font-size:13px;line-height:1.4;margin:6px 0 12px;color:{MUTE}")
            cap.string = alt
            holder.insert_after(cap)


def front_layout(soup, h2):
    """Front pages: the lead story large, the next two side by side (they stack on phones)."""
    stories, cur = [], None
    for el in list(h2.find_next_siblings()):
        if el.name == "h2" or (el.name == "table" and el.find_next_sibling() is not None
                               and el.find_next_sibling().name == "h2"):
            break
        if el.name == "h3":
            if len(stories) == 3:
                break
            cur = [el]
            stories.append(cur)
        elif cur is not None:
            cur.append(el)
    for group in stories:  # rules between stories are replaced by the layout
        for el in [e for e in group if e.name == "hr"]:
            group.remove(el)
            el.decompose()
    if not stories:
        return
    lead = stories[0][0]
    lead["style"] = lead["style"].replace("font-size:22px", "font-size:31px").replace("margin:22px 0 8px", "margin:14px 0 10px")
    for el in stories[0][1:]:
        if el.name == "p" and "font-size:17px" in el.get("style", ""):
            el["style"] = el["style"].replace("font-size:17px", "font-size:18px")
    if len(stories) < 2:
        return
    row = soup.new_tag("div", style=f"font-size:0;margin:20px 0 6px;padding-top:6px;border-top:1px solid {LINE}")
    stories[1][0].insert_before(row)
    for i, group in enumerate(stories[1:3]):
        pad = "padding:0 22px 0 0" if i == 0 else "padding:0"
        col = soup.new_tag("div", style=f"display:inline-block;vertical-align:top;width:100%;max-width:319px;{pad};box-sizing:border-box")
        row.append(col)
        for el in group:
            col.append(el.extract())
        group[0]["style"] = group[0]["style"].replace("margin:22px 0 8px", "margin:14px 0 8px")
        for p in col.find_all("p"):
            if "font-size:17px" in p.get("style", ""):
                p["style"] = p["style"].replace("font-size:17px", "font-size:16px")


def verbatim_block(j, title, markets):
    mk = ""
    if markets:
        mk = (f'<p style="font-family:{SANS};font-size:16px;font-weight:bold;color:{FR};border-left:4px solid {FR};'
              f'padding-left:8px;margin:14px 0 4px">{htmlmod.escape(VB.get("markets_title", ""))}</p><p style="{verbatim.P}">{markets}</p>')
    text = verbatim.fetch_text(j) if j else None
    data = verbatim.extract(text, title) if text else None
    print("verbatim section:", "copied" if data else "not copied (email found: %s)" % bool(text))
    if not data:
        return (f'<p style="{STYLES["p"]}"><em>This section couldn\'t be copied today; '
                'it is in the Fastmail note.</em></p>' + mk)
    return verbatim.to_html(data, mk)


FIND = re.compile(r"\]\(find:([^)]+)\)")


def _norm(t):
    t = "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
    t = t.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return " ".join(t.lower().split())


STOP = set("the and for with from that this into over after about than their have will also more were been says said les des une pour dans avec sur par qui que est son ses aux pas plus".split())


def _stems(t):
    return {w[:5] for w in re.findall(r"[a-z0-9]{3,}", t) if w not in STOP}


def _keyword_hits(want, anchors):
    """Best link whose text (or, less strongly, its sentence) holds most of the given keywords."""
    words = _stems(want)
    if len(words) < 2:
        return []
    scored = []
    for t in anchors:
        in_text, in_ctx = words & _stems(t[0]), words & _stems(t[2])
        score = len(in_text) + 0.6 * len(in_ctx - in_text)
        if len(in_ctx | in_text) >= 2 and score / len(words) >= 0.6:
            scored.append((-score, len(t[0]), t))
    return [x[2] for x in sorted(scored, key=lambda x: (x[0], x[1]))]


def resolve_links(j, md_text, hours=40):
    """Turn [label](find:words) into the real link: the newsletter link whose text contains those words.

    Newsletter links are long tracking URLs that are easy to garble when copied by hand, so the
    digest can name a link by its words instead; this looks it up in the day's emails.
    """
    needles = FIND.findall(md_text)
    if not needles:
        return md_text
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    drafts = j.mailbox_id(role="drafts")
    anchors = []
    for e in j.get_emails(j.query({"after": since}, limit=300), html=True):
        if drafts in (e.get("mailboxIds") or {}):
            continue
        for a in BeautifulSoup(j.body(e, "html"), "html.parser").find_all("a", href=True):
            text = _norm(a.get_text(" ", strip=True))
            if text and a["href"].startswith("http") and not a.find("img"):
                block = a.find_parent(["p", "li", "td", "div", "h1", "h2", "h3"])
                ctx = _norm(block.get_text(" ", strip=True))[:500] if block else text
                anchors.append((text, a["href"], ctx))
    found = 0
    unresolved = []

    def sub(m):
        nonlocal found
        want = _norm(m.group(1))
        hits = sorted((t for t in anchors if want in t[0]), key=lambda t: len(t[0]))
        if not hits:  # close enough: most of the words, in any order (links often split a sentence)
            words = set(re.findall(r"\w{3,}", want))
            scored = []
            for t in anchors:
                have = set(re.findall(r"\w{3,}", t[0]))
                if words and len(words & have) / len(words) >= 0.7:
                    scored.append((-len(words & have) / len(words), len(t[0]), t))
            hits = [x[2] for x in sorted(scored)]
        if not hits:  # the words given include the link text plus a few words around it
            hits = sorted((t for t in anchors if len(t[0]) >= 12 and t[0] in want), key=lambda t: -len(t[0]))
        if not hits:  # keywords rather than the exact link text: score each link by its words and its sentence
            hits = _keyword_hits(want, anchors)
        if hits:
            found += 1
            return f"]({hits[0][1]})"
        unresolved.append(1)  # (words not printed: public logs)
        return "](#nolink)"
    md_text = FIND.sub(sub, md_text)
    # A "Read more" with nowhere to go is dropped; elsewhere keep the words, drop the dead link.
    md_text = re.sub(r"(?m)^[ \t>]*\[(?:Read more|Lire)[^\]]*\]\(#nolink\)[ \t]*$", "", md_text)
    md_text = re.sub(r"\[(?:Read more|Lire)[^\]]*\]\(#nolink\)", "", md_text)
    md_text = re.sub(r"\[([^\]]+)\]\(#nolink\)", r"\1", md_text)
    print(f"links resolved: {found}/{len(needles)}")
    return md_text


def build_html(md_text, subject, j=None, masthead="cid:masthead@digest"):
    if j is not None:
        md_text = resolve_links(j, md_text)
    m = FIO.search(md_text)
    block = None
    if m:
        block = verbatim_block(j, m.group(1), m.group(2) or "")
        md_text = FIO.sub("\n\nVERBATIM_BLOCK_HERE\n\n", md_text, count=1)
    # Keep each labelled box separate: markdown would merge back-to-back blockquotes into one.
    md_text = re.sub(r"(?m)^(> \*\*(?:Worth savoring|À savourer|" + re.escape(VB.get("section") or "Worth savoring") + "))", r"<!-- box -->\n\n\1", md_text)
    # "**Rugby · **" is not valid bold (space before the closing **): make it "**Rugby** · ".
    md_text = re.sub(r"(?m)^\*\*([^*\n]+?)\s*·\s*\*\*\s*", r"**\1** · ", md_text)
    body = style(markdown.markdown(md_text, extensions=["extra", "sane_lists"]))
    if block:
        body = re.sub(r"<p[^>]*>VERBATIM_BLOCK_HERE</p>", lambda _: block, body)
    tpl = (HERE / "template.html").read_text()
    return tpl.replace("{{TITLE}}", subject).replace("{{MASTHEAD}}", masthead).replace("{{BODY}}", body)


def apply_edits(md, edits):
    """Edits: {"replace": old, "with": new} | {"after": line_start, "insert": text}
    | {"section": "## Heading", "with": text} (replaces from that heading to the next "## ")."""
    lines_join = lambda ls: "\n".join(ls)
    for e in edits:
        if "replace" in e:
            if e["replace"] not in md:
                sys.exit(f"edit not applied, text not found: {e['replace'][:80]!r}")
            md = md.replace(e["replace"], e["with"], 1)
        elif "after" in e:
            ls = md.split("\n")
            i = next((k for k, l in enumerate(ls) if l.startswith(e["after"])), None)
            if i is None:
                sys.exit(f"edit not applied, line not found: {e['after'][:80]!r}")
            md = lines_join(ls[:i + 1] + ["", e["insert"]] + ls[i + 1:])
        elif "drop_lines" in e:  # remove lines matching a pattern (unless they also match "unless")
            pat, keep = re.compile(e["drop_lines"]), e.get("unless")
            kept = [l for l in md.split("\n") if not pat.search(l) or (keep and re.search(keep, l))]
            md = "\n".join(kept)
            md = re.sub(r"\n{3,}", "\n\n", md)
        elif "drop_block" in e:  # remove a "### " subsection up to the next heading
            ls = md.split("\n")
            i = next((k for k, l in enumerate(ls) if l.strip() == e["drop_block"]), None)
            if i is None:
                sys.exit(f"edit not applied, block not found: {e['drop_block']!r}")
            j2 = next((k for k in range(i + 1, len(ls)) if ls[k].startswith(("### ", "## "))), len(ls))
            md = lines_join(ls[:i] + ls[j2:])
        elif "section" in e:
            ls = md.split("\n")
            i = next((k for k, l in enumerate(ls) if l.strip() == e["section"]), None)
            if i is None:
                sys.exit(f"edit not applied, section not found: {e['section']!r}")
            j2 = next((k for k in range(i + 1, len(ls)) if ls[k].startswith("## ")), len(ls))
            while j2 > i + 1 and ls[j2 - 1].strip() in ("", "---"):
                j2 -= 1
            md = lines_join(ls[:i] + [e["with"].rstrip()] + ls[j2:])
    return md


def find_draft(j, max_age_h=16):
    drafts = j.mailbox_id(role="drafts")
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=max_age_h)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for e in j.get_emails(j.query({"inMailbox": drafts, "after": since}), html=False):
        if (e.get("subject") or "").startswith(PREFIX):
            return e
    return None


def send(j, subject, html, text):
    me = j.call("Identity/get", {"ids": None})["list"][0]
    drafts = j.mailbox_id(role="drafts")
    mast = j.upload((HERE / "masthead.png").read_bytes(), "image/png")
    calls = [
        ["Email/set", {"accountId": j.account_id, "create": {"d": {
            "mailboxIds": {drafts: True},
            "keywords": {"$draft": True, "$seen": True},
            "from": [{"email": me["email"], "name": "The Morning Digest"}],
            "to": [{"email": me["email"]}],
            "subject": subject,
            "bodyValues": {"h": {"value": html}, "t": {"value": text}},
            # The masthead travels inside the email, so it shows even with remote images blocked.
            "bodyStructure": {"type": "multipart/alternative", "subParts": [
                {"partId": "t", "type": "text/plain"},
                {"type": "multipart/related", "subParts": [
                    {"partId": "h", "type": "text/html"},
                    {"blobId": mast, "type": "image/png", "cid": "masthead@digest",
                     "disposition": "inline", "name": "masthead.png"}]}]},
        }}}, "0"],
        ["EmailSubmission/set", {"accountId": j.account_id, "create": {"s": {
            "identityId": me["id"], "emailId": "#d"}},
            "onSuccessDestroyEmail": ["#s"]}, "1"],
    ]
    out = j._request(j.api_url, {"using": USING, "methodCalls": calls})
    for name, res, _ in out["methodResponses"]:
        if name == "error" or res.get("notCreated"):
            raise RuntimeError(f"send failed: {name} {res}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", type=int, default=0, help="minutes to keep polling for the draft")
    ap.add_argument("--file", help="render a local markdown file to out.html instead (no Fastmail)")
    ap.add_argument("--send-file", help="render and send a markdown file from the repo instead of the draft")
    ap.add_argument("--subject", help="subject for --send-file / --base-subject")
    ap.add_argument("--base-subject", help="subject of an edition already sent, to update with --edits")
    ap.add_argument("--edits", help="JSON list of edits for --base-subject")
    ap.add_argument("--draft-subject", help="send the draft with exactly this subject (tests), as --subject")
    args = ap.parse_args()

    if args.file:
        md = pathlib.Path(args.file).read_text()
        pathlib.Path("out.html").write_text(build_html(md, "The Morning Digest (preview)", masthead=(HERE / "masthead.png").resolve().as_uri()))
        print("wrote out.html")
        return

    j = Jmap()
    if args.base_subject:  # update an edition already sent: take its markdown, apply edits, send again
        ids = j.query({"subject": args.base_subject}, limit=5)
        sent = [e for e in j.get_emails(ids, html=False) if (e.get("subject") or "") == args.base_subject]
        if not sent:
            sys.exit(f"no sent email with subject {args.base_subject!r}")
        md = apply_edits(j.body(sent[0], "text"), json.loads(pathlib.Path(args.edits).read_text()))
        pathlib.Path("edited.md").write_text(md)
        subject = args.subject or args.base_subject
        send(j, subject, build_html(md, subject, j), md)
        print("sent", subject)
        return
    if args.send_file:  # re-send a saved edition from the repo (tests, corrections)
        md = pathlib.Path(args.send_file).read_text()
        title = next((l[2:].strip() for l in md.splitlines() if l.startswith("# ")), "The Morning Digest")
        subject = args.subject or title
        send(j, subject, build_html(md, subject, j), md)
        print("sent", subject)
        return
    if args.draft_subject:  # a test draft, kept apart from the daily "Morning Digest —" ones
        drafts = j.mailbox_id(role="drafts")
        hit = [e for e in j.get_emails(j.query({"inMailbox": drafts}, limit=50), html=False)
               if (e.get("subject") or "") == args.draft_subject]
        if not hit:
            sys.exit(f"no draft {args.draft_subject!r}")
        md = j.body(hit[0], "text")
        subject = args.subject or args.draft_subject
        send(j, subject, build_html(md, subject, j), md)
        j.call("Email/set", {"destroy": [hit[0]["id"]]})
        print("sent", subject)
        return
    try:
        daily(j, args)
    finally:
        send_tests(j)


def send_tests(j):
    """One-off test editions (drafts titled "Test digest …") go out with the daily run or the catch-up."""
    drafts = j.mailbox_id(role="drafts")
    for e in j.get_emails(j.query({"inMailbox": drafts}, limit=50), html=False):
        title = e.get("subject") or ""
        if title.startswith("Test digest"):
            md = j.body(e, "text")
            subject = "Test · " + title[len("Test digest"):].strip()
            send(j, subject, build_html(md, subject, j), md)
            j.call("Email/set", {"destroy": [e["id"]]})
            print("sent test", subject)


def daily(j, args):
    deadline = time.time() + args.wait * 60
    draft = find_draft(j)
    while draft is None and time.time() < deadline:
        time.sleep(120)
        draft = find_draft(j)
    if draft is None:
        print("No digest draft found; the Fastmail note is the backup for today.")
        return

    md = j.body(draft, "text")
    subject = draft["subject"].replace(PREFIX, "The Morning Digest —", 1)
    send(j, subject, build_html(md, subject, j), md)
    j.call("Email/set", {"destroy": [draft["id"]]})
    print(f"Sent: {subject}")


if __name__ == "__main__":
    main()
