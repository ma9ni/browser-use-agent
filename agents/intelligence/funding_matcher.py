"""
Module d'Intelligence Commerciale B2B : Corrélateur Levées de Fonds ➔ Approche Fondateur/CTO.
Croise les startups ayant récemment levé des fonds (table 'fundings') avec leurs dirigeants
et fondateurs (table 'contacts') pour générer automatiquement des propositions de valeur et
emails d'approche DevOps/SRE ultra-personnalisés, prêts à l'envoi.
"""

import datetime
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.config import DATA_DIR, FREELANCEFLOW_DB

logger = logging.getLogger(__name__)


def generate_personalized_pitch(
    company_name: str,
    contact_name: str,
    contact_role: str,
    amount_raw: str,
    round_type: str,
    investors: str,
    sector: str,
) -> tuple[str, str]:
    """
    Génère un sujet et un corps d'email d'approche commerciale sur-mesure (Cold Email B2B).
    Démontre une parfaite connaissance de la levée et propose une valeur immédiate en DevOps/SRE/Cloud.
    """
    first_name = contact_name.split()[0] if contact_name else "Madame, Monsieur"

    # Personnalisation du sujet
    if round_type and round_type != "Non précisé":
        subject = f"Félicitations pour votre {round_type} – Accompagnement Infra & Cloud pour {company_name}"
    elif amount_raw:
        subject = f"Félicitations pour votre levée de {amount_raw} – Scalabilité Cloud {company_name}"
    else:
        subject = f"Accélération Tech & Infra DevOps / Cloud pour {company_name}"

    # Construction du corps
    intro_round = ""
    if amount_raw and investors:
        intro_round = f"Toutes mes félicitations pour votre récente levée de {amount_raw} aux côtés de {investors} !"
    elif amount_raw:
        intro_round = f"Toutes mes félicitations pour votre récente levée de fonds de {amount_raw} !"
    else:
        intro_round = "Toutes mes félicitations pour les récentes annonces de croissance de votre entreprise !"

    role_mention = f"En tant que {contact_role}," if contact_role and "inconnu" not in contact_role.lower() else ""

    body = f"""Bonjour {first_name},

{intro_round}

{role_mention} vous savez qu'après une telle étape de financement, l'accélération produit impose une montée en charge immédiate. Très souvent, l'infrastructure cloud et les pipelines CI/CD deviennent le premier goulet d'étranglement :
• Déploiements ralentis ou instables avec la multiplication des équipes de dev.
• Facture cloud (AWS / GCP / Azure) qui s'envole sans optimisation fine de l'architecture FinOps.
• Enjeux critiques de sécurité et résilience de la production (Kubernetes, Terraform, monitoring 24/7).

Ingénieur DevOps & SRE freelance senior (+8 ans d'expérience Cloud & Kubernetes), j'accompagne les startups tech en phase de scale post-levée pour :
1. Structurer ou auditer votre plateforme Cloud (Infrastructure as Code Terraform, conteneurs Kubernetes, CI/CD).
2. Garantir 99.9% de disponibilité et une observabilité complète (Prometheus, Grafana, Datadog).
3. Rationaliser vos coûts cloud de 20% à 35% dès le premier mois.

Seriez-vous ouvert à un rapide échange de 10 minutes cette semaine avec vous ou votre Lead Tech / Head of Engineering pour faire un point informel sur vos chantiers d'infrastructure ?

Bien cordialement,
Ahmed – Consultant DevOps & SRE Freelance
📞 Disponible immédiatement
"""
    return subject, body.strip()


