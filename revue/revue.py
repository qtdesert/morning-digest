#!/usr/bin/env python3
"""Revue de presse: one daily email built from several newspapers' RSS feeds.

Fetches each source's feed, groups articles that cover the same story across
sources, skips anything already sent in a previous digest, and emails a single
catalog-style digest (headline, photo, summary, link).

Standard library only (Python 3.8+), so it runs on a Mac, a Synology NAS, or
any small server without installing packages.

Usage:
    python3 revue.py --config config.json                 # build and send
    python3 revue.py --config config.json --preview out.html  # build only, no send
"""

import argparse
import base64
import colorsys
import datetime as dt
import email.policy
import email.utils
import html
import json
import os
import re
import smtplib
import ssl
import sys
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from typing import Dict, List, Optional

LOGO_CID = "logo@revue-de-presse"
BANNER_CID = "entete@revue-de-presse"
USER_AGENT = "Mozilla/5.0 (compatible; revue-de-presse/1.0)"
UTC = dt.timezone.utc

# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class Article:
    source: str
    guid: str
    title: str
    link: str
    summary: str
    image: Optional[str]
    published: dt.datetime
    rank: int  # position in the feed (feeds are ordered by editorial priority)
    category: Optional[str] = None
    front: bool = True  # comes from a paper's front-page feed (not a section feed)
    feed_category: Optional[str] = None  # category declared by the section feed it came from
    tag: Optional[str] = None  # small label shown above a story (campaign stories at the top)
    tokens: set = field(default_factory=set)
    title_tokens: set = field(default_factory=set)


@dataclass
class FeedResult:
    name: str
    articles: List[Article]
    error: Optional[str] = None
    cap: Optional[int] = None  # per-feed limit, overrides max_items_per_source


# --------------------------------------------------------------------------
# Feed fetching and parsing
# --------------------------------------------------------------------------


def fetch(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def child(el: ET.Element, name: str) -> Optional[ET.Element]:
    for c in el:
        if localname(c.tag) == name:
            return c
    return None


def child_text(el: ET.Element, *names: str) -> str:
    for name in names:
        c = child(el, name)
        if c is not None and (c.text or "").strip():
            return c.text.strip()
    return ""


def strip_html(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def find_image(item: ET.Element) -> Optional[str]:
    # media:content / media:thumbnail (any media namespace), then enclosure.
    for c in item.iter():
        name = localname(c.tag)
        url = c.get("url")
        if not url:
            continue
        if name == "thumbnail":
            return url
        kind = (c.get("medium") or c.get("type") or "").lower()
        if name in ("content", "enclosure") and not kind.startswith(("video", "audio")):
            # Some feeds give no medium/type and extension-less image URLs: accept them.
            if kind.startswith("image") or not re.search(r"\.(mp4|mp3|m4a|webm|pdf)(\?|$)", url, re.I):
                return url
    # Fallback: first <img> inside the description or content:encoded.
    for name in ("encoded", "description", "content", "summary"):
        c = child(item, name)
        if c is not None and c.text:
            m = re.search(r'<img[^>]+src="([^"]+)"', c.text)
            if m:
                return html.unescape(m.group(1))
    return None


def parse_date(value: str) -> Optional[dt.datetime]:
    if not value:
        return None
    try:
        d = email.utils.parsedate_to_datetime(value)  # RSS (RFC 822)
    except (TypeError, ValueError):
        try:
            d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))  # Atom
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def parse_feed(data: bytes, source: str) -> List[Article]:
    root = ET.fromstring(data)
    is_atom = localname(root.tag) == "feed"
    entries = [e for e in root.iter() if localname(e.tag) == ("entry" if is_atom else "item")]
    now = dt.datetime.now(UTC)
    articles = []
    for rank, e in enumerate(entries):
        title = strip_html(child_text(e, "title"))
        if is_atom:
            link_el = next(
                (c for c in e if localname(c.tag) == "link" and c.get("rel", "alternate") == "alternate"),
                None,
            )
            link = link_el.get("href", "") if link_el is not None else ""
            summary = child_text(e, "summary", "content")
            published = parse_date(child_text(e, "published", "updated"))
        else:
            link = child_text(e, "link")
            summary = child_text(e, "description", "encoded")
            published = parse_date(child_text(e, "pubDate", "date"))
        if not title or not link:
            continue
        guid = child_text(e, "guid", "id") or link
        articles.append(
            Article(
                source=source,
                guid=guid,
                title=title,
                link=link,
                summary=strip_html(summary),
                image=find_image(e),
                published=published or now,
                rank=rank,
            )
        )
    return articles


def load_sources(sources: List[dict]) -> List[FeedResult]:
    results = []
    for s in sources:
        if s.get("enabled", True) is False:
            continue
        try:
            arts = parse_feed(fetch(s["url"]), s["name"])
            for a in arts:
                a.front = not s.get("section")
                a.feed_category = s.get("category")
            results.append(FeedResult(s["name"], arts, cap=s.get("max_items")))
        except Exception as exc:  # one broken feed must not kill the digest
            label = f'{s["name"]} ({s["section"]})' if s.get("section") else s["name"]
            results.append(FeedResult(label, [], error=describe_error(exc), cap=s.get("max_items")))
    return results


def describe_error(exc: Exception) -> str:
    if hasattr(exc, "code"):
        return f"erreur HTTP {exc.code}"
    if isinstance(exc, ET.ParseError):
        return "flux illisible (XML invalide)"
    return "flux inaccessible"


# --------------------------------------------------------------------------
# Story grouping across sources
# --------------------------------------------------------------------------

STOPWORDS = set(
    """
    le la les un une des du de d l et ou en au aux a ce ces cet cette son sa ses
    leur leurs pour par sur dans avec sans sous plus moins que qui quoi dont est
    sont ete etre avoir ont il elle ils elles on nous vous se ne pas mais comme
    apres avant entre vers chez contre selon lors tout tous toute toutes fait faire
    dit va encore deja aussi tres bien ans an jour jours direct suivez ce que sait
    face fin mis met entre peut doit veut nouvel nouvelle nouveau nouveaux deux trois
    """.split()
)


def tokenize(text: str) -> set:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    tokens = set()
    for w in re.findall(r"[a-z0-9]+", text):
        if len(w) < 3 or w in STOPWORDS:
            continue
        if len(w) > 4 and w[-1] in "sx":  # crude plural folding
            w = w[:-1]
        if not w.isdigit():
            w = w[:5]  # prefix stemming: lycées/lycéens, présente/présentation
        tokens.add(SYNONYMS.get(w, w))
    return tokens


SYNONYMS = {"blocu": "bloca"}  # blocus / blocage


