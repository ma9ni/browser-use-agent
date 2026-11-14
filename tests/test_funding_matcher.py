"""
Tests unitaires pour le module Funding Matcher (Intelligence Commerciale B2B).
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from agents.intelligence.funding_matcher import (
    FundingMatcher,
    generate_personalized_pitch,
)


class TestFundingMatcherPitchGeneration(unittest.TestCase):
    def test_pitch_with_round_and_investors(self):
        subject, body = generate_personalized_pitch(
            company_name="CloudScale",
            contact_name="Alice Martin",
            contact_role="CTO & Co-founder",
            amount_raw="5M€",
            round_type="Série A",
            investors="Partech, Eurazeo",
            sector="FinTech",
        )
        self.assertIn("Série A", subject)
        self.assertIn("CloudScale", subject)
        self.assertIn("Bonjour Alice", body)
        self.assertIn("5M€", body)
        self.assertIn("Partech, Eurazeo", body)
        self.assertIn("CTO & Co-founder", body)
        self.assertIn("Kubernetes", body)

    def test_pitch_with_amount_only(self):
        subject, body = generate_personalized_pitch(
            company_name="Acme Corp",
            contact_name="Bob Dupont",
            contact_role="Directeur Technique",
            amount_raw="2.5M€",
            round_type="",
            investors="",
            sector="B2B SaaS",
        )
        self.assertIn("2.5M€", subject)
        self.assertIn("Bonjour Bob", body)
        self.assertIn("2.5M€", body)

    def test_pitch_default_when_no_contact_name(self):
        subject, body = generate_personalized_pitch(
            company_name="UnknownTech",
            contact_name="",
            contact_role="",
            amount_raw="",
            round_type="",
            investors="",
            sector="",
        )
        self.assertIn("Bonjour Madame, Monsieur", body)
        self.assertIn("UnknownTech", subject)


class TestFundingMatcherDatabase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_freelanceflow.db"

        # Création et initialisation d'une base SQLite temporaire
        with sqlite3.connect(self.db_path) as conn:
            c = conn.cursor()
            c.execute("""
                CREATE TABLE fundings (
                    id TEXT PRIMARY KEY,
                    company_name TEXT,
                    company_slug TEXT,
                    amount_raw TEXT,
                    amount_eur INTEGER,
                    round_type TEXT,
                    investors TEXT,
                    founders TEXT,
                    sector TEXT,
                    date TEXT,
                    description TEXT
                )
            """)
            c.execute("""
                CREATE TABLE contacts (
                    id TEXT PRIMARY KEY,
                    company_name TEXT,
                    company TEXT,
                    name TEXT,
                    first_name TEXT,
                    last_name TEXT,
                    role TEXT,
                    email TEXT,
                    phone TEXT,
                    linkedin_url TEXT,
                    author_name TEXT,
                    author_headline TEXT,
                    emails TEXT,
                    phones TEXT
                )
            """)
            # Données de test
            c.execute("""
                INSERT INTO fundings (id, company_name, company_slug, round_type, amount_raw, amount_eur, investors, sector, date)
                VALUES ('f1', 'DataPeak', 'datapeak', 'Seed', '1.8M€', 1800000, 'Kima Ventures', 'Data/AI', '2026-11-01')
            """)
            c.execute("""
                INSERT INTO contacts (id, company_name, company, name, first_name, last_name, role, email)
                VALUES ('c1', 'DataPeak', 'DataPeak', 'Sophie Laurent', 'Sophie', 'Laurent', 'Co-Founder & CTO', 'sophie@datapeak.io')
            """)
            conn.commit()

        self.matcher = FundingMatcher(db_path=self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_generate_all_pitches(self):
        pitches = self.matcher.generate_all_pitches(limit=10)
        self.assertEqual(len(pitches), 1)

        pitch = pitches[0]
        self.assertEqual(pitch["company_name"], "DataPeak")
        self.assertEqual(pitch["contact_name"], "Sophie Laurent")
        self.assertIn("Seed", pitch["subject"])
        self.assertEqual(pitch["contact_email"], "sophie@datapeak.io")

        # Vérifier la persistance en base
        pitches_in_db = self.matcher.get_pitches(limit=10)
        self.assertEqual(len(pitches_in_db), 1)
        self.assertEqual(pitches_in_db[0]["company_name"], "DataPeak")


if __name__ == "__main__":
    unittest.main()
