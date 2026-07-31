#!/usr/bin/env python3
"""
Message Extractor
------------------
One-time historical pull to build a training dataset. Reuses the Gmail
auth/service setup from gmailExtractor.py rather than reimplementing it.
"""

import argparse
import csv
import json
import os
import re
from email.utils import parseaddr

from gmailExtractor import (
    authenticate,
    call_with_backoff,
    LIST_PAGE_SIZE,
    all_messages_in_thread,
    get_header,
    extract_plain_text_body,
)

THREAD_IDS_OUTPUT = "thread_ids.json"
RAW_THREADS_DIR = "raw_threads"
SUPPORT_ADDRESS = "support@eshipglobal.com"
SUPPORT_DOMAIN = "eshipglobal.com"
SUPPORT_PAIRS_OUTPUT = "support_pairs.csv"

# Matches Gmail/most clients' quote header, e.g. "On Mon, Jul 21, 2026 at
# 3:04 PM, Jane Doe <jane@x.com> wrote:" -- bounded length so it can't run
# away across an entire message on a false-positive "wrote:" elsewhere.
_QUOTE_HEADER_RE = re.compile(r"\bOn\b.{0,200}?\bwrote:\s*", re.IGNORECASE | re.DOTALL)

# Matches Outlook's forwarded/quoted block header, e.g.:
#   ________________________________
#   From: Jane Doe
#   Sent: Thursday, July 9, 2026 5:43 PM
#   To: John Smith
#   Subject: Re: Order #123
# The underscore separator line is optional; the From/Sent/To/Subject block
# alone is a strong enough signal on its own.
_OUTLOOK_QUOTE_RE = re.compile(
    r"^_{10,}\s*$\n(?=From:)|^From:\s.+\nSent:\s.+\nTo:\s.+\n(?:Cc:\s.+\n)?Subject:\s.+",
    re.MULTILINE,
)

# Standard RFC 3676 signature delimiter: a line containing only "--".
_SIGNATURE_RE = re.compile(r"^--\s*$", re.MULTILINE)

# Legal/confidentiality/PHI disclaimer footers -- these show up on BOTH sides
# (institutional footers like MD Anderson/Thermo Fisher on customer_query,
# eShipGlobal's own "Confidentiality Notice:" block on support_reply) and can
# carry real PII/PHI, so they're cut regardless of strip_signature. Matched
# by the trigger phrase itself, not a delimiter line, since none of these
# senders use a plain "--" or other structural marker before their footer.
_DISCLAIMER_RE = re.compile(
    r"(privileged\s*(?:&|and)?\s*confidential|"
    r"protected health information|"
    r"this communication may contain privileged|"
    r"confidentiality notice|"
    r"the information contained (?:herein|in this e-?mail message)|"
    r"is intended only for the use of|"
    r"if you (?:are not|think that you have) received this e-?mail)",
    re.IGNORECASE,
)

_MIN_KEPT_CHARS = 20

# Carrier/logistics domains whose mail shows up addressed to support but is
# really an automated case update forwarded through the thread, not a genuine
# customer -- e.g. fedexsupporthub@fedex.com, autoreply-ced@fedex.com,
# no.reply@upsbilling.ups.com. Matched by exact domain or subdomain.
AUTOMATED_SENDER_DOMAINS = ("fedex.com", "ups.com", "dhl.com", "usps.com", "tnt.com")

# Generic no-reply/auto-reply local-part patterns, for automated senders on
# domains not in the denylist above.
_NOREPLY_LOCAL_RE = re.compile(r"^(no\.?-?reply|do-?not-?reply|auto-?reply)", re.IGNORECASE)

# Boilerplate support replies that are real sends but teach nothing useful --
# out-of-office autoresponders, closed-for-holiday notices.
_CANNED_REPLY_RE = re.compile(
    r"(out of office|automatic reply|office is (currently )?closed|currently closed in observance)",
    re.IGNORECASE,
)

# Checked AFTER clean_email_text has stripped signature/boilerplate, so this
# reflects the actual answer length, not the ~800-char contact-card tail.
# 120 is calibrated against real data: it clears stall replies that are only
# a greeting plus a follow-up promise ("Sure thing, after Jeffs last email,
# any update from the folks in RW?" = 92 chars; "Sure thing, taking a look
# now and will send an update shortly." = 87 chars) while keeping the
# shortest genuine answer seen (177 chars, a real hypothesis + offer to verify).
_MIN_REPLY_CHARS = 120