def kicker_tokens(title: str) -> set:
    """Tokens of the topic label papers put before ' : ' (e.g. 'Blocage des lycées : ...')."""
    t = re.sub(r"^\s*en direct\s*[-,:–]*\s*", "", title, flags=re.I)
    if " : " not in t:
        return set()
    head = t.split(" : ", 1)[0]
    if len(head.split()) > 6:
        return set()
    return {w for w in tokenize(head) if not w.isdigit()}


def same_story(a: Article, b: Article) -> bool:
    shared_title = {t for t in a.title_tokens & b.title_tokens if not t.isdigit()}
    shared_all = {t for t in a.tokens & b.tokens if not t.isdigit()}
    smaller = min(len(a.title_tokens), len(b.title_tokens)) or 1
    if len(shared_title) >= 2 and (len(shared_title) / smaller >= 0.5 or len(shared_all) >= 4):
        return True
    ka, kb = kicker_tokens(a.title), kicker_tokens(b.title)
    if len(ka) >= 2 and ka == kb:  # same topic label, e.g. "Blocage des lycées : ..."
        return True
    union = a.tokens | b.tokens or {""}
    return len(shared_title) >= 1 and len(shared_all) >= 5 and len(shared_all) / len(union) >= 0.2


def group_stories(articles: List[Article]) -> List[List[Article]]:
    for a in articles:
        a.title_tokens = tokenize(a.title)
        a.tokens = a.title_tokens | tokenize(" ".join(a.summary.split()[:40]))
    # Greedy clustering, most important articles first. An article joins a story
    # only if it matches at least half of that story's articles, so one article
    # resembling two different stories cannot chain them together.
    order = sorted(articles, key=lambda a: a.rank)
    clusters: List[List[Article]] = []
    for a in order:
        best, best_hits = None, 0
        for c in clusters:
            hits = sum(1 for x in c if same_story(a, x))
            if hits and hits * 2 >= len(c) and hits > best_hits:
                best, best_hits = c, hits
        if best is not None:
            best.append(a)
        else:
            clusters.append([a])
    return clusters


# --------------------------------------------------------------------------
# Categories, from the section name in the article's URL
# --------------------------------------------------------------------------

# Display order. The lighter sections close the digest; "Autres" goes just before them.
# Section words found in article addresses, per category. The real lists, tuned to the
# papers read, come from the private settings ("categories"); these are generic defaults.
DEFAULT_CATEGORIES = [
    ("Politique", ["politique", "elections"]),
    ("International", ["international", "europe", "afrique", "asie"]),
    ("Économie", ["economie", "entreprises", "finances"]),
    ("Société", ["societe", "justice", "faits-divers"]),
    ("Opinions", ["opinion", "opinions", "editoriaux"]),
    ("Environnement", ["environnement", "planete", "climat"]),
    ("Sport", ["sport", "sports", "football", "rugby"]),
    ("Santé", ["sante"]),
    ("Sciences et technologies", ["sciences", "tech"]),
    ("Culture", ["culture", "cinema", "musique", "livres"]),
]
OTHER = "Autres"
LIGHT = ("Régions", "Environnement", "Sport", "Santé", "Sciences et technologies", "Culture", "Magazine")


TECH_SECTIONS = {"tech", "high-tech"}  # overridden by settings ("tech_sections")
GAME_WORDS = re.compile(
    r"\bjeux? video\b|\bconsoles?\b|playstation|nintendo|xbox|\bgaming\b|\bgamers?\b|\bjoueurs?\b"
    r"|\bjeu (de |d )(course|role|aventure|combat|tir|strategie|plateforme|survie)\b"
)


def is_video_game(a: "Article") -> bool:
    """Some papers file video-game reviews in their tech section with AI and cybersecurity
    news; only the words of the article can tell them apart."""
    path = urllib.parse.urlparse(a.link).path.lower().split("/")
    if not TECH_SECTIONS & set(path):
        return False
    text = unicodedata.normalize("NFKD", f"{a.title} {a.summary}".lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).replace("'", " ").replace("’", " ")
    return bool(GAME_WORDS.search(text))


# Sites whose articles always go to one category (regional news, a paper's magazine or
# TV supplement). Set in the private settings: regional_sites, magazine_sites, culture_sites.
REGIONAL_SITES: tuple = ()
MAGAZINE_SITES: tuple = ()
CULTURE_SITES: tuple = ()


def configure(config: dict) -> None:
    """Apply the paper-specific lists from the private settings."""
    global REGIONAL_SITES, MAGAZINE_SITES, CULTURE_SITES, TECH_SECTIONS, DEFAULT_CATEGORIES
    REGIONAL_SITES = tuple(config.get("regional_sites", REGIONAL_SITES))
    MAGAZINE_SITES = tuple(config.get("magazine_sites", MAGAZINE_SITES))
    CULTURE_SITES = tuple(config.get("culture_sites", CULTURE_SITES))
    TECH_SECTIONS = set(config.get("tech_sections", TECH_SECTIONS))
    if config.get("categories"):
        DEFAULT_CATEGORIES = [(c, list(k)) for c, k in config["categories"]]


def category_of(url: str, rules) -> Optional[str]:
    if any(site in url.lower() for site in MAGAZINE_SITES) and "Magazine" in dict(rules):
        return "Magazine"
    if any(site in url.lower() for site in CULTURE_SITES) and "Culture" in dict(rules):
        return "Culture"
    host = urllib.parse.urlparse(url).netloc.lower()
    if any(site in host for site in REGIONAL_SITES) and "Régions" in dict(rules):
        return "Régions"
    path = urllib.parse.urlparse(url).path.lower()
    segments = [s for s in path.split("/") if s][:-1]  # last segment is the article slug
    # Opinion sections win even when nested (/opinion/politique/...).
    opinion = next((c for c, keys in rules if c == "Opinions"), None)
    if opinion and any(s in dict(rules)[opinion] for s in segments):
        return opinion
    # Most specific section first: /economie/tech/ is tech before economy.
    for s in reversed(segments):
        for cat, keys in rules:
            if s in keys:
                return cat
    return None

# --------------------------------------------------------------------------
# Selection: skip what was already sent, cap volume, order sections
# --------------------------------------------------------------------------


def load_state(path: Path) -> Dict[str, str]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path: Path, state: Dict[str, str], keep_days: int = 14) -> None:
    cutoff = dt.datetime.now(UTC) - dt.timedelta(days=keep_days)
    kept = {k: v for k, v in state.items() if dt.datetime.fromisoformat(v) >= cutoff}
    path.write_text(json.dumps(kept, indent=1), encoding="utf-8")


def link_key(url: str) -> str:
    """An article's address without its tracking parameters and anchor: a paper can give
    the same article with a different tracking anchor in each of its feeds."""
    u = urllib.parse.urlparse(url)
    return f"{u.netloc.lower().replace('www.', '')}{u.path}"


