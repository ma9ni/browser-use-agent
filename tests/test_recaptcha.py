import unittest
import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agents.playwright.tls_watcher import (
    TLSContactWatcher,
    TLSWatcherError,
    _calendar_text_patterns,
    _confirmed_calendar_slots,
    _contains_no_slot_message,
    _generic_calendar_candidates,
    _record_calendar_hash,
    save_tls_browser_state,
    tls_short_session_needs_refresh,
    tls_storage_state_is_valid,
)
from core.recaptcha import _english_challenge_label


class RecaptchaLabelTests(unittest.TestCase):
    def test_french_label_with_accents(self):
        self.assertEqual(
            _english_challenge_label("Sélectionnez toutes les images contenant des feux de circulation"),
            "traffic light",
        )

    def test_english_label_is_preserved(self):
        self.assertEqual(_english_challenge_label("traffic lights"), "traffic lights")

    def test_motorcycle_label_from_tlscontact(self):
        self.assertEqual(_english_challenge_label("motos"), "motorcycle")


class CloudflareDetectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_block_page_is_classified(self):
        page = SimpleNamespace(
            title=AsyncMock(return_value="Sorry, you have been blocked"),
            locator=Mock(return_value=SimpleNamespace(inner_text=AsyncMock(return_value="You are unable to access this site"))),
        )
        self.assertIsNotNone(await TLSContactWatcher().detect_anti_bot_block(page))

    async def test_transient_verification_can_clear(self):
        watcher = TLSContactWatcher()
        watcher.detect_anti_bot_block = AsyncMock(side_effect=["Vérification en cours", None])
        page = SimpleNamespace(url="https://example.test", wait_for_timeout=AsyncMock())
        await watcher.wait_for_cloudflare(page, timeout_sec=5)
        page.wait_for_timeout.assert_awaited_once()

    async def test_explicit_refusal_is_not_retried(self):
        watcher = TLSContactWatcher()
        watcher.detect_anti_bot_block = AsyncMock(return_value="Accès refusé par Cloudflare")
        page = SimpleNamespace(url="https://example.test", wait_for_timeout=AsyncMock())
        with self.assertRaises(TLSWatcherError):
            await watcher.wait_for_cloudflare(page)
        page.wait_for_timeout.assert_not_awaited()

    async def test_persistent_challenge_is_not_reloaded(self):
        watcher = TLSContactWatcher()
        watcher.detect_anti_bot_block = AsyncMock(return_value="Verify you are human")
        page = SimpleNamespace(
            url="https://example.test",
            wait_for_timeout=AsyncMock(),
            reload=AsyncMock(),
        )
        with self.assertRaises(TLSWatcherError):
            await watcher.wait_for_cloudflare(page, timeout_sec=0)
        page.reload.assert_not_awaited()


class TLSSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_tunis_tab_is_selected_before_dossier_detection(self):
        watcher = TLSContactWatcher()
        tunis_tab = SimpleNamespace(
            count=AsyncMock(return_value=1),
            inner_text=AsyncMock(return_value="Tunis"),
            click=AsyncMock(),
        )
        page = SimpleNamespace(
            locator=Mock(return_value=SimpleNamespace(first=tunis_tab)),
            wait_for_timeout=AsyncMock(),
            evaluate=AsyncMock(),
        )

        self.assertTrue(await watcher.select_tunis_tab(page))

        tunis_tab.click.assert_awaited_once()
        page.wait_for_timeout.assert_awaited_once_with(1500)
        page.evaluate.assert_not_awaited()

    async def test_missing_tunis_tab_keeps_legacy_single_center_flow(self):
        watcher = TLSContactWatcher()
        no_tab = SimpleNamespace(count=AsyncMock(return_value=0))
        page = SimpleNamespace(
            locator=Mock(return_value=SimpleNamespace(first=no_tab)),
            evaluate=AsyncMock(return_value=False),
            wait_for_timeout=AsyncMock(),
        )

        self.assertFalse(await watcher.select_tunis_tab(page))

        page.evaluate.assert_awaited_once()
        page.wait_for_timeout.assert_not_awaited()

    def test_short_tls_session_refreshes_before_expiry(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "tls.json"
            path.write_text(
                json.dumps({
                    "cookies": [{
                        "name": "tls_id",
                        "value": "short-lived",
                        "domain": ".tlscontact.com",
                        "expires": time.time() + 10 * 60,
                    }],
                }),
                encoding="utf-8",
            )
            self.assertTrue(tls_short_session_needs_refresh(path))

            state = json.loads(path.read_text(encoding="utf-8"))
            state["cookies"][0]["expires"] = time.time() + 30 * 60
            path.write_text(json.dumps(state), encoding="utf-8")
            self.assertFalse(tls_short_session_needs_refresh(path))

    async def test_authenticated_page_follows_new_tls_tab(self):
        current_page = SimpleNamespace(
            url="https://visas-fr.tlscontact.com/fr-fr",
            is_closed=Mock(return_value=False),
            set_default_timeout=Mock(),
            bring_to_front=AsyncMock(),
        )
        authenticated_page = SimpleNamespace(
            url="https://visas-fr.tlscontact.com/personal/fr/tnTUN2fr/travel-groups",
            is_closed=Mock(return_value=False),
            set_default_timeout=Mock(),
            bring_to_front=AsyncMock(),
        )
        context = SimpleNamespace(pages=[current_page, authenticated_page])

        selected_page, reached = await TLSContactWatcher().wait_for_authenticated_page(
            context,
            current_page,
            timeout_sec=1,
        )

        self.assertTrue(reached)
        self.assertIs(selected_page, authenticated_page)
        authenticated_page.bring_to_front.assert_awaited_once()

    def test_tls_storage_state_requires_a_live_tls_cookie(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "tls.json"
            path.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
            self.assertFalse(tls_storage_state_is_valid(path))

            path.write_text(
                json.dumps({
                    "cookies": [{
                        "name": "session",
                        "value": "valid",
                        "domain": ".tlscontact.com",
                        "expires": time.time() + 3600,
                    }],
                    "origins": [],
                }),
                encoding="utf-8",
            )
            self.assertTrue(tls_storage_state_is_valid(path))

    async def test_missing_session_stops_before_browser_start(self):
        with TemporaryDirectory() as tmp:
            watcher = TLSContactWatcher(session_state_path=Path(tmp) / "missing.json")
            with patch("agents.playwright.tls_watcher.TLS_EMAIL", ""), \
                 patch("agents.playwright.tls_watcher.TLS_PASSWORD", ""):
                result = await watcher.check_once()
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "TLS_SESSION_REQUIRED")

    async def test_login_requires_manual_validation_for_recaptcha(self):
        watcher = TLSContactWatcher()
        username = SimpleNamespace(fill=AsyncMock(), count=AsyncMock(return_value=1))
        password = SimpleNamespace(fill=AsyncMock(), count=AsyncMock(return_value=1))
        captcha = SimpleNamespace(count=AsyncMock(return_value=1))
        submit = SimpleNamespace(click=AsyncMock(), count=AsyncMock(return_value=1))
        page = SimpleNamespace(url="https://i2-auth.visas-fr.tlscontact.com/auth/login")
        page.locator = Mock(side_effect=[SimpleNamespace(first=x) for x in (username, password, captcha, submit)])
        with patch("agents.playwright.tls_watcher.TLS_EMAIL", "email"), \
             patch("agents.playwright.tls_watcher.TLS_PASSWORD", "password"), \
             patch("core.recaptcha.solve_recaptcha", new_callable=AsyncMock) as solve:
            with self.assertRaises(TLSWatcherError) as error:
                await watcher.authenticate_tls_page(SimpleNamespace(), page)
        self.assertEqual(error.exception.error_type, "TLS_HUMAN_CHALLENGE_REQUIRED")
        username.fill.assert_not_awaited()
        password.fill.assert_not_awaited()
        solve.assert_not_awaited()
        submit.click.assert_not_awaited()

    async def test_login_does_not_send_credentials_to_untrusted_host(self):
        watcher = TLSContactWatcher()
        page = SimpleNamespace(url="https://attacker.example/auth")
        with self.assertRaises(TLSWatcherError):
            await watcher.authenticate_tls_page(SimpleNamespace(), page)

    async def test_failed_login_is_not_treated_as_authenticated(self):
        watcher = TLSContactWatcher()
        field = SimpleNamespace(fill=AsyncMock(), count=AsyncMock(return_value=1), click=AsyncMock())
        no_captcha = SimpleNamespace(count=AsyncMock(return_value=0))
        page = SimpleNamespace(url="https://i2-auth.visas-fr.tlscontact.com/auth/login")
        page.locator = Mock(side_effect=[SimpleNamespace(first=x) for x in (field, field, no_captcha, field)])
        watcher.wait_for_authenticated_page = AsyncMock(return_value=(page, False))
        with patch("agents.playwright.tls_watcher.TLS_EMAIL", "email"), \
             patch("agents.playwright.tls_watcher.TLS_PASSWORD", "password"):
            with self.assertRaises(TLSWatcherError):
                await watcher.authenticate_tls_page(SimpleNamespace(), page)

    async def test_failed_captcha_never_submits_credentials(self):
        watcher = TLSContactWatcher()
        field = SimpleNamespace(fill=AsyncMock(), count=AsyncMock(return_value=1), click=AsyncMock())
        page = SimpleNamespace(url="https://i2-auth.visas-fr.tlscontact.com/auth/login")
        page.locator = Mock(return_value=SimpleNamespace(first=field))
        with patch("agents.playwright.tls_watcher.TLS_EMAIL", "email"), \
             patch("agents.playwright.tls_watcher.TLS_PASSWORD", "password"), \
             patch("core.recaptcha.solve_recaptcha", new_callable=AsyncMock, side_effect=RuntimeError("failure")):
            with self.assertRaises(TLSWatcherError) as error:
                await watcher.authenticate_tls_page(SimpleNamespace(), page)
        self.assertEqual(error.exception.error_type, "TLS_HUMAN_CHALLENGE_REQUIRED")
        field.click.assert_not_awaited()

    async def test_fresh_session_is_saved_after_successful_refresh(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing.json"
            watcher = TLSContactWatcher(session_state_path=path)
            page = SimpleNamespace(
                url="https://visas-fr.tlscontact.com/personal/fr/tnTUN2fr/travel-groups",
                set_default_timeout=Mock(), goto=AsyncMock(), screenshot=AsyncMock(),
                wait_for_timeout=AsyncMock(side_effect=TLSWatcherError("TEST_END", "fin")),
            )
            context = SimpleNamespace()
            manager = SimpleNamespace(start=AsyncMock(return_value=(context, page)), stop=AsyncMock())
            watcher.refresh_short_session = AsyncMock(return_value=page)
            watcher.save_session_state = AsyncMock()
            with patch("agents.playwright.tls_watcher.TLS_EMAIL", "email"), \
                 patch("agents.playwright.tls_watcher.TLS_PASSWORD", "password"), \
                 patch("agents.playwright.tls_watcher.BrowserManager", return_value=manager):
                result = await watcher.check_once()
            manager.start.assert_awaited_once_with(storage_state_path=None)
            watcher.refresh_short_session.assert_awaited_once_with(context, page)
            watcher.save_session_state.assert_awaited_once_with(context)
            self.assertEqual(result["error_type"], "TEST_END")
            manager.stop.assert_awaited_once()

    async def test_failed_refresh_does_not_replace_old_session(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "tls.json"
            original = json.dumps({"cookies": [{"name": "sso", "value": "valid", "domain": ".tlscontact.com", "expires": time.time() + 3600}]})
            path.write_text(original, encoding="utf-8")
            watcher = TLSContactWatcher(session_state_path=path)
            page = SimpleNamespace(url="https://i2-auth.visas-fr.tlscontact.com/auth", set_default_timeout=Mock(), screenshot=AsyncMock())
            manager = SimpleNamespace(start=AsyncMock(return_value=(SimpleNamespace(), page)), stop=AsyncMock())
            watcher.refresh_short_session = AsyncMock(side_effect=TLSWatcherError("TLS_AUTH_FAILED", "refusé"))
            watcher.auto_reconnect_with_recaptcha = AsyncMock()
            with patch("agents.playwright.tls_watcher.BrowserManager", return_value=manager):
                result = await watcher.check_once()
            self.assertEqual(result["error_type"], "TLS_AUTH_FAILED")
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            watcher.auto_reconnect_with_recaptcha.assert_not_awaited()

    async def test_session_snapshot_is_private_and_contains_storage(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "tls.json"
            page = SimpleNamespace(is_closed=Mock(return_value=False), evaluate=AsyncMock(side_effect=["https://visas-fr.tlscontact.com", [{"name": "x", "value": "y"}]]))
            context = SimpleNamespace(pages=[page], storage_state=AsyncMock(return_value={"cookies": [], "origins": []}))
            await save_tls_browser_state(context, path)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text())["_sessionStorage"]["https://visas-fr.tlscontact.com"][0]["value"], "y")


class TLSCalendarDetectionTests(unittest.TestCase):
    def test_known_french_and_english_no_slot_messages_are_recognized(self):
        self.assertTrue(_contains_no_slot_message(
            "Nous n'avons actuellement plus de créneaux de rendez-vous disponibles."
        ))
        self.assertTrue(_contains_no_slot_message(
            "Aucun créneau n’est disponible pour le moment. Veuillez consulter cette page régulièrement."
        ))
        self.assertTrue(_contains_no_slot_message("No appointment slots are available"))
        self.assertFalse(_contains_no_slot_message("Appointment slots are available"))

    def test_only_enabled_semantic_slot_controls_are_confirmed(self):
        controls = [
            {"text": "09:15", "class_name": "appointment-slot", "interactive": True, "visible": True, "disabled": False},
            {"text": "10:00", "class_name": "slot-available", "interactive": True, "visible": True, "disabled": True},
            {"text": "24", "class_name": "calendar-day", "interactive": True, "visible": True, "disabled": False},
        ]
        self.assertEqual(_confirmed_calendar_slots(controls), ["09:15"])

    def test_generic_calendar_controls_are_candidates_not_confirmed_slots(self):
        controls = [
            {"text": "24/12", "class_name": "calendar-day", "interactive": True, "visible": True, "disabled": False},
            {"text": "09:15", "tag_name": "button", "class_name": "button", "interactive": True, "visible": True, "disabled": False},
        ]
        self.assertEqual(_confirmed_calendar_slots([controls[0]]), [])
        self.assertEqual(len(_generic_calendar_candidates([controls[0]])), 1)
        self.assertEqual(_confirmed_calendar_slots([controls[1]]), ["09:15"])

    def test_calendar_text_extracts_dates_and_times_for_diagnostics(self):
        dates, times = _calendar_text_patterns("Rendez-vous le 24/12/2026 à 09:15")
        self.assertIn("24/12/2026", dates)
        self.assertIn("09:15", times)

    def test_static_time_text_is_not_a_confirmed_slot(self):
        control = {
            "text": "09:15",
            "tag_name": "span",
            "interactive": True,
            "visible": True,
            "disabled": False,
        }
        self.assertEqual(_confirmed_calendar_slots([control]), [])
        self.assertEqual(len(_generic_calendar_candidates([control])), 1)

    def test_calendar_hashes_are_saved_and_compared_per_month(self):
        with TemporaryDirectory() as tmp:
            first_hash, previous = _record_calendar_hash("calendar month one", 0, Path(tmp))
            self.assertIsNone(previous)
            self.assertEqual(_record_calendar_hash("calendar month two", 1, Path(tmp))[1], None)
            repeated_hash, previous = _record_calendar_hash("calendar month one", 0, Path(tmp))
            self.assertEqual(repeated_hash, first_hash)
            self.assertEqual(previous, first_hash)


class TLSMonitoringTests(unittest.TestCase):
    def test_challenge_is_retried_and_success_resumes_monitoring(self):
        watcher = TLSContactWatcher()
        watcher.check_once = AsyncMock(side_effect=[
            {"success": False, "error_type": "TLS_HUMAN_CHALLENGE_REQUIRED", "details": "captcha"},
            {"success": True},
        ])
        with patch("agents.playwright.tls_watcher.time.sleep", side_effect=[None, KeyboardInterrupt]), \
             patch("agents.playwright.tls_watcher.notify_critical_error") as notify:
            with self.assertRaises(SystemExit) as stopped:
                watcher.start_monitoring(interval_minutes=15)
        self.assertEqual(stopped.exception.code, 0)
        self.assertEqual(watcher.check_once.await_count, 2)
        notify.assert_not_called()

    def test_login_refusals_do_not_stop_monitoring(self):
        watcher = TLSContactWatcher()
        watcher.check_once = AsyncMock(side_effect=[
            *[{"success": False, "error_type": "TLS_AUTH_FAILED", "details": "refusé"} for _ in range(5)],
            {"success": True},
        ])
        with patch("agents.playwright.tls_watcher.notify_critical_error") as notify, \
             patch("agents.playwright.tls_watcher.time.sleep", side_effect=[None] * 5 + [KeyboardInterrupt]) as sleep:
            with self.assertRaises(SystemExit) as stopped:
                watcher.start_monitoring(interval_minutes=15)
        self.assertEqual(stopped.exception.code, 0)
        self.assertEqual(watcher.check_once.await_count, 6)
        self.assertEqual(sleep.call_count, 6)
        notify.assert_not_called()

    def test_missing_dossier_sends_one_notification(self):
        watcher = TLSContactWatcher()
        watcher.check_once = AsyncMock(side_effect=[
            {"success": False, "error_type": "DOSSIER_SUPPRIME", "details": "Dossier Latifa introuvable"},
            {"success": True},
        ])
        with patch("agents.playwright.tls_watcher.notify_critical_error") as notify, \
             patch("agents.playwright.tls_watcher.time.sleep", side_effect=[None, KeyboardInterrupt]):
            with self.assertRaises(SystemExit) as stopped:
                watcher.start_monitoring(interval_minutes=15)
        self.assertEqual(stopped.exception.code, 0)
        notify.assert_called_once()
        self.assertIn("DOSSIER", notify.call_args.kwargs["title"])

    def test_heartbeat_is_sent_at_end_of_window(self):
        watcher = TLSContactWatcher()
        watcher.check_once = AsyncMock(return_value={"success": True, "slots_found": False})
        with patch("agents.playwright.tls_watcher.send_heartbeat_report") as heartbeat, \
             patch("agents.playwright.tls_watcher.notify_critical_error") as notify, \
             patch("agents.playwright.tls_watcher.time.sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(SystemExit) as stopped:
                watcher.start_monitoring(interval_minutes=15, heartbeat_frequency=1)
        self.assertEqual(stopped.exception.code, 0)
        heartbeat.assert_called_once()
        notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
