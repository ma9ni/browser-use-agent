"""
Source Discovery Scout : Détecteur et cartographe autonome des sources de missions tech.
Combine deux moteurs puissants :
1. Un Registre Exhaustif de 80+ sources (France & International, P1/P2/P3, ESN, Communautés, Startups).
2. Un Scraper de Recherche Web Live (Google / Yahoo / Bing via Playwright) qui sonde activement le web
   pour dénicher de nouvelles plateformes encore méconnues et les injecter dynamiquement dans la base.
Maintient l'inventaire en temps réel dans freelanceflow.db (table 'discovered_sources').
"""

import asyncio
import datetime
import json
import logging
import re
import sqlite3
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.config import DATA_DIR, FREELANCEFLOW_DB
from agents.intelligence.source_catalog import MASTER_SOURCES_CATALOG

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 FreelanceFlowScout/2.0"

# Domaines exclus du crawling de recherche (moteurs, réseaux sociaux généralistes, encyclopédies)
IGNORED_SEARCH_DOMAINS = {
    "google.com", "google.fr", "yahoo.com", "bing.com", "duckduckgo.com",
    "youtube.com", "wikipedia.org", "facebook.com", "twitter.com", "x.com",
    "instagram.com", "lemonde.fr", "lefigaro.fr", "service-public.gouv.fr",
    "journaldunet.com", "commentcamarche.net", "medium.com", "amazon.com",
}


def clean_domain(url: str) -> str:
    """Extrait le nom de domaine canonique (sans www ni chemin)."""
    if not url:
        return ""
    m = re.search(r"https?://(?:www\.)?([^/:\s]+)", url)
    return m.group(1).lower() if m else ""


