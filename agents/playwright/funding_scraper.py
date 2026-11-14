"""
Playwright Agent: French Tech Funding & Scale-ups Scraper (0€ LLM).
Inspecte et scrape les flux publics de levées de fonds tech récentes en France
(Maddyness MaddyMoney, FrenchWeb, flux RSS / pages d'actualités de financement),
extrait les métadonnées clés (startup, montant EUR, tour, investisseurs, fondateurs, secteur, date, description)
et persiste de façon unifiée dans SQLite (tables fundings, companies, contacts), JSON et CSV.
"""

import asyncio
import csv
import datetime
import html
import json
import logging
import math
import os
import re
import sqlite3
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from bs4 import BeautifulSoup

from core.config import DATA_DIR
from core.notifier import send_whatsapp

logger = logging.getLogger("funding_scraper")
if not logger.handlers:
    handler = logging.StreamHandler()
    formatter = logging.Formatter("[%(asctime)s][%(levelname)s][FundingScraper] %(message)s")
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

# Sources publiques
MADDYNESS_HUB_URL = "https://www.maddyness.com/levees-de-fonds/"
MADDYNESS_BASE_URL = "https://www.maddyness.com"
MADDYNESS_RSS_FEED = "https://www.maddyness.com/tag/levee-de-fonds/feed/"
FRENCHWEB_RSS_FEED = "https://www.frenchweb.fr/feed"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Dictionnaire de classification sectorielle
SECTOR_KEYWORDS = {
    "AI": [
        "ia", "ai", "intelligence artificielle", "machine learning",
        "llm", "deep learning", "modèle", "agent ia", "genai", "computer vision"
    ],
    "Fintech": [
        "fintech", "finance", "banque", "paiement", "crypto",
        "blockchain", "assurance", "insurtech", "facturation", "comptabilité", "neobanque"
    ],
    "Healthtech": [
        "healthtech", "medtech", "santé", "biotech", "médical",
        "hôpital", "clinique", "pharma", "soignants", "thérapie", "diagnostic"
    ],
    "Greentech": [
        "greentech", "cleantech", "climat", "écologie", "environnement",
        "carbone", "solaire", "énergie", "inondation", "recyclage", "décarbonation", "agritech"
    ],
    "Cloud/DevOps": [
        "cloud", "devops", "cybersécurité", "cyber", "infra",
        "infrastructure", "kubernetes", "sécurité", "observabilité", "datacenter"
    ],
    "Deeptech": [
        "deeptech", "robotique", "robot", "radar", "semi-conducteur",
        "puce", "quantique", "drone", "spatial", "aérospatial", "défense"
    ],
    "SaaS": [
        "saas", "b2b", "logiciel", "plateforme", "workflow",
        "crm", "erp", "productivité", "nocode", "lowcode"
    ],
    "Martech": [
        "martech", "adtech", "marketing", "publicité", "e-commerce",
        "retailtech", "acquisition", "influence"
    ],
    "Foodtech": [
        "foodtech", "alimentation", "restauration", "food", "agri"
    ],
    "HRtech": [
        "hrtech", "rh", "recrutement", "talents", "freelance", "paie", "formation"
    ],
}

ROUND_TYPE_PATTERNS = [
    (r"\b(?:pré-amorçage|pre-amorçage|pre-seed|pré-seed|preseed)\b", "Pre-seed"),
    (r"\b(?:amorçage|amorcage|seed)\b", "Seed"),
    (r"\b(?:série\s*a|serie\s*a|series\s*a)\b", "Série A"),
    (r"\b(?:série\s*b|serie\s*b|series\s*b)\b", "Série B"),
    (r"\b(?:série\s*c|serie\s*c|series\s*c)\b", "Série C"),
    (r"\b(?:série\s*d\+?|serie\s*d\+?|growth|croissance)\b", "Série D+ / Growth"),
    (r"\b(?:bridge|relais)\b", "Bridge"),
    (r"\b(?:dette|non-dilutif|subvention|prêt)\b", "Dette / Non-dilutif"),
    (r"\b(?:augmentation de capital|tour de table)\b", "Augmentation de capital"),
]


