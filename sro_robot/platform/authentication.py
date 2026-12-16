"""One-attempt, isolated SROArbitr authentication for the office web login."""

from __future__ import annotations

import json
from dataclasses import dataclass
from time import monotonic
from urllib.parse import parse_qs, urljoin, urlsplit

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError, sync_playwright

from ..config import Config
from .client import _is_login_post
from .pages import COMMON_SELECTORS

MAX_AUTH_TIMEOUT_MS = 45_000
# Leave time to finish the reservation inside the office's 60-second login window.
AUTH_ATTEMPT_TIMEOUT_MS = 55_000
LOGIN_CONTROL_TIMEOUT_MS = 12_000
LOGIN_RESPONSE_TIMEOUT_MS = 25_000
AUTH_MARKER = "вы вошли как"
CHALLENGE_MARKERS = ("captcha", "капча", "код подтверждения", "подтвердите вход")
LOGIN_CONTROLS = ("login_input", "password_input", "login_button")


class SroLoginError(RuntimeError):
    """A safe, credential-free description of an external login failure."""

    def __init__(self, reason: str, stage: str = "verify"):
        if reason not in {"unavailable", "timeout", "rejected", "challenge", "changed"}:
            raise ValueError("Unsupported SRO login failure reason")
        if stage not in {"launch", "open_login", "submit", "await_upstream", "apply_response", "verify"}:
            raise ValueError("Unsupported SRO login stage")
        self.reason = reason
        self.stage = stage
        super().__init__("SRO authentication " + reason)


@dataclass(frozen=True)
class SroLoginResult:
    storage_state: bytes
    sro_login: str


