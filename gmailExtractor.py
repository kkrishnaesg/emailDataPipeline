#!/usr/bin/env python3
"""
Gmail Multi-Mailbox Extractor
------------------------------
Extracts emails from a Gmail mailbox via the official Gmail API and writes
them to a CSV file for downstream ML classification work.

Fields extracted per row: Sender, Subject, Body (plain text), Date

Iterates over Gmail THREADS (not raw messages). It keeps all emails and
cleans the body text by stripping HTML tags while preserving the plain-text
content.

This script is READ-ONLY. It requests the gmail.readonly scope, which
cannot send, delete, modify, label, or route mail. It never touches
filters, forwarding rules, or delegation settings. It only reads.

Multiple mailboxes: use --profile to keep each account's cached login
separate (e.g. run once with --profile work, then again with --profile
support). See README.md, section 4.

Usage:
    python gmail_extractor.py --profile work
    python gmail_extractor.py --profile support --output support_emails.csv
    python gmail_extractor.py --profile work --query "after:2026/01/01"
    python gmail_extractor.py --profile work --max-threads 500
"""

import argparse
import base64
import csv
import os
import re
import sys
import time
from datetime import datetime, timezone
from email.utils import parseaddr
from html.parser import HTMLParser

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# Read-only scope. This is the entire permission surface of this script.
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

CREDENTIALS_FILE = "credentials.json"

# Gmail API allows up to 500 thread IDs per list page.
LIST_PAGE_SIZE = 500

# Retry policy for transient errors (rate limiting, backend blips).
MAX_RETRIES = 5
BASE_BACKOFF_SECONDS = 1.0



