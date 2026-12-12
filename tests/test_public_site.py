from html.parser import HTMLParser
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import urlsplit
from xml.etree import ElementTree


PROJECT = Path(__file__).resolve().parents[1]


class PageLinks(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.links = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in {"a", "link"} and "href" in attributes:
            self.links.append(attributes)


class PublicSiteTests(unittest.TestCase):
    def test_staging_has_two_languages_and_the_same_installable_package(self):
        with TemporaryDirectory() as folder:
            temp = Path(folder)
            site = temp / "site"
            release = temp / "release"
            site_url = "https://example.test/apple-contacts-audit"
            repository = "https://github.com/example/apple-contacts-audit"
            subprocess.run(
                [sys.executable, "-B", PROJECT / "scripts/build_site.py",
                 "--version", "0.7.0", "--out", site, "--site-url", site_url,
                 "--repository-url", repository],
                check=True, capture_output=True, text=True,
            )
            subprocess.run(
                [sys.executable, "-B", PROJECT / "scripts/build_release.py",
                 "--version", "0.7.0", "--out", release],
                check=True, capture_output=True, text=True,
            )

            localized = {"en": f"{site_url}/", "ru": f"{site_url}/ru/"}
            for language, filename in [("en", "index.html"), ("ru", "ru/index.html")]:
                page = site / filename
                links = PageLinks(page.read_text(encoding="utf-8")).links
                self.assertEqual([link["href"] for link in links if link.get("rel") == "canonical"],
                                 [localized[language]])
                self.assertEqual(
                    {link["hreflang"]: link["href"] for link in links
                     if link.get("rel") == "alternate"},
                    {**localized, "x-default": localized["en"]},
                )
                self.assertIn(repository, [link["href"] for link in links])
                for link in links:
                    url = urlsplit(link["href"])
                    if not url.scheme and url.path:
                        self.assertTrue((page.parent / url.path).is_file(), link["href"])

            sitemap = ElementTree.parse(site / "sitemap.xml")
            self.assertEqual({node.text for node in sitemap.iterfind(".//{*}loc")}, set(localized.values()))
            self.assertEqual(
                (site / "downloads/apple-contacts-audit.zip").read_bytes(),
                (release / "apple-contacts-audit-0.7.0.zip").read_bytes(),
            )
            self.assertEqual((site / "examples/contacts.vcf").read_bytes().count(b"BEGIN:VCARD"), 4)


if __name__ == "__main__":
    unittest.main()
