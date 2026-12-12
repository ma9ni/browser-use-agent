"""
Diagnostic script pour observer le flux réel d'authentification TLScontact.
Ce script suit le parcours auto_reconnect étape par étape avec screenshots.
"""
import asyncio
import logging
from pathlib import Path
from playwright.async_api import async_playwright

logging.basicConfig(level=logging.INFO)

# Config TLS
TLS_TUNIS_URL = "https://visas-fr.tlscontact.com/fr-fr/centre/tn-tunis"
TLS_EMAIL = "ahmednabli92@gmail.com"
TLS_PASSWORD = "Ahmed9292!"

SCREENSHOTS_DIR = Path("screenshots/diagnostic")
SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

step = 0

async def screenshot(page, label):
    global step
    step += 1
    path = SCREENSHOTS_DIR / f"step_{step:02d}_{label}.png"
    await page.screenshot(path=str(path), full_page=True)
    print(f"📸 Step {step}: {label} → {path}")
    return path

async def print_page_info(page, label):
    print(f"\n{'='*60}")
    print(f"📋 {label}")
    print(f"   URL: {page.url}")
    # Extraire le titre et les boutons/liens visibles
    title = await page.title()
    print(f"   Title: {title}")
    
    # Trouver tous les boutons
    buttons = page.locator("button, input[type='submit'], a[role='button']")
    count = await buttons.count()
    print(f"   Buttons count: {count}")
    for i in range(min(count, 10)):
        btn = buttons.nth(i)
        text = await btn.inner_text()
        visible = await btn.is_visible()
        print(f"     [{i}] {text.strip()[:80]} (visible={visible})")
    
    # Trouver les iframes (reCAPTCHA)
    iframes = page.locator("iframe")
    iframe_count = await iframes.count()
    if iframe_count > 0:
        print(f"   Iframes: {iframe_count}")
        for i in range(iframe_count):
            iframe = iframes.nth(i)
            src = await iframe.get_attribute("src") or ""
            title_attr = await iframe.get_attribute("title") or ""
            print(f"     [{i}] src={src[:80]} title={title_attr[:50]}")
    
    # Détecter les overlays qui bloquent les clics
    overlays = page.locator("div[style*='z-index'], div.fixed, div.modal-backdrop, div.fade-enter")
    overlay_count = await overlays.count()
    if overlay_count > 0:
        print(f"   Overlays detected: {overlay_count}")
        for i in range(min(overlay_count, 5)):
            ov = overlays.nth(i)
            classes = await ov.get_attribute("class") or ""
            style = await ov.get_attribute("style") or ""
            z_index = ""
            if "z-index" in style:
                z_index = style.split("z-index")[1].split(";")[0].strip()
            print(f"     [{i}] class={classes[:60]} z-index={z_index}")

