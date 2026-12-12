---
sessionId: session-261114-202727-1th3
---

# Requirements

### Objectif
Améliorer le taux de réussite du reCAPTCHA dans le TLS Watcher de ~30% à ~60-65%.

### Contexte
- **Taux actuel** : ~30% (28/94 vérifications sur logs #187-#286)
- **Fichiers cibles** : `core/recaptcha.py`, `agents/playwright/tls_watcher.py`

### Causes d'échec identifiées

| Erreur | Fréquence | Gravité |
|--------|-----------|---------|
| `borne d'incendie not yet scheduled` | ~25 | 🔴 Critique |
| `Exceeded maximum retry times of 4` | ~30 | 🟠 Élevée |
| `Images amount must equal 9 or 16. Is: 8/15/0` | ~5 | 🟠 Élevée |
| `tracteurs not yet scheduled` | ~3 | 🔴 Critique |
| `Element is not attached to the DOM` | ~2 | 🟡 Moyenne |

### Améliorations

1. **Labels manquants** : Ajouter `borne d'incendie` (singulier avec apostrophe) et `tracteurs` dans `_FRENCH_LABELS` — ✓ Fait
2. **Retries 3→5** : Augmenter max_retries dans `solve_recaptcha_with_retry` — ✓ Fait
3. **Validation grille** : Vérifier le nombre d'images (9 ou 16) avant d'appeler reCognizer — ✓ Fait
4. **Stabilité CAPTCHA** : Attendre que le widget soit stable avant screenshot — ✓ Fait
5. **todo.md** : Suivi des tâches une par une — ✓ Fait
6. **Logs détaillés** : Capturer le label du reCAPTCHA, la taille de la grille, et un résumé des échecs — ✓ Fait

# Technical Design

### Current Implementation
- `core/recaptcha.py` : `_FRENCH_LABELS` mappe les labels français vers anglais; `GridChallenger.detect_tiles` valide la grille après détection; `solve_recaptcha` lance reCognizer avec `retry_times=4` interne
- `agents/playwright/tls_watcher.py` : `solve_recaptcha_with_retry(max_retries=3)` avec reload entre retries; `_reload_and_refill_keycloak` re-remplit les identifiants

### Proposed Changes

#### 1. Labels manquants (`core/recaptcha.py`)
- Ajouter : `"borne d'incendie": "fire hydrant"` (singulier avec apostrophe - seul `"bornes incendie"` existe)
- Ajouter : `"tracteurs": "tractor"` (reCognizer connait "tractor" dans YOLOv8)

#### 2. Retries 3→5 (`agents/playwright/tls_watcher.py`)
- `solve_recaptcha_with_retry(self, page, max_retries=3)` → `max_retries=5`
- Tous les appels : `solve_recaptcha_with_retry(page, max_retries=3)` → `max_retries=5`

#### 3. Validation grille (`core/recaptcha.py`)
- Dans `detect_tiles` : compter les tiles `.rc-imageselect-tile` AVANT de faire le screenshot
- Si tile_count != 9 et tile_count != 16 : lever `RuntimeError("Grille invalide")` pour forcer un reload

#### 4. Stabilité CAPTCHA (`core/recaptcha.py`)
- Avant `screenshot()` : `await frame.locator("#rc-imageselect-target").wait_for(state="visible")` + `time.sleep(2)`
- Gérer `Element is not attached to the DOM` avec un retry interne

### Estimation d'impact
| Amélioration | Gain |
|---|---|
| Labels manquants | +10% |
| 5 retries | +15% |
| Grille valide | +5% |
| CAPTCHA stable | +5% |
| **Total** | **~60-65%** |

### Implémentation terminée
Toutes les améliorations ont été implémentées et validées syntaxiquement le 2026-11-19.
Les logs détaillés (labels, grilles, résumé des échecs) ont été ajoutés le 2026-11-19 pour permettre l'amélioration itérative du script.