# A second salutation line partway through a cleaned customer_query (e.g.
# "Greetings Nick," ... "Greetings Akash and Support Team,") means two live
# messages got pasted together with no separator our quote patterns can
# detect -- e.g. a reply-to-a-colleague with the original support email
# copied in below it, unmarked. There's no reliable way to tell which part
# is the real query, so per "don't guess," these threads are skipped rather
# than split.
_SALUTATION_RE = re.compile(
    r"^(?:Hi|Hello|Hey|Greetings|Dear|Good (?:morning|afternoon|evening))\b[^\n]{0,40}?,\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _is_automated_sender(email_addr):
    """True if email_addr belongs to a known carrier/logistics automated
    sender (by domain or subdomain), or matches a generic no-reply/auto-reply
    local-part pattern."""
    domain = _domain_of(email_addr)
    if any(domain == d or domain.endswith("." + d) for d in AUTOMATED_SENDER_DOMAINS):
        return True
    local_part = email_addr.split("@", 1)[0]
    return bool(_NOREPLY_LOCAL_RE.match(local_part))


def list_all_thread_ids(service, query=None):
    """Return the COMPLETE list of thread IDs matching query, paginating
    through every page via nextPageToken."""
    user_id = "me"
    page_token = None
    thread_ids = []

    while True:
        response = call_with_backoff(
            service.users().threads().list,
            userId=user_id,
            q=query,
            pageToken=page_token,
            maxResults=LIST_PAGE_SIZE,
        )

        threads = response.get("threads", [])
        thread_ids.extend(t["id"] for t in threads)

        page_token = response.get("nextPageToken")
        if not page_token:
            break

    return thread_ids


def fetch_raw_threads(service, thread_ids, output_dir=RAW_THREADS_DIR):
    """For each thread ID, fetch the full thread (all messages, chronological)
    via threads.get and save the raw response to output_dir/{threadId}.json.

    Resume-safe: IDs whose output file already exists are skipped, so a
    re-run only fetches what's missing. Retry/backoff on 429 and 5xx is
    handled by call_with_backoff.
    """
    os.makedirs(output_dir, exist_ok=True)

    fetched = 0
    skipped = 0
    for i, thread_id in enumerate(thread_ids, start=1):
        out_path = os.path.join(output_dir, f"{thread_id}.json")
        if os.path.exists(out_path):
            skipped += 1
            continue

        thread_resource = call_with_backoff(
            service.users().threads().get,
            userId="me",
            id=thread_id,
            format="full",
        )
        with open(out_path, "w") as f:
            json.dump(thread_resource, f)
        fetched += 1

        if i % 25 == 0 or i == len(thread_ids):
            print(f"  {i}/{len(thread_ids)} threads processed ({fetched} fetched, {skipped} skipped)")

    return fetched, skipped


def _domain_of(email_addr):
    """Return the lowercase domain portion of an email address, or "" if
    there's no @ (e.g. parseaddr found nothing usable)."""
    _, _, domain = email_addr.lower().rpartition("@")
    return domain


def identify_query_and_reply(thread_resource, support_domain=SUPPORT_DOMAIN):
    """Given one saved thread, identify the customer_query (first message,
    sorted chronologically by internalDate) and support_reply (first later
    message whose sender's domain is support_domain), skipping any extra
    customer messages in between.

    Domain comparison uses email.utils.parseaddr on the From header, then
    compares the address's domain -- never a raw string match on the header,
    since "Name <user@domain.com>" headers vary in format.

    Returns (customer_query, support_reply) message objects, or None if the
    thread doesn't fit the expected shape (rather than guessing).
    """
    support_domain = support_domain.lower()
    messages = all_messages_in_thread(thread_resource)
    thread_id = thread_resource.get("id", "?")

    if not messages:
        print(f"FLAG thread {thread_id}: no messages")
        return None

    customer_query = messages[0]
    headers = customer_query.get("payload", {}).get("headers", [])
    from_addr = parseaddr(get_header(headers, "From"))[1]

    if _domain_of(from_addr) == support_domain:
        print(f"FLAG thread {thread_id}: first message is FROM {support_domain}, not a customer query")
        return None

    if _is_automated_sender(from_addr):
        print(f"FLAG thread {thread_id}: first message is from an automated carrier sender ({from_addr}), not a genuine customer query")
        return None

    support_reply = None
    for message in messages[1:]:
        msg_headers = message.get("payload", {}).get("headers", [])
        msg_from_addr = parseaddr(get_header(msg_headers, "From"))[1]
        if _domain_of(msg_from_addr) == support_domain:
            support_reply = message
            break

    if support_reply is None:
        print(f"FLAG thread {thread_id}: no support reply found after the customer query")
        return None

    return customer_query, support_reply


def clean_email_text(text, strip_signature=False, signer_name=None):
    """Strip quoted/forwarded original content (Gmail-style "On ... wrote:"
    and Outlook-style "From:/Sent:/To:/Subject:" blocks) from an email body,
    so training data contains only that message's own words. Optionally also
    trims a trailing signature block (support_reply only -- a customer_query's
    own sign-off is part of their message).

    Real-world signatures here (Gmail/Outlook) don't emit the RFC 3676 "-- "
    delimiter, so the reliable cut point is the sender's own display name
    (from the From header, e.g. "Akash Vasan") appearing on its own line --
    that's always where the contact-card/confidentiality-notice boilerplate
    starts, whether or not a "Cheers," sign-off precedes it. Pass signer_name
    to enable that cut; the "-- " delimiter is still checked as a fallback.

    Conservative by design: each cleanup step only applies if its pattern is
    found, and any step that would delete everything (or nearly everything)
    is reverted -- better to leave leftover quote/signature text in a few
    rows than to silently blank out a genuine message.
    """
    if not text:
        return text

    working = text

    # 1. Cut everything from the earliest quoted-original marker or legal/PHI
    #    disclaimer footer onward, whichever appears first.
    candidates = [
        m.start() for m in (
            _QUOTE_HEADER_RE.search(working),
            _OUTLOOK_QUOTE_RE.search(working),
            _DISCLAIMER_RE.search(working),
        )
        if m and m.start() >= _MIN_KEPT_CHARS
    ]
    if candidates:
        working = working[: min(candidates)]

    # 2. Drop any remaining ">"-prefixed quoted lines and stray gmail_quote
    #    markers that survive HTML-tag stripping upstream.
    lines = working.splitlines()
    kept_lines = [
        line for line in lines
        if not line.strip().startswith(">") and "gmail_quote" not in line.lower()
    ]
    candidate = "\n".join(kept_lines).strip()
    if len(candidate) >= _MIN_KEPT_CHARS:
        working = candidate

    # 3. Cut at the sender's own name on its own line -- where the contact
    #    card / confidentiality notice boilerplate begins (reply only).
    if strip_signature:
        if signer_name and signer_name.strip():
            name_re = re.compile(
                rf"^\s*{re.escape(signer_name.strip())}\s*$", re.MULTILINE | re.IGNORECASE
            )
            name_match = name_re.search(working)
            if name_match and name_match.start() >= _MIN_KEPT_CHARS:
                working = working[: name_match.start()]

        # Fallback: standard "-- " signature delimiter, if present.
        sig_match = _SIGNATURE_RE.search(working)
        if sig_match and sig_match.start() >= _MIN_KEPT_CHARS:
            working = working[: sig_match.start()]

    working = working.strip()
    return working if working else text


def test_query_reply_extraction(thread_id, raw_threads_dir=RAW_THREADS_DIR):
    """Load a saved thread, identify its customer_query/support_reply pair,
    and print the extracted plain-text body for each (using
    extract_plain_text_body, reused from gmailExtractor.py) to sanity-check
    extraction against real data."""
    path = os.path.join(raw_threads_dir, f"{thread_id}.json")
    with open(path, encoding="utf-8") as f:
        thread_resource = json.load(f)

    result = identify_query_and_reply(thread_resource)
    if result is None:
        print(f"Thread {thread_id} was flagged/skipped; nothing to extract.")
        return

    customer_query, support_reply = result
    for label, message in (("customer_query", customer_query), ("support_reply", support_reply)):
        headers = message.get("payload", {}).get("headers", [])
        from_addr = get_header(headers, "From")
        subject = get_header(headers, "Subject")
        body = extract_plain_text_body(message.get("payload", {}))

        print(f"\n--- {label} ---")
        print(f"From: {from_addr}")
        print(f"Subject: {subject}")
        print(f"Body ({len(body)} chars):")
        print(body[:500])


def build_support_pairs_csv(raw_threads_dir=RAW_THREADS_DIR, output_path=SUPPORT_PAIRS_OUTPUT):
    """Loop over every saved thread, extract (customer_query, support_reply)
    pairs, clean the reply body, dedupe identical pairs, and write the result
    to output_path as a CSV (thread_id, customer_query, support_reply).

    Threads with no valid pair are skipped (identify_query_and_reply already
    logs why via FLAG lines). Returns (total_threads, valid_pairs, skipped).
    """
    filenames = sorted(f for f in os.listdir(raw_threads_dir) if f.endswith(".json"))
    total_threads = len(filenames)

    seen_pairs = set()
    rows = []
    skipped = 0

    for filename in filenames:
        thread_id = filename[: -len(".json")]
        path = os.path.join(raw_threads_dir, filename)
        with open(path, encoding="utf-8") as f:
            thread_resource = json.load(f)

        result = identify_query_and_reply(thread_resource)
        if result is None:
            skipped += 1
            continue

        customer_query, support_reply = result
        query_text = clean_email_text(extract_plain_text_body(customer_query.get("payload", {})))
        reply_headers = support_reply.get("payload", {}).get("headers", [])
        reply_signer_name = parseaddr(get_header(reply_headers, "From"))[0]
        reply_text = clean_email_text(
            extract_plain_text_body(support_reply.get("payload", {})),
            strip_signature=True,
            signer_name=reply_signer_name,
        )

        if not query_text.strip() or not reply_text.strip():
            print(f"FLAG thread {thread_id}: empty query or reply body after extraction")
            skipped += 1
            continue

        if len(_SALUTATION_RE.findall(query_text)) > 1:
            print(f"FLAG thread {thread_id}: customer_query has multiple salutations -- likely two messages pasted together")
            skipped += 1
            continue

        if _CANNED_REPLY_RE.search(reply_text):
            print(f"FLAG thread {thread_id}: support reply is a canned/boilerplate autoresponse")
            skipped += 1
            continue

        if len(reply_text) < _MIN_REPLY_CHARS:
            print(f"FLAG thread {thread_id}: support reply is too short ({len(reply_text)} chars) to be a substantive answer")
            skipped += 1
            continue

        dedupe_key = (query_text, reply_text)
        if dedupe_key in seen_pairs:
            print(f"Thread {thread_id}: duplicate pair, skipping")
            continue
        seen_pairs.add(dedupe_key)

        rows.append({
            "thread_id": thread_id,
            "customer_query": query_text,
            "support_reply": reply_text,
        })

    fieldnames = ["thread_id", "customer_query", "support_reply"]
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(rows)

    valid_pairs = len(rows)
    print(f"Total threads: {total_threads}")
    print(f"Valid pairs: {valid_pairs}")
    print(f"Skipped: {skipped}")
    print(f"Saved to {output_path}")

    return total_threads, valid_pairs, skipped


def main():
    parser = argparse.ArgumentParser(description="List Gmail thread IDs matching a query (IDs only, no message content).")
    parser.add_argument(
        "--profile",
        default="default",
        help="Identifies which mailbox's cached token to use. Default: 'default'.",
    )
    parser.add_argument(
        "--query",
        default="to:support@eshipglobal.com",
        help="Gmail search query. Default: 'to:support@eshipglobal.com'.",
    )
    parser.add_argument(
        "--after",
        default=None,
        help="Optional date range filter, e.g. 'after:2026/07/25'. Appended to --query.",
    )
    parser.add_argument(
        "--fetch-threads",
        action="store_true",
        help=f"Instead of listing thread IDs, read {THREAD_IDS_OUTPUT} and fetch each "
             f"thread's full content into {RAW_THREADS_DIR}/.",
    )
    parser.add_argument(
        "--test-extract",
        default=None,
        metavar="THREAD_ID",
        help=f"Load {RAW_THREADS_DIR}/THREAD_ID.json, identify its customer_query/"
             f"support_reply pair, and print each message's extracted plain-text body. "
             f"No auth needed.",
    )
    parser.add_argument(
        "--build-csv",
        action="store_true",
        help=f"Build {SUPPORT_PAIRS_OUTPUT} from every thread already saved in "
             f"{RAW_THREADS_DIR}/. No auth needed.",
    )
    args = parser.parse_args()

    if args.test_extract:
        test_query_reply_extraction(args.test_extract)
        return

    if args.build_csv:
        build_support_pairs_csv()
        return

    print(f"Authenticating with Gmail API (profile: {args.profile})...")
    service = authenticate(args.profile)

    if args.fetch_threads:
        with open(THREAD_IDS_OUTPUT) as f:
            thread_ids = json.load(f)

        print(f"Fetching {len(thread_ids)} thread(s) into {RAW_THREADS_DIR}/...")
        fetched, skipped = fetch_raw_threads(service, thread_ids)
        print(f"Done. Fetched {fetched} new thread(s), skipped {skipped} already saved.")
        return

    query = args.query
    if args.after:
        query = f"{query} {args.after}"

    print(f"Listing thread IDs for query: {query!r}")
    thread_ids = list_all_thread_ids(service, query=query)

    with open(THREAD_IDS_OUTPUT, "w") as f:
        json.dump(thread_ids, f)

    print(f"Total thread IDs found: {len(thread_ids)}")
    print(f"Saved to {THREAD_IDS_OUTPUT}")


if __name__ == "__main__":
    main()