OPINION_MARKERS = re.compile(r"^\s*(TRIBUNE|CHRONIQUE|[ÉE]DITORIAL|BILLET|OPINION|POINT DE VUE)\b")


def is_opinion(a: "Article", config: dict) -> bool:
    """Opinion pieces wherever a paper filed them: an opinion section in the address
    (/opinion/…), a label opening the summary (« TRIBUNE - … »),
    an editorial title, or a columnist listed in config (opinion_authors)."""
    if category_of(a.link, DEFAULT_CATEGORIES) == "Opinions":
        return True
    if OPINION_MARKERS.match(a.summary or "") or a.title.lower().startswith(("l’éditorial", "l'éditorial")):
        return True
    title = _plain(a.title)
    return any(_plain(name) in title for name in config.get("opinion_authors", []))


def select(feeds: List[FeedResult], config: dict, seen: Dict[str, str]) -> List[Article]:
    cutoff = dt.datetime.now(UTC) - dt.timedelta(hours=config.get("lookback_hours", 30))
    cap = config.get("max_items_per_source", 15)
    chosen, kept = [], {}
    for f in feeds:
        skip = set(config.get("exclude_sections", []))
        drop_opinions = "Opinions" in config.get("hidden_categories", [])
        fresh = [a for a in f.articles
                 if a.guid not in seen and link_key(a.link) not in seen and a.published >= cutoff
                 and not skip & set(urllib.parse.urlparse(a.link).path.lower().split("/"))
                 and not (drop_opinions and is_opinion(a, config))]
        picked = []
        for a in sorted(fresh, key=lambda a: a.rank):
            first = kept.get(link_key(a.link))
            if first is not None:
                # Same article in two feeds of a paper (front page and a section):
                # keep one copy, but never lose a photo or summary only the other copy has.
                first.image = first.image or a.image
                first.summary = first.summary or a.summary
                first.feed_category = first.feed_category or a.feed_category
                continue
            if len(picked) < (f.cap or cap):
                picked.append(a)
                kept[link_key(a.link)] = a
        chosen.extend(picked)
    return chosen


# Sections in an article's address that always win over the section feed it came from:
# French papers keep foreign politics in International and opinion pieces apart.
STRONG_URL_CATEGORIES = ("International", "Opinions")


def article_category(a: Article, rules) -> Optional[str]:
    """The section in the article's own address decides. The section feed it came from
    is only a fallback when the address says nothing: a feed can list articles from
    other sections (an economy feed carrying general news, a mistyped feed address),
    and forcing its category on them misfiled health or protest news."""
    if is_video_game(a):
        return "Culture"
    return category_of(a.link, rules) or a.feed_category


def story_category(g: List[Article]) -> Optional[str]:
    """A story's category is the one most of its articles share; on a tie, the one of
    the article placed highest in its paper's feed. The lead article no longer decides
    alone: one article filed under Économie could pull a whole political story with it."""
    votes: Dict[str, int] = {}
    for a in g:
        if a.category:
            votes[a.category] = votes.get(a.category, 0) + 1
    if not votes:
        return None
    top = max(votes.values())
    tied = {c for c, n in votes.items() if n == top}
    return min((a for a in g if a.category in tied), key=lambda a: a.rank).category


TOP = "À la une"


def order_stories(groups: List[List[Article]], source_order: List[str], rules, top_n: int = 0,
                  campaign: Optional[dict] = None, max_per_category: int = 0,
                  category_limits: Optional[Dict[str, int]] = None,
                  hidden: Optional[List[str]] = None):
    """Return [(category, [groups])] in category order; within a category, stories
    covered by several papers first, then each paper's own stories by feed rank."""
    # A paper can have several feeds: its priority is its FIRST position in the config.
    pos: Dict[str, int] = {}
    for i, name in enumerate(source_order):
        pos.setdefault(name, i)
    by_cat: Dict[str, List[List[Article]]] = {}
    for g in groups:
        for a in g:
            a.category = article_category(a, rules)
        cat = story_category(g)
        # Lead article: one from the story's category, then photo, paper order, feed rank.
        g.sort(key=lambda a: (a.category != cat, a.image is None, pos.get(a.source, 99), a.rank))
        # Articles with an unknown section follow their story; alone, they go to "Autres".
        by_cat.setdefault(cat or OTHER, []).append(g)

    def key(g):
        n_sources = len({a.source for a in g})
        return (-min(n_sources, 2), -n_sources, min(a.rank for a in g), pos.get(g[0].source, 99))

    order = [c for c, _ in rules]
    first_light = next((i for i, c in enumerate(order) if c in LIGHT), len(order))
    order.insert(first_light, OTHER)
    sections = [(c, sorted(by_cat[c], key=key)) for c in order if c in by_cat]
    head = []
    if top_n:
        # "À la une": stories several papers cover first (the strongest signal of importance),
        # then the top of each paper's front page, taking turns between papers.
        all_groups = [g for _, gs in sections for g in gs]
        top = sorted((g for g in all_groups if len({a.source for a in g}) > 1), key=key)[:top_n]
        if len(top) < top_n:
            def front_rank(g):
                ranks = [a.rank for a in g if a.front]
                return min(ranks) if ranks else None
            rest = [g for g in all_groups if g not in top and front_rank(g) is not None]
            rest.sort(key=lambda g: (front_rank(g), pos.get(g[0].source, 99)))
            top += rest[: top_n - len(top)]
        head.append((TOP, top))
        chosen = {id(g) for g in top}
        sections = [(c, [g for g in gs if id(g) not in chosen]) for c, gs in sections]

    if campaign and head:
        # Campaign stories kept in "À la une" get a label, so the campaign reads as one thread.
        for g in head[0][1]:
            if is_campaign_story(g, campaign):
                g[0].tag = campaign.get("title", "Présidentielle")
    if campaign:
        # The campaign gets its own section, right after "À la une", gathering
        # every story about it whatever category it was filed under.
        def campaign_story(g):
            return is_campaign_story(g, campaign)
        picked = [g for _, gs in sections for g in gs if campaign_story(g)]
        # Stories covered by several papers first, then those about the main candidates.
        picked = sorted(picked, key=lambda g: (key(g)[0], not mentions_main_candidate(g, campaign), key(g)[1:]))
        # Campaign stories beyond the section's limit are dropped, not sent back to
        # their categories (they used to land in Politique or Autres).
        chosen = {id(g) for g in picked}
        picked = picked[: campaign.get("max_stories", 12)]
        if picked:
            head.append((campaign.get("title", "Présidentielle"), picked))
        sections = [(c, [g for g in gs if id(g) not in chosen]) for c, gs in sections]

    # Keep each category readable (after "À la une" and the campaign took their share):
    # stories covered by several papers first, then each paper's best-placed ones.
    # A category can have its own limit (category_limits), or be left out (hidden).
    limits = category_limits or {}
    sections = [(c, gs[: limits.get(c, max_per_category) or None]) for c, gs in sections
                if c not in (hidden or [])]
    return head + [(c, gs) for c, gs in sections if gs]


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " " + re.sub(r"[^a-z0-9]+", " ", text) + " "


