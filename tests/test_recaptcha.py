import unittest
import asyncio
import datetime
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
    _calendar_hash_key,
    _calendar_has_day_grid,
    _calendar_scan_is_complete,
    _is_valid_date_token,
    _month_serial,
    _parse_month_label,
    _record_calendar_hash,
    _scan_end_month,
    build_tls_sso_authorize_url,
    clear_tls_auth_cookies,
    save_tls_browser_state,
    tls_short_session_needs_refresh,
    tls_storage_state_is_valid,
)
from core.recaptcha import (
    CAPTCHA_EXPECT_TILES,
    _assemble_grid_tiles,
    _canonical_challenge_label,
    _choose_grid_candidates,
    _english_challenge_label,
    _expected_tiles_for_prompt,
    _is_skip_label,
    _merge_repaired_tiles,
    _selection_is_valid,
    _split_grid_image,
    _tile_noise_levels,
    _uniform_tile_images,
    _veto_tiles_below,
)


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

    def test_multi_word_label_is_sent_canonically(self):
        # reCognizer ne garde que le premier mot après "with" : on doit lui
        # envoyer directement le label complet.
        self.assertEqual(
            _canonical_challenge_label("Select all images with a fire hydrant"),
            "fire hydrant",
        )
        self.assertEqual(
            _canonical_challenge_label("Sélectionnez toutes les images contenant des feux de circulation"),
            "traffic light",
        )


class RecaptchaGridSizeTests(unittest.TestCase):
    """Mapping prompts → grid_size et fallback 9 ↔ 16 (logs TLScontact)."""

    # Types de CAPTCHA réellement observés dans les logs TLScontact.
    PROMPT_GRID_SIZES = {
        "Sélectionnez toutes les images contenant un autobus": 9,
        "Sélectionnez toutes les images contenant des bus": 9,
        "Sélectionnez toutes les images contenant des voitures": 9,
        "Sélectionnez toutes les images contenant des bornes d'incendie": 9,
        "Sélectionnez toutes les images contenant des feux de circulation": 16,
        "Sélectionnez toutes les images contenant des feux": 16,
        "Sélectionnez toutes les images contenant des vélos": 16,
        "Sélectionnez toutes les images contenant des motos": 16,
        "Sélectionnez toutes les images contenant des passages piétons": 16,
        "Sélectionnez toutes les images contenant des tracteurs": 16,
        "Select all images with a bus": 9,
        "Select all images with traffic lights": 16,
        "Select all images with bicycles": 16,
        "Select all images with fire hydrants": 9,
    }

    def test_prompt_to_expected_grid_size(self):
        for prompt, expected in self.PROMPT_GRID_SIZES.items():
            with self.subTest(prompt=prompt):
                self.assertEqual(_expected_tiles_for_prompt(prompt), expected)

    def test_unknown_prompt_has_no_prior(self):
        self.assertIsNone(_expected_tiles_for_prompt("Sélectionnez les images contenant des licornes"))

    def test_each_logged_captcha_type_survives_detection_failure(self):
        # Simulation du fallback : si la détection DOM échoue, on doit tenter
        # la taille attendue puis l'autre, avec une réponse forcée de bonne
        # longueur à chaque essai.
        for prompt in self.PROMPT_GRID_SIZES:
            with self.subTest(prompt=prompt):
                expected = _expected_tiles_for_prompt(prompt)
                candidates = _choose_grid_candidates(None, expected)
                self.assertEqual(candidates[0], expected)
                self.assertEqual(sorted(candidates), [9, 16])
                for grid_size in candidates:
                    response = [True] + [False] * (grid_size - 1)
                    self.assertTrue(_selection_is_valid(response, grid_size))

    def test_every_category_has_a_valid_grid_size(self):
        for label, grid_size in CAPTCHA_EXPECT_TILES.items():
            with self.subTest(label=label):
                self.assertIn(grid_size, (9, 16))

    def test_dom_detection_wins_over_category_prior(self):
        # Le DOM est autoritaire : on ne tente pas une taille absurde.
        self.assertEqual(_choose_grid_candidates(16, 9), [16])
        self.assertEqual(_choose_grid_candidates(9, 16), [9])

    def test_fallback_tries_both_sizes_when_detection_fails(self):
        self.assertEqual(_choose_grid_candidates(None, 16), [16, 9])
        self.assertEqual(_choose_grid_candidates(None, 9), [9, 16])
        self.assertEqual(_choose_grid_candidates(None, None), [16, 9])
        # Détection invalide (8/15/0) : on part de l'a priori de catégorie.
        self.assertEqual(_choose_grid_candidates(8, 9), [9, 16])
        self.assertEqual(_choose_grid_candidates(15, 16), [16, 9])
        self.assertEqual(_choose_grid_candidates(0, None), [16, 9])


