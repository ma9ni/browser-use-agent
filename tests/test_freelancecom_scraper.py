"""
Tests unitaires pour le scrappeur Playwright Freelance.com (agents.playwright.freelancecom_scraper).
Utilise exclusivement des répertoires temporaires (tempfile.TemporaryDirectory) pour garantir une isolation totale.
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agents.playwright.freelancecom_scraper import (
    FreelanceComScraper,
    extract_duration_and_start,
    infer_remote_info,
    matches_location,
    parse_decimal_rate,
    parse_tjm_range,
    resolve_location,
    strip_html_tags,
)


class TestFreelanceComScraper(unittest.TestCase):
    def test_parse_tjm_range(self):
        self.assertEqual(parse_tjm_range("550€"), (550, 550))
        self.assertEqual(parse_tjm_range("600-700 €/j"), (600, 700))
        self.assertEqual(parse_tjm_range("750 € / jour"), (750, 750))
        self.assertEqual(parse_tjm_range(650), (650, 650))
        self.assertEqual(parse_tjm_range("50 000€ - 65 000€"), (None, None))
        self.assertEqual(parse_tjm_range("Non précisé"), (None, None))
        self.assertEqual(parse_tjm_range(None), (None, None))

    def test_parse_decimal_rate(self):
        # 60000 avec scale 2 -> 600
        obj_scaled = {"decimal": {"unscaledValue": "60000", "scale": 2}}
        self.assertEqual(parse_decimal_rate(obj_scaled), 600)

        # 750 avec scale 0 -> 750
        obj_unscaled = {"decimal": {"unscaledValue": 750, "scale": 0}}
        self.assertEqual(parse_decimal_rate(obj_unscaled), 750)

        # Cas invalides ou None
        self.assertIsNone(parse_decimal_rate(None))
        self.assertIsNone(parse_decimal_rate({}))
        self.assertIsNone(parse_decimal_rate({"decimal": None}))
        self.assertIsNone(parse_decimal_rate({"decimal": {"unscaledValue": "999999", "scale": 0}}))

    def test_resolve_and_matches_location(self):
        self.assertEqual(resolve_location("ile-de-france"), "Île-de-France")
        self.assertEqual(resolve_location("IDF"), "Île-de-France")
        self.assertEqual(resolve_location("paris"), "Paris")
        self.assertEqual(resolve_location("all"), "")

        self.assertTrue(matches_location("Paris, France", "Île-de-France"))
        self.assertTrue(matches_location("92400 Courbevoie, France", "Île-de-France"))
        self.assertTrue(matches_location("Saint-Denis, France", "Île-de-France"))
        self.assertTrue(matches_location("France", "Île-de-France", remote_mode="full"))
        self.assertFalse(matches_location("Lyon, France", "Île-de-France", remote_mode="partial"))
        self.assertFalse(matches_location("Bruxelles, Belgique", "Île-de-France", remote_mode="none"))

    def test_infer_remote_info(self):
        # Taux numérique (pourcentage ou fraction)
        self.assertEqual(infer_remote_info(100), ("full", "Télétravail complet (100%)"))
        self.assertEqual(infer_remote_info(1.0), ("full", "Télétravail complet (100%)"))
        self.assertEqual(infer_remote_info(50), ("partial", "Télétravail partiel (50%)"))
        self.assertEqual(infer_remote_info(0.5), ("partial", "Télétravail partiel (50%)"))
        self.assertEqual(infer_remote_info(0), ("none", "Sur site / Non précisé"))

        # Chaînes de caractères
        self.assertEqual(infer_remote_info("FULL_REMOTE"), ("full", "Télétravail complet (100%)"))
        self.assertEqual(infer_remote_info("HYBRID"), ("partial", "Télétravail partiel"))
        self.assertEqual(infer_remote_info("NO_REMOTE"), ("none", "Sur site"))
        self.assertEqual(infer_remote_info(None), ("none", "Sur site / Non précisé"))

    def test_strip_html_and_extract_duration_start(self):
        raw = "<h3>Besoin DevOps</h3><p>Recherche ingénieur <strong>SRE</strong> Cloud.<br/>Durée de 6 mois renouvelables. Démarrage : ASAP.</p>"
        cleaned = strip_html_tags(raw)
        self.assertIn("Besoin DevOps", cleaned)
        self.assertIn("Recherche ingénieur SRE Cloud.", cleaned)
        self.assertNotIn("<strong>", cleaned)

        dur, start = extract_duration_and_start(cleaned)
        self.assertEqual(dur, "6 mois renouvelables")
        self.assertEqual(start, "ASAP")

    def test_build_search_url(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FreelanceComScraper(
                queries=["SRE"],
                location="ile-de-france",
                min_tjm=550,
                output_dir=tmpdir,
            )
            url_p1 = scraper.build_search_url("SRE", page_num=1)
            self.assertIn("q=SRE", url_p1)
            self.assertIn("minDailyPrice=550", url_p1)
            self.assertIn("l=%C3%8Ele-de-France", url_p1)
            self.assertNotIn("page=", url_p1)

            url_p2 = scraper.build_search_url("SRE", page_num=2)
            self.assertIn("page=2", url_p2)

    def test_normalize_opportunity(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FreelanceComScraper(
                queries=["SRE", "DevOps"],
                location="ile-de-france",
                min_tjm=550,
                output_dir=tmpdir,
            )
            raw_opp = {
                "id": "e2f0a1c3-4567-489a-bcde-123456789abc",
                "name": "Ingénieur DevOps / SRE Terraform Kubernetes",
                "startAt": "2026-12-01T08:00:00.000Z",
                "description": "<p>Mission critique SRE Kubernetes et observabilité Grafana. Durée : 12 mois. Démarrage : 2026-12-01.</p>",
                "remoteRate": 100,
                "minAverageDailyRate": {
                    "decimal": {"unscaledValue": "60000", "scale": 2},
                    "currency": {"code": "EUR"},
                },
                "maxAverageDailyRate": {
                    "decimal": {"unscaledValue": "70000", "scale": 2},
                    "currency": {"code": "EUR"},
                },
                "organization": {
                    "id": "org-123",
                    "crmIndustry": "Banque & Assurance",
                },
                "location": {
                    "name": "Paris",
                    "city": "Paris",
                    "country": "France",
                    "countryCode": "FR",
                },
                "tagAliases": [
                    {"tagAlias": {"id": "1", "name": "Kubernetes"}},
                    {"tagAlias": {"id": "2", "name": "Terraform"}},
                    {"tagAlias": {"id": "3", "name": "DevOps"}},
                ],
                "publishedAt": "2026-11-12T09:30:00",
            }

            norm = scraper.normalize_opportunity(raw_opp, query="DevOps")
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
            self.assertEqual(norm["id"], "e2f0a1c3-4567-489a-bcde-123456789abc")
            self.assertEqual(norm["source"], "freelancecom")
            self.assertEqual(norm["title"], "Ingénieur DevOps / SRE Terraform Kubernetes")
            self.assertEqual(norm["company"], "Banque & Assurance")
            self.assertEqual(norm["tjm_min"], 600)
            self.assertEqual(norm["tjm_max"], 700)
            self.assertEqual(norm["tjm_label"], "600-700 €/j")
            self.assertEqual(norm["location"], "Paris, France")
            self.assertEqual(norm["remote_mode"], "full")
            self.assertEqual(norm["duration"], "12 mois")
            self.assertEqual(norm["start_date"], "2026-12-01")
            self.assertIn("Kubernetes", norm["skills"])
            self.assertIn("Terraform", norm["skills"])
            self.assertEqual(norm["matched_queries"], ["DevOps"])
            self.assertIn("opportunity/e2f0a1c3-4567-489a-bcde-123456789abc", norm["url"])

    def test_normalize_job_offer_and_dom_mission(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FreelanceComScraper(
                queries=["SRE"],
                location="paris",
                min_tjm=550,
                output_dir=tmpdir,
            )

            # Test JobOffer
            raw_job = {
                "id": "job-456",
                "title": "Lead Cloud SRE",
                "description": "<p>Mission Cloud Azure. Durée : 3 mois. Tarif : 650 €/j.</p>",
                "city": {"city": "Paris", "country": "France"},
                "type": "Freelance",
                "createdAt": "2026-11-12T10:00:00",
            }
            norm_job = scraper.normalize_job_offer(raw_job, query="SRE")
            self.assertIsNotNone(norm_job)
            self.assertEqual(norm_job["id"], "job-456")
            self.assertEqual(norm_job["source"], "freelancecom")
            self.assertEqual(norm_job["tjm_max"], 650)
            self.assertEqual(norm_job["location"], "Paris, France")

            # Test DOM Mission
            dom_card = {
                "title": "Consultant SRE OpenShift",
                "url": "https://plateforme.freelance.com/opportunity/dom-789",
                "tjm_label": "700 €/j",
                "location": "Paris",
                "remote": "Télétravail partiel",
                "duration": "6 mois",
                "description": "Accompagnement OpenShift",
                "skills": ["OpenShift", "Linux"],
            }
            norm_dom = scraper.normalize_dom_mission(dom_card, query="SRE")
            self.assertIsNotNone(norm_dom)
            self.assertEqual(norm_dom["id"], "dom-789")
            self.assertEqual(norm_dom["tjm_min"], 700)
            self.assertEqual(norm_dom["remote_mode"], "partial")
            self.assertEqual(norm_dom["skills"], ["OpenShift", "Linux"])

    def test_mission_store_persistence_and_change_tracking(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FreelanceComScraper(
                queries=["SRE", "DevOps"],
                location="ile-de-france",
                min_tjm=550,
                output_dir=tmpdir,
            )

            raw_opp = {
                "id": "opp-persist-001",
                "name": "Expert SRE AWS",
                "startAt": "2026-12-01",
                "description": "Mission SRE haute disponibilité",
                "remoteRate": 100,
                "minAverageDailyRate": {"decimal": {"unscaledValue": "550", "scale": 0}},
                "maxAverageDailyRate": {"decimal": {"unscaledValue": "600", "scale": 0}},
                "organization": {"crmIndustry": "Fintech"},
                "location": {"city": "Paris", "country": "France"},
                "tagAliases": [{"tagAlias": {"name": "AWS"}}],
                "publishedAt": "2026-11-12T10:00:00",
            }

            norm = scraper.normalize_opportunity(raw_opp, query="SRE")
            self.assertIsNotNone(norm)

            # 1er enregistrement : nouvelle mission
            res1 = scraper.store.save_and_export([norm], scraped_at="2026-11-12T10:00:00")
            self.assertEqual(res1["new_missions_count"], 1)
            self.assertEqual(res1["updated_missions_count"], 0)

            # 2e enregistrement : détection de mise à jour (augmentation de TJM à 650)
            norm_mod = dict(norm)
            norm_mod["tjm_min"] = 650
            norm_mod["tjm_max"] = 650
            norm_mod["tjm_label"] = "650 €/j"

            res2 = scraper.store.save_and_export(
                [norm_mod], scraped_at="2026-11-12T11:00:00", export_files=True
            )
            self.assertEqual(res2["new_missions_count"], 0)
            self.assertEqual(res2["updated_missions_count"], 1)

            # Vérification de l'existence des fichiers d'export
            self.assertTrue(Path(scraper.db_path).exists())
            self.assertTrue(Path(scraper.json_path).exists())
            self.assertTrue(Path(scraper.csv_path).exists())

            with open(scraper.json_path, "r", encoding="utf-8") as f:
                data_json = json.load(f)
            self.assertEqual(data_json["metadata"]["total_missions"], 1)
            self.assertEqual(data_json["missions"][0]["tjm_max"], 650)

            with sqlite3.connect(scraper.db_path) as conn:
                row = conn.execute(
                    "SELECT source, tjm_max, update_count FROM missions WHERE id = ?",
                    (norm["id"],),
                ).fetchone()
            self.assertEqual(row, ("freelancecom", 650, 1))

    def test_accepts_mission_filtering(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # Scraper standard (non-strict)
            scraper = FreelanceComScraper(
                queries=["SRE"],
                location="ile-de-france",
                min_tjm=550,
                strict_tjm=False,
                output_dir=tmpdir,
            )

            # Mission avec TJM 600 en IDF -> acceptée
            m1 = {"tjm_max": 600, "location": "Paris", "remote_mode": "partial"}
            self.assertTrue(scraper._accepts_mission(m1))

            # Mission avec TJM 500 (< 550) -> rejetée
            m2 = {"tjm_max": 500, "location": "Paris", "remote_mode": "partial"}
            self.assertFalse(scraper._accepts_mission(m2))

            # Mission sans TJM en IDF en mode non-strict -> acceptée
            m3 = {"tjm_max": None, "location": "Paris", "remote_mode": "partial"}
            self.assertTrue(scraper._accepts_mission(m3))

            # Mission hors IDF (Lyon, non full remote) -> rejetée
            m4 = {"tjm_max": 700, "location": "Lyon", "remote_mode": "partial"}
            self.assertFalse(scraper._accepts_mission(m4))

            # Mission 100% remote en France -> acceptée même si localisée hors IDF
            m5 = {"tjm_max": 700, "location": "France", "remote_mode": "full"}
            self.assertTrue(scraper._accepts_mission(m5))

            # Scraper strict_tjm = True
            scraper_strict = FreelanceComScraper(
                queries=["SRE"],
                location="ile-de-france",
                min_tjm=550,
                strict_tjm=True,
                output_dir=tmpdir,
            )
            # Sans TJM en mode strict -> rejetée
            self.assertFalse(scraper_strict._accepts_mission(m3))


if __name__ == "__main__":
    unittest.main()
