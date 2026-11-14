"""
Playwright Agent: Freelance.com Tech/IT Freelance Mission Scraper (0$ LLM).
Extrait les opportunités et missions freelance depuis Freelance.com (https://plateforme.freelance.com/)
via interception GraphQL, API plateforme et fallback DOM, avec pagination, déduplication multi-requêtes,
filtrage strict/souple TJM, gestion Didomi et export automatique en SQLite, JSON et CSV
via MissionStore("freelancecom").
"""

import argparse
import asyncio
import datetime
import html
import json
import logging
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from playwright.async_api import BrowserContext, Page, async_playwright

from core.config import DATA_DIR
from core.mission_store import MissionStore
from core.notifier import send_whatsapp

logger = logging.getLogger("freelancecom_scraper")

FREELANCECOM_BASE_URL = "https://plateforme.freelance.com"
FREELANCECOM_SEARCH_URL = "https://plateforme.freelance.com/freelance/missions/search"
FREELANCECOM_LOGIN_URL = "https://plateforme.freelance.com/connexion"
FREELANCECOM_API_URL = "https://api.plateforme.freelance.com/"

LOCATION_ALIASES: dict[str, str] = {
    "ile-de-france": "Île-de-France",
    "idf": "Île-de-France",
    "paris": "Paris",
    "lyon": "Lyon",
    "toulouse": "Toulouse",
    "nantes": "Nantes",
    "bordeaux": "Bordeaux",
    "lille": "Lille",
    "marseille": "Marseille",
    "strasbourg": "Strasbourg",
    "rennes": "Rennes",
    "nice": "Nice",
    "montpellier": "Montpellier",
    "france": "France",
    "all": "",
    "": "",
}

IDF_KEYWORDS: tuple[str, ...] = (
    "paris",
    "île-de-france",
    "ile-de-france",
    "idf",
    "courbevoie",
    "levallois",
    "issy",
    "nanterre",
    "boulogne",
    "saint-denis",
    "châtillon",
    "chatillon",
    "maisons-alfort",
    "puteaux",
    "défense",
    "defense",
    "neuilly",
    "suresnes",
    "saint-cloud",
    "clichy",
    "asnières",
    "asnieres",
    "montreuil",
    "vincennes",
    "ivry",
    "massy",
    "vélizy",
    "velizy",
    "versailles",
    "cergy",
    "évry",
    "evry",
    "créteil",
    "creteil",
    "meudon",
    "malakoff",
    "montrouge",
    "vanves",
    "clamart",
    "rueil",
    "colombes",
    "gennevilliers",
    "aubervilliers",
    "pantin",
    "bobigny",
    "saint-ouen",
    "bagneux",
    "arcueil",
    "gentilly",
    "fontenay",
    "saclay",
    "guyancourt",
    "poissy",
    "charenton",
    "vitry",
    "alfortville",
    "noisiel",
    "noisy",
    "roissy",
    "bezons",
)

REMOTE_LABELS: dict[str, str] = {
    "full": "Télétravail complet (100%)",
    "partial": "Télétravail partiel",
    "none": "Sur site / Non précisé",
}


def resolve_location(loc: str) -> str:
    """Convertit un alias de localisation ('ile-de-france', 'idf', 'paris', 'all') en libellé normalisé."""
    cleaned = (loc or "").strip().lower()
    if cleaned in LOCATION_ALIASES:
        return LOCATION_ALIASES[cleaned]
    return (loc or "").strip()


def matches_location(job_location: str, target_location: str, remote_mode: str = "none") -> bool:
    """
    Vérifie si la localisation d'une opportunité correspond au filtre demandé.
    Gère l'Île-de-France (communes petite/grande couronne + codes postaux 75/77/78/91/92/93/94/95)
    ainsi que les opportunités 100% remote en France.
    """
    target = (target_location or "").strip().lower()
    if not target or target == "all":
        return True

    low = (job_location or "").strip().lower()
    if target in ("île-de-france", "ile-de-france", "idf"):
        if any(k in low for k in IDF_KEYWORDS):
            return True
        if re.search(r"\b(?:75|77|78|91|92|93|94|95)\d{3}\b", low):
            return True
        if remote_mode == "full" and ("france" in low or not low or low == "non précisé"):
            return True
        return False

    if target == "france":
        if "france" in low or any(k in low for k in IDF_KEYWORDS):
            return True
        if re.search(r"\b\d{5}\b", low):
            return True
        return False

    return target in low