class FundingMatcher:
    """
    Moteur de corrélation B2B entre levées de fonds tech et décideurs.
    Identifie les cibles d'acquisition de contrats et prépare les emails d'outreach.
    """

    def __init__(self, db_path: Path | str = FREELANCEFLOW_DB):
        self.db_path = Path(db_path).resolve()
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        """Garantit l'existence de la table outreach_pitches dans freelanceflow.db."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS outreach_pitches (
                    id TEXT PRIMARY KEY,
                    company_name TEXT,
                    contact_name TEXT,
                    contact_email TEXT,
                    contact_phone TEXT,
                    contact_role TEXT,
                    funding_amount TEXT,
                    funding_round TEXT,
                    funding_date TEXT,
                    pitch_subject TEXT,
                    pitch_body TEXT,
                    status TEXT DEFAULT 'draft',
                    created_at TEXT,
                    updated_at TEXT
                )
                """
            )
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_pitches_company ON outreach_pitches(company_name)")
            conn.commit()

    def generate_all_pitches(self, limit: int = 50) -> List[Dict[str, Any]]:
        """
        Analyse les deals de la table fundings, trouve les contacts associés
        et génère un pitch personnalisé prêt à l'envoi.
        """
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        pitches_created: List[Dict[str, Any]] = []

        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            # 1. Sélectionner les levées récentes
            fundings = cursor.execute(
                """
                SELECT id, company_name, amount_raw, amount_eur, round_type, investors, founders, sector, date, description
                FROM fundings
                ORDER BY date DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

            for f in fundings:
                cname = f["company_name"]
                if not cname:
                    continue

                # 2. Chercher les contacts associés à cette entreprise
                contacts = cursor.execute(
                    """
                    SELECT id, name, first_name, last_name, role, email, phone, linkedin_url
                    FROM contacts
                    WHERE company_name LIKE ? OR company LIKE ?
                    LIMIT 3
                    """,
                    (f"%{cname}%", f"%{cname}%"),
                ).fetchall()

                # Si aucun contact en base, utiliser le champ founders de la levée
                targets: List[Dict[str, str]] = []
                if contacts:
                    for c in contacts:
                        c_name = c["name"] or f"{c['first_name'] or ''} {c['last_name'] or ''}".strip()
                        targets.append({
                            "name": c_name or "Fondateur / Dirigeant",
                            "email": c["email"] or "",
                            "phone": c["phone"] or "",
                            "role": c["role"] or "Dirigeant",
                        })
                else:
                    raw_founders = f["founders"] or ""
                    if raw_founders:
                        for entry in re.split(r",\s*(?=[A-ZÀ-ÿ])", raw_founders):
                            m_role = re.search(r"^(.*?)\s*\((.*?)\)$", entry.strip())
                            if m_role:
                                targets.append({
                                    "name": m_role.group(1).strip(),
                                    "email": "",
                                    "phone": "",
                                    "role": m_role.group(2).strip(),
                                })
                            elif entry.strip():
                                targets.append({
                                    "name": entry.strip(),
                                    "email": "",
                                    "phone": "",
                                    "role": "Fondateur / CEO",
                                })
                    if not targets:
                        targets.append({
                            "name": "L'équipe dirigeante & CTO",
                            "email": "",
                            "phone": "",
                            "role": "Direction Technique",
                        })

                # 3. Génération des pitches pour chaque cible
                for t in targets:
                    contact_name = t["name"]
                    pitch_id = f"pitch:{re.sub(r'[^a-z0-9]', '', (cname + contact_name).lower())[:40]}"

                    # Vérifier si déjà généré
                    existing = cursor.execute("SELECT id FROM outreach_pitches WHERE id = ?", (pitch_id,)).fetchone()
                    if existing:
                        continue

                    subject, body = generate_personalized_pitch(
                        company_name=cname,
                        contact_name=contact_name,
                        contact_role=t["role"],
                        amount_raw=f["amount_raw"] or "",
                        round_type=f["round_type"] or "",
                        investors=f["investors"] or "",
                        sector=f["sector"] or "",
                    )

                    cursor.execute(
                        """
                        INSERT INTO outreach_pitches (
                            id, company_name, contact_name, contact_email, contact_phone, contact_role,
                            funding_amount, funding_round, funding_date, pitch_subject, pitch_body,
                            status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?)
                        """,
                        (
                            pitch_id,
                            cname,
                            contact_name,
                            t["email"],
                            t["phone"],
                            t["role"],
                            f["amount_raw"] or "",
                            f["round_type"] or "",
                            f["date"] or "",
                            subject,
                            body,
                            now_iso,
                            now_iso,
                        ),
                    )

                    pitches_created.append({
                        "id": pitch_id,
                        "company_name": cname,
                        "contact_name": contact_name,
                        "contact_email": t["email"],
                        "contact_role": t["role"],
                        "subject": subject,
                        "body": body,
                    })

            conn.commit()

        logger.info(f"Génération terminée : {len(pitches_created)} nouveau(x) pitch(es) d'approche B2B créés.")
        return pitches_created

    def get_pitches(self, limit: int = 20, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """Récupère les pitches existants depuis SQLite."""
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if status:
                rows = cursor.execute(
                    "SELECT * FROM outreach_pitches WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = cursor.execute(
                    "SELECT * FROM outreach_pitches ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
