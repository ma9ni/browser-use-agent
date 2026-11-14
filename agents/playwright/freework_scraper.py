"""
Playwright Agent: Free-Work Tech/IT Freelance Mission Scraper (0$ LLM).
Extrait l'intégralité des missions freelance depuis Free-Work avec pagination,
déduplication multi-requêtes et export automatique en SQLite, JSON et CSV.
"""

import asyncio
import csv
import datetime
import html
import json
import math
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlencode

from playwright.async_api import async_playwright

from core.config import DATA_DIR, FREEWORK_JOBS_URL
from core.mission_store import MissionStore
from core.notifier import send_whatsapp

# Alias pratiques pour les localisations Free-Work
LOCATION_ALIASES = {
    "ile-de-france": "fr~ile-de-france~~",
    "idf": "fr~ile-de-france~~",
    "paris": "fr~ile-de-france~paris~",
    "lyon": "fr~auvergne-rhone-alpes~lyon~",
    "toulouse": "fr~occitanie~toulouse~",
    "nantes": "fr~pays-de-la-loire~nantes~",
    "bordeaux": "fr~nouvelle-aquitaine~bordeaux~",
    "lille": "fr~hauts-de-france~lille~",
    "marseille": "fr~provence-alpes-cote-d-azur~marseille~",
    "france": "fr~~~",
    "all": "",
}

REMOTE_LABELS = {
    "full": "Télétravail complet (100%)",
    "partial": "Télétravail partiel",
    "none": "Sur site / Non précisé",
}

DURATION_PERIOD_LABELS = {
    "day": "jour(s)",
    "month": "mois",
    "year": "an(s)",
}


def resolve_location(loc: str) -> str:
    """Convertit un alias de localisation ('idf', 'paris', ...) au format Free-Work."""
    cleaned = (loc or "").strip().lower()
    if cleaned in LOCATION_ALIASES:
        return LOCATION_ALIASES[cleaned]
    return loc.strip()


def parse_tjm_range(tjm_str: str | None) -> tuple[int | None, int | None]:
    """
    Extrait les bornes min et max d'un TJM textuel (ex: '600-650 €', '700 €⁄j').
    Retourne (tjm_min, tjm_max).
    """
    if not tjm_str:
        return None, None
    numbers = [int(n) for n in re.findall(r"\d{3,4}", str(tjm_str))]
    if not numbers:
        return None, None
    if len(numbers) == 1:
        return numbers[0], numbers[0]
    return min(numbers), max(numbers)


def strip_html_tags(raw_html: str | None) -> str:
    """Nettoie les balises HTML d'une description et décode les entités HTML."""
    if not raw_html:
        return ""
    text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", raw_html, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


def unflatten_nuxt(arr: list, idx: int, depth: int = 0):
    """
    Décompresse récursivement le format de sérialisation 'devalue' de Nuxt 3
    présent dans la balise <script id="__NUXT_DATA__">.
    """
    if depth > 7 or not isinstance(idx, int) or idx < 0 or idx >= len(arr):
        return idx
    val = arr[idx]
    if isinstance(val, (str, int, float, bool)) or val is None:
        return val
    if isinstance(val, list):
        if len(val) == 2 and isinstance(val[0], str) and val[0] in (
            "Reactive",
            "ShallowReactive",
            "Ref",
            "EmptyRef",
            "Set",
        ):
            return unflatten_nuxt(arr, val[1], depth + 1)
        return [unflatten_nuxt(arr, i, depth + 1) for i in val]
    if isinstance(val, dict):
        return {k: unflatten_nuxt(arr, v, depth + 1) for k, v in val.items()}
    return val


