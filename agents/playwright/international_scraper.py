"""
Scrappeur de Missions Internationales Full Remote (RemoteOK & WeWorkRemotely).
Récupère les offres DevOps, SRE et Cloud rémunérées en USD / EUR à l'international
sans passer par du scraping HTML complexe (flux API JSON et RSS officiels 100% gratuits).
Consolide toutes les opportunités dans la base de données unique freelanceflow.db.
"""

import asyncio
import datetime
import html
import json
import logging
import re
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from core.config import DATA_DIR
from core.mission_store import MissionStore

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 FreelanceFlow/1.0"

REMOTEOK_API_URL = "https://remoteok.com/api"
WWR_RSS_URL = "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss"


def strip_html_tags(text: str | None) -> str:
    """Nettoie le code HTML et résout les entités XML/HTML."""
    if not text:
        return ""
    clean = re.sub(r"<[^>]+>", " ", text)
    clean = re.sub(r"\s+", " ", clean).strip()
    return html.unescape(clean)


class RemoteOKScraper:
    """
    Client API déterministe pour RemoteOK (0$ LLM).
    Extrait les opportunités Full Remote mondiales DevOps & SRE.
    """

    def __init__(
        self,
        queries: list[str] | None = None,
        location: str = "Worldwide",
        min_tjm: int = 400,
        output_dir: Path | str = DATA_DIR,
        timeout_sec: int = 15,
        **kwargs: Any,
    ):
        self.queries = queries if queries else ["devops", "sre", "cloud"]
        self.location = location
        self.min_tjm = min_tjm
        self.output_dir = Path(output_dir).resolve()
        self.timeout_sec = timeout_sec

        self.store = MissionStore("remoteok", output_dir=self.output_dir)
        self.db_path = self.store.db_path
        self.json_path = self.store.json_path
        self.csv_path = self.store.csv_path

    def _fetch_api(self, tag: str) -> list[dict]:
        """Interroge l'API JSON RemoteOK pour un tag donné."""
        url = f"{REMOTEOK_API_URL}?tag={urllib.parse.quote(tag.lower())}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, list):
                    # Le premier élément de RemoteOK est souvent un objet légal/info
                    return [d for d in data if isinstance(d, dict) and d.get("id")]
                return []
        except Exception as e:
            logger.warning(f"Erreur API RemoteOK pour tag '{tag}': {e}")
            return []

    def normalize_item(self, item: dict, matched_query: str) -> dict | None:
        """Normalise un poste RemoteOK au format canonique MissionStore."""
        raw_id = str(item.get("id") or "").strip()
        if not raw_id:
            return None

        position = (item.get("position") or "").strip()
        company = (item.get("company") or "").strip()
        if not position:
            return None

        tags = [str(t).lower().strip() for t in item.get("tags", []) if str(t).strip()]
        loc = (item.get("location") or "Worldwide (Full Remote)").strip()

        # Estimation TJM / Salaire
        sal_min = item.get("salary_min")
        sal_max = item.get("salary_max")
        annual_salary = None
        tjm_min = None
        tjm_max = None
        tjm_label = "Taux horaire / TJM à négocier ($ USD)"

        if sal_min or sal_max:
            low = int(sal_min or sal_max)
            high = int(sal_max or sal_min)
            if low > 0 or high > 0:
                annual_salary = f"{low:,}$ - {high:,}$ / an".replace(",", " ")
                # Conversion approximative salaire annuel US -> TJM équivalent (220 jours)
                tjm_min = int(low / 220) if low else None
                tjm_max = int(high / 220) if high else None
                if tjm_min and tjm_max and tjm_min != tjm_max:
                    tjm_label = f"~{tjm_min}-{tjm_max} $ /j ({annual_salary})"
                elif tjm_min:
                    tjm_label = f"~{tjm_min} $ /j ({annual_salary})"

        # Filtre TJM si minimum fixé
        if self.min_tjm and tjm_max and tjm_max < self.min_tjm:
            return None

        description = strip_html_tags(item.get("description", ""))
        apply_url = item.get("apply_url") or item.get("url") or f"https://remoteok.com/remote-jobs/{raw_id}"

        # Date
        epoch = item.get("epoch")
        if epoch:
            try:
                published_at = datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc).isoformat()
            except Exception:
                published_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        else:
            published_at = item.get("date") or datetime.datetime.now(datetime.timezone.utc).isoformat()

        return {
            "id": raw_id,
            "slug": f"remoteok-{raw_id}",
            "title": position,
            "company": company or "Confidentiel (RemoteOK)",
            "tjm_label": tjm_label,
            "tjm_min": tjm_min,
            "tjm_max": tjm_max,
            "annual_salary": annual_salary,
            "location": loc,
            "remote_mode": "full",
            "remote_label": "Full Remote (International)",
            "duration": "Indéterminée / Contrat Freelance",
            "start_date": "Dès que possible",
            "contracts": ["freelance", "contractor"],
            "skills": tags,
            "matched_queries": [matched_query],
            "published_at": published_at,
            "url": apply_url,
            "description": description[:3000],
        }

    async def scrape_all(self) -> dict:
        """Collecte toutes les offres pour les tags configurés."""
        scraped_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        missions_by_id: dict[str, dict] = {}

        for q in self.queries:
            logger.info(f"Interrogation RemoteOK pour tag '{q}'...")
            raw_items = self._fetch_api(q)
            for it in raw_items:
                norm = self.normalize_item(it, matched_query=q)
                if not norm:
                    continue
                mid = norm["id"]
                if mid in missions_by_id:
                    if q not in missions_by_id[mid]["matched_queries"]:
                        missions_by_id[mid]["matched_queries"].append(q)
                else:
                    missions_by_id[mid] = norm

        unique_missions = list(missions_by_id.values())
        stats = self.store.save_and_export(
            unique_missions,
            scraped_at=scraped_at,
            metadata_extra={"queries": self.queries, "location": self.location},
            export_files=False,
        )

        return {
            "source": "remoteok",
            "total_scraped": stats["total_scraped"],
            "new_missions_count": stats["new_missions_count"],
            "updated_missions_count": stats["updated_missions_count"],
            "new_missions": stats["new_missions"],
            "updated_missions": stats["updated_missions"],
            "db_path": str(self.db_path),
            "json_path": str(self.json_path),
            "csv_path": str(self.csv_path),
            "success": True,
        }


