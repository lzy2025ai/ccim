"""网页图标和标题（#1066）。"""
import os
import re
import unittest

from ccim.platform import static_file

WEB = os.path.join(os.path.dirname(__file__), "..", "ccim", "web.html")


class SiteIconTest(unittest.TestCase):
    def test_icons_served(self):
        data, mime = static_file("/favicon.svg")
        self.assertEqual(mime, "image/svg+xml")
        self.assertIn(b"<svg", data)
        for p in ("/icon-192.png", "/icon-512.png", "/apple-touch-icon.png"):
            data, mime = static_file(p)
            self.assertTrue(data.startswith(b"\x89PNG"), p)

    def test_page_links_svg_icon(self):
        head = open(WEB, encoding="utf-8").read().split("</head>", 1)[0]
        self.assertRegex(head, r'rel="icon" type="image/svg\+xml" href="/favicon\.svg')

    def test_title_has_no_count(self):
        src = open(WEB, encoding="utf-8").read()
        self.assertFalse(re.search(r"document\.title\s*=\s*\(", src))