class FreeWorkScraper:
    """
    Scrappeur déterministe Playwright pour Free-Work (0€ de coût LLM).
    Récupère toutes les missions correspondant aux critères, les stocke en base
    SQLite et génère les fichiers d'export JSON et CSV.
    """

    def __init__(
        self,
        queries: list[str] | None = None,
        location: str = "ile-de-france",
        contracts: str = "contractor",
        min_tjm: int = 550,
        remote: str = "",
        sort: str = "date",
        max_pages: int = 10,
        strict_tjm: bool = False,
        headless: bool = True,
        timeout_sec: int = 30,
        output_dir: Path | str = DATA_DIR,
    ):
        self.queries = queries or ["SRE", "DevOps"]
        self.location = resolve_location(location)
        self.contracts = contracts
        self.min_tjm = min_tjm
        self.remote = remote.strip()
        self.sort = sort.strip()
        self.max_pages = max_pages
        self.strict_tjm = strict_tjm
        self.headless = headless
        self.timeout_sec = timeout_sec
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self.db_path = self.output_dir / "freelanceflow.db"
        self.json_path = self.output_dir / "freework_missions.json"
        self.csv_path = self.output_dir / "freework_missions.csv"

        self._init_db()

    def _init_db(self) -> None:
        """Initialise les tables SQLite locales pour stocker, dédupliquer et historiser les missions."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS missions (
                    id TEXT PRIMARY KEY,
                    slug TEXT,
                    title TEXT,
                    company TEXT,
                    tjm_label TEXT,
                    tjm_min INTEGER,
                    tjm_max INTEGER,
                    annual_salary TEXT,
                    location TEXT,
                    remote_mode TEXT,
                    remote_label TEXT,
                    duration TEXT,
                    start_date TEXT,
                    contracts TEXT,
                    skills TEXT,
                    matched_queries TEXT,
                    published_at TEXT,
                    url TEXT,
                    description TEXT,
                    first_seen_at TEXT,
                    last_seen_at TEXT,
                    update_count INTEGER DEFAULT 0,
                    changes_history TEXT DEFAULT '[]'
                )
                """
            )
            # Migration douce si la base existait déjà sans update_count / changes_history
            existing_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(missions)").fetchall()
            }
            if "update_count" not in existing_cols:
                conn.execute("ALTER TABLE missions ADD COLUMN update_count INTEGER DEFAULT 0")
            if "changes_history" not in existing_cols:
                conn.execute("ALTER TABLE missions ADD COLUMN changes_history TEXT DEFAULT '[]'")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mission_changes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL,
                    detected_at TEXT NOT NULL,
                    field_name TEXT NOT NULL,
                    old_value TEXT,
                    new_value TEXT
                )
                """
            )
            conn.commit()

    def build_search_url(self, query: str, page_num: int = 1) -> str:
        """Construit l'URL de recherche Free-Work avec tous les filtres actifs."""
        params: dict[str, str | int] = {}
        if query.strip():
            params["query"] = query.strip()
        if self.contracts:
            params["contracts"] = self.contracts
        if self.location:
            params["locations"] = self.location
        if self.min_tjm > 0:
            params["min_daily_rate"] = self.min_tjm
        if self.remote:
            params["remote"] = self.remote
        if self.sort:
            params["sort"] = self.sort
        if page_num > 1:
            params["page"] = page_num
        return f"{FREEWORK_JOBS_URL}?{urlencode(params)}"

    async def dismiss_cookies(self, page) -> None:
        """Ferme le bandeau de cookies Didomi s'il est affiché."""
        try:
            btn = page.locator("#didomi-notice-agree-button, button:has-text('Accepter & Fermer')").first
            if await btn.is_visible(timeout=1500):
                await btn.click(timeout=2000)
                await page.wait_for_timeout(300)
        except Exception:
            pass

    async def extract_dom_metadata(self, page) -> dict[str, dict]:
        """
        Extrait depuis le DOM les métadonnées complémentaires des cartes (comme la date de démarrage)
        et sert également de fallback si __NUXT_DATA__ n'est pas présent.
        Indexé par le chemin relatif ou l'URL complète de l'offre.
        """
        try:
            items = await page.evaluate(
                """() => {
                const cards = Array.from(document.querySelectorAll("div.mb-4.hidden.lg\\\\:block"));
                const results = {};
                for (const c of cards) {
                    const titleEl = c.querySelector("h2 a[href*='/job-mission/']");
                    if (!titleEl) continue;
                    const href = titleEl.getAttribute("href") || "";
                    const fullUrl = titleEl.href || "";
                    const title = titleEl.innerText.trim();
                    const companyEl = c.querySelector(".font-bold");
                    const company = companyEl ? companyEl.innerText.trim() : "";
                    const descEl = c.querySelector(".line-clamp-4");
                    const shortDesc = descEl ? descEl.innerText.trim() : "";
                    const timeEl = c.querySelector("time");
                    const published = timeEl ? timeEl.innerText.trim() : "";
                    const contracts = Array.from(c.querySelectorAll(".bg-contractor, .bg-worker"))
                        .map(t => t.innerText.trim());
                    const skills = Array.from(c.querySelectorAll("[id^='tags-'] span.tag"))
                        .map(t => t.innerText.trim())
                        .filter(s => !s.startsWith("+"));

                    const meta = {};
                    const rightCol = c.querySelector("a.lg\\\\:w-64");
                    if (rightCol) {
                        const blocks = Array.from(rightCol.querySelectorAll("div.flex-none"));
                        for (const b of blocks) {
                            const labelEl = b.querySelector("span.uppercase");
                            const valEl = b.querySelector("span.text-sm");
                            if (labelEl && valEl) {
                                meta[labelEl.innerText.trim().toUpperCase()] = valEl.innerText.trim();
                            }
                        }
                    }
                    results[href] = { title, fullUrl, company, shortDesc, published, contracts, skills, meta };
                }
                return results;
            }"""
            )
            return items or {}
        except Exception:
            return {}

    def normalize_nuxt_job(self, raw_job: dict, dom_map: dict[str, dict], query: str) -> dict | None:
        """Normalise un objet job issu de __NUXT_DATA__ et l'enrichit avec le DOM."""
        if not isinstance(raw_job, dict):
            return None

        card_props = raw_job.get("cardProps") if isinstance(raw_job.get("cardProps"), dict) else {}
        card_alt = raw_job.get("cardAltProps") if isinstance(raw_job.get("cardAltProps"), dict) else {}

        job_id = str(raw_job.get("id") or card_props.get("id") or "")
        slug = str(raw_job.get("slug") or "")
        title = str(raw_job.get("title") or card_props.get("title") or "").strip()
        if not title:
            return None

        rel_url = str(card_props.get("to") or card_alt.get("to") or "")
        if not rel_url and slug:
            job_cat = raw_job.get("job", {}).get("slug", "mission") if isinstance(raw_job.get("job"), dict) else "mission"
            rel_url = f"/fr/tech-it/job-mission/{job_cat}/{slug}"
        full_url = f"https://www.free-work.com{rel_url}" if rel_url.startswith("/") else rel_url

        if not job_id:
            job_id = slug or full_url

        dom_info = dom_map.get(rel_url, {})
        dom_meta = dom_info.get("meta", {})

        # Entreprise
        company = ""
        if isinstance(raw_job.get("company"), dict):
            company = str(raw_job["company"].get("name") or "")
        if not company:
            company = str(card_alt.get("companyName") or dom_info.get("company") or "Confidentiel")

        # TJM & Salaire
        tjm_label = str(
            raw_job.get("dailySalary")
            or card_props.get("dailyRate")
            or dom_meta.get("TJM")
            or "Non précisé"
        ).replace("\xa0", " ").strip()
        tjm_min, tjm_max = parse_tjm_range(tjm_label)

        annual_salary = raw_job.get("annualSalary") or card_props.get("salary") or dom_meta.get("SALAIRE")
        annual_salary_str = str(annual_salary).replace("\xa0", " ").strip() if annual_salary else None

        # Localisation & Télétravail
        location = ""
        if isinstance(raw_job.get("location"), dict):
            location = str(raw_job["location"].get("label") or "")
        if not location:
            location = str(card_props.get("location") or dom_meta.get("LIEU") or "Non précisé")

        remote_mode = str(raw_job.get("remoteMode") or card_props.get("remoteMode") or "none")
        remote_label = dom_meta.get("TÉLÉTRAVAIL") or REMOTE_LABELS.get(remote_mode, remote_mode)

        # Durée & Démarrage
        dur_val = raw_job.get("durationValue") or card_props.get("duration")
        dur_period = str(raw_job.get("durationPeriod") or card_props.get("durationPeriod") or "")
        if dur_val:
            period_fr = DURATION_PERIOD_LABELS.get(dur_period, dur_period)
            duration = f"{dur_val} {period_fr}".strip()
        else:
            duration = dom_meta.get("DURÉE") or "Non précisée"

        start_date = dom_meta.get("DÉMARRAGE") or "Non précisé"

        # Compétences (toutes les compétences présentes dans Nuxt)
        skills_raw = raw_job.get("skills") or card_props.get("skills") or []
        skills: list[str] = []
        if isinstance(skills_raw, list):
            for s in skills_raw:
                if isinstance(s, dict) and s.get("name"):
                    skills.append(str(s["name"]).strip())
                elif isinstance(s, str):
                    skills.append(s.strip())
        if not skills and dom_info.get("skills"):
            skills = list(dom_info["skills"])

        # Contrats
        contracts_raw = raw_job.get("contracts") or card_props.get("contracts") or []
        contracts = [str(c) for c in contracts_raw] if isinstance(contracts_raw, list) else ["contractor"]

        # Description complète
        description = str(card_props.get("description") or "").strip()
        if not description:
            description = strip_html_tags(str(raw_job.get("description") or ""))
        if not description:
            description = str(dom_info.get("shortDesc") or "")

        published_at = str(raw_job.get("publishedAt") or card_props.get("publishedAt") or dom_info.get("published") or "")

        return {
            "id": job_id,
            "slug": slug,
            "title": title,
            "company": company,
            "tjm_label": tjm_label,
            "tjm_min": tjm_min,
            "tjm_max": tjm_max,
            "annual_salary": annual_salary_str,
            "location": location,
            "remote_mode": remote_mode,
            "remote_label": remote_label,
            "duration": duration,
            "start_date": start_date,
            "contracts": contracts,
            "skills": skills,
            "matched_queries": [query] if query else [],
            "published_at": published_at,
            "url": full_url,
            "description": description,
        }

    async def extract_page_missions(self, page, query: str) -> tuple[list[dict], int]:
        """
        Extrait toutes les missions de la page courante ainsi que le nombre total de résultats.
        Retourne (liste_missions, total_items).
        """
        dom_map = await self.extract_dom_metadata(page)
        missions: list[dict] = []
        total_items = 0

        try:
            raw_nuxt = await page.evaluate("() => document.getElementById('__NUXT_DATA__')?.textContent")
            if raw_nuxt:
                arr = json.loads(raw_nuxt)
                for idx, item in enumerate(arr):
                    if isinstance(item, dict) and "totalItems" in item and "jobs" in item:
                        payload = unflatten_nuxt(arr, idx)
                        total_items = int(payload.get("totalItems") or 0)
                        raw_jobs = payload.get("jobs") or []
                        for rj in raw_jobs:
                            norm = self.normalize_nuxt_job(rj, dom_map, query)
                            if norm:
                                missions.append(norm)
                        break
        except Exception as e:
            print(f"  [!] Avertissement lecture __NUXT_DATA__ : {e}")

        # Fallback DOM pur si __NUXT_DATA__ n'a rien retourné
        if not missions and dom_map:
            for rel_url, info in dom_map.items():
                meta = info.get("meta", {})
                tjm_label = meta.get("TJM", "Non précisé").replace("\xa0", " ")
                tjm_min, tjm_max = parse_tjm_range(tjm_label)
                slug = rel_url.rstrip("/").split("/")[-1]
                missions.append(
                    {
                        "id": slug or rel_url,
                        "slug": slug,
                        "title": info.get("title", ""),
                        "company": info.get("company", "Confidentiel"),
                        "tjm_label": tjm_label,
                        "tjm_min": tjm_min,
                        "tjm_max": tjm_max,
                        "annual_salary": meta.get("SALAIRE"),
                        "location": meta.get("LIEU", "Non précisé"),
                        "remote_mode": "partial" if "partiel" in meta.get("TÉLÉTRAVAIL", "").lower() else "none",
                        "remote_label": meta.get("TÉLÉTRAVAIL", "Sur site / Non précisé"),
                        "duration": meta.get("DURÉE", "Non précisée"),
                        "start_date": meta.get("DÉMARRAGE", "Non précisé"),
                        "contracts": info.get("contracts", ["Freelance"]),
                        "skills": info.get("skills", []),
                        "matched_queries": [query] if query else [],
                        "published_at": info.get("published", ""),
                        "url": info.get("fullUrl", f"https://www.free-work.com{rel_url}"),
                        "description": info.get("shortDesc", ""),
                    }
                )
            total_items = len(missions)

        # Filtrage strict du TJM côté client si demandé
        if self.strict_tjm and self.min_tjm > 0:
            missions = [
                m
                for m in missions
                if (m["tjm_max"] is not None and m["tjm_max"] >= self.min_tjm)
            ]

        return missions, total_items

    async def scrape_all(self) -> dict:
        """
        Parcourt toutes les requêtes et toutes les pages configurées, déduplique les missions,
        met à jour la base SQLite et exporte en JSON + CSV.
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
                    print(f"🔎 Recherche Free-Work : mot-clé='{query}' | TJM>={self.min_tjm}€ | lieu='{self.location or 'Tous'}'")
                    page_num = 1
                    total_pages = 1

                    while True:
                        url = self.build_search_url(query=query, page_num=page_num)
                        await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_sec * 1000)

                        if not cookies_dismissed:
                            await self.dismiss_cookies(page)
                            cookies_dismissed = True

                        page_missions, total_items = await self.extract_page_missions(page, query=query)

                        if page_num == 1:
                            items_per_page = max(len(page_missions), 16)
                            total_pages = math.ceil(total_items / items_per_page) if total_items > 0 else 1
                            if self.max_pages > 0:
                                total_pages = min(total_pages, self.max_pages)
                            print(f"   📊 {total_items} offre(s) trouvée(s) ({total_pages} page(s) à parcourir)")

                        if not page_missions:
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
                        await page.wait_for_timeout(400)
            finally:
                await context.close()
                await browser.close()

        missions_list = list(collected.values())
        # Tri par date de publication décroissante puis par TJM max décroissant
        missions_list.sort(
            key=lambda x: (x.get("published_at") or "", x.get("tjm_max") or 0),
            reverse=True,
        )

        new_missions, updated_missions = self.save_to_sqlite(missions_list, scraped_at=started_at)

        return {
            "success": True,
            "scraped_at": started_at,
            "total_scraped": len(missions_list),
            "new_missions_count": len(new_missions),
            "updated_missions_count": len(updated_missions),
            "new_missions": new_missions,
            "updated_missions": updated_missions,
            "missions": missions_list,
            "db_path": str(self.db_path),
            "json_path": str(self.json_path),
            "csv_path": str(self.csv_path),
        }

    def save_to_sqlite(self, missions: list[dict], scraped_at: str) -> tuple[list[dict], list[dict]]:
        """
        Insère ou met à jour les missions dans la base SQLite en détectant et historisant
        toute modification (ex: changement de TJM de 550€ à 650€, télétravail, durée...).
        Retourne (new_missions, updated_missions).
        """
        tracked_fields = [
            "title",
            "company",
            "tjm_label",
            "tjm_min",
            "tjm_max",
            "annual_salary",
            "location",
            "remote_label",
            "duration",
            "start_date",
        ]
        new_missions: list[dict] = []
        updated_missions: list[dict] = []

        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM missions")
            existing_rows = {str(row["id"]): dict(row) for row in cursor.fetchall()}

            for m in missions:
                mid = str(m["id"])
                prev = existing_rows.get(mid)
                is_new = prev is None

                if is_new:
                    first_seen = scraped_at
                    update_count = 0
                    history: list[dict] = []
                    m["status"] = "new"
                    m["is_new"] = True
                    m["is_updated"] = False
                    m["last_changes"] = {}
                    new_missions.append(m)
                else:
                    first_seen = prev.get("first_seen_at") or scraped_at
                    update_count = int(prev.get("update_count") or 0)
                    try:
                        history = json.loads(prev.get("changes_history") or "[]")
                    except Exception:
                        history = []

                    # Fusionner les matched_queries précédentes et actuelles
                    try:
                        prev_queries = json.loads(prev.get("matched_queries") or "[]")
                    except Exception:
                        prev_queries = []
                    merged_queries = list(dict.fromkeys(prev_queries + m.get("matched_queries", [])))
                    m["matched_queries"] = merged_queries

                    # Comparer les champs surveillés pour détecter une mise à jour
                    field_diffs: dict[str, dict] = {}
                    for field in tracked_fields:
                        old_val = prev.get(field)
                        new_val = m.get(field)
                        if (old_val or None) != (new_val or None):
                            field_diffs[field] = {"old": old_val, "new": new_val}
                            cursor.execute(
                                """
                                INSERT INTO mission_changes (
                                    mission_id, detected_at, field_name, old_value, new_value
                                ) VALUES (?, ?, ?, ?, ?)
                                """,
                                (
                                    mid,
                                    scraped_at,
                                    field,
                                    str(old_val) if old_val is not None else None,
                                    str(new_val) if new_val is not None else None,
                                ),
                            )

                    if field_diffs:
                        update_count += 1
                        history.append({"detected_at": scraped_at, "changes": field_diffs})
                        m["status"] = "updated"
                        m["is_new"] = False
                        m["is_updated"] = True
                        m["last_changes"] = field_diffs
                        updated_missions.append(m)
                    else:
                        m["status"] = "unchanged"
                        m["is_new"] = False
                        m["is_updated"] = False
                        m["last_changes"] = {}

                m["first_seen_at"] = first_seen
                m["last_seen_at"] = scraped_at
                m["update_count"] = update_count
                m["changes_history"] = history

                cursor.execute(
                    """
                    INSERT OR REPLACE INTO missions (
                        id, slug, title, company, tjm_label, tjm_min, tjm_max,
                        annual_salary, location, remote_mode, remote_label,
                        duration, start_date, contracts, skills, matched_queries,
                        published_at, url, description, first_seen_at, last_seen_at,
                        update_count, changes_history
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        m.get("slug", ""),
                        m.get("title", ""),
                        m.get("company", ""),
                        m.get("tjm_label", ""),
                        m.get("tjm_min"),
                        m.get("tjm_max"),
                        m.get("annual_salary"),
                        m.get("location", ""),
                        m.get("remote_mode", ""),
                        m.get("remote_label", ""),
                        m.get("duration", ""),
                        m.get("start_date", ""),
                        json.dumps(m.get("contracts", []), ensure_ascii=False),
                        json.dumps(m.get("skills", []), ensure_ascii=False),
                        json.dumps(m.get("matched_queries", []), ensure_ascii=False),
                        m.get("published_at", ""),
                        m.get("url", ""),
                        m.get("description", ""),
                        first_seen,
                        scraped_at,
                        update_count,
                        json.dumps(history, ensure_ascii=False),
                    ),
                )
            conn.commit()
        return new_missions, updated_missions

    def export_json(
        self,
        missions: list[dict],
        new_count: int,
        scraped_at: str,
        updated_count: int = 0,
    ) -> None:
        """Exporte toutes les missions collectées dans un fichier JSON structuré avec leur historique."""
        payload = {
            "metadata": {
                "source": "Free-Work",
                "scraped_at": scraped_at,
                "queries": self.queries,
                "location": self.location,
                "min_tjm": self.min_tjm,
                "strict_tjm": self.strict_tjm,
                "total_missions": len(missions),
                "new_missions_count": new_count,
                "updated_missions_count": updated_count,
            },
            "missions": missions,
        }
        with open(self.json_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)

    def export_csv(self, missions: list[dict]) -> None:
        """Exporte toutes les missions dans un fichier CSV (UTF-8 avec BOM pour Excel/LibreOffice)."""
        fieldnames = [
            "id",
            "status",
            "title",
            "company",
            "tjm_min",
            "tjm_max",
            "tjm_label",
            "location",
            "remote_label",
            "duration",
            "start_date",
            "published_at",
            "first_seen_at",
            "last_seen_at",
            "update_count",
            "changes_history",
            "matched_queries",
            "skills",
            "url",
            "description",
        ]
        with open(self.csv_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for m in missions:
                writer.writerow(
                    {
                        "id": m.get("id", ""),
                        "status": m.get("status", "unchanged"),
                        "title": m.get("title", ""),
                        "company": m.get("company", ""),
                        "tjm_min": m.get("tjm_min") if m.get("tjm_min") is not None else "",
                        "tjm_max": m.get("tjm_max") if m.get("tjm_max") is not None else "",
                        "tjm_label": m.get("tjm_label", ""),
                        "location": m.get("location", ""),
                        "remote_label": m.get("remote_label", ""),
                        "duration": m.get("duration", ""),
                        "start_date": m.get("start_date", ""),
                        "published_at": m.get("published_at", ""),
                        "first_seen_at": m.get("first_seen_at", ""),
                        "last_seen_at": m.get("last_seen_at", ""),
                        "update_count": m.get("update_count", 0),
                        "changes_history": json.dumps(m.get("changes_history", []), ensure_ascii=False),
                        "matched_queries": ", ".join(m.get("matched_queries", [])),
                        "skills": ", ".join(m.get("skills", [])),
                        "url": m.get("url", ""),
                        "description": (m.get("description") or "").replace("\n", " "),
                    }
                )

    def start_monitoring(self, interval_minutes: int = 60, notify_whatsapp: bool = False) -> None:
        """Boucle de surveillance périodique pour détecter les nouvelles missions et les mises à jour."""
        run_count = 0
        try:
            while True:
                run_count += 1
                now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                print(f"\n[{now_str}] 🔄 Cycle de scraping Free-Work #{run_count}...")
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
                        f"🚀 *[Free-Work]* {len(new_missions)} nouvelle(s) mission(s) ({', '.join(self.queries)}) :"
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
            print("\n🛑 Arrêt du scrappeur Free-Work demandé par l'utilisateur.")
