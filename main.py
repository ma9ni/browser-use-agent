#!/usr/bin/env python3
"""
Point d'entrée unifié pour la suite d'agents Browser-Use & Playwright.
Permet d'exécuter des agents Playwright déterministes (0$ de coût)
ou des agents IA autonomes (Browser-Use + LLM).
"""

import argparse
import asyncio
import sys
from pathlib import Path

from core.config import PROMPTS_DIR, PROJECT_ROOT, DATA_DIR
from core.notifier import send_whatsapp
from agents.playwright.tls_watcher import TLSContactWatcher, interactive_tls_login
from agents.playwright.freework_scraper import FreeWorkScraper
from agents.playwright.cherrypick_scraper import CherryPickScraper
from agents.playwright.collective_scraper import CollectiveScraper
from agents.playwright.welovedevs_scraper import WeLoveDevsScraper
from agents.playwright.lehibou_scraper import LeHibouScraper
from agents.playwright.freelancecom_scraper import FreelanceComScraper
from agents.enrichment.company_enricher import CompanyEnricher
from agents.playwright.linkedin_posts_scraper import (
    LinkedInPostsScraper,
    LinkedInNotLoggedInError,
    interactive_linkedin_login,
)
from agents.playwright.funding_scraper import FundingScraper
from agents.playwright.international_scraper import (
    InternationalScraper,
    RemoteOKScraper,
    WeWorkRemotelyScraper,
)
from agents.intelligence.funding_matcher import FundingMatcher
from agents.intelligence.source_scout import SourceScout
from agents.llm.browser_agent import LLMBrowserAgent


def cmd_tls(args):
    """Lance l'agent Playwright TLScontact Tunis (0$ LLM)."""
    print("\n" + "=" * 65)
    print("⚡ AGENT PLAYWRIGHT TLSCONTACT TUNIS (100% GRATUIT / 0$ LLM)")
    print("=" * 65)
    print(f"🎯 Centre surveillé       : Tunis (tnTUN2fr)")
    print(f"⏱️  Mode                   : {'Boucle toutes les ' + str(args.interval) + ' min' if args.interval > 0 else 'Vérification unique'}")
    if args.interval > 0 and args.heartbeat > 0:
        hb_h = (args.interval * args.heartbeat) / 60.0
        print(f"💬 Rapport Heartbeat      : Tous les {args.heartbeat} passages (~{hb_h:.1f} heures)")
    print(f"🖥️  Affichage navigateur  : {'Arrière-plan (headless)' if args.headless else 'Fenêtre visible en direct'}")
    print("=" * 65 + "\n")

    watcher = TLSContactWatcher(headless=args.headless, timeout_sec=args.timeout, months_to_check=args.months)

    if args.interval <= 0:
        res = asyncio.run(watcher.check_once())
        sys.exit(0 if res.get("success") else 1)
    else:
        watcher.start_monitoring(interval_minutes=args.interval, heartbeat_frequency=args.heartbeat)


def cmd_freework(args):
    """Lance le scrappeur Playwright Free-Work (0$ LLM) et exporte en SQLite, JSON et CSV."""
    queries = args.queries if args.queries else ["SRE", "DevOps"]
    print("\n" + "=" * 65)
    print("💼 SCRAPPEUR PLAYWRIGHT FREE-WORK (100% GRATUIT / 0$ LLM)")
    print("=" * 65)
    print(f"🔎 Mots-clés recherchés   : {', '.join(queries)}")
    print(f"📍 Localisation           : {args.location}")
    print(f"💶 TJM minimum            : {args.min_tjm} €/j {'(strict)' if args.strict_tjm else '(filtre Free-Work)'}")
    print(f"📄 Pages max / requête    : {'Toutes' if args.max_pages <= 0 else args.max_pages}")
    print(f"💾 Dossier d'export       : {args.output_dir}")
    print(f"🖥️  Affichage navigateur   : {'Visible (fenêtre)' if args.headed else 'Arrière-plan (headless)'}")
    print("=" * 65 + "\n")

    scraper = FreeWorkScraper(
        queries=queries,
        location=args.location,
        min_tjm=args.min_tjm,
        remote=args.remote,
        sort=args.sort,
        max_pages=args.max_pages,
        strict_tjm=args.strict_tjm,
        headless=not args.headed,
        timeout_sec=args.timeout,
        output_dir=args.output_dir,
    )

    if args.interval <= 0:
        res = asyncio.run(scraper.scrape_all())
        print("\n" + "=" * 65)
        print(
            f"✅ SCRAPING TERMINÉ : {res['total_scraped']} mission(s) extraite(s) "
            f"({res['new_missions_count']} nouvelle(s), {res['updated_missions_count']} mise(s) à jour)"
        )
        for um in res.get("updated_missions", []):
            print(f"   🔄 Modifiée : {um['title']} ({um['id']}) -> {um['last_changes']}")
        print(f"   • SQLite : {res['db_path']}")
        if res.get("json_path"):
            print(f"   • JSON   : {res['json_path']}")
        if res.get("csv_path"):
            print(f"   • CSV    : {res['csv_path']}")
        print("=" * 65 + "\n")

        if args.notify and res["new_missions"]:
            lines = [f"🚀 *[Free-Work]* {res['new_missions_count']} nouvelle(s) mission(s) :"]
            for m in res["new_missions"][:5]:
                lines.append(f"• *{m['title']}* ({m['tjm_label']}) - {m['location']}\n  {m['url']}")
            send_whatsapp("\n".join(lines))

        sys.exit(0 if res.get("success") else 1)
    else:
        scraper.start_monitoring(interval_minutes=args.interval, notify_whatsapp=args.notify)


