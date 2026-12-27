"""Signed-in HTTP access to the local API for the host commands.

It accepts literal loopback addresses only, ignores proxy settings, follows no
redirect and bounds every response. Errors carry no request or response content.
"""

import getpass
import json
import re
import sys
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
from ipaddress import ip_address

DEFAULT_URL = "http://127.0.0.1:8000"
ORIGIN = "http://127.0.0.1:3000"
SESSION = "/v1/session"
COOKIE = "noinxtrace_session"
MAX_RESPONSE = 1_048_576
HEADER_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")


class CommandError(Exception):
    """A safe terminal error without request or response content."""


class ApiError(CommandError):
    def __init__(self, status: int, *, retryable: bool):
        super().__init__(f"Local API returned HTTP {status}.")
        self.status = status
        self.retryable = retryable


def api_target(url: str) -> tuple[str, int]:
    # Parse only an HTTP authority. No DNS names, userinfo, escapes or suffixes.
    match = re.fullmatch(r"http://(\[[0-9a-fA-F:]+\]|[0-9.]+)(?::([0-9]{1,5}))?", url)
    if match:
        host = match[1].strip("[]")
        port = int(match[2] or "80")
        try:
            if ip_address(host).is_loopback and 1 <= port <= 65535:
                return host, port
        except ValueError:
            pass
    raise CommandError("Use an HTTP URL with a literal loopback address and no path.")


def response_object(raw: bytes) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise CommandError("Invalid JSON from the local API.") from None
    if not isinstance(value, dict):
        raise CommandError("Expected a JSON object from the local API.")
    return value


class LocalApi:
    def __init__(self, target: tuple[str, int]):
        self.target = target
        self.headers: dict[str, str] = {}

    def request(
        self,
        method: str,
        path: str,
        expected: int,
        payload: dict | bytes | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> dict:
        # A direct connection ignores proxy settings and never follows a redirect.
        connection = HTTPConnection(*self.target, timeout=5)
        sent = {"Origin": ORIGIN, **self.headers, **(headers or {})}
        body = None
        if payload is not None:
            sent["Content-Type"] = "application/json"
            # Bytes are an already encoded JSON document.
            body = payload if isinstance(payload, bytes) else json.dumps(payload)
        try:
            connection.request(method, path, body, sent)
            with connection.getresponse() as response:
                if response.status != expected:
                    raise ApiError(
                        response.status,
                        retryable=bool(response.getheader("Retry-After")),
                    )
                if method == "POST" and path == SESSION:
                    cookie = SimpleCookie(response.headers.get("Set-Cookie", "")).get(
                        COOKIE
                    )
                    if cookie is None or not HEADER_TOKEN.fullmatch(cookie.value):
                        raise CommandError(
                            "The API did not return a usable session cookie."
                        )
                    self.headers["Cookie"] = f"{COOKIE}={cookie.value}"
                if expected == 204:
                    return {}
                raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise CommandError(
                        "The local API response exceeded the size limit."
                    )
                return response_object(raw)
        except (OSError, HTTPException, CookieError):
            raise CommandError("Could not complete the local API request.") from None
        finally:
            connection.close()

    def set_csrf(self, session: dict) -> None:
        token = session.get("csrf_token")
        if not isinstance(token, str) or not HEADER_TOKEN.fullmatch(token):
            raise CommandError("The API did not return a usable CSRF token.")
        self.headers["X-CSRF-Token"] = token

    def logout(self) -> None:
        if "Cookie" not in self.headers:
            return
        try:
            if "X-CSRF-Token" not in self.headers:
                self.set_csrf(self.request("GET", SESSION, 200))
            self.request("DELETE", SESSION, 204)
        except ApiError as error:
            if error.status != 401:
                raise CommandError("Could not confirm local session logout.") from None
        except CommandError:
            raise CommandError("Could not confirm local session logout.") from None
        finally:
            self.headers.clear()


def credentials() -> dict[str, str]:
    if not all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
        raise CommandError("Run this command in an interactive terminal.")
    username = input("Administrator username: ").strip()
    with warnings.catch_warnings():
        # getpass would otherwise fall back to echoing a password on some terminals.
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            password = getpass.getpass("Administrator password: ")
        except getpass.GetPassWarning:
            raise CommandError("This terminal cannot hide password entry.") from None
    if not 1 <= len(username) <= 256 or not 1 <= len(password) <= 1024:
        raise CommandError("Enter a valid username and password.")
    return {"username": username, "password": password}


def sign_in(api: LocalApi) -> dict:
    try:
        return api.request("POST", SESSION, 200, credentials())
    except ApiError as error:
        reason = {
            401: "The username or password was incorrect.",
            429: "Too many sign-in attempts. Try again later.",
        }.get(error.status)
        if reason is None:
            raise
        raise CommandError(f"{error} {reason}") from None


@contextmanager
def signed_in(api: LocalApi) -> Iterator[dict]:
    """Sign in at the prompts and always end the session.

    A logout failure is raised after a successful command and only printed
    after a failed one, so it never hides the first error.
    """
    failed = False
    try:
        session = sign_in(api)
        api.set_csrf(session)
        yield session
    except (CommandError, EOFError, KeyboardInterrupt):
        failed = True
        raise
    finally:
        try:
            api.logout()
        except CommandError as error:
            if not failed:
                raise
            print(error, file=sys.stderr)