def parse_amount_to_eur(amount_str: Optional[str]) -> Tuple[str, Optional[int]]:
    """
    Parse un montant textuel de levée de fonds et retourne un tuple :
    (amount_raw_normalized, amount_eur_int).

    Exemples :
    - '7.1 M€' -> ('7.1 M€', 7_100_000)
    - '7,1 millions d’euros' -> ('7.1 M€', 7_100_000)
    - '22 millions d euros' -> ('22 M€', 22_000_000)
    - '600.0k€' ou '600 k€' -> ('600 k€', 600_000)
    - '1.2 Md€' -> ('1.2 Md€', 1_200_000_000)
    - '500 000 €' -> ('500 k€', 500_000)
    - 'Non communiqué' -> ('Non communiqué', None)
    """
    if not amount_str:
        return ("Non communiqué", None)

    cleaned = str(amount_str).replace("\xa0", " ").strip()
    if not cleaned or cleaned.lower() in ("nc", "non communiqué", "non precise", "n/a", "none"):
        return ("Non communiqué", None)

    # 1. Milliards / Billions
    m_bill = re.search(
        r"(\d+(?:[.,]\d+)?)\s*(?:mds?|milliards?|billions?|b)\s*(?:d[\'’]euros?|€|euros?)?",
        cleaned,
        re.IGNORECASE,
    )
    if m_bill:
        val = float(m_bill.group(1).replace(",", "."))
        eur = int(val * 1_000_000_000)
        return (f"{val:g} Md€", eur)

    # 2. Millions / M€
    m_mil = re.search(
        r"(\d+(?:[.,]\d+)?)\s*(?:m€|millions?|m\b)\s*(?:d[\'’]euros?|€|euros?)?",
        cleaned,
        re.IGNORECASE,
    )
    if m_mil:
        val = float(m_mil.group(1).replace(",", "."))
        eur = int(val * 1_000_000)
        return (f"{val:g} M€", eur)

    # 3. Milliers (k€ / k / mille)
    m_k = re.search(
        r"(\d+(?:[.,]\d+)?)\s*(?:k€|k|mille)\s*(?:d[\'’]euros?|€|euros?)?",
        cleaned,
        re.IGNORECASE,
    )
    if m_k:
        val = float(m_k.group(1).replace(",", "."))
        eur = int(val * 1_000)
        return (f"{val:g} k€", eur)

    # 4. Montants bruts numériques avec symbole € ou mot euros (ex: 600 000 €, 7 100 000 euros)
    m_eur = re.search(r"(\d[\d\s.,]{3,})\s*(?:€|euros?)", cleaned, re.IGNORECASE)
    if m_eur:
        num_str = re.sub(r"[\s.,]", "", m_eur.group(1))
        if num_str.isdigit():
            eur = int(num_str)
            if eur >= 1_000_000_000:
                return (f"{eur / 1_000_000_000:g} Md€", eur)
            elif eur >= 1_000_000:
                return (f"{eur / 1_000_000:g} M€", eur)
            elif eur >= 1_000:
                return (f"{eur / 1_000:g} k€", eur)
            return (f"{eur} €", eur)

    # 5. Tentative de détection d'un simple chiffre suivi de € (ex: '5€' ou '12 €')
    m_simple = re.search(r"(\d+(?:[.,]\d+)?)\s*€", cleaned)
    if m_simple:
        val = float(m_simple.group(1).replace(",", "."))
        return (f"{val:g} €", int(val))

    return (cleaned, None)


def detect_round_type(text: Optional[str], amount_eur: Optional[int] = None) -> str:
    """
    Détecte le type de tour de table (Seed, Série A, Série B, etc.) à partir du texte
    ou fournit une déduction heuristique selon le montant levé.
    """
    if text:
        text_lower = text.lower()
        for pat, round_label in ROUND_TYPE_PATTERNS:
            if re.search(pat, text_lower):
                return round_label

    # Heuristique basée sur le montant en euros si non explicite
    if amount_eur:
        if amount_eur < 1_500_000:
            return "Seed / Amorçage"
        elif amount_eur < 7_000_000:
            return "Série A"
        elif amount_eur < 20_000_000:
            return "Série B"
        elif amount_eur < 60_000_000:
            return "Série C"
        else:
            return "Growth / Série D+"

    return "Non précisé"


def detect_sector(sector_tag: Optional[str] = None, text_context: Optional[str] = None) -> str:
    """
    Détermine le secteur standardisé (AI, Fintech, Healthtech, Cloud/DevOps, SaaS, etc.)
    à partir d'un tag hashtag ou du texte environnant.
    """
    combined = f"{sector_tag or ''} {text_context or ''}".lower()

    # Priorité aux hashtags explicites
    if sector_tag:
        clean_tag = sector_tag.replace("#", "").strip().lower()
        if clean_tag in ("ia", "ai", "intelligence-artificielle"):
            return "AI"
        if clean_tag in ("deeptech", "robotique"):
            return "Deeptech"
        if clean_tag in ("greentech", "cleantech", "climat", "energie"):
            return "Greentech"
        if clean_tag in ("medtech", "healthtech", "sante", "biotech"):
            return "Healthtech"
        if clean_tag in ("fintech", "insurtech", "finance"):
            return "Fintech"
        if clean_tag in ("cloud", "devops", "cyber", "securite"):
            return "Cloud/DevOps"
        if clean_tag in ("saas", "software"):
            return "SaaS"
        if clean_tag in ("martech", "adtech", "retailtech"):
            return "Martech"
        if clean_tag in ("foodtech", "agritech"):
            return "Foodtech"
        if clean_tag in ("hrtech", "recrutement"):
            return "HRtech"

    # Recherche par mots-clés dans le texte contextuel
    for sector_name, kws in SECTOR_KEYWORDS.items():
        for kw in kws:
            # Support singulier et pluriel
            if re.search(rf"\b{re.escape(kw)}s?\b", combined):
                return sector_name

    if sector_tag and sector_tag.strip():
        tag = sector_tag.replace("#", "").strip()
        return tag.capitalize()

    return "Tech / Général"