SCRAPER_REGISTRY = {
    "freework": ("Free-Work", FreeWorkScraper),
    "cherrypick": ("Cherry Pick", CherryPickScraper),
    "collective": ("Collective.work", CollectiveScraper),
    "welovedevs": ("WeLoveDevs", WeLoveDevsScraper),
    "lehibou": ("LeHibou", LeHibouScraper),
    "freelancecom": ("Freelance.com", FreelanceComScraper),
    "remoteok": ("RemoteOK (International $ USD)", RemoteOKScraper),
    "weworkremotely": ("WeWorkRemotely (International)", WeWorkRemotelyScraper),
}


def cmd_generic_scraper(args):
    """Lance un scrappeur Playwright spécifique (cherrypick, collective, welovedevs, lehibou)."""
    source_key = args.command
    label, scraper_cls = SCRAPER_REGISTRY[source_key]
    queries = args.queries if args.queries else ["SRE", "DevOps"]
    print("\n" + "=" * 65)
    print(f"💼 SCRAPPEUR PLAYWRIGHT {label.upper()} (100% GRATUIT / 0$ LLM)")
    print("=" * 65)
    print(f"🔎 Mots-clés recherchés   : {', '.join(queries)}")
    print(f"📍 Localisation           : {args.location}")
    print(f"💶 TJM minimum            : {args.min_tjm} €/j {'(strict)' if args.strict_tjm else ''}")
    print(f"📄 Pages max / requête    : {'Toutes' if args.max_pages <= 0 else args.max_pages}")
    print(f"💾 Dossier d'export       : {args.output_dir}")
    print(f"🖥️  Affichage navigateur   : {'Visible (fenêtre)' if args.headed else 'Arrière-plan (headless)'}")
    print("=" * 65 + "\n")

    scraper = scraper_cls(
        queries=queries,
        location=args.location,
        min_tjm=args.min_tjm,
        max_pages=args.max_pages,
        strict_tjm=args.strict_tjm,
        headless=not args.headed,
        timeout_sec=args.timeout,
        output_dir=args.output_dir,
    )

    if args.interval <= 0:
        res = asyncio.run(scraper.scrape_all())
        print("\n" + "=" * 65)
        print(
            f"✅ SCRAPING {label.upper()} TERMINÉ : {res['total_scraped']} mission(s) extraite(s) "
            f"({res['new_missions_count']} nouvelle(s), {res.get('updated_missions_count', 0)} mise(s) à jour)"
        )
        for um in res.get("updated_missions", []):
            print(f"   🔄 Modifiée : {um['title']} ({um['id']}) -> {um.get('last_changes')}")
        print(f"   • SQLite : {res['db_path']}")
        if res.get("json_path"):
            print(f"   • JSON   : {res['json_path']}")
        if res.get("csv_path"):
            print(f"   • CSV    : {res['csv_path']}")
        print("=" * 65 + "\n")
        sys.exit(0 if res.get("success") else 1)
    else:
        scraper.start_monitoring(interval_minutes=args.interval, notify_whatsapp=args.notify)


def cmd_missions_all(args):
    """Lance tous les scrappeurs de missions en séquence ou en continu et consolide all_missions.{db,json,csv}."""
    import datetime, time
    queries = args.queries if args.queries else ["SRE", "DevOps"]
    sources = args.sources if args.sources else ["freework", "cherrypick", "collective", "welovedevs", "lehibou"]

    def run_cycle():
        total_all = 0
        new_all = 0
        upd_all = 0
        for src in sources:
            if src not in SCRAPER_REGISTRY:
                continue
            label, cls = SCRAPER_REGISTRY[src]
            print(f"\n🚀 [{label}] Démarrage du scraping...")
            scraper = cls(
                queries=queries,
                location=args.location,
                min_tjm=args.min_tjm,
                max_pages=args.max_pages,
                strict_tjm=args.strict_tjm,
                headless=not args.headed,
                timeout_sec=args.timeout,
                output_dir=args.output_dir,
            )
            try:
                res = asyncio.run(scraper.scrape_all())
                total_all += res.get("total_scraped", 0)
                new_all += res.get("new_missions_count", 0)
                upd_all += res.get("updated_missions_count", 0)
                print(
                    f"   ✅ {label}: {res.get('total_scraped', 0)} missions "
                    f"({res.get('new_missions_count', 0)} nouvelles, {res.get('updated_missions_count', 0)} mises à jour)"
                )
            except Exception as e:
                print(f"   ⚠️ Erreur sur {label}: {e}")
        out = Path(args.output_dir).resolve()
        print("\n" + "=" * 65)
        print(f"🏁 BILAN MULTI-SOURCES : {total_all} missions ({new_all} nouvelles, {upd_all} mises à jour)")
        print(f"   • Base Unique SQLite  : {out / 'freelanceflow.db'}")
        print("=" * 65 + "\n")

    if args.interval <= 0:
        run_cycle()
    else:
        cycle = 0
        try:
            while True:
                cycle += 1
                now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                print(f"\n[{now_s}] 🔄 Cycle Multi-Sources #{cycle}...")
                run_cycle()
                print(f"⏳ Prochain passage dans {args.interval} minute(s)...")
                time.sleep(args.interval * 60)
        except KeyboardInterrupt:
            print("\n🛑 Arrêt du monitoring multi-sources.")


