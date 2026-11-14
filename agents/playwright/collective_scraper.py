"""
Playwright Agent: Collective.work Tech/IT Freelance Mission Scraper (0$ LLM).
Extrait les missions freelance depuis Collective.work (https://www.collective.work/jobs/fr)
via le payload Next.js SSR (__NEXT_DATA__ / PublicPages_SearchJobs) et fallback DOM,
avec pagination, déduplication multi-requêtes et export automatique en SQLite, JSON et CSV
via MissionStore("collective").
"""

import asyncio
import datetime
import html
import json
import math
import re
import time
from pathlib import Path
from urllib.parse import urlencode

from playwright.async_api import async_playwright

from core.config import DATA_DIR
from core.mission_store import MissionStore
from core.notifier import send_whatsapp

COLLECTIVE_JOBS_URL = "https://www.collective.work/jobs/fr"
COLLECTIVE_BASE_URL = "https://www.collective.work"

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

CONTRACT_LABELS: dict[str, str] = {
    "FREELANCE": "Freelance",
    "FREELANCE_CONTRACT": "Freelance",
    "FULL_TIME": "CDI",
    "PERMANENT": "CDI",
    "PART_TIME": "Temps partiel",
    "TEMPORARY": "CDD / Temporaire",
    "INTERNSHIP": "Stage",
    "APPRENTICESHIP": "Alternance",
}


def resolve_location(loc: str) -> str:
    """Convertit un alias de localisation ('ile-de-france', 'idf', 'paris', 'all') en libellé normalisé."""
    cleaned = (loc or "").strip().lower()
    if cleaned in LOCATION_ALIASES:
        return LOCATION_ALIASES[cleaned]
    return (loc or "").strip()


def matches_location(job_location: str, target_location: str, remote_mode: str = "none") -> bool:
    """
    Vérifie si la localisation d'une offre Collective.work correspond au filtre demandé.
    Gère intelligemment l'Île-de-France (villes de petite/grande couronne + codes postaux 75/77/78/91/92/93/94/95)
    ainsi que les offres 100% remote en France.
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
    Extrait les bornes min et max d'un TJM journalier (ex: '550€', '500€/jour - 650€/jour', 'max 750-800').
    Ignore les montants annuels (> 3000 €, ex: '50 000€ - 65 000€') et les codes postaux à 5 chiffres.
    Retourne (tjm_min, tjm_max).
    """
    if tjm_str is None:
        return None, None
    if isinstance(tjm_str, (int, float)):
        val = int(tjm_str)
        return (val, val) if 150 <= val <= 3000 else (None, None)

    cleaned = str(tjm_str).replace("\xa0", " ").replace("\u202f", " ")
    # Fusionner les séparateurs de milliers (ex: '50 000' -> '50000') pour éviter de capturer '000'
    cleaned = re.sub(r"(\d)\s+(\d{3})\b", r"\1\2", cleaned)
    # Ignorer les formats explicitement en k€ (ex: 55k€, 60 k€)
    cleaned = re.sub(r"\b\d+\s*k\s*€?", "", cleaned, flags=re.IGNORECASE)

    numbers = [int(n) for n in re.findall(r"\b\d{3,5}\b", cleaned) if 150 <= int(n) <= 3000]
    if not numbers:
        return None, None
    if len(numbers) == 1:
        return numbers[0], numbers[0]
    return min(numbers), max(numbers)


