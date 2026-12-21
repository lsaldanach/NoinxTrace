"""Seed two traces on the local Compose stack using synthetic tools and a fake model."""

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from getpass import GetPassWarning, getpass
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
from types import SimpleNamespace
from uuid import UUID
from warnings import catch_warnings, simplefilter

from noinxtrace import BatchExporter, ExporterConfig, HttpTransport, init, observe
from noinxtrace.capture import CapturePolicy
from noinxtrace.wrappers.openai import wrap_openai

API_HOST = "127.0.0.1"
API_PORT = 8000
DASHBOARD_ORIGIN = "http://127.0.0.1:3000"
PROJECT_NAME = "Local traces"
PRIVATE_MARKER = "synthetic-private-marker"
REPLY = "Synthetic record found."
SPAN_COUNT = 10
EXPORT_CONFIG = ExporterConfig(
    request_timeout=2, delivery_deadline=6, max_attempts=3, flush_at_exit=False
)


class DemoToolError(Exception):
    """The intentional local validation failure."""


@observe("demo.read_record", kind="tool")
async def read_record() -> str:
    await asyncio.sleep(0.01)
    return "sample-record"


@observe("demo.lookup", kind="tool")
async def lookup() -> str:
    await asyncio.sleep(0.01)
    return await read_record()


async def fake_completion(*, model, messages):
    await asyncio.sleep(0.01)
    return {"choices": [{"message": {"role": "assistant", "content": REPLY}}]}


@observe("demo.validate", kind="tool")
async def validate(reply: str, *, fail: bool) -> str:
    await asyncio.sleep(0.01)
    if fail:
        raise DemoToolError(PRIVATE_MARKER)
    return reply


@observe("demo.agent", kind="agent")
async def agent(*, fail: bool = False) -> str:
    await asyncio.sleep(0.01)
    record = await lookup()
    fake = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=fake_completion,
            )
        )
    )
    # Capture is enabled here solely to show both redaction stages on fake data.
    model = wrap_openai(
        fake, policy=CapturePolicy(capture_input=True, capture_output=True)
    )
    response = await model.chat.completions.create(
        model="demo-fake-model",
        messages=[
            {"role": "user", "content": f"Check {record}. token={PRIVATE_MARKER}"}
        ],
    )
    return await validate(response["choices"][0]["message"]["content"], fail=fail)


async def run_traces() -> None:
    await agent()
    try:
        await agent(fail=True)
    except DemoToolError:
        pass


def export_traces(transport):
    exporter = BatchExporter(transport, config=EXPORT_CONFIG)
    init(exporter)
    try:
        asyncio.run(run_traces())
    finally:
        result = exporter.shutdown(timeout=8)
        init()
    return result


class SeedError(Exception):
    """A content-free error suitable for the local terminal."""


def local_request(method, path, expected, *, headers=None, payload=None):
    # Direct loopback HTTP, with no ambient proxies or redirect following.
    connection = HTTPConnection(API_HOST, API_PORT, timeout=5)
    try:
        request_headers = {"Origin": DASHBOARD_ORIGIN, **(headers or {})}
        body = None
        if payload is not None:
            body = json.dumps(payload)
            request_headers["Content-Type"] = "application/json"
        connection.request(method, path, body, request_headers)
        with connection.getresponse() as response:
            if response.status != expected:
                raise SeedError(
                    f"Local API returned HTTP {response.status} during {method}."
                )
            if expected == 204:
                return b"", ""
            data = response.read(65_537)
            if len(data) > 65_536:
                raise SeedError("Local API response exceeded the demo limit.")
            return data, response.getheader("Set-Cookie", "")
    finally:
        connection.close()


def seed_local(username: str, password: str):
    ready, _ = local_request("GET", "/readyz", 200)
    if ready != b"ready":
        raise SeedError(
            "The local listener did not return the expected readiness response."
        )
    session_body, cookie_header = local_request(
        "POST", "/v1/session", 200, payload={"username": username, "password": password}
    )
    session = json.loads(session_body)
    cookie = SimpleCookie(cookie_header)["noinxtrace_session"]
    headers = {
        "Cookie": cookie.OutputString(attrs=[]),
        "X-CSRF-Token": session["csrf_token"],
    }
    try:
        projects = [
            project
            for project in session["memberships"]
            if project["name"] == PROJECT_NAME and project["role"] == "admin"
        ]
        if len(projects) != 1:
            raise SeedError(
                f"Sign in as an administrator of exactly one '{PROJECT_NAME}' project."
            )
        project_id = UUID(projects[0]["project_id"])
        path = f"/v1/projects/{project_id}/ingest-keys"
        expiry = datetime.now(timezone.utc) + timedelta(minutes=5)
        issued_body, _ = local_request(
            "POST",
            path,
            201,
            headers=headers,
            payload={"expires_at": expiry.isoformat()},
        )
        issued = json.loads(issued_body)
        try:
            result = export_traces(
                HttpTransport(f"http://{API_HOST}:{API_PORT}", issued["key"])
            )
            if result.acked_spans != SPAN_COUNT:
                raise SeedError(
                    f"Expected {SPAN_COUNT} acknowledged spans, got {result.acked_spans}. "
                    "The dashboard may contain partial data."
                )
            return result
        finally:
            local_request(
                "POST", f"{path}/{issued['public_id']}/revoke", 200, headers=headers
            )
    finally:
        local_request("DELETE", "/v1/session", 204, headers=headers)


def main() -> None:
    if not sys.stdin.isatty():
        raise SystemExit("Run make seed in a private interactive terminal.")
    username = input("Local administrator [local-admin]: ").strip() or "local-admin"
    try:
        with catch_warnings():
            simplefilter("error", GetPassWarning)
            password = getpass("Local administrator password: ")
        result = seed_local(username, password)
    except GetPassWarning:
        raise SystemExit("A terminal with hidden password input is required.") from None
    except SeedError as error:
        raise SystemExit(str(error)) from None
    except (OSError, HTTPException, CookieError, ValueError, KeyError, TypeError):
        raise SystemExit("Could not seed traces on the local Compose API.") from None
    print(f"Seeded two demo traces ({result.acked_spans} acknowledged spans).")


if __name__ == "__main__":
    main()