def is_campaign(a: Article, campaign: dict) -> bool:
    """An article is about the campaign if its paper filed it in an election section,
    or if its title or summary names a candidate or the election itself. Proper names
    are far less ambiguous than ordinary words, which is why this is reliable enough."""
    path = urllib.parse.urlparse(a.link).path.lower().split("/")
    if set(campaign.get("sections", [])) & set(path):
        return True
    # Title only: a summary that mentions a candidate in passing (a lycée protest, a
    # parliamentary hearing) does not make the article about the campaign.
    title = _plain(a.title)
    if category_of(a.link, DEFAULT_CATEGORIES) == "International":
        # "Présidentielle au Brésil" is foreign news; only a French candidate's name counts.
        return any(_plain(t) in title for t in campaign_terms(campaign) if t not in campaign.get("terms", []))
    return any(_plain(term) in title for term in campaign_terms(campaign))


def is_campaign_story(g: List[Article], campaign: dict) -> bool:
    """More than half of the story's articles must be about the campaign. On a tie
    (one of two), the article its paper placed highest decides, so one campaign
    article cannot pull an unrelated one (a parliamentary hearing) into the section."""
    hits = [is_campaign(a, campaign) for a in g]
    if sum(hits) * 2 != len(g):
        return sum(hits) * 2 > len(g)
    return hits[min(range(len(g)), key=lambda i: g[i].rank)]


def campaign_terms(campaign: dict, main_only: bool = False) -> List[str]:
    """Candidates' full names and unambiguous surnames (aliases), plus general terms.
    Surnames that are also first names or common words (Bertrand, Royal, Faure...)
    are only matched as full names."""
    terms = [] if main_only else list(campaign.get("terms", []))
    for c in campaign.get("candidates", []):
        if main_only and not c.get("main"):
            continue
        terms += [c["name"]] + c.get("aliases", [])
    return terms


def mentions_main_candidate(g: List[Article], campaign: dict) -> bool:
    terms = [_plain(t) for t in campaign_terms(campaign, main_only=True)]
    return any(t in _plain(a.title) for a in g for t in terms)


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

DAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MONTHS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
          "août", "septembre", "octobre", "novembre", "décembre"]

SERIF = "Georgia, 'Iowan Old Style', 'Times New Roman', serif"
SANS = "-apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"
INK, MUTED, RULE, CANVAS, PAPER = "#111111", "#5F5F5F", "#E2E2E2", "#EFEFEF", "#FFFFFF"


MONTHS_SHORT = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.",
                "août", "sept.", "oct.", "nov.", "déc."]


def calendar(d: dt.date) -> str:
    return (f'<table role="presentation" cellpadding="0" cellspacing="0"><tr>'
            f'<td style="width:92px;text-align:center;border:2px solid {INK};border-radius:6px;">'
            f'<div style="background:{INK};color:#FFFFFF;font:bold 12px {SANS};letter-spacing:1px;'
            f'text-transform:uppercase;padding:5px 0;">{DAYS[d.weekday()][:3]}.</div>'
            f'<div style="font:bold 34px/1 {SERIF};color:{INK};padding:8px 0 3px;">{d.day}</div>'
            f'<div style="font:bold 12px/1.3 {SANS};color:{INK};text-transform:uppercase;padding:0 0 7px;">'
            f'{MONTHS_SHORT[d.month - 1]} {d.year}</div></td></tr></table>')


def french_date(d: dt.date) -> str:
    day = "1er" if d.day == 1 else str(d.day)
    return f"{DAYS[d.weekday()]} {day} {MONTHS[d.month - 1]} {d.year}"


def esc(s: str) -> str:
    return html.escape(s or "", quote=True)


def clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def source_label(name: str, colors: Dict[str, str], size: int = 12) -> str:
    return (f'<div style="font:600 {size}px {SANS};color:{colors.get(name, MUTED)};'
            f'margin:0 0 3px;">{esc(name)}</div>')


def story_tag(a: Article) -> str:
    if not a.tag:
        return ""
    return (f'<div style="display:inline-block;margin:0 0 8px;padding:3px 8px;background:{INK};color:#FFFFFF;'
            f'font:bold 11px {SANS};letter-spacing:1px;text-transform:uppercase;border-radius:3px;">{esc(a.tag)}</div>')


def thumb_cell(a: Article) -> str:
    # 200 px beside the text on a computer; narrower on a phone (class dk-thumb, see THUMB_CSS).
    return (f'<td class="thumb" width="200" valign="top" style="padding-left:16px;"><a href="{esc(a.link)}">'
            f'<img class="thumb-img" src="{esc(a.image)}" width="200" height="133" alt="" style="display:block;'
            f'width:200px;height:133px;object-fit:cover;border-radius:3px;"></a></td>') if a.image else ""


THUMB_CSS = ("@media (max-width:520px){td.thumb{width:112px !important;padding-left:12px !important;}"
             "img.thumb-img{width:112px !important;height:75px !important;}}")