def cmd_enrich_companies(args):
    """Enrichit les entreprises (API Gouv, Dirigeants/CEOs, scraping web emails/tél)."""
    print("\n" + "=" * 65)
    print("🏢 ENRICHISSEMENT ENTREPRISES & DÉCIDEURS (0$ LLM)")
    print("=" * 65)
    enricher = CompanyEnricher(output_dir=args.output_dir)
    if args.company:
        print(f"🔎 Enrichissement pour l'entreprise : {args.company}")
        res = enricher.enrich_company(args.company, domain=args.domain)
        print(f"✅ Résultat : {res.get('name')} | SIREN: {res.get('siren')} | Effectifs: {res.get('employees')}")
        print(f"   Emails: {res.get('emails')} | Tél: {res.get('phones')}")
        print(f"   Dirigeants trouvés: {len(res.get('directors', []))}")
        for d in res.get("directors", []):
            print(f"   • {d.get('first_name')} {d.get('last_name')} ({d.get('role')})")
    elif args.from_missions:
        print(f"📂 Enrichissement automatique depuis la base : {args.from_missions}")
        res = enricher.enrich_from_missions(args.from_missions, limit=args.limit)
        print(f"✅ {len(res)} entreprises enrichies.")
    else:
        default_db = Path(args.output_dir) / "freelanceflow.db"
        if default_db.exists():
            print(f"📂 Enrichissement depuis {default_db}...")
            res = enricher.enrich_from_missions(str(default_db), limit=args.limit)
            print(f"✅ {len(res)} entreprises enrichies.")
        else:
            print("[!] Base freelanceflow.db introuvable. Lancez un scraping de missions d'abord.")
            sys.exit(1)
    enricher.save_and_export()
    print("=" * 65 + "\n")


def cmd_linkedin_posts(args):
    """Scrape les posts LinkedIn récents et opportunités freelance."""
    print("\n" + "=" * 65)
    print("💼 SCRAPPEUR POSTS LINKEDIN & DÉCIDEURS (0$ LLM)")
    print("=" * 65)
    scraper = LinkedInPostsScraper(
        keywords=args.keywords,
        max_posts=args.max_posts,
        headless=not args.headed,
        output_dir=args.output_dir,
    )
    if args.interval <= 0:
        try:
            posts = asyncio.run(scraper.scrape_posts(max_posts=args.max_posts, auto_save=False))
            stats = scraper.save_and_export(posts)
            print(f"✅ {len(posts)} posts extraits et sauvegardés dans {stats['db_path']}")
            print(f"📊 Total en base : {stats['total_posts']} posts, {stats['total_contacts']} contacts")
        except LinkedInNotLoggedInError as err:
            print(f"\n🛑 {err}")
            print("👉 Exécutez : python main.py login-linkedin")
            sys.exit(1)
    else:
        try:
            scraper.start_monitoring(interval_minutes=args.interval, max_posts=args.max_posts)
        except LinkedInNotLoggedInError as err:
            print(f"\n🛑 {err}")
            print("👉 Exécutez : python main.py login-linkedin")
            sys.exit(1)


def cmd_fundings(args):
    """Scrape les levées de fonds tech françaises récentes."""
    print("\n" + "=" * 65)
    print("🚀 SCRAPPEUR LEVÉES DE FONDS TECH (0$ LLM)")
    print("=" * 65)
    scraper = FundingScraper(
        data_dir=args.output_dir,
        use_playwright=args.playwright,
        headless=not args.headed,
    )
    if args.interval <= 0:
        deals = scraper.scrape_fundings(max_pages=args.max_pages)
        scraper.save_and_export()
        stats = scraper.get_db_stats()
        print(f"✅ {len(deals)} levées traitées et sauvegardées.")
        print(f"📊 Total en base : {stats.get('fundings_count')} deals, {stats.get('companies_count')} entreprises, {stats.get('contacts_count')} fondateurs/dirigeants.")
    else:
        scraper.start_monitoring(interval_minutes=args.interval, notify_whatsapp=args.notify)


def cmd_international_missions(args):
    """Scrape les missions internationales Full Remote (RemoteOK & WeWorkRemotely en $ USD)."""
    print("\n" + "=" * 65)
    print("🌍 MISSIONS INTERNATIONALES FULL REMOTE (0$ LLM / $ USD)")
    print("=" * 65)
    scraper = InternationalScraper(
        output_dir=args.output_dir,
        queries=args.queries if args.queries else ["devops", "sre", "cloud"],
        min_tjm=args.min_tjm,
    )
    res = asyncio.run(scraper.scrape_all())
    print("\n" + "=" * 65)
    print(f"✅ COLLECTE INTERNATIONALE TERMINÉE : {res['total_scraped']} missions au total ({res['new_missions_count']} nouvelles)")
    print(f"💾 Base Unique : {res['db_path']}")
    print("=" * 65 + "\n")


def cmd_match_fundings(args):
    """Génère les propositions de valeur et emails d'approche B2B pour les fondateurs/CTOs des startups financées."""
    print("\n" + "=" * 65)
    print("🎯 INTELLIGENCE COMMERCIALE B2B : LEVÉES ➔ PITCH FONDATEURS")
    print("=" * 65)
    matcher = FundingMatcher(db_path=Path(args.output_dir) / "freelanceflow.db")
    created = matcher.generate_all_pitches(limit=args.limit)
    pitches = matcher.get_pitches(limit=args.limit)
    print(f"✅ {len(created)} nouveau(x) pitch(es) d'approche généré(s). Total en base : {len(pitches)}")
    print("\n--- EXEMPLES DE PITCHES GÉNÉRÉS ---\n")
    for p in pitches[:args.display]:
        print(f"🏢 Entreprise : {p['company_name']} ({p.get('funding_amount')})")
        print(f"👤 Cible      : {p['contact_name']} ({p.get('contact_role')})")
        print(f"📧 Email      : {p.get('contact_email') or 'À enrichir via contacts / LinkedIn'}")
        print(f"📌 Sujet      : {p['pitch_subject']}")
        print(f"📝 Extrait    :\n{p['pitch_body'][:260]}...\n")
        print("-" * 55)


