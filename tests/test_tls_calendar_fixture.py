"""Test d'intégration de la détection de créneaux TLScontact.

On ne peut pas attendre un vrai rendez-vous pour valider la surveillance.
Ce test charge donc dans un Chromium réel une page qui reproduit la capture
TLScontact (sélecteur de mois + colonnes de jours + boutons d'heures actifs et
grisés) et vérifie que la chaîne réelle ``get_calendar_snapshot`` →
``_confirmed_calendar_slots`` détecte exactement les créneaux disponibles.
"""

import unittest

from playwright.async_api import async_playwright

from agents.playwright.tls_watcher import (
    TLSContactWatcher,
    _calendar_has_day_grid,
    _calendar_text_patterns,
    _confirmed_calendar_slots,
    _contains_no_slot_message,
    _generic_calendar_candidates,
)

FIXTURE_HTML = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><title>RDV TLScontact</title>
<style>
  .calendar-container { display: flex; gap: 8px; width: 760px; }
  .calendar-day-column { width: 240px; padding: 8px; }
  .calendar-day-column button, .calendar-day-column div[role="button"] {
    display: block; width: 100%; margin: 4px 0; padding: 6px; text-align: center;
  }
</style>
</head>
<body>
  <header><h1>Réservez votre rendez-vous</h1></header>

  <div class="MonthSelector_month-selector">
    <p data-testid="btn-prev-month-available"
       class="MonthSelector_month-selector_button MonthSelector_--active">septembre 2026</p>
    <p data-testid="btn-current-month-available"
       class="MonthSelector_month-selector_button MonthSelector_--selected">octobre 2026</p>
    <button data-testid="btn-next-month-available"
            class="MonthSelector_month-selector_button MonthSelector_--active">novembre 2026</button>
  </div>

  <div class="calendar-container">
    <div class="calendar-day-column">
      <h4>mer. 28 septembre 2026</h4>
      <button disabled>08:00</button>
      <button>08:15</button>
      <button class="time-slot">09:00</button>
      <button aria-disabled="true">09:15</button>
      <button class="slot-unavailable">09:30</button>
      <button style="pointer-events: none">10:00</button>
      <div tabindex="0">10:15</div>
      <button data-state="unavailable">10:30</button>
      <button style="cursor: not-allowed">10:45</button>
      <button>11:00</button>
      <div role="button">11:30</div>
      <button class="slot">13:00</button>
    </div>
    <div class="calendar-day-column">
      <h4>jeu. 29 septembre 2026</h4>
      <button disabled>08:00</button>
      <button>09:45</button>
    </div>
    <div class="calendar-day-column">
      <h4>Calendrier</h4>
      <button>jeu. 1 octobre 2026</button>
    </div>
  </div>
</body></html>
"""


class CalendarSlotDetectionFixtureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        try:
            self.browser = await self.playwright.chromium.launch(headless=True)
        except Exception as error:  # pragma: no cover - environnement sans Chromium
            await self.playwright.stop()
            self.skipTest(f"Chromium indisponible pour ce test d'intégration : {error}")
        self.page = await self.browser.new_page()
        await self.page.set_content(FIXTURE_HTML)

    async def asyncTearDown(self):
        await self.browser.close()
        await self.playwright.stop()

    async def test_enabled_time_buttons_are_detected_and_greyed_ones_ignored(self):
        watcher = TLSContactWatcher()

        snapshot = await watcher.get_calendar_snapshot(self.page)
        self.assertEqual(snapshot["scope"], "div")
        controls = snapshot["controls"]
        self.assertGreaterEqual(len(controls), 10)

        # La page de test ne contient PAS le message d'absence : c'est le
        # signal « créneau probable » utilisé quand aucun bouton n'est reconnu.
        self.assertFalse(
            _contains_no_slot_message(snapshot["text"], snapshot["page_text"])
        )
        self.assertTrue(_calendar_has_day_grid(snapshot["text"]))

        confirmed = _confirmed_calendar_slots(controls)

        # Boutons réellement cliquables → détectés, avec le jour en contexte.
        self.assertIn("mer. 28 septembre 2026 · 08:15", confirmed)
        self.assertIn("mer. 28 septembre 2026 · 09:00", confirmed)
        self.assertIn("mer. 28 septembre 2026 · 11:00", confirmed)
        self.assertIn("mer. 28 septembre 2026 · 11:30", confirmed)
        self.assertIn("mer. 28 septembre 2026 · 13:00", confirmed)
        self.assertIn("jeu. 29 septembre 2026 · 09:45", confirmed)
        # Variante « jour entier » : un bouton daté est aussi un créneau.
        self.assertIn("jeu. 1 octobre 2026", confirmed)

        # Créneaux grisés / non cliquables → ignorés, quel que soit le marquage.
        for blocked in ("08:00", "09:15", "09:30", "10:00", "10:30", "10:45"):
            self.assertFalse(
                any(blocked in slot for slot in confirmed),
                f"{blocked} ne doit pas être confirmé : {confirmed}",
            )

        # Texte d'heure purement statique (div focusable) → jamais confirmé.
        self.assertFalse(any("10:15" in slot for slot in confirmed))

        # Les créneaux confirmés sont bien exclus des simples candidats.
        self.assertGreaterEqual(len(_generic_calendar_candidates(controls)), 1)

    async def test_month_selector_is_read_from_the_real_widget_shape(self):
        watcher = TLSContactWatcher()
        self.assertEqual(
            await watcher.get_calendar_selected_month(self.page), "octobre 2026"
        )
        self.assertEqual(
            await watcher.get_calendar_month_labels(self.page),
            ["septembre 2026", "octobre 2026", "novembre 2026"],
        )

    async def test_price_is_not_mistaken_for_a_date(self):
        dates, times = _calendar_text_patterns(
            "Sélectionnez un créneau — Frais TLScontact 94.00 TND"
        )
        self.assertEqual(dates, [])
        self.assertEqual(times, [])

        dates, times = _calendar_text_patterns("28/09/2026 à 09:00")
        self.assertEqual(dates, ["28/09/2026"])
        self.assertEqual(times, ["09:00"])


if __name__ == "__main__":
    unittest.main()