class WeWorkRemotelyScraper:
    """
    Client de flux RSS officiel pour WeWorkRemotely (0$ LLM).
    Extrait les opportunités internationales DevOps & SysAdmin.
    """

    def __init__(
        self,
        output_dir: Path | str = DATA_DIR,
        timeout_sec: int = 15,
        **kwargs: Any,
    ):
        self.output_dir = Path(output_dir).resolve()
        self.timeout_sec = timeout_sec

        self.store = MissionStore("weworkremotely", output_dir=self.output_dir)
        self.db_path = self.store.db_path
        self.json_path = self.store.json_path
        self.csv_path = self.store.csv_path

    def _fetch_rss(self) -> list[dict]:
        """Télécharge et parse le flux RSS WeWorkRemotely."""
        req = urllib.request.Request(
            WWR_RSS_URL,
            headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, text/xml"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                xml_content = resp.read()
                root = ET.fromstring(xml_content)
                items = []
                for it in root.findall(".//item"):
                    title = it.find("title").text if it.find("title") is not None else ""
                    link = it.find("link").text if it.find("link") is not None else ""
                    guid = it.find("guid").text if it.find("guid") is not None else link
                    pub_date = it.find("pubDate").text if it.find("pubDate") is not None else ""
                    desc = it.find("description").text if it.find("description") is not None else ""
                    items.append({
                        "id": guid or link,
                        "title": title,
                        "link": link,
                        "pub_date": pub_date,
                        "description": desc,
                    })
                return items
        except Exception as e:
            logger.warning(f"Erreur téléchargement flux WWR: {e}")
            return []

    def normalize_item(self, item: dict) -> dict | None:
        raw_title = (item.get("title") or "").strip()
        link = (item.get("link") or "").strip()
        if not raw_title or not link:
            return None

        # Format typique WWR : "Nom Entreprise: Titre du poste"
        company = "WeWorkRemotely Partner"
        title = raw_title
        if ":" in raw_title:
            parts = raw_title.split(":", 1)
            company = parts[0].strip()
            title = parts[1].strip()

        guid = item.get("id") or link
        clean_id = re.sub(r"[^a-zA-Z0-9_-]", "", guid.split("/")[-1]) or str(abs(hash(guid)))

        desc_clean = strip_html_tags(item.get("description", ""))

        return {
            "id": clean_id,
            "slug": f"wwr-{clean_id}",
            "title": title,
            "company": company,
            "tjm_label": "International Full Remote ($ USD)",
            "tjm_min": None,
            "tjm_max": None,
            "annual_salary": None,
            "location": "Anywhere in the World (Full Remote)",
            "remote_mode": "full",
            "remote_label": "Full Remote (100%)",
            "duration": "Contrat Freelance / Full-time Remote",
            "start_date": "Immédiat",
            "contracts": ["freelance", "remote"],
            "skills": ["DevOps", "SysAdmin", "Cloud", "SRE"],
            "matched_queries": ["DevOps", "SRE"],
            "published_at": item.get("pub_date") or datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "url": link,
            "description": desc_clean[:3000],
        }

    async def scrape_all(self) -> dict:
        """Scrape toutes les offres DevOps du flux RSS WeWorkRemotely."""
        scraped_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        items = self._fetch_rss()
        missions = []
        for it in items:
            norm = self.normalize_item(it)
            if norm:
                missions.append(norm)

        stats = self.store.save_and_export(
            missions,
            scraped_at=scraped_at,
            metadata_extra={"source": "weworkremotely"},
            export_files=False,
        )

        return {
            "source": "weworkremotely",
            "total_scraped": stats["total_scraped"],
            "new_missions_count": stats["new_missions_count"],
            "updated_missions_count": stats["updated_missions_count"],
            "new_missions": stats["new_missions"],
            "updated_missions": stats["updated_missions"],
            "db_path": str(self.db_path),
            "json_path": str(self.json_path),
            "csv_path": str(self.csv_path),
            "success": True,
        }


class InternationalScraper:
    """Orchestrateur unifié pour toutes les sources internationales (RemoteOK + WeWorkRemotely)."""

    def __init__(self, output_dir: Path | str = DATA_DIR, **kwargs: Any):
        self.output_dir = Path(output_dir).resolve()
        self.remoteok = RemoteOKScraper(output_dir=self.output_dir, **kwargs)
        self.wwr = WeWorkRemotelyScraper(output_dir=self.output_dir, **kwargs)

    async def scrape_all(self) -> dict:
        def _get_new_count(res: dict) -> int:
            if "new_missions_count" in res and isinstance(res["new_missions_count"], int):
                return res["new_missions_count"]
            val = res.get("new_missions")
            if isinstance(val, list):
                return len(val)
            if isinstance(val, (int, float)):
                return int(val)
            return 0

        print("\n🚀 [RemoteOK] Démarrage de la collecte internationale (API)...")
        res_remoteok = await self.remoteok.scrape_all()
        ro_new = _get_new_count(res_remoteok)
        print(f"   ✅ RemoteOK : {res_remoteok.get('total_scraped', 0)} missions ({ro_new} nouvelles)")

        print("\n🚀 [WeWorkRemotely] Démarrage de la collecte internationale (RSS)...")
        res_wwr = await self.wwr.scrape_all()
        wwr_new = _get_new_count(res_wwr)
        print(f"   ✅ WeWorkRemotely : {res_wwr.get('total_scraped', 0)} missions ({wwr_new} nouvelles)")

        total = res_remoteok.get("total_scraped", 0) + res_wwr.get("total_scraped", 0)
        new_cnt = ro_new + wwr_new

        return {
            "total_scraped": total,
            "new_missions_count": new_cnt,
            "new_missions": new_cnt,
            "remoteok": res_remoteok,
            "weworkremotely": res_wwr,
            "db_path": str(self.remoteok.db_path),
            "success": True,
        }