def cmd_scout_sources(args):
    """Cartographie complète des sources de missions (Automatisées vs Marché/GAP + Audit Qualité + Recherche Live)."""
    import asyncio
    print("\n" + "=" * 80)
    print("🔭 FREELANCEFLOW — CARTOGRAPHIE EXHAUSTIVE & AUDIT QUALITÉ DES SOURCES")
    print("=" * 80)
    scout = SourceScout(db_path=Path(args.output_dir) / "freelanceflow.db")
    scout.sync_automated_sources()

    # 1. Recherche live si demandée
    if getattr(args, "search", False):
        print("\n🌐 [LIVE WEB SCRAPER] Lancement du moteur de découverte sur les moteurs de recherche...")
        new_disc = asyncio.run(scout.discover_from_web_search(queries=getattr(args, "search_queries", None)))
        if new_disc:
            print(f"🎉 {len(new_disc)} NOUVELLE(S) PLATEFORME(S) DÉCOUVERTES EN DIRECT SUR LE WEB :")
            for nd in new_disc:
                print(f"   ✨ [{nd['name']}] -> {nd['domain']} ({nd['url']}) | Faisabilité: {nd['feasibility']}")
        else:
            print("   ℹ️ Toutes les plateformes trouvées sur le web sont déjà répertoriées.")

    overview = scout.get_sources_overview()

    # 2. Périmètre et synthèse
    print("\n📊 PÉRIMÈTRE DU REGISTRE DE MARCHÉ :")
    print(f"  • 📜 Catalogue Certifié de Référence : {overview['certified_catalog_count']} plateformes qualifiées")
    if overview['live_web_discoveries_count'] > 0:
        print(f"  • 🌐 Découvertes Web Live            : {overview['live_web_discoveries_count']} plateformes détectées en direct")
    print(f"  • 📊 Total Registre Actuel           : {overview['total_sources']} plateformes")
    print(f"  • 🚀 Couverture de Production        : {overview['automated_count']}/{overview['total_sources']} sources connectées ({overview['coverage_percentage']}%)")
    print(f"  • 🎯 Répartition par Priorité        : {overview['p1_count']} P1 (Haute) | {overview['p2_count']} P2 (Moyenne) | {overview['p3_count']} P3 (Complémentaire)")
    print(f"  • 📦 Total données en base SQLite    : {overview['total_items_scraped']:,} opportunités / leads\n".replace(",", " "))

    # 3. Audit Qualité des Données (si --quality ou par défaut)
    if getattr(args, "quality", False) or True:
        q_report = scout.get_data_quality_report()
        kpis = q_report["global_kpis"]

        print("─" * 80)
        print("🩺 AUDIT QUALITÉ DES DONNÉES EN PRODUCTION (DATA HEALTH)")
        print("─" * 80)
        print(f"📈 KPI Globaux : {kpis['total_missions']} missions analysées | {kpis['global_freelance_pct']}% confirmées Freelance | {kpis['global_tjm_pct']}% TJM chiffré | {kpis['global_freshness_pct']}% actives (<30j)")
        print(f"{'Source':<16} | {'Total':>5} | {'% Freelance':>11} | {'% TJM':>7} | {'<30 jours':>9} | {'Fusions':>7} | {'Dernière collecte':<16} | {'Santé':<12}")
        print("-" * 95)
        for m in q_report["missions"]:
            last_dt_clean = m['last_scraped_at'][:16].replace("T", " ") if m['last_scraped_at'] != "Non renseigné" else "-"
            print(f"{m['source']:<16} | {m['total_count']:>5} | {m['freelance_ratio']:>10}% | {m['tjm_ratio']:>6}% | {m['recent_count']:>9} | {m['deduplicated_updates']:>7} | {last_dt_clean:<16} | {m['health_status']}")

        # Contacts & Fundings health
        c = q_report["contacts"]
        f = q_report["fundings"]
        if c:
            print(f"\n👤 Décideurs/Contacts : {c['total_contacts']} profils ({c['email_ratio']}% emails valides, {c['with_linkedin_count']} LinkedIn) | {c['health_status']}")
        if f:
            print(f"💼 Levées de fonds    : {f['total_fundings']} tours ({f['amount_ratio']}% montants chiffrés, {f['with_investors_count']} avec VCs) | {f['health_status']}")
        print()

    # 4. Sources Automatisées (Production)
    print("─" * 80)
    print(f"🟢 SOURCES EN PRODUCTION ({overview['automated_count']} CONNECTEURS ACTIFS)")
    print("─" * 80)
    for s in overview["automated"]:
        cnt = s.get("items_count") or 0
        cmd = s.get("script_command") or "main.py"
        itype = s.get("integration_type") or "Connecteur"
        prio = s.get("priority") or "P1"
        print(f"  ✅ [{prio}] {s['name']:<25} | {itype:<32} | {cnt:>4} items")
        print(f"     👉 Commande : {cmd}")
        print(f"     🌐 {s['url']}")

    # 5. Le GAP / Opportunités du Marché (Sans troncature !)
    print("\n" + "─" * 80)
    print(f"🟡 LE GAP DU MARCHÉ ({overview['candidate_count']} OPPORTUNITÉS À CONQUÉRIR)")
    print("─" * 80)
    for p_group in ["P1", "P2", "P3"]:
        subset = [c for c in overview["candidates"] if c.get("priority") == p_group]
        if subset:
            print(f"\n📌 PRIORITÉ {p_group} ({len(subset)} plateformes) :")
            for s in subset:
                feas = s.get("feasibility") or "À évaluer"
                cat = s.get("category") or "Tech"
                print(f"  • {s['name']:<25} | {cat:<34} | {feas}")
                print(f"    🌐 {s['url']}")
                if s.get("notes"):
                    print(f"    💡 {s['notes']}")

    print("\n" + "=" * 80)
    print(f"🚀 Cartographie & Audit synchronisés dans {scout.db_path} (table 'discovered_sources')")
    print("=" * 80 + "\n")


