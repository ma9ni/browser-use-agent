"""
Playwright Agent: LeHibou Tech/IT Freelance Mission Scraper (0$ LLM).
Extrait les missions freelance depuis LeHibou (https://www.lehibou.com/recherche/annonces)
avec pagination, déduplication multi-requêtes et export automatique en SQLite, JSON et CSV
via MissionStore("lehibou").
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

LEHIBOU_SEARCH_URL = "https://www.lehibou.com/recherche/annonces"
LEHIBOU_BASE_URL = "https://www.lehibou.com"

LOCATION_ALIASES = {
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
}

REMOTE_LABELS = {
    "full": "Télétravail complet (100%)",
    "partial": "Télétravail partiel",
    "none": "Sur site / Non précisé",
}


def resolve_location(loc: str) -> str:
    """Convertit un alias de localisation ('idf', 'paris', ...) au format LeHibou."""
    cleaned = (loc or "").strip().lower()
    if cleaned in LOCATION_ALIASES:
        return LOCATION_ALIASES[cleaned]
    return (loc or "").strip()


def parse_tjm_range(tjm_str: str | int | float | None) -> tuple[int | None, int | None]:
    """
    Extrait les bornes min et max d'un TJM textuel ou numérique
    (ex: '600-650 €', '700 €/j', 650).
    Retourne (tjm_min, tjm_max).
    """
    if tjm_str is None:
        return None, None
    if isinstance(tjm_str, (int, float)):
        val = int(tjm_str)
        return (val, val) if val > 0 else (None, None)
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
    text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", str(raw_html), flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines)


def infer_remote_info(raw_value: str | bool | dict | None) -> tuple[str, str]:
    """Déduit (remote_mode, remote_label) à partir d'une valeur brute API ou DOM."""
    if isinstance(raw_value, bool):
        mode = "partial" if raw_value else "none"
        return mode, REMOTE_LABELS[mode]
    if isinstance(raw_value, dict):
        raw_value = (
            raw_value.get("label")
            or raw_value.get("title")
            or raw_value.get("name")
            or raw_value.get("mode")
            or ""
        )
    text = str(raw_value or "").strip()
    low = text.lower()
    if not low:
        return "none", REMOTE_LABELS["none"]
    if any(k in low for k in ("100%", "full", "complet", "total")):
        return "full", text if "télétravail" in low or "remote" in low else REMOTE_LABELS["full"]
    if any(k in low for k in ("partiel", "hybride", "hybrid", "remote", "télétravail", "teletravail", "oui")):
        return "partial", text if len(text) > 3 else REMOTE_LABELS["partial"]
    return "none", text if len(text) > 3 else REMOTE_LABELS["none"]


