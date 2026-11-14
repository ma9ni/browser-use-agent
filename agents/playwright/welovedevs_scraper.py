"""
Playwright Agent: WeLoveDevs Tech/IT Job & Freelance Mission Scraper (0€ LLM).
Extrait les offres depuis WeLoveDevs (https://welovedevs.com/app/jobs) via Playwright
(requêtes API Algolia search.welovedevs.com/poc + fallback DOM), avec pagination,
déduplication multi-requêtes et stockage unifié via MissionStore (SQLite, JSON, CSV).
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

WELOVEDEVS_JOBS_URL = "https://welovedevs.com/app/jobs"
WELOVEDEVS_SEARCH_API_URL = "https://search.welovedevs.com/poc"
HITS_PER_PAGE = 12

LOCATION_ALIASES = {
    "ile-de-france": "Paris, Île-de-France, France",
    "idf": "Paris, Île-de-France, France",
    "paris": "Paris, France",
    "lyon": "Lyon, France",
    "toulouse": "Toulouse, France",
    "nantes": "Nantes, France",
    "bordeaux": "Bordeaux, France",
    "lille": "Lille, France",
    "marseille": "Marseille, France",
    "france": "France",
    "all": "",
}

REMOTE_MODE_MAP = {
    "fulltime": "full",
    "full": "full",
    "hybrid": "partial",
    "partial": "partial",
    "regular": "partial",
    "occasional": "partial",
    "no": "none",
    "none": "none",
}

REMOTE_LABELS = {
    "full": "Télétravail complet (100%)",
    "partial": "Télétravail partiel",
    "none": "Sur site / Non précisé",
}


def resolve_location(loc: str) -> str:
    """Convertit un alias de localisation ('idf', 'paris', ...) en libellé WeLoveDevs."""
    cleaned = (loc or "").strip().lower()
    if cleaned in LOCATION_ALIASES:
        return LOCATION_ALIASES[cleaned]
    return (loc or "").strip()


def parse_tjm_range(tjm_str: str | None) -> tuple[int | None, int | None]:
    """
    Extrait les bornes min et max d'un TJM textuel (ex: '600-650 €', '700 €/j').
    Retourne (tjm_min, tjm_max). Ignore les montants hors plage réaliste de TJM (150..2500).
    """
    if not tjm_str:
        return None, None
    numbers = [
        int(n)
        for n in re.findall(r"\b(\d{3,4})\b", str(tjm_str))
        if 150 <= int(n) <= 2500
    ]
    if not numbers:
        return None, None
    if len(numbers) == 1:
        return numbers[0], numbers[0]
    return min(numbers), max(numbers)


def extract_tjm_from_text(text: str | None) -> tuple[str | None, int | None, int | None]:
    """
    Recherche une mention explicite de TJM dans une description (ex: 'TJM : 600€', '550 - 650 €/j').
    Retourne (tjm_label, tjm_min, tjm_max) ou (None, None, None).
    """
    if not text:
        return None, None, None
    patterns = [
        r"(?:TJM|tarif\s+journalier)[^0-9\n]{0,20}(\d{3,4})(?:\s*[-à/]\s*(\d{3,4}))?\s*€",
        r"(\d{3,4})(?:\s*[-à]\s*(\d{3,4}))?\s*€\s*/\s*(?:j|jour|day)",
    ]
    for pat in patterns:
        match = re.search(pat, text, flags=re.IGNORECASE)
        if match:
            n1 = int(match.group(1))
            n2 = int(match.group(2)) if match.group(2) else n1
            if 150 <= n1 <= 2500 and 150 <= n2 <= 2500:
                low, high = min(n1, n2), max(n1, n2)
                label = f"{low}-{high} €/j" if low != high else f"{low} €/j"
                return label, low, high
    return None, None, None


def strip_html_tags(raw_html: str | None) -> str:
    """Nettoie les balises HTML/Markdown basiques et décode les entités HTML."""
    if not raw_html:
        return ""
    text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", str(raw_html), flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


def format_timestamp_iso(ts_val: int | float | str | None) -> str:
    """Convertit un timestamp ms/s WeLoveDevs en date ISO 8601."""
    if ts_val is None or ts_val == "":
        return ""
    if isinstance(ts_val, str):
        if not ts_val.isdigit():
            return ts_val.strip()
        ts_val = int(ts_val)
    if isinstance(ts_val, (int, float)):
        if ts_val <= 0:
            return ""
        # Les timestamps WeLoveDevs sont en millisecondes
        sec = ts_val / 1000.0 if ts_val > 10_000_000_000 else float(ts_val)
        try:
            dt = datetime.datetime.fromtimestamp(sec, tz=datetime.timezone.utc)
            return dt.isoformat(timespec="seconds")
        except Exception:
            return ""
    return ""


class WeLoveDevsScraper:
    """
    Scrappeur déterministe Playwright pour WeLoveDevs (0€ de coût LLM).
    Récupère les offres correspondant aux critères via Playwright et les stocke
    via MissionStore dans SQLite, JSON et CSV.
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

        self.store = MissionStore("welovedevs", output_dir=self.output_dir)
        self.db_path = self.store.db_path
        self.json_path = self.store.json_path
        self.csv_path = self.store.csv_path

    def build_search_url(self, query: str, page_num: int = 1) -> str:
        """Construit l'URL de recherche WeLoveDevs."""
        params: dict[str, str | int] = {}
        if query and query.strip():
            params["query"] = query.strip()
        if page_num > 1:
            params["page"] = page_num
        if not params:
            return WELOVEDEVS_JOBS_URL
        return f"{WELOVEDEVS_JOBS_URL}?{urlencode(params)}"

    def normalize_hit(self, hit: dict, query: str) -> dict | None:
        """Normalise un objet offre issu de l'API Algolia WeLoveDevs."""
        if not isinstance(hit, dict):
            return None

        title = str(hit.get("title") or "").strip()
        if not title or title.lower() == "spontaneous_application":
            return None

        contract_types_raw = hit.get("contractTypes")
        contracts: list[str] = []
        if isinstance(contract_types_raw, list):
            contracts = [
                str(c).strip()
                for c in contract_types_raw
                if str(c).strip() and str(c).strip() != "spontaneousApplications"
            ]
        details = hit.get("details") if isinstance(hit.get("details"), dict) else {}
        if not contracts and isinstance(details.get("contracts"), dict):
            contracts = [
                str(k)
                for k, v in details["contracts"].items()
                if v and str(k) != "spontaneousApplications"
            ]
        if not contracts:
            # Si l'offre est uniquement une candidature spontanée, on l'ignore
            if isinstance(contract_types_raw, list) and "spontaneousApplications" in contract_types_raw:
                return None
            contracts = ["permanent"]

        slug = str(hit.get("seoAlias") or "").strip()
        raw_id = str(hit.get("id") or hit.get("objectID") or slug or "").strip()
        if not raw_id:
            return None
        if not slug:
            slug = raw_id

        url = f"{WELOVEDEVS_JOBS_URL}?jobId={slug}"

        small_company = hit.get("smallCompany") if isinstance(hit.get("smallCompany"), dict) else {}
        company = str(small_company.get("companyName") or "Confidentiel").strip()

        # Localisation
        places = hit.get("formattedPlaces")
        if isinstance(places, list) and places:
            location = ", ".join(str(p).strip() for p in places if str(p).strip())
        else:
            location = "Non précisé"

        # Télétravail
        remote_policy = details.get("remotePolicy") if isinstance(details.get("remotePolicy"), dict) else {}
        freq = str(remote_policy.get("frequency") or "none").strip()
        remote_mode = REMOTE_MODE_MAP.get(freq.lower(), "none")
        days_per_week = remote_policy.get("daysPerWeek")
        if remote_mode == "full":
            remote_label = REMOTE_LABELS["full"]
        elif remote_mode == "partial":
            if days_per_week:
                remote_label = f"Télétravail hybride ({days_per_week}j/sem)"
            else:
                remote_label = "Télétravail hybride"
        else:
            remote_label = REMOTE_LABELS["none"]

        # Description
        description_raw = (
            hit.get("mdDescription")
            or hit.get("rawDescription")
            or hit.get("descriptionPreview")
            or ""
        )
        description = strip_html_tags(str(description_raw))

        # Salaire & TJM
        salary = details.get("salary") if isinstance(details.get("salary"), dict) else {}
        currency = str(salary.get("currency") or "€").strip()
        recurrence = str(salary.get("recurrence") or "year").strip().lower()
        sal_min = salary.get("min")
        sal_max = salary.get("max") or salary.get("maxPerYear")

        tjm_label = "Non précisé"
        tjm_min: int | None = None
        tjm_max: int | None = None
        annual_salary: str | None = None

        if recurrence in ("day", "daily") and (sal_min or sal_max):
            low = int(sal_min or sal_max)
            high = int(sal_max or sal_min)
            low, high = min(low, high), max(low, high)
            tjm_min, tjm_max = low, high
            tjm_label = f"{low}-{high} {currency}/j" if low != high else f"{low} {currency}/j"
        elif sal_min or sal_max:
            low = int(sal_min) if sal_min else 0
            high = int(sal_max) if sal_max else low
            # Si les montants sont directement exprimés en TJM (ex: 500 - 700) et contrat freelance
            if "freelance" in contracts and 150 <= max(low, high) <= 2000 and low >= 150:
                tjm_min, tjm_max = min(low, high), max(low, high)
                tjm_label = f"{tjm_min}-{tjm_max} {currency}/j" if tjm_min != tjm_max else f"{tjm_min} {currency}/j"
            else:
                if low > 0 and high > 0 and low != high:
                    annual_salary = f"{low}k{currency} - {high}k{currency}/an"
                elif high > 0:
                    annual_salary = f"{high}k{currency}/an"
                elif low > 0:
                    annual_salary = f"{low}k{currency}/an"

        if tjm_min is None:
            desc_label, desc_min, desc_max = extract_tjm_from_text(description)
            if desc_label and desc_min is not None:
                tjm_label, tjm_min, tjm_max = desc_label, desc_min, desc_max

        # Compétences
        skills_raw = hit.get("skillsList") or []
        skills: list[str] = []
        if isinstance(skills_raw, list):
            for s in skills_raw:
                if isinstance(s, dict) and s.get("name"):
                    skills.append(str(s["name"]).strip())
                elif isinstance(s, str) and s.strip():
                    skills.append(s.strip())

        published_at = format_timestamp_iso(
            hit.get("publishDate") or hit.get("lastUpdate") or hit.get("createdAt")
        )

        return {
            "id": raw_id,
            "source": "welovedevs",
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
            "duration": "Non précisée",
            "start_date": "Non précisé",
            "contracts": contracts,
            "skills": skills,
            "matched_queries": [query] if query else [],
            "published_at": published_at,
            "url": url,
            "description": description,
        }

    async def fetch_algolia_page(self, page, query: str, page_num: int = 1) -> tuple[list[dict], int]:
        """
        Interroge l'endpoint Algolia de WeLoveDevs (search.welovedevs.com/poc) depuis
        le contexte navigateur Playwright et normalise les résultats.
        """
        algolia_page = max(page_num - 1, 0)
        payload = [
            {
                "indexName": "public_jobs",
                "params": {
                    "aroundPrecision": 20000,
                    "clickAnalytics": True,
                    "facets": [
                        "contractTypes",
                        "details.professionId",
                        "details.remotePolicy.frequency",
                        "details.requiredExperience",
                        "details.salary.maxPerYear",
                        "smallCompany.companyType",
                    ],
                    "highlightPostTag": "__/ais-highlight__",
                    "highlightPreTag": "__ais-highlight__",
                    "hitsPerPage": HITS_PER_PAGE,
                    "maxValuesPerFacet": 100,
                    "page": algolia_page,
                    "query": query.strip() if query else "",
                },
            }
        ]
        data = await page.evaluate(
            """async ({ apiUrl, bodyPayload }) => {
                const resp = await fetch(apiUrl, {
                    method: "POST",
                    headers: { "Content-Type": "text/plain;charset=UTF-8" },
                    body: JSON.stringify(bodyPayload)
                });
                if (!resp.ok) {
                    throw new Error("HTTP " + resp.status);
                }
                return await resp.json();
            }""",
            {"apiUrl": WELOVEDEVS_SEARCH_API_URL, "bodyPayload": payload},
        )
        results = data.get("results") if isinstance(data, dict) else []
        if not results or not isinstance(results[0], dict):
            return [], 0

        first_res = results[0]
        total_items = int(first_res.get("nbHits") or 0)
        raw_hits = first_res.get("hits") or []
        missions: list[dict] = []
        for hit in raw_hits:
            norm = self.normalize_hit(hit, query=query)
            if norm:
                missions.append(norm)
        return missions, total_items

    async def extract_dom_missions(self, page, query: str) -> list[dict]:
        """
        Fallback d'extraction DOM directe depuis les cartes d'offres WeLoveDevs
        si l'API de recherche ne répond pas.
        """
        try:
            raw_cards = await page.evaluate(
                """() => {
                const container = document.querySelector("div.flex.flex-col.w-full.gap-1.overflow-x-unset");
                if (!container) return [];
                return Array.from(container.children).map((card, idx) => {
                    const textLines = (card.innerText || "")
                        .split("\\n")
                        .map(l => l.trim())
                        .filter(Boolean);
                    const skills = Array.from(card.querySelectorAll(".sc-place-tag span"))
                        .map(s => s.innerText.trim())
                        .filter(Boolean);
                    return { idx, textLines, skills };
                });
            }"""
            )
        except Exception:
            return []

        missions: list[dict] = []
        for c in raw_cards or []:
            lines = c.get("textLines") or []
            if len(lines) < 2:
                continue
            title = lines[0]
            company = lines[1] if len(lines) > 1 else "Confidentiel"
            slug = re.sub(r"[^a-z0-9]+", "-", f"{title}-{company}".lower()).strip("-")
            if not slug:
                continue

            joined = " | ".join(lines)
            tjm_label = "Non précisé"
            tjm_min, tjm_max = parse_tjm_range(joined)
            if tjm_min is not None:
                tjm_label = f"{tjm_min}-{tjm_max} €/j" if tjm_min != tjm_max else f"{tjm_min} €/j"

            sal_match = re.search(r"(\d+k€(?:\s*➞\s*\d+k€)?/an)", joined)
            annual_salary = sal_match.group(1).replace("➞", "-") if sal_match else None

            location = lines[3] if len(lines) > 3 else "Non précisé"
            remote_mode = "partial" if "hybride" in joined.lower() else ("full" if "100%" in joined.lower() else "none")
            remote_label = REMOTE_LABELS.get(remote_mode, "Sur site / Non précisé")

            missions.append(
                {
                    "id": slug,
                    "source": "welovedevs",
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
                    "duration": "Non précisée",
                    "start_date": "Non précisé",
                    "contracts": ["freelance"] if "freelance" in joined.lower() else ["permanent"],
                    "skills": c.get("skills") or [],
                    "matched_queries": [query] if query else [],
                    "published_at": "",
                    "url": f"{WELOVEDEVS_JOBS_URL}?jobId={slug}",
                    "description": joined,
                }
            )
        return missions

    async def extract_page_missions(self, page, query: str, page_num: int = 1) -> tuple[list[dict], int]:
        """
        Extrait les missions d'une page de résultats WeLoveDevs (API Algolia + fallback DOM)
        et applique le filtre strict_tjm si activé.
        """
        missions: list[dict] = []
        total_items = 0

        try:
            missions, total_items = await self.fetch_algolia_page(page, query=query, page_num=page_num)
        except Exception as e:
            print(f"  [!] Avertissement API WeLoveDevs (fallback DOM activé) : {e}")

        if not missions:
            dom_missions = await self.extract_dom_missions(page, query=query)
            if dom_missions:
                missions = dom_missions
                total_items = len(dom_missions)

        if self.strict_tjm and self.min_tjm > 0:
            missions = [
                m
                for m in missions
                if (m.get("tjm_max") is not None and m["tjm_max"] >= self.min_tjm)
            ]

        return missions, total_items

    async def scrape_all(self) -> dict:
        """
        Parcourt toutes les requêtes et les pages configurées sur WeLoveDevs,
        déduplique les missions et persiste via MissionStore (SQLite + JSON + CSV).
        """
        started_at = datetime.datetime.now().isoformat(timespec="seconds")
        collected: dict[str, dict] = {}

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
                        f"🔎 Recherche WeLoveDevs : mot-clé='{query}' | "
                        f"TJM>={self.min_tjm}€ (strict={self.strict_tjm}) | lieu='{self.location or 'Tous'}'"
                    )
                    page_num = 1
                    total_pages = 1

                    # Chargement initial de la page de recherche WeLoveDevs
                    initial_url = self.build_search_url(query=query, page_num=1)
                    await page.goto(
                        initial_url,
                        wait_until="domcontentloaded",
                        timeout=self.timeout_sec * 1000,
                    )

                    while True:
                        if page_num > 1:
                            url = self.build_search_url(query=query, page_num=page_num)
                            await page.goto(
                                url,
                                wait_until="domcontentloaded",
                                timeout=self.timeout_sec * 1000,
                            )

                        page_missions, total_items = await self.extract_page_missions(
                            page, query=query, page_num=page_num
                        )

                        if page_num == 1:
                            total_pages = (
                                math.ceil(total_items / HITS_PER_PAGE) if total_items > 0 else 1
                            )
                            if self.max_pages > 0:
                                total_pages = min(total_pages, self.max_pages)
                            print(
                                f"   📊 {total_items} offre(s) trouvée(s) "
                                f"({total_pages} page(s) à parcourir)"
                            )

                        if not page_missions and total_items == 0:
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
                            f"   📄 Page {page_num}/{total_pages} : {len(page_missions)} extraite(s) "
                            f"({added_on_page} unique(s) ajoutée(s))"
                        )

                        if page_num >= total_pages:
                            break
                        page_num += 1
                        await page.wait_for_timeout(300)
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
                "queries": self.queries,
                "location": self.location,
                "min_tjm": self.min_tjm,
                "strict_tjm": self.strict_tjm,
            },
        )

    def start_monitoring(self, interval_minutes: int = 15, notify_whatsapp: bool = False) -> None:
        """Boucle de surveillance périodique pour détecter les nouvelles missions et les mises à jour."""
        run_count = 0
        try:
            while True:
                run_count += 1
                now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                print(f"\n[{now_str}] 🔄 Cycle de scraping WeLoveDevs #{run_count}...")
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
                        f"🚀 *[WeLoveDevs]* {len(new_missions)} nouvelle(s) mission(s) ({', '.join(self.queries)}) :"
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
            print("\n🛑 Arrêt du scrappeur WeLoveDevs demandé par l'utilisateur.")