def extract_founders_and_execs(text: Optional[str]) -> List[Tuple[str, str]]:
    """
    Extrait les noms et fonctions des fondateurs / dirigeants mentionnés dans l'article.
    Retourne une liste de tuples : [(nom_complet, fonction), ...].
    """
    if not text:
        return []

    results: List[Tuple[str, str]] = []
    seen_names: Set[str] = set()

    # 1. Format français : 'fondée en 2021 par Arthur Dupont et Claire Martin'
    name_token = r"[A-ZÀ-ÿ][a-zà-ÿ]+"
    single_name = rf"{name_token}\s+{name_token}(?:\s+{name_token})?"
    names_group = rf"({single_name}(?:\s*(?:,|et)\s*{single_name})*)"
    pat1 = rf"(?i:(?:fond(?:é|ée|ateurs?|atrice|atrices?)|co-?fond(?:é|ée|ateurs?|atrice|atrices?))\s+(?:en\s+\d{{4}}\s+)?(?:par|de)\s+){names_group}"

    for m in re.finditer(pat1, text):
        chunk = m.group(1)
        sub_names = re.split(r"\s+et\s+|,\s*", chunk)
        for sn in sub_names:
            name = sn.strip()
            parts = name.split()
            if 2 <= len(parts) <= 3 and name.lower() not in seen_names:
                seen_names.add(name.lower())
                results.append((name, "Fondateur / Co-fondateur"))

    # 2. Format avec rôle après virgule : 'Julien Leclercq, CEO et cofondateur'
    pat2 = rf"({single_name}),?\s*(?:fondat(?:eur|rice)|co-?fondat(?:eur|rice)|CEO|directeur général|présidente?|PDG)"
    for m in re.finditer(pat2, text):
        name = m.group(1).strip()
        parts = name.split()
        if 2 <= len(parts) <= 3 and name.lower() not in seen_names:
            seen_names.add(name.lower())
            results.append((name, "CEO / Fondateur"))

    # 3. Format majuscules (ex: FrenchWeb: 'MAXIME CHAMPOUX, CEO, et BASTIEN BLANC, CTO')
    pat_caps = r"\b([A-ZÀ-ÿ]{2,}(?:\s+[A-ZÀ-ÿ]{2,}){1,2}),?\s*(CEO|CTO|COO|CFO|fondat|directeur)"
    for m in re.finditer(pat_caps, text):
        raw_name = m.group(1).strip().title()
        role = m.group(2).upper()
        parts = raw_name.split()
        if 2 <= len(parts) <= 3 and raw_name.lower() not in seen_names:
            seen_names.add(raw_name.lower())
            results.append((raw_name, role))

    # 4. Format 'CEO Julien Leclercq'
    pat3 = rf"(?i:(?:CEO|directeur général|présidente?|PDG)\s+(?:et\s+co-?fondat(?:eur|rice)\s+)?(?:de\s+[A-ZÀ-ÿ]\w+\s*,?\s*)?)({single_name})"
    for m in re.finditer(pat3, text):
        name = m.group(1).strip()
        parts = name.split()
        if 2 <= len(parts) <= 3 and name.lower() not in seen_names:
            seen_names.add(name.lower())
            results.append((name, "CEO / Dirigeant"))

    # Nettoyage des faux positifs fréquents
    forbidden_tokens = {
        "france", "paris", "europe", "station f", "french tech", "deep tech",
        "bpifrance", "starquest", "omnes", "daphni", "accel", "kima"
    }
    filtered_results = []
    for n, r in results:
        if not any(fb in n.lower() for fb in forbidden_tokens):
            filtered_results.append((n, r))

    return filtered_results


def extract_investors(investors_raw: Union[str, list, None]) -> str:
    """Normalise et nettoie la liste des fonds d'investissement / business angels."""
    if not investors_raw:
        return ""
    if isinstance(investors_raw, list):
        cleaned = [str(x).strip().rstrip(",") for x in investors_raw if str(x).strip()]
        return ", ".join(cleaned)
    raw = str(investors_raw).strip()
    parts = [p.strip().rstrip(",") for p in re.split(r"[,;]+", raw) if p.strip()]
    return ", ".join(parts)


