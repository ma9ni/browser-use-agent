"""
Playwright Agent: TLScontact Tunis Slot Watcher.
Agent 100% autonome, zéro dollar de coût LLM, spécialisé dans la surveillance
des créneaux de rendez-vous TLScontact pour le centre de Tunis.
"""

import asyncio
import datetime
import hashlib
import json
import os
import random
import re
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlparse
from playwright.async_api import TimeoutError as PlaywrightTimeoutError, Page as PWPage

from core.config import (
    TLS_TUNIS_URL,
    TLS_USER_PROFILE_DIR,
    PROFILES_DIR,
    SCREENSHOTS_DIR,
    TLS_EMAIL,
    TLS_PASSWORD,
)
from core.browser import BrowserManager
from core.notifier import (
    notify_slot_detected,
    notify_critical_error,
    send_heartbeat_report,
)


TLS_STORAGE_STATE_PATH = PROFILES_DIR / "tls_storage_state.json"
AUTHENTICATED_URL_MARKERS = ("travel-groups", "services", "appointment-booking")
CALENDAR_ALERTS_DIR = SCREENSHOTS_DIR / "calendar_alerts"
CALENDAR_ROOT_SELECTOR = (
    ".calendar-container, .appointment-calendar, [class*='calendar'], "
    "[id*='calendar'], [role='grid'], table"
)


def _normalize_status_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text or "").lower())
    without_accents = "".join(char for char in decomposed if not unicodedata.combining(char))
    without_apostrophes = without_accents.replace("'", " ").replace("’", " ")
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", without_apostrophes)).strip()


NO_SLOT_MARKERS = tuple(
    _normalize_status_text(marker)
    for marker in (
        "Nous n'avons actuellement plus de créneaux de rendez-vous disponibles",
        "Aucun créneau n'est disponible pour le moment",
        "Aucun créneau n'est disponible",
        "Aucun créneau disponible",
        "No appointment slots available",
        "No appointment slots are available",
        "No appointments available",
        "No slots available",
        "Currently no appointments available",
    )
)


def _contains_no_slot_message(*texts: str) -> bool:
    normalized_text = _normalize_status_text(" ".join(text or "" for text in texts))
    return any(marker in normalized_text for marker in NO_SLOT_MARKERS)


def _calendar_text_patterns(text: str) -> tuple[list[str], list[str]]:
    date_patterns = re.findall(
        r"\b\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?\b|"
        r"\b\d{1,2}\s+(?:janvier|février|fevrier|mars|avril|mai|juin|juillet|"
        r"août|aout|septembre|octobre|novembre|décembre|decembre|jan|feb|mar|"
        r"apr|may|jun|jul|aug|sep|oct|nov|dec)(?:\s+\d{4})?\b",
        text or "",
        flags=re.IGNORECASE,
    )
    time_patterns = re.findall(r"\b(?:[01]?\d|2[0-3])[:h][0-5]\d\b", text or "", flags=re.IGNORECASE)
    return list(dict.fromkeys(date_patterns)), list(dict.fromkeys(time_patterns))


def _confirmed_calendar_slots(controls: list[dict]) -> list[str]:
    confirmed = []
    semantic_slot_classes = {
        "slot",
        "appointment-slot",
        "slot-available",
        "btn-slot",
        "available-slot",
        "time-slot",
    }
    for control in controls or []:
        if not control.get("visible") or control.get("disabled") or not control.get("interactive"):
            continue
        class_tokens = {
            token.replace("_", "-").lower()
            for token in str(control.get("class_name") or "").split()
        }
        data_available = str(control.get("data_available") or "").strip().lower() in {"true", "1", "yes"}
        accessible_label = _normalize_status_text(control.get("aria_label", ""))
        aria_confirms_slot = "available" in accessible_label and (
            "slot" in accessible_label or "appointment" in accessible_label
        )
        label = str(control.get("text") or control.get("aria_label") or control.get("title") or "").strip()
        _, time_patterns = _calendar_text_patterns(label)
        tag_name = str(control.get("tag_name") or "").lower()
        role = str(control.get("role") or "").lower()
        active_time_control = bool(time_patterns) and (
            tag_name in {"button", "a"} or role == "button"
        )
        if not (
            class_tokens.intersection(semantic_slot_classes)
            or data_available
            or aria_confirms_slot
            or active_time_control
        ):
            continue
        confirmed.append(label or "Créneau activé")
    return list(dict.fromkeys(confirmed))


def _generic_calendar_candidates(controls: list[dict]) -> list[dict]:
    candidates = []
    for control in controls or []:
        if not control.get("visible") or control.get("disabled") or not control.get("interactive"):
            continue
        text = " ".join(
            str(control.get(field) or "") for field in ("text", "aria_label", "title", "class_name")
        )
        dates, times = _calendar_text_patterns(text)
        if dates or times or re.search(r"\b(?:date|day|time|hour|slot)\b", text, re.IGNORECASE):
            candidates.append(control)
    return candidates


def _record_calendar_hash(calendar_html: str, month_idx: int, directory: Path | str) -> tuple[str, str | None]:
    digest = hashlib.sha256((calendar_html or "").encode("utf-8")).hexdigest()
    hash_path = Path(directory) / f"calendar_hash_month_{month_idx}.txt"
    hash_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        previous_hash = hash_path.read_text(encoding="utf-8").strip() or None
    except OSError:
        previous_hash = None
    hash_path.write_text(digest, encoding="utf-8")
    return digest, previous_hash


def tls_storage_state_is_valid(path: Path | str = TLS_STORAGE_STATE_PATH) -> bool:
    """Vérifie qu'un snapshot TLS lisible contient au moins un cookie non expiré."""
    state_path = Path(path)
    if not state_path.is_file():
        return False
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, json.JSONDecodeError):
        return False
    cookies = state.get("cookies") if isinstance(state, dict) else None
    if not isinstance(cookies, list):
        return False
    now = time.time()
    return any(
        isinstance(cookie, dict)
        and cookie.get("value")
        and str(cookie.get("domain") or "").lower().lstrip(".").endswith("tlscontact.com")
        and (float(cookie.get("expires", -1) or -1) < 0 or float(cookie.get("expires", -1)) > now)
        for cookie in cookies
    )


def tls_short_session_needs_refresh(
    path: Path | str = TLS_STORAGE_STATE_PATH,
    refresh_margin_seconds: int = 20 * 60,
) -> bool:
    """Indique si le jeton applicatif tls_id doit être renouvelé via le SSO."""
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, TypeError, json.JSONDecodeError):
        return True
    cookies = state.get("cookies", []) if isinstance(state, dict) else []
    deadline = time.time() + refresh_margin_seconds
    return not any(
        isinstance(cookie, dict)
        and cookie.get("name") == "tls_id"
        and str(cookie.get("domain") or "").lower().lstrip(".").endswith("tlscontact.com")
        and float(cookie.get("expires", -1) or -1) > deadline
        for cookie in cookies
    )


async def save_tls_browser_state(context, path: Path | str = TLS_STORAGE_STATE_PATH) -> Path:
    """Sauvegarde cookies, localStorage et sessionStorage nécessaires au SSO TLS."""
    state_path = Path(path).resolve()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state = await context.storage_state()
    session_storage_by_origin = {}
    for page in context.pages:
        if page.is_closed():
            continue
        try:
            origin = await page.evaluate("window.location.origin")
            if not str(origin).startswith(("http://", "https://")):
                continue
            items = await page.evaluate(
                "Object.entries(window.sessionStorage).map(([name, value]) => ({name, value}))"
            )
            session_storage_by_origin[origin] = items
        except Exception:
            continue

    state["_sessionStorage"] = session_storage_by_origin
    fd, temporary_path = tempfile.mkstemp(prefix=".tls-state-", dir=state_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(state, output, ensure_ascii=False)
        os.replace(temporary_path, state_path)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)
    return state_path