def parse_tjm_range(tjm_str: str | int | float | None) -> tuple[int | None, int | None]:
    """
    Extrait les bornes min et max d'un TJM journalier (ex: '550€', '600-700 €/j', '700 €/jour').
    Ignore les montants annuels (> 3000 €) et retourne (tjm_min, tjm_max).
    """
    if tjm_str is None:
        return None, None
    if isinstance(tjm_str, (int, float)):
        val = int(tjm_str)
        return (val, val) if 100 <= val <= 3000 else (None, None)

    cleaned = str(tjm_str).replace("\xa0", " ").replace("\u202f", " ")
    cleaned = re.sub(r"(\d)\s+(\d{3})\b", r"\1\2", cleaned)
    cleaned = re.sub(r"\b\d+\s*k\s*€?", "", cleaned, flags=re.IGNORECASE)

    numbers = [int(n) for n in re.findall(r"\b\d{3,5}\b", cleaned) if 100 <= int(n) <= 3000]
    if not numbers:
        return None, None
    if len(numbers) == 1:
        return numbers[0], numbers[0]
    return min(numbers), max(numbers)


def parse_decimal_rate(rate_obj: dict | None) -> int | None:
    """
    Extrait le taux journalier depuis un objet GraphQL BigRational / Decimal Freelance.com :
    ex: {'decimal': {'unscaledValue': '60000', 'scale': 2}, 'currency': {'code': 'EUR'}} -> 600.
    """
    if not isinstance(rate_obj, dict):
        return None
    dec = rate_obj.get("decimal")
    if not isinstance(dec, dict):
        return None
    val = dec.get("unscaledValue")
    if val is None:
        return None
    scale = dec.get("scale", 0)
    try:
        val_float = float(val) / (10 ** int(scale))
        res = int(round(val_float))
        return res if 100 <= res <= 3000 else None
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def strip_html_tags(raw_html: str | None) -> str:
    """Nettoie les balises HTML d'une description et décode les entités HTML."""
    if not raw_html:
        return ""
    text = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", str(raw_html), flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


def infer_remote_info(raw_value: Any) -> tuple[str, str]:
    """
    Déduit (remote_mode, remote_label) à partir d'une valeur brute Freelance.com :
    - remoteRate numérique (ex: 100 ou 1.0 -> full, 50 ou 0.5 -> partial, 0 -> none)
    - ou chaîne ('FULL_REMOTE', 'HYBRID', 'NO_REMOTE', 'Télétravail partiel', etc.).
    """
    if raw_value is None:
        return "none", REMOTE_LABELS["none"]

    if isinstance(raw_value, (int, float)):
        rate = float(raw_value)
        if rate >= 90.0 or math.isclose(rate, 1.0):
            return "full", REMOTE_LABELS["full"]
        if rate > 0.0:
            pct = int(round(rate if rate > 1 else rate * 100))
            return "partial", f"Télétravail partiel ({pct}%)"
        return "none", REMOTE_LABELS["none"]

    text = str(raw_value).strip()
    low = text.lower()
    if not low:
        return "none", REMOTE_LABELS["none"]

    if any(k in low for k in ("full", "100%", "total", "complet")):
        return "full", REMOTE_LABELS["full"]
    if any(k in low for k in ("no_remote", "office", "sur site", "présentiel")):
        return "none", "Sur site"
    if any(k in low for k in ("hybrid", "partiel", "remote", "télétravail", "teletravail")):
        if low in ("hybrid", "remote", "partiel", "télétravail", "teletravail"):
            return "partial", REMOTE_LABELS["partial"]
        return "partial", text if len(text) > 3 else REMOTE_LABELS["partial"]

    return "none", REMOTE_LABELS["none"]


