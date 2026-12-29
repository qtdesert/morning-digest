# Morning digest

A daily newspaper-style email built from newsletters in a Fastmail account.

| Step | Where | What |
|---|---|---|
| Revue | `revue.yml` | Builds a press review from RSS feeds and emails it (remembers what it already sent in a small email in the account). |
| Images | `collect.yml` | Writes one "IMG · …" index email per newsletter (real images, captions, sizes) into a private mailbox, then sends the digest if its draft is ready. |
| Writing | a Claude scheduled task (outside this repo) | Reads the newsletters and indexes, saves the digest as a Fastmail draft and a backup note. |
| Sending | `send.yml` / `collect.yml` | Renders the draft with `digest/template.html` and emails it. |

`schedule.yml` is the single entry point an external scheduler calls with `{"ref":"main","inputs":{"job":"revue|collect|send|catchup"}}`.

## Settings
Nothing personal lives in this repository. The workflows read two secrets:
- `FASTMAIL_API_TOKEN`: Fastmail API token (Email read/write, Email submission).
- `DIGEST_CONFIG`: one JSON document with the mailbox names, sources and feeds (see `digest/settings.py`). Locally, the same JSON can sit in `config.local.json` (git-ignored).

## Local preview
`python digest/render.py --file some-digest.md` writes `out.html`.
