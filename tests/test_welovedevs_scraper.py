"""
Tests unitaires pour le scrappeur Playwright WeLoveDevs (agents.playwright.welovedevs_scraper).
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agents.playwright.welovedevs_scraper import (
    WeLoveDevsScraper,
    extract_tjm_from_text,
    format_timestamp_iso,
    parse_tjm_range,
    resolve_location,
    strip_html_tags,
)


class TestWeLoveDevsScraper(unittest.TestCase):
    def test_parse_tjm_range(self):
        self.assertEqual(parse_tjm_range("600-650 €/j"), (600, 650))
        self.assertEqual(parse_tjm_range("700 €"), (700, 700))
        self.assertEqual(parse_tjm_range("Non précisé"), (None, None))
        self.assertEqual(parse_tjm_range(None), (None, None))

    def test_extract_tjm_from_text(self):
        self.assertEqual(
            extract_tjm_from_text("Mission longue durée. TJM : 600 - 700 € HT."),
            ("600-700 €/j", 600, 700),
        )
        self.assertEqual(
            extract_tjm_from_text("Rémunération : 650 €/jour selon profil."),
            ("650 €/j", 650, 650),
        )
        self.assertEqual(
            extract_tjm_from_text("Salaire annuel 60k€ - 70k€"),
            (None, None, None),
        )

    def test_resolve_location(self):
        self.assertEqual(resolve_location("ile-de-france"), "Paris, Île-de-France, France")
        self.assertEqual(resolve_location("IDF"), "Paris, Île-de-France, France")
        self.assertEqual(resolve_location("paris"), "Paris, France")
        self.assertEqual(resolve_location("all"), "")

    def test_strip_html_tags(self):
        raw = "<p>Bonjour <strong>SRE</strong><br/>Mission &amp; Cloud</p>"
        self.assertEqual(strip_html_tags(raw), "Bonjour SRE\nMission & Cloud")

    def test_format_timestamp_iso(self):
        iso = format_timestamp_iso(1730979381338)
        self.assertTrue(iso.startswith("2024-11-07T"))
        self.assertEqual(format_timestamp_iso(""), "")
        self.assertEqual(format_timestamp_iso(None), "")

    def test_build_search_url(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = WeLoveDevsScraper(output_dir=tmpdir)
            self.assertEqual(
                scraper.build_search_url("DevOps", page_num=1),
                "https://welovedevs.com/app/jobs?query=DevOps",
            )
            self.assertEqual(
                scraper.build_search_url("SRE", page_num=3),
                "https://welovedevs.com/app/jobs?query=SRE&page=3",
            )

    def test_normalize_hit_and_store_persistence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = WeLoveDevsScraper(
                queries=["SRE", "DevOps"],
                location="ile-de-france",
                min_tjm=550,
                max_pages=2,
                output_dir=tmpdir,
            )

            sample_hit = {
                "id": "-OB5JjQx4gwnrwrLbbrV",
                "objectID": "-OB5JjQx4gwnrwrLbbrV",
                "seoAlias": "lead-devops-hf-externatic",
                "title": "Lead DevOps / SRE H/F",
                "contractTypes": ["freelance", "permanent"],
                "formattedPlaces": ["Paris, France"],
                "publishDate": 1730979381338,
                "smallCompany": {"companyName": "Externatic"},
                "skillsList": [
                    {"name": "Kubernetes", "value": 100},
                    {"name": "Terraform", "value": 100},
                    {"name": "Azure", "value": 100},
                ],
                "details": {
                    "contracts": {"freelance": True, "permanent": True},
                    "remotePolicy": {"daysPerWeek": 3, "frequency": "hybrid"},
                    "salary": {
                        "currency": "€",
                        "min": 60,
                        "max": 70,
                        "maxPerYear": 70,
                        "recurrence": "year",
                    },
                },
                "mdDescription": "Mission DevOps Cloud. TJM : 600 - 650 € selon expérience.",
            }

            norm = scraper.normalize_hit(sample_hit, query="DevOps")
            self.assertIsNotNone(norm)
            required_keys = {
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
            self.assertTrue(required_keys.issubset(set(norm.keys())))
            self.assertEqual(norm["source"], "welovedevs")
            self.assertEqual(norm["slug"], "lead-devops-hf-externatic")
            self.assertEqual(norm["company"], "Externatic")
            self.assertEqual(norm["tjm_min"], 600)
            self.assertEqual(norm["tjm_max"], 650)
            self.assertEqual(norm["annual_salary"], "60k€ - 70k€/an")
            self.assertEqual(norm["remote_mode"], "partial")
            self.assertEqual(norm["remote_label"], "Télétravail hybride (3j/sem)")
            self.assertEqual(norm["skills"], ["Kubernetes", "Terraform", "Azure"])
            self.assertEqual(
                norm["url"],
                "https://welovedevs.com/app/jobs?jobId=lead-devops-hf-externatic",
            )

            # Ignorer les candidatures spontanées
            spontaneous_hit = {
                "id": "spont-1",
                "title": "spontaneous_application",
                "contractTypes": ["spontaneousApplications"],
            }
            self.assertIsNone(scraper.normalize_hit(spontaneous_hit, query="SRE"))

            # Test sauvegarde et détection de changement via MissionStore
            res1 = scraper.store.save_and_export([norm], scraped_at="2026-11-12T12:00:00")
            self.assertEqual(res1["new_missions_count"], 1)
            self.assertEqual(res1["updated_missions_count"], 0)

            norm_updated = dict(norm)
            norm_updated["tjm_label"] = "650-750 €/j"
            norm_updated["tjm_min"] = 650
            norm_updated["tjm_max"] = 750
            res2 = scraper.store.save_and_export(
                [norm_updated], scraped_at="2026-11-12T13:00:00", export_files=True
            )
            self.assertEqual(res2["new_missions_count"], 0)
            self.assertEqual(res2["updated_missions_count"], 1)

            self.assertTrue(Path(scraper.db_path).exists())
            self.assertTrue(Path(scraper.json_path).exists())
            self.assertTrue(Path(scraper.csv_path).exists())

            with open(scraper.json_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            self.assertEqual(payload["metadata"]["source"], "welovedevs")
            self.assertEqual(payload["metadata"]["total_missions"], 1)
            self.assertEqual(payload["missions"][0]["tjm_max"], 750)

            with sqlite3.connect(scraper.db_path) as conn:
                row = conn.execute(
                    "SELECT source, tjm_max, update_count FROM missions WHERE id = ? OR id = ?",
                    ("-OB5JjQx4gwnrwrLbbrV", "welovedevs:-OB5JjQx4gwnrwrLbbrV"),
                ).fetchone()
            self.assertEqual(row, ("welovedevs", 750, 1))


if __name__ == "__main__":
    unittest.main()
