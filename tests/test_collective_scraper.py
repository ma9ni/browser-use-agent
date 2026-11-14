"""
Tests unitaires pour le scrappeur Playwright Collective.work (agents.playwright.collective_scraper).
Utilise exclusivement des répertoires temporaires (tempfile.TemporaryDirectory) pour isoler les tests.
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agents.playwright.collective_scraper import (
    CollectiveScraper,
    extract_duration_and_start,
    extract_tjm_from_description,
    format_skill_name,
    matches_location,
    parse_tjm_range,
    resolve_location,
    resolve_work_preferences,
    strip_html_tags,
)


class TestCollectiveScraper(unittest.TestCase):
    def test_parse_tjm_range(self):
        self.assertEqual(parse_tjm_range("550€"), (550, 550))
        self.assertEqual(parse_tjm_range("500€/jour - 650€/jour"), (500, 650))
        self.assertEqual(parse_tjm_range("max 750-800"), (750, 800))
        self.assertEqual(parse_tjm_range(600), (600, 600))
        self.assertEqual(parse_tjm_range("selon profil"), (None, None))
        # Ignore les salaires annuels avec espace séparateur de milliers
        self.assertEqual(parse_tjm_range("50 000€ - 65 000€"), (None, None))
        self.assertEqual(parse_tjm_range(None), (None, None))

    def test_extract_tjm_from_description(self):
        desc = "Conditions : Localisation Paris. TJ Max : 650 € achat. Démarrage ASAP."
        label, t_min, t_max = extract_tjm_from_description(desc)
        self.assertEqual((label, t_min, t_max), ("650 €/j", 650, 650))

        desc_range = "Mission longue durée, tarif : 600-700 €/jour selon expérience."
        label2, t_min2, t_max2 = extract_tjm_from_description(desc_range)
        self.assertEqual((label2, t_min2, t_max2), ("600-700 €/j", 600, 700))

    def test_resolve_and_matches_location(self):
        self.assertEqual(resolve_location("ile-de-france"), "Île-de-France")
        self.assertEqual(resolve_location("IDF"), "Île-de-France")
        self.assertEqual(resolve_location("paris"), "Paris")
        self.assertEqual(resolve_location("all"), "")

        self.assertTrue(matches_location("Paris, France", "Île-de-France"))
        self.assertTrue(matches_location("92400 Courbevoie, France", "Île-de-France"))
        self.assertTrue(matches_location("92300 Levallois-Perret, France", "Île-de-France"))
        self.assertTrue(matches_location("France", "Île-de-France", remote_mode="full"))
        self.assertFalse(matches_location("Lille, France", "Île-de-France", remote_mode="partial"))
        self.assertFalse(matches_location("Bruxelles, Belgique", "Île-de-France", remote_mode="none"))

    def test_resolve_work_preferences_and_skills(self):
        self.assertEqual(resolve_work_preferences(["HYBRID"]), ("partial", "Télétravail partiel"))
        self.assertEqual(resolve_work_preferences(["REMOTE"]), ("full", "Télétravail complet (100%)"))
        self.assertEqual(resolve_work_preferences(["ON_SITE"]), ("none", "Sur site"))
        self.assertEqual(
            format_skill_name("SITE_RELIABILITY_ENGINEERING"),
            "Site Reliability Engineering",
        )
        self.assertEqual(format_skill_name("AWS_LAMBDA"), "AWS Lambda")

    def test_strip_html_and_duration_extraction(self):
        raw = "<h3>Contexte</h3><p>Mission <strong>SRE</strong> Cloud.<br/>Durée : 12 mois renouvelables. Démarrage : ASAP</p>"
        cleaned = strip_html_tags(raw)
        self.assertIn("Contexte", cleaned)
        self.assertIn("Mission SRE Cloud.", cleaned)
        dur, start = extract_duration_and_start(cleaned)
        self.assertEqual(dur, "12 mois renouvelables")
        self.assertEqual(start, "ASAP")

    def test_build_search_url(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = CollectiveScraper(
                queries=["SRE"],
                location="ile-de-france",
                min_tjm=550,
                output_dir=tmpdir,
            )
            url_p1 = scraper.build_search_url("SRE", page_num=1)
            self.assertIn("search=SRE", url_p1)
            self.assertIn("contractTypes%5B%5D=FREELANCE_CONTRACT", url_p1)
            self.assertIn("salaryEur.frequency=Daily", url_p1)
            self.assertIn("salaryEur.from=550", url_p1)
            self.assertNotIn("page=", url_p1)

            url_p2 = scraper.build_search_url("SRE", page_num=2)
            self.assertIn("page=2", url_p2)

    def test_normalize_project_and_mission_store_persistence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = CollectiveScraper(
                queries=["SRE", "DevOps"],
                location="ile-de-france",
                min_tjm=550,
                output_dir=tmpdir,
            )

            raw_project = {
                "id": "cmwdke8xz064e4ofa2rcz459c",
                "slug": "ingenieur-sre-pour-expertise-zoce",
                "name": "Ingénieur SRE pour expertise",
                "description": "<p>Mission SRE Kubernetes. Durée : 6 mois. Démarrage : Dès que possible.</p>",
                "budgetBrief": "550€",
                "workPreferences": ["HYBRID"],
                "contractTypes": ["FREELANCE"],
                "projectTypes": ["SITE_RELIABILITY_ENGINEERING", "KUBERNETES"],
                "projectTypeSuggestions": ["Observability", "CI/CD"],
                "publishedAt": "2026-11-12T10:00:00.000Z",
                "minSalary": None,
                "maxSalary": None,
                "salaryFrequency": None,
                "company": {"name": "Groupbees"},
                "location": {"fullNameFrench": "92400 Courbevoie, France"},
            }

            norm = scraper.normalize_project(raw_project, query="SRE")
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
            self.assertEqual(norm["source"], "collective")
            self.assertEqual(norm["company"], "Groupbees")
            self.assertEqual(norm["tjm_min"], 550)
            self.assertEqual(norm["tjm_max"], 550)
            self.assertEqual(norm["remote_mode"], "partial")
            self.assertEqual(norm["duration"], "6 mois")
            self.assertIn("Kubernetes", norm["skills"])
            self.assertIn("Observability", norm["skills"])

            # 1er enregistrement via MissionStore
            res1 = scraper.store.save_and_export([norm], scraped_at="2026-11-12T12:00:00")
            self.assertEqual(res1["new_missions_count"], 1)
            self.assertEqual(res1["updated_missions_count"], 0)

            # 2e enregistrement avec hausse de TJM (550 -> 650 €)
            norm_updated = dict(norm)
            norm_updated["tjm_label"] = "650 €/j"
            norm_updated["tjm_min"] = 650
            norm_updated["tjm_max"] = 650
            res2 = scraper.store.save_and_export(
                [norm_updated], scraped_at="2026-11-12T13:00:00", export_files=True
            )
            self.assertEqual(res2["new_missions_count"], 0)
            self.assertEqual(res2["updated_missions_count"], 1)

            self.assertTrue(Path(scraper.db_path).exists())
            self.assertTrue(Path(scraper.json_path).exists())
            self.assertTrue(Path(scraper.csv_path).exists())

            with open(scraper.json_path, "r", encoding="utf-8") as f:
                saved_json = json.load(f)
            self.assertEqual(saved_json["metadata"]["total_missions"], 1)
            self.assertEqual(saved_json["missions"][0]["tjm_max"], 650)

            with sqlite3.connect(scraper.db_path) as conn:
                row = conn.execute(
                    "SELECT source, tjm_max, update_count FROM missions WHERE id = ?",
                    (norm["id"],),
                ).fetchone()
            self.assertEqual(row, ("collective", 650, 1))


if __name__ == "__main__":
    unittest.main()
