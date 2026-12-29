"""One-off: save the settings JSON (from SETTINGS_JSON) as the "Digest · settings" email."""
import json, os, sys
sys.path.insert(0, "digest")
from jmap import Jmap
import settings
data = json.loads(os.environ["SETTINGS_JSON"])
j = Jmap()
box = j.mailbox_id(name=os.environ.get("DIGEST_SETTINGS_MAILBOX", "Digest Sources"), create=True)
old = [e["id"] for e in j.get_emails(j.query({"inMailbox": box, "subject": settings.SUBJECT}), html=False)
       if e.get("subject") == settings.SUBJECT]
me = j.call("Identity/get", {"ids": None})["list"][0]["email"]
j.call("Email/set", {"create": {"s": {
    "mailboxIds": {box: True}, "keywords": {"$seen": True, "$flagged": True},
    "from": [{"email": me, "name": "Morning Digest settings"}], "to": [{"email": me}], "subject": settings.SUBJECT,
    "bodyValues": {"t": {"value": json.dumps(data, ensure_ascii=False, indent=1)}},
    "textBody": [{"partId": "t", "type": "text/plain"}]}}, "destroy": old})
print("settings saved")