def cmd_master_pipeline(args):
    """
    Lance le MASTER PIPELINE FreelanceFlow (Toutes les sources & Automatisations) :
    1. Missions France (Free-Work, Cherry Pick, Collective, WeLoveDevs, Freelance.com)
    2. Missions Internationales ($ USD) (RemoteOK, WeWorkRemotely)
    3. Levées de fonds tech récentes (Maddyness, FrenchWeb)
    4. Posts & Décideurs LinkedIn
    5. Enrichissement des entreprises (API Gouv, Dirigeants)
    6. Corrélation Levées ➔ Pitches Fondateurs B2B
    7. Détection et évaluation des nouvelles sources
    8. Bilan consolidé et notification WhatsApp (si activée).
    """
    import datetime, time
    start_time = time.time()
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    print("\n" + "=" * 70)
    print("🚀 FREELANCEFLOW — MASTER PIPELINE (ALL SOURCES & AUTOMATION)")
    print("=" * 70)
    print(f"📅 Démarrage du pipeline : {now_str}")
    print(f"💾 Base de données unique : {Path(args.output_dir) / 'freelanceflow.db'}")
    print("=" * 70)

    # 1. Missions France Multi-Plateformes
    print("\n📍 ETAPE 1/6 : Collecte des Missions France (Multi-Plateformes)...")
    try:
        class ArgsMock:
            queries = args.queries if args.queries else ["SRE", "DevOps"]
            location = args.location
            min_tjm = args.min_tjm
            max_pages = args.max_pages
            strict_tjm = False
            headed = args.headed
            timeout = args.timeout
            output_dir = args.output_dir
            sources = ["freework", "cherrypick", "collective", "welovedevs", "freelancecom"]
            interval = 0
        cmd_missions_all(ArgsMock())
    except Exception as e:
        print(f"   ⚠️ Erreur Missions France: {e}")

    # 2. Missions Internationales ($ USD)
    print("\n📍 ETAPE 2/6 : Collecte des Missions Internationales (RemoteOK + WWR)...")
    try:
        intl_scraper = InternationalScraper(
            output_dir=args.output_dir,
            queries=["devops", "sre", "cloud"],
            min_tjm=args.min_tjm,
        )
        res_intl = asyncio.run(intl_scraper.scrape_all())
        print(f"   ✅ {res_intl['total_scraped']} missions internationales analysées.")
    except Exception as e:
        print(f"   ⚠️ Erreur Missions Internationales: {e}")

    # 3. Levées de Fonds Tech
    print("\n📍 ETAPE 3/6 : Scraping des Levées de Fonds Tech (Maddyness & FrenchWeb)...")
    try:
        fund_scraper = FundingScraper(data_dir=args.output_dir, headless=not args.headed)
        deals = fund_scraper.scrape_fundings(max_pages=1)
        fund_scraper.save_and_export()
        print(f"   ✅ {len(deals)} levées de fonds traitées.")
    except Exception as e:
        print(f"   ⚠️ Erreur Levées de fonds: {e}")

    # 4. Posts LinkedIn & Décideurs
    print("\n📍 ETAPE 4/6 : Scraping des Posts LinkedIn & Décideurs...")
    try:
        li_scraper = LinkedInPostsScraper(
            keywords=args.linkedin_keywords,
            max_posts=args.linkedin_posts,
            headless=not args.headed,
            output_dir=args.output_dir,
        )
        li_posts = asyncio.run(li_scraper.scrape_posts(max_posts=args.linkedin_posts, auto_save=True))
        print(f"   ✅ {len(li_posts)} posts LinkedIn collectés.")
    except Exception as e:
        print(f"   ℹ️ Posts LinkedIn ignorés ou non connectés: {e}")

    # 5. Corrélation B2B : Levées ➔ Pitches Fondateurs
    print("\n📍 ETAPE 5/6 : Corrélation B2B & Génération des Pitches Fondateurs...")
    try:
        matcher = FundingMatcher(db_path=Path(args.output_dir) / "freelanceflow.db")
        new_pitches = matcher.generate_all_pitches(limit=25)
        print(f"   ✅ {len(new_pitches)} propositions d'approche commerciale créées.")
    except Exception as e:
        print(f"   ⚠️ Erreur Corrélation B2B: {e}")

    # 6. Source Discovery Scout & Live Web Search
    print("\n📍 ETAPE 6/6 : Découverte et veille web continue de nouvelles sources...")
    new_web_sources = []
    try:
        scout = SourceScout(db_path=Path(args.output_dir) / "freelanceflow.db")
        scout.sync_automated_sources()
        # Découverte active sur les moteurs de recherche en direct
        new_web_sources = asyncio.run(scout.discover_from_web_search(headless=True))
        if new_web_sources:
            print(f"   🎉 {len(new_web_sources)} NOUVELLE(S) PLATEFORME(S) DÉTECTÉE(S) SUR LE WEB :")
            for ns in new_web_sources:
                print(f"      ✨ {ns['name']} ({ns['url']}) | Faisabilité: {ns['feasibility']}")
        else:
            print("   ✅ Veille effectuée : Aucune nouvelle plateforme inconnue (registre à jour).")
    except Exception as e:
        print(f"   ⚠️ Erreur Source Scout: {e}")

    duration = time.time() - start_time
    print("\n" + "=" * 70)
    print(f"🏁 MASTER PIPELINE TERMINÉ AVEC SUCCÈS en {duration:.1f} secondes !")
    print(f"📁 Toutes les données sont consolidées dans : {Path(args.output_dir) / 'freelanceflow.db'}")
    print("=" * 70 + "\n")

    if args.notify:
        extra_note = f"\n🔭 {len(new_web_sources)} nouvelle(s) source(s) détectée(s) sur le web !" if new_web_sources else ""
        send_whatsapp(f"🚀 *[FreelanceFlow Master Pipeline]*\nExécution terminée avec succès en {duration:.1f}s !\nMissions, levées, décideurs et pitches fondateurs mis à jour dans freelanceflow.db.{extra_note}")



