"""The SRO login adapter allows one credential post and reports no page data."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from urllib.parse import urlencode
from unittest.mock import MagicMock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from sro_robot.platform.authentication import (
    SroLoginError,
    authenticate_sro_credentials,
)
from sro_robot.platform.client import SroClient
from sro_robot.platform.errors import SroError


class _Locator:
    def __init__(self, selector: str, context: "_Context") -> None:
        self.selector = selector
        self.context = context

    def count(self) -> int:
        return 1

    def fill(self, value: str, *, timeout: int) -> None:
        self.context.filled[self.selector] = value

    def click(self, *, timeout: int) -> None:
        self.context.click_timeout = timeout
        self.context.clock += self.context.click_seconds
        route = SimpleNamespace(
            request=SimpleNamespace(
                url="https://sroarbitr.sro-service.ru/default.aspx",
                method="POST",
                post_data=urlencode({"Login1$LoginButton": "Вход"}),
            ),
            continue_=MagicMock(),
            abort=MagicMock(),
            fetch=MagicMock(return_value=SimpleNamespace(
                status=self.context.response_status, headers=self.context.response_headers,
            ), side_effect=self.context.response_error),
            fulfill=MagicMock(),
        )
        self.context.route_handler(route)
        self.context.login_route = route
        if route.fulfill.called:
            self.context.response.value = SimpleNamespace(
                request=route.request, status=self.context.response_status,
            )

    def inner_text(self, timeout: int) -> str:
        return self.context.body


class _Page:
    def __init__(self, context: "_Context") -> None:
        self.context = context

    def locator(self, selector: str) -> _Locator:
        return _Locator(selector, self.context)

    def goto(self, url: str, **_kwargs):
        self.context.visited_url = url
        self.context.clock += self.context.navigation_seconds
        return SimpleNamespace(url=url, status=200)

    def wait_for_load_state(self, _state=None, **_kwargs) -> None:
        return None

    def expect_response(self, predicate, *, timeout: int):
        self.context.response_timeout = timeout
        manager = MagicMock()
        manager.__enter__.return_value = self.context.response

        def verify(*_):
            if not hasattr(self.context.response, "value"):
                raise PlaywrightTimeoutError("synthetic response did not arrive")
            assert predicate(self.context.response.value)

        manager.__exit__.side_effect = verify
        return manager

class _Context:
    def __init__(self) -> None:
        self.filled: dict[str, str] = {}
        self.route_handler = None
        self.login_route = None
        self.visited_url = ""
        self.closed = False
        self.response = SimpleNamespace()
        self.response_status = 200
        self.response_headers = {}
        self.response_error = None
        self.clock = 0.0
        self.navigation_seconds = 0.0
        self.click_seconds = 0.0
        self.state_collection_seconds = 0.0
        self.body = "Вы вошли как Synthetic Operator"

    def set_default_timeout(self, _timeout: int) -> None:
        return None

    def route(self, _pattern: str, handler) -> None:
        self.route_handler = handler

    def new_page(self) -> _Page:
        return _Page(self)

    def cookies(self) -> list[dict[str, str]]:
        return [{"domain": "sroarbitr.sro-service.ru", "value": "synthetic-cookie"}]

    def storage_state(self) -> dict:
        self.clock += self.state_collection_seconds
        return {"cookies": self.cookies(), "origins": []}

    def close(self) -> None:
        self.closed = True


class SroAuthenticationTests(unittest.TestCase):
    def test_external_http_outage_is_not_a_credential_rejection(self) -> None:
        context = _Context()
        context.response_status = 503
        context.body = "Service temporarily unavailable"
        manager = MagicMock()
        manager.__enter__.return_value.chromium.launch.return_value.new_context.return_value = context
        cfg = SimpleNamespace(base_url="https://sroarbitr.sro-service.ru/default.aspx", selectors={})

        with patch("sro_robot.platform.authentication.sync_playwright", return_value=manager):
            with self.assertRaises(SroLoginError) as error:
                authenticate_sro_credentials("synthetic-login", "synthetic-password", cfg)

        self.assertEqual(error.exception.reason, "unavailable")

    def test_login_redirects_cannot_replay_or_forward_credentials(self) -> None:
        cfg = SimpleNamespace(base_url="https://sroarbitr.sro-service.ru/default.aspx", selectors={})
        for status, destination in ((307, "/default.aspx"), (308, "/default.aspx"), (302, "https://other.invalid/")):
            with self.subTest(status=status, destination=destination):
                context = _Context()
                context.response_status = status
                context.response_headers = {"location": destination}
                manager = MagicMock()
                manager.__enter__.return_value.chromium.launch.return_value.new_context.return_value = context

                with patch("sro_robot.platform.authentication.sync_playwright", return_value=manager):
                    with self.assertRaises(SroLoginError) as error:
                        authenticate_sro_credentials("synthetic-login", "synthetic-password", cfg)

                self.assertEqual(error.exception.reason, "changed")
                context.login_route.fulfill.assert_called_once_with(status=502, body="")
                context.login_route.continue_.assert_not_called()

    def test_one_ordinary_login_post_returns_only_browser_state(self) -> None:
        context = _Context()
        browser = MagicMock()
        browser.new_context.return_value = context
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=MagicMock(return_value=browser)))
        manager = MagicMock()
        manager.__enter__.return_value = playwright
        cfg = SimpleNamespace(
            base_url="https://sroarbitr.sro-service.ru/default.aspx",
            selectors={},
        )

        with patch("sro_robot.platform.authentication.sync_playwright", return_value=manager):
            result = authenticate_sro_credentials(
                "synthetic-login", "synthetic-password", cfg
            )

        self.assertEqual(result.sro_login, "synthetic-login")
        self.assertIn(b"sroarbitr.sro-service.ru", result.storage_state)
        self.assertNotIn(b"synthetic-password", result.storage_state)
        self.assertEqual(context.filled["#Login1_UserName"], "synthetic-login")
        self.assertEqual(context.filled["#Login1_Password"], "synthetic-password")
        context.login_route.fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=25_000)
        self.assertGreater(context.response_timeout, 25_000)
        self.assertLessEqual(context.click_timeout, context.response_timeout)
        context.login_route.continue_.assert_not_called()
        context.login_route.fulfill.assert_called_once()
        self.assertTrue(context.closed)
        browser.close.assert_called_once()

    def test_upstream_timeout_is_reported_at_the_forwarded_postback(self) -> None:
        context = _Context()
        context.response_error = PlaywrightTimeoutError("synthetic upstream delay")
        manager = MagicMock()
        manager.__enter__.return_value.chromium.launch.return_value.new_context.return_value = context
        cfg = SimpleNamespace(base_url="https://sroarbitr.sro-service.ru/default.aspx", selectors={})

        with patch("sro_robot.platform.authentication.sync_playwright", return_value=manager):
            with self.assertRaises(SroLoginError) as error:
                authenticate_sro_credentials("synthetic-login", "synthetic-password", cfg)

        self.assertEqual((error.exception.reason, error.exception.stage), ("timeout", "await_upstream"))
        context.login_route.fetch.assert_called_once()
        context.login_route.fulfill.assert_called_once_with(status=504, body="")
        self.assertTrue(context.closed)

    def test_opening_the_form_uses_the_same_attempt_budget_as_submission(self) -> None:
        context = _Context()
        context.navigation_seconds = 40
        manager = MagicMock()
        manager.__enter__.return_value.chromium.launch.return_value.new_context.return_value = context
        cfg = SimpleNamespace(base_url="https://sroarbitr.sro-service.ru/default.aspx", selectors={})

        with (
            patch("sro_robot.platform.authentication.sync_playwright", return_value=manager),
            patch("sro_robot.platform.authentication.monotonic", side_effect=lambda: context.clock),
        ):
            authenticate_sro_credentials("synthetic-login", "synthetic-password", cfg)

        self.assertEqual((context.click_timeout, context.response_timeout), (15_000, 15_000))
        context.login_route.fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=13_000)

    def test_expired_attempt_cannot_establish_a_session_after_state_collection(self) -> None:
        context = _Context()
        context.state_collection_seconds = 56
        manager = MagicMock()
        manager.__enter__.return_value.chromium.launch.return_value.new_context.return_value = context
        cfg = SimpleNamespace(base_url="https://sroarbitr.sro-service.ru/default.aspx", selectors={})

        with (
            patch("sro_robot.platform.authentication.sync_playwright", return_value=manager),
            patch("sro_robot.platform.authentication.monotonic", side_effect=lambda: context.clock),
        ):
            with self.assertRaises(SroLoginError) as error:
                authenticate_sro_credentials("synthetic-login", "synthetic-password", cfg)

        self.assertEqual((error.exception.reason, error.exception.stage), ("timeout", "verify"))

    def test_postback_is_aborted_if_too_little_time_remains_to_get_a_response(self) -> None:
        context = _Context()
        context.click_seconds = 54
        manager = MagicMock()
        manager.__enter__.return_value.chromium.launch.return_value.new_context.return_value = context
        cfg = SimpleNamespace(base_url="https://sroarbitr.sro-service.ru/default.aspx", selectors={})

        with (
            patch("sro_robot.platform.authentication.sync_playwright", return_value=manager),
            patch("sro_robot.platform.authentication.monotonic", side_effect=lambda: context.clock),
        ):
            with self.assertRaises(SroLoginError) as error:
                authenticate_sro_credentials("synthetic-login", "synthetic-password", cfg)

        self.assertEqual((error.exception.reason, error.exception.stage), ("timeout", "submit"))
        context.login_route.abort.assert_called_once()
        context.login_route.fetch.assert_not_called()

    def test_non_https_identity_endpoint_is_rejected_before_browser_start(self) -> None:
        cfg = SimpleNamespace(base_url="http://sroarbitr.sro-service.ru/default.aspx")
        with patch("sro_robot.platform.authentication.sync_playwright") as start:
            with self.assertRaises(SroLoginError) as error:
                authenticate_sro_credentials("synthetic-login", "synthetic-password", cfg)
        self.assertEqual(error.exception.reason, "changed")
        start.assert_not_called()

    def test_authenticated_marker_with_unexpected_cookie_domain_fails_closed(self) -> None:
        context = _Context()
        browser = MagicMock()
        browser.new_context.return_value = context
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=MagicMock(return_value=browser)))
        manager = MagicMock()
        manager.__enter__.return_value = playwright
        cfg = SimpleNamespace(
            base_url="https://sroarbitr.sro-service.ru/default.aspx",
            selectors={},
        )

        with (
            patch.object(_Context, "cookies", return_value=[{"domain": "sro-service.ru"}]),
            patch("sro_robot.platform.authentication.sync_playwright", return_value=manager),
        ):
            with self.assertRaises(SroLoginError) as error:
                authenticate_sro_credentials(
                    "synthetic-login", "synthetic-password", cfg
                )

        self.assertEqual(error.exception.reason, "changed")
        self.assertTrue(context.closed)

    def test_invalid_failure_reason_cannot_carry_external_page_data(self) -> None:
        with self.assertRaises(ValueError):
            SroLoginError("synthetic-secret-value")

    def test_client_clears_decrypted_session_even_when_context_close_fails(self) -> None:
        events: list[str] = []

        class _Context:
            def close(self) -> None:
                events.append("context")
                raise RuntimeError("synthetic close failure")

        class _Browser:
            def close(self) -> None:
                events.append("browser")

        class _Playwright:
            def stop(self) -> None:
                events.append("playwright")

        client = SroClient(session_state=b"synthetic-state")
        client._ctx = _Context()
        client._browser = _Browser()
        client._pw = _Playwright()
        client.page = object()

        with self.assertRaisesRegex(RuntimeError, "synthetic close failure"):
            client.__exit__(None, None, None)

        self.assertEqual(events, ["context", "browser", "playwright"])
        self.assertIsNone(client.session_state)
        self.assertIsNone(client.page)
        self.assertIsNone(client._ctx)
        self.assertIsNone(client._browser)
        self.assertIsNone(client._pw)

    def test_expired_injected_session_fails_without_legacy_credential_fallback(self) -> None:
        class _Page:
            url = "https://sroarbitr.sro-service.ru/default.aspx"

            def content(self) -> str:
                return "SRO login form"

            status = 200

            def goto(self, _url: str, **_kwargs):
                return SimpleNamespace(status=self.status)

        client = SroClient(
            cfg=SimpleNamespace(
                base_url="https://sroarbitr.sro-service.ru/default.aspx",
                login="legacy-global-login",
                password="legacy-global-password",
            ),
            session_state=b"synthetic-session-state",
        )
        client.page = _Page()
        client.settle = lambda *_args: None

        client.el = MagicMock()
        client.el.return_value.is_visible.return_value = True
        with self.assertRaisesRegex(SroError, "сессия СРО истекла"):
            client.ensure_logged_in()
        self.assertEqual([call.args[0] for call in client.el.call_args_list],
                         ["login_input", "password_input", "login_button"])
        for url, status, visible in ((client.cfg.base_url, 503, True),
                                     (client.cfg.base_url, 200, False),
                                     ("https://other.invalid/", 200, True)):
            client.page.url, client.page.status = url, status
            client.el.return_value.is_visible.return_value = visible
            with self.assertRaises(SroError) as raised:
                client.ensure_logged_in()
            self.assertEqual(raised.exception.code, "external_session_unavailable")


if __name__ == "__main__":
    unittest.main()
