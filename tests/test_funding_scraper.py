"""
Tests unitaires complets pour le module French Tech Funding & Scale-ups Scraper
(agents.playwright.funding_scraper).
"""

import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from agents.playwright.funding_scraper import (
    FundingScraper,
    detect_round_type,
    detect_sector,
    extract_founders_and_execs,
    extract_investors,
    parse_amount_to_eur,
)


class TestFundingScraper(unittest.TestCase):
    """Suite de tests unitaires pour le scrappeur de levées de fonds tech."""

    def test_parse_amount_to_eur_millions(self):
        """Vérifie la conversion des montants en millions d'euros."""
        self.assertEqual(parse_amount_to_eur("7.1 M€"), ("7.1 M€", 7_100_000))
        self.assertEqual(parse_amount_to_eur("7,1 millions d’euros"), ("7.1 M€", 7_100_000))
        self.assertEqual(parse_amount_to_eur("22 millions d euros"), ("22 M€", 22_000_000))
        self.assertEqual(parse_amount_to_eur("15M€"), ("15 M€", 15_000_000))
        self.assertEqual(parse_amount_to_eur("3.5 millions d'euros"), ("3.5 M€", 3_500_000))
        self.assertEqual(parse_amount_to_eur("10 M€"), ("10 M€", 10_000_000))

    def test_parse_amount_to_eur_thousands(self):
        """Vérifie la conversion des montants en milliers d'euros (k€)."""
        self.assertEqual(parse_amount_to_eur("600.0k€"), ("600 k€", 600_000))
        self.assertEqual(parse_amount_to_eur("600 k€"), ("600 k€", 600_000))
        self.assertEqual(parse_amount_to_eur("400k€"), ("400 k€", 400_000))
        self.assertEqual(parse_amount_to_eur("500 000 €"), ("500 k€", 500_000))
        self.assertEqual(parse_amount_to_eur("750 000 euros"), ("750 k€", 750_000))

    def test_parse_amount_to_eur_billions(self):
        """Vérifie la conversion des montants en milliards d'euros."""
        self.assertEqual(parse_amount_to_eur("1.2 Md€"), ("1.2 Md€", 1_200_000_000))
        self.assertEqual(parse_amount_to_eur("1 milliard d'euros"), ("1 Md€", 1_000_000_000))

    def test_parse_amount_to_eur_unknown_or_empty(self):
        """Vérifie la gestion des montants non divulgués ou invalides."""
        self.assertEqual(parse_amount_to_eur("Non communiqué"), ("Non communiqué", None))
        self.assertEqual(parse_amount_to_eur("NC"), ("Non communiqué", None))
        self.assertEqual(parse_amount_to_eur(""), ("Non communiqué", None))
        self.assertEqual(parse_amount_to_eur(None), ("Non communiqué", None))

    def test_detect_round_type_explicit(self):
        """Vérifie la détection explicite des tours de table depuis le texte."""
        self.assertEqual(detect_round_type("La startup annonce son tour de Seed"), "Seed")
        self.assertEqual(detect_round_type("Tour de pré-amorçage réussi"), "Pre-seed")
        self.assertEqual(detect_round_type("Un tour de série A de 10 millions"), "Série A")
        self.assertEqual(detect_round_type("Bouclage d'une Série B internationale"), "Série B")
        self.assertEqual(detect_round_type("Série C menée par Accel"), "Série C")
        self.assertEqual(detect_round_type("Financement de Growth pour accélérer"), "Série D+ / Growth")
        self.assertEqual(detect_round_type("Prêt non-dilutif et subventions"), "Dette / Non-dilutif")

    def test_detect_round_type_heuristic(self):
        """Vérifie l'attribution heuristique selon le montant en l'absence de mention explicite."""
        self.assertEqual(detect_round_type("", amount_eur=800_000), "Seed / Amorçage")
        self.assertEqual(detect_round_type("", amount_eur=4_000_000), "Série A")
        self.assertEqual(detect_round_type("", amount_eur=12_000_000), "Série B")
        self.assertEqual(detect_round_type("", amount_eur=40_000_000), "Série C")
        self.assertEqual(detect_round_type("", amount_eur=100_000_000), "Growth / Série D+")
        self.assertEqual(detect_round_type("", amount_eur=None), "Non précisé")

    def test_detect_sector_hashtags(self):
        """Vérifie la normalisation des secteurs depuis les hashtags."""
        self.assertEqual(detect_sector(sector_tag="#deeptech"), "Deeptech")
        self.assertEqual(detect_sector(sector_tag="#greentech"), "Greentech")
        self.assertEqual(detect_sector(sector_tag="#medtech"), "Healthtech")
        self.assertEqual(detect_sector(sector_tag="#fintech"), "Fintech")
        self.assertEqual(detect_sector(sector_tag="#ia"), "AI")
        self.assertEqual(detect_sector(sector_tag="#saas"), "SaaS")
        self.assertEqual(detect_sector(sector_tag="#martech"), "Martech")
        self.assertEqual(detect_sector(sector_tag="#foodtech"), "Foodtech")
        self.assertEqual(detect_sector(sector_tag="#hrtech"), "HRtech")

    def test_detect_sector_keywords_in_text(self):
        """Vérifie la détection de secteur par mots-clés dans la description."""
        self.assertEqual(detect_sector("", "Modèles de fondation et agents d'intelligence artificielle"), "AI")
        self.assertEqual(detect_sector("", "Plateforme de paiement et néobanque européenne"), "Fintech")
        self.assertEqual(detect_sector("", "Dispositif médical connecté pour les soignants à l'hôpital"), "Healthtech")
        self.assertEqual(detect_sector("", "Système de prévision des inondations et décarbonation"), "Greentech")
        self.assertEqual(detect_sector("", "Cybersécurité pour clusters Kubernetes et cloud"), "Cloud/DevOps")

    def test_extract_founders_and_execs(self):
        """Vérifie l'extraction des fondateurs et dirigeants depuis le corps de texte."""
        txt1 = "Fondée en 2021 par Arthur Dupont et Claire Martin, la startup accélère son expansion."
        founders1 = extract_founders_and_execs(txt1)
        names1 = [f[0] for f in founders1]
        self.assertIn("Arthur Dupont", names1)
        self.assertIn("Claire Martin", names1)

        txt2 = "Julien Leclercq, CEO et cofondateur, prévoit de recruter 25 ingénieurs."
        founders2 = extract_founders_and_execs(txt2)
        self.assertEqual(founders2[0][0], "Julien Leclercq")

        txt3 = "Les cofondateurs MAXIME CHAMPOUX, CEO, et BASTIEN BLANC, CTO, dirigent la société."
        founders3 = extract_founders_and_execs(txt3)
        names3 = [f[0] for f in founders3]
        self.assertIn("Maxime Champoux", names3)
        self.assertIn("Bastien Blanc", names3)

    def test_extract_investors(self):
        """Vérifie le nettoyage et la normalisation des investisseurs."""
        self.assertEqual(
            extract_investors(["Omnes Capital", "360 Capital,"]),
            "Omnes Capital, 360 Capital",
        )
        self.assertEqual(
            extract_investors("Kima Ventures, Daphni, Seedcamp"),
            "Kima Ventures, Daphni, Seedcamp",
        )
        self.assertEqual(extract_investors(None), "")

    def test_parse_maddyness_hub_page(self):
        """Vérifie l'extraction des liens d'articles de levées sur le hub Maddyness."""
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FundingScraper(data_dir=tmpdir)
            html_sample = """
            <html>
                <body>
                    <a href="/2026/11/06/les-startups-francaises-ont-leve-22-millions-deuros-cette-semaine/">Article 1</a>
                    <a href="/2026/10/30/french-tech-lia-concentre-plus-de-90-des-41-millions-deuros-leves-cette-semaine/">Article 2</a>
                    <a href="/category/startups/">Catégorie</a>
                    <a href="/a-propos/">A propos</a>
                </body>
            </html>
            """
            links = scraper.parse_maddyness_hub_page(html_sample)
            self.assertEqual(len(links), 2)
            self.assertTrue(any("2026/11/06" in l for l in links))
            self.assertTrue(any("2026/10/30" in l for l in links))

    def test_parse_maddyness_article_weekly(self):
        """Vérifie l'extraction complète des deals depuis un article hebdomadaire Maddyness."""
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FundingScraper(data_dir=tmpdir)
            html_sample = """
            <html>
                <head><title>Startups : 22 millions levés cette semaine</title></head>
                <body>
                    <p>La deeptech mène le classement cette semaine.</p>
                    <p>Gallium Defense mène le classement avec une levée de 7,1 millions d’euros destinée à industrialiser son radar de détection de drones. Fondée par Pierre Durand, elle va recruter 15 personnes.</p>
                    <p>Hors deeptech, Sedipec se distingue avec une augmentation de capital de 4 millions d’euros pour ses solutions anti-inondation.</p>
                    <div class="financements">
                        <div class="financements__item">
                            <div class="financements__hashtag"><span>#deeptech</span></div>
                            <a class="financements__name" href="https://www.maddyness.com/entreprise/gallium-defense/">Gallium Defense</a>
                            <div class="financements__amount">7.1 M€</div>
                            <div class="financements__text">
                                <a href="#">Omnes Capital</a>, <a href="#">360 Capital</a>
                            </div>
                        </div>
                        <div class="financements__item">
                            <div class="financements__hashtag"><span>#greentech</span></div>
                            <a class="financements__name" href="https://www.maddyness.com/entreprise/sedipec/">Sedipec</a>
                            <div class="financements__amount">4.0 M€</div>
                            <div class="financements__text">
                                <span>Starquest Capital</span>
                            </div>
                        </div>
                    </div>
                </body>
            </html>
            """
            deals = scraper.parse_maddyness_article(
                html_sample,
                "https://www.maddyness.com/2026/11/06/startups-ont-leve-22-millions/",
            )
            self.assertEqual(len(deals), 2)

            d1 = deals[0]
            self.assertEqual(d1["company_name"], "Gallium Defense")
            self.assertEqual(d1["amount_raw"], "7.1 M€")
            self.assertEqual(d1["amount_eur"], 7_100_000)
            self.assertEqual(d1["sector"], "Deeptech")
            self.assertIn("Omnes Capital", d1["investors"])
            self.assertIn("Pierre Durand", d1["founders"])
            self.assertIn("radar de détection de drones", d1["description"])

            d2 = deals[1]
            self.assertEqual(d2["company_name"], "Sedipec")
            self.assertEqual(d2["amount_raw"], "4 M€")
            self.assertEqual(d2["amount_eur"], 4_000_000)
            self.assertEqual(d2["sector"], "Greentech")
            self.assertIn("Starquest Capital", d2["investors"])

    def test_parse_maddyness_article_single(self):
        """Vérifie l'extraction d'un article unitaire consacré à une seule startup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FundingScraper(data_dir=tmpdir)
            html_sample = """
            <html>
                <head><title>Pigment lève 145 millions d'euros auprès de ICONIQ Growth pour accélérer aux USA</title></head>
                <body>
                    <h1>Pigment lève 145 millions d'euros auprès de ICONIQ Growth pour accélérer aux USA</h1>
                    <p>Fondée en 2019 par Eléonore Crespo et Romain Niccoli, la licorne Pigment renforce sa plateforme financière.</p>
                </body>
            </html>
            """
            deals = scraper.parse_maddyness_article(
                html_sample,
                "https://www.maddyness.com/2024/04/04/pigment-leve-145-millions-euros/",
            )
            self.assertEqual(len(deals), 1)
            deal = deals[0]
            self.assertEqual(deal["company_name"], "Pigment")
            self.assertEqual(deal["amount_raw"], "145 M€")
            self.assertEqual(deal["amount_eur"], 145_000_000)
            self.assertIn("ICONIQ Growth", deal["investors"])
            self.assertIn("Eléonore Crespo", deal["founders"])
            self.assertIn("Romain Niccoli", deal["founders"])

    def test_parse_frenchweb_feed(self):
        """Vérifie le parsing des articles de levée depuis le flux RSS FrenchWeb."""
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FundingScraper(data_dir=tmpdir)
            xml_sample = """<?xml version="1.0" encoding="UTF-8"?>
            <rss version="2.0">
                <channel>
                    <title>FrenchWeb</title>
                    <item>
                        <title>SE3 lève 25,5 millions d’euros auprès d’ACCEL pour développer l’intelligence des drones</title>
                        <link>https://www.frenchweb.fr/breaking-news/se3-leve-25-5-millions/</link>
                        <pubDate>Thu, 05 Nov 2026 10:00:00 +0000</pubDate>
                        <description>SE3 accélère dans l'intelligence spatiale et prévoit de recruter 30 ingénieurs.</description>
                    </item>
                    <item>
                        <title>Un article classique sans levée de fonds</title>
                        <link>https://www.frenchweb.fr/article-standard/</link>
                        <pubDate>Thu, 05 Nov 2026 09:00:00 +0000</pubDate>
                        <description>Analyse du marché tech.</description>
                    </item>
                </channel>
            </rss>
            """
            deals = scraper.parse_frenchweb_feed(xml_sample)
            self.assertEqual(len(deals), 1)
            deal = deals[0]
            self.assertEqual(deal["company_name"], "SE3")
            self.assertEqual(deal["amount_raw"], "25.5 M€")
            self.assertEqual(deal["amount_eur"], 25_500_000)
            self.assertIn("ACCEL", deal["investors"])
            self.assertEqual(deal["sector"], "Deeptech")

    def test_save_and_export_persistence(self):
        """Vérifie la persistance SQLite (fundings, companies, contacts) et l'export JSON/CSV."""
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FundingScraper(data_dir=tmpdir)

            test_deals = [
                {
                    "company_name": "Mistral AI",
                    "amount_raw": "600 M€",
                    "amount_eur": 600_000_000,
                    "round_type": "Série B",
                    "investors": "General Catalyst, Andreessen Horowitz, Lightspeed",
                    "founders": "Arthur Mensch (CEO / Dirigeant), Guillaume Lample (Fondateur)",
                    "sector": "AI",
                    "date": "2024-06-11",
                    "article_url": "https://example.com/mistral-ai-600m",
                    "description": "Mistral AI lève 600 millions d'euros pour construire les modèles d'IA mondiaux.",
                },
                {
                    "company_name": "Pennylane",
                    "amount_raw": "40 M€",
                    "amount_eur": 40_000_000,
                    "round_type": "Série C",
                    "investors": "Sequoia Capital, DST Global",
                    "founders": "Arthur Waller (CEO / Fondateur)",
                    "sector": "Fintech",
                    "date": "2024-01-23",
                    "article_url": "https://example.com/pennylane-40m",
                    "description": "Pennylane devient la première licorne française de 2024.",
                },
            ]

            stats = scraper.save_and_export(test_deals, export_files=True)
            self.assertEqual(stats["fundings_saved"], 2)
            self.assertEqual(stats["companies_saved"], 2)
            self.assertEqual(stats["contacts_saved"], 3)

            # 1. Vérification SQLite fundings
            with sqlite3.connect(scraper.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT company_name, amount_eur, sector FROM fundings ORDER BY amount_eur DESC")
                rows = cursor.fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0], ("Mistral AI", 600_000_000, "AI"))
                self.assertEqual(rows[1], ("Pennylane", 40_000_000, "Fintech"))

            # 2. Vérification SQLite companies
            companies = scraper.get_companies()
            self.assertEqual(len(companies), 2)
            mistral_comp = next(c for c in companies if c["name"] == "Mistral AI")
            self.assertEqual(mistral_comp["total_funding_eur"], 600_000_000)
            self.assertEqual(mistral_comp["latest_round"], "Série B")

            # 3. Vérification SQLite contacts
            contacts = scraper.get_contacts()
            self.assertEqual(len(contacts), 3)
            contact_names = {c["name"] for c in contacts}
            self.assertIn("Arthur Mensch", contact_names)
            self.assertIn("Arthur Waller", contact_names)

            # 4. Vérification export JSON
            self.assertTrue(scraper.json_path.exists())
            with open(scraper.json_path, "r", encoding="utf-8") as f:
                json_data = json.load(f)
                self.assertEqual(len(json_data), 2)
                self.assertEqual(json_data[0]["company_name"], "Mistral AI")

            # 5. Vérification export CSV
            self.assertTrue(scraper.csv_path.exists())
            with open(scraper.csv_path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                rows_csv = list(reader)
                self.assertEqual(len(rows_csv), 2)
                self.assertEqual(rows_csv[0]["company_name"], "Mistral AI")

    def test_company_aggregation_multiple_rounds(self):
        """Vérifie que plusieurs levées de la même startup cumulent le total dans companies."""
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FundingScraper(data_dir=tmpdir)
            r1 = {
                "company_name": "Poolside",
                "amount_raw": "126 M€",
                "amount_eur": 126_000_000,
                "round_type": "Seed",
                "investors": "Bain Capital Ventures, Felicis",
                "founders": "Jason Warner (CEO)",
                "sector": "AI",
                "date": "2023-08-15",
                "article_url": "https://example.com/poolside-seed",
                "description": "Seed pour l'IA générative de code.",
            }
            r2 = {
                "company_name": "Poolside",
                "amount_raw": "450 M€",
                "amount_eur": 450_000_000,
                "round_type": "Série B",
                "investors": "Bain Capital Ventures, DST Global",
                "founders": "Jason Warner (CEO)",
                "sector": "AI",
                "date": "2024-10-02",
                "article_url": "https://example.com/poolside-serie-b",
                "description": "Série B massive pour Poolside.",
            }
            scraper.save_and_export([r1])
            scraper.save_and_export([r2])

            companies = scraper.get_companies()
            self.assertEqual(len(companies), 1)
            comp = companies[0]
            self.assertEqual(comp["name"], "Poolside")
            self.assertEqual(comp["total_funding_eur"], 576_000_000)
            self.assertEqual(comp["latest_round"], "Série B")

            # Vérifie la déduplication des contacts
            contacts = scraper.get_contacts()
            self.assertEqual(len(contacts), 1)
            self.assertEqual(contacts[0]["name"], "Jason Warner")

    @patch("agents.playwright.funding_scraper.send_whatsapp")
    def test_start_monitoring_single_iteration(self, mock_send_whatsapp):
        """Vérifie la boucle de surveillance avec notification WhatsApp."""
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = FundingScraper(data_dir=tmpdir)

            sample_deal = {
                "company_name": "Novelty Tech",
                "amount_raw": "10 M€",
                "amount_eur": 10_000_000,
                "round_type": "Série A",
                "investors": "Partech",
                "founders": "Jean Dupont (CEO)",
                "sector": "AI",
                "date": "2026-11-12",
                "article_url": "https://example.com/novelty-10m",
                "description": "Novelty Tech lève 10M€.",
            }

            # Mock scrape_fundings pour retourner sample_deal
            with patch.object(scraper, "scrape_fundings", return_value=[sample_deal]):
                scraper.start_monitoring(interval_minutes=1, notify_whatsapp=True, max_iterations=1)

            # Vérifie que la notification WhatsApp a été appelée
            mock_send_whatsapp.assert_called_once()
            call_msg = mock_send_whatsapp.call_args[0][0]
            self.assertIn("NOUVELLE LEVÉE TECH DÉTECTÉE", call_msg)
            self.assertIn("Novelty Tech", call_msg)
            self.assertIn("10 M€", call_msg)

            # Vérifie que la base est à jour
            stats = scraper.get_db_stats()
            self.assertEqual(stats["fundings_count"], 1)
            self.assertEqual(stats["companies_count"], 1)


if __name__ == "__main__":
    unittest.main()