def extract_tjm_from_description(description: str | None) -> tuple[str | None, int | None, int | None]:
    """
    Tente d'extraire un TJM explicite depuis le corps de la description lorsque budgetBrief est absent
    (ex: 'TJ Max : 530 €', 'TJM : 600 - 700 €/j', 'Tarif : 650€/jour').
    """
    if not description:
        return None, None, None
    patterns = [
        r"(?:TJM|TJ\s*Max|Tarif(?:\s+journalier)?)\s*(?:HT|max|autour\s+de|:)?\s*:?\s*(\d{3,4}(?:\s*[-à/]\s*\d{3,4})?)\s*€",
        r"\b(\d{3,4}(?:\s*[-à]\s*\d{3,4})?)\s*€\s*(?:HT\s*)?(?:/|\s*par\s*)\s*(?:j(?:our)?)\b",
    ]
    for pat in patterns:
        match = re.search(pat, description, flags=re.IGNORECASE)
        if match:
            raw_match = match.group(1).strip()
            t_min, t_max = parse_tjm_range(raw_match)
            if t_max:
                label = f"{t_min}-{t_max} €/j" if (t_min and t_min != t_max) else f"{t_max} €/j"
                return label, t_min, t_max
    return None, None, None


def strip_html_tags(raw_html: str | None) -> str:
    """Nettoie les balises HTML d'une description et décode les entités HTML."""
    if not raw_html:
        return ""
    text = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", str(raw_html), flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


def resolve_work_preferences(work_prefs: list[str] | str | None) -> tuple[str, str]:
    """Convertit workPreferences Collective.work (['HYBRID'], ['REMOTE'], ['ON_SITE']) en (remote_mode, remote_label)."""
    if isinstance(work_prefs, str):
        prefs = [work_prefs.upper().strip()] if work_prefs.strip() else []
    elif isinstance(work_prefs, list):
        prefs = [str(x).upper().strip() for x in work_prefs if x]
    else:
        prefs = []

    if "HYBRID" in prefs or ("REMOTE" in prefs and "ON_SITE" in prefs):
        return "partial", REMOTE_LABELS["partial"]
    if "REMOTE" in prefs:
        return "full", REMOTE_LABELS["full"]
    if "ON_SITE" in prefs:
        return "none", "Sur site"
    return "none", REMOTE_LABELS["none"]


def format_skill_name(raw_skill: str) -> str:
    """Formate proprement un code de compétence Collective.work (ex: 'SITE_RELIABILITY_ENGINEERING' -> 'Site Reliability Engineering')."""
    s = (raw_skill or "").strip()
    if not s:
        return ""
    if s.isupper():
        acronyms = {
            "AWS",
            "GCP",
            "SQL",
            "API",
            "APIS",
            "CI",
            "CD",
            "QA",
            "AI",
            "NLP",
            "ERP",
            "CRM",
            "SRE",
            "ITIL",
            "GDPR",
            "IOS",
            "PHP",
            "HTML",
            "CSS",
            "DBT",
            "N8N",
        }
        words = s.split("_")
        formatted = [w if w in acronyms else w.capitalize() for w in words]
        return " ".join(formatted)
    return s


def extract_duration_and_start(description: str | None) -> tuple[str, str]:
    """Extrait la durée et la date de démarrage éventuelles depuis le texte de l'offre."""
    duration = "Non précisée"
    start_date = "Non précisé"
    if not description:
        return duration, start_date

    dur_match = re.search(
        r"(?:durée|mission\s+de)\s*:?\s*(\d+\s*(?:mois|ans?|semaines?|jours?)(?:\s+renouvelables?)?)",
        description,
        flags=re.IGNORECASE,
    )
    if dur_match:
        duration = dur_match.group(1).strip()

    start_match = re.search(
        r"(?:démarrage|début|prise\s+de\s+poste)\s*:?\s*(ASAP|dès\s+que\s+possible|immédiat(?:e)?|\d{1,2}/\d{1,2}(?:/\d{2,4})?)",
        description,
        flags=re.IGNORECASE,
    )
    if start_match:
        start_date = start_match.group(1).strip()

    return duration, start_date