class LeHibouScraper:
    """
    Scrappeur déterministe Playwright pour LeHibou (0€ de coût LLM).
    Récupère les missions correspondant aux critères, les stocke en base
    SQLite et génère les fichiers d'export JSON et CSV via MissionStore.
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
        self.location = resolve_location(location)
        self.min_tjm = min_tjm
        self.max_pages = max_pages
        self.strict_tjm = strict_tjm
        self.headless = headless
        self.timeout_sec = timeout_sec
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self.store = MissionStore("lehibou", output_dir=self.output_dir)
        self.db_path = self.store.db_path
        self.json_path = self.store.json_path
        self.csv_path = self.store.csv_path

    def build_search_url(self, query: str, page_num: int = 1) -> str:
        """Construit l'URL de recherche LeHibou avec les filtres actifs."""
        params: dict[str, str | int] = {}
        if query and query.strip():
            params["keywords"] = query.strip()
        if self.location:
            params["location"] = self.location
        if self.min_tjm > 0:
            params["minPrice"] = self.min_tjm
        if page_num > 1:
            params["page"] = page_num
        if not params:
            return LEHIBOU_SEARCH_URL
        return f"{LEHIBOU_SEARCH_URL}?{urlencode(params)}"

    async def dismiss_cookies(self, page) -> None:
        """Ferme le bandeau de cookies CookieYes s'il est affiché."""
        try:
            btn = page.locator(
                "button.cky-btn-accept, button:has-text('Accepter tout'), button:has-text('Tout accepter')"
            ).first
            if await btn.is_visible(timeout=1500):
                await btn.click(timeout=2000)
                await page.wait_for_timeout(300)
        except Exception:
            pass

    async def is_antibot_challenged(self, page, response=None) -> bool:
        """
        Vérifie si la page est bloquée par un challenge anti-bot (ex: Cloudflare Turnstile).
        Conformément aux règles de sécurité, le scrappeur ne tente jamais de contourner
        ou résoudre un CAPTCHA/challenge et s'arrête proprement.
        """
        try:
            if response is not None:
                headers = {k.lower(): v for k, v in (response.headers or {}).items()}
                if headers.get("cf-mitigated") == "challenge":
                    return True
            title = (await page.title() or "").strip().lower()
            if "just a moment" in title or "un instant" in title or "attention required" in title:
                return True
        except Exception:
            pass
        return False

    def normalize_api_mission(self, raw: dict, query: str) -> dict | None:
        """Normalise un objet mission issu de l'API LeHibou (/api/search/mission/list ou Nuxt state)."""
        if not isinstance(raw, dict):
            return None

        title = str(
            raw.get("title")
            or raw.get("name")
            or raw.get("jobTitle")
            or raw.get("position")
            or ""
        ).strip()
        if not title:
            return None

        raw_id = (
            raw.get("id")
            or raw.get("_id")
            or raw.get("uuid")
            or raw.get("reference")
            or raw.get("slug")
            or ""
        )
        slug = str(raw.get("slug") or raw.get("reference") or raw_id or "").strip()
        if not slug:
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        mission_id = str(raw_id or slug)

        # Entreprise / Client
        company_raw = raw.get("company") or raw.get("client") or raw.get("organization") or raw.get("account")
        if isinstance(company_raw, dict):
            company = str(
                company_raw.get("name")
                or company_raw.get("title")
                or company_raw.get("sector")
                or "Client LeHibou"
            ).strip()
        elif isinstance(company_raw, str) and company_raw.strip():
            company = company_raw.strip()
        else:
            company = str(raw.get("companyName") or raw.get("sector") or "Client LeHibou").strip()

        # TJM
        tjm_min_raw = raw.get("minPrice") or raw.get("dailyRateMin") or raw.get("tjmMin") or raw.get("priceMin")
        tjm_max_raw = raw.get("maxPrice") or raw.get("dailyRateMax") or raw.get("tjmMax") or raw.get("priceMax")
        tjm_single = raw.get("price") or raw.get("dailyRate") or raw.get("tjm") or raw.get("averageDailyRate")

        tjm_min: int | None = None
        tjm_max: int | None = None
        tjm_label = str(raw.get("priceLabel") or raw.get("tjmLabel") or "").strip()

        if tjm_min_raw is not None or tjm_max_raw is not None:
            tjm_min, _ = parse_tjm_range(tjm_min_raw if tjm_min_raw is not None else tjm_max_raw)
            _, tjm_max = parse_tjm_range(tjm_max_raw if tjm_max_raw is not None else tjm_min_raw)
            if not tjm_label:
                if tjm_min and tjm_max and tjm_min != tjm_max:
                    tjm_label = f"{tjm_min}-{tjm_max} €/j"
                elif tjm_max or tjm_min:
                    tjm_label = f"{tjm_max or tjm_min} €/j"
        elif tjm_single is not None:
            tjm_min, tjm_max = parse_tjm_range(tjm_single)
            if not tjm_label and tjm_max:
                tjm_label = f"{tjm_min}-{tjm_max} €/j" if (tjm_min and tjm_min != tjm_max) else f"{tjm_max} €/j"
        elif tjm_label:
            tjm_min, tjm_max = parse_tjm_range(tjm_label)

        if not tjm_label:
            tjm_label = "Non précisé"

        # Salaire annuel
        annual_salary = raw.get("annualSalary") or raw.get("salary")
        annual_salary_str = str(annual_salary).strip() if annual_salary else None

        # Localisation
        loc_raw = raw.get("location") or raw.get("address") or raw.get("city") or raw.get("place")
        if isinstance(loc_raw, dict):
            parts = [
                str(loc_raw.get(k) or "").strip()
                for k in ("city", "department", "region", "country", "label", "title")
            ]
            parts = [p for p in dict.fromkeys(parts) if p]
            location = ", ".join(parts) or "Non précisé"
        elif isinstance(loc_raw, list):
            location = ", ".join(str(x).strip() for x in loc_raw if str(x).strip()) or "Non précisé"
        elif isinstance(loc_raw, str) and loc_raw.strip():
            location = loc_raw.strip()
        else:
            location = self.location or "Non précisé"

        # Télétravail
        remote_raw = (
            raw.get("remote")
            or raw.get("remoteWork")
            or raw.get("remoteMode")
            or raw.get("telework")
            or raw.get("workMode")
        )
        remote_mode, remote_label = infer_remote_info(remote_raw)

        # Durée & démarrage
        dur_raw = raw.get("duration") or raw.get("missionDuration") or raw.get("length")
        if isinstance(dur_raw, dict):
            val = dur_raw.get("value") or dur_raw.get("count") or ""
            unit = dur_raw.get("unit") or dur_raw.get("period") or "mois"
            duration = f"{val} {unit}".strip() if val else "Non précisée"
        elif isinstance(dur_raw, (int, float)):
            duration = f"{int(dur_raw)} mois"
        elif isinstance(dur_raw, str) and dur_raw.strip():
            duration = dur_raw.strip()
        else:
            duration = "Non précisée"

        start_date = str(
            raw.get("startDate")
            or raw.get("start_date")
            or raw.get("availability")
            or raw.get("startingDate")
            or "Non précisé"
        ).strip()

        # Compétences
        skills_raw = raw.get("skills") or raw.get("tags") or raw.get("keywords") or raw.get("competences") or []
        skills: list[str] = []
        if isinstance(skills_raw, list):
            for s in skills_raw:
                if isinstance(s, dict):
                    lbl = s.get("name") or s.get("title") or s.get("label")
                    if lbl:
                        skills.append(str(lbl).strip())
                elif isinstance(s, str) and s.strip():
                    skills.append(s.strip())
        elif isinstance(skills_raw, str) and skills_raw.strip():
            skills = [s.strip() for s in skills_raw.split(",") if s.strip()]

        # Contrats
        contracts_raw = raw.get("contracts") or raw.get("contractType") or ["Freelance"]
        if isinstance(contracts_raw, list):
            contracts = [str(c).strip() for c in contracts_raw if str(c).strip()] or ["Freelance"]
        elif isinstance(contracts_raw, str) and contracts_raw.strip():
            contracts = [contracts_raw.strip()]
        else:
            contracts = ["Freelance"]

        # URL
        rel_url = str(raw.get("url") or raw.get("path") or raw.get("link") or "").strip()
        if not rel_url:
            rel_url = f"/annonce/{slug}" if slug else "/recherche/annonces"
        full_url = f"{LEHIBOU_BASE_URL}{rel_url}" if rel_url.startswith("/") else rel_url

        # Description & date de publication
        description = strip_html_tags(
            raw.get("description") or raw.get("content") or raw.get("summary") or raw.get("excerpt") or ""
        )
        published_at = str(
            raw.get("publishedAt")
            or raw.get("createdAt")
            or raw.get("updatedAt")
            or raw.get("publicationDate")
            or ""
        ).strip()

        return {
            "id": mission_id,
            "source": "lehibou",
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

    async def extract_dom_cards(self, page, query: str) -> list[dict]:
        """Extrait les cartes de mission directement depuis le DOM (.mission-card ou liens d'annonces)."""
        try:
            raw_cards = await page.evaluate(
                """() => {
                const selectors = [
                    ".mission-card",
                    "[data-testid*='mission']",
                    "article.mission",
                    "a[href*='/annonce/'], a[href*='/mission/']"
                ];
                let elements = [];
                for (const sel of selectors) {
                    const found = Array.from(document.querySelectorAll(sel));
                    if (found.length > 0) {
                        elements = found;
                        break;
                    }
                }
                return elements.map((el, idx) => {
                    const linkEl = el.tagName === "A" ? el : el.querySelector("a[href]");
                    const href = linkEl ? (linkEl.getAttribute("href") || linkEl.href || "") : "";
                    const titleEl = el.querySelector("h1, h2, h3, h4, [class*='title']");
                    const title = titleEl ? (titleEl.textContent || "").trim() : "";
                    const companyEl = el.querySelector("[class*='company'], [class*='client'], [class*='sector']");
                    const company = companyEl ? (companyEl.textContent || "").trim() : "";
                    const descEl = el.querySelector("p, [class*='desc'], [class*='content']");
                    const description = descEl ? (descEl.textContent || "").trim() : "";
                    const skills = Array.from(el.querySelectorAll("[class*='tag'], [class*='skill'], [class*='badge'], [class*='chip']"))
                        .map(t => (t.textContent || "").trim())
                        .filter(Boolean);
                    const fullText = (el.textContent || "").replace(/\\s+/g, " ").trim();
                    return { idx, href, title, company, description, skills, fullText };
                });
            }"""
            )
        except Exception:
            raw_cards = []

        missions: list[dict] = []
        for card in raw_cards or []:
            norm = self.normalize_dom_card(card, query=query)
            if norm:
                missions.append(norm)
        return missions

    def normalize_dom_card(self, card: dict, query: str) -> dict | None:
        """Normalise un dictionnaire extrait d'une carte DOM `.mission-card`."""
        if not isinstance(card, dict):
            return None
        title = str(card.get("title") or "").strip()
        full_text = str(card.get("fullText") or "").strip()
        if not title and not full_text:
            return None
        if not title:
            title = full_text[:80]

        href = str(card.get("href") or "").strip()
        slug = href.rstrip("/").split("/")[-1] if href else re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        mission_id = slug or f"lehibou-{card.get('idx', 0)}"
        full_url = (
            f"{LEHIBOU_BASE_URL}{href}"
            if href.startswith("/")
            else (href if href.startswith("http") else f"{LEHIBOU_SEARCH_URL}#{mission_id}")
        )

        # Recherche d'un TJM dans le texte de la carte (ex: "650 € / jour", "600-700€")
        tjm_match = re.search(
            r"(\d{3,4}(?:\s*[-à/]\s*\d{3,4})?\s*€(?:\s*/\s*j(?:our)?)?)",
            full_text,
            flags=re.IGNORECASE,
        )
        tjm_label = tjm_match.group(1).strip() if tjm_match else "Non précisé"
        tjm_min, tjm_max = parse_tjm_range(tjm_label)

        # Recherche d'une durée (ex: "6 mois", "12 mois", "90 jours")
        dur_match = re.search(r"(\d+\s*(?:mois|jours?|ans?))", full_text, flags=re.IGNORECASE)
        duration = dur_match.group(1).strip() if dur_match else "Non précisée"

        remote_mode, remote_label = infer_remote_info(full_text)
        company = str(card.get("company") or "Client LeHibou").strip()
        skills = [str(s).strip() for s in (card.get("skills") or []) if str(s).strip()]

        return {
            "id": mission_id,
            "source": "lehibou",
            "slug": slug,
            "title": title,
            "company": company,
            "tjm_label": tjm_label,
            "tjm_min": tjm_min,
            "tjm_max": tjm_max,
            "annual_salary": None,
            "location": self.location or "Non précisé",
            "remote_mode": remote_mode,
            "remote_label": remote_label,
            "duration": duration,
            "start_date": "Non précisé",
            "contracts": ["Freelance"],
            "skills": skills,
            "matched_queries": [query] if query else [],
            "published_at": "",
            "url": full_url,
            "description": str(card.get("description") or full_text).strip(),
        }

    def parse_api_payload(self, payload: dict | list, query: str) -> tuple[list[dict], int]:
        """
        Extrait la liste des missions normalisées et le total depuis une réponse JSON de l'API LeHibou.
        Supporte différentes structures d'enveloppe (`items`, `data`, `missions`, `results`, `rows`).
        """
        raw_items: list = []
        total_items = 0

        if isinstance(payload, list):
            raw_items = payload
            total_items = len(payload)
        elif isinstance(payload, dict):
            for key in ("items", "missions", "results", "rows", "annonces", "content"):
                if isinstance(payload.get(key), list):
                    raw_items = payload[key]
                    break
            if not raw_items and isinstance(payload.get("data"), dict):
                data_obj = payload["data"]
                for key in ("items", "missions", "results", "rows", "annonces", "list"):
                    if isinstance(data_obj.get(key), list):
                        raw_items = data_obj[key]
                        break
                total_items = int(
                    data_obj.get("total")
                    or data_obj.get("totalItems")
                    or data_obj.get("count")
                    or len(raw_items)
                )
            elif not raw_items and isinstance(payload.get("data"), list):
                raw_items = payload["data"]

            if not total_items:
                total_items = int(
                    payload.get("total")
                    or payload.get("totalItems")
                    or payload.get("totalCount")
                    or payload.get("count")
                    or len(raw_items)
                )

        missions: list[dict] = []
        for item in raw_items:
            norm = self.normalize_api_mission(item, query=query)
            if norm:
                missions.append(norm)

        if self.strict_tjm and self.min_tjm > 0:
            missions = [
                m for m in missions if (m["tjm_max"] is not None and m["tjm_max"] >= self.min_tjm)
            ]

        return missions, total_items

    async def extract_page_missions(
        self, page, query: str, captured_payloads: list[dict | list]
    ) -> tuple[list[dict], int]:
        """
        Combine les payloads API interceptés, l'état SSR Nuxt éventuel et le fallback DOM
        pour extraire les missions de la page courante.
        """
        missions: list[dict] = []
        total_items = 0

        for payload in captured_payloads:
            parsed, total = self.parse_api_payload(payload, query=query)
            if parsed:
                missions.extend(parsed)
                total_items = max(total_items, total)

        # Tentative via window.__NUXT__ si aucune réponse API n'a été capturée
        if not missions:
            try:
                nuxt_state = await page.evaluate("() => window.__NUXT__ || null")
                if isinstance(nuxt_state, dict):
                    for section_key in ("data", "state", "pinia"):
                        section = nuxt_state.get(section_key)
                        if isinstance(section, dict):
                            for val in section.values():
                                if isinstance(val, (dict, list)):
                                    parsed, total = self.parse_api_payload(val, query=query)
                                    if parsed:
                                        missions.extend(parsed)
                                        total_items = max(total_items, total)
            except Exception:
                pass

        # Fallback DOM (.mission-card)
        if not missions:
            dom_missions = await self.extract_dom_cards(page, query=query)
            if self.strict_tjm and self.min_tjm > 0:
                dom_missions = [
                    m
                    for m in dom_missions
                    if (m["tjm_max"] is not None and m["tjm_max"] >= self.min_tjm)
                ]
            missions.extend(dom_missions)
            total_items = max(total_items, len(dom_missions))

        return missions, total_items

    async def scrape_all(self) -> dict:
        """
        Parcourt toutes les requêtes et les pages configurées, déduplique les missions,
        et sauvegarde/exporte via MissionStore("lehibou").
        S'arrête immédiatement si un challenge anti-bot (Cloudflare) bloque l'accès.
        """
        started_at = datetime.datetime.now().isoformat(timespec="seconds")
        collected: dict[str, dict] = {}
        cookies_dismissed = False
        blocked_by_antibot = False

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

            captured_payloads: list[dict | list] = []

            async def handle_response(response):
                url = response.url
                if "api.lehibou.com" in url and ("mission" in url or "search" in url or "annonce" in url):
                    if response.status == 200:
                        try:
                            data = await response.json()
                            if isinstance(data, (dict, list)):
                                captured_payloads.append(data)
                        except Exception:
                            pass

            page.on("response", handle_response)

            try:
                for query in self.queries:
                    if blocked_by_antibot:
                        break
                    print(
                        f"🔎 Recherche LeHibou : mot-clé='{query}' | TJM>={self.min_tjm}€ | lieu='{self.location or 'Tous'}'"
                    )
                    page_num = 1
                    total_pages = 1

                    while True:
                        captured_payloads.clear()
                        url = self.build_search_url(query=query, page_num=page_num)
                        resp = await page.goto(
                            url,
                            wait_until="domcontentloaded",
                            timeout=self.timeout_sec * 1000,
                        )

                        if await self.is_antibot_challenged(page, resp):
                            print(
                                "   🛑 Accès bloqué par un challenge anti-bot Cloudflare sur LeHibou. "
                                "Arrêt immédiat sans tentative de contournement."
                            )
                            blocked_by_antibot = True
                            break

                        await page.wait_for_timeout(1000)

                        if not cookies_dismissed:
                            await self.dismiss_cookies(page)
                            cookies_dismissed = True

                        page_missions, total_items = await self.extract_page_missions(
                            page, query=query, captured_payloads=captured_payloads
                        )

                        if page_num == 1:
                            items_per_page = max(len(page_missions), 10)
                            total_pages = math.ceil(total_items / items_per_page) if total_items > 0 else 1
                            if self.max_pages > 0:
                                total_pages = min(total_pages, self.max_pages)
                            print(
                                f"   📊 {total_items} offre(s) trouvée(s) ({total_pages} page(s) à parcourir)"
                            )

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
        missions_list.sort(
            key=lambda x: (x.get("published_at") or "", x.get("tjm_max") or 0),
            reverse=True,
        )

        result = self.store.save_and_export(
            missions_list,
            scraped_at=started_at,
            metadata_extra={
                "queries": self.queries,
                "location": self.location,
                "min_tjm": self.min_tjm,
                "strict_tjm": self.strict_tjm,
                "blocked_by_antibot": blocked_by_antibot,
            },
        )
        result["blocked_by_antibot"] = blocked_by_antibot
        return result

    def start_monitoring(self, interval_minutes: int = 15, notify_whatsapp: bool = False) -> None:
        """Boucle de surveillance périodique pour détecter les nouvelles missions et les mises à jour."""
        run_count = 0
        try:
            while True:
                run_count += 1
                now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                print(f"\n[{now_str}] 🔄 Cycle de scraping LeHibou #{run_count}...")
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
                        f"🦉 *[LeHibou]* {len(new_missions)} nouvelle(s) mission(s) ({', '.join(self.queries)}) :"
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
            print("\n🛑 Arrêt du scrappeur LeHibou demandé par l'utilisateur.")