def authenticate_sro_credentials(
    login: str,
    password: str,
    cfg: Config | None = None,
) -> SroLoginResult:
    """Verify credentials once and return only the resulting short-lived cookie state.

    The browser context is ephemeral and isolated from the shared operator profile.
    Only one ordinary WebForms login POST is permitted. Challenges are reported and
    never automated or bypassed. No screenshots, response bodies or cookie values
    are logged or written to disk.
    """
    if not isinstance(login, str) or not login.strip() or not isinstance(password, str) or not password:
        raise SroLoginError("rejected")
    cfg = cfg or Config.load()
    base = urlsplit(cfg.base_url)
    if base.scheme != "https" or not base.hostname:
        raise SroLoginError("changed")
    login_request = None
    post_failure = None
    browser = context = None
    stage = "launch"
    deadline = monotonic() + AUTH_ATTEMPT_TIMEOUT_MS / 1_000

    def timeout_ms(limit_ms: int, *, reserve_ms: int = 0) -> int:
        remaining_ms = int((deadline - monotonic()) * 1_000) - reserve_ms
        if remaining_ms <= 0:
            raise PlaywrightTimeoutError("Office login attempt deadline reached")
        return min(limit_ms, remaining_ms)

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, timeout=timeout_ms(MAX_AUTH_TIMEOUT_MS))
            context = browser.new_context(locale="ru-RU", service_workers="block")
            context.set_default_timeout(LOGIN_CONTROL_TIMEOUT_MS)

            def guard(route) -> None:
                nonlocal login_request, post_failure, stage
                request = route.request
                target = urlsplit(request.url)
                if (target.scheme, target.netloc) != (base.scheme, base.netloc):
                    route.abort()
                    return
                if request.method.upper() != "POST":
                    route.continue_()
                    return
                values = parse_qs(request.post_data or "", keep_blank_values=True)
                if stage != "submit" or login_request is not None or not _is_login_post(target.path, values):
                    route.abort()
                    return
                try:
                    # Keep time to deliver the result before the browser wait ends.
                    response_timeout = timeout_ms(LOGIN_RESPONSE_TIMEOUT_MS, reserve_ms=2_000)
                except PlaywrightTimeoutError:
                    post_failure = "timeout"
                    route.abort()
                    return
                login_request = request
                stage = "await_upstream"
                try:
                    response = route.fetch(max_redirects=0, max_retries=0, timeout=response_timeout)
                except PlaywrightTimeoutError:
                    post_failure = "timeout"
                    route.fulfill(status=504, body="")
                    return
                except PlaywrightError:
                    post_failure = "unavailable"
                    route.fulfill(status=502, body="")
                    return
                stage = "apply_response"
                if 300 <= response.status < 400:
                    location = response.headers.get("location", "")
                    try:
                        destination = urlsplit(urljoin(request.url, location))
                        same_origin = (destination.scheme, destination.netloc) == (base.scheme, base.netloc)
                    except ValueError:
                        same_origin = False
                    if (response.status not in {301, 302, 303} or not location
                            or "\\" in location or not same_origin):
                        post_failure = "changed"
                        route.fulfill(status=502, body="")
                        return
                    route.fulfill(response=response, headers={**response.headers, "location": destination.geturl()})
                    return
                route.fulfill(response=response)

            context.route("**/*", guard)
            page = context.new_page()
            stage = "open_login"
            landing = page.goto(cfg.base_url, wait_until="domcontentloaded", timeout=timeout_ms(MAX_AUTH_TIMEOUT_MS))
            if landing is None or landing.status >= 400:
                raise SroLoginError("unavailable", stage)
            landed = urlsplit(landing.url)
            if (landed.scheme, landed.netloc) != (base.scheme, base.netloc):
                raise SroLoginError("changed", stage)
            controls = tuple(page.locator(cfg.selectors.get(key) or COMMON_SELECTORS[key]) for key in LOGIN_CONTROLS)
            username_field, password_field, submit_button = controls
            if not all(control.count() == 1 for control in controls):
                body_text = page.locator("body").inner_text(timeout=timeout_ms(5_000)).casefold()
                reason = "challenge" if any(marker in body_text for marker in CHALLENGE_MARKERS) else "changed"
                raise SroLoginError(reason, stage)
            username_field.fill(login, timeout=timeout_ms(LOGIN_CONTROL_TIMEOUT_MS))
            password_field.fill(password, timeout=timeout_ms(LOGIN_CONTROL_TIMEOUT_MS))
            # Drop our local reference as soon as the browser field has been filled.
            password = ""
            stage = "submit"
            with page.expect_response(
                lambda response: response.request == login_request,
                timeout=timeout_ms(AUTH_ATTEMPT_TIMEOUT_MS),
            ) as posted:
                # The click may wait for a redirect. Both waits end at the same deadline.
                submit_button.click(timeout=timeout_ms(AUTH_ATTEMPT_TIMEOUT_MS))
            if post_failure:
                raise SroLoginError(post_failure, stage)
            if posted.value.status >= 400:
                raise SroLoginError("unavailable", stage)

            stage = "verify"
            page.wait_for_load_state("domcontentloaded", timeout=timeout_ms(20_000))
            body_text = page.locator("body").inner_text(timeout=timeout_ms(5_000)).casefold()
            if any(marker in body_text for marker in CHALLENGE_MARKERS):
                raise SroLoginError("challenge")
            if AUTH_MARKER not in body_text:
                if posted.value.status == 200 and all(control.count() == 1 for control in controls):
                    raise SroLoginError("rejected")
                raise SroLoginError("changed")

            cookies = context.cookies()
            expected_domain = base.hostname.casefold()
            if not any(
                str(cookie.get("domain", "")).casefold().lstrip(".") == expected_domain
                for cookie in cookies
            ):
                # Credentials were accepted by the page marker, but the cookie
                # domain is not one this adapter can safely persist and reuse.
                raise SroLoginError("changed")
            serialized = json.dumps(context.storage_state(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        # State collection and driver shutdown have no public Playwright timeout.
        # A late result must not establish an office session.
        timeout_ms(1)
        return SroLoginResult(serialized, login.strip())
    except SroLoginError:
        raise
    except (PlaywrightTimeoutError, TimeoutError):
        raise SroLoginError(post_failure or "timeout", stage) from None
    except Exception as exc:
        # Exception messages may contain remote page details. Keep them out of logs,
        # RQ payloads and responses.
        error = SroLoginError(post_failure or "unavailable", stage)
        error.failure_type = type(exc).__name__
        raise error from None
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