async def main():
    global step
    print("🔍 DIAGNOSTIC TLScontact - Flux d'authentification réel")
    print("="*60)
    
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        page = await context.new_page()
        
        # Step 1: Navigation vers la page du centre
        print("\n🌐 Step 1: Navigation vers TLScontact Tunis...")
        await page.goto(TLS_TUNIS_URL, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(3000)
        await screenshot(page, "center_page")
        await print_page_info(page, "Page du centre")
        
        # Step 2: Clic sur "Prendre rendez-vous"
        print("\n🖱️  Step 2: Clic sur 'Prendre rendez-vous'...")
        rdv_btn = page.locator(
            "a:has-text('Prendre rendez-vous'), button:has-text('Prendre rendez-vous'), "
            "a:has-text('PRENDRE RENDEZ-VOUS'), button:has-text('PRENDRE RENDEZ-VOUS')"
        ).first
        if await rdv_btn.count() > 0:
            await rdv_btn.click()
            await page.wait_for_timeout(5000)
            await screenshot(page, "after_rdv_click")
            await print_page_info(page, "Après clic RDV")
        else:
            print("❌ Bouton RDV non trouvé")
        
        # Step 3: Répondre aux questions de la modale
        print("\n📋 Step 3: Réponse aux questions de la modale...")
        for q in range(5):  # Maximum 5 questions
            radio = page.locator("input[type='radio']").first
            if await radio.count() == 0:
                break
            if not await radio.is_checked():
                await radio.click()
                await page.wait_for_timeout(500)
            
            next_btn = page.locator("button:has-text('Suivant'), button:has-text('SUIVANT')").first
            if await next_btn.count() > 0:
                await next_btn.click()
                await page.wait_for_timeout(1500)
                await screenshot(page, f"modal_question_{q}")
                await print_page_info(page, f"Modale question {q}")
            else:
                break
        
        # Step 4: Chercher le bouton "Se connecter"
        print("\n🔐 Step 4: Recherche du bouton 'Se connecter'...")
        await screenshot(page, "before_login_search")
        await print_page_info(page, "Avant recherche login")
        
        # Chercher tous les éléments qui pourraient être le bouton de connexion
        connect_selectors = [
            "a:has-text('SE CONNECTER'), button:has-text('SE CONNECTER')",
            "a:has-text('Se connecter'), button:has-text('Se connecter')",
            "a[href*='login']",
            "button:has-text('Connect')",
        ]
        
        for selector in connect_selectors:
            btn = page.locator(selector).first
            count = await btn.count()
            if count > 0:
                text = await btn.inner_text()
                visible = await btn.is_visible()
                enabled = await btn.is_enabled()
                print(f"   ✅ Found: '{text.strip()[:50]}' (visible={visible}, enabled={enabled})")
                
                # Vérifier s'il est bloqué par un overlay
                bounding_box = await btn.bounding_box()
                if bounding_box:
                    cx = bounding_box["x"] + bounding_box["width"] / 2
                    cy = bounding_box["y"] + bounding_box["height"] / 2
                    # Vérifier ce qui est au centre du bouton
                    element_at_point = await page.evaluate("""
                        ([x, y]) => {
                            const el = document.elementFromPoint(x, y);
                            return el ? el.outerHTML.substring(0, 200) : null;
                        }
                    """, [cx, cy])
                    print(f"   Element at center point: {element_at_point[:150] if element_at_point else 'null'}")
                break
        else:
            print("   ❌ Aucun bouton de connexion trouvé")
        
        # Step 5: Essayer de cliquer avec force (bypass overlay)
        print("\n🔨 Step 5: Tentative de clic forcé (dispatch event)...")
        connect_btn = page.locator(
            "a:has-text('SE CONNECTER'), button:has-text('SE CONNECTER'), "
            "a:has-text('Se connecter'), button:has-text('Se connecter'), "
            "a[href*='login']"
        ).first
        
        if await connect_btn.count() > 0:
            # Essayer force=True pour bypass les overlays
            try:
                await connect_btn.click(force=True, timeout=5000)
                await page.wait_for_timeout(5000)
                await screenshot(page, "after_force_click")
                await print_page_info(page, "Après clic forcé")
            except Exception as e:
                print(f"   ❌ Force click failed: {e}")
                # Essayer dispatch event
                try:
                    await connect_btn.dispatch_event("click")
                    await page.wait_for_timeout(5000)
                    await screenshot(page, "after_dispatch_click")
                    await print_page_info(page, "Après dispatch event")
                except Exception as e2:
                    print(f"   ❌ Dispatch event failed: {e2}")
        
        # Step 6: Fermer les overlays/modales si présents
        print("\n🚪 Step 6: Fermeture des overlays/modales...")
        # Chercher les boutons de fermeture
        close_btns = page.locator("button:has-text('Fermer'), button:has-text('FERMER'), button.close, .modal-close, button:has-text('X')")
        close_count = await close_btns.count()
        if close_count > 0:
            print(f"   Found {close_count} close buttons")
            for i in range(close_count):
                cb = close_btns.nth(i)
                text = await cb.inner_text()
                print(f"     [{i}] {text.strip()[:30]}")
                await cb.click(force=True)
                await page.wait_for_timeout(1000)
        
        await screenshot(page, "after_close_overlays")
        await print_page_info(page, "Après fermeture overlays")
        
        # Step 7: Navigation directe vers Keycloak si pas de formulaire
        print("\n🌐 Step 7: Navigation directe vers la page de login...")
        await page.goto("https://visas-fr.tlscontact.com/fr-fr/login", wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(3000)
        await screenshot(page, "direct_login_page")
        await print_page_info(page, "Page de login directe")
        
        # Step 8: Si redirection vers une page d'erreur, cliquer sur le lien de retour
        print("\n🔙 Step 8: Gestion de la page d'erreur si présente...")
        error_link = page.locator("a", has_text="Revenir à l'application").first
        if await error_link.count() > 0:
            print("   Page d'erreur détectée, clic sur 'Revenir à l'application'...")
            await error_link.click()
            await page.wait_for_timeout(3000)
            await screenshot(page, "after_error_return")
            await print_page_info(page, "Après retour depuis erreur")
        
        # Step 9: Chercher le formulaire de connexion
        print("\n📝 Step 9: Recherche du formulaire de connexion...")
        username = page.locator("input[type='email'], input[name='username'], #username").first
        password = page.locator("input[type='password']").first
        
        if await username.count() > 0 and await password.count() > 0:
            print("   ✅ Formulaire trouvé !")
            await screenshot(page, "login_form_found")
            await print_page_info(page, "Formulaire de connexion")
        else:
            print("   ❌ Formulaire non trouvé")
            # Chercher tous les inputs
            inputs = page.locator("input")
            input_count = await inputs.count()
            print(f"   Total inputs: {input_count}")
            for i in range(input_count):
                inp = inputs.nth(i)
                type_attr = await inp.get_attribute("type")
                name_attr = await inp.get_attribute("name")
                print(f"     [{i}] type={type_attr} name={name_attr}")
        
        # Keep browser open for manual inspection
        print("\n" + "="*60)
        print("🔍 BROWSER LEFT OPEN FOR MANUAL INSPECTION")
        print("   Press Ctrl+C to close and finish diagnostic")
        print("="*60)
        
        try:
            while True:
                await asyncio.sleep(1)
        except KeyboardInterrupt:
            print("\n👋 Diagnostic terminé")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
