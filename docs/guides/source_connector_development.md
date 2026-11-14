# 🛠️ Guide & Référence : Développement de Connecteurs Multi-Agents

Ce guide synthétise l'architecture et la méthode éprouvée pour concevoir, tester et intégrer des connecteurs de scraping de missions tech en parallèle avec des sous-agents IA.

---

## 🧭 Sommaire

1. [Philosophie 0$ LLM & MissionStore](#-1-philosophie-0-llm--missionstore)
2. [Méthodologie Multi-Agents en Parallèle](#-2-méthodologie-multi-agents-en-parallèle)
3. [Structure Canonique d'un Connecteur](#-3-structure-canonique-dun-connecteur)
4. [Gestion des Comptes & Sessions Persistantes](#-4-gestion-des-comptes--sessions-persistantes)
5. [Protocole de Test et Smoke Test Live](#-5-protocole-de-test-et-smoke-test-live)
6. [Générateur Automatisé (Scaffolding)](#-6-générateur-automatisé-scaffolding)

---

## 🎯 1. Philosophie 0$ LLM & MissionStore

- **Un connecteur par source** : Chaque source (Malt, Free-Work, RemoteOK, etc.) possède son propre script dans `agents/playwright/<source>_scraper.py`.
- **0$ LLM pour le scraping** : L'extraction privilégie les flux JSON cachés, les endpoints d'hydratation Next.js/Nuxt, les requêtes GraphQL publiques ou les sélecteurs Playwright déterministes. Le scraping n'utilise aucun jeton d'IA pour parser du HTML.
- **Délégation unique à MissionStore** : Le scraper n'insère rien directement dans SQLite et ne crée pas de fichiers CSV ou JSON dispersés. Il retourne des dictionnaires d'items normalisés à `MissionStore.save_and_export()` qui centralise, déduplique et indexe dans `data/freelanceflow.db`.

---

## 👥 2. Méthodologie Multi-Agents en Parallèle

Pour automatiser rapidement plusieurs sources (ex: 4 sources d'un coup) :

1. **Découpage strict des périmètres** :
   - Chaque sous-agent reçoit une source unique et ses fichiers dédiés : `agents/playwright/<source>_scraper.py` et `tests/test_<source>_scraper.py`.
   - Aucun agent ne modifie `main.py` de manière concurrente pour éviter les conflits d'édition.
2. **Brief précis avec Critères d'Acceptation ("Definition of Done")** :
   - Écriture du connecteur canonique.
   - Écriture du test unitaire mocké.
   - Exécution d'un Smoke Test Live sur des données réelles (vérification qu'au moins 1 annonce est extraite).
   - Rapport clair au coordinateur.
3. **Consolidation par le Coordinateur** :
   - Enregistrement des nouvelles commandes CLI dans `main.py`.
   - Mise à jour du flag `automated=True` dans `agents/intelligence/source_catalog.py`.
   - Exécution de l'ensemble de la suite de tests (`python -m unittest discover -s tests`).

---

## 📐 3. Structure Canonique d'un Connecteur

Chaque connecteur respecte les signatures suivantes :

```python
class SourceScraper:
    def __init__(self, queries=None, location="france", min_tjm=500, output_dir=DATA_DIR, headless=True, **kwargs):
        ...
        
    def normalize_item(self, raw_item: dict) -> Optional[dict]:
        ...
        
    async def scrape_all(self, max_items_per_query: int = 50) -> dict:
        ...
```

Les champs normalisés obligatoires dans le dictionnaire retourné par `normalize_item` :
- `id` : identifiant unique de l'annonce sur la source.
- `slug` : clé unique globale (`f"{self.source_id}-{raw_id}"`).
- `title` : intitulé du poste.
- `company` : nom de l'entreprise cliente ou de l'ESN ("Confidentiel" par défaut).
- `tjm_label`, `tjm_min`, `tjm_max` : informations financières extraites.
- `location` : ville, région ou "France / Remote".
- `remote_mode` : "full", "partial", ou "none".
- `contracts` : `["freelance"]`.
- `url` : lien direct vers l'annonce.
- `description` : descriptif tronqué à 3000 caractères.

---

## 🔐 4. Gestion des Comptes & Sessions Persistantes

Pour les plateformes nécessitant un compte (ex: LinkedIn, Malt, Comet) :

1. **Phase 1 - Connexion Interactive Unique** :
   - L'utilisateur lance `python main.py login-<source>`.
   - Une fenêtre Chrome réelle s'ouvre avec un profil persistant dans `profiles/<source>/`.
   - L'utilisateur valide ses identifiants et le 2FA (SMS, code par email, validation mobile).
   - Dès la détection de la session active, le script exporte un snapshot dans `profiles/<source>_storage_state.json`.

2. **Phase 2 - Exécutions Autonomes 100% Headless** :
   - Toutes les commandes automatisées rechargent directement `storage_state='profiles/<source>_storage_state.json'`.
   - Aucun mot de passe n'est manipulé, aucun captcha n'est déclenché.

---

## 🧪 5. Protocole de Test et Smoke Test Live

Pour valider le connecteur :

```bash
# 1. Exécuter le test unitaire du connecteur (< 0.2s)
.venv/bin/python -m unittest tests/test_<source>_scraper.py

# 2. Exécuter un smoke test live réel (extrait 1 à 3 annonces réelles)
.venv/bin/python -c "
import asyncio
from agents.playwright.<source>_scraper import <Source>Scraper
res = asyncio.run(<Source>Scraper(queries=['DevOps'], min_tjm=0).scrape_all(max_items_per_query=3))
print('SMOKE TEST RESULT :', res)
"

# 3. Vérifier l'insertion dans la base SQLite
sqlite3 data/freelanceflow.db "SELECT count(*) FROM missions WHERE source = '<source>';"

# 4. Lancer la suite de non-régression globale
.venv/bin/python -m unittest discover -s tests -v
```

---

## ⚡ 6. Générateur Automatisé (Scaffolding)

Un script helper est mis à disposition pour générer l'architecture d'un nouveau connecteur en 1 seconde :

```bash
python .agents/skills/source-connector-builder/scripts/scaffold_connector.py malt https://www.malt.fr --auth
```
Ce script crée instantanément le squelette dans `agents/playwright/malt_scraper.py` et le test unitaire `tests/test_malt_scraper.py`.