def extract_duration_and_start(description: str | None) -> tuple[str, str]:
    """Extrait la durée et la date de démarrage éventuelles depuis le corps de l'opportunité."""
    duration = "Non précisée"
    start_date = "Non précisé"
    if not description:
        return duration, start_date

    dur_match = re.search(
        r"(?:durée(?:\s+de)?|mission\s+de)\s*:?\s*(\d+\s*(?:mois|ans?|semaines?|jours?)(?:\s+renouvelables?)?)",
        description,
        flags=re.IGNORECASE,
    )
    if dur_match:
        duration = dur_match.group(1).strip()

    start_match = re.search(
        r"(?:démarrage|début|prise\s+de\s+poste|start)\s*:?\s*(ASAP|dès\s+que\s+possible|immédiat(?:e)?|\d{1,2}/\d{1,2}(?:/\d{2,4})?|\d{4}-\d{2}-\d{2})",
        description,
        flags=re.IGNORECASE,
    )
    if start_match:
        start_date = start_match.group(1).strip()

    return duration, start_date


class FreelanceComScraper:
    """
    Scrappeur déterministe Playwright pour Freelance.com (0€ de coût LLM).
    Récupère les missions freelance via l'API GraphQL plateforme (Opportunities)
    et fallback DOM / JobOffers, déduplique et stocke en SQLite, JSON et CSV
    via MissionStore("freelancecom").
    """

    def __init__(
        self,
        queries: list[str] | None = None,
        location: str = "ile-de-france",
        min_tjm: int = 550,
        max_pages: int = 5,
        strict_tjm: bool = False,
        headless: bool = True,
        timeout_sec: int = 30,
        output_dir: Path | str = DATA_DIR,
        email: str | None = None,
        password: str | None = None,
    ):
        self.queries = queries or ["SRE", "DevOps"]
        self.raw_location = location
        self.location = resolve_location(location)
        self.min_tjm = min_tjm
        self.max_pages = max_pages
        self.strict_tjm = strict_tjm
        self.headless = headless
        self.timeout_sec = timeout_sec
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self.email = email or os.getenv("FREELANCECOM_EMAIL")
        self.password = password or os.getenv("FREELANCECOM_PASSWORD")

        self.store = MissionStore("freelancecom", output_dir=self.output_dir)
        self.db_path = self.store.db_path
        self.json_path = self.store.json_path
        self.csv_path = self.store.csv_path

    def build_search_url(self, query: str, page_num: int = 1) -> str:
        """
        Construit l'URL de recherche Freelance.com avec les paramètres officiels de la plateforme :
        - q=<query>
        - minDailyPrice=<min_tjm>
        - l=<location>
        - page=<page_num>
        """
        params: list[tuple[str, str | int]] = []
        if query and query.strip():
            params.append(("q", query.strip()))
        if self.min_tjm > 0:
            params.append(("minDailyPrice", self.min_tjm))
        if self.location:
            params.append(("l", self.location))
        if page_num > 1:
            params.append(("page", page_num))

        query_str = urlencode(params)
        return f"{FREELANCECOM_SEARCH_URL}?{query_str}" if query_str else FREELANCECOM_SEARCH_URL

    async def dismiss_cookies(self, page: Page) -> None:
        """Ferme la bannière Didomi / RGPD si présente."""
        try:
            selectors = [
                "#didomi-notice-agree-button",
                "button#didomi-notice-agree-button",
                "#didomi-consent-popup button.didomi-components-button",
                "button:has-text('Accepter & Fermer')",
                "button:has-text('Tout accepter')",
                "button:has-text('Accepter')",
                "#axeptio_btn_acceptAll",
            ]
            for sel in selectors:
                btn = page.locator(sel).first
                if await btn.is_visible(timeout=1000):
                    await btn.click(timeout=1500)
                    await page.wait_for_timeout(300)
                    break
        except Exception:
            pass

    async def try_login(self, page: Page) -> bool:
        """Tente de se connecter si des identifiants Freelance.com sont configurés."""
        if not self.email or not self.password:
            return False

        try:
            logger.info("🔑 Connexion Freelance.com avec les identifiants fournis...")
            await page.goto(FREELANCECOM_LOGIN_URL, wait_until="domcontentloaded", timeout=self.timeout_sec * 1000)
            await self.dismiss_cookies(page)

            email_input = page.locator("input[type='email']").first
            pwd_input = page.locator("input[type='password']").first
            submit_btn = page.locator("button[type='submit'], button:has-text('CONNEXION')").first

            if await email_input.is_visible(timeout=3000) and await pwd_input.is_visible(timeout=3000):
                await email_input.fill(self.email)
                await pwd_input.fill(self.password)
                await submit_btn.click()
                await page.wait_for_timeout(2000)
                logger.info(f"Connexion soumise, URL courante : {page.url}")
                return "connexion" not in page.url.lower()
        except Exception as e:
            logger.warning(f"Échec de la tentative de connexion Freelance.com : {e}")
        return False

    def normalize_opportunity(self, opp: dict, query: str = "") -> dict | None:
        """
        Normalise un objet GraphQL Opportunity Freelance.com au format MissionStore unifié.
        """
        if not isinstance(opp, dict):
            return None

        opp_id = str(opp.get("id") or "").strip()
        name = strip_html_tags(str(opp.get("name") or opp.get("title") or "")).replace("\n", " ").strip()
        if not opp_id or not name:
            return None

        slug = str(opp.get("slug") or opp_id).strip()
        url = str(opp.get("url") or f"{FREELANCECOM_BASE_URL}/opportunity/{opp_id}").strip()

        # Entreprise / Client
        org = opp.get("organization")
        company = "Freelance.com Client"
        if isinstance(org, dict):
            company = str(org.get("crmIndustry") or org.get("name") or "Freelance.com Client").strip()
        elif isinstance(org, str) and org.strip():
            company = org.strip()

        # Description
        raw_desc = str(opp.get("description") or opp.get("content") or "")
        description = strip_html_tags(raw_desc) or name

        # TJM min / max / label
        min_rate_obj = opp.get("minAverageDailyRate")
        max_rate_obj = opp.get("maxAverageDailyRate")

        tjm_min = parse_decimal_rate(min_rate_obj) if isinstance(min_rate_obj, dict) else None
        tjm_max = parse_decimal_rate(max_rate_obj) if isinstance(max_rate_obj, dict) else None

        # Fallback si numérique direct
        if tjm_min is None and opp.get("minDailyPrice") is not None:
            tjm_min, _ = parse_tjm_range(opp.get("minDailyPrice"))
        if tjm_max is None and opp.get("maxDailyPrice") is not None:
            _, tjm_max = parse_tjm_range(opp.get("maxDailyPrice"))

        # Fallback depuis texte si manquant
        if tjm_max is None and opp.get("tjm_label"):
            tjm_min, tjm_max = parse_tjm_range(opp.get("tjm_label"))

        if tjm_max is None and description:
            # Extraction dans la description
            dur_label_match = re.search(
                r"(?:TJM|Tarif|TJ)\s*:?\s*(\d{3,4}(?:\s*[-à/]\s*\d{3,4})?)\s*€",
                description,
                flags=re.IGNORECASE,
            )
            if dur_label_match:
                tjm_min, tjm_max = parse_tjm_range(dur_label_match.group(1))

        if tjm_max is not None:
            if tjm_min is not None and tjm_min != tjm_max:
                tjm_label = f"{tjm_min}-{tjm_max} €/j"
            else:
                tjm_label = f"{tjm_max} €/j"
                if tjm_min is None:
                    tjm_min = tjm_max
        elif tjm_min is not None:
            tjm_label = f"À partir de {tjm_min} €/j"
            tjm_max = tjm_min
        else:
            tjm_label = "Non précisé"

        # Localisation
        loc_raw = opp.get("location")
        location = "Non précisé"
        if isinstance(loc_raw, dict):
            city = loc_raw.get("city") or loc_raw.get("name") or ""
            country = loc_raw.get("country") or ""
            if city and country:
                location = f"{city}, {country}"
            elif city:
                location = str(city)
            elif country:
                location = str(country)
        elif isinstance(loc_raw, str) and loc_raw.strip():
            location = loc_raw.strip()
        elif opp.get("city"):
            city_obj = opp.get("city")
            if isinstance(city_obj, dict):
                location = str(city_obj.get("city") or city_obj.get("name") or "Non précisé")
            else:
                location = str(city_obj)

        # Télétravail
        remote_mode, remote_label = infer_remote_info(opp.get("remoteRate") or opp.get("workingEnvironment"))

        # Compétences
        skills: list[str] = []
        tags_raw = opp.get("tagAliases") or opp.get("skills") or []
        if isinstance(tags_raw, list):
            for t in tags_raw:
                if isinstance(t, dict):
                    alias = t.get("tagAlias")
                    if isinstance(alias, dict) and alias.get("name"):
                        skills.append(str(alias["name"]).strip())
                    elif t.get("name"):
                        skills.append(str(t["name"]).strip())
                elif isinstance(t, str) and t.strip():
                    skills.append(t.strip())

        # Dates & durée
        start_date = "Non précisé"
        if opp.get("startAt"):
            raw_start = str(opp["startAt"]).split("T")[0]
            start_date = raw_start
        duration, extracted_start = extract_duration_and_start(description)
        if start_date == "Non précisé" and extracted_start != "Non précisé":
            start_date = extracted_start

        # Date de publication
        pub_raw = opp.get("publishedAt") or opp.get("createdAt")
        if pub_raw:
            published_at = str(pub_raw).split(".")[0]
        else:
            published_at = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

        matched = [query.strip()] if query and query.strip() else []

        return {
            "id": opp_id,
            "source": "freelancecom",
            "slug": slug,
            "title": name,
            "company": company,
            "tjm_label": tjm_label,
            "tjm_min": tjm_min,
            "tjm_max": tjm_max,
            "annual_salary": None,
            "location": location,
            "remote_mode": remote_mode,
            "remote_label": remote_label,
            "duration": duration,
            "start_date": start_date,
            "contracts": ["Freelance"],
            "skills": sorted(list(set(skills))),
            "matched_queries": matched,
            "published_at": published_at,
            "url": url,
            "description": description,
        }

    def normalize_job_offer(self, job: dict, query: str = "") -> dict | None:
        """
        Normalise un objet GraphQL JobOffer issu de Freelance.com.
        """
        if not isinstance(job, dict):
            return None

        job_id = str(job.get("id") or "").strip()
        title = strip_html_tags(str(job.get("title") or "")).replace("\n", " ").strip()
        if not job_id or not title:
            return None

        description = strip_html_tags(str(job.get("description") or ""))

        location = "Non précisé"
        city_raw = job.get("city")
        if isinstance(city_raw, dict):
            c = city_raw.get("city") or ""
            co = city_raw.get("country") or ""
            location = f"{c}, {co}" if c and co else (c or co or "Non précisé")

        tjm_min, tjm_max = parse_tjm_range(description)
        tjm_label = f"{tjm_min}-{tjm_max} €/j" if (tjm_min and tjm_min != tjm_max) else (
            f"{tjm_max} €/j" if tjm_max else "Non précisé"
        )

        remote_mode, remote_label = infer_remote_info(description)
        duration, start_date = extract_duration_and_start(description)

        pub_raw = job.get("createdAt")
        published_at = str(pub_raw).split(".")[0] if pub_raw else datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

        matched = [query.strip()] if query and query.strip() else []

        return {
            "id": job_id,
            "source": "freelancecom",
            "slug": job_id,
            "title": title,
            "company": "Freelance.com",
            "tjm_label": tjm_label,
            "tjm_min": tjm_min,
            "tjm_max": tjm_max,
            "annual_salary": None,
            "location": location,
            "remote_mode": remote_mode,
            "remote_label": remote_label,
            "duration": duration,
            "start_date": start_date,
            "contracts": [str(job.get("type") or "Freelance")],
            "skills": [],
            "matched_queries": matched,
            "published_at": published_at,
            "url": f"{FREELANCECOM_BASE_URL}/jobs/{job_id}",
            "description": description,
        }

    def normalize_dom_mission(self, card_data: dict, query: str = "") -> dict | None:
        """
        Normalise une carte de mission extraite directement depuis le DOM Playwright.
        """
        if not isinstance(card_data, dict):
            return None

        title = str(card_data.get("title") or "").strip()
        url = str(card_data.get("url") or "").strip()
        if not title:
            return None

        # Extraction ID depuis URL ou hash
        m_id = str(card_data.get("id") or "").strip()
        if not m_id:
            id_match = re.search(r"/(?:opportunity|missions?|besoin)/([a-zA-Z0-9_\-]+)", url)
            m_id = id_match.group(1) if id_match else re.sub(r"\W+", "-", title.lower()).strip("-")

        tjm_str = card_data.get("tjm_label") or card_data.get("rate") or ""
        tjm_min, tjm_max = parse_tjm_range(tjm_str)
        tjm_label = tjm_str if tjm_str else ("Non précisé" if tjm_max is None else f"{tjm_max} €/j")

        remote_mode, remote_label = infer_remote_info(card_data.get("remote") or card_data.get("remote_label"))

        matched = [query.strip()] if query and query.strip() else []

        return {
            "id": m_id,
            "source": "freelancecom",
            "slug": m_id,
            "title": title,
            "company": str(card_data.get("company") or "Freelance.com Client").strip(),
            "tjm_label": tjm_label,
            "tjm_min": tjm_min,
            "tjm_max": tjm_max,
            "annual_salary": None,
            "location": str(card_data.get("location") or "Non précisé").strip(),
            "remote_mode": remote_mode,
            "remote_label": remote_label,
            "duration": str(card_data.get("duration") or "Non précisée").strip(),
            "start_date": str(card_data.get("start_date") or "Non précisé").strip(),
            "contracts": ["Freelance"],
            "skills": [s.strip() for s in card_data.get("skills", []) if s.strip()],
            "matched_queries": matched,
            "published_at": str(card_data.get("published_at") or datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")),
            "url": url or f"{FREELANCECOM_BASE_URL}/opportunity/{m_id}",
            "description": strip_html_tags(str(card_data.get("description") or title)),
        }

    async def scrape_query(self, page: Page, query: str, max_pages: int | None = None) -> list[dict]:
        """
        Scrape les opportunités Freelance.com pour une requête donnée.
        Intercepte l'API GraphQL (/api.plateforme.freelance.com/), gère la navigation
        Playwright et extrait le DOM en cas de rendu SSR/SPA.
        """
        pages_to_fetch = max_pages or self.max_pages
        collected_missions: list[dict] = []
        intercepted_opportunities: list[dict] = []

        async def handle_response(response):
            try:
                ct = response.headers.get("content-type", "")
                if "application/json" in ct and "api.plateforme.freelance.com" in response.url:
                    body = await response.json()
                    if isinstance(body, dict):
                        data = body.get("data")
                        if isinstance(data, dict):
                            # Opportunités
                            opps = data.get("Opportunities")
                            if isinstance(opps, dict) and "edges" in opps:
                                for edge in opps.get("edges", []):
                                    node = edge.get("opportunity") or edge.get("node")
                                    if node:
                                        intercepted_opportunities.append(node)
                            # Offres d'emploi
                            jobs = data.get("JobOffers")
                            if isinstance(jobs, dict) and "edges" in jobs:
                                for edge in jobs.get("edges", []):
                                    node = edge.get("node")
                                    if node:
                                        intercepted_opportunities.append(node)
            except Exception:
                pass

        page.on("response", handle_response)

        for page_idx in range(1, pages_to_fetch + 1):
            url = self.build_search_url(query, page_num=page_idx)
            logger.info(f"🔍 Scraping Freelance.com [{query}] Page {page_idx} : {url}")

            try:
                resp = await page.goto(url, wait_until="networkidle", timeout=self.timeout_sec * 1000)
                await self.dismiss_cookies(page)
                await page.wait_for_timeout(1000)

                # Vérifier si redirection vers connexion
                if "connexion" in page.url.lower():
                    logger.info("ℹ️ Redirection vers la mire de connexion Freelance.com détectée.")
                    logged_in = await self.try_login(page)
                    if logged_in:
                        await page.goto(url, wait_until="networkidle", timeout=self.timeout_sec * 1000)
                        await page.wait_for_timeout(1000)
                    else:
                        logger.info("Passage en mode public / fallback GraphQL direct sans session.")

                # Traiter les opportunités interceptées
                while intercepted_opportunities:
                    raw_node = intercepted_opportunities.pop(0)
                    if "minAverageDailyRate" in raw_node or "remoteRate" in raw_node:
                        norm = self.normalize_opportunity(raw_node, query=query)
                    else:
                        norm = self.normalize_job_offer(raw_node, query=query)

                    if norm and self._accepts_mission(norm):
                        collected_missions.append(norm)

                # Fallback extraction DOM si des cartes sont rendues
                dom_cards = await page.eval_on_selector_all(
                    ".opportunity-card, [class*='opportunity-card'], .card, [class*='card-mission']",
                    """elements => elements.map(el => {
                        const titleEl = el.querySelector("h2, h3, h4, .title, a[href*='opportunity']");
                        const linkEl = el.querySelector("a[href*='opportunity'], a[href*='mission'], a[href*='besoin']");
                        const tjmEl = el.querySelector(".rate, .price, .tjm, [class*='dailyRate'], [class*='price']");
                        const locEl = el.querySelector(".location, [class*='location'], .city");
                        const descEl = el.querySelector(".description, p");
                        const tagEls = el.querySelectorAll(".tag, .badge, [class*='tag']");
                        return {
                            title: titleEl ? titleEl.innerText.trim() : "",
                            url: linkEl ? linkEl.href : "",
                            tjm_label: tjmEl ? tjmEl.innerText.trim() : "",
                            location: locEl ? locEl.innerText.trim() : "",
                            description: descEl ? descEl.innerText.trim() : "",
                            skills: Array.from(tagEls).map(t => t.innerText.trim())
                        };
                    })""",
                )

                for card in dom_cards:
                    if card.get("title"):
                        norm_dom = self.normalize_dom_mission(card, query=query)
                        if norm_dom and self._accepts_mission(norm_dom):
                            collected_missions.append(norm_dom)

                # Arrêt anticipé si aucun résultat nouveau
                if not dom_cards and not collected_missions:
                    break

            except Exception as e:
                logger.warning(f"Erreur lors du scraping de la page {page_idx} ({url}): {e}")
                break

        return collected_missions

    def _accepts_mission(self, mission: dict) -> bool:
        """Vérifie si la mission respecte les critères de filtrage TJM et localisation."""
        # Filtre TJM
        tjm_max = mission.get("tjm_max")
        if self.min_tjm > 0:
            if tjm_max is not None:
                if tjm_max < self.min_tjm:
                    return False
            elif self.strict_tjm:
                return False

        # Filtre localisation
        loc = mission.get("location") or ""
        remote_mode = mission.get("remote_mode") or "none"
        if not matches_location(loc, self.location, remote_mode=remote_mode):
            return False

        return True

    async def scrape_all(self, max_pages: int | None = None) -> dict:
        """
        Scrape l'ensemble des requêtes configurées et persiste le résultat via MissionStore.
        """
        started_at = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        collected_map: dict[str, dict] = {}

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=self.headless)
            context = await browser.new_context(
                viewport={"width": 1280, "height": 800},
                user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            )
            page = await context.new_page()

            try:
                for query in self.queries:
                    logger.info(f"🚀 Lancement de la requête Freelance.com : '{query}'")
                    query_missions = await self.scrape_query(page, query, max_pages=max_pages)
                    for m in query_missions:
                        mid = m["id"]
                        if mid in collected_map:
                            existing_q = collected_map[mid]["matched_queries"]
                            if query and query not in existing_q:
                                existing_q.append(query)
                        else:
                            collected_map[mid] = m
                    logger.info(f"   -> {len(query_missions)} mission(s) collectée(s) pour '{query}'")
            finally:
                await context.close()
                await browser.close()

        missions_list = list(collected_map.values())
        missions_list.sort(
            key=lambda x: (x.get("published_at") or "", x.get("tjm_max") or 0),
            reverse=True,
        )

        return self.store.save_and_export(
            missions_list,
            scraped_at=started_at,
            metadata_extra={
                "queries": self.queries,
                "location": self.location,
                "min_tjm": self.min_tjm,
                "strict_tjm": self.strict_tjm,
            },
        )

    def start_monitoring(self, interval_minutes: int = 15, notify_whatsapp: bool = False) -> None:
        """Boucle de surveillance périodique pour détecter les nouvelles opportunités Freelance.com."""
        run_count = 0
        try:
            while True:
                run_count += 1
                now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                print(f"\n[{now_str}] 🔄 Cycle de scraping Freelance.com #{run_count}...")
                res = asyncio.run(self.scrape_all())
                new_missions = res.get("new_missions", [])
                updated_missions = res.get("updated_missions", [])
                print(
                    f"✅ Cycle #{run_count} terminé : {res['total_scraped']} missions au total "
                    f"({len(new_missions)} nouvelle(s), {len(updated_missions)} mise(s) à jour)."
                )
                for um in updated_missions:
                    print(f"   🔄 Modifiée : {um['title']} ({um['id']}) -> {um['last_changes']}")

                if notify_whatsapp and new_missions:
                    lines = [
                        f"💼 *[Freelance.com]* {len(new_missions)} nouvelle(s) mission(s) ({', '.join(self.queries)}) :"
                    ]
                    for m in new_missions[:5]:
                        lines.append(
                            f"• *{m['title']}* ({m['tjm_label']}) - {m['location']} [{m['remote_label']}]\n  {m['url']}"
                        )
                    if len(new_missions) > 5:
                        lines.append(f"... et {len(new_missions) - 5} autre(s) dans {self.json_path.name}")
                    send_whatsapp("\n".join(lines))

                print(f"⏳ Prochain passage dans {interval_minutes} minute(s)...")
                time.sleep(interval_minutes * 60)
        except KeyboardInterrupt:
            print("\n🛑 Arrêt du scrappeur Freelance.com demandé par l'utilisateur.")


