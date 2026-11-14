"""
Tests unitaires pour le module Company & Decision Maker Enricher (agents.enrichment.company_enricher).
"""

import csv
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from agents.enrichment.company_enricher import (
    CompanyEnricher,
    clean_phone_number,
    clean_text,
    is_valid_email,
    normalize_domain,
    slugify_name,
)


class TestCompanyEnricherHelpers(unittest.TestCase):
    def test_clean_text(self):
        self.assertEqual(clean_text("  OCTO   Technology \n  "), "OCTO Technology")
        self.assertEqual(clean_text(""), "")
        self.assertEqual(clean_text(None), "")

    def test_slugify_name(self):
        self.assertEqual(slugify_name("Éric"), "eric")
        self.assertEqual(slugify_name("Hélène"), "helene")
        self.assertEqual(slugify_name("Jean-Luc", keep_hyphen=True), "jean-luc")
        self.assertEqual(slugify_name("Jean-Luc", keep_hyphen=False), "jeanluc")
        self.assertEqual(slugify_name("François Müller"), "francoismuller")
        self.assertEqual(slugify_name(None), "")

    def test_normalize_domain(self):
        self.assertEqual(normalize_domain("https://www.octo.com/fr/"), "octo.com")
        self.assertEqual(normalize_domain("http://sub.domain.co.uk:8080/path"), "sub.domain.co.uk")
        self.assertEqual(normalize_domain("OCTO.COM"), "octo.com")
        self.assertEqual(normalize_domain("www.free-work.com"), "free-work.com")
        self.assertEqual(normalize_domain(""), "")
        self.assertEqual(normalize_domain(None), "")

    def test_clean_phone_number(self):
        self.assertEqual(clean_phone_number("01 42 68 50 00"), "01 42 68 50 00")
        self.assertEqual(clean_phone_number("+33 1 42 68 50 00"), "01 42 68 50 00")
        self.assertEqual(clean_phone_number("0033 6 12 34 56 78"), "06 12 34 56 78")
        self.assertEqual(clean_phone_number("06.12.34.56.78"), "06 12 34 56 78")
        self.assertEqual(clean_phone_number("0712345678"), "07 12 34 56 78")

    def test_is_valid_email(self):
        self.assertTrue(is_valid_email("contact@octo.com"))
        self.assertTrue(is_valid_email("olivier.roux@octo-technology.fr"))
        self.assertTrue(is_valid_email("recrutement@startup.io"))
        # Faux positifs et invalides
        self.assertFalse(is_valid_email("logo@2x.png"))
        self.assertFalse(is_valid_email("icon@company.jpg"))
        self.assertFalse(is_valid_email("test@example.com"))
        self.assertFalse(is_valid_email("error@sentry.io"))
        self.assertFalse(is_valid_email("pasunemail"))
        self.assertFalse(is_valid_email(""))


