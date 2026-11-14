# 🚀 FreelanceFlow / Prospecting OS

**Système d'automatisation et de prospection commerciale B2B pour freelances tech seniors (DevOps, SRE, Cloud, Kubernetes, Data, Python, Java).**

FreelanceFlow surveille l'intégralité de l'écosystème de recrutement (France, International en $ USD, Réseaux sociaux B2B, Levées de fonds) pour détecter les opportunités en temps réel, identifier les décideurs (Fondateurs, CTOs, Tech Leads) et générer des propositions d'accompagnement sur-mesure à 0$ de coût LLM.

---

## 🎯 1. Philosophie d'Architecture : Un Connecteur Dédié par Source

L'objectif fondamental du projet est de dédier **pour chaque source son propre script/connecteur spécialisé** tout en maintenant rigoureusement la **même structure canonique** :

1. **Structure Modulaire Homogène** :
   - Initialisation standardisée : `__init__(self, queries=None, location=..., min_tjm=..., output_dir=...)`
   - Méthode de collecte : `async def scrape_all(self) -> dict`
   - Normalisation canonique : `def normalize_item(self, item) -> dict | None`
   - Persistance unique : délégation à `core/mission_store.py` qui centralise et dédoublonne tout dans [data/freelanceflow.db](file:///home/ahmed/IdeaProjects/browser-use-demo/data/freelanceflow.db).

2. **Stratégie d'Authentification (Comme LinkedIn)** :
   Si une source nécessite une authentification ou propose un catalogue privé (ex: *Malt, Comet, Upwork, Indeed, Freelance.com*) :
   - On crée un compte dédié pour la plateforme.
   - On lance la commande interactive dédiée : `python main.py login-<source>` (ex: `python main.py login-linkedin`).
   - Une fenêtre Chrome visible s'ouvre avec un profil persistant dans `profiles/<source>/`. L'utilisateur valide une seule fois ses identifiants et son 2FA.
   - La session est automatiquement exportée sous forme de snapshot dans `profiles/<source>_storage_state.json`.
   - **Toutes les collectes ultérieures s'exécutent en arrière-plan (`--headless`) de manière 100% autonome, sans jamais redemander de mot de passe ni de 2FA.**

3. **0$ de Coût LLM** :
   Priorité absolue aux APIs JSON ouvertes, flux RSS officiels et sélecteurs Playwright déterministes.

Pour plus de détails sur l'architecture, consultez [AGENTS.md](file:///home/ahmed/IdeaProjects/browser-use-demo/AGENTS.md) et le diagramme [AGENTS.mmd](file:///home/ahmed/IdeaProjects/browser-use-demo/AGENTS.mmd).

---

## 📁 Structure du Projet

```text
browser-use-demo/
│
├── .idea/runConfigurations/      # 🎯 Run Configurations 1-Clic pour IntelliJ / PyCharm
│   ├── 🚀 FreelanceFlow - Master Pipeline (All in One)
│   ├── 🌍 International - RemoteOK and WWR (USD)
│   ├── 🎯 B2B Pitches - Match Fundings to Founders
│   ├── 🔭 Scout - Discover and Probe New Sources
│   └── ... (Connecteurs individuels Free-Work, Cherry Pick, LeHibou, LinkedIn, etc.)
│
├── agents/                       # Connecteurs & Moteurs Métier
│   ├── playwright/               # Connecteurs déterministes (0$ LLM)
│   │   ├── freework_scraper.py       # Free-Work (SSR, filtres TJM, localisation)
│   │   ├── cherrypick_scraper.py     # Cherry Pick (Extraction JSON Next.js)
│   │   ├── collective_scraper.py     # Collective.work (API interne REST/GraphQL)
│   │   ├── welovedevs_scraper.py     # WeLoveDevs (Index Algolia public)
│   │   ├── lehibou_scraper.py        # LeHibou (Index Algolia & filtres TJM stricts)
│   │   ├── freelancecom_scraper.py   # Freelance.com (Portail grands comptes)
│   │   ├── international_scraper.py  # RemoteOK (API JSON) & WeWorkRemotely (RSS)
│   │   ├── linkedin_posts_scraper.py # LinkedIn Posts récents & Décideurs (Session persistante)
│   │   ├── funding_scraper.py        # Maddyness & FrenchWeb (Levées de fonds tech)
│   │   └── tls_watcher.py            # Surveillance créneaux visa (TLScontact)
│   │
│   ├── intelligence/             # Moteurs d'Intelligence B2B & Découverte
│   │   ├── funding_matcher.py        # Corrélation Startups post-levée ➔ Fondateurs ➔ Cold Emails
│   │   ├── source_scout.py           # Détecteur Web Live & Audit Qualité des données
│   │   └── source_catalog.py         # Registre certifié de 89 plateformes (P1/P2/P3)
│   │
│   ├── enrichment/               # Moteurs d'Enrichissement
│   │   └── company_enricher.py       # API Gouv Recherche Entreprises (SIREN, Dirigeants) & DNS MX
│   │
│   └── llm/                      # Agents IA Exploratoires (Optionnels)
│       └── browser_agent.py          # Browser-Use piloté par Gemini / OpenRouter
│
├── core/                         # Moteur Fondamental & Persistance
│   ├── config.py                 # Chemins, .env et paramètres de configuration
│   ├── mission_store.py          # Gestionnaire SQLite canonique unique (dédoublonnage, fusions)
│   ├── browser.py                # Gestionnaire Playwright (anti-détection, stealth)
│   └── notifier.py               # Alertes et rapports WhatsApp (CallMeBot)
│
├── data/                         # Stockage Unique (Zéro fichier orphelin JSON/CSV)
│   └── freelanceflow.db          # Base SQLite consolidée (missions, contacts, levées, pitches)
│
├── profiles/                     # Sessions et profils persistants
│   ├── linkedin/                 # Profil Chrome persistant LinkedIn
│   └── linkedin_storage_state.json # Snapshot réutilisable de la session connectée
│
├── tests/                        # Suite complète de tests unitaires (104 tests, 100% OK)
├── main.py                       # 🌟 Point d'entrée CLI unifié
└── AGENTS.mmd                    # Diagramme d'architecture Mermaid
```

---

## 🚀 2. Démarrage Rapide

### Installation
```bash
# 1. Cloner et installer l'environnement
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

# 2. Configurer les variables d'environnement (.env)
cp .env.example .env
# Renseigner vos clés si vous souhaitez les alertes WhatsApp ou l'agent LLM
```

---

## ⚡ 3. Les Commandes Principales (CLI)

### A. Le Master Pipeline (Tout exécuter en 1 commande)
Enchaîne en un seul passage l'intégralité de l'écosystème : Missions France, International ($ USD), Levées de fonds, Décideurs LinkedIn, Pitches Fondateurs et Détecteur de nouvelles plateformes.
```bash
python main.py master -q SRE DevOps --location ile-de-france --min-tjm 550 -p 1 --linkedin-posts 10
```

### B. Missions Internationales en Dollars ($ USD) (RemoteOK & WeWorkRemotely)
Collecte des opportunités Full Remote mondiales rémunérées en dollars (0$ de coût LLM via API JSON et flux RSS officiels).
```bash
python main.py missions-intl -q devops sre cloud --min-tjm 400
```

### C. Posts LinkedIn & Décideurs (Session Persistante sans 2FA)
Extrait les annonces publiées sous forme de posts par des fondateurs, CTOs ou recruteurs.
```bash
# Connexion initiale unique (enregistre la session dans profiles/linkedin) :
python main.py login-linkedin

# Collecte autonome sans mot de passe :
python main.py linkedin-posts -k "freelance (DevOps OR SRE OR Cloud)" -n 25 --headless
```

### D. Cartographie des Sources & Détecteur Web Live (Radar de Marché)
Maintient l'inventaire complet des 89+ sources du marché (P1, P2, P3) et sonde activement les moteurs de recherche pour découvrir de nouvelles plateformes.
```bash
# Affichage de la cartographie complète et de l'audit qualité :
python main.py scout-sources

# Lancement du scraper web live pour dénicher de nouveaux sites :
python main.py scout-sources --search
```

### E. Intelligence B2B : Corrélation Levées ➔ Pitches Fondateurs
Croise les startups ayant levé des fonds ce mois-ci avec la liste des fondateurs/CTOs et génère automatiquement des emails d'approche DevOps/SRE ciblés.
```bash
python main.py match-fundings --limit 30 --display 3
```

### F. Surveillance TLScontact Tunis

Dans `.env`, renseignez `TLS_EMAIL`, `TLS_PASSWORD`, `WHATSAPP_PHONE` et
`WHATSAPP_API_KEY` (ne partagez ni ce fichier ni `profiles/tls_storage_state.json`).
Vérifiez d'abord le canal d'alerte avec `python main.py test-notify`, puis lancez :

```bash
python main.py tls --interval 15 --heartbeat 24
```

Le moniteur réutilise la session sauvegardée et renouvelle d'abord la session courte
via le SSO. Si une reconnexion est nécessaire, il utilise les identifiants configurés
et tente de résoudre un reCAPTCHA avec reCognizer ; les modèles peuvent nécessiter
un téléchargement initial. La session n'est enregistrée qu'après retour sur le compte.
Le navigateur reste visible par défaut ; `--headless` est facultatif.

La résolution automatique et la disponibilité des créneaux ne sont pas garanties :
TLScontact peut demander une validation humaine, un 2FA ou bloquer la connexion.
Après trois échecs de CAPTCHA ou un refus de connexion, le moniteur s'arrête pour
éviter les tentatives répétées. Dans ce cas, lancez `python main.py login-tls`,
validez manuellement la connexion puis relancez le moniteur. Un refus CallMeBot
`403` signifie que WhatsApp n'est pas opérationnel : vérifiez l'activation du bot,
le numéro et la clé, puis retestez avant de compter sur les alertes.

---

## 🖥️ 4. Utilisation dans PyCharm / IntelliJ IDEA

Le dossier `.idea/runConfigurations/` contient toutes les configurations d'exécution préconfigurées. Dans la barre d'outils en haut de votre IDE, choisissez simplement :

| Configuration Run | Description |
|---|---|
| `🚀 FreelanceFlow - Master Pipeline (All in One)` | **La commande Maître** : exécute l'intégralité du pipeline en un seul clic |
| `🌍 International - RemoteOK and WWR (USD)` | Collecte ciblée des contrats Full Remote mondiaux en $ USD |
| `🎯 B2B Pitches - Match Fundings to Founders` | Génère les cold emails d'approche commerciale post-levée |
| `🔭 Scout - Discover and Probe New Sources` | Cartographie des 89+ sources et détection live sur le web |
| `Playwright All Sources - Scrape All` | Scraping consolidé de toutes les plateformes françaises |
| `LinkedIn - Scrape Recent Posts and Leads` | Extraction des posts et décideurs avec session persistante |
| `Funding - Scrape Tech Fundings` | Scraping Maddyness & FrenchWeb des financements récents |

---

## 💾 5. Base de Données Unique `freelanceflow.db`

Toutes les données sont consolidées dans un fichier SQLite unique [data/freelanceflow.db](file:///home/ahmed/IdeaProjects/browser-use-demo/data/freelanceflow.db) :

- `missions` : Opportunités France & Internationales consolidées et dédoublonnées.
- `contacts` : Décideurs, fondateurs, CTOs et recruteurs avec coordonnées vérifiées.
- `companies` : Entreprises qualifiées avec SIREN, domaine web et MX vérifiés.
- `fundings` : Tours de table (Seed, Série A/B) avec montants et fonds d'investissement.
- `outreach_pitches` : Propositions commerciales d'infrastructure cloud prêtes à l'envoi.
- `discovered_sources` : Registre des 89+ plateformes certifiées et découvertes web live.

---

## 🧪 6. Tests Unitaires

Le projet dispose d'une suite de **104 tests unitaires** couvrant l'ensemble des modules, scrapers, normalisations et persistance SQLite :

```bash
python -m unittest discover -s tests -v
# Ran 104 tests in ~1.5s - OK (100% de réussite)
```

---

## 🤖 7. Développement de Nouveaux Connecteurs & Skill Antigravity

Pour ajouter une nouvelle source en parallèle via des sous-agents IA (0$ LLM, sessions persistantes et tests complets) :
- Consulter le [Guide de Développement de Connecteurs](file:///home/ahmed/IdeaProjects/browser-use-demo/docs/guides/source_connector_development.md).
- Utiliser le Skill Antigravity `source-connector-builder` : [.agents/skills/source-connector-builder/SKILL.md](file:///home/ahmed/IdeaProjects/browser-use-demo/.agents/skills/source-connector-builder/SKILL.md).
- Scaffold rapide :
  ```bash
  python .agents/skills/source-connector-builder/scripts/scaffold_connector.py <source_name> <url> [--auth]
  ```