class FundingScraper:
    """
    Scrappeur et observatoire des levées de fonds tech françaises.
    Collecte les deals depuis Maddyness (MaddyMoney) et flux partenaires,
    structure les données, met à jour l'annuaire d'entreprises & contacts
    et persiste dans SQLite (data/fundings.db), JSON et CSV.
    """

    def __init__(
        self,
        data_dir: Optional[Union[Path, str]] = None,
        headless: bool = True,
        use_playwright: bool = False,
        timeout: int = 15,
    ):
        self.data_dir = Path(data_dir) if data_dir else DATA_DIR
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.headless = headless
        self.use_playwright = use_playwright
        self.timeout = timeout

        self.db_path = self.data_dir / "freelanceflow.db"
        self.json_path = self.data_dir / "fundings.json"
        self.csv_path = self.data_dir / "fundings.csv"

        self.deals: List[Dict[str, Any]] = []
        self._init_db()

    def _init_db(self) -> None:
        """Initialise le schéma SQLite avec tables fundings, companies et contacts."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()

            # Table fundings (deals de financement)
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS fundings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    company_name TEXT NOT NULL,
                    amount_raw TEXT,
                    amount_eur INTEGER,
                    round_type TEXT,
                    investors TEXT,
                    founders TEXT,
                    sector TEXT,
                    date TEXT,
                    article_url TEXT UNIQUE,
                    description TEXT,
                    created_at TEXT
                )
                """
            )

            # Table companies (annuaire de prospection tech)
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS companies (
                    siren TEXT PRIMARY KEY,
                    name TEXT UNIQUE NOT NULL,
                    legal_name TEXT,
                    address TEXT,
                    employees TEXT,
                    naf TEXT,
                    domain TEXT,
                    emails TEXT,
                    phones TEXT,
                    website TEXT,
                    total_funding_eur INTEGER DEFAULT 0,
                    latest_round TEXT,
                    latest_round_date TEXT,
                    sector TEXT,
                    description TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """
            )

            # Table contacts (fondateurs / CEOs / décideurs identifiés)
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS contacts (
                    id TEXT PRIMARY KEY,
                    company_name TEXT,
                    siren TEXT,
                    first_name TEXT,
                    last_name TEXT,
                    name TEXT,
                    role TEXT,
                    email TEXT,
                    phone TEXT,
                    linkedin_url TEXT,
                    source TEXT,
                    source_url TEXT,
                    post_count INTEGER DEFAULT 0,
                    last_post_id TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """
            )

            # Index d'accélération
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_fundings_company ON fundings(company_name)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_fundings_date ON fundings(date)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_companies_name ON companies(name)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_contacts_company ON contacts(company_name)"
            )
            conn.commit()

    def _fetch_url(self, url: str) -> str:
        """Télécharge le contenu HTML/XML d'une URL de façon déterministe."""
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw_bytes = resp.read()
                return raw_bytes.decode("utf-8", errors="replace")
        except Exception as e:
            logger.warning(f"Erreur téléchargement HTTP pour {url}: {e}")
            return ""

    def parse_maddyness_hub_page(
        self, html_content: str, base_url: str = MADDYNESS_BASE_URL
    ) -> List[str]:
        """Extrait les URLs des articles de levées de fonds depuis la page hub Maddyness."""
        if not html_content:
            return []

        soup = BeautifulSoup(html_content, "html.parser")
        article_links: List[str] = []

        for a in soup.find_all("a", href=True):
            href = a["href"]
            abs_url = urllib.parse.urljoin(base_url, href)
            # Reconnaissance des articles de levées / MaddyMoney
            if re.search(r"/\d{4}/\d{2}/\d{2}/.*(?:leve|maddymoney|portee-par|financement)", abs_url, re.IGNORECASE):
                # Nettoie d'éventuels paramètres d'URL ou ancres
                clean_url = abs_url.split("?")[0].split("#")[0]
                if clean_url not in article_links and not clean_url.endswith("/category/"):
                    article_links.append(clean_url)

        return article_links

    def parse_maddyness_article(self, html_content: str, article_url: str) -> List[Dict[str, Any]]:
        """
        Extrait tous les deals d'un article Maddyness.
        Gère les synthèses hebdomadaires avec blocs financements__item
        ainsi que les articles dédiés à une levée unique.
        """
        if not html_content:
            return []

        soup = BeautifulSoup(html_content, "html.parser")
        deals: List[Dict[str, Any]] = []

        # Extraction de la date de publication
        date_iso = ""
        m_date = re.search(r"/(\d{4})/(\d{2})/(\d{2})/", article_url)
        if m_date:
            date_iso = f"{m_date.group(1)}-{m_date.group(2)}-{m_date.group(3)}"
        else:
            time_el = soup.find("time")
            if time_el and time_el.get("datetime"):
                date_iso = str(time_el.get("datetime"))[:10]
            else:
                meta_time = soup.find("meta", property="article:published_time")
                if meta_time and meta_time.get("content"):
                    date_iso = str(meta_time.get("content"))[:10]
        if not date_iso:
            date_iso = datetime.date.today().isoformat()

        # Récupération de tous les paragraphes du corps d'article pour le contexte
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all(["p", "li"]) if p.get_text(strip=True)]
        full_article_text = "\n".join(paragraphs)

        # 1. Cas article récapitulatif avec blocs financements__item
        items = soup.find_all("div", class_="financements__item")
        if items:
            for item in items:
                name_el = item.find(class_="financements__name")
                amt_el = item.find(class_="financements__amount")
                tag_el = item.find(class_="financements__hashtag")
                text_el = item.find(class_="financements__text")

                company_name = name_el.get_text(strip=True) if name_el else ""
                if not company_name:
                    continue

                amt_raw = amt_el.get_text(strip=True) if amt_el else ""
                amount_raw, amount_eur = parse_amount_to_eur(amt_raw)

                raw_tag = tag_el.get_text(strip=True) if tag_el else ""

                # Investisseurs
                investor_links = [a.get_text(strip=True).rstrip(",") for a in text_el.find_all("a")] if text_el else []
                if investor_links:
                    investors_str = ", ".join(investor_links)
                else:
                    investors_str = text_el.get_text(" ", strip=True) if text_el else ""
                investors_str = extract_investors(investors_str)

                # Recherche du paragraphe ou phrase spécifique à la startup
                description = ""
                startup_context = ""
                for p in paragraphs:
                    if company_name.lower() in p.lower():
                        startup_context = p
                        # Si le paragraphe contient plusieurs phrases, extraire celle de la startup
                        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", p) if company_name.lower() in s.lower()]
                        description = " ".join(sentences) if sentences else p
                        break

                if not description:
                    description = f"Levée de fonds de {company_name} ({amount_raw}) dans le secteur {raw_tag}."

                sector = detect_sector(raw_tag, f"{company_name} {description}")
                round_type = detect_round_type(f"{description} {full_article_text[:500]}", amount_eur)

                # Fondateurs
                founder_tuples = extract_founders_and_execs(startup_context or full_article_text)
                founders_str = ", ".join([f"{n} ({r})" for n, r in founder_tuples]) if founder_tuples else ""

                # URL unique par deal pour la contrainte UNIQUE
                deal_url = f"{article_url}#{urllib.parse.quote(company_name.lower())}"

                deals.append(
                    {
                        "company_name": company_name,
                        "amount_raw": amount_raw,
                        "amount_eur": amount_eur,
                        "round_type": round_type,
                        "investors": investors_str,
                        "founders": founders_str,
                        "sector": sector,
                        "date": date_iso,
                        "article_url": deal_url,
                        "description": description,
                        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                    }
                )

            return deals

        # 2. Cas article unitaire (ex: 'Pigment lève 145 millions d'euros')
        title_el = soup.find(["h1", "title"])
        title = title_el.get_text(strip=True) if title_el else ""
        if title:
            m_deal = re.search(
                r"^([A-Za-z0-9À-ÿ\s\.\-_]+?)\s+(?:lève|mobilise|boucle|sécurise|obtient|annonce une levée de|réunit)\s+([0-9]+(?:[.,][0-9]+)?\s*(?:millions?|m€|k€|milliards?|mds?|d[\'’]euros|euros|€)[^\n:]*)",
                title,
                re.IGNORECASE,
            )
            if m_deal:
                company_name = m_deal.group(1).strip()
                amt_chunk = m_deal.group(2).strip()
                amount_raw, amount_eur = parse_amount_to_eur(amt_chunk)

                # Investisseurs dans le titre ou les premiers paragraphes
                investors_str = ""
                m_inv = re.search(
                    r"(?:auprès\s+(?:d[\'’]|de\s+)|mené[e]?\s+par\s+|avec\s+)([A-Za-z0-9À-ÿ\s,]+?)(?:\s+pour|\s+afin|$)",
                    title,
                    re.IGNORECASE,
                )
                if m_inv:
                    investors_str = extract_investors(m_inv.group(1))

                description = paragraphs[0] if paragraphs else title
                sector = detect_sector("", f"{title} {description}")
                round_type = detect_round_type(f"{title} {description}", amount_eur)
                founder_tuples = extract_founders_and_execs(full_article_text)
                founders_str = ", ".join([f"{n} ({r})" for n, r in founder_tuples]) if founder_tuples else ""

                deals.append(
                    {
                        "company_name": company_name,
                        "amount_raw": amount_raw,
                        "amount_eur": amount_eur,
                        "round_type": round_type,
                        "investors": investors_str,
                        "founders": founders_str,
                        "sector": sector,
                        "date": date_iso,
                        "article_url": article_url,
                        "description": description,
                        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                    }
                )

        return deals

    def parse_frenchweb_feed(self, xml_content: str) -> List[Dict[str, Any]]:
        """Extrait les levées de fonds depuis le flux RSS FrenchWeb."""
        if not xml_content:
            return []

        # Nettoyage si Cloudflare ou scripts injectés après </rss>
        if "</rss>" in xml_content:
            xml_content = xml_content[: xml_content.rfind("</rss>") + 6]

        deals: List[Dict[str, Any]] = []
        try:
            root = ET.fromstring(xml_content)
        except Exception as e:
            logger.warning(f"Erreur parsing XML FrenchWeb : {e}")
            return []

        items = root.findall(".//item")
        for item in items:
            title = item.find("title").text if item.find("title") is not None else ""
            link = item.find("link").text if item.find("link") is not None else ""
            pub_date_raw = item.find("pubDate").text if item.find("pubDate") is not None else ""
            desc = item.find("description").text if item.find("description") is not None else ""

            # Filtrer sur les titres de levées de fonds
            if not any(k in title.lower() for k in ["lève", "leve", "mobilise", "tour de table", "m€", "millions d’euros", "millions d'euros"]):
                continue

            # Parsing de la date
            date_iso = datetime.date.today().isoformat()
            if pub_date_raw:
                try:
                    dt = datetime.datetime.strptime(pub_date_raw[:16], "%a, %d %b %Y")
                    date_iso = dt.date().isoformat()
                except Exception:
                    pass

            # Analyse du titre
            # Ex: 'SE3 lève 25,5 millions d’euros auprès d’ACCEL pour développer...'
            m_title = re.search(
                r"^([A-Za-z0-9À-ÿ\s\.\-_]+?)\s+(?:lève|mobilise|boucle|sécurise|obtient|annonce une levée de|réunit)\s+([0-9]+(?:[.,][0-9]+)?\s*(?:millions?|m€|k€|milliards?|mds?|d[\'’]euros|euros|€)[^\n:]*)",
                title,
                re.IGNORECASE,
            )
            company_name = ""
            amt_str = ""
            if m_title:
                company_name = m_title.group(1).strip()
                amt_str = m_title.group(2).strip()
            else:
                # Fallback : premier mot en majuscule
                words = title.split()
                if words:
                    company_name = words[0].strip()
                amt_str = title

            amount_raw, amount_eur = parse_amount_to_eur(amt_str)
            description = desc or title
            sector = detect_sector("", f"{title} {description}")
            round_type = detect_round_type(f"{title} {description}", amount_eur)

            # Investisseurs
            investors_str = ""
            m_inv = re.search(
                r"(?:auprès\s+(?:d[\'’]|de\s+)|mené[e]?\s+par\s+|avec\s+)([A-Za-z0-9À-ÿ\s,]+?)(?:\s+pour|\s+afin|$)",
                title,
                re.IGNORECASE,
            )
            if m_inv:
                investors_str = extract_investors(m_inv.group(1))

            founder_tuples = extract_founders_and_execs(description)
            founders_str = ", ".join([f"{n} ({r})" for n, r in founder_tuples]) if founder_tuples else ""

            deals.append(
                {
                    "company_name": company_name,
                    "amount_raw": amount_raw,
                    "amount_eur": amount_eur,
                    "round_type": round_type,
                    "investors": investors_str,
                    "founders": founders_str,
                    "sector": sector,
                    "date": date_iso,
                    "article_url": link or f"https://www.frenchweb.fr/#{urllib.parse.quote(company_name.lower())}",
                    "description": description,
                    "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                }
            )

        return deals

    def scrape_fundings(self, max_pages: int = 3) -> List[Dict[str, Any]]:
        """
        Scrape les levées de fonds françaises sur Maddyness et FrenchWeb.
        Parcourt jusqu'à max_pages de la page hub Maddyness, extrait les articles,
        et agrège avec les deals FrenchWeb récents.
        """
        logger.info(f"Démarrage du scraping des levées tech (max_pages={max_pages})...")
        collected_deals: List[Dict[str, Any]] = []
        visited_urls: Set[str] = set()

        # 1. Parcours des pages hub Maddyness
        for page_num in range(1, max_pages + 1):
            if page_num == 1:
                hub_url = MADDYNESS_HUB_URL
            else:
                hub_url = f"{MADDYNESS_HUB_URL}page/{page_num}/"

            logger.info(f"Exploration du hub Maddyness page {page_num} : {hub_url}")
            hub_html = self._fetch_url(hub_url)
            if not hub_html:
                logger.warning(f"Impossible de récupérer le hub Maddyness page {page_num}")
                continue

            article_links = self.parse_maddyness_hub_page(hub_html)
            logger.info(f"Page {page_num}: {len(article_links)} articles identifiés")

            for art_url in article_links:
                if art_url in visited_urls:
                    continue
                visited_urls.add(art_url)

                art_html = self._fetch_url(art_url)
                if not art_html:
                    continue

                article_deals = self.parse_maddyness_article(art_html, art_url)
                logger.info(f"Article '{art_url}': {len(article_deals)} deals extraits")
                collected_deals.extend(article_deals)

        # 2. Complément avec flux RSS FrenchWeb
        logger.info(f"Lecture du flux RSS FrenchWeb : {FRENCHWEB_RSS_FEED}")
        fw_xml = self._fetch_url(FRENCHWEB_RSS_FEED)
        if fw_xml:
            fw_deals = self.parse_frenchweb_feed(fw_xml)
            logger.info(f"FrenchWeb RSS : {len(fw_deals)} deals extraits")
            collected_deals.extend(fw_deals)

        # 3. Déduplication par nom d'entreprise et URL
        dedup_map: Dict[str, Dict[str, Any]] = {}
        for deal in collected_deals:
            key = f"{deal['company_name'].lower().strip()}_{deal['date'][:7]}"
            if key not in dedup_map:
                dedup_map[key] = deal
            else:
                # Merge des champs si l'un a plus d'informations
                existing = dedup_map[key]
                if not existing.get("investors") and deal.get("investors"):
                    existing["investors"] = deal["investors"]
                if not existing.get("founders") and deal.get("founders"):
                    existing["founders"] = deal["founders"]
                if len(deal.get("description", "")) > len(existing.get("description", "")):
                    existing["description"] = deal["description"]

        final_deals = list(dedup_map.values())
        logger.info(f"Total deals scrapés dédupliqués : {len(final_deals)}")
        self.deals = final_deals
        return final_deals

    async def scrape_fundings_async(self, max_pages: int = 3) -> List[Dict[str, Any]]:
        """Version asynchrone avec support optionnel de Playwright."""
        if not self.use_playwright:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, self.scrape_fundings, max_pages)

        # Si Playwright est explicitement activé
        from playwright.async_api import async_playwright

        collected_deals: List[Dict[str, Any]] = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=self.headless)
            page = await browser.new_page()

            for page_num in range(1, max_pages + 1):
                url = MADDYNESS_HUB_URL if page_num == 1 else f"{MADDYNESS_HUB_URL}page/{page_num}/"
                try:
                    await page.goto(url, timeout=self.timeout * 1000, wait_until="domcontentloaded")
                    content = await page.content()
                    links = self.parse_maddyness_hub_page(content)
                    for lk in links[:5]:  # limite pour rapidité en mode Playwright
                        await page.goto(lk, timeout=self.timeout * 1000, wait_until="domcontentloaded")
                        art_content = await page.content()
                        deals = self.parse_maddyness_article(art_content, lk)
                        collected_deals.extend(deals)
                except Exception as e:
                    logger.warning(f"Erreur Playwright sur {url}: {e}")

            await browser.close()

        self.deals = collected_deals
        return collected_deals

    def save_and_export(
        self,
        deals: Optional[List[Dict[str, Any]]] = None,
        export_files: bool = False,
    ) -> Dict[str, Any]:
        """
        Persiste les levées de fonds dans SQLite (et optionnellement JSON et CSV si export_files=True).
        Alimente également l'annuaire d'entreprises (`companies`) et de contacts (`contacts`).
        """
        target_deals = deals if deals is not None else self.deals
        if not target_deals:
            logger.info("Aucun deal à sauvegarder.")
            return {"fundings_saved": 0, "companies_saved": 0, "contacts_saved": 0}

        saved_count = 0
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")

        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()

            for d in target_deals:
                company_name = (d.get("company_name") or "").strip()
                if not company_name:
                    continue

                amount_raw = d.get("amount_raw", "")
                amount_eur = d.get("amount_eur")
                round_type = d.get("round_type", "")
                investors = d.get("investors", "")
                founders = d.get("founders", "")
                sector = d.get("sector", "")
                deal_date = d.get("date", "")
                article_url = d.get("article_url", "")
                description = d.get("description", "")
                created_at = d.get("created_at") or now_iso

                # 1. Insertion dans la table fundings
                cursor.execute(
                    """
                    INSERT INTO fundings (
                        company_name, amount_raw, amount_eur, round_type,
                        investors, founders, sector, date, article_url, description, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(article_url) DO UPDATE SET
                        amount_raw=excluded.amount_raw,
                        amount_eur=excluded.amount_eur,
                        round_type=excluded.round_type,
                        investors=excluded.investors,
                        founders=excluded.founders,
                        sector=excluded.sector,
                        date=excluded.date,
                        description=excluded.description
                    """,
                    (
                        company_name,
                        amount_raw,
                        amount_eur,
                        round_type,
                        investors,
                        founders,
                        sector,
                        deal_date,
                        article_url,
                        description,
                        created_at,
                    ),
                )
                saved_count += 1

                # 2. Mise à jour de l'annuaire companies
                cursor.execute(
                    """
                    SELECT siren, total_funding_eur FROM companies WHERE LOWER(name) = LOWER(?)
                    """,
                    (company_name,),
                )
                existing_company = cursor.fetchone()

                if existing_company:
                    comp_siren, prev_total = existing_company
                    new_total = (prev_total or 0) + (amount_eur or 0)
                    cursor.execute(
                        """
                        UPDATE companies
                        SET sector = COALESCE(NULLIF(?, ''), sector),
                            total_funding_eur = ?,
                            latest_round = ?,
                            latest_round_date = ?,
                            description = COALESCE(NULLIF(?, ''), description),
                            updated_at = ?
                        WHERE siren = ?
                        """,
                        (sector, new_total, round_type, deal_date, description, now_iso, comp_siren),
                    )
                else:
                    comp_siren = f"fund:{re.sub(r'[^a-z0-9]', '', company_name.lower())[:30]}"
                    cursor.execute(
                        """
                        INSERT INTO companies (
                            siren, name, sector, website, total_funding_eur,
                            latest_round, latest_round_date, description, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(name) DO UPDATE SET
                            total_funding_eur = total_funding_eur + excluded.total_funding_eur,
                            latest_round = excluded.latest_round,
                            latest_round_date = excluded.latest_round_date,
                            updated_at = excluded.updated_at
                        """,
                        (
                            comp_siren,
                            company_name,
                            sector,
                            "",
                            amount_eur or 0,
                            round_type,
                            deal_date,
                            description,
                            now_iso,
                            now_iso,
                        ),
                    )

                # 3. Insertion des contacts associés (fondateurs / dirigeants)
                founder_raw = d.get("founders", "")
                if founder_raw:
                    # Parse 'Nom (Rôle), Nom2 (Rôle2)' ou 'Nom, Nom2'
                    founder_entries = [f.strip() for f in re.split(r",\s*(?=[A-ZÀ-ÿ])", founder_raw) if f.strip()]
                    for entry in founder_entries:
                        m_role = re.search(r"^(.*?)\s*\((.*?)\)$", entry)
                        if m_role:
                            contact_name = m_role.group(1).strip()
                            contact_role = m_role.group(2).strip()
                        else:
                            contact_name = entry
                            contact_role = "Fondateur / Dirigeant"

                        if contact_name:
                            cid = f"funding:{re.sub(r'[^a-z0-9]', '', (company_name + contact_name).lower())[:40]}"
                            parts = contact_name.split(None, 1)
                            first_name = parts[0] if parts else ""
                            last_name = parts[1] if len(parts) > 1 else ""
                            cursor.execute(
                                """
                                INSERT OR REPLACE INTO contacts (
                                    id, company_name, siren, first_name, last_name, name, role, source, source_url, created_at, updated_at
                                )
                                VALUES (?, ?, ?, ?, ?, ?, ?, 'funding', ?, ?, ?)
                                """,
                                (cid, company_name, comp_siren, first_name, last_name, contact_name, contact_role, article_url, now_iso, now_iso),
                            )

            conn.commit()

            # Lecture pour export complet
            cursor.execute("SELECT * FROM fundings ORDER BY date DESC, id DESC")
            col_names = [desc[0] for desc in cursor.description]
            all_fundings = [dict(zip(col_names, row)) for row in cursor.fetchall()]

            cursor.execute("SELECT COUNT(*) FROM companies")
            companies_count = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM contacts")
            contacts_count = cursor.fetchone()[0]

        # Export JSON & CSV uniquement si export_files=True
        if export_files:
            with open(self.json_path, "w", encoding="utf-8") as f_json:
                json.dump(all_fundings, f_json, ensure_ascii=False, indent=2)

            if all_fundings:
                with open(self.csv_path, "w", encoding="utf-8", newline="") as f_csv:
                    writer = csv.DictWriter(f_csv, fieldnames=col_names)
                    writer.writeheader()
                    writer.writerows(all_fundings)

        logger.info(
            f"Sauvegarde terminée : {saved_count} deals traités, "
            f"{companies_count} entreprises et {contacts_count} contacts dans {self.db_path}"
        )

        return {
            "fundings_saved": saved_count,
            "total_fundings": len(all_fundings),
            "companies_saved": companies_count,
            "contacts_saved": contacts_count,
            "db_path": str(self.db_path),
            "json_path": str(self.json_path) if export_files else "",
            "csv_path": str(self.csv_path) if export_files else "",
        }

    def start_monitoring(
        self,
        interval_minutes: int = 60,
        notify_whatsapp: bool = False,
        max_iterations: Optional[int] = None,
    ) -> None:
        """
        Démarre une boucle de surveillance périodique des nouvelles levées de fonds.
        En cas de nouveaux deals détectés, alerte optionnellement via WhatsApp.
        """
        logger.info(f"Démarrage monitoring des levées (interval={interval_minutes}m, whatsapp={notify_whatsapp})...")
        iteration = 0

        while True:
            iteration += 1
            logger.info(f"Cycle de veille #{iteration} en cours...")

            # Récupérer les URLs déjà connues
            known_urls: Set[str] = set()
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT article_url FROM fundings")
                known_urls = {row[0] for row in cursor.fetchall()}

            # Scraper les pages les plus récentes
            recent_deals = self.scrape_fundings(max_pages=1)
            new_deals = [d for d in recent_deals if d.get("article_url") not in known_urls]

            # Sauvegarder
            self.save_and_export(recent_deals)

            # Notification WhatsApp en cas de nouvelle levée
            if notify_whatsapp and new_deals:
                for deal in new_deals[:3]:  # Alerte sur les 3 levées principales max par cycle
                    msg = (
                        f"🚀 NOUVELLE LEVÉE TECH DÉTECTÉE !\n\n"
                        f"🏢 Startup : {deal['company_name']}\n"
                        f"💰 Montant : {deal['amount_raw']}\n"
                        f"🏷️ Tour : {deal['round_type']}\n"
                        f"🎯 Secteur : {deal['sector']}\n"
                        f"🤝 Investisseurs : {deal['investors'] or 'Non précisé'}\n"
                        f"👥 Fondateurs : {deal['founders'] or 'Non précisé'}\n"
                        f"🔗 Source : {deal['article_url']}"
                    )
                    send_whatsapp(msg)

            if max_iterations is not None and iteration >= max_iterations:
                logger.info(f"Fin du monitoring après {iteration} itération(s).")
                break

            time.sleep(interval_minutes * 60)

    def get_db_stats(self) -> Dict[str, int]:
        """Retourne les métriques de l'observatoire."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM fundings")
            f_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM companies")
            c_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM contacts")
            ct_count = cursor.fetchone()[0]
            return {
                "fundings_count": f_count,
                "companies_count": c_count,
                "contacts_count": ct_count,
            }

    def get_companies(self) -> List[Dict[str, Any]]:
        """Retourne la liste des entreprises répertoriées dans l'annuaire de prospection."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM companies ORDER BY total_funding_eur DESC")
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in cursor.fetchall()]

    def get_contacts(self) -> List[Dict[str, Any]]:
        """Retourne la liste des contacts dirigeants / fondateurs."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM contacts ORDER BY company_name ASC")
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in cursor.fetchall()]


if __name__ == "__main__":
    scraper = FundingScraper()
    deals = scraper.scrape_fundings(max_pages=2)
    stats = scraper.save_and_export(deals)
    print(f"Scraping terminé avec succès : {stats}")
