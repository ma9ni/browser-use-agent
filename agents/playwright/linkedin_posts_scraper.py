"""
Playwright Agent: LinkedIn Posts & Decision Maker Scraper (0$ LLM).
Extrait les publications récentes et identifie les décideurs (CTO, recruteurs, VP)
depuis LinkedIn via une session persistante Playwright (profiles/linkedin).

Fonctionnalités :
- Connexion via profil persistant Playwright (user_data_dir = profiles/linkedin).
- Détection d'état de connexion avec levée d'exception explicite (LinkedInNotLoggedInError).
- Extraction des cartes de posts : auteur, headline, lien profil, texte intégral, date, URL directe.
- Extraction regex automatique des coordonnées (emails, téléphones FR et internationaux).
- Persistance et mise à jour automatique en base SQLite (tables linkedin_posts et contacts).
- Exports multi-formats synchronisés : SQLite, JSON et CSV.
- Mode surveillance périodique (start_monitoring).
"""

import asyncio
import csv
import datetime
import html
import json
import logging
import re
import shutil
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup, Tag
from playwright.async_api import BrowserContext, Page, async_playwright

from core.config import DATA_DIR, PROFILES_DIR, LINKEDIN_LI_AT

logger = logging.getLogger(__name__)

# URL de recherche par défaut pour les posts / opportunités DevOps & Cloud récents
DEFAULT_SEARCH_KEYWORDS = "freelance (DevOps OR SRE OR Cloud)"
DEFAULT_SEARCH_URL = (
    "https://www.linkedin.com/search/results/content/"
    "?keywords=freelance%20(DevOps%20OR%20SRE%20OR%20Cloud)"
    "&origin=SWITCH_SEARCH_VERTICAL&sortBy=%22date_posted%22"
)

# Regex d'extraction des coordonnées
EMAIL_REGEX = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,7}\b",
    re.IGNORECASE,
)

# Numéros de téléphone français : 06.., 07.., 01.., avec séparateurs ou sans, et indicatif +33 / 0033
FR_PHONE_REGEX = re.compile(
    r"(?:(?:\+|00)33\s*(?:\(0\)\s*)?|0)[1-9](?:[\s.-]*\d{2}){4}\b"
)

# Numéros internationaux génériques avec indicatif pays (+33, +44, +1, etc.)
INTL_PHONE_REGEX = re.compile(
    r"\+\d{1,3}[\s.-]?(?:\(?\d{1,4}\)?[\s.-]?)?\d{2,4}[\s.-]?\d{2,4}(?:[\s.-]?\d{2,4})?\b"
)


class LinkedInNotLoggedInError(RuntimeError):
    """Levée lorsque l'utilisateur n'est pas connecté à LinkedIn."""

    pass


async def interactive_linkedin_login(
    profile_dir: Path | str | None = None,
    timeout_sec: int = 300,
) -> bool:
    """
    Ouvre une fenêtre Chromium (Playwright) sur la page de connexion LinkedIn avec le profil persistant.
    Surveille la session jusqu'à détection de la connexion (cookie li_at ou redirection vers /feed).
    Ferme automatiquement la fenêtre et confirme la réussite dès la connexion effective.
    """
    if profile_dir is not None:
        p_dir = Path(profile_dir).resolve()
    else:
        p_dir = (PROFILES_DIR / "linkedin").resolve()
    p_dir.mkdir(parents=True, exist_ok=True)

    # Nettoyage préalable des verrous Chromium
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lp = p_dir / lock_name
        if lp.is_symlink() or lp.exists():
            try:
                lp.unlink(missing_ok=True)
            except Exception:
                pass

    print("\n" + "=" * 65)
    print("🔐 CONNEXION INTERACTIVE LINKEDIN (PROFIL PERSISTANT)")
    print("=" * 65)
    print(f"📁 Dossier session : {p_dir}")
    print("🌐 Ouverture de la fenêtre de connexion LinkedIn...")
    print("👉 Connectez-vous (saisissez vos identifiants / validez 2FA si demandé).")
    print("ℹ️  Dès que la connexion sera établie, la session sera automatiquement validée.")
    print("=" * 65 + "\n")

    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=str(p_dir),
            headless=False,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--disable-gpu",
                "--log-level=3",
            ],
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
        )

        try:
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded")

            start_time = time.time()
            logged_in = False

            while time.time() - start_time < timeout_sec:
                # 1. Vérification par cookies
                cookies = await context.cookies()
                has_li_at = any(c.get("name") == "li_at" for c in cookies)

                # 2. Vérification par URL et contenu
                current_url = page.url
                try:
                    content = await page.content()
                except Exception:
                    content = ""

                if has_li_at or ("/feed" in current_url and not is_linkedin_login_required(current_url, content)):
                    logged_in = True
                    break

                if page.is_closed():
                    break

                await asyncio.sleep(1.5)

            if logged_in:
                # Sauvegarder également un instantané storage_state pour réutilisation portable
                storage_state_path = p_dir.parent / "linkedin_storage_state.json"
                try:
                    await context.storage_state(path=str(storage_state_path))
                    logger.info(f"Snapshot de session enregistré dans {storage_state_path}")
                except Exception as e:
                    logger.debug(f"Impossible de générer storage_state: {e}")

                await asyncio.sleep(1.0)
                print("\n🎉 ✅ Connexion LinkedIn réussie et session persistante sauvegardée !")
                print(f"📁 Session conservée dans : {p_dir}")
                print(f"📄 Snapshot réutilisable : {storage_state_path}")
                print("Vous pouvez maintenant lancer la commande linkedin-posts en toute autonomie.\n")
                return True
            else:
                print("\n⚠️ Temps limite dépassé ou fenêtre fermée avant confirmation de connexion.")
                return False

        finally:
            await context.close()


