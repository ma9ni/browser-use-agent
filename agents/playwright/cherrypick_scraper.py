"""
Playwright Agent: Cherry Pick Tech/IT Freelance Mission Scraper (0$ LLM).
Extrait l'intégralité des missions freelance depuis Cherry Pick (https://app.cherry-pick.io/ext/missions)
avec pagination, déduplication multi-requêtes et export automatique via MissionStore (SQLite, JSON et CSV).
"""

import asyncio
import datetime
import html
import math
import re
import time
from pathlib import Path

from playwright.async_api import async_playwright

from core.config import DATA_DIR
from core.mission_store import MissionStore
from core.notifier import send_whatsapp

CHERRYPICK_MISSIONS_URL = "https://app.cherry-pick.io/ext/missions"
CHERRYPICK_SEARCH_API_URL = "https://app.cherry-pick.io/api/mission/search"

# Coordonnées et noms de villes pour les alias de localisation Cherry Pick
LOCATION_COORDS: dict[str, tuple[str, float | None, float | None]] = {
    "ile-de-france": ("Paris", 48.8566, 2.3522),
    "idf": ("Paris", 48.8566, 2.3522),
    "paris": ("Paris", 48.8566, 2.3522),
    "lyon": ("Lyon", 45.7640, 4.8357),
    "toulouse": ("Toulouse", 43.6047, 1.4442),
    "nantes": ("Nantes", 47.2184, -1.5536),
    "bordeaux": ("Bordeaux", 44.8378, -0.5792),
    "lille": ("Lille", 50.6292, 3.0573),
    "marseille": ("Marseille", 43.2965, 5.3698),
    "france": ("", None, None),
    "all": ("", None, None),
    "": ("", None, None),
}

DISPLACEMENT_MAP: dict[str, tuple[str, str]] = {
    "only_remotely": ("full", "Télétravail complet (100%)"),
    "partially_remote": ("partial", "Télétravail partiel"),
    "partially_remote_1": ("partial", "Partiellement à distance : 1j/semaine dans les locaux"),
    "partially_remote_2": ("partial", "Partiellement à distance : 2j/semaine dans les locaux"),
    "partially_remote_3": ("partial", "Partiellement à distance : 3j/semaine dans les locaux"),
    "partially_remote_4": ("partial", "Partiellement à distance : 4j/semaine dans les locaux"),
    "office": ("none", "Dans les locaux uniquement"),
    "places": ("none", "Dans les locaux uniquement"),
    "unimportant": ("none", "Sur site / Non précisé"),
}


def resolve_location(loc: str) -> tuple[str, float | None, float | None]:
    """
    Convertit un alias de localisation ('ile-de-france', 'paris', 'lyon', 'all', ...)
    en tuple (city, latitude, longitude) attendu par l'API Cherry Pick.
    """
    cleaned = (loc or "").strip().lower()
    if cleaned in LOCATION_COORDS:
        return LOCATION_COORDS[cleaned]
    raw = (loc or "").strip()
    return (raw, None, None)


def parse_tjm_range(tjm_str: str | None) -> tuple[int | None, int | None]:
    """
    Extrait les bornes min et max d'un TJM textuel (ex: '550-650 €/j', '500€ par jour').
    Ignore les montants annuels (> 5000).
    Retourne (tjm_min, tjm_max).
    """
    if not tjm_str:
        return None, None
    numbers = [int(n) for n in re.findall(r"\d{3,5}", str(tjm_str)) if 150 <= int(n) <= 5000]
    if not numbers:
        return None, None
    if len(numbers) == 1:
        return numbers[0], numbers[0]
    return min(numbers), max(numbers)


def strip_html_tags(raw_html: str | None) -> str:
    """Nettoie les balises HTML (y compris <em> d'éclairage de recherche) et décode les entités."""
    if not raw_html:
        return ""
    text = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", str(raw_html), flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


