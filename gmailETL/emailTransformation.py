"""Normalize email subjects and bodies for downstream collection."""

import html
import json
import os
import re
from html.parser import HTMLParser


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in {"script", "style", "head", "title"}:
            self.hidden += 1
        if tag.lower() in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag.lower() in {"script", "style", "head", "title"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def remove_html(value):
    parser = _HTMLText()
    parser.feed(html.unescape(value or ""))
    return "".join(parser.parts)


def _clean_whitespace(value):
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n[ \t]*\n[ \t]*\n+", "\n\n", value)
    return value.strip()


# Keep the labels consistent so records can be grouped without retaining IDs.
_IDENTIFIER_PATTERNS = [
    (r"\b(?:order|ord|purchase)[ -]?(?:number|no|#|id)?\s*[:#-]?\s*[A-Z0-9][A-Z0-9-]{3,}\b", "<order-number>"),
    (r"\b(?:tracking|track|awb)[ -]?(?:number|no|#|id)?\s*[:#-]?\s*[A-Z0-9][A-Z0-9-]{5,}\b", "<tracking-number>"),
    (r"\b(?:shipment|case|ticket|claim|invoice|reference|ref)[ -]?(?:number|no|#|id)?\s*[:#-]?\s*[A-Z0-9][A-Z0-9-]{3,}\b", "<reference-number>"),
    (r"\b[A-Z]{2,5}\d{6,}\b", "<reference-number>"),
    (r"\b\d{10,}\b", "<numeric-id>"),
    (r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", "<email>"),
    (r"(?<!\w)(?:\+?\d[\d ()-]{8,}\d)(?!\w)", "<phone-number>"),
]


def replace_sensitive_ids(value):
    for pattern, placeholder in _IDENTIFIER_PATTERNS:
        value = re.sub(pattern, placeholder, value, flags=re.IGNORECASE)
    return value


def strip_email_wrappers(value):
    """Remove common reply headers, signatures, and polite closing lines."""
    value = re.split(r"^\s*(?:On .+ wrote:|From:\s*.+)$", value, maxsplit=1, flags=re.I | re.M)[0]
    value = re.split(r"^\s*--\s*$", value, maxsplit=1, flags=re.M)[0]
    closing = re.compile(
        r"^\s*(?:hi|hello|hey|thanks?|thank you|thankyou|regards?|best(?: regards)?|cheers?|cheerio|"
        r"sincerely|faithfully|kind regards|warm regards|many thanks)[,!:.]?\s*$",
        re.I,
    )
    lines = value.splitlines()
    for index, line in enumerate(lines):
        if closing.match(line) and index > 0:
            lines = lines[:index]
            break
    while lines and (not lines[-1].strip() or closing.match(lines[-1])):
        lines.pop()
    return "\n".join(lines)


def transform_text(value):
    value = remove_html(value)
    value = strip_email_wrappers(value)
    value = replace_sensitive_ids(value)
    return _clean_whitespace(value)


def transform_record(record):
    transformed = dict(record)
    transformed["subject"] = transform_text(record.get("subject", ""))
    transformed["body"] = transform_text(record.get("body", ""))
    # Raw headers can contain personal data and are intentionally omitted.
    transformed.pop("headers", None)
    return transformed


def transform_records(records):
    return [transform_record(record) for record in records]


def main(input_path=None, output_path=None):
    input_path = input_path or os.path.join(os.path.dirname(__file__), "Data", "email_data.json")
    output_path = output_path or os.path.join(os.path.dirname(__file__), "Data", "email_data_transformed.json")
    with open(input_path, encoding="utf-8") as file:
        records = json.load(file)
    transformed = transform_records(records)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as file:
        json.dump(transformed, file, indent=2, ensure_ascii=False)
    return transformed


if __name__ == "__main__":
    main()
