"""
Module d'enrichissement d'entreprises et de décideurs / CEOs (Company & Decision Maker Enricher).

Spécifications fonctionnelles :
1. API Recherche Entreprises (Gouv France, 100% gratuit, sans clé) :
   - Endpoint: https://recherche-entreprises.api.gouv.fr/search?q={query}&page=1&per_page=1
   - Extrait: SIREN, SIRET du siège, raison sociale / nom commercial, adresse, tranche d'effectifs,
     code NAF/activité, statut.
   - Extrait les dirigeants légaux (dirigeants : nom, prenoms, qualite ex: Président, DG, Gérant) -> fiches Contacts/CEOs.
2. Scraping du site web de l'entreprise (Playwright / HTTP) :
   - Visite de la page d'accueil, /contact et /mentions-legales.
   - Extraire par regex les emails et téléphones français.
   - Générateur de patterns d'emails nominatifs pour les dirigeants avec vérification DNS MX du domaine.
3. Persistance SQLite + JSON + CSV :
   - Table companies (siren, name, legal_name, address, employees, naf, domain, emails, phones, website, created_at, updated_at).
   - Table contacts (id, company_name, siren, first_name, last_name, role, email, phone, linkedin_url, source, created_at).
   - Export automatique en JSON et CSV dans le dossier spécifié.
4. Classe CompanyEnricher :
   - enrich_company(company_name, domain=None)
   - enrich_from_missions(missions_db_path, limit=None)
   - save_and_export(output_dir=None)
"""

from __future__ import annotations

import csv
import json
import logging
import re
import socket
import subprocess
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
import sqlite3

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# Mapping officiel INSEE des tranches d'effectifs salariés
TRANCHES_EFFECTIFS: Dict[str, str] = {
    "NN": "Unités non employeuses",
    "00": "0 salarié",
    "01": "1 ou 2 salariés",
    "02": "3 à 5 salariés",
    "03": "6 à 9 salariés",
    "11": "10 à 19 salariés",
    "12": "20 à 49 salariés",
    "21": "50 à 99 salariés",
    "22": "100 à 199 salariés",
    "31": "200 à 249 salariés",
    "32": "250 à 499 salariés",
    "41": "500 à 999 salariés",
    "42": "1000 à 1999 salariés",
    "51": "2000 à 4999 salariés",
    "52": "5000 à 9999 salariés",
    "53": "10000 salariés et plus",
}

# Regex conformes aux spécifications
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
PHONE_FR_REGEX = re.compile(
    r"(?:(?:\+33|0033)[\s.-]?[1-9](?:[\s.-]?\d{2}){4}|0[1-9](?:[\s.-]?\d{2}){4})"
)

# Filtres pour faux-positifs emails
IGNORED_EMAIL_EXTENSIONS = {
    "png", "jpg", "jpeg", "gif", "svg", "webp", "ico",
    "css", "js", "woff", "woff2", "ttf", "eot", "mp4", "pdf"
}
IGNORED_EMAIL_DOMAINS = {
    "example.com", "domain.com", "email.com", "sentry.io",
    "w3.org", "schema.org", "github.com", "google.com",
    "cloudflare.com", "gravatar.com", "wordpress.org"
}


def clean_text(text: Optional[str]) -> str:
    """Nettoie les espaces superflus d'une chaîne."""
    if not text:
        return ""
    return re.sub(r"\s+", " ", str(text)).strip()


