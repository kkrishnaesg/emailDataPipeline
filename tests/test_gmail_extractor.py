import base64
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gmailExtractor


class GmailExtractorTests(unittest.TestCase):
    def test_should_include_sender_for_external_domains_only(self):
        self.assertFalse(gmailExtractor.should_include_sender("person@eshipglobal.com", "eshipglobal.com"))
        self.assertFalse(gmailExtractor.should_include_sender("person@support.eshipglobal.com", "eshipglobal.com"))
        self.assertTrue(gmailExtractor.should_include_sender("person@gmail.com", "eshipglobal.com"))
        self.assertTrue(gmailExtractor.should_include_sender("", "eshipglobal.com"))

    def test_extract_plain_text_body_strips_html_tags(self):
        html_payload = {
            "mimeType": "multipart/alternative",
            "parts": [
                {
                    "mimeType": "text/html",
                    "body": {"data": base64.b64encode(b"Hello <b>world</b>").decode("ascii")},
                }
            ],
        }

        self.assertEqual(gmailExtractor.extract_plain_text_body(html_payload), "Hello world")


if __name__ == "__main__":
    unittest.main()
