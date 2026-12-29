"""Private settings: which mailboxes, senders and feeds to use.

They never live in the repository. In order, they come from:
1. the DIGEST_CONFIG environment variable (one JSON document), if set;
2. config.local.json at the repository root (git-ignored), for local runs;
3. an email titled "Digest · settings" in the account's settings mailbox
   (DIGEST_SETTINGS_MAILBOX, default "Digest Sources"), read with FASTMAIL_API_TOKEN.
"""
import json
import os
import pathlib

SUBJECT = "Digest · settings"
_cache = None


def _from_fastmail():
    if not os.environ.get("FASTMAIL_API_TOKEN"):
        return {}
    from jmap import Jmap
    j = Jmap()
    name = os.environ.get("DIGEST_SETTINGS_MAILBOX", "Digest Sources")
    box = next((m["id"] for m in j.mailboxes() if m["name"] == name), None)
    if not box:
        return {}
    for e in j.get_emails(j.query({"inMailbox": box, "subject": SUBJECT}, limit=5), html=False):
        if e.get("subject") == SUBJECT:
            return json.loads(j.body(e, "text"))
    return {}


def load():
    global _cache
    if _cache is None:
        raw = os.environ.get("DIGEST_CONFIG")
        p = pathlib.Path(__file__).resolve().parent.parent / "config.local.json"
        if raw:
            _cache = json.loads(raw)
        elif p.exists():
            _cache = json.loads(p.read_text(encoding="utf-8"))
        else:
            _cache = _from_fastmail()
    return _cache


def get(*keys, default=None):
    d = load()
    for k in keys:
        if not isinstance(d, dict) or k not in d:
            return default
        d = d[k]
    return d
