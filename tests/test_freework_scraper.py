"""
Tests unitaires pour le scrappeur Playwright Free-Work (agents.playwright.freework_scraper).
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agents.playwright.freework_scraper import (
    FreeWorkScraper,
    parse_tjm_range,
    resolve_location,
    strip_html_tags,
    unflatten_nuxt,
)


class TestFreeWorkScraper(unittest.TestCase):
    def test_parse_tjm_range(self):
        self.assertEqual(parse_tjm_range("600-650 €"), (600, 650))
        self.assertEqual(parse_tjm_range("700 €⁄j"), (700, 700))
        self.assertEqual(parse_tjm_range("Non précisé"), (None, None))
        self.assertEqual(parse_tjm_range(None), (None, None))

    def test_resolve_location(self):
        self.assertEqual(resolve_location("ile-de-france"), "fr~ile-de-france~~")
        self.assertEqual(resolve_location("IDF"), "fr~ile-de-france~~")
        self.assertEqual(resolve_location("paris"), "fr~ile-de-france~paris~")
        self.assertEqual(resolve_location("all"), "")

    def test_strip_html_tags(self):
        raw = "<p>Bonjour <strong>SRE</strong><br/>Mission &amp; Cloud</p>"
        self.assertEqual(strip_html_tags(raw), "Bonjour SRE\nMission & Cloud")

    def test_unflatten_nuxt(self):
        arr = [
            {"title": 1, "skills": 2, "reactiveVal": 5},
            "Ingénieur SRE",
            [3, 4],
            "Kubernetes",
            "Terraform",
            ["Reactive", 6],
            {"nested": 1},
        ]
        res = unflatten_nuxt(arr, 0)
        self.assertEqual(res["title"], "Ingénieur SRE")
        self.assertEqual(res["skills"], ["Kubernetes", "Terraform"])
        self.assertEqual(res["reactiveVal"], {"nested": "Ingénieur SRE"})

    def test_sqlite_json_csv_exports_and_deduplication(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FreeWorkScraper(
                queries=["SRE", "DevOps"],
                location="ile-de-france",
                min_tjm=550,
                output_dir=tmpdir,
            )
            sample_missions = [
                {
                    "id": "1001",
                    "slug": "sre-kubernetes",
                    "title": "Ingénieur SRE Kubernetes",
                    "company": "TechCorp",
                    "tjm_label": "650-750 €",
                    "tjm_min": 650,
                    "tjm_max": 750,
                    "annual_salary": None,
                    "location": "Paris, Île-de-France",
                    "remote_mode": "partial",
                    "remote_label": "Télétravail partiel",
                    "duration": "12 mois",
                    "start_date": "Dès que possible",
                    "contracts": ["contractor"],
                    "skills": ["Kubernetes", "Terraform", "AWS"],
                    "matched_queries": ["SRE", "DevOps"],
                    "published_at": "2026-11-12T10:00:00+01:00",
                    "url": "https://www.free-work.com/fr/tech-it/job-mission/sre/sre-kubernetes",
                    "description": "Mission SRE Cloud AWS.",
                }
            ]

            # 1er passage : la mission est nouvelle (TJM 550 €)
            sample_missions[0]["tjm_label"] = "550 €"
            sample_missions[0]["tjm_min"] = 550
            sample_missions[0]["tjm_max"] = 550
            new_first, upd_first = scraper.save_to_sqlite(sample_missions, scraped_at="2026-11-12T12:00:00")
            self.assertEqual(len(new_first), 1)
            self.assertEqual(len(upd_first), 0)

            # 2e passage identique : 0 nouvelle, 0 mise à jour
            new_second, upd_second = scraper.save_to_sqlite(sample_missions, scraped_at="2026-11-12T12:30:00")
            self.assertEqual(len(new_second), 0)
            self.assertEqual(len(upd_second), 0)

            # 3e passage : le TJM passe de 550 € à 650 € -> détecté comme mise à jour + historisé !
            sample_missions[0]["tjm_label"] = "650 €"
            sample_missions[0]["tjm_min"] = 650
            sample_missions[0]["tjm_max"] = 650
            new_third, upd_third = scraper.save_to_sqlite(sample_missions, scraped_at="2026-11-12T13:00:00")
            self.assertEqual(len(new_third), 0)
            self.assertEqual(len(upd_third), 1)
            self.assertEqual(
                upd_third[0]["last_changes"]["tjm_max"],
                {"old": 550, "new": 650},
            )
            self.assertEqual(upd_third[0]["update_count"], 1)

            scraper.export_json(
                sample_missions,
                new_count=len(new_third),
                updated_count=len(upd_third),
                scraped_at="2026-11-12T13:00:00",
            )
            scraper.export_csv(sample_missions)

            # Vérifications des fichiers générés
            self.assertTrue(Path(scraper.db_path).exists())
            self.assertTrue(Path(scraper.json_path).exists())
            self.assertTrue(Path(scraper.csv_path).exists())

            with open(scraper.json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["metadata"]["total_missions"], 1)
            self.assertEqual(data["metadata"]["updated_missions_count"], 1)
            self.assertEqual(data["missions"][0]["tjm_max"], 650)
            self.assertEqual(len(data["missions"][0]["changes_history"]), 1)

            with sqlite3.connect(scraper.db_path) as conn:
                row = conn.execute(
                    "SELECT first_seen_at, last_seen_at, update_count FROM missions WHERE id = '1001'"
                ).fetchone()
                changes_rows = conn.execute(
                    "SELECT field_name, old_value, new_value FROM mission_changes WHERE mission_id = '1001'"
                ).fetchall()
            self.assertEqual(row, ("2026-11-12T12:00:00", "2026-11-12T13:00:00", 1))
            self.assertIn(("tjm_max", "550", "650"), changes_rows)


if __name__ == "__main__":
    unittest.main()