async def interactive_tls_login(timeout_seconds: int = 900) -> Path:
    """Ouvre TLS dans Chrome pour une connexion et un CAPTCHA réalisés par l'utilisateur."""
    manager = BrowserManager(user_data_dir=TLS_USER_PROFILE_DIR, headless=False)
    try:
        context, page = await manager.start()
        await page.goto(TLS_TUNIS_URL, wait_until="domcontentloaded", timeout=30000)
        print("\n🔐 Connexion TLScontact interactive")
        print("1. Cliquez sur « Prendre rendez-vous » puis « SE CONNECTER ».")
        print("2. Connectez-vous et réalisez vous-même le CAPTCHA/2FA si TLS le demande.")
        print("3. Laissez la fenêtre ouverte jusqu'au message de confirmation.\n")

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if any(marker in page.url for marker in AUTHENTICATED_URL_MARKERS):
                await save_tls_browser_state(context, TLS_STORAGE_STATE_PATH)
                print(f"✅ Session TLS sauvegardée : {TLS_STORAGE_STATE_PATH}")
                return TLS_STORAGE_STATE_PATH
            await page.wait_for_timeout(1000)
        raise TimeoutError(
            "Connexion TLS non détectée dans le délai imparti. Relancez `python main.py login-tls`."
        )
    finally:
        await manager.stop()


class TLSWatcherError(RuntimeError):
    """Exception de base qualifiée pour les anomalies du watcher TLScontact."""

    def __init__(self, error_type: str, message: str, url: str = ""):
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.url = url