class CollectiveScraper:
    """
    Scrappeur déterministe Playwright pour Collective.work (0€ de coût LLM).
    Récupère les missions freelance correspondant aux critères via le state SSR Next.js
    (__NEXT_DATA__ -> PublicPages_SearchJobs) et fallback DOM, puis sauvegarde et exporte
    en SQLite, JSON et CSV via MissionStore("collective").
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

        self.store = MissionStore("collective", output_dir=self.output_dir)
        self.db_path = self.store.db_path
        self.json_path = self.store.json_path
        self.csv_path = self.store.csv_path

    def build_search_url(self, query: str, page_num: int = 1) -> str:
        """
        Construit l'URL SSR de recherche Collective.work avec les filtres actifs :
        - search=<query>
        - contractTypes[]=FREELANCE_CONTRACT
        - salaryEur.frequency=Daily & salaryEur.from=<min_tjm>
        - offerLanguages[]=fr
        - page=<page_num>
        """
        params: list[tuple[str, str | int]] = []
        if query and query.strip():
            params.append(("search", query.strip()))
        params.append(("contractTypes[]", "FREELANCE_CONTRACT"))
        if self.min_tjm > 0:
            params.append(("salaryEur.frequency", "Daily"))
            params.append(("salaryEur.from", self.min_tjm))
        params.append(("offerLanguages[]", "fr"))
        if page_num > 1:
            params.append(("page", page_num))
        return f"{COLLECTIVE_JOBS_URL}?{urlencode(params)}"

    async def dismiss_cookies(self, page) -> None:
        """Ferme le bandeau de cookies éventuel s'il est affiché."""
        try:
            btn = page.locator(
                "button:has-text('Tout accepter'), button:has-text('Accepter'), #axeptio_btn_acceptAll"
            ).first
            if await btn.is_visible(timeout=1500):
                await btn.click(timeout=2000)
                await page.wait_for_timeout(300)
        except Exception:
            pass

    def normalize_project(self, raw_proj: dict, query: str) -> dict | None:
        """Normalise un objet project issu de __NEXT_DATA__ (PublicPages_SearchJobs) au format MissionStore."""
        if not isinstance(raw_proj, dict):
            return None

        title = strip_html_tags(str(raw_proj.get("name") or raw_proj.get("title") or "")).replace("\n", " ").strip()
        if not title:
            return None

        slug = str(raw_proj.get("slug") or "").strip()
        job_id = str(raw_proj.get("id") or slug or "").strip()
        if not job_id:
            return None
        if not slug:
            slug = job_id

        url = f"{COLLECTIVE_JOBS_URL}/{slug}"

        # Entreprise
        company = "Confidentiel"
        comp_raw = raw_proj.get("company")
        if isinstance(comp_raw, dict) and comp_raw.get("name"):
            company = str(comp_raw["name"]).strip()
        elif isinstance(comp_raw, str) and comp_raw.strip():
            company = comp_raw.strip()

        # Description nettoyée
        raw_desc = str(raw_proj.get("description") or raw_proj.get("sumUp") or "")
        description = strip_html_tags(raw_desc)

        # TJM & Salaire
        budget_brief = str(raw_proj.get("budgetBrief") or "").replace("\xa0", " ").strip()
        min_sal = raw_proj.get("minSalary")
        max_sal = raw_proj.get("maxSalary")
        sal_freq = str(raw_proj.get("salaryFrequency") or "").upper()

        tjm_min: int | None = None
        tjm_max: int | None = None
        tjm_label = "Non précisé"
        annual_salary: str | None = None

        if budget_brief:
            tjm_min, tjm_max = parse_tjm_range(budget_brief)
            if tjm_max is not None:
                if tjm_min and tjm_min != tjm_max:
                    tjm_label = f"{tjm_min}-{tjm_max} €/j"
                else:
                    tjm_label = f"{tjm_max} €/j"
            elif re.search(r"\d", budget_brief):
                # Si budgetBrief contient des chiffres > 3000, c'est un salaire annuel
                annual_salary = budget_brief
            else:
                tjm_label = budget_brief

        if tjm_max is None and (min_sal is not None or max_sal is not None):
            if "DAY" in sal_freq or "DAILY" in sal_freq:
                s_min, _ = parse_tjm_range(min_sal if min_sal is not None else max_sal)
                _, s_max = parse_tjm_range(max_sal if max_sal is not None else min_sal)
                tjm_min, tjm_max = s_min, s_max
                if tjm_max:
                    tjm_label = f"{tjm_min}-{tjm_max} €/j" if (tjm_min and tjm_min != tjm_max) else f"{tjm_max} €/j"
            else:
                vals = [int(v) for v in (min_sal, max_sal) if v is not None]
                if vals:
                    annual_salary = (
                        f"{min(vals)}-{max(vals)} €/an" if len(vals) > 1 and min(vals) != max(vals) else f"{vals[0]} €/an"
                    )

        # Fallback extraction du TJM dans la description si non renseigné dans budgetBrief
        if tjm_max is None:
            desc_label, desc_min, desc_max = extract_tjm_from_description(description)
            if desc_max is not None:
                tjm_label = desc_label or f"{desc_max} €/j"
                tjm_min = desc_min
                tjm_max = desc_max

        # Localisation
        loc_raw = raw_proj.get("location")
        location = "Non précisé"
        if isinstance(loc_raw, dict):
            location = str(
                loc_raw.get("fullNameFrench")
                or loc_raw.get("fullNameEnglish")
                or loc_raw.get("label")
                or "Non précisé"
            ).strip()
        elif isinstance(loc_raw, str) and loc_raw.strip():
            location = loc_raw.strip()

        # Télétravail
        remote_mode, remote_label = resolve_work_preferences(raw_proj.get("workPreferences"))

        # Durée & Démarrage
        duration, start_date = extract_duration_and_start(description)

        # Contrats
        raw_contracts = raw_proj.get("contractTypes") or []
        contracts: list[str] = []
        if isinstance(raw_contracts, list):
            for c in raw_contracts:
                c_str = str(c).strip()
                if c_str:
                    contracts.append(CONTRACT_LABELS.get(c_str.upper(), c_str))
        if not contracts:
            contracts = ["Freelance"]

        # Compétences (projectTypes + projectTypeSuggestions dédupliqués)
        skills: list[str] = []
        seen_skills: set[str] = set()
        for field_name in ("projectTypes", "projectTypeSuggestions", "skills"):
            items = raw_proj.get(field_name) or []
            if isinstance(items, list):
                for item in items:
                    val = item.get("name") if isinstance(item, dict) else str(item)
                    formatted = format_skill_name(str(val or ""))
                    if formatted and formatted.lower() not in seen_skills:
                        seen_skills.add(formatted.lower())
                        skills.append(formatted)

        published_at = str(raw_proj.get("publishedAt") or "").strip()

        return {
            "id": job_id,
            "source": "collective",
            "slug": slug,
            "title": title,
            "company": company,
            "tjm_label": tjm_label,
            "tjm_min": tjm_min,
            "tjm_max": tjm_max,
            "annual_salary": annual_salary,
            "location": location,
            "remote_mode": remote_mode,
            "remote_label": remote_label,
            "duration": duration,
            "start_date": start_date,
            "contracts": contracts,
            "skills": skills,
            "matched_queries": [query] if query else [],
            "published_at": published_at,
            "url": url,
            "description": description,
        }

    async def extract_dom_missions(self, page, query: str) -> list[dict]:
        """
        Fallback d'extraction DOM depuis les cartes `.job-line` si `__NEXT_DATA__` est indisponible.
        """
        try:
            raw_cards = await page.evaluate(
                """() => {
                const cards = Array.from(document.querySelectorAll(".job-line"));
                return cards.map(c => {
                    const linkEl = c.querySelector("a[href*='/jobs/']");
                    const href = linkEl ? (linkEl.href || linkEl.getAttribute("href") || "") : "";
                    const titleEl = c.querySelector("h2, h3");
                    const title = titleEl ? titleEl.innerText.trim() : "";
                    const companyEl = c.querySelector("p.chakra-text");
                    const company = companyEl ? companyEl.innerText.trim() : "Confidentiel";
                    const textLines = c.innerText.split("\\n").map(l => l.trim()).filter(Boolean);
                    return { href, title, company, textLines };
                });
            }"""
            )
        except Exception:
            return []

        missions: list[dict] = []
        for card in raw_cards or []:
            title = (card.get("title") or "").strip()
            href = (card.get("href") or "").strip()
            if not title or not href:
                continue
            full_url = f"{COLLECTIVE_BASE_URL}{href}" if href.startswith("/") else href
            slug = full_url.rstrip("/").split("/")[-1]
            lines = card.get("textLines") or []

            tjm_label = "Non précisé"
            tjm_min, tjm_max = None, None
            location = "Non précisé"
            remote_mode, remote_label = "none", REMOTE_LABELS["none"]

            for line in lines:
                if "€" in line and tjm_max is None:
                    t_min, t_max = parse_tjm_range(line)
                    if t_max:
                        tjm_min, tjm_max = t_min, t_max
                        tjm_label = f"{t_min}-{t_max} €/j" if (t_min and t_min != t_max) else f"{t_max} €/j"
                if any(w in line.lower() for w in ("france", "paris", "lyon", "lille", "marseille", "nantes", "bordeaux", "toulouse")):
                    location = line
                if line.lower() in ("hybride", "télétravail partiel"):
                    remote_mode, remote_label = "partial", REMOTE_LABELS["partial"]
                elif line.lower() in ("télétravail", "remote", "100% télétravail"):
                    remote_mode, remote_label = "full", REMOTE_LABELS["full"]

            missions.append(
                {
                    "id": slug,
                    "source": "collective",
                    "slug": slug,
                    "title": title,
                    "company": card.get("company") or "Confidentiel",
                    "tjm_label": tjm_label,
                    "tjm_min": tjm_min,
                    "tjm_max": tjm_max,
                    "annual_salary": None,
                    "location": location,
                    "remote_mode": remote_mode,
                    "remote_label": remote_label,
                    "duration": "Non précisée",
                    "start_date": "Non précisé",
                    "contracts": ["Freelance"],
                    "skills": [],
                    "matched_queries": [query] if query else [],
                    "published_at": "",
                    "url": full_url,
                    "description": "",
                }
            )
        return missions

    async def extract_page_missions(self, page, query: str) -> tuple[list[dict], int, int]:
        """
        Extrait les missions de la page courante depuis `__NEXT_DATA__` (avec fallback DOM).
        Retourne (missions_filtrées, total_items, raw_page_count).
        """
        missions: list[dict] = []
        total_items = 0
        raw_page_count = 0

        try:
            raw_next = await page.evaluate("() => document.getElementById('__NEXT_DATA__')?.textContent")
            if raw_next:
                data = json.loads(raw_next)
                queries = (
                    data.get("props", {})
                    .get("pageProps", {})
                    .get("dehydratedState", {})
                    .get("queries", [])
                )
                for q_obj in queries:
                    results = q_obj.get("state", {}).get("data", {}).get("results")
                    if isinstance(results, dict) and "projects" in results:
                        pagination = results.get("pagination") or {}
                        total_items = int(pagination.get("total") or 0)
                        projects = results.get("projects") or []
                        raw_page_count = len(projects)
                        for proj in projects:
                            norm = self.normalize_project(proj, query=query)
                            if norm:
                                missions.append(norm)
                        break
        except Exception as e:
            print(f"  [!] Avertissement lecture __NEXT_DATA__ Collective.work : {e}")

        if not missions and raw_page_count == 0:
            dom_missions = await self.extract_dom_missions(page, query=query)
            raw_page_count = len(dom_missions)
            total_items = raw_page_count
            missions = dom_missions

        # Filtrage géographique (ex: Île-de-France / Paris / France)
        if self.location:
            missions = [
                m
                for m in missions
                if matches_location(m.get("location", ""), self.location, m.get("remote_mode", "none"))
            ]

        # Filtrage TJM :
        # - Si strict_tjm est activé : exige tjm_max renseigné et >= min_tjm
        # - Sinon : conserve les offres sans TJM explicite mais écarte celles dont le TJM connu est < min_tjm
        if self.min_tjm > 0:
            if self.strict_tjm:
                missions = [
                    m for m in missions if (m["tjm_max"] is not None and m["tjm_max"] >= self.min_tjm)
                ]
            else:
                missions = [
                    m for m in missions if (m["tjm_max"] is None or m["tjm_max"] >= self.min_tjm)
                ]

        return missions, total_items, raw_page_count

    async def scrape_all(self) -> dict:
        """
        Parcourt toutes les requêtes et les pages configurées sur Collective.work,
        déduplique les missions, sauvegarde et exporte en SQLite, JSON et CSV via MissionStore.
        """
        started_at = datetime.datetime.now().isoformat(timespec="seconds")
        collected: dict[str, dict] = {}
        cookies_dismissed = False

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=self.headless)
            context = await browser.new_context(
                viewport={"width": 1440, "height": 900},
                locale="fr-FR",
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            page = await context.new_page()

            try:
                for query in self.queries:
                    print(
                        f"🔎 Recherche Collective.work : mot-clé='{query}' | "
                        f"TJM>={self.min_tjm}€ | lieu='{self.location or 'Tous'}'"
                    )
                    page_num = 1
                    total_pages = 1

                    while True:
                        url = self.build_search_url(query=query, page_num=page_num)
                        await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_sec * 1000)

                        if not cookies_dismissed:
                            await self.dismiss_cookies(page)
                            cookies_dismissed = True

                        page_missions, total_items, raw_page_count = await self.extract_page_missions(
                            page, query=query
                        )

                        if page_num == 1:
                            items_per_page = max(raw_page_count, 30)
                            total_pages = math.ceil(total_items / items_per_page) if total_items > 0 else 1
                            if self.max_pages > 0:
                                total_pages = min(total_pages, self.max_pages)
                            print(
                                f"   📊 {total_items} offre(s) trouvée(s) sur Collective.work "
                                f"({total_pages} page(s) max à parcourir)"
                            )

                        if raw_page_count == 0:
                            break

                        added_on_page = 0
                        for m in page_missions:
                            mid = m["id"]
                            if mid in collected:
                                existing_queries = collected[mid]["matched_queries"]
                                if query and query not in existing_queries:
                                    existing_queries.append(query)
                            else:
                                collected[mid] = m
                                added_on_page += 1

                        print(
                            f"   📄 Page {page_num}/{total_pages} : {len(page_missions)} retenue(s) "
                            f"({added_on_page} unique(s) ajoutée(s))"
                        )

                        if page_num >= total_pages:
                            break
                        page_num += 1
                        await page.wait_for_timeout(400)
            finally:
                await context.close()
                await browser.close()

        missions_list = list(collected.values())
        missions_list.sort(
            key=lambda x: (x.get("published_at") or "", x.get("tjm_max") or 0),
            reverse=True,
        )

        return self.store.save_and_export(
            missions_list,
            scraped_at=started_at,
            metadata_extra={
                "platform": "Collective.work",
                "queries": self.queries,
                "location": self.location,
                "min_tjm": self.min_tjm,
                "strict_tjm": self.strict_tjm,
            },
        )

    def start_monitoring(self, interval_minutes: int = 15, notify_whatsapp: bool = False) -> None:
        """Boucle de surveillance périodique pour détecter les nouvelles missions et mises à jour Collective.work."""
        run_count = 0
        try:
            while True:
                run_count += 1
                now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                print(f"\n[{now_str}] 🔄 Cycle de scraping Collective.work #{run_count}...")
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
                        f"🚀 *[Collective.work]* {len(new_missions)} nouvelle(s) mission(s) ({', '.join(self.queries)}) :"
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
            print("\n🛑 Arrêt du scrappeur Collective.work demandé par l'utilisateur.")