def main():
    parser = argparse.ArgumentParser(description="Freelance.com Playwright Scraper (0€ LLM)")
    parser.add_argument("--queries", nargs="+", default=["SRE", "DevOps"], help="Mots-clés de recherche")
    parser.add_argument("--location", default="ile-de-france", help="Alias de localisation (paris, idf, etc.)")
    parser.add_argument("--min-tjm", type=int, default=550, help="TJM journalier minimum")
    parser.add_argument("--max-pages", type=int, default=5, help="Nombre max de pages à inspecter")
    parser.add_argument("--strict-tjm", action="store_true", help="Exclure les missions sans TJM explicite")
    parser.add_argument("--no-headless", action="store_true", help="Afficher le navigateur Chrome")
    parser.add_argument("--monitor", action="store_true", help="Lancer en boucle de surveillance")
    parser.add_argument("--interval", type=int, default=15, help="Intervalle de surveillance en minutes")
    parser.add_argument("--whatsapp", action="store_true", help="Notifier via WhatsApp")
    args = parser.parse_args()

    scraper = FreelanceComScraper(
        queries=args.queries,
        location=args.location,
        min_tjm=args.min_tjm,
        max_pages=args.max_pages,
        strict_tjm=args.strict_tjm,
        headless=not args.no_headless,
    )

    if args.monitor:
        scraper.start_monitoring(interval_minutes=args.interval, notify_whatsapp=args.whatsapp)
    else:
        res = asyncio.run(scraper.scrape_all())
        print(f"\nTerminé avec succès : {res['total_scraped']} missions traitées.")
        print(f"Base de données : {scraper.db_path}")
        print(f"Export JSON     : {scraper.json_path}")
        print(f"Export CSV      : {scraper.csv_path}")


if __name__ == "__main__":
    main()