def render_shared(g: List[Article], colors, photo_style: str = "grande") -> str:
    # Each headline sits under the name of the paper that wrote it. The lead
    # (first source in config order, preferably with a photo) is larger.
    # Extra articles from the same paper are listed compactly under its headline.
    lead = g[0]
    per_source: Dict[str, List[Article]] = {}
    for a in g:
        per_source.setdefault(a.source, []).append(a)

    def extras(items):
        return "".join(
            f'<div style="margin-top:4px;font:14px/1.4 {SERIF};"><a href="{esc(x.link)}" '
            f'style="color:{MUTED};text-decoration:none;">+ {esc(x.title)}</a></div>' for x in items
        )

    img = (f'<a href="{esc(lead.link)}"><img src="{esc(lead.image)}" width="560" alt="" '
           f'style="display:block;width:100%;max-width:560px;height:auto;border-radius:4px;'
           f'margin:0 0 14px;"></a>') if lead.image else ""
    lead_extras = extras([a for a in per_source[lead.source] if a is not lead])
    others = ""
    for name, items in per_source.items():
        if name == lead.source:
            continue
        first = items[0]
        others += (
            f'<div style="margin-top:14px;padding-top:12px;border-top:1px solid {RULE};">'
            f'{source_label(name, colors)}'
            f'<a href="{esc(first.link)}" style="font:bold 17px/1.3 {SERIF};color:{INK};text-decoration:none;">{esc(first.title)}</a>'
            f'{extras(items[1:])}</div>'
        )
    if photo_style != "grande":
        # Compact: the lead with a thumbnail, the other papers' headlines below.
        return f"""
<tr><td style="padding:16px 28px;border-bottom:1px solid {RULE};">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
    <td valign="top">{story_tag(lead)}{source_label(lead.source, colors)}
      <a href="{esc(lead.link)}" style="font:bold 17px/1.3 {SERIF};color:{INK};text-decoration:none;">{esc(lead.title)}</a>
      <p style="margin:5px 0 0;font:14px/1.45 {SANS};color:{MUTED};">{esc(lead.summary)}</p>
      {lead_extras}</td>{thumb_cell(lead)}
  </tr></table>
  {others}
</td></tr>"""
    return f"""
<tr><td style="padding:24px 28px;border-bottom:1px solid {RULE};">
  {img}
  {story_tag(lead)}
  {source_label(lead.source, colors)}
  <a href="{esc(lead.link)}" style="font:bold 22px/1.25 {SERIF};color:{INK};text-decoration:none;">{esc(lead.title)}</a>
  <p style="margin:8px 0 0;font:15px/1.5 {SANS};color:{MUTED};">{esc(lead.summary)}</p>
  {lead_extras}
  {others}
</td></tr>"""


def render_solo(g: List[Article], colors, photo_style: str = "grande") -> str:
    a = g[0]
    related = "".join(
        f'<div style="margin-top:4px;font:14px/1.4 {SERIF};"><a href="{esc(r.link)}" '
        f'style="color:{MUTED};text-decoration:none;">+ {esc(r.title)}</a></div>' for r in g[1:]
    )
    text = f"""{story_tag(a)}{source_label(a.source, colors)}
      <a href="{esc(a.link)}" style="font:bold 17px/1.3 {SERIF};color:{INK};text-decoration:none;">{esc(a.title)}</a>
      <p style="margin:5px 0 0;font:14px/1.45 {SANS};color:{MUTED};">{esc(a.summary)}</p>
      {related}"""
    if photo_style == "grande":
        img = (f'<a href="{esc(a.link)}"><img src="{esc(a.image)}" width="560" alt="" '
               f'style="display:block;width:100%;max-width:560px;height:auto;border-radius:4px;'
               f'margin:0 0 10px;"></a>') if a.image else ""
        return f"""
<tr><td style="padding:18px 28px;border-bottom:1px solid {RULE};">
  {img}{text}
</td></tr>"""
    thumb = thumb_cell(a)
    return f"""
<tr><td style="padding:14px 28px;border-bottom:1px solid {RULE};">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
    <td valign="top">{text}</td>{thumb}
  </tr></table>
</td></tr>"""


def section_heading(text: str) -> str:
    # Solid dark band so categories stand out between large photos.
    return (f'<tr><td style="padding:28px 0 0;"><div style="background:{INK};color:#FFFFFF;'
            f'padding:12px 28px;font:bold 16px/1.2 {SANS};letter-spacing:1.5px;'
            f'text-transform:uppercase;">{esc(text)}</div></td></tr>')


