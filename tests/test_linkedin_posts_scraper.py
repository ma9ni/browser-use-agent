"""
Tests unitaires complets pour le scrappeur de posts LinkedIn & décideurs
(agents.playwright.linkedin_posts_scraper).
"""

import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agents.playwright.linkedin_posts_scraper import (
    DEFAULT_SEARCH_URL,
    LinkedInNotLoggedInError,
    LinkedInPostsScraper,
    build_search_url,
    clean_linkedin_url,
    extract_emails,
    extract_phones,
    is_linkedin_login_required,
    parse_author_headline,
    parse_post_card,
    parse_posts_from_html,
)


class TestLinkedInPostsScraper(unittest.TestCase):
    def test_extract_emails(self):
        text = (
            "Bonjour à tous ! Nous recherchons un freelance DevOps / SRE.\n"
            "Contactez-moi à recrutement.tech@company.com ou contact@cloud-agency.fr.\n"
            "Email secondaire: (missions@acme.io), ou devops@startup.paris!\n"
            "Ne pas matcher avatar@2x.png ni style@theme.css"
        )
        emails = extract_emails(text)
        expected = [
            "recrutement.tech@company.com",
            "contact@cloud-agency.fr",
            "missions@acme.io",
            "devops@startup.paris",
        ]
        self.assertEqual(emails, expected)
        self.assertEqual(extract_emails(""), [])
        self.assertEqual(extract_emails(None), [])

    def test_extract_phones(self):
        text = (
            "Discutons de la mission : tel 06 12 34 56 78 ou 07.98.76.54.32.\n"
            "Standard : 01 42 68 00 00.\n"
            "WhatsApp : +33 6 11 22 33 44 ou +33600000000 ou 0033 6 55 44 33 22.\n"
            "International : +44 7911 123456."
        )
        phones = extract_phones(text)
        self.assertIn("06 12 34 56 78", phones)
        self.assertIn("07.98.76.54.32", phones)
        self.assertIn("01 42 68 00 00", phones)
        self.assertIn("+33 6 11 22 33 44", phones)
        self.assertIn("+33600000000", phones)
        self.assertIn("0033 6 55 44 33 22", phones)
        self.assertIn("+44 7911 123456", phones)
        self.assertEqual(extract_phones(""), [])
        self.assertEqual(extract_phones(None), [])

    def test_parse_author_headline(self):
        self.assertEqual(
            parse_author_headline("CTO @ FinTech Leaders"),
            ("CTO", "FinTech Leaders"),
        )
        self.assertEqual(
            parse_author_headline("Tech Recruiter chez InnoTalent"),
            ("Tech Recruiter", "InnoTalent"),
        )
        self.assertEqual(
            parse_author_headline("VP of Engineering | Cloud & SRE"),
            ("VP of Engineering", "Cloud & SRE"),
        )
        self.assertEqual(
            parse_author_headline("Lead DevOps - ScaleUp Paris"),
            ("Lead DevOps", "ScaleUp Paris"),
        )
        self.assertEqual(
            parse_author_headline("Consultant DevOps SRE Freelance"),
            ("Consultant DevOps SRE Freelance", ""),
        )
        self.assertEqual(parse_author_headline(""), ("", ""))
        self.assertEqual(parse_author_headline(None), ("", ""))

    def test_clean_linkedin_url(self):
        dirty_profile = "https://www.linkedin.com/in/ahmed-dev/?miniProfileUrn=urn%3Ali%3Afs_miniProfile%3A123&trk=public"
        self.assertEqual(
            clean_linkedin_url(dirty_profile),
            "https://www.linkedin.com/in/ahmed-dev/",
        )
        relative_profile = "/in/john-doe"
        self.assertEqual(
            clean_linkedin_url(relative_profile),
            "https://www.linkedin.com/in/john-doe/",
        )
        self.assertEqual(clean_linkedin_url(""), "")
        self.assertEqual(clean_linkedin_url(None), "")

    def test_build_search_url(self):
        url = build_search_url("freelance DevOps", sort_by="date_posted")
        self.assertIn("https://www.linkedin.com/search/results/content/?", url)
        self.assertIn("keywords=freelance+DevOps", url)
        self.assertIn("sortBy=%22date_posted%22", url)
        self.assertIn("origin=SWITCH_SEARCH_VERTICAL", url)

    def test_is_linkedin_login_required(self):
        # 1. Par URL
        self.assertTrue(is_linkedin_login_required("https://www.linkedin.com/login"))
        self.assertTrue(is_linkedin_login_required("https://www.linkedin.com/checkpoint/lg/login-submit"))
        self.assertTrue(is_linkedin_login_required("https://www.linkedin.com/authwall?trk=rip"))

        # 2. Par contenu HTML
        login_html = """
        <html>
            <head><title>S'identifier | LinkedIn</title></head>
            <body>
                <form class="login__form">
                    <input name="session_key" type="text" />
                    <button data-id="sign-in-form__submit-btn">S'identifier</button>
                </form>
            </body>
        </html>
        """
        self.assertTrue(is_linkedin_login_required("https://www.linkedin.com/search/results/content/", login_html))

        # 3. Authwall
        authwall_html = '<html><body><div class="authwall-join-form">Rejoignez LinkedIn</div></body></html>'
        self.assertTrue(is_linkedin_login_required("https://www.linkedin.com/feed/", authwall_html))

        # 4. Connecté : page normale
        logged_in_html = '<html><head><title>Feed | LinkedIn</title></head><body><div id="global-nav"></div></body></html>'
        self.assertFalse(is_linkedin_login_required("https://www.linkedin.com/search/results/content/", logged_in_html))

    def test_parse_post_card(self):
        sample_card_html = """
        <div class="feed-shared-update-v2" data-urn="urn:li:activity:7123456789012345678">
            <div class="update-components-actor">
                <a class="update-components-actor__image" href="/in/sophie-martin-tech/?miniProfileUrn=urn%3Ali%3A123">
                    <span class="update-components-actor__name">
                        <span aria-hidden="true">Sophie Martin</span>
                        <span class="visually-hidden">Voir le profil de Sophie Martin</span>
                    </span>
                </a>
                <div class="update-components-actor__description">
                    <span aria-hidden="true">Tech Recruiter chez InnoCloud</span>
                </div>
                <div class="update-components-actor__sub-description">
                    <span aria-hidden="true">il y a 2 j • Modifié • </span>
                </div>
            </div>
            <div class="feed-shared-update-v2__description">
                <span class="break-words">
                    🚀 Mission Freelance DevOps Kubernetes &amp; Terraform !
                    Localisation : Paris / Télétravail hybride.
                    TJM : 650-700€ selon profil.
                    Envoyez votre CV à sophie.recrutement@innocloud.fr ou contactez-moi au 06 12 34 56 78.
                </span>
                <button class="feed-shared-inline-show-more-text__button">...voir plus</button>
            </div>
            <a class="app-aware-link" href="https://www.linkedin.com/feed/update/urn:li:activity:7123456789012345678/">Voir le post</a>
        </div>
        """

        post = parse_post_card(sample_card_html)
        self.assertIsNotNone(post)
        self.assertEqual(post["id"], "urn:li:activity:7123456789012345678")
        self.assertEqual(post["author_name"], "Sophie Martin")
        self.assertEqual(post["author_headline"], "Tech Recruiter chez InnoCloud")
        self.assertEqual(post["author_profile_url"], "https://www.linkedin.com/in/sophie-martin-tech/")
        self.assertEqual(post["post_url"], "https://www.linkedin.com/feed/update/urn:li:activity:7123456789012345678/")
        self.assertEqual(post["published_date"], "il y a 2 j")
        self.assertIn("sophie.recrutement@innocloud.fr", post["extracted_emails"])
        self.assertIn("06 12 34 56 78", post["extracted_phones"])
        self.assertIn("Mission Freelance DevOps Kubernetes & Terraform", post["post_text"])
        self.assertNotIn("...voir plus", post["post_text"])

    def test_parse_posts_from_html(self):
        multi_posts_html = """
        <html>
            <body>
                <div class="search-results-container">
                    <div class="feed-shared-update-v2" data-urn="urn:li:activity:1111111111">
                        <span class="update-components-actor__name">
                            <span aria-hidden="true">Alice Dupont</span>
                        </span>
                        <div class="update-components-actor__description">CTO @ FinTech SAS</div>
                        <a href="/in/alice-dupont/">Profil</a>
                        <div class="feed-shared-update-v2__description">Post 1 : contactez alice@fintech.fr</div>
                    </div>
                    <div class="feed-shared-update-v2" data-urn="urn:li:activity:2222222222">
                        <span class="update-components-actor__name">
                            <span aria-hidden="true">Bob Builder</span>
                        </span>
                        <div class="update-components-actor__description">VP Engineering @ CloudScale</div>
                        <a href="/in/bob-builder/">Profil</a>
                        <div class="feed-shared-update-v2__description">Post 2 : tel 07 11 22 33 44</div>
                    </div>
                </div>
            </body>
        </html>
        """
        posts = parse_posts_from_html(multi_posts_html)
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]["id"], "urn:li:activity:1111111111")
        self.assertEqual(posts[0]["author_name"], "Alice Dupont")
        self.assertEqual(posts[0]["extracted_emails"], ["alice@fintech.fr"])
        self.assertEqual(posts[1]["id"], "urn:li:activity:2222222222")
        self.assertEqual(posts[1]["author_name"], "Bob Builder")
        self.assertEqual(posts[1]["extracted_phones"], ["07 11 22 33 44"])

    def test_persistence_sqlite_json_csv_and_contacts_update(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            scraper = LinkedInPostsScraper(output_dir=tmp_path, profile_dir=tmp_path / "profiles")

            sample_posts = [
                {
                    "id": "urn:li:activity:1001",
                    "author_name": "Marc Lemoine",
                    "author_headline": "CTO @ CloudWave",
                    "author_profile_url": "https://www.linkedin.com/in/marc-lemoine/",
                    "post_url": "https://www.linkedin.com/feed/update/urn:li:activity:1001/",
                    "post_text": "Recherche SRE freelance. Contact marc@cloudwave.io ou 06 11 22 33 44",
                    "published_date": "il y a 1 j",
                    "extracted_emails": ["marc@cloudwave.io"],
                    "extracted_phones": ["06 11 22 33 44"],
                },
                {
                    "id": "urn:li:activity:1002",
                    "author_name": "Claire Martin",
                    "author_headline": "Head of Talent chez ScaleTech",
                    "author_profile_url": "https://www.linkedin.com/in/claire-martin-scaletech/",
                    "post_url": "https://www.linkedin.com/feed/update/urn:li:activity:1002/",
                    "post_text": "Mission DevOps AWS/Terraform. claire@scaletech.com",
                    "published_date": "il y a 3 h",
                    "extracted_emails": ["claire@scaletech.com"],
                    "extracted_phones": [],
                },
            ]

            summary = scraper.save_and_export(sample_posts, export_files=True)
            self.assertEqual(summary["total_posts"], 2)
            self.assertEqual(summary["new_posts_count"], 2)
            self.assertEqual(summary["total_contacts"], 2)

            # 1. Vérification SQLite
            db_file = scraper.db_path
            self.assertTrue(db_file.exists())

            with sqlite3.connect(db_file) as conn:
                posts_count = conn.execute("SELECT COUNT(*) FROM linkedin_posts").fetchone()[0]
                self.assertEqual(posts_count, 2)

                marc_post = conn.execute(
                    "SELECT author_name, author_headline, extracted_emails, extracted_phones FROM linkedin_posts WHERE id = ?",
                    ("urn:li:activity:1001",),
                ).fetchone()
                self.assertEqual(marc_post[0], "Marc Lemoine")
                self.assertEqual(marc_post[1], "CTO @ CloudWave")
                self.assertEqual(json.loads(marc_post[2]), ["marc@cloudwave.io"])
                self.assertEqual(json.loads(marc_post[3]), ["06 11 22 33 44"])

                contacts_count = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
                self.assertEqual(contacts_count, 2)

                marc_contact = conn.execute(
                    "SELECT name, headline, company, role, emails, phones, post_count FROM contacts WHERE id = ?",
                    ("https://www.linkedin.com/in/marc-lemoine/",),
                ).fetchone()
                self.assertEqual(marc_contact[0], "Marc Lemoine")
                self.assertEqual(marc_contact[1], "CTO @ CloudWave")
                self.assertEqual(marc_contact[2], "CloudWave")
                self.assertEqual(marc_contact[3], "CTO")
                self.assertEqual(json.loads(marc_contact[4]), ["marc@cloudwave.io"])
                self.assertEqual(json.loads(marc_contact[5]), ["06 11 22 33 44"])
                self.assertEqual(marc_contact[6], 1)

            # 2. Vérification Exports JSON
            json_posts_file = tmp_path / "linkedin_posts.json"
            self.assertTrue(json_posts_file.exists())
            with open(json_posts_file, "r", encoding="utf-8") as f:
                loaded_posts = json.load(f)
            self.assertEqual(len(loaded_posts), 2)
            self.assertEqual(loaded_posts[0]["author_name"], "Marc Lemoine")

            json_contacts_file = tmp_path / "linkedin_contacts.json"
            self.assertTrue(json_contacts_file.exists())
            with open(json_contacts_file, "r", encoding="utf-8") as f:
                loaded_contacts = json.load(f)
            self.assertEqual(len(loaded_contacts), 2)

            # 3. Vérification Exports CSV
            csv_posts_file = tmp_path / "linkedin_posts.csv"
            self.assertTrue(csv_posts_file.exists())
            with open(csv_posts_file, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                posts_csv_rows = list(reader)
            self.assertEqual(len(posts_csv_rows), 2)
            self.assertIn("marc@cloudwave.io", posts_csv_rows[0]["extracted_emails"])

            csv_contacts_file = tmp_path / "linkedin_contacts.csv"
            self.assertTrue(csv_contacts_file.exists())
            with open(csv_contacts_file, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                contacts_csv_rows = list(reader)
            self.assertEqual(len(contacts_csv_rows), 2)

            # 4. Test de mise à jour incrémentale d'un contact existant
            second_post_marc = {
                "id": "urn:li:activity:1003",
                "author_name": "Marc Lemoine",
                "author_headline": "CTO @ CloudWave",
                "author_profile_url": "https://www.linkedin.com/in/marc-lemoine/",
                "post_url": "https://www.linkedin.com/feed/update/urn:li:activity:1003/",
                "post_text": "Nouvelle offre SRE. Écrivez à marc.pro@cloudwave.io ou 06 99 88 77 66",
                "published_date": "il y a 10 min",
                "extracted_emails": ["marc.pro@cloudwave.io"],
                "extracted_phones": ["06 99 88 77 66"],
            }
            summary2 = scraper.save_and_export([second_post_marc])
            self.assertEqual(summary2["total_posts"], 3)
            self.assertEqual(summary2["new_posts_count"], 1)
            # Le nombre de contacts reste à 2 (Marc mis à jour, Claire inchangée)
            self.assertEqual(summary2["total_contacts"], 2)

            with sqlite3.connect(db_file) as conn:
                updated_marc = conn.execute(
                    "SELECT emails, phones, post_count, last_post_id FROM contacts WHERE id = ?",
                    ("https://www.linkedin.com/in/marc-lemoine/",),
                ).fetchone()
                emails = json.loads(updated_marc[0])
                phones = json.loads(updated_marc[1])
                self.assertIn("marc@cloudwave.io", emails)
                self.assertIn("marc.pro@cloudwave.io", emails)
                self.assertIn("06 11 22 33 44", phones)
                self.assertIn("06 99 88 77 66", phones)
                self.assertEqual(updated_marc[2], 2)
                self.assertEqual(updated_marc[3], "urn:li:activity:1003")

    def test_clean_profile_locks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            profile_dir = Path(tmpdir) / "profiles" / "linkedin"
            profile_dir.mkdir(parents=True, exist_ok=True)
            lock_file = profile_dir / "SingletonLock"
            lock_file.touch()
            self.assertTrue(lock_file.exists())

            scraper = LinkedInPostsScraper(output_dir=tmpdir, profile_dir=profile_dir)
            scraper._clean_profile_locks()
            self.assertFalse(lock_file.exists())

    def test_not_logged_in_error_message(self):
        err = LinkedInNotLoggedInError(
            "Vous n'êtes pas connecté sur LinkedIn. Lancez 'python main.py login-linkedin' "
            "pour vous connecter avec votre profil persistant."
        )
        self.assertIn("python main.py login-linkedin", str(err))


if __name__ == "__main__":
    unittest.main()
