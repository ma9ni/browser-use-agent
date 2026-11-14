"""
Tests unitaires pour le scrappeur Playwright LeHibou (agents.playwright.lehibou_scraper).
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agents.playwright.lehibou_scraper import (
    LeHibouScraper,
    infer_remote_info,
    parse_tjm_range,
    resolve_location,
    strip_html_tags,
)


REQUIRED_MISSION_FIELDS = {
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


class TestLeHibouScraper(unittest.TestCase):
    def test_parse_tjm_range(self):
        self.assertEqual(parse_tjm_range("600-650 €"), (600, 650))
        self.assertEqual(parse_tjm_range("700 €/j"), (700, 700))
        self.assertEqual(parse_tjm_range(650), (650, 650))
        self.assertEqual(parse_tjm_range("Non précisé"), (None, None))
        self.assertEqual(parse_tjm_range(None), (None, None))

    def test_resolve_location(self):
        self.assertEqual(resolve_location("ile-de-france"), "Île-de-France")
        self.assertEqual(resolve_location("IDF"), "Île-de-France")
        self.assertEqual(resolve_location("paris"), "Paris")
        self.assertEqual(resolve_location("all"), "")

    def test_strip_html_tags(self):
        raw = "<p>Mission <strong>DevOps</strong><br/>Cloud &amp; Kubernetes</p>"
        self.assertEqual(strip_html_tags(raw), "Mission DevOps\nCloud & Kubernetes")

    def test_infer_remote_info(self):
        self.assertEqual(infer_remote_info("100% télétravail")[0], "full")
        self.assertEqual(infer_remote_info("Hybride 2j/semaine")[0], "partial")
        self.assertEqual(infer_remote_info(True)[0], "partial")
        self.assertEqual(infer_remote_info(None)[0], "none")

    def test_normalize_api_mission_and_strict_tjm(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = LeHibouScraper(
                queries=["SRE", "DevOps"],
                location="ile-de-france",
                min_tjm=600,
                strict_tjm=True,
                output_dir=tmpdir,
            )
            payload = {
                "data": {
                    "total": 2,
                    "items": [
                        {
                            "id": "lh-501",
                            "slug": "ingenieur-sre-aws",
                            "title": "Ingénieur SRE / Cloud AWS",
                            "company": {"name": "Banque Européenne"},
                            "minPrice": 650,
                            "maxPrice": 750,
                            "location": {"city": "Paris", "region": "Île-de-France"},
                            "remoteWork": "Télétravail partiel (3j/semaine)",
                            "duration": {"value": 12, "unit": "mois"},
                            "startDate": "ASAP",
                            "skills": [{"name": "Kubernetes"}, {"name": "Terraform"}, "AWS"],
                            "publishedAt": "2026-11-12T09:30:00Z",
                            "url": "/annonce/ingenieur-sre-aws",
                            "description": "<p>Architecture et MCO EKS.</p>",
                        },
                        {
                            "id": "lh-502",
                            "title": "Administrateur Systèmes Junior",
                            "price": 450,
                        },
                    ],
                }
            }
            missions, total = scraper.parse_api_payload(payload, query="SRE")
            self.assertEqual(total, 2)
            # strict_tjm=True et min_tjm=600 filtre la mission à 450€
            self.assertEqual(len(missions), 1)
            m = missions[0]
            self.assertTrue(REQUIRED_MISSION_FIELDS.issubset(set(m.keys())))
            self.assertEqual(m["source"], "lehibou")
            self.assertEqual(m["id"], "lh-501")
            self.assertEqual(m["tjm_min"], 650)
            self.assertEqual(m["tjm_max"], 750)
            self.assertEqual(m["remote_mode"], "partial")
            self.assertEqual(m["skills"], ["Kubernetes", "Terraform", "AWS"])
            self.assertEqual(m["matched_queries"], ["SRE"])
            self.assertEqual(m["url"], "https://www.lehibou.com/annonce/ingenieur-sre-aws")

    def test_normalize_dom_card(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = LeHibouScraper(output_dir=tmpdir)
            dom_card = {
                "idx": 1,
                "href": "/annonce/architecte-devops-gcp",
                "title": "Architecte DevOps GCP",
                "company": "Retail Grand Compte",
                "description": "Déploiement GKE et GitLab CI",
                "skills": ["GCP", "GitLab CI"],
                "fullText": "Architecte DevOps GCP 700 € / jour 6 mois Télétravail partiel Paris",
            }
            m = scraper.normalize_dom_card(dom_card, query="DevOps")
            self.assertIsNotNone(m)
            self.assertTrue(REQUIRED_MISSION_FIELDS.issubset(set(m.keys())))
            self.assertEqual(m["source"], "lehibou")
            self.assertEqual(m["tjm_min"], 700)
            self.assertEqual(m["tjm_max"], 700)
            self.assertEqual(m["duration"], "6 mois")
            self.assertEqual(m["remote_mode"], "partial")

    def test_mission_store_integration_and_change_tracking(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = LeHibouScraper(
                queries=["SRE", "DevOps"],
                location="ile-de-france",
                min_tjm=550,
                output_dir=tmpdir,
            )
            mission = scraper.normalize_api_mission(
                {
                    "id": "lh-900",
                    "slug": "lead-sre-plateforme",
                    "title": "Lead SRE Plateforme",
                    "company": "Assurance IT",
                    "price": 600,
                    "location": "La Défense",
                    "remote": "Hybride",
                    "duration": "6 mois",
                    "startDate": "Immédiat",
                    "skills": ["Kubernetes", "Prometheus"],
                    "publishedAt": "2026-11-12T10:00:00Z",
                    "description": "Mission SRE critique.",
                },
                query="SRE",
            )
            self.assertIsNotNone(mission)

            # 1er enregistrement
            res1 = scraper.store.save_and_export(
                [mission],
                scraped_at="2026-11-12T12:00:00",
                metadata_extra={"queries": scraper.queries},
            )
            self.assertEqual(res1["new_missions_count"], 1)
            self.assertEqual(res1["updated_missions_count"], 0)

            # 2e enregistrement avec hausse du TJM à 700 €
            mission_updated = dict(mission)
            mission_updated["tjm_label"] = "700 €/j"
            mission_updated["tjm_min"] = 700
            mission_updated["tjm_max"] = 700
            res2 = scraper.store.save_and_export(
                [mission_updated],
                scraped_at="2026-11-12T13:00:00",
                metadata_extra={"queries": scraper.queries},
                export_files=True,
            )
            self.assertEqual(res2["new_missions_count"], 0)
            self.assertEqual(res2["updated_missions_count"], 1)

            self.assertTrue(Path(scraper.db_path).exists())
            self.assertTrue(Path(scraper.json_path).exists())
            self.assertTrue(Path(scraper.csv_path).exists())

            with open(scraper.json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["metadata"]["source"], "lehibou")
            self.assertEqual(data["metadata"]["total_missions"], 1)
            self.assertEqual(data["missions"][0]["tjm_max"], 700)

            with sqlite3.connect(scraper.db_path) as conn:
                row = conn.execute(
                    "SELECT source, tjm_max, update_count FROM missions WHERE id = 'lh-900' OR id = 'lehibou:lh-900'"
                ).fetchone()
            self.assertEqual(row, ("lehibou", 700, 1))


if __name__ == "__main__":
    unittest.main()