class TestCompanyEnricher(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.output_dir = Path(self.temp_dir.name)
        self.enricher = CompanyEnricher(output_dir=str(self.output_dir))

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_generate_email_patterns(self):
        patterns = self.enricher.generate_email_patterns("Olivier", "Roux", "octo.com")
        self.assertIn("olivier.roux@octo.com", patterns)
        self.assertIn("o.roux@octo.com", patterns)
        self.assertIn("olivier@octo.com", patterns)
        self.assertIn("roux.olivier@octo.com", patterns)

        # Prénom composé avec tiret
        patterns_compound = self.enricher.generate_email_patterns("Jean-Luc", "Dupont", "company.fr")
        self.assertIn("jean-luc.dupont@company.fr", patterns_compound)
        self.assertIn("j.dupont@company.fr", patterns_compound)

        # Accents
        patterns_accent = self.enricher.generate_email_patterns("Éric", "Müller", "tech.fr")
        self.assertIn("eric.muller@tech.fr", patterns_accent)

    def test_verify_domain_mx(self):
        # Cas 1 : Succès host -t MX
        mock_proc_success = MagicMock(returncode=0, stdout="octo.com mail is handled by 10 aspmx.l.google.com.\n")
        with patch("subprocess.run", return_value=mock_proc_success):
            self.assertTrue(self.enricher.verify_domain_mx("octo.com"))

        # Cas 2 : Échec host -t MX
        mock_proc_fail = MagicMock(returncode=1, stdout="Host invalid-domain.xyz not found: 3(NXDOMAIN)\n")
        with patch("subprocess.run", return_value=mock_proc_fail):
            self.assertFalse(self.enricher.verify_domain_mx("invalid-domain.xyz"))

    def test_extract_from_html(self):
        html_sample = """
        <html>
            <head><title>Test Entreprise</title></head>
            <body>
                <h1>Bienvenue</h1>
                <p>Contactez-nous à <a href="mailto:contact@octo.com">Ecrire</a> ou au <a href="tel:+33142685000">+33 1 42 68 50 00</a>.</p>
                <p>Support technique : support@octo.com / Urgences : 06 12 34 56 78</p>
                <img src="banner@2x.png" />
                <a href="mailto:test@example.com">Exemple</a>
            </body>
        </html>
        """
        emails = set()
        phones = set()
        self.enricher._extract_from_html(html_sample, emails, phones)

        self.assertIn("contact@octo.com", emails)
        self.assertIn("support@octo.com", emails)
        self.assertNotIn("test@example.com", emails)  # Domaine blacklisté
        self.assertNotIn("banner@2x.png", emails)     # Faux positif extension

        self.assertIn("01 42 68 50 00", phones)
        self.assertIn("06 12 34 56 78", phones)

    def test_query_recherche_entreprises_mock(self):
        fake_api_response = {
            "results": [
                {
                    "siren": "418166096",
                    "nom_complet": "OCTO-TECHNOLOGY",
                    "nom_raison_sociale": "OCTO-TECHNOLOGY",
                    "siege": {
                        "siret": "41816609600069",
                        "adresse": "34 AVENUE DE L'OPERA 75002 PARIS",
                        "activite_principale": "62.02A",
                        "tranche_effectif_salarie": "41",
                        "etat_administratif": "A",
                    },
                    "activite_principale": "62.02A",
                    "tranche_effectif_salarie": "41",
                    "etat_administratif": "A",
                    "dirigeants": [
                        {
                            "nom": "ROUX",
                            "prenoms": "OLIVIER",
                            "qualite": "Président de SAS",
                            "type_dirigeant": "personne physique",
                        }
                    ],
                }
            ]
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = fake_api_response

        with patch.object(self.enricher.session, "get", return_value=mock_resp):
            res = self.enricher.query_recherche_entreprises("OCTO Technology")
            self.assertIsNotNone(res)
            self.assertEqual(res["siren"], "418166096")
            self.assertEqual(res["nom_raison_sociale"], "OCTO-TECHNOLOGY")
            self.assertEqual(res["siege"]["adresse"], "34 AVENUE DE L'OPERA 75002 PARIS")
            self.assertEqual(len(res["dirigeants"]), 1)
            self.assertEqual(res["dirigeants"][0]["nom"], "ROUX")

    def test_enrich_company_full_flow(self):
        fake_api_response = {
            "results": [
                {
                    "siren": "418166096",
                    "nom_complet": "OCTO-TECHNOLOGY",
                    "nom_raison_sociale": "OCTO-TECHNOLOGY",
                    "siege": {
                        "siret": "41816609600069",
                        "adresse": "34 AVENUE DE L'OPERA 75002 PARIS",
                        "activite_principale": "62.02A",
                        "tranche_effectif_salarie": "41",
                        "etat_administratif": "A",
                    },
                    "activite_principale": "62.02A",
                    "tranche_effectif_salarie": "41",
                    "etat_administratif": "A",
                    "dirigeants": [
                        {
                            "nom": "ROUX",
                            "prenoms": "OLIVIER",
                            "qualite": "Président de SAS",
                            "type_dirigeant": "personne physique",
                        }
                    ],
                }
            ]
        }

        mock_scrape_res = {
            "emails": ["contact@octo.com"],
            "phones": ["01 42 68 50 00"],
            "website": "https://octo.com",
        }

        with patch.object(self.enricher, "query_recherche_entreprises", return_value=fake_api_response["results"][0]), \
             patch.object(self.enricher, "scrape_website", return_value=mock_scrape_res), \
             patch.object(self.enricher, "verify_domain_mx", return_value=True):

            res = self.enricher.enrich_company("OCTO Technology", domain="octo.com")

            comp = res["company"]
            contacts = res["contacts"]

            # Vérification fiche entreprise
            self.assertEqual(comp["siren"], "418166096")
            self.assertEqual(comp["name"], "OCTO Technology")
            self.assertEqual(comp["legal_name"], "OCTO-TECHNOLOGY")
            self.assertEqual(comp["address"], "34 AVENUE DE L'OPERA 75002 PARIS")
            self.assertIn("500 à 999 salariés", comp["employees"])
            self.assertEqual(comp["naf"], "62.02A")
            self.assertEqual(comp["domain"], "octo.com")
            self.assertEqual(comp["website"], "https://octo.com")
            self.assertIn("contact@octo.com", comp["emails"])
            self.assertIn("01 42 68 50 00", comp["phones"])

            # Vérification contacts / décideurs
            self.assertEqual(len(contacts), 1)
            cnt = contacts[0]
            self.assertEqual(cnt["company_name"], "OCTO Technology")
            self.assertEqual(cnt["siren"], "418166096")
            self.assertEqual(cnt["first_name"], "Olivier")
            self.assertEqual(cnt["last_name"], "Roux")
            self.assertEqual(cnt["role"], "Président de SAS")
            self.assertEqual(cnt["email"], "olivier.roux@octo.com")
            self.assertIn("linkedin.com/search", cnt["linkedin_url"])
            self.assertIn("Olivier", cnt["linkedin_url"])
            self.assertEqual(cnt["source"], "recherche_entreprises_gouv+dns_mx")

            # Vérification insertion dans la base SQLite locale
            with sqlite3.connect(self.enricher.db_path) as conn:
                cursor = conn.cursor()
                comp_row = cursor.execute("SELECT siren, legal_name FROM companies WHERE siren='418166096'").fetchone()
                self.assertIsNotNone(comp_row)
                self.assertEqual(comp_row[1], "OCTO-TECHNOLOGY")

                cont_row = cursor.execute("SELECT first_name, last_name, email FROM contacts WHERE siren='418166096'").fetchone()
                self.assertIsNotNone(cont_row)
                self.assertEqual(cont_row[0], "Olivier")
                self.assertEqual(cont_row[2], "olivier.roux@octo.com")

    def test_enrich_company_auto_detect_domain(self):
        with patch.object(self.enricher, "query_recherche_entreprises", return_value=None), \
             patch.object(self.enricher, "scrape_website", return_value={"emails": [], "phones": [], "website": "https://freelance.com"}), \
             patch.object(self.enricher, "verify_domain_mx", return_value=False):

            res = self.enricher.enrich_company("Freelance.com")
            comp = res["company"]
            self.assertEqual(comp["domain"], "freelance.com")
            self.assertEqual(comp["website"], "https://freelance.com")

    def test_enrich_from_missions(self):
        # Création d'une base missions SQLite fictive
        missions_db_path = self.output_dir / "test_missions.db"
        with sqlite3.connect(missions_db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("CREATE TABLE missions (id TEXT PRIMARY KEY, company TEXT)")
            cursor.execute("INSERT INTO missions VALUES ('1', 'OCTO Technology')")
            cursor.execute("INSERT INTO missions VALUES ('2', 'Cheops Technology')")
            cursor.execute("INSERT INTO missions VALUES ('3', 'OCTO Technology')")  # Doublon
            cursor.execute("INSERT INTO missions VALUES ('4', '')")  # Vide
            conn.commit()

        with patch.object(self.enricher, "enrich_company", return_value={"company": {"name": "Mocked"}, "contacts": []}) as mock_enrich:
            results = self.enricher.enrich_from_missions(str(missions_db_path), limit=10)
            self.assertEqual(len(results), 2)  # Seulement 2 entreprises uniques non vides
            self.assertEqual(mock_enrich.call_count, 2)

    def test_save_and_export(self):
        # Injection de données dans l'enrichisseur
        self.enricher.companies["418166096"] = {
            "siren": "418166096",
            "name": "OCTO Technology",
            "legal_name": "OCTO-TECHNOLOGY",
            "address": "34 AVENUE DE L'OPERA 75002 PARIS",
            "employees": "500 à 999 salariés (code 41)",
            "naf": "62.02A",
            "domain": "octo.com",
            "emails": json.dumps(["contact@octo.com"]),
            "phones": json.dumps(["01 42 68 50 00"]),
            "website": "https://octo.com",
            "created_at": "2026-11-12T14:00:00Z",
            "updated_at": "2026-11-12T14:00:00Z",
        }
        self.enricher.contacts.append({
            "id": "cnt_418166096_olivier_roux",
            "company_name": "OCTO Technology",
            "siren": "418166096",
            "first_name": "Olivier",
            "last_name": "Roux",
            "role": "Président de SAS",
            "email": "olivier.roux@octo.com",
            "phone": "01 42 68 50 00",
            "linkedin_url": "https://www.linkedin.com/search/results/all/?keywords=Olivier+Roux+OCTO+Technology",
            "source": "recherche_entreprises_gouv+dns_mx",
            "created_at": "2026-11-12T14:00:00Z",
        })

        paths = self.enricher.save_and_export(export_files=True)

        # 1. Vérification base SQLite
        db_file = Path(paths["db"])
        self.assertTrue(db_file.exists())
        with sqlite3.connect(db_file) as conn:
            cursor = conn.cursor()
            companies = cursor.execute("SELECT * FROM companies").fetchall()
            self.assertEqual(len(companies), 1)
            self.assertEqual(companies[0][0], "418166096")

            contacts = cursor.execute("SELECT * FROM contacts").fetchall()
            self.assertEqual(len(contacts), 1)
            self.assertEqual(contacts[0][3], "Olivier")

        # 2. Vérification JSON
        comp_json = Path(paths["companies_json"])
        self.assertTrue(comp_json.exists())
        with open(comp_json, "r", encoding="utf-8") as f:
            data = json.load(f)
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["siren"], "418166096")

        cont_json = Path(paths["contacts_json"])
        self.assertTrue(cont_json.exists())
        with open(cont_json, "r", encoding="utf-8") as f:
            data_cont = json.load(f)
            self.assertEqual(len(data_cont), 1)
            self.assertEqual(data_cont[0]["first_name"], "Olivier")

        # 3. Vérification CSV
        comp_csv = Path(paths["companies_csv"])
        self.assertTrue(comp_csv.exists())
        with open(comp_csv, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["siren"], "418166096")
            self.assertEqual(rows[0]["name"], "OCTO Technology")

        cont_csv = Path(paths["contacts_csv"])
        self.assertTrue(cont_csv.exists())
        with open(cont_csv, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["first_name"], "Olivier")
            self.assertEqual(rows[0]["role"], "Président de SAS")


if __name__ == "__main__":
    unittest.main()