def build_search_url(keywords: str, sort_by: str = "date_posted") -> str:
    """Génère l'URL de recherche de posts LinkedIn avec tri chronologique."""
    params = {
        "keywords": keywords,
        "origin": "SWITCH_SEARCH_VERTICAL",
        "sortBy": f'"{sort_by}"',
    }
    return f"https://www.linkedin.com/search/results/content/?{urlencode(params)}"


def extract_emails(text: str | None) -> list[str]:
    """Extrait et déduplique les adresses email valides depuis un texte."""
    if not text:
        return []
    matches = EMAIL_REGEX.findall(text)
    emails: list[str] = []
    for raw in matches:
        clean = raw.strip(".,;:!?()[]{}'\"")
        if not clean or "@" not in clean:
            continue
        domain = clean.split("@")[-1].lower()
        # Filtre les faux-positifs courants (ex: extensions d'images ou d'assets)
        if domain.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js")):
            continue
        if clean not in emails:
            emails.append(clean)
    return emails


def extract_phones(text: str | None) -> list[str]:
    """Extrait et déduplique les numéros de téléphone (formats français et internationaux)."""
    if not text:
        return []
    phones: list[str] = []

    # 1. Numéros français prioritaires
    for match in FR_PHONE_REGEX.findall(text):
        normalized = match.strip()
        if normalized not in phones:
            phones.append(normalized)

    # 2. Numéros internationaux génériques
    for match in INTL_PHONE_REGEX.findall(text):
        normalized = match.strip()
        digits = re.sub(r"\D", "", normalized)
        # Évite les courtes chaînes ou faux positifs (au moins 8 chiffres)
        if len(digits) >= 8 and normalized not in phones:
            phones.append(normalized)

    return phones


def parse_author_headline(headline: str | None) -> tuple[str, str]:
    """
    Extrait (rôle, entreprise) depuis le titre / headline d'un profil LinkedIn.
    Exemples:
    - 'CTO @ FinTech' -> ('CTO', 'FinTech')
    - 'Tech Recruiter chez InnoTalent' -> ('Tech Recruiter', 'InnoTalent')
    - 'VP Engineering | Cloud & SRE' -> ('VP Engineering', 'Cloud & SRE')
    """
    if not headline:
        return ("", "")
    headline = headline.strip()
    for sep in (" chez ", " @ ", " at ", " | ", " - "):
        if sep in headline:
            parts = headline.split(sep, 1)
            role = parts[0].strip()
            company = parts[1].strip()
            return (role, company)
    return (headline, "")


def clean_linkedin_url(url: str | None) -> str:
    """Nettoie une URL LinkedIn en supprimant les paramètres de tracking et miniProfileUrn."""
    if not url:
        return ""
    clean = url.strip()
    if clean.startswith("/"):
        clean = f"https://www.linkedin.com{clean}"
    try:
        parsed = urlparse(clean)
        # Supprime la query string pour les profils ou posts
        clean_url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
        return clean_url.rstrip("/") + "/"
    except Exception:
        return clean


def is_linkedin_login_required(url: str, html_content: str = "") -> bool:
    """
    Détecte si la page actuelle est une page de login ou un mur d'authentification LinkedIn.
    """
    url_lower = (url or "").lower()
    login_url_patterns = (
        "/login",
        "/checkpoint",
        "authwall",
        "uas/login",
        "/signup",
        "/feed-update-login",
    )
    if any(pat in url_lower for pat in login_url_patterns):
        return True

    if html_content:
        soup = BeautifulSoup(html_content, "html.parser")
        title = (soup.title.string if soup.title else "") or ""
        title_lower = title.lower()
        if any(w in title_lower for w in ("s'identifier", "sign in", "log in", "authwall")):
            return True

        if soup.find("input", {"name": "session_key"}):
            return True
        if soup.find("form", class_=re.compile(r"login", re.I)):
            return True
        if soup.find("button", {"data-id": "sign-in-form__submit-btn"}):
            return True
        if soup.find("div", class_=re.compile(r"authwall", re.I)):
            return True

    return False