class CherryPickScraper:
    """
    Scrappeur déterministe Playwright pour Cherry Pick (0€ de coût LLM).
    Récupère toutes les missions correspondant aux critères via l'API interne et/ou le DOM,
    les stocke en base SQLite et génère les fichiers d'export JSON et CSV via MissionStore.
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
        self.city, self.city_lat, self.city_lon = resolve_location(location)
        self.location = self.city or "France"
        self.min_tjm = min_tjm
        self.max_pages = max_pages
        self.strict_tjm = strict_tjm
        self.headless = headless
        self.timeout_sec = timeout_sec
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self.store = MissionStore("cherrypick", output_dir=self.output_dir)
        self.db_path = self.store.db_path
        self.json_path = self.store.json_path
        self.csv_path = self.store.csv_path

    def build_search_payload(self, query: str, page_num: int = 1) -> dict:
        """Construit le payload JSON pour POST /api/mission/search sur Cherry Pick."""
        payload: dict = {
            "title": (query or "").strip(),
            "only_in_title": False,
            "start_date": None,
            "maximum_rate": None,
            "mission_type": "short",
            "minimum_rate_strict": bool(self.strict_tjm and self.min_tjm > 0),
            "favorites": False,
            "applied": False,
            "requested": False,
            "status": "published",
            "city": self.city,
            "city_latitude": self.city_lat,
            "city_longitude": self.city_lon,
            "fields_of_activity": [],
            "displacement": [],
            "work_time": [],
            "company_size": [],
            "categories": [],
            "skills_strict": True,
            "referer_user_id": None,
            "assigned_to_me": False,
            "color_tag": None,
            "skills": [],
            "page": max(1, page_num),
            "sort": "relevance",
        }
        if self.min_tjm > 0:
            payload["minimum_rate"] = self.min_tjm
        return payload

    async def dismiss_cookies(self, page) -> None:
        """Ferme la modale de cookies Cherry Pick (ngb-modal-window) si elle est affichée."""
        try:
            btn = page.locator(
                "ngb-modal-window button.btn_main, button:has-text('Oui, j’accepte'), button:has-text('Accepter')"
            ).first
            if await btn.is_visible(timeout=2000):
                await btn.click(timeout=2000)
                await page.wait_for_timeout(300)
        except Exception:
            pass

    def normalize_api_mission(self, raw_job: dict, query: str) -> dict | None:
        """Normalise un objet mission issu de l'API Cherry Pick (/api/mission/search)."""
        if not isinstance(raw_job, dict):
            return None

        raw_id = raw_job.get("id") or raw_job.get("reference_number") or raw_job.get("slug")
        if not raw_id:
            return None
        job_id = str(raw_id).strip()

        slug = str(raw_job.get("slug") or "").strip()
        title = strip_html_tags(str(raw_job.get("name") or "")).replace("\n", " ").strip()
        if not title:
            return None

        # Entreprise
        company = "Cherry Pick"
        if isinstance(raw_job.get("company"), dict):
            comp_name = strip_html_tags(str(raw_job["company"].get("name") or "")).strip()
            if comp_name:
                company = comp_name

        # TJM & Salaire annuel
        min_rate_raw = raw_job.get("minimum_rate")
        max_rate_raw = raw_job.get("maximum_rate")
        mission_type = str(raw_job.get("mission_type") or "short").lower()
        depending_exp = bool(raw_job.get("is_rates_depending_experience"))

        tjm_min: int | None = None
        tjm_max: int | None = None
        tjm_label = "Non précisé"
        annual_salary: str | None = None

        parsed_rates: list[int] = []
        for val in (min_rate_raw, max_rate_raw):
            if val is not None and str(val).strip().isdigit():
                parsed_rates.append(int(str(val).strip()))

        if parsed_rates:
            r_min, r_max = min(parsed_rates), max(parsed_rates)
            if r_max > 5000 or mission_type == "permanent":
                if r_min == r_max:
                    annual_salary = f"{r_min} €/an"
                else:
                    annual_salary = f"{r_min}-{r_max} €/an"
            else:
                tjm_min, tjm_max = r_min, r_max
                suffix = " (À partir de)" if depending_exp else ""
                if tjm_min == tjm_max:
                    tjm_label = f"{tjm_min} €/j{suffix}"
                else:
                    tjm_label = f"{tjm_min}-{tjm_max} €/j{suffix}"

        # Localisation
        city_clean = strip_html_tags(str(raw_job.get("city") or "")).replace("\n", " ").strip()
        postal_code = str(raw_job.get("postal_code") or "").strip()
        country_name = ""
        if isinstance(raw_job.get("country"), dict):
            country_name = strip_html_tags(str(raw_job["country"].get("name") or "")).strip()

        if city_clean and postal_code:
            location = f"{city_clean} ({postal_code})"
        elif city_clean and country_name:
            location = f"{city_clean}, {country_name}"
        elif city_clean:
            location = city_clean
        elif country_name:
            location = country_name
        else:
            location = "Non précisé"

        # Télétravail / Déplacement
        displacement_code = str(raw_job.get("displacement") or "unimportant").strip()
        remote_mode, remote_label = DISPLACEMENT_MAP.get(
            displacement_code,
            ("partial" if "remote" in displacement_code else "none", "Sur site / Non précisé"),
        )

        # Durée & Date de démarrage
        dur_val = raw_job.get("duration")
        if dur_val is not None and str(dur_val).strip() != "":
            duration = f"{dur_val} mois"
        else:
            duration = "Non précisée"

        raw_start = str(raw_job.get("start_date") or "").strip()
        if raw_start:
            start_date = raw_start.split("T")[0]
        else:
            start_date = "Non précisé"

        # Contrats
        contracts: list[str] = []
        if mission_type == "short":
            contracts.append("Freelance")
        elif mission_type == "permanent":
            contracts.append("CDI")
        if isinstance(raw_job.get("contract_type"), dict):
            ct_name = str(raw_job["contract_type"].get("name") or "").strip()
            if ct_name and ct_name not in contracts:
                contracts.append(ct_name)
        if not contracts:
            contracts = ["Freelance"]

        # Compétences
        skills: list[str] = []
        skills_raw = raw_job.get("skills") or []
        if isinstance(skills_raw, list):
            for s in skills_raw:
                if isinstance(s, dict) and s.get("name"):
                    s_name = strip_html_tags(str(s["name"])).replace("\n", " ").strip()
                    if s_name:
                        skills.append(s_name)
                elif isinstance(s, str) and s.strip():
                    skills.append(strip_html_tags(s).strip())

        # URL & Description
        full_url = f"{CHERRYPICK_MISSIONS_URL}/{slug}" if slug else CHERRYPICK_MISSIONS_URL
        description = strip_html_tags(raw_job.get("description"))
        published_at = str(raw_job.get("created_at") or raw_job.get("updated_at") or "").strip()

        return {
            "id": job_id,
            "source": "cherrypick",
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
            "url": full_url,
            "description": description,
        }

    async def extract_dom_missions(self, page, query: str) -> list[dict]:
        """
        Fallback DOM : extrait les cartes de mission directement depuis le DOM Angular
        si l'appel API direct venait à échouer.
        """
        try:
            raw_cards = await page.evaluate(
                """() => {
                const cards = Array.from(document.querySelectorAll("div.search__block"));
                return cards.map(c => {
                    const linkEl = c.querySelector("a.missions-title");
                    if (!linkEl) return null;
                    const href = linkEl.getAttribute("href") || "";
                    const title = linkEl.innerText.trim();
                    const rateEl = c.querySelector("mission-rates");
                    const rateText = rateEl ? rateEl.innerText.replace(/\\s+/g, " ").trim() : "Non précisé";
                    const skillsEl = c.querySelector("short-skills");
                    const skillsText = skillsEl ? skillsEl.innerText.trim() : "";
                    const remoteEl = c.querySelector(".icon-car");
                    const remoteText = remoteEl ? remoteEl.innerText.trim() : "Sur site / Non précisé";
                    const refEl = c.querySelector(".mission-reference-number");
                    const refText = refEl ? refEl.innerText.replace("REF :", "").trim() : "";
                    const dateEl = c.querySelector("mission-manage-date");
                    const dateText = dateEl ? dateEl.innerText.replace(/\\s+/g, " ").trim() : "";
                    return { href, title, rateText, skillsText, remoteText, refText, dateText };
                }).filter(Boolean);
            }"""
            )
        except Exception:
            return []

        missions: list[dict] = []
        for card in raw_cards or []:
            href = card.get("href") or ""
            slug = href.rstrip("/").split("/")[-1] if href else ""
            # Extraire l'ID numérique depuis le slug s'il existe (ex: ...-6888-6af580dc09010)
            id_match = re.search(r"-(\d+)-[0-9a-f]{8,}$", slug)
            job_id = id_match.group(1) if id_match else (card.get("refText") or slug)
            if not job_id:
                continue

            tjm_label = card.get("rateText") or "Non précisé"
            tjm_min, tjm_max = parse_tjm_range(tjm_label)
            skills = [s.strip() for s in (card.get("skillsText") or "").split("/") if s.strip()]
            remote_label = card.get("remoteText") or "Sur site / Non précisé"
            remote_lower = remote_label.lower()
            if "seulement à distance" in remote_lower or "100%" in remote_lower:
                remote_mode = "full"
            elif "partiellement" in remote_lower:
                remote_mode = "partial"
            else:
                remote_mode = "none"

            pub_match = re.search(r"Publiée\s*:\s*(\d{2}/\d{2}/\d{4})", card.get("dateText") or "")
            published_at = ""
            if pub_match:
                d_str = pub_match.group(1)
                parts = d_str.split("/")
                if len(parts) == 3:
                    published_at = f"{parts[2]}-{parts[1]}-{parts[0]}"

            missions.append(
                {
                    "id": str(job_id),
                    "source": "cherrypick",
                    "slug": slug,
                    "title": card.get("title") or "",
                    "company": "Cherry Pick",
                    "tjm_label": tjm_label,
                    "tjm_min": tjm_min,
                    "tjm_max": tjm_max,
                    "annual_salary": None,
                    "location": self.location,
                    "remote_mode": remote_mode,
                    "remote_label": remote_label,
                    "duration": "Non précisée",
                    "start_date": "Non précisé",
                    "contracts": ["Freelance"],
                    "skills": skills,
                    "matched_queries": [query] if query else [],
                    "published_at": published_at,
                    "url": f"https://app.cherry-pick.io{href}" if href.startswith("/") else CHERRYPICK_MISSIONS_URL,
                    "description": "",
                }
            )
        return missions

    async def fetch_page_missions(self, page, query: str, page_num: int = 1) -> tuple[list[dict], int, int]:
        """
        Interroge l'API Cherry Pick (/api/mission/search) depuis le contexte navigateur Playwright
        pour récupérer une page de résultats. Utilise le DOM en fallback si nécessaire.
        Retourne (missions_normalisees, total_items, last_page).
        """
        payload = self.build_search_payload(query=query, page_num=page_num)
        missions: list[dict] = []
        total_items = 0
        last_page = 1

        try:
            api_res = await page.evaluate(
                """async ([url, bodyPayload]) => {
                    const resp = await fetch(url, {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json",
                            "Accept": "application/json"
                        },
                        body: JSON.stringify(bodyPayload)
                    });
                    if (!resp.ok) {
                        return { ok: false, status: resp.status };
                    }
                    const data = await resp.json();
                    return { ok: true, data };
                }""",
                [CHERRYPICK_SEARCH_API_URL, payload],
            )
            if api_res and api_res.get("ok") and isinstance(api_res.get("data"), dict):
                body = api_res["data"]
                meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
                total_items = int(meta.get("total") or 0)
                last_page = int(meta.get("last_page") or 1)
                raw_list = body.get("data") if isinstance(body.get("data"), list) else []
                for item in raw_list:
                    norm = self.normalize_api_mission(item, query=query)
                    if norm:
                        missions.append(norm)
        except Exception as e:
            print(f"  [!] Avertissement appel API Cherry Pick : {e}")

        # Fallback DOM sur la première page si l'API n'a rien retourné
        if not missions and page_num == 1 and total_items == 0:
            dom_missions = await self.extract_dom_missions(page, query=query)
            if dom_missions:
                missions = dom_missions
                total_items = len(dom_missions)
                last_page = 1

        # Filtrage strict du TJM côté client si demandé
        if self.strict_tjm and self.min_tjm > 0:
            missions = [
                m
                for m in missions
                if (m["tjm_max"] is not None and m["tjm_max"] >= self.min_tjm)
            ]

        return missions, total_items, last_page

    async def scrape_all(self) -> dict:
        """
        Parcourt toutes les requêtes et les pages configurées sur Cherry Pick,
        déduplique les missions, et sauvegarde/exporte via MissionStore (SQLite, JSON, CSV).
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
                await page.goto(
                    CHERRYPICK_MISSIONS_URL,
                    wait_until="domcontentloaded",
                    timeout=self.timeout_sec * 1000,
                )
                await self.dismiss_cookies(page)

                for query in self.queries:
                    print(
                        f"🔎 Recherche Cherry Pick : mot-clé='{query}' | TJM>={self.min_tjm}€ | "
                        f"lieu='{self.location or 'Tous'}'"
                    )
                    page_num = 1
                    total_pages = 1

                    while True:
                        page_missions, total_items, api_last_page = await self.fetch_page_missions(
                            page, query=query, page_num=page_num
                        )

                        if page_num == 1:
                            total_pages = max(1, api_last_page)
                            if self.max_pages > 0:
                                total_pages = min(total_pages, self.max_pages)
                            print(
                                f"   📊 {total_items} offre(s) trouvée(s) "
                                f"({total_pages} page(s) à parcourir)"
                            )

                        if not page_missions and page_num >= total_pages:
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
                print(f"\n[{now_str}] 🔄 Cycle de scraping Cherry Pick #{run_count}...")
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
                        f"🍒 *[Cherry Pick]* {len(new_missions)} nouvelle(s) mission(s) ({', '.join(self.queries)}) :"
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
            print("\n🛑 Arrêt du scrappeur Cherry Pick demandé par l'utilisateur.")