def slugify_name(text: Optional[str], keep_hyphen: bool = False) -> str:
    """Transforme un nom en slug ascii sans accents pour générer des identifiants et emails."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKD", str(text)).encode("ASCII", "ignore").decode("utf-8")
    if keep_hyphen:
        norm = re.sub(r"[^a-zA-Z0-9-]", "", norm.lower()).strip("-")
    else:
        norm = re.sub(r"[^a-zA-Z0-9]", "", norm.lower())
    return norm


def normalize_domain(domain_or_url: Optional[str]) -> str:
    """Extrait le nom de domaine propre sans protocole, port, chemin ni www."""
    if not domain_or_url:
        return ""
    d = str(domain_or_url).strip().lower()
    if not d.startswith(("http://", "https://")):
        d = "https://" + d
    try:
        parsed = urllib.parse.urlparse(d)
        netloc = parsed.netloc or parsed.path
        netloc = netloc.split(":")[0]
        if netloc.startswith("www."):
            netloc = netloc[4:]
        return netloc.strip("/")
    except Exception:
        return ""


def clean_phone_number(phone_raw: str) -> str:
    """Normalise un numéro de téléphone français standard."""
    digits = re.sub(r"[^\d+]", "", phone_raw)
    if digits.startswith("+33"):
        digits = "0" + digits[3:]
    elif digits.startswith("0033"):
        digits = "0" + digits[4:]
    if len(digits) == 10 and digits.startswith("0"):
        return f"{digits[0:2]} {digits[2:4]} {digits[4:6]} {digits[6:8]} {digits[8:10]}"
    return phone_raw.strip()


def is_valid_email(email: str) -> bool:
    """Vérifie si un email extrait est syntaxiquement valide et non fictif."""
    if not email or "@" not in email:
        return False
    parts = email.split("@")
    if len(parts) != 2:
        return False
    user, domain = parts
    if not user or not domain:
        return False
    domain_lower = domain.lower()
    ext = domain_lower.split(".")[-1]
    if ext in IGNORED_EMAIL_EXTENSIONS:
        return False
    if domain_lower in IGNORED_EMAIL_DOMAINS:
        return False
    if len(user) > 64 or len(domain) > 100:
        return False
    return True


class CompanyEnricher:
    """
    Enrichisseur d'entreprises et de décideurs clés (CEOs, Dirigeants).
    Interroge l'API Recherche Entreprises Gouv, inspecte le site web et persiste en SQLite / JSON / CSV.
    """

    GOUV_API_URL = "https://recherche-entreprises.api.gouv.fr/search"

    def __init__(
        self,
        output_dir: str = "data",
        db_name: str = "freelanceflow.db",
        use_playwright: bool = False,
        timeout: int = 10,
    ):
        self.output_dir = Path(output_dir)
        self.db_name = db_name
        self.db_path = self.output_dir / self.db_name
        self.use_playwright = use_playwright
        self.timeout = timeout

        # Session HTTP réutilisable avec headers standards
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
        })

        # Cache en mémoire
        self.companies: Dict[str, Dict[str, Any]] = {}
        self.contacts: List[Dict[str, Any]] = []

        self._init_db()

    def _init_db(self, db_file_path: Optional[Path] = None) -> None:
        """Initialise les tables SQLite companies et contacts."""
        path = db_file_path or self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS companies (
                    siren TEXT PRIMARY KEY,
                    name TEXT,
                    legal_name TEXT,
                    address TEXT,
                    employees TEXT,
                    naf TEXT,
                    domain TEXT,
                    emails TEXT,
                    phones TEXT,
                    website TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS contacts (
                    id TEXT PRIMARY KEY,
                    company_name TEXT,
                    siren TEXT,
                    first_name TEXT,
                    last_name TEXT,
                    role TEXT,
                    email TEXT,
                    phone TEXT,
                    linkedin_url TEXT,
                    source TEXT,
                    created_at TEXT
                )
            """)
            conn.commit()

    def query_recherche_entreprises(self, query: str) -> Optional[Dict[str, Any]]:
        """
        Interroge l'API Recherche Entreprises Gouv (100% gratuit, sans clé).
        Endpoint : https://recherche-entreprises.api.gouv.fr/search?q={query}&page=1&per_page=1
        """
        query_clean = clean_text(query)
        if not query_clean:
            return None

        params = {"q": query_clean, "page": 1, "per_page": 1}
        try:
            resp = self.session.get(self.GOUV_API_URL, params=params, timeout=self.timeout)
            if resp.status_code != 200:
                logger.warning("Erreur API Gouv Recherche Entreprises: status %s pour '%s'", resp.status_code, query_clean)
                return None
            data = resp.json()
            results = data.get("results", [])
            if not results:
                logger.info("Aucun résultat trouvé pour l'entreprise '%s'", query_clean)
                return None
            return results[0]
        except Exception as e:
            logger.warning("Exception lors de l'appel API Gouv pour '%s': %s", query_clean, e)
            return None

    def verify_domain_mx(self, domain: str) -> bool:
        """
        Vérifie si le domaine possède des enregistrements DNS MX valides.
        Utilise 'host -t MX' ou 'dig +short MX' en priorité, puis fallback socket.
        """
        clean_d = normalize_domain(domain)
        if not clean_d:
            return False

        # 1. Utilisation de 'host -t MX'
        try:
            res = subprocess.run(
                ["host", "-t", "MX", clean_d],
                capture_output=True,
                text=True,
                timeout=4,
            )
            out = res.stdout.lower()
            if res.returncode == 0 and ("mail is handled by" in out or "has mx record" in out):
                return True
            if res.returncode == 0 and ("has no mx record" in out or "not found" in out):
                return False
            if res.returncode != 0:
                return False
        except FileNotFoundError:
            pass
        except Exception:
            pass

        # 2. Utilisation de 'dig +short MX'
        try:
            res = subprocess.run(
                ["dig", "+short", "MX", clean_d],
                capture_output=True,
                text=True,
                timeout=4,
            )
            out = res.stdout.strip()
            if res.returncode == 0 and len(out) > 0:
                return True
            if res.returncode == 0 and len(out) == 0:
                return False
        except FileNotFoundError:
            pass
        except Exception:
            pass

        # 3. Fallback résolution de nom d'hôte classique (A/AAAA)
        try:
            socket.gethostbyname(clean_d)
            return True
        except Exception:
            return False

    def generate_email_patterns(self, first_name: str, last_name: str, domain: str) -> List[str]:
        """
        Génère les combinaisons d'emails nominatifs pour un dirigeant :
        - prenom.nom@domaine
        - p.nom@domaine
        - prenom@domaine
        - nom.prenom@domaine
        - pnom@domaine
        """
        clean_d = normalize_domain(domain)
        if not clean_d or not last_name:
            return []

        fn_clean = slugify_name(first_name)
        ln_clean = slugify_name(last_name)
        fn_hyphen = slugify_name(first_name, keep_hyphen=True)
        ln_hyphen = slugify_name(last_name, keep_hyphen=True)

        patterns = []
        if fn_clean and ln_clean:
            patterns.append(f"{fn_clean}.{ln_clean}@{clean_d}")
            patterns.append(f"{fn_clean[0]}.{ln_clean}@{clean_d}")
            if fn_hyphen != fn_clean:
                patterns.append(f"{fn_hyphen}.{ln_hyphen}@{clean_d}")
            patterns.append(f"{fn_clean}@{clean_d}")
            patterns.append(f"{ln_clean}.{fn_clean}@{clean_d}")
            patterns.append(f"{fn_clean[0]}{ln_clean}@{clean_d}")
            patterns.append(f"{fn_clean}{ln_clean}@{clean_d}")
        elif ln_clean:
            patterns.append(f"{ln_clean}@{clean_d}")
            patterns.append(f"contact@{clean_d}")

        # Déduplication avec préservation de l'ordre
        seen = set()
        deduped = []
        for p in patterns:
            if p not in seen:
                seen.add(p)
                deduped.append(p)
        return deduped

    def scrape_website(self, domain_or_url: str) -> Dict[str, Any]:
        """
        Visite la page d'accueil, /contact et /mentions-legales pour extraire emails et téléphones.
        Supporte HTTP par défaut et Playwright si activé.
        """
        clean_d = normalize_domain(domain_or_url)
        if not clean_d:
            return {"emails": [], "phones": [], "website": ""}

        base_url = f"https://{clean_d}"
        paths = ["", "/contact", "/nous-contacter", "/mentions-legales", "/mentions_legales"]

        found_emails: Set[str] = set()
        found_phones: Set[str] = set()
        visited_urls: Set[str] = set()

        if self.use_playwright:
            self._scrape_with_playwright(base_url, paths, found_emails, found_phones, visited_urls)
        else:
            self._scrape_with_http(base_url, paths, found_emails, found_phones, visited_urls)

        # Si le https échoue complètement, tentative en http
        if not visited_urls:
            base_url_http = f"http://{clean_d}"
            self._scrape_with_http(base_url_http, [""], found_emails, found_phones, visited_urls)

        emails_list = sorted(list(found_emails))
        phones_list = sorted(list(found_phones))

        return {
            "emails": emails_list,
            "phones": phones_list,
            "website": base_url,
        }

    def _scrape_with_http(
        self,
        base_url: str,
        paths: List[str],
        found_emails: Set[str],
        found_phones: Set[str],
        visited_urls: Set[str],
    ) -> None:
        """Extraction via requêtes HTTP directes."""
        for path in paths:
            url = urllib.parse.urljoin(base_url, path)
            if url in visited_urls:
                continue
            try:
                resp = self.session.get(url, timeout=self.timeout, allow_redirects=True, verify=False)
                if resp.status_code == 200 and "text/html" in resp.headers.get("Content-Type", ""):
                    visited_urls.add(url)
                    self._extract_from_html(resp.text, found_emails, found_phones)
            except Exception as e:
                logger.debug("Scraping HTTP non concluant pour %s: %s", url, e)

    def _scrape_with_playwright(
        self,
        base_url: str,
        paths: List[str],
        found_emails: Set[str],
        found_phones: Set[str],
        visited_urls: Set[str],
    ) -> None:
        """Extraction via Playwright headless pour supporter les sites SPA / JavaScript."""
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                page.set_default_timeout(int(self.timeout * 1000))

                for path in paths:
                    url = urllib.parse.urljoin(base_url, path)
                    if url in visited_urls:
                        continue
                    try:
                        resp = page.goto(url, wait_until="domcontentloaded")
                        if resp and resp.status < 400:
                            visited_urls.add(url)
                            content = page.content()
                            self._extract_from_html(content, found_emails, found_phones)
                    except Exception as e:
                        logger.debug("Scraping Playwright impossible pour %s: %s", url, e)

                browser.close()
        except Exception as e:
            logger.warning("Playwright non disponible ou erreur, bascule vers HTTP : %s", e)
            self._scrape_with_http(base_url, paths, found_emails, found_phones, visited_urls)

    def _extract_from_html(self, html: str, emails_set: Set[str], phones_set: Set[str]) -> None:
        """Parse le HTML pour extraire emails (mailto + texte) et téléphones (tel + texte)."""
        if not html:
            return

        soup = BeautifulSoup(html, "html.parser")

        # 1. Liens mailto: et tel:
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.lower().startswith("mailto:"):
                raw_mail = href.split(":", 1)[1].split("?")[0].strip()
                if is_valid_email(raw_mail):
                    emails_set.add(raw_mail.lower())
            elif href.lower().startswith("tel:"):
                raw_tel = href.split(":", 1)[1].strip()
                cleaned_tel = clean_phone_number(raw_tel)
                if cleaned_tel:
                    phones_set.add(cleaned_tel)

        # 2. Texte brut de la page
        text = soup.get_text(separator=" ")

        # Extraction regex emails
        matches_emails = EMAIL_REGEX.findall(text)
        for m in matches_emails:
            if is_valid_email(m):
                emails_set.add(m.lower())

        # Extraction regex téléphones français
        matches_phones = PHONE_FR_REGEX.findall(text)
        for p in matches_phones:
            cleaned = clean_phone_number(p)
            if cleaned and len(re.sub(r"\D", "", cleaned)) == 10:
                phones_set.add(cleaned)

    def enrich_company(self, company_name: str, domain: Optional[str] = None) -> Dict[str, Any]:
        """
        Enrichit une entreprise à partir de son nom et éventuellement de son domaine.
        Retourne un dictionnaire {'company': dict, 'contacts': list}.
        """
        clean_comp_name = clean_text(company_name)
        if not clean_comp_name:
            return {"company": None, "contacts": []}

        # Détection automatique de domaine dans le nom de l'entreprise si non fourni
        clean_d = normalize_domain(domain)
        if not clean_d:
            for token in clean_comp_name.split():
                token_clean = token.strip().lower()
                if any(token_clean.endswith(ext) for ext in [".com", ".fr", ".io", ".tech", ".co", ".net", ".org"]):
                    clean_d = normalize_domain(token_clean)
                    break

        # 1. Appel API Gouv Recherche Entreprises
        api_data = self.query_recherche_entreprises(clean_comp_name)

        siren = ""
        legal_name = clean_comp_name
        address = ""
        employees = ""
        naf = ""
        status = "Inconnu"
        dirigeants_raw = []

        if api_data:
            siren = api_data.get("siren", "") or ""
            legal_name = api_data.get("nom_raison_sociale") or api_data.get("nom_complet") or clean_comp_name
            siege = api_data.get("siege") or {}
            address = siege.get("adresse") or ""

            # Effectifs
            tranche_eff = api_data.get("tranche_effectif_salarie") or siege.get("tranche_effectif_salarie")
            if tranche_eff and tranche_eff in TRANCHES_EFFECTIFS:
                employees = f"{TRANCHES_EFFECTIFS[tranche_eff]} (code {tranche_eff})"
            elif tranche_eff:
                employees = f"Code tranche {tranche_eff}"

            # Code NAF
            naf = api_data.get("activite_principale") or siege.get("activite_principale") or ""
            etat_admin = api_data.get("etat_administratif") or siege.get("etat_administratif")
            status = "Actif" if etat_admin == "A" else ("Fermé" if etat_admin == "F" else "Inconnu")
            dirigeants_raw = api_data.get("dirigeants") or []

        website = f"https://{clean_d}" if clean_d else ""

        # 2. Scraping web (si domaine connu)
        scraped_emails: List[str] = []
        scraped_phones: List[str] = []
        if clean_d:
            scrape_res = self.scrape_website(clean_d)
            scraped_emails = scrape_res.get("emails", [])
            scraped_phones = scrape_res.get("phones", [])
            if not website and scrape_res.get("website"):
                website = scrape_res["website"]

        # 3. Vérification DNS MX du domaine
        mx_valid = False
        if clean_d:
            mx_valid = self.verify_domain_mx(clean_d)

        now_iso = datetime.now(timezone.utc).isoformat()

        # Fiche entreprise conforme au schéma SQLite
        company_record = {
            "siren": siren,
            "name": clean_comp_name,
            "legal_name": legal_name,
            "address": address,
            "employees": employees,
            "naf": naf,
            "domain": clean_d,
            "emails": json.dumps(scraped_emails, ensure_ascii=False),
            "phones": json.dumps(scraped_phones, ensure_ascii=False),
            "website": website,
            "created_at": now_iso,
            "updated_at": now_iso,
        }

        # 4. Fiches Dirigeants / Contacts
        contacts_records: List[Dict[str, Any]] = []

        for idx, d in enumerate(dirigeants_raw):
            type_dir = d.get("type_dirigeant", "")
            role = d.get("qualite") or "Dirigeant"

            first_name = ""
            last_name = ""

            if type_dir == "personne physique" or d.get("nom") or d.get("prenoms"):
                raw_prenoms = clean_text(d.get("prenoms"))
                raw_nom = clean_text(d.get("nom"))
                if raw_prenoms:
                    first_name = raw_prenoms.split(",")[0].strip().split()[0].title()
                if raw_nom:
                    last_name = raw_nom.strip().title()
            elif d.get("denomination"):
                last_name = clean_text(d.get("denomination"))
                first_name = ""

            if not first_name and not last_name:
                continue

            # Identifiant unique de contact
            contact_slug = slugify_name(f"{first_name}_{last_name}")
            if not contact_slug:
                contact_slug = f"contact_{idx}"
            contact_id = f"cnt_{siren}_{contact_slug}" if siren else f"cnt_{slugify_name(clean_comp_name)}_{contact_slug}"

            # Détermination de l'email nominatif
            contact_email = ""
            if clean_d and first_name and last_name:
                email_patterns = self.generate_email_patterns(first_name, last_name, clean_d)
                if email_patterns:
                    contact_email = email_patterns[0]
            elif scraped_emails:
                contact_email = scraped_emails[0]

            contact_phone = scraped_phones[0] if scraped_phones else ""

            encoded_query = urllib.parse.quote_plus(f"{first_name} {last_name} {clean_comp_name}".strip())
            linkedin_url = f"https://www.linkedin.com/search/results/all/?keywords={encoded_query}"

            source = "recherche_entreprises_gouv"
            if mx_valid:
                source += "+dns_mx"

            contact_record = {
                "id": contact_id,
                "company_name": clean_comp_name,
                "siren": siren,
                "first_name": first_name,
                "last_name": last_name,
                "role": role,
                "email": contact_email,
                "phone": contact_phone,
                "linkedin_url": linkedin_url,
                "source": source,
                "created_at": now_iso,
            }
            contacts_records.append(contact_record)

        # Insertion / mise à jour SQLite incrémentale
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR REPLACE INTO companies (
                    siren, name, legal_name, address, employees, naf, domain, emails, phones, website, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                company_record["siren"],
                company_record["name"],
                company_record["legal_name"],
                company_record["address"],
                company_record["employees"],
                company_record["naf"],
                company_record["domain"],
                company_record["emails"],
                company_record["phones"],
                company_record["website"],
                company_record["created_at"],
                company_record["updated_at"],
            ))

            for ct in contacts_records:
                cursor.execute("""
                    INSERT OR REPLACE INTO contacts (
                        id, company_name, siren, first_name, last_name, role, email, phone, linkedin_url, source, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    ct["id"],
                    ct["company_name"],
                    ct["siren"],
                    ct["first_name"],
                    ct["last_name"],
                    ct["role"],
                    ct["email"],
                    ct["phone"],
                    ct["linkedin_url"],
                    ct["source"],
                    ct["created_at"],
                ))
            conn.commit()

        # Cache en mémoire
        company_key = siren if siren else f"name_{slugify_name(clean_comp_name)}"
        self.companies[company_key] = company_record
        self.contacts.extend(contacts_records)

        return {
            "company": company_record,
            "contacts": contacts_records,
        }

    def enrich_from_missions(self, missions_db_path: Optional[str] = None, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        Extrait la liste des entreprises uniques depuis une base de données de missions
        (par défaut freelanceflow.db) et les enrichit via l'API Gouv et le scraper.
        """
        missions_path = Path(missions_db_path) if missions_db_path else self.db_path
        if not missions_path.exists():
            logger.error("Base de missions introuvable : %s", missions_path)
            return []

        logger.info("Extraction des entreprises depuis %s ...", missions_path)
        unique_companies: List[str] = []

        with sqlite3.connect(missions_path) as conn:
            cursor = conn.cursor()
            query = "SELECT DISTINCT company FROM missions WHERE company IS NOT NULL AND TRIM(company) != ''"
            if limit and limit > 0:
                query += f" LIMIT {int(limit)}"
            rows = cursor.execute(query).fetchall()
            unique_companies = [r[0].strip() for r in rows if r[0] and r[0].strip()]

        logger.info("%d entreprises uniques trouvées dans la base de missions.", len(unique_companies))
        results: List[Dict[str, Any]] = []

        for comp in unique_companies:
            res = self.enrich_company(comp)
            results.append(res)

        return results

    def save_and_export(
        self,
        output_dir: Optional[str] = None,
        export_files: bool = False,
    ) -> Dict[str, str]:
        """
        Sauvegarde dans la base SQLite freelanceflow.db.
        L'export JSON/CSV est optionnel (désactivé par défaut) pour maintenir un dossier data propre.
        """
        target_dir = Path(output_dir) if output_dir else self.output_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        db_file = target_dir / self.db_name

        # Initialisation si export vers un autre dossier
        self._init_db(db_file)

        companies_list = list(self.companies.values())
        contacts_list = self.contacts

        # 1. Sauvegarde SQLite
        with sqlite3.connect(db_file) as conn:
            cursor = conn.cursor()
            for c in companies_list:
                cursor.execute("""
                    INSERT OR REPLACE INTO companies (
                        siren, name, legal_name, address, employees, naf, domain, emails, phones, website, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    c.get("siren"),
                    c.get("name"),
                    c.get("legal_name"),
                    c.get("address"),
                    c.get("employees"),
                    c.get("naf"),
                    c.get("domain"),
                    c.get("emails"),
                    c.get("phones"),
                    c.get("website"),
                    c.get("created_at"),
                    c.get("updated_at"),
                ))

            for ct in contacts_list:
                cursor.execute("""
                    INSERT OR REPLACE INTO contacts (
                        id, company_name, siren, first_name, last_name, role, email, phone, linkedin_url, source, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    ct.get("id"),
                    ct.get("company_name"),
                    ct.get("siren"),
                    ct.get("first_name"),
                    ct.get("last_name"),
                    ct.get("role"),
                    ct.get("email"),
                    ct.get("phone"),
                    ct.get("linkedin_url"),
                    ct.get("source"),
                    ct.get("created_at"),
                ))
            conn.commit()

        comp_json_path = target_dir / "companies.json"
        cont_json_path = target_dir / "contacts.json"
        all_json_path = target_dir / "enriched_companies.json"
        comp_csv_path = target_dir / "companies.csv"
        cont_csv_path = target_dir / "contacts.csv"

        if export_files:
            # 2. Sauvegarde JSON
            with open(comp_json_path, "w", encoding="utf-8") as f:
                json.dump(companies_list, f, ensure_ascii=False, indent=2)

            with open(cont_json_path, "w", encoding="utf-8") as f:
                json.dump(contacts_list, f, ensure_ascii=False, indent=2)

            # Vue agrégée
            enriched_view = []
            for c in companies_list:
                c_siren = c.get("siren")
                c_copy = dict(c)
                c_copy["contacts"] = [ct for ct in contacts_list if ct.get("siren") == c_siren]
                enriched_view.append(c_copy)

            with open(all_json_path, "w", encoding="utf-8") as f:
                json.dump(enriched_view, f, ensure_ascii=False, indent=2)

            # 3. Sauvegarde CSV
            company_fields = [
                "siren", "name", "legal_name", "address", "employees",
                "naf", "domain", "emails", "phones", "website", "created_at", "updated_at"
            ]
            with open(comp_csv_path, "w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=company_fields, extrasaction="ignore")
                writer.writeheader()
                for c in companies_list:
                    writer.writerow(c)

            contact_fields = [
                "id", "company_name", "siren", "first_name", "last_name",
                "role", "email", "phone", "linkedin_url", "source", "created_at"
            ]
            with open(cont_csv_path, "w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=contact_fields, extrasaction="ignore")
                writer.writeheader()
                for ct in contacts_list:
                    writer.writerow(ct)

        logger.info(
            "Export terminé : %d entreprises, %d contacts dans %s.",
            len(companies_list),
            len(contacts_list),
            db_file,
        )

        return {
            "db": str(db_file),
            "companies_json": str(comp_json_path),
            "contacts_json": str(cont_json_path),
            "enriched_json": str(all_json_path),
            "companies_csv": str(comp_csv_path),
            "contacts_csv": str(cont_csv_path),
        }
