"""Tidy the settings email: re-save the newest "Digest · settings" email (for example one saved
from Drafts) as a plain email in the settings mailbox, and remove older copies and the draft."""
import json, os, sys
sys.path.insert(0, "digest")
from jmap import Jmap
import settings
j = Jmap()
box = j.mailbox_id(name=os.environ.get("DIGEST_SETTINGS_MAILBOX", "Digest Sources"), create=True)
found = [e for e in j.get_emails(j.query({"subject": settings.SUBJECT}, limit=20), html=False)
         if e.get("subject") == settings.SUBJECT]
if not found:
    sys.exit("no settings email")
data = json.loads(j.body(found[0], "text"))  # newest first
me = j.call("Identity/get", {"ids": None})["list"][0]["email"]
j.call("Email/set", {"create": {"s": {
    "mailboxIds": {box: True}, "keywords": {"$seen": True},
    "from": [{"email": me, "name": "Morning Digest settings"}], "to": [{"email": me}], "subject": settings.SUBJECT,
    "bodyValues": {"t": {"value": json.dumps(data, ensure_ascii=False, indent=1)}},
    "textBody": [{"partId": "t", "type": "text/plain"}]}}, "destroy": [e["id"] for e in found]})
print("settings saved;", len(found), "old copy(ies) removed")
