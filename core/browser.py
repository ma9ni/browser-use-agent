"""
Browser Management Module.
Gère le cycle de vie du navigateur Chrome avec contournement natif anti-bot,
profil persistant, et gestion propre de l'arrière-plan sous Linux (Workspaces / Xvfb).
"""

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse
from browser_use import Browser, BrowserProfile
from browser_use.browser.profile import ProxySettings
from playwright.async_api import async_playwright, BrowserContext, Page

# État de profil utile à la réputation anti-bot, recopié vers le profil
# persistant après chaque session (browser-use travaille sur une copie
# temporaire et ne resynchronise jamais de lui-même).
_PROFILE_SYNC_ENTRIES = (
    "Local State",
    "Default/Cookies",
    "Default/Cookies-journal",
    "Default/Network/Cookies",
    "Default/Network/Cookies-journal",
    "Default/Local Storage",
    "Default/Session Storage",
    "Default/IndexedDB",
    "Default/WebStorage",
    "Default/Preferences",
    "Default/Secure Preferences",
    "Default/History",
    "Default/History-journal",
    "Default/Favicons",
    "Default/Top Sites",
    "Default/Visited Links",
)


class BrowserManager:
    """Gestionnaire de session Chrome anti-détection avec support CDP pour Playwright."""

    def __init__(
        self,
        user_data_dir: Path | str,
        headless: bool = False,
        persist_profile: bool = False,
    ):
        self.user_data_dir = Path(user_data_dir).resolve()
        self.user_data_dir.mkdir(exist_ok=True)
        self.headless = headless
        # Recopie les cookies/historique/localStorage de la copie temporaire
        # vers le profil persistant en fin de session.
        self.persist_profile = persist_profile
        self.browser_session: Browser | None = None
        self.playwright_instance = None
        self.pw_browser = None
        self._temp_user_data_dir: Path | None = None

    async def start(
        self,
        storage_state_path: Path | str | None = None,
        merge_cookies: bool = False,
    ) -> tuple[BrowserContext, Page]:
        """Démarre Chrome et restaure éventuellement un snapshot Playwright.

        ``browser-use`` travaille sur une copie temporaire du profil Chrome. Un
        ``storage_state`` explicite est donc nécessaire pour conserver les
        sessions rafraîchies entre deux exécutions indépendantes.
        """
        # Nettoyage des verrous résiduels Chromium pour éviter les blocages après redémarrage ou plantage
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock_path = self.user_data_dir / lock_name
            if lock_path.is_symlink() or lock_path.exists():
                try:
                    lock_path.unlink(missing_ok=True)
                except Exception:
                    pass

        extra_args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
        ]

        # Support proxy (résidentiel / mobile) via ProxySettings natif de browser-use
        proxy_settings = None
        proxy_server = os.getenv("PROXY_SERVER")
        if proxy_server:
            parsed = urlparse(proxy_server)
            if parsed.username and parsed.password:
                proxy_settings = ProxySettings(
                    server=f"{parsed.scheme}://{parsed.hostname}:{parsed.port}",
                    username=parsed.username,
                    password=parsed.password,
                )
            else:
                proxy_settings = ProxySettings(server=proxy_server)

        # Détection automatique de l'environnement headless (mode demandé ou absence de DISPLAY)
        is_headless = self.headless or not os.getenv("DISPLAY")
        if is_headless:
            extra_args.extend(["--headless=new", "--disable-gpu"])

        # Priorité à Google Chrome officiel pour contourner la détection Cloudflare
        chrome_bin = shutil.which("google-chrome") or shutil.which("google-chrome-stable")

        bp = BrowserProfile(
            headless=is_headless,
            user_data_dir=str(self.user_data_dir),
            args=extra_args,
            proxy=proxy_settings,
            executable_path=chrome_bin,
        )
        self.browser_session = Browser(browser_profile=bp)
        await self.browser_session.start()

        # browser-use a copié le profil vers un dossier temporaire : on garde
        # la trace de ce dossier pour pouvoir le resynchroniser à l'arrêt.
        profile = getattr(self.browser_session, "browser_profile", None)
        temp_user_data_dir = getattr(profile, "user_data_dir", None)
        if temp_user_data_dir:
            temp_path = Path(temp_user_data_dir).resolve()
            if temp_path != self.user_data_dir:
                self._temp_user_data_dir = temp_path

        if self.headless:
            # Déplacer immédiatement sur le bureau virtuel 4 si wmctrl est disponible
            try:
                await asyncio.sleep(0.8)
                subprocess.run(["wmctrl", "-r", "TLScontact", "-t", "3"], capture_output=True)
                subprocess.run(["wmctrl", "-r", "Google Chrome", "-t", "3"], capture_output=True)
            except Exception:
                pass

        # Connexion de Playwright via CDP
        self.playwright_instance = await async_playwright().start()
        self.pw_browser = await self.playwright_instance.chromium.connect_over_cdp(self.browser_session.cdp_url)
        default_context = self.pw_browser.contexts[0] if self.pw_browser.contexts else None
        state_path = Path(storage_state_path).resolve() if storage_state_path else None

        # Réutiliser le contexte CDP créé par browser-use. Créer un nouveau
        # BrowserContext ici ouvre une seconde fenêtre Chrome en mode visible.
        context = default_context or await self.pw_browser.new_context()

        if state_path and state_path.is_file():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            cookies = state.get("cookies", []) if isinstance(state, dict) else []
            origins = state.get("origins", []) if isinstance(state, dict) else []
            session_storage_by_origin = (
                state.get("_sessionStorage", {}) if isinstance(state, dict) else {}
            )

            # En mode fusion, on conserve les cookies déjà présents dans le
            # profil (Google/reCAPTCHA, Cloudflare…) et on ne fait qu'écraser
            # ceux du snapshot TLS.
            if not merge_cookies:
                await context.clear_cookies()
            if cookies:
                await context.add_cookies(cookies)

            # Playwright storage_state peut aussi contenir du localStorage.
            # L'injecter avant chaque navigation restaure cet état sans créer
            # un contexte/fenêtre supplémentaire.
            local_storage_by_origin = {
                origin.get("origin"): origin.get("localStorage", [])
                for origin in origins
                if isinstance(origin, dict) and origin.get("origin")
            }
            if local_storage_by_origin or session_storage_by_origin:
                await context.add_init_script(
                    script=f"""
                    (() => {{
                        const localValuesByOrigin = {json.dumps(local_storage_by_origin)};
                        const sessionValuesByOrigin = {json.dumps(session_storage_by_origin)};
                        for (const item of localValuesByOrigin[window.location.origin] || []) {{
                            if (window.localStorage.getItem(item.name) === null)
                                window.localStorage.setItem(item.name, item.value);
                        }}
                        for (const item of sessionValuesByOrigin[window.location.origin] || []) {{
                            if (window.sessionStorage.getItem(item.name) === null)
                                window.sessionStorage.setItem(item.name, item.value);
                        }}
                    }})();
                    """
                )

        page = context.pages[0] if context.pages else await context.new_page()

        return context, page

    async def stop(self):
        """Ferme proprement la connexion Playwright et la session Chrome."""
        try:
            if self.pw_browser:
                await self.pw_browser.close()
        except Exception:
            pass

        try:
            if self.playwright_instance:
                await self.playwright_instance.stop()
        except Exception:
            pass

        try:
            if self.browser_session:
                await self.browser_session.stop()
        except Exception:
            pass

        if self.persist_profile:
            self._sync_profile_back()

    def _sync_profile_back(self) -> None:
        """Recopie l'état de la copie temporaire vers le profil persistant.

        Chrome a été lancé sur une copie jetable du profil : sans cette étape,
        cookies, historique et localStorage acquis pendant la session sont
        perdus à chaque exécution, ce qui donne au navigateur l'air « neuf »
        à chaque passage et augmente la pression anti-bot.
        """
        temp_dir = self._temp_user_data_dir
        self._temp_user_data_dir = None
        if temp_dir is None or not temp_dir.is_dir():
            return

        synced = 0
        try:
            for relative in _PROFILE_SYNC_ENTRIES:
                source = temp_dir / relative
                if not source.exists():
                    continue
                target = self.user_data_dir / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if source.is_dir():
                    shutil.copytree(
                        source,
                        target,
                        dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("LOCK", "lockfile", "Singleton*"),
                    )
                else:
                    shutil.copy2(source, target)
                synced += 1
            if synced:
                print(
                    f"💾 Profil navigateur synchronisé ({synced} éléments) → "
                    f"{self.user_data_dir}"
                )
        except Exception as error:
            print(f"⚠️  Synchronisation du profil ignorée : {error}")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
