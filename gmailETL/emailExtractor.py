#!/usr/bin/env python3
"""Extract fresh, single-message customer threads from Gmail."""

import argparse
import base64
import json
import os
import re
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
OWN_DOMAIN = "eshipglobal.com"
CARRIER_DOMAINS = {
    "fedex.com", "ups.com", "dhl.com", "usps.com", "tnt.com", "ontrac.com",
    "lasership.com", "purolator.com", "royalmail.com", "dpd.com", "gls-group.eu",
    "aramex.com", "estes-express.com", "odfl.com", "xpo.com", "saia.com",
    "rlcarriers.com", "yrc.com",
}
NO_REPLY_RE = re.compile(r"^(no[._-]?reply|do[._-]?not[._-]?reply|auto[._-]?reply)", re.I)


def authenticate(profile="default"):
    """Authenticate using credentials.json and a profile token in this script's directory."""
    token_path = os.path.join(SCRIPT_DIR, f"token_{profile}.json")
    credentials_path = os.path.join(SCRIPT_DIR, "credentials.json")
    creds = Credentials.from_authorized_user_file(token_path, SCOPES) if os.path.exists(token_path) else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, "w", encoding="utf-8") as file:
            file.write(creds.to_json())
    return build("gmail", "v1", credentials=creds)


def _decode(data):
    if not data:
        return ""
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def _body(payload):
    plain, html = [], []
    def walk(part):
        data = _decode(part.get("body", {}).get("data"))
        if part.get("mimeType") == "text/plain" and data:
            plain.append(data)
        elif part.get("mimeType") == "text/html" and data:
            html.append(data)
        for child in part.get("parts", []):
            walk(child)
    walk(payload)
    return "\n".join(plain) or "\n".join(html)


def _excluded(sender):
    address = parseaddr(sender)[1].lower()
    local, _, domain = address.rpartition("@")
    return (domain == OWN_DOMAIN or any(domain == d or domain.endswith("." + d) for d in CARRIER_DOMAINS)
            or bool(NO_REPLY_RE.match(local)))


def _record(message):
    headers = {h["name"].lower(): h.get("value", "") for h in message.get("payload", {}).get("headers", [])}
    internal_ms = int(message.get("internalDate", "0"))
    internal_date = datetime.fromtimestamp(internal_ms / 1000, timezone.utc).isoformat()
    attachments = []
    def collect(part):
        body = part.get("body", {})
        if body.get("attachmentId"):
            attachments.append({"filename": part.get("filename", ""), "mimeType": part.get("mimeType", ""),
                                "size": body.get("size", 0), "attachmentId": body["attachmentId"]})
        for child in part.get("parts", []):
            collect(child)
    collect(message.get("payload", {}))
    return {
        "sender": headers.get("from", ""), "sender_email": parseaddr(headers.get("from", ""))[1],
        "to": headers.get("to", ""), "cc": headers.get("cc", ""), "bcc": headers.get("bcc", ""),
        "reply_to": headers.get("reply-to", ""), "subject": headers.get("subject", ""),
        "body": _body(message.get("payload", {})) or message.get("snippet", ""),
        "snippet": message.get("snippet", ""), "date": headers.get("date", ""),
        "internal_date": internal_date, "message_id": message.get("id", ""),
        "thread_id": message.get("threadId", ""), "label_ids": message.get("labelIds", []),
        "history_id": message.get("historyId", ""), "size_estimate": message.get("sizeEstimate", 0),
        "mime_type": message.get("payload", {}).get("mimeType", ""), "attachments": attachments,
        "headers": headers,
    }


def extract_fresh_customer_threads(service, minutes=30):
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    query = f"after:{int(cutoff.timestamp())}"
    response = service.users().threads().list(userId="me", q=query).execute()
    threads = response.get("threads", [])
    print(f"Query matched {len(threads)} thread(s); filtering to last {minutes} minute(s)...")
    records = []
    for item in threads:
        thread = service.users().threads().get(userId="me", id=item["id"], format="full").execute()
        messages = thread.get("messages", [])
        if len(messages) != 1:
            continue
        message = messages[0]
        if int(message.get("internalDate", 0)) / 1000 < cutoff.timestamp():
            continue
        sender = next((h.get("value", "") for h in message.get("payload", {}).get("headers", [])
                       if h.get("name", "").lower() == "from"), "")
        if not sender or _excluded(sender):
            continue
        records.append(_record(message))
    print(f"{len(records)} thread(s) are within the last {minutes} minute(s).")
    return records


def main():
    parser = argparse.ArgumentParser(description="Extract fresh single-message customer Gmail threads.")
    parser.add_argument("--profile", default="default")
    parser.add_argument("--minutes", type=int, default=30, help="Lookback window in minutes (default: 30).")
    parser.add_argument("--output", default=os.path.join(SCRIPT_DIR, "Data", "email_data.json"))
    args = parser.parse_args()
    records = extract_fresh_customer_threads(authenticate(args.profile), minutes=args.minutes)
    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as file:
        json.dump(records, file, indent=2, ensure_ascii=False)
    print(f"Extracted {len(records)} fresh customer thread(s) to {args.output}")
    return records


if __name__ == "__main__":
    main()
