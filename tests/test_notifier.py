"""Tests des notifications WhatsApp et des alertes TLS."""

import datetime
import io
import runpy
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests

from core import notifier


class TestSendWhatsApp(unittest.TestCase):
    def setUp(self):
        self.phone = "33123456789"
        self.key = "secret-api-key"
        self.credentials = patch.multiple(notifier, WHATSAPP_PHONE=self.phone, WHATSAPP_API_KEY=self.key)
        self.credentials.start()
        self.addCleanup(self.credentials.stop)

    def test_request_encodes_parameters_and_does_not_follow_redirects(self):
        message = "Créneau & rendez-vous ? + lien=https://example.test/?a=1&b=2"
        with patch.object(notifier.requests, "get", return_value=Mock(status_code=200)) as get:
            self.assertTrue(notifier.send_whatsapp(message))

        args, kwargs = get.call_args
        self.assertEqual(args[0], "https://api.callmebot.com/whatsapp.php")
        self.assertEqual(kwargs["timeout"], 15)
        self.assertFalse(kwargs["allow_redirects"])
        prepared = requests.Request("GET", args[0], params=kwargs["params"]).prepare()
        self.assertEqual(parse_qs(urlsplit(prepared.url).query), {
            "phone": [self.phone], "text": [message], "apikey": [self.key],
        })

    def test_missing_credentials_do_not_send(self):
        with patch.object(notifier, "WHATSAPP_API_KEY", ""), patch.object(notifier.requests, "get") as get:
            self.assertFalse(notifier.send_whatsapp("test"))
        get.assert_not_called()

    def test_403_reports_refusal_without_exposing_response(self):
        response = Mock(status_code=403, text=f"{self.phone} {self.key} confidential-message")
        output = io.StringIO()
        with patch.object(notifier.requests, "get", return_value=response) as get, redirect_stdout(output):
            self.assertFalse(notifier.send_whatsapp("confidential-message"))
        get.assert_called_once()
        self.assertIn("403", output.getvalue())
        self.assertIn("refus", output.getvalue().lower())
        for secret in (self.phone, self.key, "confidential-message"):
            self.assertNotIn(secret, output.getvalue())

    def test_other_http_errors_and_redirects_do_not_expose_response(self):
        for status in (302, 429, 500):
            with self.subTest(status=status):
                output = io.StringIO()
                response = Mock(status_code=status, text=self.key)
                with patch.object(notifier.requests, "get", return_value=response), redirect_stdout(output):
                    self.assertFalse(notifier.send_whatsapp("test"))
                self.assertIn(str(status), output.getvalue())
                self.assertNotIn(self.key, output.getvalue())

    def test_network_errors_do_not_expose_request_url(self):
        for exception in (requests.Timeout, requests.ConnectionError, requests.RequestException):
            with self.subTest(exception=exception):
                output = io.StringIO()
                error = exception(f"https://example.test/?apikey={self.key}&phone={self.phone}&text=private")
                with patch.object(notifier.requests, "get", side_effect=error), redirect_stdout(output):
                    self.assertFalse(notifier.send_whatsapp("private"))
                for secret in (self.phone, self.key, "private"):
                    self.assertNotIn(secret, output.getvalue())


class TestTLSAlerts(unittest.TestCase):
    def test_slot_critical_and_recovery_messages_and_failure_propagation(self):
        cases = (
            (lambda: notifier.notify_slot_detected("Tunis", "demain", "https://example.test/booking"),
             ("Tunis", "demain", "https://example.test/booking")),
            (lambda: notifier.notify_critical_error("Incident", "Détails", "https://example.test/page", "Agir"),
             ("Incident", "Détails", "https://example.test/page", "Agir")),
            (lambda: notifier.notify_recovery("TLS", 3, "OK"), ("TLS", "3", "OK")),
        )
        for invoke, expected in cases:
            with self.subTest(expected=expected), patch.object(notifier, "send_whatsapp", return_value=False) as send:
                self.assertFalse(invoke())
                send.assert_called_once()
                for part in expected:
                    self.assertIn(part, send.call_args.args[0])

    def test_heartbeat_reports_unavailable_calendar_when_all_checks_fail(self):
        now = datetime.datetime.now()
        with patch.object(notifier, "send_whatsapp", return_value=False) as send:
            self.assertFalse(notifier.send_heartbeat_report("TLS", 2, 0, 2, now, now, "erreur", 2))
        message = send.call_args.args[0]
        self.assertIn("INCONNUS", message)
        self.assertIn("erreur", message)
        self.assertNotIn("Aucun créneau ouvert", message)


class TestNotifyScript(unittest.TestCase):
    def test_exit_status_and_message_privacy(self):
        for success in (True, False):
            with self.subTest(success=success):
                output = io.StringIO()
                with patch("sys.argv", ["notify.py", "private", "appointment"]), \
                     patch.object(notifier, "send_whatsapp", return_value=success) as send, \
                     redirect_stdout(output), self.assertRaises(SystemExit) as result:
                    runpy.run_module("notify", run_name="__main__")
                self.assertEqual(result.exception.code, 0 if success else 1)
                send.assert_called_once_with("private appointment")
                self.assertNotIn("private", output.getvalue())


if __name__ == "__main__":
    unittest.main()