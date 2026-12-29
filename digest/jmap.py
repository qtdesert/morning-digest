"""Minimal Fastmail JMAP client (stdlib only)."""
import json
import os
import urllib.request

SESSION_URL = "https://api.fastmail.com/jmap/session"
USING = [
    "urn:ietf:params:jmap:core",
    "urn:ietf:params:jmap:mail",
    "urn:ietf:params:jmap:submission",
]


class Jmap:
    def __init__(self, token=None):
        self.token = token or os.environ["FASTMAIL_API_TOKEN"]
        session = self._request(SESSION_URL)
        self.api_url = session["apiUrl"]
        self.upload_url = session["uploadUrl"]
        self.account_id = session["primaryAccounts"]["urn:ietf:params:jmap:mail"]

    def _request(self, url, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)

    def upload(self, data, ctype):
        """Upload bytes; returns the blobId."""
        url = self.upload_url.replace("{accountId}", self.account_id)
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Content-Type", ctype)
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)["blobId"]

    def call(self, method, args, using=USING):
        """Run one JMAP method and return its result object."""
        args = {"accountId": self.account_id, **args}
        out = self._request(self.api_url, {"using": using, "methodCalls": [[method, args, "0"]]})
        name, result, _ = out["methodResponses"][0]
        if name == "error":
            raise RuntimeError(f"{method} failed: {result}")
        return result

    def mailboxes(self):
        return self.call("Mailbox/get", {"ids": None})["list"]

    def mailbox_id(self, name=None, role=None, create=False):
        for mb in self.mailboxes():
            if (role and mb.get("role") == role) or (name and mb["name"] == name):
                return mb["id"]
        if create and name:
            res = self.call("Mailbox/set", {"create": {"new": {"name": name}}})
            return res["created"]["new"]["id"]
        raise KeyError(f"mailbox not found: {name or role}")

    def query(self, filter_, limit=200, sort_newest=True):
        res = self.call("Email/query", {
            "filter": filter_,
            "sort": [{"property": "receivedAt", "isAscending": not sort_newest}],
            "limit": limit,
        })
        return res["ids"]

    def get_emails(self, ids, html=True):
        if not ids:
            return []
        return self.call("Email/get", {
            "ids": ids,
            "properties": ["id", "subject", "from", "receivedAt", "keywords", "mailboxIds",
                           "htmlBody", "textBody", "bodyValues"],
            "fetchHTMLBodyValues": html,
            "fetchTextBodyValues": not html,
            "maxBodyValueBytes": 0,
        })["list"]

    def body(self, email, kind="html"):
        parts = email.get("htmlBody" if kind == "html" else "textBody") or []
        values = email.get("bodyValues", {})
        return "".join(values.get(p["partId"], {}).get("value", "") for p in parts)