class RecaptchaTileValidationTests(unittest.TestCase):
    def test_forced_split_produces_9_tiles(self):
        import cv2
        import numpy as np

        image = np.zeros((90, 90, 3), dtype=np.uint8)
        success, encoded = cv2.imencode(".png", image)
        self.assertTrue(success)

        tiles = _split_grid_image(encoded.tobytes(), 9)

        self.assertEqual(len(tiles), 9)
        for tile in tiles:
            decoded = cv2.imdecode(np.frombuffer(tile, dtype=np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(decoded.shape[:2], (30, 30))

    def test_forced_split_produces_16_tiles(self):
        import cv2
        import numpy as np

        image = np.zeros((80, 80, 3), dtype=np.uint8)
        success, encoded = cv2.imencode(".png", image)
        self.assertTrue(success)

        tiles = _split_grid_image(encoded.tobytes(), 16)

        self.assertEqual(len(tiles), 16)
        for tile in tiles:
            decoded = cv2.imdecode(np.frombuffer(tile, dtype=np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(decoded.shape[:2], (20, 20))

    def test_invalid_grid_size_is_rejected(self):
        with self.assertRaises(ValueError):
            _split_grid_image(b"not-an-image", 12)

    def test_selection_length_and_empty_response_are_rejected(self):
        # Cas "0 case" et "6 cases pour une grille de 9" observés dans les logs.
        self.assertFalse(_selection_is_valid([], 9))
        self.assertFalse(_selection_is_valid([True] * 6, 9))
        self.assertFalse(_selection_is_valid([False] * 9, 9))
        self.assertTrue(_selection_is_valid([True, False, False, False, False, False, False, False, False], 9))
        self.assertTrue(_selection_is_valid([True] * 16, 16))


class RecaptchaTileAssemblyTests(unittest.TestCase):
    """Les tuiles sont récupérées via leurs URLs payload, pas par capture d'écran."""

    @staticmethod
    def _encode(array):
        import cv2

        success, encoded = cv2.imencode(".png", array)
        assert success
        return encoded.tobytes()

    @staticmethod
    def _decode(tile):
        import cv2
        import numpy as np

        return cv2.imdecode(np.frombuffer(tile, dtype=np.uint8), cv2.IMREAD_COLOR)

    def test_shared_sprite_is_split_in_row_major_order(self):
        import numpy as np

        sprite = np.zeros((90, 90, 3), dtype=np.uint8)
        for row in range(3):
            for column in range(3):
                sprite[row * 30 : (row + 1) * 30, column * 30 : (column + 1) * 30] = (
                    row * 80 + 10,
                    column * 80 + 10,
                    50,
                )
        url = "https://example/sprite"
        tiles = _assemble_grid_tiles({url: self._encode(sprite)}, [url] * 9, 9)

        self.assertEqual(len(tiles), 9)
        for index, tile in enumerate(tiles):
            row, column = divmod(index, 3)
            expected = (row * 80 + 10, column * 80 + 10, 50)
            actual = tuple(int(v) for v in self._decode(tile)[15, 15])
            # JPEG peut décaler chaque canal de 1 à 2 unités.
            for got, want in zip(actual, expected):
                self.assertLessEqual(abs(got - want), 3, (index, actual, expected))

    def test_replaced_tile_uses_its_own_payload_image(self):
        import numpy as np

        sprite = np.zeros((90, 90, 3), dtype=np.uint8)
        sprite[:] = (10, 20, 30)
        replacement = np.full((30, 30, 3), 250, dtype=np.uint8)
        sprite_url = "https://example/sprite"
        tile_url = "https://example/sprite?id=abc"
        srcs = [sprite_url] * 9
        srcs[4] = tile_url

        tiles = _assemble_grid_tiles(
            {
                sprite_url: self._encode(sprite),
                tile_url: self._encode(replacement),
            },
            srcs,
            9,
        )

        self.assertEqual(len(tiles), 9)
        self.assertAlmostEqual(float(self._decode(tiles[4]).mean()), 250.0, places=1)
        self.assertEqual(
            tuple(int(v) for v in self._decode(tiles[0])[15, 15]), (10, 20, 30)
        )

    def test_missing_payload_returns_none_for_screenshot_fallback(self):
        self.assertIsNone(
            _assemble_grid_tiles({"https://example/sprite": None}, ["https://example/sprite"] * 9, 9)
        )
        self.assertIsNone(_assemble_grid_tiles({}, ["https://example/sprite"] * 9, 9))

    def test_invalid_grid_size_is_rejected(self):
        with self.assertRaises(ValueError):
            _assemble_grid_tiles({}, [], 12)


class RecaptchaTileNoiseTests(unittest.TestCase):
    """Les tuiles « neige » sont détectées et remplacées par une capture."""

    @staticmethod
    def _encode(array):
        import cv2

        success, encoded = cv2.imencode(".png", array)
        assert success
        return encoded.tobytes()

    def test_clean_tile_has_low_noise(self):
        import numpy as np

        gradient = np.tile(
            np.linspace(0, 255, 80, dtype=np.uint8), (80, 1)
        )
        tile = np.dstack([gradient] * 3)
        level = _tile_noise_levels([self._encode(tile)])[0]
        self.assertLess(level, 2000)

    def test_salt_and_pepper_tile_is_flagged(self):
        import numpy as np

        rng = np.random.default_rng(42)
        noise = rng.choice([0, 255], size=(80, 80)).astype(np.uint8)
        tile = np.dstack([noise] * 3)
        level = _tile_noise_levels([self._encode(tile)])[0]
        self.assertGreater(level, 8000)

    def test_undecodable_tile_counts_as_clean_zero(self):
        self.assertEqual(_tile_noise_levels([b"not-an-image"]), [0.0])

    def test_repair_replaces_noise_and_uniformizes_sizes(self):
        import cv2
        import numpy as np

        rng = np.random.default_rng(7)
        noise = np.dstack(
            [rng.choice([0, 255], size=(100, 100)).astype(np.uint8)] * 3
        )
        clean = np.full((100, 100, 3), 120, dtype=np.uint8)
        images = [self._encode(noise), self._encode(clean)]

        shot = np.full((131, 131, 3), 130, dtype=np.uint8)
        screenshots = [self._encode(shot), self._encode(shot)]

        merged = _merge_repaired_tiles(images, screenshots, [0])

        self.assertEqual(len(merged), 2)
        decoded = [
            cv2.imdecode(np.frombuffer(tile, np.uint8), cv2.IMREAD_COLOR)
            for tile in merged
        ]
        self.assertEqual(decoded[0].shape, decoded[1].shape)
        self.assertLess(_tile_noise_levels(merged)[0], 8000)

    def test_repair_keeps_noisy_payload_when_screenshot_is_worse(self):
        images = [b"not-an-image"]
        merged = _merge_repaired_tiles(images, images, [0])
        self.assertEqual(len(merged), 1)


class RecaptchaClipVetoTests(unittest.TestCase):
    """CLIP écarte les tuiles retenues par YOLO mais sans cible (grilles 16)."""

    def test_low_score_tiles_are_dropped(self):
        selected = [4, 5, 6, 9, 10, 11, 12, 13]
        scores = [0.1] * 16
        for index in (4, 5, 6, 9, 11):
            scores[index] = 0.99
        scores[10] = 0.07
        self.assertEqual(
            _veto_tiles_below(selected, scores, 0.20), [4, 5, 6, 9, 11]
        )

    def test_all_low_scores_keep_original_selection(self):
        self.assertEqual(_veto_tiles_below([1, 2], [0.0, 0.0, 0.0], 0.5), [1, 2])

    def test_empty_is_allowed_on_dynamic_rounds(self):
        # Un remplacement dynamique peut être un leurre sans cible.
        self.assertEqual(
            _veto_tiles_below([1, 2], [0.0, 0.0, 0.0], 0.5, allow_empty=True), []
        )

    def test_out_of_range_indices_are_ignored(self):
        self.assertEqual(_veto_tiles_below([0, 7], [0.9], 0.2), [0])

    def test_car_veto_threshold_keeps_measured_true_positive(self):
        # Mesure réelle : voiture vraie 0.63, fausse ≤0.10.
        self.assertEqual(
            _veto_tiles_below([0, 1], [0.63, 0.10], 0.25), [0]
        )


class RecaptchaSkipTests(unittest.TestCase):
    """Le bouton "Ignorer" remplace "Valider" quand la grille est vide."""

    def test_skip_labels_are_detected_in_french_and_english(self):
        for label in ("Ignorer", "IGNORER", "ignorer", "Skip", "SKIP", "Passer"):
            self.assertTrue(_is_skip_label(label), label)

    def test_verify_labels_are_not_skip(self):
        for label in ("Valider", "Verify", "Vérifier", "", "Suivant"):
            self.assertFalse(_is_skip_label(label), label)


class RecaptchaTileNormalizationTests(unittest.TestCase):
    def test_mixed_tile_sizes_are_normalized(self):
        import io

        from PIL import Image

        images = []
        for size in ((300, 300), (100, 100), (300, 300)):
            buffer = io.BytesIO()
            Image.new("RGB", size, "white").save(buffer, format="PNG")
            images.append(buffer.getvalue())

        normalized = _uniform_tile_images(images)

        self.assertEqual(len(normalized), 3)
        sizes = {Image.open(io.BytesIO(data)).size for data in normalized}
        self.assertEqual(sizes, {(300, 300)})

    def test_empty_tile_list_is_returned_unchanged(self):
        self.assertEqual(_uniform_tile_images([]), [])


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
        """Marge de 10 min : un tls_id à 9 min est renouvelé, un à 11 min est réutilisé."""
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "tls.json"

            def write_with_ttl(seconds):
                path.write_text(
                    json.dumps({
                        "cookies": [{
                            "name": "tls_id",
                            "value": "short-lived",
                            "domain": ".tlscontact.com",
                            "expires": time.time() + seconds,
                        }],
                    }),
                    encoding="utf-8",
                )

            write_with_ttl(9 * 60)
            self.assertTrue(tls_short_session_needs_refresh(path))

            write_with_ttl(7 * 60)  # état typique au départ d'un cycle à intervalle 22
            self.assertTrue(tls_short_session_needs_refresh(path))

            write_with_ttl(11 * 60)
            self.assertFalse(tls_short_session_needs_refresh(path))

            write_with_ttl(30 * 60)
            self.assertFalse(tls_short_session_needs_refresh(path))

            # Marge explicite toujours respectée pour les appelants existants.
            self.assertTrue(tls_short_session_needs_refresh(path, refresh_margin_seconds=40 * 60))

    def test_sso_authorize_url_is_a_direct_oidc_get(self):
        """Le refresh silencieux vise l'endpoint OIDC, pas /fr-fr/login."""
        from urllib.parse import parse_qs, urlparse

        first = urlparse(build_tls_sso_authorize_url())
        second = urlparse(build_tls_sso_authorize_url())
        self.assertEqual(first.scheme, "https")
        self.assertEqual(first.hostname, "i2-auth.visas-fr.tlscontact.com")
        self.assertEqual(first.path, "/auth/realms/atlas/protocol/openid-connect/auth")

        query = parse_qs(first.query)
        self.assertEqual(query["client_id"], ["tlscitizen"])
        self.assertEqual(
            query["redirect_uri"], ["https://visas-fr.tlscontact.com/fr-fr/auth-callback"]
        )
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["scope"], ["openid"])
        self.assertNotIn("prompt", query)
        self.assertTrue(query["state"][0])
        self.assertTrue(query["nonce"][0])

        second_query = parse_qs(second.query)
        self.assertNotEqual(query["state"][0], second_query["state"][0])
        self.assertNotEqual(query["nonce"][0], second_query["nonce"][0])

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
            manager.start.assert_awaited_once_with(
                storage_state_path=None, merge_cookies=True
            )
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


class RecaptchaRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_grid_attempt_reloads_for_a_new_captcha(self):
        watcher = TLSContactWatcher()
        watcher._reload_and_refill_keycloak = AsyncMock()
        page = SimpleNamespace()
        with patch(
            "core.recaptcha.solve_recaptcha", new_callable=AsyncMock
        ) as solve:
            solve.side_effect = [RuntimeError("grille 9 échouée"), "captcha-token"]
            result = await watcher.solve_recaptcha_with_retry(page, max_retries=2)

        self.assertTrue(result)
        self.assertEqual(solve.await_count, 2)
        watcher._reload_and_refill_keycloak.assert_awaited_once_with(page)

    async def test_all_grid_attempts_failed_returns_false(self):
        watcher = TLSContactWatcher()
        watcher._reload_and_refill_keycloak = AsyncMock()
        page = SimpleNamespace()
        with patch(
            "core.recaptcha.solve_recaptcha", new_callable=AsyncMock
        ) as solve:
            solve.side_effect = RuntimeError("grille inexploitable")
            result = await watcher.solve_recaptcha_with_retry(page, max_retries=2)

        self.assertFalse(result)
        self.assertEqual(solve.await_count, 2)
        self.assertEqual(watcher._reload_and_refill_keycloak.await_count, 1)


class TLSCalendarMonthStateTests(unittest.IsolatedAsyncioTestCase):
    def _page(self, state):
        page = SimpleNamespace()

        async def evaluate(script, *args, **kwargs):
            # Le script d'état lit les data-testid ; le repli générique renvoie [].
            if "btn-current-month-available" in script:
                return state
            return []

        page.evaluate = AsyncMock(side_effect=evaluate)
        return page

    async def test_selected_month_is_read_from_current_slot(self):
        # Reproduction du vrai DOM TLScontact : le mois affiché est un <p>
        # data-testid="btn-current-month-available", entouré de deux boutons.
        page = self._page({
            "prev": "novembre 2026",
            "prev_enabled": False,
            "current": "décembre 2026",
            "next": "janvier 2027",
            "next_enabled": True,
        })
        watcher = TLSContactWatcher()
        self.assertEqual(
            await watcher.get_calendar_selected_month(page), "décembre 2026"
        )
        self.assertEqual(
            await watcher.get_calendar_month_labels(page),
            ["novembre 2026", "décembre 2026", "janvier 2027"],
        )

    async def test_month_name_prefers_selected_slot_over_neighbors(self):
        page = self._page({
            "prev": "novembre 2026",
            "prev_enabled": False,
            "current": "décembre 2026",
            "next": "janvier 2027",
            "next_enabled": True,
        })
        watcher = TLSContactWatcher()
        self.assertEqual(await watcher.get_calendar_month_name(page), "décembre 2026")

    async def test_unknown_slots_are_ignored(self):
        page = self._page({
            "prev": "",
            "prev_enabled": False,
            "current": "",
            "next": "",
            "next_enabled": False,
        })
        watcher = TLSContactWatcher()
        self.assertEqual(await watcher.get_calendar_month_labels(page), [])
        self.assertEqual(await watcher.get_calendar_selected_month(page), "")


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

    def test_price_is_not_parsed_as_a_date(self):
        # « Frais TLScontact 94.00 TND » était loggé comme « Dates candidates :
        # 94.00 » : 94 n'est pas un jour valide.
        self.assertFalse(_is_valid_date_token("94.00"))
        self.assertTrue(_is_valid_date_token("28.09.2026"))
        self.assertTrue(_is_valid_date_token("31/12/2026"))
        self.assertFalse(_is_valid_date_token("32/01"))
        self.assertFalse(_is_valid_date_token("00/10"))
        self.assertEqual(
            _calendar_text_patterns("Frais TLScontact 94.00 TND")[0], []
        )

    def test_day_grid_detection_makes_absence_of_message_actionable(self):
        # Page « aucun créneau » : aucun jour affiché, uniquement le message.
        no_slot_text = (
            "Nous n'avons actuellement plus de créneaux de rendez-vous disponibles. "
            "septembre 2026 octobre 2026 novembre 2026"
        )
        self.assertFalse(_calendar_has_day_grid(no_slot_text))

        # Calendrier réellement affiché : jours ou heures visibles.
        self.assertTrue(_calendar_has_day_grid("mer. 28 jeu. 29 ven. 30"))
        self.assertTrue(_calendar_has_day_grid("Mon Tue Wed Thu Fri"))
        self.assertTrue(_calendar_has_day_grid("28/09/2026"))
        self.assertTrue(_calendar_has_day_grid("09:00 09:15 09:30"))

    def test_enabled_dated_button_is_a_slot_but_month_tab_is_not(self):
        day_cell = {
            "text": "jeu. 1 octobre 2026",
            "tag_name": "button",
            "role": "",
            "class_name": "",
            "visible": True,
            "disabled": False,
            "interactive": True,
        }
        month_tab = {
            "text": "novembre 2026",
            "tag_name": "button",
            "role": "",
            "class_name": "",
            "visible": True,
            "disabled": False,
            "interactive": True,
        }
        disabled_day_cell = {**day_cell, "disabled": True}
        self.assertEqual(_confirmed_calendar_slots([day_cell]), ["jeu. 1 octobre 2026"])
        self.assertEqual(_confirmed_calendar_slots([month_tab]), [])
        self.assertEqual(_confirmed_calendar_slots([disabled_day_cell]), [])

    def test_time_buttons_are_confirmed_and_disabled_or_static_times_are_not(self):
        controls = [
            {
                "text": "08:15",
                "tag_name": "button",
                "role": "",
                "class_name": "time-button",
                "context": "mer. 28 septembre 2026",
                "visible": True,
                "disabled": False,
                "interactive": True,
            },
            {
                "text": "08:00",
                "tag_name": "button",
                "role": "",
                "class_name": "time-button",
                "visible": True,
                "disabled": True,
                "interactive": True,
            },
            {
                "text": "09:30",
                "tag_name": "button",
                "role": "",
                "class_name": "slot-unavailable",
                "visible": True,
                "disabled": True,
                "interactive": True,
            },
            {
                # Texte d'heure statique rendu focusable : ce n'est pas un créneau.
                "text": "10:15",
                "tag_name": "div",
                "role": "",
                "class_name": "",
                "visible": True,
                "disabled": False,
                "interactive": True,
            },
        ]
        self.assertEqual(
            _confirmed_calendar_slots(controls),
            ["mer. 28 septembre 2026 · 08:15"],
        )

    def test_calendar_hashes_are_saved_and_compared_per_month(self):
        with TemporaryDirectory() as tmp:
            first_hash, previous = _record_calendar_hash(
                "calendar month one", "2026-12", Path(tmp)
            )
            self.assertIsNone(previous)
            self.assertEqual(
                _record_calendar_hash("calendar month two", "2027-01", Path(tmp))[1],
                None,
            )
            repeated_hash, previous = _record_calendar_hash(
                "calendar month one", "2026-12", Path(tmp)
            )
            self.assertEqual(repeated_hash, first_hash)
            self.assertEqual(previous, first_hash)
            self.assertTrue((Path(tmp) / "calendar_hash_2026-12.txt").exists())

    def test_calendar_hash_key_uses_the_real_month_not_the_scan_position(self):
        # Même mois vu à deux positions différentes → même fichier de hash.
        self.assertEqual(_calendar_hash_key("décembre 2026", 0), "2026-12")
        self.assertEqual(_calendar_hash_key("décembre 2026", 3), "2026-12")
        self.assertEqual(_calendar_hash_key("mars 2027", 2), "2027-03")
        self.assertEqual(_calendar_hash_key("Démarches à suivre", 1), "vue-2")

    def test_calendar_hash_key_keeps_hashes_stable_across_month_rollover(self):
        with TemporaryDirectory() as tmp:
            _record_calendar_hash("december html", _calendar_hash_key("décembre 2026", 0), Path(tmp))
            # Le mois suivant démarre le scan en position 0 : il ne doit pas
            # hériter du hash de décembre.
            _, previous = _record_calendar_hash(
                "january html", _calendar_hash_key("janvier 2027", 0), Path(tmp)
            )
            self.assertIsNone(previous)

    def test_month_labels_are_parsed_with_their_year(self):
        self.assertEqual(_parse_month_label("janvier 2027"), (2027, 1))
        self.assertEqual(_parse_month_label("février 2027"), (2027, 2))
        self.assertEqual(_parse_month_label("MARS 2027"), (2027, 3))
        self.assertEqual(_parse_month_label("December 2027"), (2027, 12))

    def test_month_labels_without_year_are_rejected(self):
        # Ancien faux positif observé sur TLScontact : le menu « Démarches à
        # suivre » était pris pour un mois et faussait tout le scan.
        self.assertIsNone(_parse_month_label("Démarches à suivre"))
        self.assertIsNone(_parse_month_label("Calendrier"))
        self.assertIsNone(_parse_month_label("mars"))

    def test_month_serial_orders_december_before_january(self):
        self.assertLess(
            _month_serial(2026, 12), _month_serial(2027, 1)
        )
        self.assertEqual(
            _month_serial(2026, 12) + 4, _month_serial(2027, 4)
        )

    def test_scan_end_defaults_to_the_next_march(self):
        self.assertEqual(_scan_end_month(datetime.date(2026, 12, 15)), (2027, 3))
        self.assertEqual(_scan_end_month(datetime.date(2027, 2, 1)), (2027, 3))
        self.assertEqual(_scan_end_month(datetime.date(2027, 4, 1)), (2028, 3))

    def test_scan_end_can_be_overridden_by_environment(self):
        with patch.dict(
            os.environ, {"TLS_SCAN_END_MONTH": "4", "TLS_SCAN_END_YEAR": "2027"}
        ):
            self.assertEqual(
                _scan_end_month(datetime.date(2026, 12, 15)), (2027, 4)
            )

    def test_scan_does_not_finish_before_current_month_is_seen(self):
        # Vue janvier → mars 2027 alors que le mois courant est décembre 2026 :
        # il ne faut pas s'arrêter avant d'avoir vu décembre.
        view = [_month_serial(2027, 1), _month_serial(2027, 3)]
        self.assertFalse(
            _calendar_scan_is_complete(
                view,
                checked_serials={_month_serial(2027, 1), _month_serial(2027, 3)},
                current_serial=_month_serial(2026, 12),
                scan_end_serial=_month_serial(2027, 3),
            )
        )

    def test_scan_finishes_once_current_and_target_months_are_seen(self):
        view = [_month_serial(2027, 1), _month_serial(2027, 3)]
        self.assertTrue(
            _calendar_scan_is_complete(
                view,
                checked_serials={
                    _month_serial(2026, 12),
                    _month_serial(2027, 1),
                    _month_serial(2027, 3),
                },
                current_serial=_month_serial(2026, 12),
                scan_end_serial=_month_serial(2027, 3),
            )
        )

    def test_scan_is_incomplete_before_reaching_target_month(self):
        self.assertFalse(
            _calendar_scan_is_complete(
                [_month_serial(2027, 1)],
                checked_serials={
                    _month_serial(2026, 12),
                    _month_serial(2027, 1),
                },
                current_serial=_month_serial(2026, 12),
                scan_end_serial=_month_serial(2027, 3),
            )
        )


class TLSCookiePreservationTests(unittest.TestCase):
    def test_only_tls_auth_cookies_are_removed(self):
        cookies = [
            {"name": "tls_auth", "domain": ".tlscontact.com"},
            {"name": "KEYCLOAK_SESSION", "domain": "i2-auth.visas-fr.tlscontact.com"},
            {"name": "_GRECAPTCHA", "domain": "recaptcha.net"},
            {"name": "cf_clearance", "domain": ".visas-fr.tlscontact.com"},
        ]

        class FakeContext:
            def __init__(self):
                self._cookies = list(cookies)
                self.added = []

            async def cookies(self):
                return list(self._cookies)

            async def clear_cookies(self):
                self._cookies = []

            async def add_cookies(self, values):
                self.added.extend(values)

        context = FakeContext()
        removed = asyncio.run(clear_tls_auth_cookies(context))
        self.assertEqual(removed, 2)
        self.assertEqual(
            sorted(cookie["name"] for cookie in context.added),
            ["_GRECAPTCHA", "cf_clearance"],
        )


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