def _load_env_file():
    """Load a local .env file from the workspace root if present."""
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if not os.path.exists(env_path):
        return

    with open(env_path, encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_env_file()
DEFAULT_OUTPUT_PATH = os.getenv("OUTPUT_PATH", "/Users/pcadmin/Desktop/DataPipeline/Data/emails.csv")


def token_file_for(profile):
    """Each mailbox/profile gets its own cached OAuth token so extracting
    from multiple accounts (e.g. a personal work inbox, then a shared
    support mailbox) doesn't overwrite one account's session with another's."""
    return f"token_{profile}.json"


def authenticate(profile):
    """Authenticate with the Gmail API using OAuth 2.0 and return a service object."""
    token_file = token_file_for(profile)
    creds = None
    if os.path.exists(token_file):
        creds = Credentials.from_authorized_user_file(token_file, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(CREDENTIALS_FILE):
                sys.exit(
                    f"Missing {CREDENTIALS_FILE}. Download it from Google Cloud "
                    f"Console (APIs & Services > Credentials) and place it in "
                    f"this folder. See README.md for setup steps."
                )
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
            print(f"Opening browser for authentication (profile: {profile})...")
            print("Log in with the Google account for THIS mailbox specifically.")
            creds = flow.run_local_server(port=0)
        with open(token_file, "w") as token:
            token.write(creds.to_json())

    return build("gmail", "v1", credentials=creds)


def call_with_backoff(request_callable, *args, **kwargs):
    """Execute a Gmail API request with truncated exponential backoff on transient errors."""
    for attempt in range(MAX_RETRIES):
        try:
            return request_callable(*args, **kwargs).execute()
        except HttpError as e:
            status = getattr(e.resp, "status", None)
            if status in (429, 500, 502, 503) and attempt < MAX_RETRIES - 1:
                wait = BASE_BACKOFF_SECONDS * (2 ** attempt)
                print(f"  Transient error ({status}), retrying in {wait:.1f}s...", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
    raise RuntimeError("Exceeded max retries")


def list_thread_ids(service, query=None, max_threads=None):
    """Yield thread IDs from the mailbox, paginating through results."""
    user_id = "me"
    page_token = None
    fetched = 0

    while True:
        page_size = LIST_PAGE_SIZE
        if max_threads is not None:
            remaining = max_threads - fetched
            if remaining <= 0:
                return
            page_size = min(page_size, remaining)

        response = call_with_backoff(
            service.users().threads().list,
            userId=user_id,
            q=query,
            pageToken=page_token,
            maxResults=page_size,
        )

        threads = response.get("threads", [])
        for t in threads:
            yield t["id"]
            fetched += 1
            if max_threads is not None and fetched >= max_threads:
                return

        page_token = response.get("nextPageToken")
        if not page_token:
            return


class _HTMLTextExtractor(HTMLParser):
    """Strips tags (and script/style content) to produce plain text when a
    message body is HTML -- either an HTML-only email, or a text/plain part
    that itself contains raw markup from a sloppy sender."""

    _SKIP_TAGS = {"script", "style"}

    def __init__(self):
        super().__init__()
        self._chunks = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self):
        text = " ".join(self._chunks)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n\s*\n+", "\n\n", text)
        return text.strip()


def _decode_part_data(data):
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace")


def _strip_html(html_text):
    parser = _HTMLTextExtractor()
    parser.feed(html_text)
    return parser.get_text()


_HTML_TAG_RE = re.compile(r"<[a-zA-Z!/][^>]*>")


def extract_plain_text_body(payload):
    """
    Walk the (possibly nested) MIME payload tree and return the plain text
    body, with any HTML markup stripped out. Prefers a genuine text/plain
    part; falls back to text/html if no plain-text part exists anywhere in
    the message. If the "plain" part itself contains raw HTML markup (some
    senders do this), it's stripped too.
    """
    plain_text = None
    html_text = None

    def walk(part):
        nonlocal plain_text, html_text
        mime_type = part.get("mimeType", "")
        body = part.get("body", {})

        if mime_type == "text/plain" and plain_text is None:
            plain_text = _decode_part_data(body.get("data"))
        elif mime_type == "text/html" and html_text is None:
            html_text = _decode_part_data(body.get("data"))

        for sub_part in part.get("parts", []) or []:
            walk(sub_part)

    walk(payload)

    if plain_text is not None:
        if _HTML_TAG_RE.search(plain_text):
            return _strip_html(plain_text)
        return plain_text.strip()
    if html_text is not None:
        return _strip_html(html_text)
    return ""


def get_header(headers, name):
    for h in headers:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def parse_message(raw_message):
    """Convert a raw Gmail API message resource into a flat record.

    The function extracts the sender, subject, date, and plain-text body for
    each message before returning a record ready to be written to CSV.
    """
    payload = raw_message.get("payload", {})
    headers = payload.get("headers", [])

    from_header = get_header(headers, "From")
    _, sender_email = parseaddr(from_header)

    subject = get_header(headers, "Subject")

    # internalDate is Gmail's own receipt timestamp (epoch ms, UTC) -- more
    # reliable than the message's own Date header, which senders can set
    # incorrectly, in odd timezones, or omit entirely. It's also used to
    # keep the messages in a consistent chronological order.
    internal_date_ms = raw_message.get("internalDate")
    if internal_date_ms:
        dt = datetime.fromtimestamp(int(internal_date_ms) / 1000, tz=timezone.utc)
        date_str = dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    else:
        date_str = get_header(headers, "Date")

    body = extract_plain_text_body(payload)

    return {
        "Sender": sender_email,
        "Subject": subject,
        "Body": body,
        "Date": date_str,
        "MessageID": raw_message.get("id", ""),
        "ThreadID": raw_message.get("threadId", ""),
    }


def all_messages_in_thread(thread_resource):
    """Given a Thread API resource, return all messages sorted oldest-first."""
    messages = thread_resource.get("messages", []) or []
    return sorted(messages, key=lambda m: int(m.get("internalDate", 0)))


def extract_emails(service, query=None, max_threads=None):
    """Generator that yields parsed email records for all messages.

    The extractor walks each Gmail thread, processes every message in time
    order, and yields the records for CSV export.
    """
    thread_ids = list(list_thread_ids(service, query=query, max_threads=max_threads))
    total_threads = len(thread_ids)
    print(f"Found {total_threads} thread(s) matching query.")

    message_count = 0
    for i, thread_id in enumerate(thread_ids, start=1):
        thread_resource = call_with_backoff(
            service.users().threads().get,
            userId="me",
            id=thread_id,
            format="full",
        )
        for raw_message in all_messages_in_thread(thread_resource):
            message_count += 1
            yield parse_message(raw_message)

        if i % 25 == 0 or i == total_threads:
            print(f"  Processed {i}/{total_threads} threads ({message_count} messages written so far)")


def write_csv(records_iter, output_path):
    """Stream records straight to disk so memory stays flat at any scale."""
    fieldnames = ["Sender", "Subject", "Body", "Date", "MessageID", "ThreadID"]
    count = 0
    # utf-8-sig so the CSV opens cleanly in Excel/Numbers on macOS without
    # mangling non-ASCII characters in subjects/bodies.
    with open(output_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        for record in records_iter:
            writer.writerow(record)
            count += 1
    return count


def main():
    parser = argparse.ArgumentParser(
        description="Extract Gmail threads into a CSV dataset containing all non-blocked messages with plain-text bodies."
    )
    parser.add_argument(
        "--profile",
        default="default",
        help="Identifies which mailbox's cached token to use, e.g. 'work' or 'support' "
             "(keeps separate accounts from overwriting each other's login). Default: 'default'.",
    )
    parser.add_argument("--output", default=None, help=f"Output CSV path (default: {DEFAULT_OUTPUT_PATH})")
    parser.add_argument("--query", default=None, help="Gmail search query, e.g. 'after:2026/01/01' or 'label:INBOX'")
    parser.add_argument("--max-threads", type=int, default=None, help="Cap on number of threads to extract (default: all)")
    args = parser.parse_args()

    output_path = args.output or DEFAULT_OUTPUT_PATH
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    print(f"Authenticating with Gmail API (profile: {args.profile})...")
    service = authenticate(args.profile)

    print("Extracting threads...")
    records = extract_emails(service, query=args.query, max_threads=args.max_threads)
    count = write_csv(records, output_path)

    print(f"Done. Wrote {count} email(s) to {output_path}")


if __name__ == "__main__":
    main()