def render_html(sections, feeds: List[FeedResult], config: dict, today: dt.date,
                logo_src: Optional[str] = None, banner_src: Optional[str] = None) -> str:
    title = config.get("title", "Revue de presse")
    subtitle = config.get("subtitle", "")  # none by default
    subtitle_html = (f'<div style="font:bold 12px {SANS};letter-spacing:1.5px;text-transform:uppercase;'
                     f'color:{MUTED};margin-top:6px;">{esc(subtitle)}</div>') if subtitle else ""
    # Optional logo, left of the title (PNG drawn at 2x for sharp screens).
    logo_cell = (f'<td valign="middle" width="1" style="padding-right:14px;"><img src="{esc(logo_src)}" '
                 f'height="44" alt="" style="display:block;height:44px;width:auto;"></td>') if logo_src else ""
    banner = (f'<tr><td style="padding:0;"><img src="{esc(banner_src)}" width="616" alt="" '
              f'style="display:block;width:100%;max-width:616px;height:auto;border-radius:6px 6px 0 0;"></td></tr>'
              ) if banner_src else ""
    colors = {s["name"]: s.get("color", MUTED) for s in config["sources"]}
    all_groups = [g for _, gs in sections for g in gs]
    shared = [g for g in all_groups if len({a.source for a in g}) > 1]
    n_articles = sum(len(g) for g in all_groups)
    n_ok = len({f.name for f in feeds if not f.error})  # papers, not feeds
    intro = f"{n_articles} articles de {n_ok} rédaction{'s' if n_ok > 1 else ''}"
    if shared:
        intro += f", dont {len(shared)} sujet{'s' if len(shared) > 1 else ''} traité{'s' if len(shared) > 1 else ''} par plusieurs."
    else:
        intro += "."

    rows = []
    for cat, groups in sections:
        rows.append(section_heading(cat))
        # Large photos only where config asks for them (large_photo_sections); thumbnails elsewhere.
        large = config.get("large_photo_sections")
        style = config.get("photo_style", "grande") if large is None else ("grande" if cat in large else "vignette")
        rows += [render_shared(g, colors, style) if len({a.source for a in g}) > 1 else render_solo(g, colors, style)
                 for g in groups]
    if not all_groups:
        rows.append(f'<tr><td style="padding:28px;font:15px/1.5 {SANS};color:{MUTED};">'
                    "Aucun nouvel article depuis la dernière revue.</td></tr>")

    problems = [f for f in feeds if f.error]
    footer = "".join(
        f'<p style="margin:0 0 6px;">Le flux de {esc(f.name)} n’a pas pu être lu ({esc(f.error)}). '
        f"Les autres sources sont incluses.</p>" for f in problems
    )

    # Every link opens in a new tab (preview in a browser, webmail).
    rows = [r.replace('<a href=', '<a target="_blank" rel="noopener" href=') for r in rows]
    return add_dark_mode(f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">
<title>{esc(title)}</title></head>
<body style="margin:0;padding:0;background:{CANVAS};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{CANVAS};"><tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="616" cellpadding="0" cellspacing="0" style="width:100%;max-width:616px;background:{PAPER};border-radius:6px;">
{banner}<tr><td style="padding:{'22px' if banner_src else '28px'} 28px 20px;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
    {logo_cell}
    <td valign="middle">
      <div style="font:bold 32px/1.05 {SERIF};color:{INK};">{esc(title)}</div>
      {subtitle_html}
    </td>
    <td valign="top" align="right" width="96">{calendar(today)}</td>
  </tr></table>
  <div style="font:15px/1.5 {SANS};color:{MUTED};margin-top:16px;">{esc(intro)}</div>
</td></tr>
{''.join(rows)}
<tr><td style="padding:22px 28px 28px;font:13px/1.5 {SANS};color:{MUTED};">
  {footer}<p style="margin:0;">Sources : {esc(', '.join(dict.fromkeys(s['name'] for s in config['sources'])))}. Les articles réservés aux abonnés le restent.</p>
</td></tr>
</table></td></tr></table></body></html>""", colors)


# --------------------------------------------------------------------------
# Dark mode
# --------------------------------------------------------------------------
# Every color is written inline (required by email clients). For dark mode, each
# element also gets a class derived from its light color, and a <style> block remaps
# those classes when the mail app is in dark mode (clients that honor
# prefers-color-scheme, plus the [data-ogsc]/[data-ogsb] hooks Outlook uses).

DARK = {
    "canvas": "#0E0E0E", "paper": "#1B1B1B", "ink": "#EDEDED", "muted": "#A9A9A9",
    "rule": "#333333", "band_bg": "#E6E6E6", "band_fg": "#111111",
}


def _hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _luminance(rgb):
    def ch(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (ch(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def dark_variant(color: str, background: str = DARK["paper"]) -> str:
    """Lighten a paper's color (a navy, a black) until it reads on the
    dark background (contrast 4.5:1), keeping its hue."""
    rgb, bg = _hex_rgb(color), _luminance(_hex_rgb(background))
    if max(rgb) - min(rgb) < 24:  # black or gray: same light ink as the text
        return DARK["ink"]
    # Raise lightness only (HLS), so the navy stays a clear blue instead of turning gray.
    h, l, s = colorsys.rgb_to_hls(*(c / 255 for c in rgb))
    for step in range(0, 101):
        light = l + (1 - l) * step / 100
        mixed = tuple(round(c * 255) for c in colorsys.hls_to_rgb(h, light, s * 0.75))
        if (_luminance(mixed) + 0.05) / (bg + 0.05) >= 5.5:
            return "#%02X%02X%02X" % mixed
    return "#FFFFFF"


def add_dark_mode(page: str, colors: Dict[str, str]) -> str:
    rules = {  # light inline declaration -> (class, dark declarations)
        f"background:{INK}": ("dk-band", f"background:{DARK['band_bg']} !important;color:{DARK['band_fg']} !important"),
        f"background:{CANVAS}": ("dk-canvas", f"background:{DARK['canvas']} !important"),
        f"background:{PAPER}": ("dk-paper", f"background:{DARK['paper']} !important"),
        f"border:2px solid {INK}": ("dk-calb", f"border-color:{DARK['ink']} !important"),
        f"solid {RULE}": ("dk-rule", f"border-color:{DARK['rule']} !important"),
        f"color:{INK}": ("dk-ink", f"color:{DARK['ink']} !important"),
        f"color:{MUTED}": ("dk-muted", f"color:{DARK['muted']} !important"),
    }
    for i, c in enumerate(dict.fromkeys(colors.values())):
        if c.upper() not in (INK, MUTED):
            rules[f"color:{c}"] = (f"dk-src{i}", f"color:{dark_variant(c)} !important")

    def tag_classes(m):
        style = m.group(2)
        found = [cls for decl, (cls, _) in rules.items()
                 if re.search(re.escape(decl) + r"(?![0-9A-Fa-f])", style, re.I)]
        return m.group(0) if not found else f'{m.group(1)} class="{" ".join(found)}" style="{style}"'

    page = re.sub(r'(<[a-z]+[^>]*?) style="([^"]*)"', tag_classes, page)
    body = "".join(f".{cls}{{{decl}}}" for cls, decl in rules.values())
    outlook = "".join(f"[data-ogsc] .{cls},[data-ogsb] .{cls}{{{decl}}}" for cls, decl in rules.values())
    style = ("<style>:root{color-scheme:light dark;supported-color-schemes:light dark;}" + THUMB_CSS +
             "@media (prefers-color-scheme: dark){" + body + "}" + outlook + "</style>")
    return page.replace("</head>", style + "</head>", 1)


def render_text(sections, today: dt.date, title: str = "Revue de presse") -> str:
    lines = [f"{title}, {french_date(today)}", ""]
    for cat, groups in sections:
        lines += [cat.upper(), ""]
        for g in groups:
            for a in g:
                # The summary is in the text part too, so the Morning Digest can use it.
                summ = f"\n  {' '.join(a.summary.split())}" if a.summary else ""
                lines.append(f"* [{a.source}] {a.title}{summ}\n  {a.link}")
            lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------------


def _jmap(token: str):
    def req(url, data=None, ctype="application/json"):
        r = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
        r.add_header("Authorization", f"Bearer {token}")
        r.add_header("Content-Type", ctype)
        with urllib.request.urlopen(r, timeout=60) as resp:
            return json.load(resp)
    using = ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail", "urn:ietf:params:jmap:submission"]
    session = req("https://api.fastmail.com/jmap/session")
    acc = session["primaryAccounts"]["urn:ietf:params:jmap:mail"]

    def call(calls):
        for c in calls:
            c[1].setdefault("accountId", acc)
        out = req(session["apiUrl"], json.dumps({"using": using, "methodCalls": calls}).encode())
        for name, res, _ in out["methodResponses"]:
            if name == "error" or res.get("notCreated") or res.get("notDestroyed"):
                sys.exit(f"Erreur de l'API Fastmail : {name}")
        return out["methodResponses"]
    return req, session, acc, call


STATE_SUBJECT = "Revue · state"


def _state_mailbox(call, name):
    boxes = call([["Mailbox/get", {"ids": None}, "m"]])[0][1]["list"]
    hit = next((m["id"] for m in boxes if m["name"] == name), None)
    if hit:
        return hit
    return call([["Mailbox/set", {"create": {"b": {"name": name}}}, "c"]])[0][1]["created"]["b"]["id"]


def load_state_jmap(token: str, mailbox: str) -> Dict[str, str]:
    """What was already sent, kept in a small email in the user's own Fastmail (not in the repository)."""
    _, _, _, call = _jmap(token)
    box = _state_mailbox(call, mailbox)
    r = call([["Email/query", {"filter": {"inMailbox": box, "subject": STATE_SUBJECT}, "limit": 1,
                               "sort": [{"property": "receivedAt", "isAscending": False}]}, "q"],
              ["Email/get", {"#ids": {"resultOf": "q", "name": "Email/query", "path": "/ids"},
                             "properties": ["textBody", "bodyValues"], "fetchTextBodyValues": True}, "g"]])
    for e in r[1][1]["list"]:
        try:
            return json.loads("".join(e["bodyValues"][p["partId"]]["value"] for p in e["textBody"]))
        except (KeyError, json.JSONDecodeError):
            return {}
    return {}


def save_state_jmap(token: str, mailbox: str, state: Dict[str, str], keep_days: int = 14) -> None:
    cutoff = dt.datetime.now(UTC) - dt.timedelta(days=keep_days)
    kept = {k: v for k, v in state.items() if dt.datetime.fromisoformat(v) >= cutoff}
    _, _, _, call = _jmap(token)
    box = _state_mailbox(call, mailbox)
    old = call([["Email/query", {"filter": {"inMailbox": box, "subject": STATE_SUBJECT}}, "q"]])[0][1]["ids"]
    call([["Email/set", {"create": {"s": {
        "mailboxIds": {box: True}, "keywords": {"$seen": True},
        "from": [{"name": "Revue bot", "email": "noreply@localhost"}], "subject": STATE_SUBJECT,
        "bodyValues": {"t": {"value": json.dumps(kept)}}, "textBody": [{"partId": "t", "type": "text/plain"}]}},
        "destroy": old}, "s"]])


def send_jmap(token: str, sender: str, raw: bytes) -> None:
    """Send through Fastmail's API (used on GitHub, where there is no SMTP password)."""
    req, session, acc, call = _jmap(token)
    blob = req(session["uploadUrl"].replace("{accountId}", acc), raw, "message/rfc822")["blobId"]

    resp = call([["Mailbox/get", {"ids": None}, "m"],
                 ["Identity/get", {"ids": None}, "i"]])
    drafts = next(m["id"] for m in resp[0][1]["list"] if m.get("role") == "drafts")
    ids = resp[1][1]["list"]
    ident = next((i for i in ids if sender and i["email"].lower() == sender.lower()), ids[0])
    if not sender:  # address comes from the account itself; the message is rebuilt with it
        raw = raw.replace(b"From: \r\n", f"From: {ident['email']}\r\n".encode()).replace(
            b"To: \r\n", f"To: {ident['email']}\r\n".encode())
        blob = req(session["uploadUrl"].replace("{accountId}", acc), raw, "message/rfc822")["blobId"]
    call([["Email/import", {"emails": {"r": {
              "blobId": blob, "mailboxIds": {drafts: True}, "keywords": {"$draft": True, "$seen": True}}}}, "0"],
          ["EmailSubmission/set", {"create": {"s": {"identityId": ident["id"], "emailId": "#r"}},
                                   "onSuccessDestroyEmail": ["#s"]}, "1"]])



def send(config: dict, subject: str, text: str, html_body: str, images=()) -> None:
    """images: (bytes, subtype, cid) tuples embedded in the email itself."""
    mail = config.get("email", {})
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, mail.get("from", ""), mail.get("to", "")
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    for data, subtype, cid in images:
        msg.get_payload()[1].add_related(data, maintype="image", subtype=subtype, cid=f"<{cid}>")
    if os.environ.get("FASTMAIL_API_TOKEN"):
        return send_jmap(os.environ["FASTMAIL_API_TOKEN"], mail.get("from", ""), msg.as_bytes(policy=email.policy.SMTP))
    password = os.environ.get("REVUE_SMTP_PASSWORD")
    if not password and mail.get("password_file"):
        password = Path(mail["password_file"]).expanduser().read_text().strip()
    if not password:
        sys.exit("Mot de passe SMTP manquant : définissez REVUE_SMTP_PASSWORD ou email.password_file.")


    host, port = mail.get("smtp_host", "smtp.fastmail.com"), int(mail.get("smtp_port", 465))
    username = mail.get("username", mail["from"])
    if "votredomaine" in username or "votredomaine" in mail["from"]:
        sys.exit("Adresse email d'exemple dans config.json : remplacez « vous@votredomaine.fr » "
                 "dans from, to et username par votre adresse.")
    ctx = ssl.create_default_context()
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
                s.login(username, password)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as s:
                s.starttls(context=ctx)
                s.login(username, password)
                s.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        sys.exit(f"Connexion refusée par {host} pour l'identifiant « {username} ». Vérifiez que "
                 "c'est bien l'identifiant de connexion du compte, et que le mot de passe est un "
                 "mot de passe d'application avec l'accès SMTP (le mot de passe habituel ne marche pas).")
    except (OSError, smtplib.SMTPException) as exc:
        sys.exit(f"Envoi impossible via {host}:{port} ({exc}). La revue n'a pas été envoyée.")

# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def stats_report(config, feeds, articles):
    """Per feed: read, recent enough, already taken from another feed, kept; and where kept ones end up."""
    rules = [(c, keys) for c, keys in config.get("categories", DEFAULT_CATEGORIES)]
    sections = order_stories(group_stories(articles), [s["name"] for s in config["sources"]], rules,
                             config.get("top_stories", 6), config.get("campaign"),
                             config.get("max_stories_per_category", 0),
                             config.get("category_limits"), config.get("hidden_categories"))
    where = {id(a): cat for cat, gs in sections for g in gs for a in g}
    kept = {id(a) for a in articles}
    kept_links = {a.link: a for a in articles}
    cutoff = dt.datetime.now(UTC) - dt.timedelta(hours=config.get("lookback_hours", 30))
    enabled = [s for s in config["sources"] if s.get("enabled", True) is not False]
    for s, f in zip(enabled, feeds):
        label = f'{s["name"]} ({s["section"]})' if s.get("section") else s["name"]
        if f.error:
            print(f"\n== {label} : ERREUR, {f.error}")
            continue
        recent = [a for a in f.articles if a.published >= cutoff]
        mine = [a for a in recent if id(a) in kept]
        dup = [a for a in recent if id(a) not in kept and a.link in kept_links]
        dest: Dict[str, int] = {}
        for a in mine:
            dest[where.get(id(a), "?")] = dest.get(where.get(id(a), "?"), 0) + 1
        print(f"\n== {label} : {len(f.articles)} dans le flux, {len(recent)} récents, "
              f"{len(dup)} déjà pris dans un autre flux, {len(mine)} retenus"
              + (" -> " + ", ".join(f"{n} en {c}" for c, n in dest.items()) if dest else ""))
    print("\n== Revue : " + ", ".join(f"{c} {len(gs)}" for c, gs in sections))
    unknown: Dict[str, List[str]] = {}
    for cat, gs in sections:
        for g in gs:
            for a in g:
                if not article_category(a, rules):
                    u = urllib.parse.urlparse(a.link)
                    key = u.netloc.replace("www.", "") + "/" + "/".join(u.path.split("/")[1:-1][:2])
                    unknown.setdefault(key, []).append(a.title)
    if unknown:
        print("\n== Rubriques non reconnues (articles envoyés en « Autres » ou rattachés à un sujet) :")
        for key, titles in sorted(unknown.items(), key=lambda kv: -len(kv[1])):
            print(f"   {key} ({len(titles)}) ex. : {titles[0][:70]}")


def debug_report(config, feeds, articles, word):
    """Explain what happened to articles whose title contains `word`."""
    word_n = unicodedata.normalize("NFKD", word.lower())
    kept = {id(a) for a in articles}
    enabled = [s for s in config["sources"] if s.get("enabled", True) is not False]
    for s, f in zip(enabled, feeds):
        label = f'{s["name"]} ({s["section"]})' if s.get("section") else s["name"]
        cap = f.cap or config.get("max_items_per_source", 15)
        print(f"\n== {label} : {len(f.articles)} articles dans le flux, limite {cap}"
              + (f", ERREUR : {f.error}" if f.error else ""))
        for a in f.articles:
            if word_n in unicodedata.normalize("NFKD", a.title.lower()):
                status = "RETENU" if id(a) in kept else "écarté (doublon, trop ancien ou au-delà de la limite)"
                print(f"   position {a.rank + 1} | photo : {a.image or 'AUCUNE'}\n   {a.title}\n   -> {status}")
    # Where each matching article ends up, and why.
    rules = [(c, keys) for c, keys in config.get("categories", DEFAULT_CATEGORIES)]
    sections = order_stories(group_stories(articles), [s["name"] for s in config["sources"]], rules,
                             config.get("top_stories", 6), config.get("campaign"),
                             config.get("max_stories_per_category", 0),
                             config.get("category_limits"), config.get("hidden_categories"))
    print("\n== Dans la revue :")
    found = False
    for cat, groups in sections:
        for g in groups:
            for a in g:
                if word_n not in unicodedata.normalize("NFKD", a.title.lower()):
                    continue
                found = True
                own = category_of(a.link, rules) or "rubrique non reconnue"
                path = urllib.parse.urlparse(a.link).path
                why = ("sa rubrique" if own == cat else
                       f"sujet commun avec « {g[0].title[:60]} » ({g[0].source}), classé en {cat}"
                       if a is not g[0] else "jeu vidéo repéré dans une rubrique tech")
                print(f"   {a.title}\n   [{a.source}] {a.link}\n   catégorie : {cat}"
                      f" | rubrique de l'adresse : {own} ({path.split('/')[1] if path.count('/') > 1 else '-'})"
                      f" | raison : {why}\n   photo : {a.image or 'AUCUNE'}")
    if not found:
        print("   absent")


def shown_summary(sections, articles) -> str:
    """Articles in the email, and those read but left out by the limits and hidden categories."""
    shown = sum(len(g) for _, gs in sections for g in gs)
    left = len(articles) - shown
    return f"{shown} articles dans la revue" + (f" ({left} lus mais écartés par les limites)" if left else "")


def main() -> None:
    ap = argparse.ArgumentParser(description="Revue de presse quotidienne par email.")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--preview", metavar="FICHIER.html",
                    help="écrit la revue dans un fichier au lieu de l'envoyer (n'enregistre rien comme envoyé)")
    ap.add_argument("--debug", metavar="MOT",
                    help="affiche, flux par flux, les articles dont le titre contient MOT : "
                         "position, photo détectée, retenu ou non")
    ap.add_argument("--stats", action="store_true",
                    help="affiche, flux par flux, combien d'articles sont lus, retenus, et dans quelles sections ils finissent")
    args = ap.parse_args()

    config_path = Path(args.config).expanduser()
    if config_path.exists():
        config = json.loads(config_path.read_text(encoding="utf-8"))
    else:  # on GitHub: private settings (see digest/settings.py), never from the repository
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "digest"))
        import settings
        config = settings.get("revue", default=None)
        if not config:
            sys.exit("Réglages introuvables.")
    configure(config)
    if config.get("timezone"):  # the Revue's date is the reader's local date
        os.environ["TZ"] = config["timezone"]
        import time
        time.tzset()
    token = os.environ.get("FASTMAIL_API_TOKEN")
    state_box = config.get("state_mailbox", "Digest Sources")
    state_path = config_path.with_name("seen.json")
    if args.preview:
        seen = {}
    elif token:
        seen = load_state_jmap(token, state_box)
    else:
        seen = load_state(state_path)

    feeds = load_sources(config["sources"])
    articles = select(feeds, config, seen)
    if args.debug:
        debug_report(config, feeds, articles, args.debug)
        return
    if args.stats:
        stats_report(config, feeds, articles)
        return
    rules = [(c, keys) for c, keys in config.get("categories", DEFAULT_CATEGORIES)]
    sections = order_stories(group_stories(articles), [s["name"] for s in config["sources"]], rules,
                             config.get("top_stories", 6), config.get("campaign"),
                             config.get("max_stories_per_category", 0),
                             config.get("category_limits"), config.get("hidden_categories"))

    today = dt.datetime.now().date()
    logo_path = config_path.with_name(config.get("logo", "logo.png"))
    logo = logo_path.read_bytes() if logo_path.is_file() else None
    banner_path = config_path.with_name(config.get("header_image", "entete.jpg"))
    banner = banner_path.read_bytes() if banner_path.is_file() else None
    title = config.get("title", "Revue de presse")
    if args.preview:
        def data_uri(b, kind):
            return f"data:image/{kind};base64,{base64.b64encode(b).decode()}" if b else None
        html_body = render_html(sections, feeds, config, today, data_uri(logo, "png"), data_uri(banner, "jpeg"))
        Path(args.preview).write_text(html_body, encoding="utf-8")
        print(f"Aperçu écrit dans {args.preview} : {shown_summary(sections, articles)}.")
        return

    if not articles and not config.get("send_when_empty", False):
        print("Aucun nouvel article, rien n'a été envoyé.")
        return

    html_body = render_html(sections, feeds, config, today,
                            f"cid:{LOGO_CID}" if logo else None, f"cid:{BANNER_CID}" if banner else None)
    images = [(b, kind, cid) for b, kind, cid in ((logo, "png", LOGO_CID), (banner, "jpeg", BANNER_CID)) if b]
    send(config, f"{title} du {french_date(today)}", render_text(sections, today, title), html_body, images)
    now = dt.datetime.now(UTC).isoformat()
    seen.update({a.guid: now for a in articles})
    seen.update({link_key(a.link): now for a in articles})
    if token:
        save_state_jmap(token, state_box, seen)
    else:
        save_state(state_path, seen)
    print(f"Revue envoyée : {shown_summary(sections, articles)}.")


if __name__ == "__main__":
    main()