def parse_post_card(card_html_or_soup: str | Tag) -> dict | None:
    """
    Extrait les données structurées d'un post LinkedIn à partir de son HTML ou élément BeautifulSoup :
    - id : URN d'activité unique
    - author_name : Nom complet de l'auteur
    - author_headline : Titre / headline professionnel
    - author_profile_url : Lien canonique vers le profil
    - post_url : Lien direct vers le post
    - post_text : Contenu intégral du post
    - published_date : Date / âge de la publication
    - extracted_emails : Liste des adresses email trouvées
    - extracted_phones : Liste des numéros de téléphone trouvés
    """
    soup = (
        card_html_or_soup
        if isinstance(card_html_or_soup, Tag)
        else BeautifulSoup(str(card_html_or_soup), "html.parser")
    )

    # Récupération de l'identifiant URN (data-urn ou data-chameleon-result-urn)
    urn = (
        soup.get("data-urn")
        or soup.get("data-chameleon-result-urn")
        or soup.get("data-id")
        or ""
    )
    if not urn:
        urn_attr = soup.find(attrs={"data-urn": re.compile(r"urn:li:activity:")})
        if urn_attr:
            urn = urn_attr.get("data-urn", "")
    if not urn:
        urn_attr = soup.find(attrs={"data-chameleon-result-urn": re.compile(r"urn:li:activity:")})
        if urn_attr:
            urn = urn_attr.get("data-chameleon-result-urn", "")

    # Récupération du lien canonique du post
    post_link_el = soup.find("a", href=re.compile(r"/feed/update/urn:li:activity:|/posts/"))
    post_url = ""
    if post_link_el and post_link_el.get("href"):
        post_url = clean_linkedin_url(post_link_el["href"])
        if not urn:
            urn_match = re.search(r"urn:li:activity:\d+", post_link_el["href"])
            if urn_match:
                urn = urn_match.group(0)
    elif urn and "urn:li:activity:" in str(urn):
        activity_id = str(urn).split("urn:li:activity:")[-1].split(":")[0]
        post_url = f"https://www.linkedin.com/feed/update/urn:li:activity:{activity_id}/"

    # Nom de l'auteur
    author_name = ""
    name_el = (
        soup.find(class_=re.compile(r"update-components-actor__name|feed-shared-actor__name"))
        or soup.find(class_=re.compile(r"update-components-actor__title"))
    )
    if name_el:
        # Priorité à l'élément avec aria-hidden="true" pour éviter les doublons avec visually-hidden
        aria_name = name_el.find(attrs={"aria-hidden": "true"})
        if aria_name:
            author_name = aria_name.get_text(strip=True)
        else:
            # Nettoyer d'éventuels enfants visually-hidden
            vh = name_el.find(class_=re.compile(r"visually-hidden"))
            if vh:
                vh.decompose()
            author_name = name_el.get_text(strip=True)

    # Profil LinkedIn de l'auteur
    author_profile_url = ""
    profile_link_el = soup.find(
        "a",
        href=re.compile(r"/in/[^/?#]+"),
        class_=re.compile(r"update-components-actor|feed-shared-actor|app-aware-link"),
    )
    if not profile_link_el:
        profile_link_el = soup.find("a", href=re.compile(r"/in/[^/?#]+"))
    if profile_link_el and profile_link_el.get("href"):
        author_profile_url = clean_linkedin_url(profile_link_el["href"])

    # Headline / fonction de l'auteur
    author_headline = ""
    headline_el = (
        soup.find(class_=re.compile(r"update-components-actor__description|feed-shared-actor__description"))
        or soup.find(class_=re.compile(r"update-components-actor__supplementary-actor-info"))
        or soup.find(class_=re.compile(r"update-components-actor__sub-description"))
    )
    if headline_el:
        aria_headline = headline_el.find(attrs={"aria-hidden": "true"})
        if aria_headline:
            author_headline = aria_headline.get_text(strip=True)
        else:
            author_headline = headline_el.get_text(strip=True)

    # Date / Âge de publication
    published_date = ""
    date_el = soup.find(class_=re.compile(r"update-components-actor__sub-description|feed-shared-actor__sub-description"))
    if date_el:
        aria_date = date_el.find(attrs={"aria-hidden": "true"})
        raw_date = aria_date.get_text(strip=True) if aria_date else date_el.get_text(strip=True)
        # Supprime les mentions "Modifié", "Edited" et les puces
        clean_date = re.sub(r"[•·]\s*(?:Modifié|Edited|visible.*)?", "", raw_date, flags=re.I).strip()
        published_date = clean_date
    if not published_date:
        time_el = soup.find("time")
        if time_el:
            published_date = time_el.get_text(strip=True)

    # Contenu textuel complet du post
    post_text = ""
    text_el = (
        soup.find(class_=re.compile(r"feed-shared-update-v2__description"))
        or soup.find(class_=re.compile(r"update-components-text"))
        or soup.find(class_=re.compile(r"feed-shared-inline-show-more-text"))
        or soup.find(class_=re.compile(r"feed-shared-text"))
    )
    if text_el:
        # Supprime les boutons 'voir plus' / 'see more' inclus dans le conteneur
        for btn in text_el.find_all(
            ["button", "span"],
            class_=re.compile(r"feed-shared-inline-show-more-text__button|see-more", re.I),
        ):
            btn.decompose()
        # Supprime les éléments cachés pour lecteurs d'écran
        for vh in text_el.find_all(class_=re.compile(r"visually-hidden")):
            vh.decompose()
        raw_text = text_el.get_text(separator="\n", strip=True)
        post_text = html.unescape(raw_text)

    # Si aucun texte n'a été trouvé, tenter une extraction de secours
    if not post_text:
        break_words = soup.find_all("span", class_=re.compile(r"break-words"))
        candidates = [bw.get_text(separator="\n", strip=True) for bw in break_words]
        if candidates:
            # Prendre le bloc le plus long
            post_text = max(candidates, key=len)

    # Validation minimale : il faut au moins un texte de post ou un auteur
    if not post_text and not author_name:
        # Tenter le secours nouvelle UI
        if not author_profile_url:
            p_link = soup.find("a", href=re.compile(r"/in/[^/?#]+"))
            if p_link and p_link.get("href"):
                author_profile_url = clean_linkedin_url(p_link["href"])
            else:
                c_link = soup.find("a", href=re.compile(r"/company/[^/?#]+"))
                if c_link and c_link.get("href"):
                    author_profile_url = clean_linkedin_url(c_link["href"])

        all_lines = [line.strip() for line in soup.get_text(separator="\n").split("\n") if line.strip()]
        filtered_lines = [
            l for l in all_lines
            if not any(l.lower().startswith(x) for x in ("post du fil", "j’aime", "commenter", "partager", "envoyer", "se connecter", "suivre", "sign in"))
        ]

        if not author_name:
            author_links = [
                a for a in soup.find_all("a", href=re.compile(r"/(in|company)/[^/?#]+"))
                if a.get_text(strip=True)
            ]
            if author_links:
                raw_name = author_links[0].get_text(strip=True)
                author_name = re.sub(r"•.*$", "", raw_name).strip()

        if not author_headline:
            for l in filtered_lines[1:5]:
                if any(w in l.lower() for w in ("director", "directrice", "directeur", "engineer", "lead", "cto", "ceo", "founder", "manager", "developer", "devops", "sre", "cloud", "freelance", "consultant", "tech", "recruiter", "talent", "rh", "hr", "randstad", "php", "laravel", "it")):
                    author_headline = l
                    break

        if not published_date:
            for l in filtered_lines[:6]:
                if re.search(r"\b\d+\s*(?:min|h|j|d|w|sem|mois|m|an|yr)\b", l, re.I):
                    published_date = l
                    break

        if not post_text:
            body_lines = []
            skip_header = True
            for line in filtered_lines:
                if skip_header:
                    if line in (author_headline, published_date, author_name) or "•" in line:
                        continue
                    skip_header = False
                body_lines.append(line)
            if body_lines:
                post_text = "\n".join(body_lines)

    if not post_text or not (author_name or author_profile_url):
        return None

    # Extraction des coordonnées
    extracted_emails = extract_emails(post_text)
    extracted_phones = extract_phones(post_text)

    # Génération d'un identifiant unique si aucun URN explicite
    post_id = str(urn).strip()
    if not post_id:
        fallback_source = f"{author_profile_url or author_name}_{post_text[:60]}"
        post_id = f"custom_post_{abs(hash(fallback_source))}"
    if not post_url:
        post_url = f"https://www.linkedin.com/search/results/content/?post_id={post_id}"

    return {
        "id": post_id,
        "author_name": author_name,
        "author_headline": author_headline,
        "author_profile_url": author_profile_url,
        "post_url": post_url,
        "post_text": post_text,
        "published_date": published_date,
        "extracted_emails": extracted_emails,
        "extracted_phones": extracted_phones,
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def parse_posts_from_html(html_content: str) -> list[dict]:
    """Extrait tous les posts présents dans un document HTML LinkedIn (compatible ancienne et nouvelle UI)."""
    if not html_content:
        return []
    soup = BeautifulSoup(html_content, "html.parser")
    # 1. Sélecteurs classiques
    containers = soup.find_all(
        lambda tag: tag.name in ("div", "li")
        and (
            tag.get("data-urn", "").startswith("urn:li:activity:")
            or tag.get("data-chameleon-result-urn", "").startswith("urn:li:activity:")
            or "feed-shared-update-v2" in tag.get("class", [])
            or "reusable-search__result-container" in tag.get("class", [])
        )
    )

    # 2. Sélecteurs nouvelle interface LinkedIn (titres h2 'Post du fil d’actualité', 'Feed post', etc.)
    if not containers:
        for h2 in soup.find_all("h2"):
            h2_text = h2.get_text().strip().lower()
            if any(w in h2_text for w in ("fil", "post", "feed", "actualité")):
                card = h2
                for _ in range(3):
                    if card.parent and card.parent.name == "div":
                        card = card.parent
                if card not in containers:
                    containers.append(card)

    results: list[dict] = []
    seen_ids: set[str] = set()

    for container in containers:
        parsed = parse_post_card(container)
        if parsed and parsed["id"] not in seen_ids:
            seen_ids.add(parsed["id"])
            results.append(parsed)

    return results


class LinkedInPostsScraper:
    """
    Scrappeur Playwright déterministe pour posts et décideurs LinkedIn.
    Supporte les profils persistants, la détection de connexion et l'export multi-formats.
    """

    def __init__(
        self,
        keywords: str | None = None,
        search_url: str | None = None,
        profile_dir: Path | str | None = None,
        output_dir: Path | str = DATA_DIR,
        headless: bool = True,
        timeout_sec: int = 30,
        max_posts: int = 20,
    ):
        self.keywords = keywords or DEFAULT_SEARCH_KEYWORDS
        self.max_posts = max_posts
        if search_url:
            self.search_url = search_url
        elif keywords:
            self.search_url = build_search_url(keywords)
        else:
            self.search_url = DEFAULT_SEARCH_URL

        # Profil persistant
        if profile_dir is not None:
            self.profile_dir = Path(profile_dir).resolve()
        else:
            self.profile_dir = (PROFILES_DIR / "linkedin").resolve()
        self.profile_dir.mkdir(parents=True, exist_ok=True)

        # Répertoire d'export
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self.headless = headless
        self.timeout_sec = timeout_sec

        # Chemins de persistance
        self.db_path = self.output_dir / "freelanceflow.db"
        self.json_posts_path = self.output_dir / "linkedin_posts.json"
        self.csv_posts_path = self.output_dir / "linkedin_posts.csv"
        self.json_contacts_path = self.output_dir / "linkedin_contacts.json"
        self.csv_contacts_path = self.output_dir / "linkedin_contacts.csv"

        self.posts: list[dict] = []
        self.storage_state_path = (self.profile_dir.parent / "linkedin_storage_state.json").resolve()

    def _clean_profile_locks(self) -> None:
        """Supprime les verrous Chromium orphelins dans le profil persistant."""
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock_path = self.profile_dir / lock_name
            if lock_path.is_symlink() or lock_path.exists():
                try:
                    lock_path.unlink(missing_ok=True)
                except Exception:
                    pass

    async def scrape_posts(self, max_posts: int = 20, auto_save: bool = True) -> list[dict]:
        """
        Navigue sur la recherche de posts LinkedIn avec le profil persistant,
        extrait jusqu'à max_posts publications et les sauvegarde.
        """
        self._clean_profile_locks()

        async with async_playwright() as pw:
            # Lancement de Chromium avec profil persistant
            context: BrowserContext = await pw.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=self.headless,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
                viewport={"width": 1280, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
            )

            try:
                page: Page = context.pages[0] if context.pages else await context.new_page()
                page.set_default_timeout(self.timeout_sec * 1000)

                # 1. Injection prioritaire du cookie li_at depuis le .env si configuré
                if LINKEDIN_LI_AT:
                    logger.info("🔑 Injection du cookie de session LINKEDIN_LI_AT depuis le .env...")
                    try:
                        await context.add_cookies([
                            {
                                "name": "li_at",
                                "value": LINKEDIN_LI_AT,
                                "domain": ".linkedin.com",
                                "path": "/",
                                "httpOnly": True,
                                "secure": True,
                                "sameSite": "Lax",
                            }
                        ])
                    except Exception as e:
                        logger.warning(f"Impossible d'injecter li_at: {e}")
                elif self.storage_state_path.exists():
                    try:
                        with open(self.storage_state_path, "r", encoding="utf-8") as f:
                            state_data = json.load(f)
                        raw_cookies = state_data.get("cookies", [])
                        # Dédupliquer les cookies pour éviter les boucles de redirection
                        dedup_cookies = []
                        seen_cookie_keys = set()
                        for c in raw_cookies:
                            ckey = (c.get("name"), c.get("domain"))
                            if c.get("name") == "li_at" and c.get("domain") != ".linkedin.com":
                                continue
                            if ckey not in seen_cookie_keys:
                                seen_cookie_keys.add(ckey)
                                dedup_cookies.append(c)
                        if dedup_cookies:
                            await context.add_cookies(dedup_cookies)
                            logger.info(f"🔄 Restauration de {len(dedup_cookies)} cookies uniques depuis {self.storage_state_path.name}")
                    except Exception as e:
                        logger.debug(f"Impossible de restaurer le storage_state: {e}")

                logger.info(f"Navigation vers la recherche LinkedIn : {self.search_url}")
                try:
                    await page.goto(self.search_url, wait_until="domcontentloaded")
                except Exception as goto_err:
                    if "ERR_TOO_MANY_REDIRECTS" in str(goto_err) or "chromewebdata" in str(goto_err):
                        # LinkedIn rejette le cookie li_at expiré/invalide avec des redirections 302 'delete me' en boucle
                        logger.warning("Cookie de session rejeté par LinkedIn (boucle de redirection détectée).")
                        await context.clear_cookies()
                        raise LinkedInNotLoggedInError(
                            "Le jeton LINKEDIN_LI_AT fourni a expiré ou n'est plus reconnu par LinkedIn.\n"
                            "👉 Pour actualiser votre session : reconnectez-vous via 'python main.py login-linkedin' "
                            "ou copiez à nouveau la valeur fraîche du cookie 'li_at' dans votre fichier .env."
                        ) from None
                    else:
                        raise

                # Attente du chargement initial
                await asyncio.sleep(3.0)

                page_url = page.url
                page_title = await page.title()
                logger.info(f"Page chargée : '{page_title}' | URL: {page_url}")

                page_content = await page.content()

                if is_linkedin_login_required(page_url, page_content):
                    raise LinkedInNotLoggedInError(
                        "Vous n'êtes pas connecté sur LinkedIn. Lancez 'python main.py login-linkedin' "
                        "pour vous connecter avec votre profil persistant."
                    )

                collected_posts: list[dict] = []
                seen_ids: set[str] = set()
                scroll_attempts = 0
                max_scroll_attempts = 15

                while len(collected_posts) < max_posts and scroll_attempts < max_scroll_attempts:
                    # Tenter d'étendre les textes tronqués ("voir plus" / "see more")
                    try:
                        see_more_buttons = await page.query_selector_all(
                            "button.feed-shared-inline-show-more-text__button, "
                            "button[aria-label*='voir plus'], "
                            "button[aria-label*='see more']"
                        )
                        for btn in see_more_buttons[:10]:
                            try:
                                if await btn.is_visible():
                                    await btn.click(timeout=1000)
                            except Exception:
                                pass
                    except Exception:
                        pass

                    # Récupération du HTML actuel et extraction des cartes
                    current_html = await page.content()
                    new_cards = parse_posts_from_html(current_html)
                    logger.info(
                        f"Scroll #{scroll_attempts + 1} : {len(new_cards)} carte(s) repérée(s) "
                        f"({len(collected_posts)}/{max_posts} collecté(s))"
                    )

                    added_in_round = 0
                    for c in new_cards:
                        if c["id"] not in seen_ids:
                            seen_ids.add(c["id"])
                            collected_posts.append(c)
                            added_in_round += 1
                            if len(collected_posts) >= max_posts:
                                break

                    # Scroll vers le bas pour charger de nouveaux posts
                    await page.evaluate("window.scrollBy(0, 1000)")
                    await asyncio.sleep(1.5)
                    scroll_attempts += 1

                self.posts = collected_posts
                if auto_save:
                    self.save_and_export(self.posts)

                # Rafraîchir le snapshot de session storage_state
                try:
                    await context.storage_state(path=str(self.storage_state_path))
                except Exception:
                    pass

                return self.posts

            finally:
                await context.close()

    def save_and_export(
        self,
        posts: list[dict] | None = None,
        export_files: bool = False,
    ) -> dict:
        """
        Persiste les posts et met à jour automatiquement la table contacts
        dans SQLite, et optionnellement exporte en JSON et CSV si export_files=True.
        """
        import sqlite3

        if posts is not None:
            self.posts = posts

        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()

            # 1. Table linkedin_posts
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS linkedin_posts (
                    id TEXT PRIMARY KEY,
                    author_name TEXT,
                    author_headline TEXT,
                    author_profile_url TEXT,
                    post_url TEXT,
                    post_text TEXT,
                    published_date TEXT,
                    extracted_emails TEXT,
                    extracted_phones TEXT,
                    created_at TEXT
                )
                """
            )

            # 2. Table contacts (décideurs / leads)
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS contacts (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    headline TEXT,
                    profile_url TEXT,
                    author_name TEXT,
                    author_headline TEXT,
                    author_profile_url TEXT,
                    company TEXT,
                    role TEXT,
                    emails TEXT,
                    phones TEXT,
                    last_post_id TEXT,
                    last_post_url TEXT,
                    post_count INTEGER DEFAULT 1,
                    created_at TEXT,
                    last_seen_at TEXT
                )
                """
            )

            # Auto-migration défensive des colonnes contacts si la table existait déjà avec un autre schéma
            existing_cols = {col[1] for col in cursor.execute("PRAGMA table_info(contacts)").fetchall()}
            for col_name, col_type in [
                ("name", "TEXT"),
                ("headline", "TEXT"),
                ("profile_url", "TEXT"),
                ("author_name", "TEXT"),
                ("author_headline", "TEXT"),
                ("author_profile_url", "TEXT"),
                ("company", "TEXT"),
                ("emails", "TEXT"),
                ("phones", "TEXT"),
                ("last_post_id", "TEXT"),
                ("last_post_url", "TEXT"),
                ("post_count", "INTEGER DEFAULT 1"),
                ("created_at", "TEXT"),
                ("last_seen_at", "TEXT"),
            ]:
                if col_name not in existing_cols:
                    cursor.execute(f"ALTER TABLE contacts ADD COLUMN {col_name} {col_type}")

            new_posts_count = 0
            for post in self.posts:
                pid = post.get("id")
                if not pid:
                    continue

                # Vérifier si le post existe déjà
                cursor.execute("SELECT id FROM linkedin_posts WHERE id = ?", (pid,))
                exists = cursor.fetchone() is not None
                if not exists:
                    new_posts_count += 1

                created_at = post.get("created_at") or now_iso
                emails_json = json.dumps(post.get("extracted_emails", []), ensure_ascii=False)
                phones_json = json.dumps(post.get("extracted_phones", []), ensure_ascii=False)

                cursor.execute(
                    """
                    INSERT OR REPLACE INTO linkedin_posts (
                        id, author_name, author_headline, author_profile_url,
                        post_url, post_text, published_date,
                        extracted_emails, extracted_phones, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pid,
                        post.get("author_name", ""),
                        post.get("author_headline", ""),
                        post.get("author_profile_url", ""),
                        post.get("post_url", ""),
                        post.get("post_text", ""),
                        post.get("published_date", ""),
                        emails_json,
                        phones_json,
                        created_at,
                    ),
                )

                # Mise à jour automatique de la table contacts
                author_name = (post.get("author_name") or "").strip()
                author_profile = (post.get("author_profile_url") or "").strip()
                author_headline = (post.get("author_headline") or "").strip()
                role, company = parse_author_headline(author_headline)

                contact_id = author_profile or author_name
                if contact_id:
                    cursor.execute(
                        "SELECT emails, phones, post_count, created_at FROM contacts WHERE id = ?",
                        (contact_id,),
                    )
                    row = cursor.fetchone()

                    post_emails = post.get("extracted_emails", [])
                    post_phones = post.get("extracted_phones", [])

                    if row:
                        old_emails = json.loads(row[0] or "[]")
                        old_phones = json.loads(row[1] or "[]")
                        old_count = row[2] or 1
                        contact_created_at = row[3] or now_iso

                        # Fusionner et dédupliquer emails et téléphones
                        merged_emails = list(dict.fromkeys(old_emails + post_emails))
                        merged_phones = list(dict.fromkeys(old_phones + post_phones))
                        new_count = old_count + 1

                        cursor.execute(
                            """
                            UPDATE contacts SET
                                name = ?,
                                headline = ?,
                                profile_url = ?,
                                author_name = ?,
                                author_headline = ?,
                                author_profile_url = ?,
                                company = ?,
                                role = ?,
                                emails = ?,
                                phones = ?,
                                last_post_id = ?,
                                last_post_url = ?,
                                post_count = ?,
                                last_seen_at = ?
                            WHERE id = ?
                            """,
                            (
                                author_name or contact_id,
                                author_headline,
                                author_profile,
                                author_name or contact_id,
                                author_headline,
                                author_profile,
                                company,
                                role,
                                json.dumps(merged_emails, ensure_ascii=False),
                                json.dumps(merged_phones, ensure_ascii=False),
                                pid,
                                post.get("post_url", ""),
                                new_count,
                                now_iso,
                                contact_id,
                            ),
                        )
                    else:
                        cursor.execute(
                            """
                            INSERT INTO contacts (
                                id, name, headline, profile_url,
                                author_name, author_headline, author_profile_url,
                                company, role, emails, phones,
                                last_post_id, last_post_url, post_count,
                                created_at, last_seen_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                contact_id,
                                author_name or contact_id,
                                author_headline,
                                author_profile,
                                author_name or contact_id,
                                author_headline,
                                author_profile,
                                company,
                                role,
                                json.dumps(post_emails, ensure_ascii=False),
                                json.dumps(post_phones, ensure_ascii=False),
                                pid,
                                post.get("post_url", ""),
                                1,
                                now_iso,
                                now_iso,
                            ),
                        )

            conn.commit()

            # 3. Export JSON & CSV pour linkedin_posts
            cursor.execute(
                """
                SELECT id, author_name, author_headline, author_profile_url,
                       post_url, post_text, published_date,
                       extracted_emails, extracted_phones, created_at
                FROM linkedin_posts ORDER BY created_at DESC
                """
            )
            posts_rows = cursor.fetchall()

            all_posts_data = []
            for r in posts_rows:
                all_posts_data.append(
                    {
                        "id": r[0],
                        "author_name": r[1],
                        "author_headline": r[2],
                        "author_profile_url": r[3],
                        "post_url": r[4],
                        "post_text": r[5],
                        "published_date": r[6],
                        "extracted_emails": json.loads(r[7] or "[]"),
                        "extracted_phones": json.loads(r[8] or "[]"),
                        "created_at": r[9],
                    }
                )

            if export_files:
                with open(self.json_posts_path, "w", encoding="utf-8") as f:
                    json.dump(all_posts_data, f, ensure_ascii=False, indent=2)

                post_csv_fields = [
                    "id",
                    "author_name",
                    "author_headline",
                    "author_profile_url",
                    "post_url",
                    "post_text",
                    "published_date",
                    "extracted_emails",
                    "extracted_phones",
                    "created_at",
                ]
                with open(self.csv_posts_path, "w", encoding="utf-8", newline="") as f:
                    writer = csv.DictWriter(f, fieldnames=post_csv_fields)
                    writer.writeheader()
                    for p in all_posts_data:
                        row_dict = dict(p)
                        row_dict["extracted_emails"] = ", ".join(p["extracted_emails"])
                        row_dict["extracted_phones"] = ", ".join(p["extracted_phones"])
                        row_dict["post_text"] = (p["post_text"] or "").replace("\n", " ")
                        writer.writerow(row_dict)

            # 4. Export JSON & CSV pour contacts
            cursor.execute(
                """
                SELECT id, name, headline, profile_url, company, role,
                       emails, phones, last_post_id, last_post_url,
                       post_count, created_at, last_seen_at
                FROM contacts ORDER BY last_seen_at DESC
                """
            )
            contacts_rows = cursor.fetchall()

            all_contacts_data = []
            for cr in contacts_rows:
                all_contacts_data.append(
                    {
                        "id": cr[0],
                        "name": cr[1],
                        "headline": cr[2],
                        "profile_url": cr[3],
                        "company": cr[4],
                        "role": cr[5],
                        "emails": json.loads(cr[6] or "[]"),
                        "phones": json.loads(cr[7] or "[]"),
                        "last_post_id": cr[8],
                        "last_post_url": cr[9],
                        "post_count": cr[10],
                        "created_at": cr[11],
                        "last_seen_at": cr[12],
                    }
                )

            if export_files:
                with open(self.json_contacts_path, "w", encoding="utf-8") as f:
                    json.dump(all_contacts_data, f, ensure_ascii=False, indent=2)

                # Écrire également data/contacts.json comme alias de compatibilité
                compat_contacts_json = self.output_dir / "contacts.json"
                with open(compat_contacts_json, "w", encoding="utf-8") as f:
                    json.dump(all_contacts_data, f, ensure_ascii=False, indent=2)

                contact_csv_fields = [
                    "id",
                    "name",
                    "headline",
                    "profile_url",
                    "company",
                    "role",
                    "emails",
                    "phones",
                    "last_post_id",
                    "last_post_url",
                    "post_count",
                    "created_at",
                    "last_seen_at",
                ]
                with open(self.csv_contacts_path, "w", encoding="utf-8", newline="") as f:
                    writer = csv.DictWriter(f, fieldnames=contact_csv_fields)
                    writer.writeheader()
                    for c in all_contacts_data:
                        c_row = dict(c)
                        c_row["emails"] = ", ".join(c["emails"])
                        c_row["phones"] = ", ".join(c["phones"])
                        writer.writerow(c_row)

                compat_contacts_csv = self.output_dir / "contacts.csv"
                with open(compat_contacts_csv, "w", encoding="utf-8", newline="") as f:
                    writer = csv.DictWriter(f, fieldnames=contact_csv_fields)
                    writer.writeheader()
                    for c in all_contacts_data:
                        c_row = dict(c)
                        c_row["emails"] = ", ".join(c["emails"])
                        c_row["phones"] = ", ".join(c["phones"])
                        writer.writerow(c_row)

        return {
            "total_posts": len(all_posts_data),
            "new_posts_count": new_posts_count,
            "total_contacts": len(all_contacts_data),
            "db_path": str(self.db_path),
            "json_path": str(self.json_posts_path) if export_files else "",
            "csv_path": str(self.csv_posts_path) if export_files else "",
            "contacts_json_path": str(self.json_contacts_path) if export_files else "",
            "contacts_csv_path": str(self.csv_contacts_path) if export_files else "",
        }

    def start_monitoring(self, interval_minutes: int = 30, max_posts: int = 20) -> None:
        """Boucle de surveillance périodique pour scraper les nouveaux posts LinkedIn."""
        cycle = 0
        try:
            while True:
                cycle += 1
                now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                print(f"\n[{now_str}] 🔄 Cycle LinkedIn Posts #{cycle}...")
                posts = asyncio.run(self.scrape_posts(max_posts=max_posts, auto_save=True))
                print(
                    f"✅ Cycle #{cycle} terminé : {len(posts)} posts collectés."
                )
                print(f"⏳ Prochain passage dans {interval_minutes} minute(s)...")
                time.sleep(interval_minutes * 60)
        except KeyboardInterrupt:
            print("\n🛑 Arrêt du monitoring LinkedIn demandé par l'utilisateur.")
