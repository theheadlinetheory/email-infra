"""Put each new cold-calling contact@ login into the Client SDR Tech Setup SOP.

The reps log into every client's contact@<brand>.info Gmail from the "Gmail
Logins" table at the bottom of that doc (email | password). Until 2026-12-02
someone typed each row by hand after the inbox went live; now
`cold_call_inbox.log_live_to_sop()` calls `append_login()` once an order is live.

Idempotent: an address already in the table is left alone (its password too).
If the doc ever loses the table, the login is written as a plain line at the
very end instead, so nothing is dropped.

Credentials: a Google OAuth token with the documents scope, from the
GOOGLE_DOCS_TOKEN_JSON env var or, failing that, the `google_docs_token` state
row (the same authorized-user JSON either way).
"""
from __future__ import annotations

import json
import os

DOC_ID = "167TQmCuTauwR0GPJlEVv-Q4E8GK-bTXfi-5i7qWpK1Y"   # "Client SDR Tech Setup SOP"
TOKEN_STATE_KEY = "google_docs_token"
SCOPES = ["https://www.googleapis.com/auth/documents"]


def _token_info() -> tuple[dict | None, str]:
    raw = os.environ.get("GOOGLE_DOCS_TOKEN_JSON", "").strip()
    if raw:
        return json.loads(raw), "env"
    import db as store
    return store.get_state(TOKEN_STATE_KEY), "state"


def docs_service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    info, source = _token_info()
    if not info:
        raise RuntimeError("no Google Docs token: set GOOGLE_DOCS_TOKEN_JSON or the "
                           f"'{TOKEN_STATE_KEY}' state row")
    creds = Credentials.from_authorized_user_info(info)
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
        if source == "state":
            import db as store
            store.set_state(TOKEN_STATE_KEY, json.loads(creds.to_json()))
    return build("docs", "v1", credentials=creds, cache_discovery=False)


def _cell_text(cell: dict) -> str:
    return "".join(r.get("textRun", {}).get("content", "")
                   for p in cell.get("content") or []
                   for r in (p.get("paragraph") or {}).get("elements") or []).strip()


def _tab(doc: dict) -> tuple[list, str | None]:
    tabs = doc.get("tabs") or []
    if tabs:
        t = tabs[0]
        return t["documentTab"]["body"]["content"], t["tabProperties"]["tabId"]
    return doc["body"]["content"], None


def _logins_table(content: list) -> dict | None:
    """The last table whose first column holds email addresses."""
    for el in reversed(content):
        t = el.get("table")
        if t and any("@" in _cell_text(r["tableCells"][0]) for r in t["tableRows"]):
            return el
    return None


def _loc(index: int, tab_id: str | None) -> dict:
    return {"index": index, **({"tabId": tab_id} if tab_id else {})}


def logged_emails(doc: dict) -> set[str]:
    content, _ = _tab(doc)
    el = _logins_table(content)
    found = set()
    if el:
        found = {_cell_text(r["tableCells"][0]).lower() for r in el["table"]["tableRows"]}
    # also anything written by the no-table fallback
    for e in content:
        for r in (e.get("paragraph") or {}).get("elements") or []:
            for word in r.get("textRun", {}).get("content", "").split():
                if "@" in word:
                    found.add(word.strip().lower())
    return found


def append_login(email: str, password: str, docs=None) -> dict:
    """Add one `email | password` row to the bottom of the Gmail Logins table."""
    email = email.strip().lower()
    if not email or not password:
        return {"ok": False, "error": "email and password are required"}
    docs = (docs or docs_service()).documents()
    doc = docs.get(documentId=DOC_ID, includeTabsContent=True).execute()
    if email in logged_emails(doc):
        return {"ok": True, "existed": True, "email": email}

    content, tab_id = _tab(doc)
    el = _logins_table(content)
    if el is None or len(el["table"]["tableRows"][-1]["tableCells"]) < 2:
        end = content[-1]["endIndex"] - 1
        docs.batchUpdate(documentId=DOC_ID, body={"requests": [{"insertText": {
            "location": _loc(end, tab_id), "text": f"\n{email}  {password}"}}]}).execute()
        return {"ok": True, "existed": False, "email": email, "as": "line"}

    rows = el["table"]["rows"]
    docs.batchUpdate(documentId=DOC_ID, body={"requests": [{"insertTableRow": {
        "tableCellLocation": {"tableStartLocation": _loc(el["startIndex"], tab_id),
                              "rowIndex": rows - 1, "columnIndex": 0},
        "insertBelow": True}}]}).execute()

    doc = docs.get(documentId=DOC_ID, includeTabsContent=True).execute()
    content, tab_id = _tab(doc)
    new = next(e for e in content if e.get("startIndex") == el["startIndex"] and e.get("table"))
    cells = new["table"]["tableRows"][-1]["tableCells"]
    at = [c["content"][0]["startIndex"] for c in cells[:2]]
    # Write the right-hand cell first so the left-hand index stays valid.
    docs.batchUpdate(documentId=DOC_ID, body={"requests": [
        {"insertText": {"location": _loc(at[1], tab_id), "text": password}},
        {"insertText": {"location": _loc(at[0], tab_id), "text": email}},
    ]}).execute()
    return {"ok": True, "existed": False, "email": email, "as": "row"}
