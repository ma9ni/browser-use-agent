"""
Tests unitaires pour le module International Scraper (RemoteOK & WeWorkRemotely).
"""

import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from agents.playwright.international_scraper import (
    InternationalScraper,
    RemoteOKScraper,
    WeWorkRemotelyScraper,
    strip_html_tags,
)


class TestInternationalScraperHelpers(unittest.TestCase):
    def test_strip_html_tags(self):
        self.assertEqual(strip_html_tags("<p>Hello <b>World</b></p>"), "Hello World")
        self.assertEqual(strip_html_tags("No tags here"), "No tags here")
        self.assertEqual(strip_html_tags("&amp; &lt; &gt;"), "& < >")
        self.assertEqual(strip_html_tags(None), "")
        self.assertEqual(strip_html_tags(""), "")


class TestRemoteOKScraper(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.scraper = RemoteOKScraper(
            queries=["devops", "sre"],
            min_tjm=400,
            output_dir=self.temp_dir.name,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_normalize_item_valid(self):
        raw_item = {
            "id": "12345",
            "position": "Senior DevOps Engineer",
            "company": "Tech Corp",
            "tags": ["devops", "kubernetes", "aws"],
            "location": "Worldwide",
            "salary_min": 120000,
            "salary_max": 150000,
            "description": "<p>Looking for a <b>Kubernetes</b> expert.</p>",
            "apply_url": "https://remoteok.com/apply/12345",
            "epoch": 1700000000,
        }
        res = self.scraper.normalize_item(raw_item, matched_query="devops")
        self.assertIsNotNone(res)
        self.assertEqual(res["id"], "12345")
        self.assertEqual(res["title"], "Senior DevOps Engineer")
        self.assertEqual(res["company"], "Tech Corp")
        self.assertIn("kubernetes", res["skills"])
        self.assertEqual(res["remote_mode"], "full")
        self.assertIn("120 000$ - 150 000$", res["annual_salary"])
        self.assertIn("devops", res["matched_queries"])

    def test_normalize_item_missing_required(self):
        # Missing ID
        self.assertIsNone(self.scraper.normalize_item({"position": "DevOps"}, "devops"))
        # Missing position
        self.assertIsNone(self.scraper.normalize_item({"id": "123"}, "devops"))

    def test_normalize_item_filtered_by_min_tjm(self):
        raw_item = {
            "id": "999",
            "position": "Junior DevOps",
            "salary_min": 30000,
            "salary_max": 40000,  # ~181$/j max < 400$/j
        }
        res = self.scraper.normalize_item(raw_item, matched_query="devops")
        self.assertIsNone(res)

    @patch("urllib.request.urlopen")
    def test_fetch_api_success(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'[{"legal": "info"}, {"id": "101", "position": "SRE"}]'
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        items = self.scraper._fetch_api("devops")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "101")


class TestWeWorkRemotelyScraper(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.scraper = WeWorkRemotelyScraper(
            queries=["devops", "cloud"],
            output_dir=self.temp_dir.name,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_normalize_item_rss(self):
        item = {
            "title": "Stripe: Senior Cloud Infrastructure Engineer",
            "link": "https://weworkremotely.com/jobs/123456",
            "id": "https://weworkremotely.com/jobs/123456",
            "pub_date": "Wed, 10 Nov 2026 12:00:00 +0000",
            "description": "<p>We are seeking a Cloud Infrastructure Engineer with Terraform expertise.</p>",
        }
        res = self.scraper.normalize_item(item)
        self.assertIsNotNone(res)
        self.assertEqual(res["company"], "Stripe")
        self.assertEqual(res["title"], "Senior Cloud Infrastructure Engineer")
        self.assertEqual(res["remote_mode"], "full")
        self.assertIn("Terraform expertise", res["description"])


class TestInternationalScraperAggregate(unittest.IsolatedAsyncioTestCase):
    async def test_scrape_all(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            aggregator = InternationalScraper(output_dir=temp_dir)
            with patch.object(
                aggregator.remoteok, "scrape_all", new_callable=AsyncMock
            ) as mock_ro, patch.object(
                aggregator.wwr, "scrape_all", new_callable=AsyncMock
            ) as mock_wwr:
                mock_ro.return_value = {"total_scraped": 10, "new_missions": 5}
                mock_wwr.return_value = {"total_scraped": 8, "new_missions": 4}

                res = await aggregator.scrape_all()
                self.assertEqual(res["total_scraped"], 18)
                self.assertEqual(res["new_missions_count"], 9)


if __name__ == "__main__":
    unittest.main()
