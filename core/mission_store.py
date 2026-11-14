"""
Unified Mission Storage & Change Tracking Engine (SQLite + JSON + CSV).
Utilisé par tous les scrappeurs Playwright (Free-Work, LeHibou, Cherry Pick,
Collective.work, Freelance.com) pour persister les missions, détecter les
mises à jour (ex: hausse/baisse de TJM) et exporter en SQLite, JSON et CSV.
"""

import csv
import json
import sqlite3
from pathlib import Path
from core.config import DATA_DIR, FREELANCEFLOW_DB_NAME

TRACKED_CHANGE_FIELDS = [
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


class MissionStore:
    """
    Gère la persistance SQLite, la détection des changements (historique des TJM, etc.)
    et l'export JSON / CSV pour une source donnée ainsi que dans la base globale unifiée.
    """

    def __init__(self, source_name: str, output_dir: Path | str = DATA_DIR):
        self.source_name = source_name.lower().strip()
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Base de données unique FreelanceFlow
        self.db_path = self.output_dir / FREELANCEFLOW_DB_NAME
        self.global_db_path = self.db_path

        # Exports JSON / CSV spécifiques et globaux
        self.json_path = self.output_dir / f"{self.source_name}_missions.json"
        self.csv_path = self.output_dir / f"{self.source_name}_missions.csv"
        self.global_json_path = self.output_dir / "freelanceflow_missions.json"
        self.global_csv_path = self.output_dir / "freelanceflow_missions.csv"

        self._init_db(self.db_path)

    def _init_db(self, db_file: Path) -> None:
        with sqlite3.connect(db_file) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS missions (
                    id TEXT PRIMARY KEY,
                    source TEXT,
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
            existing_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(missions)").fetchall()
            }
            if "source" not in existing_cols:
                conn.execute("ALTER TABLE missions ADD COLUMN source TEXT DEFAULT 'freework'")
            if "update_count" not in existing_cols:
                conn.execute("ALTER TABLE missions ADD COLUMN update_count INTEGER DEFAULT 0")
            if "changes_history" not in existing_cols:
                conn.execute("ALTER TABLE missions ADD COLUMN changes_history TEXT DEFAULT '[]'")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mission_changes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL,
                    source TEXT,
                    detected_at TEXT NOT NULL,
                    field_name TEXT NOT NULL,
                    old_value TEXT,
                    new_value TEXT
                )
                """
            )
            conn.commit()

    def _upsert_into_db(
        self,
        db_file: Path,
        missions: list[dict],
        scraped_at: str,
        prefix_id: bool = True,
    ) -> tuple[list[dict], list[dict]]:
        new_missions: list[dict] = []
        updated_missions: list[dict] = []

        with sqlite3.connect(db_file) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM missions")
            existing_rows = {str(row["id"]): dict(row) for row in cursor.fetchall()}

            for m in missions:
                raw_id = str(m["id"])
                mid = f"{self.source_name}:{raw_id}" if (prefix_id and not raw_id.startswith(f"{self.source_name}:")) else raw_id
                m["id"] = mid
                m["source"] = m.get("source") or self.source_name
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

                    try:
                        prev_queries = json.loads(prev.get("matched_queries") or "[]")
                    except Exception:
                        prev_queries = []
                    merged_queries = list(dict.fromkeys(prev_queries + m.get("matched_queries", [])))
                    m["matched_queries"] = merged_queries

                    field_diffs: dict[str, dict] = {}
                    for field in TRACKED_CHANGE_FIELDS:
                        old_val = prev.get(field)
                        new_val = m.get(field)
                        if (old_val or None) != (new_val or None):
                            field_diffs[field] = {"old": old_val, "new": new_val}
                            cursor.execute(
                                """
                                INSERT INTO mission_changes (
                                    mission_id, source, detected_at, field_name, old_value, new_value
                                ) VALUES (?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    mid,
                                    self.source_name,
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
                        id, source, slug, title, company, tjm_label, tjm_min, tjm_max,
                        annual_salary, location, remote_mode, remote_label,
                        duration, start_date, contracts, skills, matched_queries,
                        published_at, url, description, first_seen_at, last_seen_at,
                        update_count, changes_history
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        m.get("source", self.source_name),
                        m.get("slug", ""),
                        m.get("title", ""),
                        m.get("company", ""),
                        m.get("tjm_label", "Non précisé"),
                        m.get("tjm_min"),
                        m.get("tjm_max"),
                        m.get("annual_salary"),
                        m.get("location", "Non précisé"),
                        m.get("remote_mode", "none"),
                        m.get("remote_label", "Sur site / Non précisé"),
                        m.get("duration", "Non précisée"),
                        m.get("start_date", "Non précisé"),
                        json.dumps(m.get("contracts", ["Freelance"]), ensure_ascii=False),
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

    def save_and_export(
        self,
        missions: list[dict],
        scraped_at: str,
        metadata_extra: dict | None = None,
        export_files: bool = False,
    ) -> dict:
        """
        Sauvegarde dans la base de données unique freelanceflow.db (SQLite pure 100%).
        L'export JSON/CSV est désactivé par défaut pour ne conserver que freelanceflow.db.
        """
        new_missions, updated_missions = self._upsert_into_db(
            self.db_path, missions, scraped_at=scraped_at, prefix_id=True
        )

        if export_files:
            self.export_json(
                self.json_path,
                missions,
                new_count=len(new_missions),
                updated_count=len(updated_missions),
                scraped_at=scraped_at,
                metadata_extra=metadata_extra,
            )
            self.export_csv(self.csv_path, missions)
            self.export_global_files(scraped_at=scraped_at)

        return {
            "success": True,
            "source": self.source_name,
            "scraped_at": scraped_at,
            "total_scraped": len(missions),
            "new_missions_count": len(new_missions),
            "updated_missions_count": len(updated_missions),
            "new_missions": new_missions,
            "updated_missions": updated_missions,
            "missions": missions,
            "db_path": str(self.db_path),
            "json_path": str(self.json_path),
            "csv_path": str(self.csv_path),
            "global_db_path": str(self.global_db_path),
            "global_json_path": str(self.global_json_path),
            "global_csv_path": str(self.global_csv_path),
        }

    def export_global_files(self, scraped_at: str) -> None:
        """Regénère all_missions.json et all_missions.csv à partir de all_missions.db."""
        all_rows: list[dict] = []
        with sqlite3.connect(self.global_db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM missions ORDER BY last_seen_at DESC, published_at DESC, COALESCE(tjm_max, 0) DESC"
            ).fetchall()
            for r in rows:
                d = dict(r)
                for json_col in ("contracts", "skills", "matched_queries", "changes_history"):
                    try:
                        d[json_col] = json.loads(d.get(json_col) or "[]")
                    except Exception:
                        d[json_col] = []
                d["status"] = "updated" if (d.get("update_count") or 0) > 0 else "saved"
                all_rows.append(d)

        self.export_json(
            self.global_json_path,
            all_rows,
            new_count=0,
            updated_count=sum(1 for x in all_rows if (x.get("update_count") or 0) > 0),
            scraped_at=scraped_at,
            metadata_extra={"source": "ALL_SOURCES_UNIFIED"},
        )
        self.export_csv(self.global_csv_path, all_rows)

    def export_json(
        self,
        target_path: Path,
        missions: list[dict],
        new_count: int,
        updated_count: int,
        scraped_at: str,
        metadata_extra: dict | None = None,
    ) -> None:
        meta = {
            "source": self.source_name,
            "scraped_at": scraped_at,
            "total_missions": len(missions),
            "new_missions_count": new_count,
            "updated_missions_count": updated_count,
        }
        if metadata_extra:
            meta.update(metadata_extra)
        payload = {"metadata": meta, "missions": missions}
        with open(target_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)

    def export_csv(self, target_path: Path, missions: list[dict]) -> None:
        fieldnames = [
            "id",
            "source",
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
        with open(target_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for m in missions:
                writer.writerow(
                    {
                        "id": m.get("id", ""),
                        "source": m.get("source", self.source_name),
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
                        "matched_queries": ", ".join(m.get("matched_queries", []))
                        if isinstance(m.get("matched_queries"), list)
                        else str(m.get("matched_queries") or ""),
                        "skills": ", ".join(m.get("skills", []))
                        if isinstance(m.get("skills"), list)
                        else str(m.get("skills") or ""),
                        "url": m.get("url", ""),
                        "description": (m.get("description") or "").replace("\n", " "),
                    }
                )