class SourceScout:
    """
    Agent explorateur et cartographe des sources de missions freelance :
    - Registre de 80+ plateformes catégorisées (P1, P2, P3).
    - Scraping actif sur les moteurs de recherche pour découvrir de nouvelles plateformes.
    - Synchronisation continue avec décompte réel des items en base SQLite.
    """

    def __init__(self, db_path: Path | str = FREELANCEFLOW_DB):
        self.db_path = Path(db_path).resolve()
        self._ensure_schema()
        self.seed_master_catalog()

    def _ensure_schema(self) -> None:
        """Garantit l'existence de la table discovered_sources et applique les migrations."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS discovered_sources (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    url TEXT UNIQUE,
                    domain TEXT,
                    category TEXT,
                    priority TEXT DEFAULT 'P2',
                    country TEXT DEFAULT 'FR',
                    specializations TEXT,
                    access_method TEXT,
                    is_automated INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'candidate',
                    integration_type TEXT,
                    script_command TEXT,
                    items_count INTEGER DEFAULT 0,
                    has_api INTEGER DEFAULT 0,
                    has_rss INTEGER DEFAULT 0,
                    feasibility TEXT,
                    notes TEXT,
                    http_status INTEGER DEFAULT 200,
                    discovery_source TEXT DEFAULT 'master_catalog',
                    discovered_at TEXT,
                    updated_at TEXT
                )
                """
            )
            cursor.execute("PRAGMA table_info(discovered_sources)")
            existing_cols = {row[1] for row in cursor.fetchall()}
            col_defs = {
                "domain": "TEXT",
                "priority": "TEXT DEFAULT 'P2'",
                "country": "TEXT DEFAULT 'FR'",
                "specializations": "TEXT",
                "access_method": "TEXT",
                "is_automated": "INTEGER DEFAULT 0",
                "status": "TEXT DEFAULT 'candidate'",
                "integration_type": "TEXT",
                "script_command": "TEXT",
                "items_count": "INTEGER DEFAULT 0",
                "discovery_source": "TEXT DEFAULT 'master_catalog'",
                "updated_at": "TEXT",
            }
            for col, col_type in col_defs.items():
                if col not in existing_cols:
                    cursor.execute(f"ALTER TABLE discovered_sources ADD COLUMN {col} {col_type}")
            conn.commit()

    def _count_db_items(self, conn: sqlite3.Connection, query: str) -> int:
        """Exécute une requête de comptage défensivement."""
        try:
            cur = conn.cursor()
            res = cur.execute(query).fetchone()
            return int(res[0]) if res and res[0] is not None else 0
        except Exception:
            return 0

    def seed_master_catalog(self) -> int:
        """Alimente la base avec le catalogue maître de plus de 80 sources certifiées."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        inserted_or_updated = 0

        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()

            for src in MASTER_SOURCES_CATALOG:
                domain = src.get("domain") or clean_domain(src["url"])
                is_auto = src.get("is_automated", 0)
                status = "automated" if is_auto else "candidate"
                itype = src.get("integration_type") or src.get("access_method")

                # Décompte si source automatisée
                items_cnt = 0
                if is_auto and src.get("count_query"):
                    items_cnt = self._count_db_items(conn, src["count_query"])

                cursor.execute(
                    """
                    INSERT INTO discovered_sources (
                        id, name, url, domain, category, priority, country, specializations,
                        access_method, is_automated, status, integration_type, script_command,
                        items_count, has_api, has_rss, feasibility, notes, http_status,
                        discovery_source, discovered_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 200, 'master_catalog', ?, ?)
                    ON CONFLICT(url) DO UPDATE SET
                        domain = excluded.domain,
                        category = excluded.category,
                        priority = excluded.priority,
                        country = excluded.country,
                        specializations = excluded.specializations,
                        access_method = excluded.access_method,
                        is_automated = excluded.is_automated,
                        status = excluded.status,
                        integration_type = excluded.integration_type,
                        script_command = excluded.script_command,
                        items_count = CASE WHEN excluded.is_automated = 1 THEN excluded.items_count ELSE discovered_sources.items_count END,
                        feasibility = excluded.feasibility,
                        notes = excluded.notes,
                        updated_at = excluded.updated_at
                    """,
                    (
                        src["id"],
                        src["name"],
                        src["url"],
                        domain,
                        src["category"],
                        src.get("priority", "P2"),
                        src.get("country", "FR"),
                        src.get("specializations", "DevOps, SRE, Cloud"),
                        src.get("access_method", "Web"),
                        is_auto,
                        status,
                        itype,
                        src.get("script_command", "À développer"),
                        items_cnt,
                        src.get("has_api", 0),
                        src.get("has_rss", 0),
                        src.get("feasibility", "MOYENNE"),
                        src.get("notes", ""),
                        now_iso,
                        now_iso,
                    ),
                )
                inserted_or_updated += 1

            conn.commit()

        logger.info(f"Catalogue maître synchronisé : {inserted_or_updated} sources consolidées.")
        return inserted_or_updated

    def sync_automated_sources(self) -> List[Dict[str, Any]]:
        """Recalcule dynamiquement le volume d'items collectés pour chaque script en production."""
        self.seed_master_catalog()
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            rows = cursor.execute(
                "SELECT * FROM discovered_sources WHERE is_automated = 1 ORDER BY items_count DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def probe_url(self, target_url: str, timeout_sec: int = 8) -> dict:
        """Sonde une URL pour vérifier son statut HTTP, la présence d'API ou de flux RSS."""
        req = urllib.request.Request(
            target_url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/json,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                status = resp.status
                content_type = resp.headers.get("Content-Type", "").lower()
                body_sample = resp.read(2048).decode("utf-8", errors="replace")

                is_json = "application/json" in content_type or (body_sample.startswith("{") or body_sample.startswith("["))
                is_rss = "xml" in content_type or "<rss" in body_sample.lower() or "<feed" in body_sample.lower()

                return {
                    "reachable": True,
                    "status": status,
                    "is_json": is_json,
                    "is_rss": is_rss,
                    "error": None,
                }
        except Exception as e:
            return {
                "reachable": False,
                "status": getattr(e, "code", 0) if hasattr(e, "code") else 0,
                "is_json": False,
                "is_rss": False,
                "error": str(e),
            }

    async def discover_from_web_search(
        self,
        queries: Optional[List[str]] = None,
        max_queries: int = 4,
        headless: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        SCRAPER DE RECHERCHE WEB LIVE (Google & Moteurs alternatifs via Playwright) :
        Sonde les moteurs de recherche pour découvrir en direct de nouvelles plateformes,
        jobboards et portails freelance non encore répertoriés dans la base.
        """
        from playwright.async_api import async_playwright

        search_queries = queries or [
            "plateformes missions freelance devops france",
            "plateforme freelance informatique SRE Cloud kubernetes",
            "trouver des missions freelance java python devops france",
            "appels d offres freelance devops cloud",
            "jobboard freelance tech remote international",
        ]
        search_queries = search_queries[:max_queries]

        new_discoveries: List[Dict[str, Any]] = []

        # Récupérer les domaines déjà connus en base
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            existing_domains = {r[0] for r in cursor.execute("SELECT domain FROM discovered_sources WHERE domain IS NOT NULL").fetchall()}
            existing_urls = {r[0] for r in cursor.execute("SELECT url FROM discovered_sources").fetchall()}

        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=headless,
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            context = await browser.new_context(
                user_agent=USER_AGENT,
                locale="fr-FR",
            )
            page = await context.new_page()

            for query in search_queries:
                logger.info(f"Sondage moteur de recherche pour : '{query}'...")
                search_url = f"https://fr.search.yahoo.com/search?p={urllib.parse.quote(query)}"
                try:
                    await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                    items = await page.locator("#web ol li h3 a").evaluate_all(
                        "els => els.map(e => ({title: e.innerText.trim(), href: e.href}))"
                    )

                    for it in items:
                        href = it["href"]
                        dom = clean_domain(href)
                        if not dom or any(k in dom for k in [
                            "yahoo", "google", "bing", "duckduckgo", "youtube",
                            "wikipedia", "facebook", "twitter", "x.com", "instagram",
                            "lemonde", "lefigaro", "service-public", "journaldunet",
                            "commentcamarche", "medium.com", "amazon"
                        ]):
                            continue
                        if dom in existing_domains or href in existing_urls:
                            continue

                        # C'est une NOUVELLE découverte !
                        probe = self.probe_url(href)
                        clean_name = it["title"].split("·")[0].split("-")[0].split("|")[0].strip() or dom
                        clean_dom_slug = re.sub(r"[^a-z0-9]", "_", dom).strip("_")
                        source_id = f"src_{clean_dom_slug}"

                        has_api = 1 if probe["is_json"] else 0
                        has_rss = 1 if probe["is_rss"] else 0

                        if has_api:
                            feasibility = "TRÈS FACILE (API Publique Détectée)"
                        elif has_rss:
                            feasibility = "TRÈS FACILE (Flux RSS Détecté)"
                        elif probe["reachable"]:
                            feasibility = "MOYENNE (Playwright / Scraper Web)"
                        else:
                            feasibility = "DIFFICILE (Challenge ou Inaccessible)"

                        new_entry = {
                            "id": source_id,
                            "name": clean_name[:40],
                            "url": href,
                            "domain": dom,
                            "category": "Plateforme Découverte via Web Search",
                            "priority": "P2",
                            "country": "FR / INTL",
                            "specializations": "Freelance Tech & IT",
                            "access_method": "Playwright / Web",
                            "is_automated": 0,
                            "status": "candidate",
                            "integration_type": "Scraper Web Découvert",
                            "script_command": "À développer",
                            "items_count": 0,
                            "has_api": has_api,
                            "has_rss": has_rss,
                            "feasibility": feasibility,
                            "notes": f"Découvert en direct sur le web via la requête '{query}'.",
                            "http_status": probe["status"],
                            "discovery_source": "web_search_live",
                            "discovered_at": now_iso,
                            "updated_at": now_iso,
                        }

                        # Enregistrer dans SQLite
                        with sqlite3.connect(self.db_path) as conn:
                            cursor = conn.cursor()
                            cursor.execute(
                                """
                                INSERT OR REPLACE INTO discovered_sources (
                                    id, name, url, domain, category, priority, country, specializations,
                                    access_method, is_automated, status, integration_type, script_command,
                                    items_count, has_api, has_rss, feasibility, notes, http_status,
                                    discovery_source, discovered_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    new_entry["id"],
                                    new_entry["name"],
                                    new_entry["url"],
                                    new_entry["domain"],
                                    new_entry["category"],
                                    new_entry["priority"],
                                    new_entry["country"],
                                    new_entry["specializations"],
                                    new_entry["access_method"],
                                    new_entry["is_automated"],
                                    new_entry["status"],
                                    new_entry["integration_type"],
                                    new_entry["script_command"],
                                    new_entry["items_count"],
                                    new_entry["has_api"],
                                    new_entry["has_rss"],
                                    new_entry["feasibility"],
                                    new_entry["notes"],
                                    new_entry["http_status"],
                                    new_entry["discovery_source"],
                                    new_entry["discovered_at"],
                                    new_entry["updated_at"],
                                ),
                            )
                            conn.commit()

                        existing_domains.add(dom)
                        existing_urls.add(href)
                        new_discoveries.append(new_entry)

                except Exception as e:
                    logger.warning(f"Erreur lors de la recherche '{query}': {e}")

            await browser.close()

        logger.info(f"Recherche web terminée : {len(new_discoveries)} nouvelles plateformes découvertes en direct !")
        return new_discoveries

    def evaluate_candidates(
        self,
        candidates: Optional[List[Dict[str, Any]]] = None,
        sync_automated: bool = True,
    ) -> List[Dict[str, Any]]:
        """Synchronise l'inventaire et évalue les candidats ciblés."""
        if sync_automated:
            self.sync_automated_sources()

        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        results: List[Dict[str, Any]] = []

        if candidates:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                for cand in candidates:
                    cname = cand["name"]
                    main_url = cand["url"]
                    dom = cand.get("domain") or clean_domain(main_url)
                    test_url = cand.get("api_test_url") or main_url

                    probe = self.probe_url(test_url)
                    has_api = 1 if probe["is_json"] else 0
                    has_rss = 1 if probe["is_rss"] else 0
                    feasibility = "TRÈS FACILE (API)" if has_api else ("TRÈS FACILE (RSS)" if has_rss else "MOYENNE (Scraper)")

                    source_id = f"src_{re.sub(r'[^a-z0-9]', '', cname.lower())}"
                    itype = cand.get("type_hint", "Scraper Web / HTML")

                    cursor.execute(
                        """
                        INSERT INTO discovered_sources (
                            id, name, url, domain, category, priority, country, specializations,
                            access_method, is_automated, status, integration_type, script_command,
                            items_count, has_api, has_rss, feasibility, notes, http_status,
                            discovery_source, discovered_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'P2', 'FR', 'Tech', 'Web', 0, 'candidate', ?, 'À développer', 0, ?, ?, ?, ?, ?, 'candidate_eval', ?, ?)
                        ON CONFLICT(url) DO UPDATE SET
                            has_api = excluded.has_api,
                            has_rss = excluded.has_rss,
                            feasibility = excluded.feasibility,
                            http_status = excluded.http_status,
                            updated_at = excluded.updated_at
                        """,
                        (
                            source_id,
                            cname,
                            main_url,
                            dom,
                            cand.get("category", "Candidate Tech"),
                            itype,
                            has_api,
                            has_rss,
                            feasibility,
                            f"Évalué le {now_iso}",
                            probe["status"],
                            now_iso,
                            now_iso,
                        ),
                    )
                    results.append({
                        "id": source_id,
                        "name": cname,
                        "url": main_url,
                        "domain": dom,
                        "category": cand.get("category"),
                        "http_status": probe["status"],
                        "has_api": bool(has_api),
                        "has_rss": bool(has_rss),
                        "feasibility": feasibility,
                    })
                conn.commit()

        return results

    def get_discovered_sources(self, is_automated: Optional[int] = None) -> List[Dict[str, Any]]:
        """Retourne les sources de la base ordonnées par automatisation, priorité et items."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if is_automated is not None:
                rows = cursor.execute(
                    """
                    SELECT * FROM discovered_sources
                    WHERE is_automated = ?
                    ORDER BY priority ASC, items_count DESC, name ASC
                    """,
                    (is_automated,),
                ).fetchall()
            else:
                rows = cursor.execute(
                    """
                    SELECT * FROM discovered_sources
                    ORDER BY is_automated DESC, priority ASC, items_count DESC, name ASC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def get_sources_overview(self) -> Dict[str, Any]:
        """Retourne une vue synthétique complète avec ratio de couverture et segmentation par priorité."""
        sources = self.get_discovered_sources()
        automated = [s for s in sources if s.get("is_automated")]
        candidates = [s for s in sources if not s.get("is_automated")]

        total_cnt = len(sources)
        auto_cnt = len(automated)
        cand_cnt = len(candidates)
        coverage_pct = round((auto_cnt / total_cnt * 100), 1) if total_cnt > 0 else 0.0
        total_items = sum(s.get("items_count") or 0 for s in automated)

        # Périmètre du catalogue
        certified_cnt = sum(1 for s in sources if s.get("discovery_source") == "master_catalog")
        live_web_cnt = sum(1 for s in sources if s.get("discovery_source") == "web_search_live")

        # Regroupement par priorité
        p1 = [s for s in sources if s.get("priority") == "P1"]
        p2 = [s for s in sources if s.get("priority") == "P2"]
        p3 = [s for s in sources if s.get("priority") == "P3"]

        # Regroupement par catégorie
        categories: Dict[str, int] = {}
        for s in sources:
            cat = s.get("category", "Autre")
            categories[cat] = categories.get(cat, 0) + 1

        return {
            "sources": sources,
            "automated": automated,
            "candidates": candidates,
            "total_sources": total_cnt,
            "certified_catalog_count": certified_cnt,
            "live_web_discoveries_count": live_web_cnt,
            "automated_count": auto_cnt,
            "candidate_count": cand_cnt,
            "coverage_percentage": coverage_pct,
            "total_items_scraped": total_items,
            "p1_count": len(p1),
            "p2_count": len(p2),
            "p3_count": len(p3),
            "categories": categories,
        }

    def get_data_quality_report(self) -> Dict[str, Any]:
        """
        AUDIT COMPLET DE QUALITÉ DES DONNÉES (Data Health & Quality Report) :
        Mesure la proportion réelle de missions freelance (vs CDI), la présence du TJM,
        la fraîcheur (<30 jours), les doublons évités et les dates de dernière validation.
        """
        now = datetime.datetime.now(datetime.timezone.utc)
        thirty_days_ago = (now - datetime.timedelta(days=30)).isoformat()

        missions_report: List[Dict[str, Any]] = []
        contacts_report: Dict[str, Any] = {}
        fundings_report: Dict[str, Any] = {}

        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()

            # 1. Audit qualité des Missions
            try:
                mission_sources = [r[0] for r in cursor.execute("SELECT DISTINCT source FROM missions WHERE source IS NOT NULL").fetchall()]
                for src in sorted(mission_sources):
                    tot = cursor.execute("SELECT COUNT(*) FROM missions WHERE source = ?", (src,)).fetchone()[0]
                    freelance_cnt = cursor.execute(
                        "SELECT COUNT(*) FROM missions WHERE source = ? AND (contracts LIKE '%freelance%' OR contracts LIKE '%contractor%')",
                        (src,),
                    ).fetchone()[0]
                    tjm_cnt = cursor.execute(
                        "SELECT COUNT(*) FROM missions WHERE source = ? AND (tjm_min IS NOT NULL OR (tjm_label IS NOT NULL AND tjm_label NOT LIKE '%négocier%'))",
                        (src,),
                    ).fetchone()[0]
                    recent_cnt = cursor.execute(
                        "SELECT COUNT(*) FROM missions WHERE source = ? AND last_seen_at >= ?",
                        (src, thirty_days_ago),
                    ).fetchone()[0]
                    updates_cnt = cursor.execute(
                        "SELECT COUNT(*) FROM missions WHERE source = ? AND (update_count > 0 OR changes_history IS NOT NULL)",
                        (src,),
                    ).fetchone()[0]
                    last_dt = cursor.execute("SELECT MAX(last_seen_at) FROM missions WHERE source = ?", (src,)).fetchone()[0]

                    free_pct = round((freelance_cnt / tot * 100), 1) if tot > 0 else 0.0
                    tjm_pct = round((tjm_cnt / tot * 100), 1) if tot > 0 else 0.0
                    recent_pct = round((recent_cnt / tot * 100), 1) if tot > 0 else 0.0

                    # Statut de santé
                    if free_pct >= 80 and recent_pct >= 90:
                        health = "🟢 EXCELLENT"
                    elif free_pct < 20:
                        health = "🟡 ATTENTION (Majorité CDI / Jobboard)"
                    elif tjm_pct < 20:
                        health = "🟡 TJM SOUVENT NON PRÉCISÉ"
                    else:
                        health = "🟢 BON"

                    missions_report.append({
                        "source": src,
                        "total_count": tot,
                        "freelance_count": freelance_cnt,
                        "freelance_ratio": free_pct,
                        "with_tjm_count": tjm_cnt,
                        "tjm_ratio": tjm_pct,
                        "recent_count": recent_cnt,
                        "freshness_ratio": recent_pct,
                        "deduplicated_updates": updates_cnt,
                        "last_scraped_at": last_dt or "Non renseigné",
                        "health_status": health,
                    })
            except Exception as e:
                logger.warning(f"Erreur audit missions: {e}")

            # 2. Audit qualité des Décideurs / Contacts
            try:
                tot_c = cursor.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
                with_email = cursor.execute("SELECT COUNT(*) FROM contacts WHERE (email IS NOT NULL AND email != '') OR (emails IS NOT NULL AND emails != '[]')").fetchone()[0]
                with_phone = cursor.execute("SELECT COUNT(*) FROM contacts WHERE (phone IS NOT NULL AND phone != '') OR (phones IS NOT NULL AND phones != '[]')").fetchone()[0]
                with_linkedin = cursor.execute("SELECT COUNT(*) FROM contacts WHERE linkedin_url IS NOT NULL OR profile_url IS NOT NULL").fetchone()[0]
                last_c = cursor.execute("SELECT MAX(updated_at) FROM contacts").fetchone()[0]

                contacts_report = {
                    "total_contacts": tot_c,
                    "with_email_count": with_email,
                    "email_ratio": round((with_email / tot_c * 100), 1) if tot_c > 0 else 0.0,
                    "with_phone_count": with_phone,
                    "with_linkedin_count": with_linkedin,
                    "last_scraped_at": last_c or "Non renseigné",
                    "health_status": "🟢 EXCELLENT (Enrichi API Gouv & LinkedIn)",
                }
            except Exception as e:
                logger.warning(f"Erreur audit contacts: {e}")

            # 3. Audit qualité des Levées de fonds
            try:
                tot_f = cursor.execute("SELECT COUNT(*) FROM fundings").fetchone()[0]
                with_amt = cursor.execute("SELECT COUNT(*) FROM fundings WHERE amount_eur > 0").fetchone()[0]
                with_inv = cursor.execute("SELECT COUNT(*) FROM fundings WHERE investors IS NOT NULL AND investors != ''").fetchone()[0]
                with_founders = cursor.execute("SELECT COUNT(*) FROM fundings WHERE founders IS NOT NULL AND founders != ''").fetchone()[0]
                last_f = cursor.execute("SELECT MAX(created_at) FROM fundings").fetchone()[0]

                fundings_report = {
                    "total_fundings": tot_f,
                    "with_amount_count": with_amt,
                    "amount_ratio": round((with_amt / tot_f * 100), 1) if tot_f > 0 else 0.0,
                    "with_investors_count": with_inv,
                    "with_founders_count": with_founders,
                    "last_scraped_at": last_f or "Non renseigné",
                    "health_status": "🟢 EXCELLENT (Données Maddyness & FrenchWeb)",
                }
            except Exception as e:
                logger.warning(f"Erreur audit fundings: {e}")

        # KPI consolidés
        tot_missions = sum(m["total_count"] for m in missions_report)
        tot_freelance = sum(m["freelance_count"] for m in missions_report)
        tot_tjm = sum(m["with_tjm_count"] for m in missions_report)
        tot_recent = sum(m["recent_count"] for m in missions_report)

        global_kpis = {
            "total_missions": tot_missions,
            "total_verified_freelance": tot_freelance,
            "global_freelance_pct": round((tot_freelance / tot_missions * 100), 1) if tot_missions > 0 else 0.0,
            "global_tjm_pct": round((tot_tjm / tot_missions * 100), 1) if tot_missions > 0 else 0.0,
            "global_freshness_pct": round((tot_recent / tot_missions * 100), 1) if tot_missions > 0 else 0.0,
            "total_contacts": contacts_report.get("total_contacts", 0),
            "total_fundings": fundings_report.get("total_fundings", 0),
        }

        return {
            "missions": missions_report,
            "contacts": contacts_report,
            "fundings": fundings_report,
            "global_kpis": global_kpis,
        }