def cmd_agent(args):
    """Lance un agent IA Browser-Use avec un ou plusieurs prompts."""
    # Résolution des prompts
    tasks = []
    if args.task:
        tasks.append({"content": args.task, "label": "Argument direct (--task)"})
    elif args.prompts:
        for p in args.prompts:
            path = Path(p)
            if not path.exists():
                path = PROMPTS_DIR / p
            if not path.suffix and not path.exists():
                path = path.with_suffix(".txt")
            if not path.exists():
                path = PROMPTS_DIR / f"{p}.txt"

            if not path.exists():
                print(f"[!] Fichier prompt introuvable : {p}")
                continue

            with open(path, "r", encoding="utf-8") as f:
                content = f.read().strip()
            tasks.append({"content": content, "label": path.name})

    if not tasks:
        print("[!] Aucun prompt spécifié. Utilisez un fichier dans prompts/ ou l'option -t '...'")
        sys.exit(1)

    agent = LLMBrowserAgent(headless=args.headless)
    for t in tasks:
        asyncio.run(agent.run_task(task_prompt=t["content"], job_label=t["label"]))


def cmd_login_linkedin(args):
    """Ouvre une fenêtre Chromium Playwright avec profil persistant (profiles/linkedin)
    pour une connexion manuelle unique. Détecte automatiquement la connexion."""
    asyncio.run(interactive_linkedin_login())


def cmd_login_tls(args):
    """Connexion TLScontact interactive et sauvegarde du storage_state local."""
    asyncio.run(interactive_tls_login(timeout_seconds=args.timeout))


def cmd_test_notify(args):
    """Envoie un message de test sur WhatsApp."""
    print("📲 Envoi d'un message test via CallMeBot...")
    success = send_whatsapp("🤖 [Test Agent] Connexion WhatsApp établie avec succès depuis le projet !")
    if success:
        print("🎉 Notification WhatsApp reçue avec succès !")
    else:
        print("❌ Échec de la notification. Vérifiez WHATSAPP_PHONE et WHATSAPP_API_KEY dans .env.")


def cmd_list_prompts(args):
    """Liste les prompts disponibles dans prompts/."""
    print(f"\n📂 Prompts disponibles dans {PROMPTS_DIR} :")
    for f in sorted(PROMPTS_DIR.glob("*.txt")):
        print(f"  • {f.name}")
    print("")


