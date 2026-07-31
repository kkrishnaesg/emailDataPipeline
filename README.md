# Gmail Support Mailbox Extractor

Pulls emails out of `support@company.com` via the official Gmail API and writes a CSV
(`Sender | Subject | Body | Date`) for ML dataset building. Read-only — it cannot send,
delete, label, or reroute anything, and it never touches filters, forwarding, or delegation
settings.

---

## 1. Prerequisites

- macOS
- Python 3.9+ (check with `python3 --version`)
- Access to log into `support@company.com` in a browser (for the one-time consent step), or
  Google Workspace admin access if you go the service-account route in §7

---

## 2. Google Cloud Console setup

1. Go to [console.cloud.google.com](https://console.cloud.google.com) and sign in.
2. **Create a project**: click the project dropdown (top bar) → **New Project** → name it
   (e.g. "support-mailbox-extractor") → **Create**.
3. **Enable the Gmail API**: in the left sidebar, go to **APIs & Services → Library**, search
   "Gmail API", click it, then **Enable**.
4. **Configure the OAuth consent screen**: **APIs & Services → OAuth consent screen**.
   - User type: **Internal** if your Workspace admin allows it (keeps this restricted to your
     organization); otherwise **External**.
   - Fill in app name, support email, developer contact email.
   - Under **Scopes**, you don't need to add anything manually here — the script requests
     `gmail.readonly` at runtime.
   - If using External + "Testing" publish status, add `support@company.com` (or whichever
     account you'll authenticate as) under **Test users**, or the consent screen will reject
     the login.
5. **Create the OAuth client**: go to **Menu → Google Auth Platform → Clients** (this replaced
   the older "Credentials → Create Credentials → OAuth client ID" path).
   - **Create Client → Application type: Desktop app** → give it a name → **Create**.
   - Download the resulting JSON, rename it to `credentials.json`, and place it in the same
     folder as `gmail_extractor.py`.

---

## 3. Local environment

```bash
cd EmailExtractor
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

`requirements.txt` contains:
```
google-api-python-client>=2.100.0
google-auth-httplib2>=0.2.0
google-auth-oauthlib>=1.2.0
```

---

## 4. Authentication (first run)

```bash
python gmailExtractor.py --max-threads 25

```

On first run this opens a browser window. **Log in as `support@company.com`** (not your
personal account) and grant the read-only Gmail permission. The script caches the resulting
token in `token.json` in the same folder — subsequent runs won't prompt again unless the
token is revoked or the scope changes. Treat both `credentials.json` and `token.json` as
secrets: don't commit them to version control.

---

## 5. Running it

```bash
# Basic run, writes emails.csv
python gmail_extractor.py

# Custom output path
python gmail_extractor.py --output support_emails.csv

# Filter with Gmail search syntax (same syntax as the Gmail search bar)
python gmail_extractor.py --query "after:2026/01/01 before:2026/07/01"
python gmail_extractor.py --query "label:INBOX -label:SPAM"

# Cap the number of emails pulled (useful for a quick test batch)
python gmail_extractor.py --max-emails 500
```

Output columns: `Sender, Subject, Body, Date`. `Sender` is the bare email address (display
names like `"Support Bot" <support@x.com>` are stripped down to `support@x.com`). `Date` is
Gmail's own receipt timestamp in UTC, which is more reliable than trusting the sender's own
`Date:` header. `Body` is plain text; if a message has no `text/plain` part (HTML-only email),
the script falls back to stripping tags from the HTML part so the field is never blank.

---

## 6. Scaling to thousands of emails

The script already handles this without changes:

- **Pagination**: `messages.list` is paginated automatically (500 IDs per page).
- **Streaming writes**: rows are written to the CSV as they're fetched, so memory use stays
  flat whether you're processing 10 emails or 100,000.
- **Backoff**: transient errors (HTTP 429/500/502/503) are retried automatically with
  exponential backoff.

**Quota math, if you want to plan a large pull:** as of Google's May 2026 update to Gmail API
usage limits, `messages.get` costs 20 quota units and each user is capped at 6,000 quota
units/minute, so you can pull roughly 300 full messages per minute per authenticated user
before you'd hit a rate limit (the built-in backoff absorbs the occasional overshoot). At that
rate, 10,000 emails is roughly half an hour. `messages.list` is cheap (5 units/call, 500
IDs/call) and won't be the bottleneck. These limits are per Google Cloud project and can
change — check the live numbers at
[developers.google.com/workspace/gmail/api/reference/quota](https://developers.google.com/workspace/gmail/api/reference/quota)
before a large production run.

---

## 7. Production note: skipping the browser login (optional, for later)

The OAuth flow above requires a human to click "Allow" once in a browser as
`support@company.com`. That's fine for now. When this moves from a one-off dataset pull to a
scheduled/automated job, the more robust pattern for a shared Workspace mailbox is a **service
account with domain-wide delegation**, which runs headlessly with no browser step:

1. In Google Cloud Console: **IAM & Admin → Service Accounts → Create Service Account**.
2. Under that service account, create a key and enable domain-wide delegation.
3. A **Google Workspace super admin** goes to **Admin console → Security → API controls →
   Domain-wide delegation**, adds the service account's Client ID, and authorizes it for the
   `https://www.googleapis.com/auth/gmail.readonly` scope.
4. In code, the service account impersonates `support@company.com` directly (via
   `credentials.with_subject("support@company.com")`) instead of running `InstalledAppFlow`.

This is a different auth path from what's in `gmail_extractor.py` right now — happy to build
it out when you're ready to move past the prototype stage; it doesn't change anything else
about how the script extracts or writes data.

---

## 8. Troubleshooting

**`Missing credentials.json`**
`credentials.json` isn't in the working directory, or wasn't renamed correctly after
downloading from Cloud Console. Re-download from **APIs & Services → Credentials** if needed.

**Browser says "Google hasn't verified this app"**
Expected for an app still in "Testing" publish status. Click **Advanced → Go to
{project name} (unsafe)** to proceed — this is safe for your own OAuth client, it's just
Google's generic warning for unverified apps. Make sure the account you're logging in as is
listed under **Test users** on the consent screen, or this will fail outright.

**`Error 400: redirect_uri_mismatch`**
The OAuth client was created as the wrong type. It must be **Desktop app**, not "Web
application" — recreate the client under **Google Auth Platform → Clients** if needed.

**`invalid_grant` / token errors on a later run**
The cached token expired or was revoked (e.g. password change, org policy, or 7-day expiry
for apps still in Testing publish status). Delete `token.json` and rerun — it'll re-prompt the
browser login once.

**`HttpError 403: insufficient permission` or `PERMISSION_DENIED`**
The authenticated account doesn't have access to the mailbox, or the OAuth consent screen's
scope doesn't match `SCOPES` in the script (`gmail.readonly`). Re-check the consent screen
config and confirm you logged in as `support@company.com`, not a personal account.

**Rows have an empty `Body`**
Very rare — happens only if a message has neither a `text/plain` nor `text/html` part (e.g. a
notification email that's pure attachment/metadata). Worth spot-checking a handful of empty
rows against the original message in Gmail to confirm.

**Script seems stuck / slow on a big pull**
Normal at scale — it's paced by Gmail's per-minute quota (see §6) and by the backoff retries
if you get rate-limited. The `Processed X/Y` progress line prints every 25 messages so you can
confirm it's still moving.

**CSV looks garbled in Excel**
The script writes with `utf-8-sig` encoding specifically so Excel on macOS handles accented
characters and non-Latin text correctly. If you're opening it in something else and see mangled
text, force that tool to import as UTF-8.
