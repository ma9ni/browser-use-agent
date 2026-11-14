"""
Tests unitaires pour le module Source Scout (agents.intelligence.source_scout).
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from agents.intelligence.source_scout import SourceScout, clean_domain


class TestSourceScout(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_freelanceflow.db"

        # Simuler une table missions avec quelques entrées
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE missions (
                    id TEXT PRIMARY KEY,
                    source TEXT,
                    url TEXT
                )
            """)
            conn.execute("INSERT INTO missions VALUES ('m1', 'freework', 'https://www.free-work.com/1')")
            conn.execute("INSERT INTO missions VALUES ('m2', 'freework', 'https://www.free-work.com/2')")
            conn.execute("INSERT INTO missions VALUES ('m3', 'cherrypick', 'https://www.cherrypick.com/1')")
            conn.commit()

        self.scout = SourceScout(db_path=self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_clean_domain(self):
        self.assertEqual(clean_domain("https://www.free-work.com/fr/jobs"), "free-work.com")
        self.assertEqual(clean_domain("http://sub.plateforme.co.uk:8080/"), "sub.plateforme.co.uk")
        self.assertEqual(clean_domain(""), "")

    @patch("urllib.request.urlopen")
    def test_probe_url_success(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.headers.get.return_value = "application/json"
        mock_resp.read.return_value = b'{"jobs": []}'
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        res = self.scout.probe_url("https://example.com/api")
        self.assertTrue(res["reachable"])
        self.assertEqual(res["status"], 200)
        self.assertTrue(res["is_json"])
        self.assertFalse(res["is_rss"])
        self.assertIsNone(res["error"])

    def test_sync_automated_sources(self):
        synced = self.scout.sync_automated_sources()
        self.assertGreaterEqual(len(synced), 10)

        # Vérifier que Free-Work a bien compté 2 missions
        fw = next((s for s in synced if s["id"] == "src_freework"), None)
        self.assertIsNotNone(fw)
        self.assertEqual(fw["items_count"], 2)
        self.assertEqual(fw["is_automated"], 1)
        self.assertEqual(fw["status"], "automated")

    @patch("urllib.request.urlopen")
    def test_evaluate_candidates_and_db_persistence(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.headers.get.return_value = "application/json"
        mock_resp.read.return_value = b'{"status": "ok"}'
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        custom_catalog = [
            {
                "name": "TestJobBoard",
                "url": "https://testjobs.example.com",
                "api_test_url": "https://testjobs.example.com/api",
                "category": "Remote Tech",
                "type_hint": "API JSON",
            }
        ]

        results = self.scout.evaluate_candidates(candidates=custom_catalog, sync_automated=False)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["name"], "TestJobBoard")
        self.assertEqual(results[0]["http_status"], 200)

        # Vérifier la présence en base SQLite
        candidates_in_db = self.scout.get_discovered_sources(is_automated=0)
        found = any(c["name"] == "TestJobBoard" for c in candidates_in_db)
        self.assertTrue(found)

    def test_get_sources_overview_master_catalog(self):
        overview = self.scout.get_sources_overview()
        # Le catalogue maître contient plus de 50 plateformes
        self.assertGreaterEqual(overview["total_sources"], 50)
        self.assertGreaterEqual(overview["automated_count"], 10)
        self.assertGreaterEqual(overview["p1_count"], 15)
        self.assertEqual(overview["total_items_scraped"], 3)  # 2 freework + 1 cherrypick


if __name__ == "__main__":
    unittest.main()