def main():
    parser = argparse.ArgumentParser(
        description="Suite d'Agents d'Automatisation Navigateur (Playwright & Browser-Use LLM)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    subparsers = parser.add_subparsers(dest="command", help="Commande à exécuter")

    # 1. Commande TLS
    p_tls = subparsers.add_parser("tls", help="Lancer l'agent Playwright TLScontact Tunis (0$ LLM)")
    p_tls.add_argument("-i", "--interval", type=int, default=0, help="Intervalle en minutes (0 = exécution unique)")
    p_tls.add_argument("-s", "--heartbeat", type=int, default=24, help="Fréquence du rapport WhatsApp (défaut: 24 passages)")
    p_tls.add_argument("--headless", action="store_true", help="Exécuter en arrière-plan sans affichage")
    p_tls.add_argument("--timeout", type=int, default=60, help="Timeout par page en secondes")
    p_tls.add_argument("--months", type=int, default=12, help="Nombre maximum de vues du calendrier (arrêt automatique en fin de plage, défaut: 12)")
    p_tls.set_defaults(func=cmd_tls)

    # 2. Commande Free-Work Scraper
    p_fw = subparsers.add_parser(
        "freework",
        help="Scraper toutes les missions freelance Free-Work (0$ LLM) avec export SQLite/JSON/CSV",
    )
    p_fw.add_argument(
        "-q",
        "--queries",
        nargs="+",
        default=["SRE", "DevOps"],
        help="Mots-clés à rechercher (défaut: SRE DevOps)",
    )
    p_fw.add_argument(
        "-l",
        "--location",
        type=str,
        default="ile-de-france",
        help="Localisation (ile-de-france, paris, lyon, france, all... défaut: ile-de-france)",
    )
    p_fw.add_argument(
        "--min-tjm",
        type=int,
        default=550,
        help="TJM minimum en €/jour (défaut: 550)",
    )
    p_fw.add_argument(
        "--strict-tjm",
        action="store_true",
        help="Exclure les annonces dont le TJM n'est pas explicitement affiché ou < min-tjm",
    )
    p_fw.add_argument(
        "--remote",
        type=str,
        default="",
        help="Filtre télétravail optionnel (full, partial, none)",
    )
    p_fw.add_argument(
        "--sort",
        type=str,
        default="date",
        choices=["date", "relevance"],
        help="Tri des résultats (date ou relevance, défaut: date)",
    )
    p_fw.add_argument(
        "-p",
        "--max-pages",
        type=int,
        default=10,
        help="Nombre max de pages par mot-clé (0 = toutes les pages, défaut: 10)",
    )
    p_fw.add_argument(
        "-o",
        "--output-dir",
        type=str,
        default=str(DATA_DIR),
        help="Dossier de sortie pour freework_missions.{db,json,csv}",
    )
    p_fw.add_argument(
        "-i",
        "--interval",
        type=int,
        default=0,
        help="Intervalle de surveillance en minutes (0 = exécution unique)",
    )
    p_fw.add_argument(
        "--notify",
        action="store_true",
        help="Envoyer une alerte WhatsApp si de nouvelles missions sont détectées",
    )
    p_fw.add_argument(
        "--headless",
        action="store_true",
        default=True,
        help="Exécuter en arrière-plan sans affichage (actif par défaut)",
    )
    p_fw.add_argument(
        "--headed",
        action="store_true",
        help="Afficher la fenêtre du navigateur",
    )
    p_fw.add_argument("--timeout", type=int, default=30, help="Timeout par page en secondes")
    p_fw.set_defaults(func=cmd_freework)

    # 2b. Autres scrappeurs unitaires (cherrypick, collective, welovedevs, lehibou)
    for src_cmd, (src_label, _) in SCRAPER_REGISTRY.items():
        if src_cmd == "freework":
            continue
        p_src = subparsers.add_parser(
            src_cmd,
            help=f"Scraper toutes les missions {src_label} (0$ LLM) avec export SQLite/JSON/CSV",
        )
        p_src.add_argument("-q", "--queries", nargs="+", default=["SRE", "DevOps"], help="Mots-clés (défaut: SRE DevOps)")
        p_src.add_argument("-l", "--location", type=str, default="ile-de-france", help="Localisation (défaut: ile-de-france)")
        p_src.add_argument("--min-tjm", type=int, default=550, help="TJM minimum en €/jour (défaut: 550)")
        p_src.add_argument("--strict-tjm", action="store_true", help="Exclure les annonces sans TJM >= min-tjm")
        p_src.add_argument("-p", "--max-pages", type=int, default=5, help="Nombre max de pages par mot-clé (0 = toutes)")
        p_src.add_argument("-o", "--output-dir", type=str, default=str(DATA_DIR), help="Dossier de sortie")
        p_src.add_argument("-i", "--interval", type=int, default=0, help="Intervalle en minutes (0 = unique)")
        p_src.add_argument("--notify", action="store_true", help="Alerte WhatsApp sur nouvelles missions")
        p_src.add_argument("--headless", action="store_true", default=True, help="Arrière-plan (actif par défaut)")
        p_src.add_argument("--headed", action="store_true", help="Afficher la fenêtre du navigateur")
        p_src.add_argument("--timeout", type=int, default=30, help="Timeout par page en secondes")
        p_src.set_defaults(func=cmd_generic_scraper)

    # 2c. Commande Multi-Sources (missions-all)
    p_all = subparsers.add_parser(
        "missions-all",
        help="Lancer tous les scrappeurs de missions (Free-Work, Cherry Pick, Collective, WeLoveDevs, LeHibou, Freelance.com)",
    )
    p_all.add_argument("-s", "--sources", nargs="+", default=list(SCRAPER_REGISTRY.keys()), help="Sources à scraper")
    p_all.add_argument("-q", "--queries", nargs="+", default=["SRE", "DevOps"], help="Mots-clés (défaut: SRE DevOps)")
    p_all.add_argument("-l", "--location", type=str, default="ile-de-france", help="Localisation (défaut: ile-de-france)")
    p_all.add_argument("--min-tjm", type=int, default=550, help="TJM minimum en €/jour (défaut: 550)")
    p_all.add_argument("--strict-tjm", action="store_true", help="Exclure les annonces sans TJM >= min-tjm")
    p_all.add_argument("-p", "--max-pages", type=int, default=5, help="Nombre max de pages par mot-clé (0 = toutes)")
    p_all.add_argument("-o", "--output-dir", type=str, default=str(DATA_DIR), help="Dossier de sortie")
    p_all.add_argument("-i", "--interval", type=int, default=0, help="Intervalle en minutes (0 = unique)")
    p_all.add_argument("--headless", action="store_true", default=True, help="Arrière-plan (actif par défaut)")
    p_all.add_argument("--headed", action="store_true", help="Afficher la fenêtre du navigateur")
    p_all.add_argument("--timeout", type=int, default=30, help="Timeout par page en secondes")
    p_all.set_defaults(func=cmd_missions_all)

    # 2d. Enrichissement Entreprises & Décideurs / CEOs
    p_enrich = subparsers.add_parser(
        "enrich-companies",
        help="Enrichir les entreprises (API Gouv SIREN/CA + Dirigeants/CEOs + scraping web emails/tél)",
    )
    p_enrich.add_argument("-c", "--company", type=str, default=None, help="Nom d'une entreprise spécifique à enrichir")
    p_enrich.add_argument("-d", "--domain", type=str, default=None, help="Nom de domaine optionnel")
    p_enrich.add_argument("-m", "--from-missions", type=str, default=None, help="Chemin vers une DB de missions (ex: data/all_missions.db)")
    p_enrich.add_argument("--limit", type=int, default=None, help="Nombre max d'entreprises à traiter")
    p_enrich.add_argument("-o", "--output-dir", type=str, default=str(DATA_DIR), help="Dossier de sortie")
    p_enrich.set_defaults(func=cmd_enrich_companies)

    # 2e. Scrappeur Posts LinkedIn & Décideurs
    p_li_posts = subparsers.add_parser(
        "linkedin-posts",
        help="Scraper les posts LinkedIn récents et coordonnées de décideurs (0$ LLM)",
    )
    p_li_posts.add_argument(
        "-k",
        "--keywords",
        type=str,
        default="freelance (DevOps OR SRE OR Cloud)",
        help="Mots-clés de recherche de posts",
    )
    p_li_posts.add_argument("-n", "--max-posts", type=int, default=20, help="Nombre max de posts à extraire")
    p_li_posts.add_argument("-o", "--output-dir", type=str, default=str(DATA_DIR), help="Dossier de sortie")
    p_li_posts.add_argument("-i", "--interval", type=int, default=0, help="Intervalle en minutes (0 = unique)")
    p_li_posts.add_argument("--headless", action="store_true", default=True, help="Arrière-plan (actif par défaut)")
    p_li_posts.add_argument("--headed", action="store_true", help="Afficher la fenêtre du navigateur")
    p_li_posts.set_defaults(func=cmd_linkedin_posts)

    # 2f. Scrappeur Levées de Fonds Tech
    p_fund = subparsers.add_parser(
        "fundings",
        help="Scraper les levées de fonds tech françaises (Maddyness, etc.) avec fondateurs/CEOs (0$ LLM)",
    )
    p_fund.add_argument("-p", "--max-pages", type=int, default=3, help="Nombre de pages à scraper")
    p_fund.add_argument("--playwright", action="store_true", help="Utiliser Playwright au lieu du client HTTP rapide")
    p_fund.add_argument("-o", "--output-dir", type=str, default=str(DATA_DIR), help="Dossier de sortie")
    p_fund.add_argument("-i", "--interval", type=int, default=0, help="Intervalle en minutes (0 = unique)")
    p_fund.add_argument("--notify", action="store_true", help="Envoyer une alerte WhatsApp en cas de nouvelle levée")
    p_fund.add_argument("--headed", action="store_true", help="Afficher le navigateur si Playwright est activé")
    p_fund.set_defaults(func=cmd_fundings)

    # 2g. Missions Internationales ($ USD) (RemoteOK + WWR)
    p_intl = subparsers.add_parser(
        "missions-intl",
        help="Scraper les missions internationales Full Remote (RemoteOK & WeWorkRemotely en $ USD)",
    )
    p_intl.add_argument("-q", "--queries", nargs="+", default=["devops", "sre", "cloud"], help="Mots-clés recherchés")
    p_intl.add_argument("--min-tjm", type=int, default=400, help="TJM minimum équivalent en $ USD (défaut: 400)")
    p_intl.add_argument("-o", "--output-dir", type=str, default=str(DATA_DIR), help="Dossier de sortie")
    p_intl.set_defaults(func=cmd_international_missions)

    # 2h. Corrélation B2B : Levées ➔ Pitches Fondateurs
    p_match = subparsers.add_parser(
        "match-fundings",
        help="Intelligence B2B : Corréler les levées de fonds avec les fondateurs/CTOs et générer les emails d'outreach",
    )
    p_match.add_argument("--limit", type=int, default=30, help="Nombre maximum de levées à corréler")
    p_match.add_argument("--display", type=int, default=3, help="Nombre d'exemples de pitches à afficher en console")
    p_match.add_argument("-o", "--output-dir", type=str, default=str(DATA_DIR), help="Dossier de la base SQLite")
    p_match.set_defaults(func=cmd_match_fundings)

    # 2i. Source Discovery Scout : Détecteur de nouvelles plateformes web
    p_scout = subparsers.add_parser(
        "scout-sources",
        help="Découvrir, sonder et cartographier les sources de missions (Base 89+ & Web Scraper)",
    )
    p_scout.add_argument("--search", "--google", action="store_true", help="Lancer le scraper de recherche web live pour découvrir de nouvelles plateformes")
    p_scout.add_argument("--quality", action="store_true", help="Afficher l'audit détaillé de qualité des données (taux freelance, TJM, fraîcheur)")
    p_scout.add_argument("--search-queries", nargs="+", default=None, help="Requêtes spécifiques pour le scraper de recherche web")
    p_scout.add_argument("-o", "--output-dir", type=str, default=str(DATA_DIR), help="Dossier de la base SQLite")
    p_scout.set_defaults(func=cmd_scout_sources)

    # 2j. MASTER PIPELINE : Tout exécuter en un seul clic
    p_master = subparsers.add_parser(
        "master",
        aliases=["pipeline"],
        help="🚀 MASTER PIPELINE : Lancer toutes les sources (France + International + Levées + LinkedIn + B2B Pitches)",
    )
    p_master.add_argument("-q", "--queries", nargs="+", default=["SRE", "DevOps"], help="Mots-clés de recherche")
    p_master.add_argument("-l", "--location", type=str, default="ile-de-france", help="Localisation")
    p_master.add_argument("--min-tjm", type=int, default=550, help="TJM minimum en €/jour (défaut: 550)")
    p_master.add_argument("-p", "--max-pages", type=int, default=1, help="Pages max par plateforme (défaut: 1 pour vitesse)")
    p_master.add_argument("--linkedin-keywords", type=str, default="freelance (DevOps OR SRE OR Cloud)", help="Mots-clés LinkedIn")
    p_master.add_argument("--linkedin-posts", type=int, default=10, help="Nombre de posts LinkedIn à extraire")
    p_master.add_argument("--timeout", type=int, default=30, help="Timeout par page en secondes")
    p_master.add_argument("--headed", action="store_true", help="Afficher les navigateurs")
    p_master.add_argument("--notify", action="store_true", help="Alerte WhatsApp consolidée en fin de pipeline")
    p_master.add_argument("-o", "--output-dir", type=str, default=str(DATA_DIR), help="Dossier de sortie")
    p_master.set_defaults(func=cmd_master_pipeline)

    # 2. Commande Agent LLM
    p_agent = subparsers.add_parser("agent", help="Lancer un agent IA Browser-Use avec un fichier prompt")
    p_agent.add_argument("prompts", nargs="*", help="Nom(s) de fichier(s) de prompt (ex: tls.txt, freework_sre.txt)")
    p_agent.add_argument("-t", "--task", type=str, default=None, help="Texte direct du prompt")
    p_agent.add_argument("--headless", action="store_true", help="Mode arrière-plan")
    p_agent.set_defaults(func=cmd_agent)

    # 3. Test WhatsApp
    p_notify = subparsers.add_parser("test-notify", help="Tester la notification WhatsApp CallMeBot")
    p_notify.set_defaults(func=cmd_test_notify)

    # 4. Liste des prompts
    p_li = subparsers.add_parser("login-linkedin", help="Connexion manuelle unique à LinkedIn (stocke la session dans profiles/linkedin)")
    p_li.set_defaults(func=cmd_login_linkedin)

    p_tls_login = subparsers.add_parser(
        "login-tls",
        help="Connexion TLScontact manuelle et sauvegarde dans profiles/tls_storage_state.json",
    )
    p_tls_login.add_argument("--timeout", type=int, default=900, help="Délai de connexion manuelle en secondes")
    p_tls_login.set_defaults(func=cmd_login_tls)

    p_list = subparsers.add_parser("list-prompts", help="Lister tous les prompts disponibles")
    p_list.set_defaults(func=cmd_list_prompts)

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    args.func(args)


if __name__ == "__main__":
    main()