class TLSContactWatcher:
    """Agent autonome de surveillance des rendez-vous TLScontact Tunis."""

    def __init__(
        self,
        headless: bool = False,
        timeout_sec: int = 60,
        months_to_check: int = 3,
        alert_on_critical: bool = True,
        session_state_path: Path | str = TLS_STORAGE_STATE_PATH,
    ):
        self.headless = headless
        self.timeout_sec = timeout_sec
        self.months_to_check = months_to_check
        self.alert_on_critical = alert_on_critical
        self.session_state_path = Path(session_state_path).resolve()

    async def save_session_state(self, context) -> None:
        """Persiste cookies et stockages éventuellement rafraîchis par TLScontact."""
        await save_tls_browser_state(context, self.session_state_path)

    async def detect_anti_bot_block(self, page) -> str | None:
        """Détecte si la page est bloquée par un écran Cloudflare Turnstile ou similaire."""
        try:
            title = (await page.title()).lower()
            body_text = await page.locator("body").inner_text(timeout=2000)
        except Exception:
            return None

        combined = f"{title}\n{body_text.lower()}"
        if "sorry, you have been blocked" in combined or "you are unable to access" in combined:
            return "Accès refusé par Cloudflare avant l'authentification ; le reCAPTCHA n'a pas été atteint."

        cloudflare_markers = [
            "performing security verification",
            "verify you are human",
            "vérification de sécurité",
            "vérifiez que vous êtes humain",
            "just a moment...",
            "un instant...",
        ]
        for marker in cloudflare_markers:
            if marker in combined:
                return "Page bloquée par la vérification anti-bot Cloudflare (Verify you are human)."
        return None

    async def wait_for_cloudflare(self, page, timeout_sec: int = 60) -> None:
        """Laisse une vérification transitoire se terminer avant de signaler le blocage.
        
        Supporte Cloudflare v3 (widget invisible) qui ne bloque pas la page
        mais ajoute un délai. Timeout augmenté à 60s par défaut.
        """
        block = await self.detect_anti_bot_block(page)
        if not block:
            return
        if block.startswith("Accès refusé"):
            raise TLSWatcherError("CLOUDFLARE_BLOCK", block, page.url)

        print(f"⏳ Vérification Cloudflare en cours (attente maximale : {timeout_sec}s)...")
        deadline = time.monotonic() + timeout_sec
        reload_tried = False
        while time.monotonic() < deadline:
            await page.wait_for_timeout(2000)
            block = await self.detect_anti_bot_block(page)
            if not block:
                print("✅ Vérification Cloudflare terminée.")
                return
            if block.startswith("Accès refusé"):
                break
            # Si on approche de la limite et que le widget invisible (v3) persiste,
            # tenter un reload pour forcer la régénération du token
            if not reload_tried and (deadline - time.monotonic()) < 10:
                print("🔄 Cloudflare persiste → Rafraîchissement de la page...")
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=15000)
                    await page.wait_for_timeout(3000)
                    reload_tried = True
                    # Reset deadline après reload
                    deadline = time.monotonic() + 20
                except Exception:
                    pass
        # Si le widget invisible (v3) est toujours présent mais ne bloque pas,
            # on continue quand même — le token CF peut être valide même si le badge est visible
        body_text_lower = ""
        try:
            body_text_lower = (await page.locator("body").inner_text(timeout=2000)).lower()
        except Exception:
            pass
        # Si c'est juste le widget v3 ("verify you are human" badge), on continue
        if "verify you are human" in body_text_lower and "just a moment" not in body_text_lower:
            print("⚠️  Widget Cloudflare v3 détecté mais non bloquant → Continuation...")
            return
        raise TLSWatcherError("CLOUDFLARE_BLOCK", block, page.url)

    async def detect_missing_dossier(self, page) -> str | None:
        """
        Vérifie sur la page /travel-groups si le dossier a été supprimé ou retiré
        ('Aucune demande créée' / 'No application created').
        """
        try:
            body_text = await page.locator("body").inner_text(timeout=3000)
        except Exception:
            return None

        empty_markers = [
            "aucune demande créée",
            "aucune demande creee",
            "no application created",
            "no applications found",
        ]
        lower_text = body_text.lower()
        for marker in empty_markers:
            if marker in lower_text:
                return (
                    "La page 'Gestionnaire des demandes' affiche « Aucune demande créée ». "
                    "Le dossier (ex: Latifa NABLI) a été retiré, supprimé ou a expiré sur TLScontact."
                )
        return None

    async def get_dossier_summary(self, page) -> str:
        """Extrait le nom et le numéro de groupe du dossier affiché sur /travel-groups."""
        try:
            row_text = await page.locator("main, .tls-table, table, [class*='group'], body").first.inner_text(timeout=2000)
            lines = [line.strip() for line in row_text.splitlines() if line.strip()]
            for i, line in enumerate(lines):
                if "29310587" in line or "nabli" in line.lower() or "latifa" in line.lower():
                    snippet = " | ".join(lines[max(0, i - 1): min(len(lines), i + 3)])
                    return snippet[:160]
        except Exception:
            pass
        return "Dossier détecté"

    async def handle_cookies(self, page):
        """Accepte ou ferme les bannières de cookies si présentes."""
        try:
            btn = page.locator(
                "button.osano-cm-accept-all:visible, "
                "button:has-text('Accept All'):visible, "
                "#onetrust-accept-btn-handler:visible, "
                "button:has-text('Tout accepter'):visible, "
                "button:has-text('Accepter'):visible"
            ).first
            if await btn.is_visible(timeout=2500):
                print("🍪 Acceptation du bandeau cookies...")
                await btn.click()
                await page.wait_for_timeout(800)
        except Exception:
            pass

    async def wait_for_authenticated_page(self, context, current_page, timeout_sec: int = 30, include_auth: bool = True):
        """Suit la redirection de connexion, y compris si TLS ouvre un nouvel onglet."""
        deadline = time.monotonic() + timeout_sec
        latest_page = current_page

        while time.monotonic() < deadline:
            open_pages = [candidate for candidate in context.pages if not candidate.is_closed()]
            for candidate in reversed(open_pages):
                if candidate.url and candidate.url != "about:blank":
                    latest_page = candidate
                parsed = urlparse(candidate.url)
                is_account = (
                    parsed.scheme == "https"
                    and parsed.hostname == "visas-fr.tlscontact.com"
                    and any(marker in parsed.path for marker in AUTHENTICATED_URL_MARKERS)
                )
                is_auth = include_auth and parsed.scheme == "https" and parsed.hostname == "i2-auth.visas-fr.tlscontact.com"
                if is_account or is_auth:
                    if candidate is not current_page:
                        print("🗂️  Redirection TLS ouverte dans un nouvel onglet ; bascule automatique...")
                    candidate.set_default_timeout(self.timeout_sec * 1000)
                    try:
                        await candidate.bring_to_front()
                    except Exception:
                        pass
                    return candidate, True
            await asyncio.sleep(1)

        return latest_page, False

    async def solve_recaptcha_with_retry(self, page, max_retries: int = 5) -> bool:
        """
        Tente de résoudre le reCAPTCHA avec reCognizer, avec rafraîchissement de page entre chaque retry.
        
        Après chaque reload, le formulaire Keycloak est re-rempli car la page est reset.
        Gère les RuntimeError de reCognizer (labels non supportés) sans crash.
        Logs détaillés pour le debugging : labels, grilles, types d'erreur.
        
        Args:
            page: La page Playwright actuelle.
            max_retries: Nombre maximum de tentatives (défaut: 5).
        
        Returns:
            True si le reCAPTCHA a été résolu avec succès, False si toutes les tentatives ont échoué.
        """
        from core.recaptcha import solve_recaptcha
        
        # Collecte des erreurs pour le résumé final
        failed_attempts = []
        
        for attempt in range(1, max_retries + 1):
            print(f"🧩 [Tentative {attempt}/{max_retries}] Résolution du reCAPTCHA avec reCognizer...")
            try:
                await solve_recaptcha(page)
                print(f"✅ reCAPTCHA résolu avec succès (tentative {attempt}) !")
                return True
            except RuntimeError as exc:
                error_msg = str(exc)
                # Extraction du label du prompt si présent dans l'erreur
                label = ""
                if "not yet scheduled" in error_msg:
                    import re
                    match = re.search(r"label\s+(\S+)", error_msg)
                    if match:
                        label = f" [label: {match.group(1)}]"
                elif "Images amount" in error_msg:
                    match = re.search(r"Is:\s*(\d+)", error_msg)
                    if match:
                        label = f" [grid_size: {match.group(1)}]"
                
                error_summary = f"RuntimeError{label}: {error_msg[:100]}"
                failed_attempts.append(error_summary)
                print(f"❌ reCognizer RuntimeError (tentative {attempt}): {exc}")
                if attempt < max_retries:
                    print(f"🔄 Rafraîchissement de la page pour obtenir un nouveau reCAPTCHA...")
                    await self._reload_and_refill_keycloak(page)
                else:
                    raise
            except Exception as exc:
                error_summary = f"{type(exc).__name__}: {str(exc)[:100]}"
                failed_attempts.append(error_summary)
                print(f"❌ reCognizer a échoué (tentative {attempt}): {type(exc).__name__}: {exc}")
                if attempt < max_retries:
                    print(f"🔄 Rafraîchissement de la page pour obtenir un nouveau reCAPTCHA...")
                    try:
                        await self._reload_and_refill_keycloak(page)
                    except Exception as reload_exc:
                        print(f"⚠️  Échec du rafraîchissement de page: {reload_exc}")
                        if attempt == max_retries - 1:
                            return False
                else:
                    return False
        
        # Résumé détaillé des échecs pour le debugging
        print(f"\n{'='*60}")
        print(f"❌ reCognizer n'a pas pu résoudre le reCAPTCHA après {max_retries} tentatives.")
        print(f"📊 Résumé des échecs :")
        for i, summary in enumerate(failed_attempts, 1):
            print(f"   [{i}] {summary}")
        print(f"{'='*60}\n")
        return False

    async def _reload_and_refill_keycloak(self, page) -> None:
        """
        Rafraîchit la page Keycloak et re-remplit les identifiants.
        Après un reload, le formulaire est reset donc il faut re-remplir.
        """
        await page.reload(wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(3000)
        
        # Re-remplir les identifiants Keycloak après le reload
        if TLS_EMAIL and TLS_PASSWORD:
            try:
                username = page.locator("#username, input[name='username'], input[type='email']").first
                password = page.locator("#password, input[name='password'], input[type='password']").first
                if await username.count() > 0:
                    await username.fill(TLS_EMAIL)
                if await password.count() > 0:
                    await password.fill(TLS_PASSWORD)
                print("🔐 Identifiants re-remplis après rafraîchissement.")
            except Exception as e:
                print(f"⚠️  Impossible de re-remplir les identifiants: {e}")
        
        # Vérifier que le reCAPTCHA est bien présent après le reload
        recaptcha = page.locator("iframe[title*='reCAPTCHA'], iframe[src*='recaptcha']").first
        if await recaptcha.count() == 0:
            print("⚠️  reCAPTCHA non trouvé après rafraîchissement, attente...")
            await page.wait_for_timeout(5000)
            recaptcha = page.locator("iframe[title*='reCAPTCHA'], iframe[src*='recaptcha']").first
            if await recaptcha.count() == 0:
                raise TLSWatcherError(
                    "TLS_RECAPTCHA_RETRY_EXHAUSTED",
                    "reCAPTCHA non trouvé après rafraîchissement de la page.",
                    page.url,
                )

    async def authenticate_tls_page(self, context, page):
        """Reconnecte une fois, puis exige une redirection effective vers le compte.
        
        Gère à la fois le formulaire Keycloak (i2-auth) et le formulaire TLScontact direct (visas-fr).
        Utilise solve_recaptcha_with_retry pour les retries avec rafraîchissement de page.
        """
        parsed = urlparse(page.url)
        # Accepter à la fois Keycloak (i2-auth) et le formulaire TLScontact direct (visas-fr)
        is_keycloak = parsed.scheme == "https" and parsed.hostname == "i2-auth.visas-fr.tlscontact.com"
        is_tls_login = (
            parsed.scheme == "https" 
            and parsed.hostname == "visas-fr.tlscontact.com" 
            and "/login" in parsed.path
        )
        if not (is_keycloak or is_tls_login):
            raise TLSWatcherError(
                "TLS_AUTH_FAILED", 
                f"Serveur d'authentification TLS inattendu (URL: {page.url})."
            )
        if not TLS_EMAIL or not TLS_PASSWORD:
            raise TLSWatcherError(
                "TLS_SESSION_REQUIRED",
                "Configurez TLS_EMAIL et TLS_PASSWORD ou lancez `python main.py login-tls`.",
                page.url,
            )

        # Trouver les champs du formulaire (Keycloak ou TLScontact)
        username = page.locator("#username, input[name='username'], input[type='email'], input[name='email']").first
        password = page.locator("#password, input[name='password'], input[type='password']").first
        if not await username.count() or not await password.count():
            raise TLSWatcherError(
                "TLS_HUMAN_CHALLENGE_REQUIRED",
                "Formulaire TLS inattendu ou vérification supplémentaire requise ; utilisez `python main.py login-tls`.",
                page.url,
            )
        
        # Remplir seulement si vide (déjà rempli par auto_reconnect parfois)
        if not await username.input_value() == TLS_EMAIL:
            await username.fill(TLS_EMAIL)
        if await password.input_value() == "":
            await password.fill(TLS_PASSWORD)
        
        # Résoudre le reCAPTCHA avec retry si présent
        recaptcha = page.locator("iframe[title*='reCAPTCHA'], iframe[src*='recaptcha']").first
        if await recaptcha.count():
            solved = await self.solve_recaptcha_with_retry(page, max_retries=5)
            if not solved:
                raise TLSWatcherError(
                    "TLS_RECAPTCHA_RETRY_EXHAUSTED",
                    f"reCognizer n'a pas pu résoudre le reCAPTCHA après 3 tentatives. Le prochain cycle de monitoring réessayera.",
                    page.url,
                )

        # Trouver le bouton de soumission (Keycloak OU TLScontact)
        submit = page.locator(
            "#kc-login, "
            "button[type='submit'], "
            "input[type='submit'], "
            "button:has-text('Se connecter'), "
            "button:has-text('SE CONNECTER'), "
            "a:has-text('Se connecter')"
        ).first
        if not await submit.count():
            raise TLSWatcherError("TLS_AUTH_FAILED", "Bouton de connexion TLS introuvable.", page.url)
        print(f"🖱️  Clic sur le bouton de connexion...")
        await submit.click()
        account, reached = await self.wait_for_authenticated_page(context, page, timeout_sec=45, include_auth=False)
        if not reached:
            raise TLSWatcherError(
                "TLS_AUTH_FAILED",
                "Connexion non confirmée : identifiants refusés, CAPTCHA ou vérification supplémentaire. "
                "Vérifiez le compte avec `python main.py login-tls`.",
                account.url,
            )
        print("✅ Connexion TLS confirmée.")
        return account

    async def refresh_short_session(self, context, page):
        """Renouvelle tls_id/tls_auth via la session Keycloak déjà enregistrée."""
        print("♻️  Renouvellement silencieux de la session courte TLS...")
        cookies = await context.cookies()
        preserved_cookies = [
            cookie for cookie in cookies if cookie.get("name") not in {"tls_auth", "tls_id"}
        ]
        await context.clear_cookies()
        if preserved_cookies:
            await context.add_cookies(preserved_cookies)

        await page.goto(
            "https://visas-fr.tlscontact.com/fr-fr/login",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        page, reached_account = await self.wait_for_authenticated_page(
            context,
            page,
            timeout_sec=45,
        )
        if reached_account and any(marker in page.url for marker in AUTHENTICATED_URL_MARKERS):
            print("✅ Session courte TLS renouvelée via Keycloak, sans CAPTCHA.")
            return page

        if "auth" in page.url:
            return await self.authenticate_tls_page(context, page)

        raise TLSWatcherError(
            "TLS_SESSION_REFRESH_ERROR",
            f"Le renouvellement silencieux n'a pas atteint le compte (URL: {page.url}).",
            page.url,
        )

    async def auto_reconnect_with_recaptcha(self, context, page) -> PWPage:
        """
        Reconnexion complète autonome : efface la session courte expirée,
        navigue vers le SSO via le flux normal (centre → Prendre RDV → modale Oui → Se connecter),
        remplit le formulaire Keycloak, résout le reCAPTCHA avec reCognizer,
        et sauvegarde la nouvelle session.
        
        Cette méthode est appelée quand la session Keycloak LONGUE a expiré
        (erreur TLS_SESSION_REQUIRED) pour rendre le monitoring 100% autonome.
        
        IMPORTANT : Suit exactement le même flux que check_once() pour garantir
        la compatibilité avec la structure réelle des pages TLScontact.
        """
        print("🔄 [AUTO-RECONNECT] Session Keycloak expirée → Reconnexion autonome avec reCognizer...")
        
        if not TLS_EMAIL or not TLS_PASSWORD:
            raise TLSWatcherError(
                "TLS_SESSION_REQUIRED",
                "Configurez TLS_EMAIL et TLS_PASSWORD pour la reconnexion automatique.",
                page.url if page else "",
            )

        # 0. Si on est déjà sur une page avec reCAPTCHA, le résoudre d'abord (avec retry)
        recaptcha_on_page = page.locator("iframe[title*='reCAPTCHA'], iframe[src*='recaptcha']").first
        if await recaptcha_on_page.count() > 0:
            print("🧩 reCAPTCHA détecté sur la page actuelle → Résolution avec retry...")
            solved = await self.solve_recaptcha_with_retry(page, max_retries=5)
            if solved:
                await page.wait_for_timeout(3000)
                print("✅ reCAPTCHA résolu !")
            else:
                print("⚠️  reCognizer n'a pas pu résoudre le reCAPTCHA, navigation vers une page propre...")

        # 1. Effacer TOUS les cookies pour une reconnexion propre
        print("🧹 Nettoyage complet des cookies expirés...")
        await context.clear_cookies()
        print("🍪 Tous les cookies ont été effacés pour une reconnexion propre.")

        # 2. Délai aléatoire pour paraître plus humain avant la navigation
        human_delay = random.uniform(2.0, 5.0)
        print(f"⏳ Délai aléatoire ({human_delay:.1f}s) avant navigation...")
        await page.wait_for_timeout(int(human_delay * 1000))

        # 3. Naviguer vers la page du centre TLScontact (flux normal)
        print("🌐 Navigation vers la page du centre TLScontact...")
        await page.goto(
            TLS_TUNIS_URL,
            wait_until="domcontentloaded",
            timeout=30000,
        )
        await page.wait_for_timeout(2000)

        # 4. Attendre que Cloudflare passe (comme dans check_once)
        await self.wait_for_cloudflare(page)

        # 5. Gérer les cookies (comme dans check_once)
        await self.handle_cookies(page)

        # 5. Cliquer sur "Prendre rendez-vous" (mêmes sélecteurs que check_once)
        print("🖱️  Clic sur 'Prendre rendez-vous'...")
        rdv_btn = page.locator(
            "button:has-text('Prendre rendez-vous'):visible, "
            "a:has-text('Prendre rendez-vous'):visible"
        ).first
        
        try:
            await rdv_btn.wait_for(state="visible", timeout=20000)
        except PlaywrightTimeoutError:
            # Retry après Cloudflare
            await self.wait_for_cloudflare(page)
            try:
                await rdv_btn.wait_for(state="visible", timeout=5000)
            except PlaywrightTimeoutError:
                print("⚠️  Bouton 'Prendre rendez-vous' non trouvé après retry")
        
        if await rdv_btn.count() > 0:
            await rdv_btn.click()
            await page.wait_for_timeout(1500)

        # 6. Répondre aux questions de la modale (mêmes sélecteurs que check_once)
        # Les modales utilisent button:has-text('Oui'), pas des radio buttons !
        print("📋 Réponse aux questions de la modale...")
        
        # Première question "Oui"
        ouis = page.locator("button:has-text('Oui'):visible")
        if await ouis.count() > 0:
            await ouis.first.click()
            await page.wait_for_timeout(1000)

        # Deuxième question "Oui" (si présente)
        ouis2 = page.locator("button:has-text('Oui'):visible")
        if await ouis2.count() > 0:
            await ouis2.last.click()
            await page.wait_for_timeout(1500)

        # 7. Attendre et cliquer sur "SE CONNECTER" dans la modale (comme check_once)
        print("🔐 Attente du bouton 'SE CONNECTER' dans la modale...")
        modal = page.locator("div.fixed:has(button:has-text('Oui')), div[role='dialog']").last
        modal_connect = modal.locator(
            "a:has-text('SE CONNECTER'), button:has-text('SE CONNECTER')"
        ).first
        
        try:
            await modal_connect.wait_for(state="visible", timeout=10000)
            # Utiliser evaluate pour bypass l'overlay qui bloque les clics normaux
            await modal_connect.evaluate("btn => btn.click()")
            print("✅ Clic sur 'SE CONNECTER' réussi (via evaluate) !")
        except PlaywrightTimeoutError:
            print("⚠️  Bouton 'SE CONNECTER' non trouvé dans la modale, tentative alternative...")
            # Alternative : chercher directement le lien de connexion
            connect_link = page.locator("a[href*='login']").first
            if await connect_link.count() > 0:
                await connect_link.evaluate("lnk => lnk.click()")
                print("✅ Clic sur lien login alternatif réussi !")
            else:
                print("❌ Aucun bouton de connexion trouvé")

        # 8. Attendre la redirection vers la page d'auth ou le compte
        print("⏳ Attente de la redirection...")
        page, reached_next = await self.wait_for_authenticated_page(
            context,
            page,
            timeout_sec=30,
        )

        # Vérifier si on est déjà authentifié (cas rare)
        if any(marker in page.url for marker in AUTHENTICATED_URL_MARKERS):
            print("✅ Reconnexion automatique réussie (redirection directe) !")
            return page

        # 9. Si on est sur Keycloak, remplir le formulaire + reCAPTCHA
        if "auth" in page.url or "i2-auth" in page.url:
            print("🔐 Formulaire Keycloak détecté → Remplissage automatique...")
            page = await self.authenticate_tls_page(context, page)
            return page

        # 10. Fallback : chercher un formulaire sur n'importe quelle page
        print("🔍 Recherche d'un formulaire de connexion sur la page actuelle...")
        username_field = page.locator("input[type='email'], input[name='username'], #username").first
        password_field = page.locator("input[type='password']").first
        
        if await username_field.count() > 0 and await password_field.count() > 0:
            print("🔐 Formulaire de connexion détecté → Remplissage automatique...")
            await username_field.fill(TLS_EMAIL)
            await password_field.fill(TLS_PASSWORD)
            
            # Résoudre le reCAPTCHA si présent
            recaptcha = page.locator("iframe[title*='reCAPTCHA'], iframe[src*='recaptcha']").first
            if await recaptcha.count():
                solved = await self.solve_recaptcha_with_retry(page, max_retries=5)
                if not solved:
                    raise TLSWatcherError(
                        "TLS_RECAPTCHA_RETRY_EXHAUSTED",
                        "reCognizer n'a pas pu résoudre le reCAPTCHA après 3 tentatives.",
                        page.url,
                    )
            
            # Soumettre le formulaire
            submit_btn = page.locator(
                "#kc-login, button[type='submit'], input[type='submit'], "
                "button:has-text('Se connecter'), button:has-text('SE CONNECTER')"
            ).first
            if await submit_btn.count() > 0:
                await submit_btn.click()
                await page.wait_for_timeout(3000)
                
                page, final_reached = await self.wait_for_authenticated_page(
                    context, page, timeout_sec=45
                )
                if final_reached and any(marker in page.url for marker in AUTHENTICATED_URL_MARKERS):
                    print("✅ Reconnexion automatique réussie via fallback !")
                    return page

        # Si tout a échoué, capturer un screenshot et lever l'erreur
        error_screenshot_path = SCREENSHOTS_DIR / f"auto_reconnect_error_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        await page.screenshot(path=str(error_screenshot_path), full_page=True)
        raise TLSWatcherError(
            "TLS_AUTO_RECONNECT_FAILED",
            f"Reconnexion automatique impossible (URL: {page.url}). "
            f"Screenshot sauvegardé: {error_screenshot_path.name}",
            page.url,
        )

    async def get_calendar_month_name(self, page: PWPage) -> str:
        """Détecte et extrait le nom du mois et de l'année affichés sur le calendrier."""
        try:
            name = await page.evaluate(
                """() => {
                    const monthNames = [
                        "janvier", "février", "mars", "avril", "mai", "juin",
                        "juillet", "août", "septembre", "octobre", "novembre", "décembre",
                        "january", "february", "march", "april", "may", "june",
                        "july", "august", "september", "october", "november", "december"
                    ];
                    // Sélecteurs standards de titres de calendriers (FullCalendar, Angular Material, etc.)
                    const selectors = [
                        ".fc-toolbar-title",
                        ".mat-calendar-period-button",
                        ".mat-calendar-period-button span",
                        "[class*='calendar-period']",
                        "[class*='month-title']",
                        "[class*='calendar-title']",
                        "[class*='month-header']",
                        "[class*='calendar-header']",
                        "[class*='current-month']",
                        ".fc-header-toolbar h2",
                        ".calendar-title"
                    ];
                    for (const sel of selectors) {
                        const el = document.querySelector(sel);
                        if (el && el.offsetParent !== null) {
                            const t = (el.innerText || "").trim();
                            if (t) return t;
                        }
                    }
                    // Recherche dans les éléments visibles contenant un mois
                    const candidates = Array.from(document.querySelectorAll("h1, h2, h3, h4, h5, button, span, strong, div"));
                    for (const el of candidates) {
                        if (el.children.length > 2) continue;
                        const t = (el.innerText || "").trim();
                        if (t.length > 35) continue;
                        const lower = t.toLowerCase();
                        for (const m of monthNames) {
                            if (lower.includes(m)) {
                                return t;
                            }
                        }
                    }
                    return "";
                }"""
            )
            return (name or "").strip()
        except Exception:
            return ""

    async def click_calendar_next_month(self, page: PWPage) -> bool:
        """Tente de cliquer sur le bouton 'Mois suivant' du calendrier avec détection multi-sélecteurs."""
        candidate_selectors = [
            "button.mat-calendar-next-button",
            "button.fc-next-button",
            "button[aria-label*='Next' i]",
            "button[aria-label*='Suivant' i]",
            "button[aria-label*='next' i]",
            "button[aria-label*='suivant' i]",
            ".mat-calendar-next-button",
            ".fc-next-button",
            "button.next-month",
            "button.btn-next",
            "[data-testid*='next-month']",
            "[data-testid*='calendar-next']",
            "button:has(svg.fa-chevron-right)",
            "button:has(svg[data-icon='chevron-right'])",
            "button:has(svg[data-icon='angle-right'])",
            "button:has(i.fa-chevron-right)",
            "button:has-text('›')",
            "button:has-text('»')",
            "button:has-text('>')",
            ".p-datepicker-next",
            "[aria-label='Next month']",
            "[aria-label='Mois suivant']",
        ]

        # 1. Tenter avec les sélecteurs Playwright
        for sel in candidate_selectors:
            try:
                btn = page.locator(sel).first
                if await btn.count() > 0 and await btn.is_visible(timeout=500):
                    if await btn.is_enabled():
                        await btn.scroll_into_view_if_needed()
                        await btn.click()
                        return True
                    else:
                        print("   ℹ️ Bouton 'Mois suivant' visible mais désactivé (fin de la plage de réservation disponible).")
                        return False
            except Exception:
                continue

        # 2. Fallback JavaScript pour chercher tout bouton/lien interactif de navigation
        try:
            clicked = await page.evaluate(
                """() => {
                    const btns = Array.from(document.querySelectorAll("button, [role='button'], a"));
                    for (const b of btns) {
                        if (b.offsetParent === null) continue;
                        const aria = (b.getAttribute('aria-label') || '').toLowerCase();
                        const title = (b.getAttribute('title') || '').toLowerCase();
                        const cls = (b.className || '').toString().toLowerCase();
                        const txt = (b.innerText || '').trim();
                        if (aria.includes('next') || aria.includes('suivant') ||
                            title.includes('next') || title.includes('suivant') ||
                            cls.includes('next-button') || cls.includes('fc-next') ||
                            cls.includes('next-month') ||
                            txt === '>' || txt === '›' || txt === '»') {
                            if (b.disabled || b.getAttribute('aria-disabled') === 'true') {
                                return 'disabled';
                            }
                            b.click();
                            return 'clicked';
                        }
                    }
                    return 'not_found';
                }"""
            )
            if clicked == "clicked":
                return True
            elif clicked == "disabled":
                print("   ℹ️ Bouton 'Mois suivant' désactivé via JS (fin de plage).")
                return False
            return False
        except Exception:
            return False

    async def get_calendar_snapshot(self, page: PWPage) -> dict:
        """Extrait le texte, le HTML et les contrôles visibles du bloc calendrier."""
        try:
            snapshot = await page.evaluate(
                """() => {
                    const isVisible = element => {
                        const style = window.getComputedStyle(element);
                        return element.getClientRects().length > 0 &&
                            style.display !== 'none' && style.visibility !== 'hidden';
                    };
                    const roots = Array.from(document.querySelectorAll(
                        '.calendar-container, .appointment-calendar, [class*="calendar"], ' +
                        '[id*="calendar"], [role="grid"], table'
                    )).filter(isVisible);
                    const score = element => (element.innerText || '').length +
                        element.querySelectorAll('button, [role="button"], a, [tabindex]').length * 20;
                    roots.sort((left, right) => score(right) - score(left));
                    const root = roots[0] || document.querySelector('main') || document.body;
                    const controls = Array.from(root.querySelectorAll(
                        'button, [role="button"], a, [tabindex], [class~="slot"], ' +
                        '[class*="slot-available"], [class*="appointment-slot"], [data-available]'
                    )).map(element => {
                        const className = typeof element.className === 'string'
                            ? element.className : (element.getAttribute('class') || '');
                        const ariaDisabled = element.getAttribute('aria-disabled') === 'true';
                        const slotSemantic = /(?:^|\\s)(slot|appointment-slot|slot-available|btn-slot|available-slot|time-slot)(?:\\s|$)/i.test(className);
                        const dataAvailable = ['true', '1', 'yes'].includes(
                            (element.getAttribute('data-available') || '').toLowerCase()
                        );
                        return {
                            text: (element.innerText || element.textContent || '').trim(),
                            tag_name: element.tagName.toLowerCase(),
                            role: element.getAttribute('role') || '',
                            class_name: className,
                            data_available: element.getAttribute('data-available') || '',
                            aria_label: element.getAttribute('aria-label') || '',
                            title: element.getAttribute('title') || '',
                            visible: isVisible(element),
                            disabled: Boolean(element.disabled) || ariaDisabled ||
                                /(?:^|\\s)(disabled|unavailable)(?:\\s|$)/i.test(className),
                            interactive: element.tagName === 'BUTTON' || element.tagName === 'A' ||
                                element.getAttribute('role') === 'button' || element.hasAttribute('tabindex') ||
                                slotSemantic || dataAvailable
                        };
                    });
                    return {
                        scope: root === document.body ? 'body' : root.tagName.toLowerCase(),
                        text: root.innerText || root.textContent || '',
                        html: root.innerHTML || '',
                        page_text: document.body ? (document.body.innerText || '') : '',
                        controls
                    };
                }"""
            )
            if isinstance(snapshot, dict):
                snapshot.setdefault("text", "")
                snapshot.setdefault("html", "")
                snapshot.setdefault("page_text", snapshot["text"])
                snapshot.setdefault("controls", [])
                return snapshot
        except Exception as error:
            print(f"   ⚠️ Extraction DOM du calendrier impossible : {error}")

        try:
            page_text = await page.locator("body").inner_text()
        except Exception:
            page_text = ""
        return {"scope": "body-fallback", "text": page_text, "page_text": page_text, "html": "", "controls": []}

    async def capture_calendar_screenshot(self, page: PWPage, screenshot_path: Path | str) -> bool:
        """Capture le bloc calendrier, avec une capture complète en solution de repli."""
        screenshot_path = Path(screenshot_path)
        screenshot_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            calendar = page.locator(CALENDAR_ROOT_SELECTOR).first
            if await calendar.count() and await calendar.is_visible():
                await calendar.screenshot(path=str(screenshot_path), timeout=8000)
                return True
        except Exception:
            pass
        try:
            await page.screenshot(path=str(screenshot_path), full_page=True)
            return True
        except Exception:
            return False

    async def check_once(
        self, 
        send_critical_whatsapp: bool | None = None, 
        auto_reconnect: bool = True
    ) -> dict:
        """Exécute une vérification unique du calendrier TLScontact avec diagnostic strict.
        
        Args:
            send_critical_whatsapp: Envoyer une alerte WhatsApp en cas d'erreur critique.
            auto_reconnect: Si True, tente la reconnexion automatique avec reCognizer 
                           quand la session expire (pour le monitoring autonome).
        """
        should_alert = self.alert_on_critical if send_critical_whatsapp is None else send_critical_whatsapp

        state_valid = tls_storage_state_is_valid(self.session_state_path)
        if not state_valid and (not TLS_EMAIL or not TLS_PASSWORD):
            msg = (
                "Session TLS absente, invalide ou expirée. "
                "Exécutez `python main.py login-tls` pour la renouveler manuellement."
            )
            print(f"[!] ERREUR : {msg}")
            return {
                "success": False,
                "slots_found": False,
                "error_type": "TLS_SESSION_REQUIRED",
                "details": msg,
                "slots_list": [],
                "url": "",
            }

        result = {
            "success": False,
            "slots_found": False,
            "error_type": None,
            "details": "",
            "dossier_info": "",
            "slots_list": [],
            "url": "",
        }

        manager = BrowserManager(user_data_dir=TLS_USER_PROFILE_DIR, headless=self.headless)
        page = None

        try:
            context, page = await manager.start(storage_state_path=self.session_state_path if state_valid else None)
            page.set_default_timeout(self.timeout_sec * 1000)

            if not state_valid or tls_short_session_needs_refresh(self.session_state_path):
                try:
                    page = await self.refresh_short_session(context, page)
                    await self.save_session_state(context)
                except TLSWatcherError as refresh_error:
                    # Si le renouvellement silencieux échoue, tenter la reconnexion automatique
                    if auto_reconnect and refresh_error.error_type in (
                        "TLS_SESSION_REFRESH_ERROR",
                        "TLS_SESSION_REQUIRED",
                        "TLS_AUTH_FAILED",
                        "TLS_HUMAN_CHALLENGE_REQUIRED",  # reCAPTCHA bloque → reconnexion auto avec reCognizer
                        "TLS_RECAPTCHA_RETRY_EXHAUSTED",  # reCAPTCHA retry épuisé → reconnexion auto au prochain cycle
                    ):
                        print(f"⚠️  Renouvellement silencieux échoué ({refresh_error.error_type}) → Tentative de reconnexion automatique...")
                        try:
                            page = await self.auto_reconnect_with_recaptcha(context, page)
                            await self.save_session_state(context)
                            print("✅ Reconnexion automatique réussie ! Reprise du monitoring...")
                        except TLSWatcherError as auto_error:
                            if auto_error.error_type == "TLS_SESSION_REQUIRED":
                                # Pas de credentials configurés → arrêt
                                raise
                            # Reconnexion automatique échouée → on lève l'erreur
                            raise TLSWatcherError(
                                "TLS_AUTO_RECONNECT_FAILED",
                                f"Reconnexion automatique échouée après échec du renouvellement silencieux: {auto_error.message}",
                                page.url if page else "",
                            ) from auto_error
                    else:
                        raise

            # 1. Navigation directe vers le centre de Tunis
            print("🌐 [1/6] Navigation vers la page TLScontact Tunis...")
            try:
                await page.goto(TLS_TUNIS_URL, wait_until="load", timeout=25000)
            except Exception:
                pass
            await page.wait_for_timeout(2000)

            await self.wait_for_cloudflare(page)

            await self.handle_cookies(page)

            # 2. Clic sur "Prendre rendez-vous"
            print("🖱️  [2/6] Clic sur 'Prendre rendez-vous'...")
            rdv_btn = page.locator("button:has-text('Prendre rendez-vous'):visible, a:has-text('Prendre rendez-vous'):visible").first
            try:
                await rdv_btn.wait_for(state="visible", timeout=20000)
            except Exception as e:
                await self.wait_for_cloudflare(page)
                try:
                    await rdv_btn.wait_for(state="visible", timeout=5000)
                except PlaywrightTimeoutError:
                    raise TLSWatcherError(
                        "HOME_LOAD_ERROR",
                        f"Bouton 'Prendre rendez-vous' introuvable sur la page d'accueil (URL: {page.url}).",
                        page.url,
                    ) from e

            await rdv_btn.click()
            await page.wait_for_timeout(1500)

            # 3. Réponse aux questions de la modale
            print("📋 [3/6] Réponse aux questions de la modale...")
            ouis = page.locator("button:has-text('Oui'):visible")
            if await ouis.count() > 0:
                await ouis.first.click()
                await page.wait_for_timeout(1000)

            ouis2 = page.locator("button:has-text('Oui'):visible")
            if await ouis2.count() > 0:
                await ouis2.last.click()
                await page.wait_for_timeout(1500)

            modal = page.locator("div.fixed:has(button:has-text('Oui')), div[role='dialog']").last
            modal_connect = modal.locator("a:has-text('SE CONNECTER'), button:has-text('SE CONNECTER')").first
            await modal_connect.wait_for(state="visible", timeout=10000)
            await modal_connect.click()

            # 4. Validation de la session restaurée ou reconnexion au compte.
            print("🔑 [4/6] Validation de la session sauvegardée...")
            page, reached_next = await self.wait_for_authenticated_page(
                context,
                page,
                timeout_sec=30,
            )

            if not reached_next:
                cf_block = await self.detect_anti_bot_block(page)
                if cf_block:
                    raise TLSWatcherError("CLOUDFLARE_BLOCK", cf_block, page.url)
                raise TLSWatcherError(
                    "MODAL_REDIRECT_ERROR",
                    f"La redirection après 'SE CONNECTER' a échoué (URL: {page.url}).",
                    page.url,
                )

            if "auth" in page.url:
                page = await self.authenticate_tls_page(context, page)
                await self.save_session_state(context)

            # 5. Sélection du dossier dans le groupe de voyage
            print("📂 [5/6] Sélection du dossier de demande...")
            reached_account = False
            for _ in range(30):
                if any(k in page.url for k in ["travel-groups", "services", "appointment"]):
                    reached_account = True
                    break
                await page.wait_for_timeout(1000)

            if not reached_account:
                cf_block = await self.detect_anti_bot_block(page)
                if cf_block:
                    raise TLSWatcherError("CLOUDFLARE_BLOCK", cf_block, page.url)
                if "auth" in page.url:
                    raise TLSWatcherError(
                        "AUTH_FAILED",
                        "Authentification bloquée sur la page de login (identifiants refusés ou reCAPTCHA actif).",
                        page.url,
                    )
                raise TLSWatcherError(
                    "ACCOUNT_PAGE_NOT_REACHED",
                    f"Impossible d'atteindre la page des dossiers après connexion (URL: {page.url}).",
                    page.url,
                )

            await page.wait_for_timeout(2000)
            await self.save_session_state(context)

            if "travel-groups" in page.url:
                select_btn = page.locator("button[name='formGroupId'], button:has-text('Sélectionner')").first

                # Attente active : soit le bouton 'Sélectionner' apparaît, soit 'Aucune demande créée' est détecté
                dossier_ready = False
                for _ in range(15):
                    if await select_btn.count() > 0:
                        dossier_ready = True
                        break
                    missing_msg = await self.detect_missing_dossier(page)
                    if missing_msg:
                        raise TLSWatcherError("DOSSIER_SUPPRIME", missing_msg, page.url)
                    await page.wait_for_timeout(1000)

                if not dossier_ready:
                    missing_msg = await self.detect_missing_dossier(page)
                    if missing_msg:
                        raise TLSWatcherError("DOSSIER_SUPPRIME", missing_msg, page.url)
                    raise TLSWatcherError(
                        "DOSSIER_INTROUVABLE",
                        "Aucun bouton 'Sélectionner' trouvé sur la page Gestionnaire des demandes (/travel-groups).",
                        page.url,
                    )

                dossier_summary = await self.get_dossier_summary(page)
                result["dossier_info"] = dossier_summary
                print(f"📂 Dossier trouvé : {dossier_summary}")
                print("📂 Clic sur le bouton 'Sélectionner' du dossier...")
                await select_btn.evaluate("btn => btn.click()")
                await page.wait_for_timeout(3000)

            # 6. Services additionnels -> Continuer
            for _ in range(15):
                if "appointment-booking" in page.url:
                    break
                continuer_btn = page.locator("#book-appointment-btn, button:has-text('Continuer'), a:has-text('Continuer')").first
                if await continuer_btn.count() > 0:
                    print("➡️  Validation des services (Continuer)...")
                    await continuer_btn.evaluate("btn => btn.click()")
                    await page.wait_for_timeout(2500)
                    break
                await page.wait_for_timeout(1000)

            # 7. Calendrier des rendez-vous (Validation stricte de l'URL et de la page)
            print("📅 [6/6] Inspection du calendrier de rendez-vous...")
            reached_calendar = False
            for _ in range(25):
                if "appointment-booking" in page.url:
                    reached_calendar = True
                    break
                await page.wait_for_timeout(1000)

            if not reached_calendar or "appointment-booking" not in page.url:
                missing_msg = await self.detect_missing_dossier(page)
                if missing_msg:
                    raise TLSWatcherError("DOSSIER_SUPPRIME", missing_msg, page.url)
                raise TLSWatcherError(
                    "CALENDAR_NOT_REACHED",
                    f"La page du calendrier des rendez-vous n'a pas été atteinte (URL finale: {page.url}).",
                    page.url,
                )

            await page.wait_for_timeout(3000)
            result["url"] = page.url

            confirmed_slots = []
            checked_months = []
            diagnostic_signals = []
            alert_screenshot_saved = False

            for month_idx in range(self.months_to_check):
                await page.wait_for_timeout(1000)

                # Extraction et affichage du mois en cours
                month_name = await self.get_calendar_month_name(page)
                display_month = month_name if month_name else f"Mois {month_idx + 1}"
                checked_months.append(display_month)
                print(f"📅 [Mois {month_idx + 1}/{self.months_to_check}] Inspection : {display_month}...")

                snapshot = await self.get_calendar_snapshot(page)
                calendar_text = snapshot.get("text", "")
                page_text = snapshot.get("page_text", calendar_text)
                controls = snapshot.get("controls", [])

                # === PHASE 1 : contrôles sémantiques de créneaux, visibles et activés ===
                month_slots = _confirmed_calendar_slots(controls)
                if month_slots:
                    for slot_text in month_slots:
                        if len(confirmed_slots) < 10:
                            confirmed_slots.append(f"{display_month}: {slot_text}")
                    if not alert_screenshot_saved:
                        alert_path = CALENDAR_ALERTS_DIR / (
                            f"calendar_alert_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.png"
                        )
                        if await self.capture_calendar_screenshot(page, alert_path):
                            alert_screenshot_saved = True
                            print(f"📸 Capture calendrier de l'alerte sauvegardée : {alert_path}")
                        else:
                            print("⚠️ Capture du calendrier indisponible ; l'alerte sera tout de même envoyée.")

                # === PHASE 2 : candidats interactifs génériques, jamais confirmés seuls ===
                generic_candidates = _generic_calendar_candidates(controls) if not month_slots else []
                if generic_candidates:
                    diagnostic_signals.append(f"{display_month}: {len(generic_candidates)} candidat(s) générique(s)")
                    print(
                        f"   ℹ️ {len(generic_candidates)} candidat(s) générique(s) détecté(s), "
                        "non confirmé(s) comme créneaux."
                    )

                # === PHASE 3 : dates/heures du bloc calendrier, pour diagnostic seulement ===
                date_patterns, time_patterns = _calendar_text_patterns(calendar_text)
                if date_patterns or time_patterns:
                    print("   🔍 Extraction des dates et plages horaires du calendrier...")
                    if date_patterns:
                        print(f"      Dates candidates : {', '.join(date_patterns[:8])}")
                    if time_patterns:
                        print(f"      Heures candidates : {', '.join(time_patterns[:8])}")
                    if not month_slots:
                        diagnostic_signals.append(f"{display_month}: texte date/heure non confirmé")

                # === PHASE 4 : comparaison du bloc HTML, avec un hash indépendant par mois ===
                try:
                    current_hash, previous_hash = _record_calendar_hash(
                        snapshot.get("html", ""), month_idx, SCREENSHOTS_DIR
                    )
                    print(f"   🔍 Hash actuel mois {month_idx + 1} : {current_hash[:16]}...")
                    if previous_hash:
                        if previous_hash == current_hash:
                            print(f"   ✅ Hash inchangé pour le mois {month_idx + 1}.")
                        else:
                            print(f"   ℹ️ Changement du bloc calendrier pour le mois {month_idx + 1}.")
                            if not month_slots:
                                diagnostic_signals.append(f"{display_month}: bloc calendrier modifié")
                    else:
                        print(f"   ℹ️ Première comparaison enregistrée pour le mois {month_idx + 1}.")
                except OSError as error:
                    print(f"   ⚠️ Impossible de sauvegarder le hash du calendrier : {error}")

                # === PHASE 5 : message explicite d'absence, quelle que soit la langue ===
                has_no_slot_message = _contains_no_slot_message(page_text, calendar_text)
                if has_no_slot_message:
                    print("   ✅ Message TLScontact d'absence de créneau reconnu.")
                else:
                    print("   ℹ️ Aucun marqueur connu d'absence de créneau dans le texte de la page.")
                    if not month_slots:
                        diagnostic_signals.append(f"{display_month}: marqueur d'absence introuvable")

                if month_slots:
                    print(f"   🎉 {len(month_slots)} créneau(x) trouvé(s) pour {display_month} : {', '.join(month_slots[:3])}")
                else:
                    print(f"   ℹ️ Aucun créneau disponible pour {display_month}.")

                if month_idx < self.months_to_check - 1:
                    print(f"   🖱️ Navigation vers le mois suivant ({month_idx + 2}/{self.months_to_check})...")
                    old_month = month_name
                    clicked = await self.click_calendar_next_month(page)
                    if clicked:
                        print("   ➡️ Clic 'Mois suivant' effectué avec succès.")
                        # Attente dynamique du rafraîchissement du calendrier
                        for _ in range(8):
                            await page.wait_for_timeout(300)
                            new_month = await self.get_calendar_month_name(page)
                            if new_month and new_month != old_month:
                                break
                    else:
                        print("   ⚠️ Bouton 'Mois suivant' non détecté ou inactif (fin de navigation du calendrier).")
                        break

            result["success"] = True
            result["slots_found"] = bool(confirmed_slots)
            result["slots_list"] = confirmed_slots
            result["months_checked"] = checked_months
            result["diagnostic_signals"] = diagnostic_signals

            try:
                check_screenshot = SCREENSHOTS_DIR / (
                    f"check_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
                )
                await page.screenshot(path=str(check_screenshot), full_page=True)
                print(f"📸 Capture systématique sauvegardée : {check_screenshot}")
            except Exception:
                print("⚠️ Capture systématique du calendrier impossible.")

            if confirmed_slots:
                slots_text = ", ".join(confirmed_slots)
                result["details"] = f"CRÉNEAU DISPONIBLE DÉTECTÉ ({slots_text})"
                print(f"\n🎉🎉🎉 ALERTE : {result['details']} ! 🎉🎉🎉")

                print("📲 Envoi immédiat de l'alerte WhatsApp...")
                notify_slot_detected(center_name="Tunis", slots_text=slots_text, booking_url=page.url)
            else:
                months_summary = ", ".join(checked_months) if checked_months else f"{self.months_to_check} mois"
                if diagnostic_signals:
                    result["details"] = (
                        f"Aucun créneau confirmé ({months_summary} vérifiés) ; "
                        "des indices non confirmés sont visibles dans les captures/logs."
                    )
                else:
                    result["details"] = f"Aucun créneau disponible actuellement ({months_summary} vérifiés)."
                print(f"ℹ️  {result['details']}")

            await self.save_session_state(context)

        except TLSWatcherError as e:
            result["success"] = False
            result["error_type"] = e.error_type
            result["details"] = f"[{e.error_type}] {e.message}"
            result["url"] = e.url or (page.url if page else "")
            print(f"❌ Anomalie détectée ({e.error_type}) : {e.message}")

            try:
                prefix = "missing_dossier" if e.error_type == "DOSSIER_SUPPRIME" else "error"
                err_path = SCREENSHOTS_DIR / f"{prefix}_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
                if page:
                    await page.screenshot(path=str(err_path), full_page=True)
                    print(f"📸 Capture d'anomalie sauvegardée : {err_path}")
            except Exception:
                pass

            if should_alert and e.error_type in ("DOSSIER_SUPPRIME", "DOSSIER_INTROUVABLE"):
                print("📲 Envoi immédiat d'une alerte critique WhatsApp (dossier manquant)...")
                notify_critical_error(
                    title="DOSSIER TLSCONTACT INTROUVABLE OU SUPPRIMÉ !",
                    error_details=e.message,
                    current_url=result["url"],
                    action_required="Connectez-vous sur TLScontact pour vérifier ou recréer la demande.",
                )

        except Exception as e:
            result["success"] = False
            result["error_type"] = "UNEXPECTED_ERROR"
            result["details"] = f"Erreur inattendue : {e}"
            result["url"] = page.url if page else ""
            print(f"❌ Erreur lors de l'exécution Playwright : {e}")

            try:
                err_path = SCREENSHOTS_DIR / f"error_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
                if page:
                    await page.screenshot(path=str(err_path))
                    print(f"📸 Capture d'erreur sauvegardée : {err_path}")
            except Exception:
                pass
        finally:
            await manager.stop()

        return result

    def start_monitoring(
        self,
        interval_minutes: int = 15,
        heartbeat_frequency: int = 24,
        max_consecutive_error_alerts: int = 3,
    ):
        """Lance la boucle de surveillance continue.
        
        SEULEMENT 2 types de notifications WhatsApp :
        1. 🚨 Créneau disponible (immédiat, critique)
        2. 📊 Résumé périodique Heartbeat (toutes les N itérations)
        
        Toutes les autres erreurs (Cloudflare, reCAPTCHA, session) sont silencieuses
        et rapportées uniquement dans le Heartbeat périodique.
        """
        total_runs = 0
        window_runs = 0
        window_success = 0
        window_errors = 0
        consecutive_errors = 0
        consecutive_missing_dossier = 0
        consecutive_session_failures = 0
        last_error_details = ""
        window_start = datetime.datetime.now()
        interval_seconds = interval_minutes * 60

        # Comptage détaillé des raisons d'échec pour le Heartbeat
        error_reasons: dict[str, int] = {}

        try:
            while True:
                total_runs += 1
                window_runs += 1
                now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                print(f"\n>>> [{now_str}] 🚀 Lancement de la vérification #{total_runs} (fenêtre: {window_runs}/{heartbeat_frequency})...")

                start_t = time.time()
                res = asyncio.run(self.check_once(send_critical_whatsapp=False, auto_reconnect=True))
                elapsed = time.time() - start_t

                if res["success"]:
                    window_success += 1
                    consecutive_errors = 0
                    consecutive_missing_dossier = 0
                    consecutive_session_failures = 0
                    print(f">>> [OK] Exécution #{total_runs} terminée en {elapsed:.1f}s.")
                else:
                    window_errors += 1
                    consecutive_errors += 1
                    last_error_details = res.get("details", "Erreur inconnue")
                    error_type = res.get("error_type") or "ERROR"
                    
                    # Compter la raison d'échec pour le Heartbeat
                    reason_key = error_type
                    error_reasons[reason_key] = error_reasons.get(reason_key, 0) + 1
                    
                    print(f">>> [ATTENTION] Exécution #{total_runs} en échec ({error_type}) en {elapsed:.1f}s : {last_error_details}")

                    # SEUL le dossier supprimé déclenche une alerte WhatsApp immédiate
                    if error_type in ("DOSSIER_SUPPRIME", "DOSSIER_INTROUVABLE"):
                        consecutive_missing_dossier += 1
                        if consecutive_missing_dossier == 1:
                            print("📲 [ALERTE CRITIQUE] Envoi WhatsApp immédiat : Dossier absent sur TLScontact !")
                            notify_critical_error(
                                title="DOSSIER TLSCONTACT SUPPRIMÉ OU INTROUVABLE !",
                                error_details=res.get("details", ""),
                                current_url=res.get("url", ""),
                                action_required=(
                                    "Le robot a constaté qu'aucun dossier n'est présent sur le compte. "
                                    "Nouvelle vérification de confirmation au prochain passage avant arrêt automatique."
                                ),
                            )
                        elif consecutive_missing_dossier >= 2:
                            print("🛑 [ARRÊT SÉCURITÉ] Absence du dossier confirmée 2 fois de suite. Arrêt du monitoring.")
                            notify_critical_error(
                                title="ARRÊT DE LA SURVEILLANCE TLSCONTACT (DOSSIER ABSENT CONFIRMÉ)",
                                error_details=(
                                    "L'absence du dossier ('Aucune demande créée') a été confirmée sur 2 vérifications consécutives. "
                                    "La surveillance automatique s'est arrêtée pour ne pas tourner à vide."
                                ),
                                current_url=res.get("url", ""),
                                action_required="Recréez le dossier sur France-Visas / TLScontact puis relancez le watcher.",
                            )
                            sys.exit(2)
                    else:
                        consecutive_missing_dossier = 0

                    # Gestion des échecs de session (silencieux, arrêt après 5 échecs)
                    if error_type in ("TLS_SESSION_REQUIRED", "TLS_AUTH_FAILED", "TLS_AUTO_RECONNECT_FAILED"):
                        consecutive_session_failures += 1
                        if consecutive_session_failures >= 5:
                            print("🛑 [SESSION TLS] Cinq échecs de reconnexion consécutifs ; arrêt pour éviter la surcharge.")
                            sys.exit(3)
                    else:
                        consecutive_session_failures = 0

                    # reCAPTCHA retry épuisé : on attend simplement le prochain cycle (silencieux)
                    if error_type == "TLS_RECAPTCHA_RETRY_EXHAUSTED":
                        print("⏳ [RECAPTCHA] reCognizer a échoué 3 fois → On attend le prochain cycle...")

                next_run = datetime.datetime.now() + datetime.timedelta(seconds=interval_seconds)

                if heartbeat_frequency > 0 and window_runs >= heartbeat_frequency:
                    send_heartbeat_report(
                        agent_name="Playwright TLS Watcher",
                        window_runs=window_runs,
                        success_count=window_success,
                        error_count=window_errors,
                        start_time=window_start,
                        next_run=next_run,
                        last_error=last_error_details,
                        consecutive_errors=consecutive_errors,
                        error_reasons=dict(error_reasons),
                    )
                    window_runs = 0
                    window_success = 0
                    window_errors = 0
                    window_start = datetime.datetime.now()
                    error_reasons.clear()

                print(f"⏳ Prochaine vérification à : {next_run.strftime('%H:%M:%S')} (dans {interval_minutes} min)")
                time.sleep(interval_seconds)

        except KeyboardInterrupt:
            print("\n\n🛑 Arrêt de la surveillance par l'utilisateur.")
            sys.exit(0)
