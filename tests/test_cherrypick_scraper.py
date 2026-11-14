"""
Tests unitaires pour le scrappeur Playwright Cherry Pick (agents.playwright.cherrypick_scraper).
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agents.playwright.cherrypick_scraper import (
    CherryPickScraper,
    parse_tjm_range,
    resolve_location,
    strip_html_tags,
)


class TestCherryPickScraper(unittest.TestCase):
    def test_parse_tjm_range(self):
        self.assertEqual(parse_tjm_range("550-650 €/j"), (550, 650))
        self.assertEqual(parse_tjm_range("600 €/j (À partir de)"), (600, 600))
        self.assertEqual(parse_tjm_range("65000 €/an"), (None, None))
        self.assertEqual(parse_tjm_range("Non précisé"), (None, None))
        self.assertEqual(parse_tjm_range(None), (None, None))

    def test_resolve_location(self):
        self.assertEqual(resolve_location("ile-de-france"), ("Paris", 48.8566, 2.3522))
        self.assertEqual(resolve_location("IDF"), ("Paris", 48.8566, 2.3522))
        self.assertEqual(resolve_location("lyon"), ("Lyon", 45.7640, 4.8357))
        self.assertEqual(resolve_location("all"), ("", None, None))

    def test_strip_html_tags(self):
        raw = "<p><em>Devops</em> Cloud <b>Azure</b> &amp; Kubernetes</p>"
        self.assertEqual(strip_html_tags(raw), "Devops Cloud Azure & Kubernetes")

    def test_normalize_api_mission(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = CherryPickScraper(
                queries=["SRE", "DevOps"],
                location="ile-de-france",
                min_tjm=550,
                output_dir=tmpdir,
            )
            raw_job = {
                "id": 6805,
                "name": "<em>Devops</em> Cloud Azure (H/F)",
                "slug": "devops-cloud-azure-h-f-france-paris-6805-6ae0bba22b6a8",
                "mission_type": "short",
                "minimum_rate": "600",
                "maximum_rate": "650",
                "is_rates_depending_experience": True,
                "start_date": "2026-11-15T00:00:00",
                "duration": 6,
                "description": "<p>Mission <b>SRE / DevOps</b> sur Azure et Terraform.</p>",
                "company": {"id": 8, "name": "Cherry Pick"},
                "contract_type": {"id": 1, "name": "Freelance"},
                "city": "<em>Paris</em>",
                "postal_code": "75000",
                "country": {"id": "FR", "name": "France"},
                "created_at": "2026-11-12T10:00:00",
                "displacement": "partially_remote_3",
                "skills": [
                    {"id": 1, "name": "Kubernetes"},
                    {"id": 2, "name": "Terraform"},
                    {"id": 3, "name": "Cloud Azure"},
                ],
            }

            norm = scraper.normalize_api_mission(raw_job, query="DevOps")
            self.assertIsNotNone(norm)
            expected_keys = {
                "id",
                "source",
                "slug",
                "title",
                "company",
                "tjm_label",
                "tjm_min",
                "tjm_max",
                "annual_salary",
                "location",
                "remote_mode",
                "remote_label",
                "duration",
                "start_date",
                "contracts",
                "skills",
                "matched_queries",
                "published_at",
                "url",
                "description",
            }
            self.assertTrue(expected_keys.issubset(set(norm.keys())))
            self.assertEqual(norm["id"], "6805")
            self.assertEqual(norm["source"], "cherrypick")
            self.assertEqual(norm["title"], "Devops Cloud Azure (H/F)")
            self.assertEqual(norm["company"], "Cherry Pick")
            self.assertEqual(norm["tjm_min"], 600)
            self.assertEqual(norm["tjm_max"], 650)
            self.assertEqual(norm["tjm_label"], "600-650 €/j (À partir de)")
            self.assertEqual(norm["location"], "Paris (75000)")
            self.assertEqual(norm["remote_mode"], "partial")
            self.assertIn("3j/semaine", norm["remote_label"])
            self.assertEqual(norm["duration"], "6 mois")
            self.assertEqual(norm["start_date"], "2026-11-15")
            self.assertEqual(norm["skills"], ["Kubernetes", "Terraform", "Cloud Azure"])
            self.assertEqual(norm["matched_queries"], ["DevOps"])
            self.assertEqual(
                norm["url"],
                "https://app.cherry-pick.io/ext/missions/devops-cloud-azure-h-f-france-paris-6805-6ae0bba22b6a8",
            )
            self.assertEqual(norm["description"], "Mission SRE / DevOps sur Azure et Terraform.")

    def test_store_save_and_export_and_change_tracking(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = CherryPickScraper(
                queries=["SRE", "DevOps"],
                location="ile-de-france",
                min_tjm=550,
                output_dir=tmpdir,
            )
            mission = {
                "id": "6805",
                "source": "cherrypick",
                "slug": "devops-cloud-azure-6805",
                "title": "Ingénieur SRE / DevOps Cloud",
                "company": "Cherry Pick",
                "tjm_label": "550 €/j",
                "tjm_min": 550,
                "tjm_max": 550,
                "annual_salary": None,
                "location": "Paris (75000)",
                "remote_mode": "partial",
                "remote_label": "Partiellement à distance : 2j/semaine dans les locaux",
                "duration": "12 mois",
                "start_date": "2026-11-15",
                "contracts": ["Freelance"],
                "skills": ["Kubernetes", "Terraform", "AWS"],
                "matched_queries": ["SRE"],
                "published_at": "2026-11-12T10:00:00",
                "url": "https://app.cherry-pick.io/ext/missions/devops-cloud-azure-6805",
                "description": "Mission SRE Kubernetes AWS.",
            }

            # 1er passage : nouvelle mission
            res1 = scraper.store.save_and_export([mission], scraped_at="2026-11-12T12:00:00")
            self.assertEqual(res1["new_missions_count"], 1)
            self.assertEqual(res1["updated_missions_count"], 0)

            # 2e passage identique : aucun changement
            res2 = scraper.store.save_and_export([mission], scraped_at="2026-11-12T12:30:00")
            self.assertEqual(res2["new_missions_count"], 0)
            self.assertEqual(res2["updated_missions_count"], 0)

            # 3e passage : hausse de TJM à 650 €/j
            mission_updated = dict(mission)
            mission_updated["tjm_label"] = "650 €/j"
            mission_updated["tjm_min"] = 650
            mission_updated["tjm_max"] = 650
            mission_updated["matched_queries"] = ["DevOps"]
            res3 = scraper.store.save_and_export(
                [mission_updated], scraped_at="2026-11-12T13:00:00", export_files=True
            )
            self.assertEqual(res3["new_missions_count"], 0)
            self.assertEqual(res3["updated_missions_count"], 1)

            self.assertTrue(Path(scraper.db_path).exists())
            self.assertTrue(Path(scraper.json_path).exists())
            self.assertTrue(Path(scraper.csv_path).exists())

            with open(scraper.json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["metadata"]["source"], "cherrypick")
            self.assertEqual(data["metadata"]["total_missions"], 1)
            self.assertEqual(data["missions"][0]["tjm_max"], 650)
            self.assertEqual(data["missions"][0]["matched_queries"], ["SRE", "DevOps"])

            with sqlite3.connect(scraper.db_path) as conn:
                row = conn.execute(
                    "SELECT first_seen_at, last_seen_at, update_count FROM missions WHERE id = '6805' OR id = 'cherrypick:6805'"
                ).fetchone()
            self.assertEqual(row, ("2026-11-12T12:00:00", "2026-11-12T13:00:00", 1))


if __name__ == "__main__":
    unittest.main()
