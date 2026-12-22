"""Proposed tests for the v1.2.2 pure-browser Google OAuth sign-in flow."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import random
import re
import sys
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

try:
    import ingress_proxy
except ModuleNotFoundError:
    for _parent in Path(__file__).resolve().parents:
        _candidate = _parent / "antigravity" / "rootfs"
        if _candidate.is_dir():
            sys.path.insert(0, str(_candidate))
            break
    import ingress_proxy


INGRESS_PREFIX = "/api/hassio_ingress/tok123"
APP_CONFIG_MARKER = "window.__APP_CONFIG__"

LOGIN_RPC = "/exa.language_server_pb.LanguageServerService/Login"
GET_SESSION_RPC = "/exa.language_server_pb.LanguageServerService/GetLoginSession"
SWITCH_MODE_RPC = "/exa.language_server_pb.LanguageServerService/SwitchLoginToAuthCode"
SUBMIT_CODE_RPC = "/exa.language_server_pb.LanguageServerService/SubmitLoginAuthCode"
MODE_LOOPBACK = "LOGIN_SESSION_MODE_LOOPBACK"
MODE_AUTH_CODE = "LOGIN_SESSION_MODE_AUTH_CODE"

BUTTON_RE = re.compile(r"<button\b[^>]*>(.*?)</button>", re.IGNORECASE | re.DOTALL)
INPUT_RE = re.compile(r"<input\b[^>]*>", re.IGNORECASE)


def _extract_app_config(html: str) -> Dict[str, Any]:
    marker_idx = html.find(APP_CONFIG_MARKER)
    assert marker_idx != -1, f"{APP_CONFIG_MARKER} not found in HTML"
    brace_start = html.find("{", marker_idx)
    assert brace_start != -1, f"opening brace for {APP_CONFIG_MARKER} not found"

    depth = 0
    in_string = False
    escaped = False
    for idx in range(brace_start, len(html)):
        ch = html[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[brace_start : idx + 1])
    raise AssertionError(f"unterminated object for {APP_CONFIG_MARKER}")


def _random_ingress_path(rng: random.Random) -> Tuple[str, str]:
    segments = [
        "".join(rng.choices("abcdefghijklmnopqrstuvwxyz0123456789_-", k=rng.randint(1, 8)))
        for _ in range(rng.randint(1, 4))
    ]
    canonical = "/" + "/".join(segments)
    trail_slash = "/" * rng.randint(0, 3)
    return f"{canonical}{trail_slash}", canonical


def _random_token(rng: random.Random, min_len: int = 8, max_len: int = 24) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
    return "".join(rng.choices(alphabet, k=rng.randint(min_len, max_len)))


def _assert_signin_html_elements(html: str) -> None:
    button_texts = [m.group(1).strip().lower() for m in BUTTON_RE.finditer(html)]
    assert any("copy link" in text for text in button_texts), (
        f"Expected a Copy Link button in HTML, found buttons: {button_texts!r}"
    )
    assert any("submit" in text for text in button_texts), (
        f"Expected a Submit button in HTML, found buttons: {button_texts!r}"
    )
    inputs = [m.group(0) for m in INPUT_RE.finditer(html)]
    assert inputs, "Expected an <input> element for pasting the authorization code"
    assert any("text" in tag.lower() for tag in inputs), (
        f"Expected a text input for pasting the authorization code, found: {inputs!r}"
    )


def _build_mock_hub(
    get_port: Callable[[], int],
    *,
    session_token: str = "sess-browser-ok",
    extra_headers: Optional[Dict[str, str]] = None,
    hub_hits: Optional[List[str]] = None,
    rpc_log: Optional[List[Dict[str, Any]]] = None,
    on_get_session: Optional[Callable[[web.Request, int], Tuple[int, Dict[str, Any]]]] = None,
    on_login: Optional[Callable[[web.Request, Dict[str, Any]], Tuple[int, Dict[str, Any]]]] = None,
    on_switch: Optional[Callable[[web.Request, Dict[str, Any]], Tuple[int, Dict[str, Any]]]] = None,
    on_submit: Optional[Callable[[web.Request, Dict[str, Any]], Tuple[int, Dict[str, Any]]]] = None,
) -> web.Application:
    app = web.Application()
    html = (
        "<!doctype html><html><head>"
        "<script>"
        'window.__APP_CONFIG__ = {"csrfToken":"placeholder","mode":"hub"};'
        "</script>"
        "</head><body>Hub OK</body></html>"
    )
    get_session_count = 0

    def _record(path: str, request: web.Request, payload: Any) -> None:
        if rpc_log is not None:
            rpc_log.append(
                {
                    "path": path,
                    "host": request.headers.get("Host"),
                    "origin": request.headers.get("Origin"),
                    "csrf": request.headers.get("x-codeium-csrf-token"),
                    "payload": payload,
                }
            )

    async def handle_auth(request: web.Request) -> web.Response:
        port = get_port()
        if request.headers.get("Host") != f"localhost:{port}":
            return web.Response(status=401, text="Unauthorized Host")
        payload = await request.json()
        if payload.get("bootstrapToken"):
            return web.json_response({"sessionToken": session_token})
        return web.json_response({"error": "missing bootstrap"}, status=401)

    async def handle_index(request: web.Request) -> web.Response:
        if hub_hits is not None:
            hub_hits.append(request.raw_path)
        return web.Response(
            text=html,
            content_type="text/html",
            headers=dict(extra_headers or {}),
        )

    async def handle_asset(request: web.Request) -> web.Response:
        if hub_hits is not None:
            hub_hits.append(request.raw_path)
        return web.Response(
            text="console.log('ok');",
            content_type="application/javascript",
            headers=dict(extra_headers or {}),
        )

    async def handle_login(request: web.Request) -> web.Response:
        raw = await request.read()
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        _record(LOGIN_RPC, request, payload)
        if on_login is not None:
            status, body = on_login(request, payload)
            return web.json_response(body, status=status)
        return web.json_response({"ok": True})

    async def handle_get_session(request: web.Request) -> web.Response:
        nonlocal get_session_count
        get_session_count += 1
        raw = await request.read()
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        _record(GET_SESSION_RPC, request, payload)
        if on_get_session is not None:
            status, body = on_get_session(request, get_session_count)
            return web.json_response(body, status=status)
        return web.json_response({"active": False})

    async def handle_switch(request: web.Request) -> web.Response:
        raw = await request.read()
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        _record(SWITCH_MODE_RPC, request, payload)
        if on_switch is not None:
            status, body = on_switch(request, payload)
            return web.json_response(body, status=status)
        return web.json_response(
            {
                "active": True,
                "mode": MODE_AUTH_CODE,
                "authUrl": "https://accounts.google.com/o/oauth2/v2/auth?state=default",
            }
        )

    async def handle_submit(request: web.Request) -> web.Response:
        raw = await request.read()
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        _record(SUBMIT_CODE_RPC, request, payload)
        if on_submit is not None:
            status, body = on_submit(request, payload)
            return web.json_response(body, status=status)
        return web.json_response({"ok": True})

    app.router.add_post("/auth", handle_auth)
    app.router.add_get("/", handle_index)
    app.router.add_get("/app.js", handle_asset)
    app.router.add_post(LOGIN_RPC, handle_login)
    app.router.add_post(GET_SESSION_RPC, handle_get_session)
    app.router.add_post(SWITCH_MODE_RPC, handle_switch)
    app.router.add_post(SUBMIT_CODE_RPC, handle_submit)
    return app


@asynccontextmanager
async def _running_server(app: web.Application) -> AsyncIterator[TestServer]:
    server = TestServer(app)
    await server.start_server()
    try:
        yield server
    finally:
        await server.close()


# ---------------------------------------------------------------------------
# 1. Cross-Origin-Opener-Policy Header Rewrite
# ---------------------------------------------------------------------------


def test_coop_same_origin_rewritten_and_non_coop_headers_preserved(tmp_path: Path) -> None:
    async def scenario() -> None:
        rng = random.Random(20261222)
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-coop", encoding="utf-8")
        port_holder = {"port": 0}
        generated: Dict[str, str] = {
            f"X-Fuzz-Header-{idx}": _random_token(rng, 4, 20) for idx in range(10)
        }
        extra_headers = {
            "Cross-Origin-Opener-Policy": "same-origin",
            "Cache-Control": "no-store",
            "X-Frame-Options": "SAMEORIGIN",
            **generated,
        }
        hub_app = _build_mock_hub(lambda: port_holder["port"], extra_headers=extra_headers)

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    for path in ("/", "/app.js"):
                        async with client.get(
                            f"http://127.0.0.1:{proxy_server.port}{path}",
                            headers={"X-Ingress-Path": INGRESS_PREFIX},
                        ) as resp:
                            assert resp.status == 200
                            assert (
                                resp.headers.get("Cross-Origin-Opener-Policy")
                                == "same-origin-allow-popups"
                            )
                            assert resp.headers.get("Cache-Control") == "no-store"
                            assert resp.headers.get("X-Frame-Options") == "SAMEORIGIN"
                            for key, val in generated.items():
                                assert resp.headers.get(key) == val

    asyncio.run(scenario())


@pytest.mark.parametrize("coop_value", ["unsafe-none", "same-origin-allow-popups"])
def test_coop_non_same_origin_values_preserved(tmp_path: Path, coop_value: str) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-coop-keep", encoding="utf-8")
        port_holder = {"port": 0}
        hub_app = _build_mock_hub(
            lambda: port_holder["port"],
            extra_headers={"Cross-Origin-Opener-Policy": coop_value},
        )

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.get(f"http://127.0.0.1:{proxy_server.port}/app.js") as resp:
                        assert resp.status == 200
                        assert resp.headers.get("Cross-Origin-Opener-Policy") == coop_value

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 2. GET /_signin and GET /_signin/
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("signin_path", ["/_signin", "/_signin/"])
def test_signin_page_returns_html_with_copy_button_and_code_form(
    tmp_path: Path, signin_path: str
) -> None:
    async def scenario() -> None:
        rng = random.Random(20261223)
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-signin-page", encoding="utf-8")
        port_holder = {"port": 0}
        hub_app = _build_mock_hub(lambda: port_holder["port"])

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    # Without X-Ingress-Path
                    async with client.get(
                        f"http://127.0.0.1:{proxy_server.port}{signin_path}"
                    ) as resp:
                        assert resp.status == 200
                        assert resp.headers.get("Content-Type", "").startswith("text/html")
                        body = await resp.text()
                    _assert_signin_html_elements(body)

                    # With fuzzed X-Ingress-Path variants (including trailing slashes)
                    for _ in range(8):
                        raw_prefix, canonical_prefix = _random_ingress_path(rng)
                        async with client.get(
                            f"http://127.0.0.1:{proxy_server.port}{signin_path}",
                            headers={"X-Ingress-Path": raw_prefix},
                        ) as resp:
                            assert resp.status == 200
                            assert resp.headers.get("Content-Type", "").startswith("text/html")
                            body = await resp.text()
                        _assert_signin_html_elements(body)
                        assert f"{canonical_prefix}/_signin/" in body
                        assert f'href="{canonical_prefix}/"' in body or f"href='{canonical_prefix}/'" in body

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3. POST /_signin/start
# ---------------------------------------------------------------------------


def test_signin_start_triggers_login_polls_and_switches_to_auth_code(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-start", encoding="utf-8")
        port_holder = {"port": 0}
        rpc_log: List[Dict[str, Any]] = []
        state = {"logged_in": False, "poll_after_login": 0}
        expected_url = "https://accounts.google.com/o/oauth2/v2/auth?client_id=abc&state=xyz"

        def on_login(_req: web.Request, _payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
            state["logged_in"] = True
            return 200, {"ok": True}

        def on_get_session(_req: web.Request, _count: int) -> Tuple[int, Dict[str, Any]]:
            if not state["logged_in"]:
                return 200, {"active": False}
            state["poll_after_login"] += 1
            if state["poll_after_login"] < 2:
                return 200, {"active": False}
            return 200, {"active": True, "mode": MODE_LOOPBACK}

        def on_switch(_req: web.Request, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
            assert payload == {"openBrowser": False}
            return 200, {"active": True, "mode": MODE_AUTH_CODE, "authUrl": expected_url}

        hub_app = _build_mock_hub(
            lambda: port_holder["port"],
            session_token="sess-start-token",
            rpc_log=rpc_log,
            on_login=on_login,
            on_get_session=on_get_session,
            on_switch=on_switch,
        )

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        f"http://127.0.0.1:{proxy_server.port}/_signin/start",
                        json={},
                    ) as resp:
                        assert resp.status == 200
                        data = await resp.json()

        assert data == {"authUrl": expected_url, "mode": MODE_AUTH_CODE}
        paths = [entry["path"] for entry in rpc_log]
        assert paths[0] == GET_SESSION_RPC
        assert LOGIN_RPC in paths
        assert paths[-1] == SWITCH_MODE_RPC
        switch_entry = rpc_log[-1]
        assert switch_entry["payload"] == {"openBrowser": False}
        assert switch_entry["csrf"] == "sess-start-token"
        assert switch_entry["host"] == f"localhost:{port_holder['port']}"

    asyncio.run(scenario())


def test_signin_start_reuses_active_session_without_restarting_login(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-reuse", encoding="utf-8")
        port_holder = {"port": 0}
        rpc_log: List[Dict[str, Any]] = []
        auth_url = "https://accounts.google.com/o/oauth2/v2/auth?state=already-auth-code"

        def on_get_session(_req: web.Request, _count: int) -> Tuple[int, Dict[str, Any]]:
            return 200, {"active": True, "mode": MODE_AUTH_CODE, "authUrl": auth_url}

        hub_app = _build_mock_hub(
            lambda: port_holder["port"],
            rpc_log=rpc_log,
            on_get_session=on_get_session,
        )

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        f"http://127.0.0.1:{proxy_server.port}/_signin/start",
                        json={},
                    ) as resp:
                        assert resp.status == 200
                        data = await resp.json()

        assert data == {"authUrl": auth_url, "mode": MODE_AUTH_CODE}
        paths = [entry["path"] for entry in rpc_log]
        assert paths == [GET_SESSION_RPC]

    asyncio.run(scenario())


def test_signin_start_returns_502_when_hub_missing_auth_url(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-no-url", encoding="utf-8")
        port_holder = {"port": 0}

        def on_get_session(_req: web.Request, _count: int) -> Tuple[int, Dict[str, Any]]:
            return 200, {"active": True, "mode": MODE_LOOPBACK}

        def on_switch(_req: web.Request, _payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
            return 200, {"active": True, "mode": MODE_AUTH_CODE}

        hub_app = _build_mock_hub(
            lambda: port_holder["port"],
            on_get_session=on_get_session,
            on_switch=on_switch,
        )

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        f"http://127.0.0.1:{proxy_server.port}/_signin/start",
                        json={},
                    ) as resp:
                        assert resp.status == 502
                        data = await resp.json()
        assert "error" in data

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 4. POST /_signin/submit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_body",
    [
        b"not-json",
        b"[]",
        b'"just-a-string"',
        b"{}",
        b'{"code": ""}',
        b'{"code": "   \\t\\n  "}',
        b'{"code": null}',
        b'{"code": 12345}',
        b'{"code": ["abc"]}',
    ],
)
def test_signin_submit_rejects_invalid_or_empty_code_with_400(
    tmp_path: Path, raw_body: bytes
) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-submit-bad", encoding="utf-8")
        port_holder = {"port": 0}
        rpc_log: List[Dict[str, Any]] = []
        hub_app = _build_mock_hub(lambda: port_holder["port"], rpc_log=rpc_log)

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        f"http://127.0.0.1:{proxy_server.port}/_signin/submit",
                        data=raw_body,
                        headers={"Content-Type": "application/json"},
                    ) as resp:
                        assert resp.status == 400
                        data = await resp.json()
                        assert "error" in data

        assert rpc_log == []

    asyncio.run(scenario())


def test_signin_submit_forwards_trimmed_code_fuzz(tmp_path: Path) -> None:
    async def scenario() -> None:
        rng = random.Random(20261224)
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-submit-ok", encoding="utf-8")
        port_holder = {"port": 0}
        rpc_log: List[Dict[str, Any]] = []

        def on_submit(_req: web.Request, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
            return 200, {"accepted": True, "echo": payload["code"]}

        hub_app = _build_mock_hub(
            lambda: port_holder["port"],
            session_token="sess-submit-token",
            rpc_log=rpc_log,
            on_submit=on_submit,
        )

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    for _ in range(10):
                        code = f"4/{_random_token(rng, 10, 28)}"
                        pad_left = " " * rng.randint(0, 3)
                        pad_right = rng.choice(["", " ", "\n", " \t"])
                        async with client.post(
                            f"http://127.0.0.1:{proxy_server.port}/_signin/submit",
                            json={"code": f"{pad_left}{code}{pad_right}"},
                        ) as resp:
                            assert resp.status == 200
                            data = await resp.json()
                        assert data == {"accepted": True, "echo": code}

        assert len(rpc_log) == 10
        assert all(entry["path"] == SUBMIT_CODE_RPC for entry in rpc_log)
        assert all(entry["csrf"] == "sess-submit-token" for entry in rpc_log)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 5. Proxied Login RPC auto-switches loopback -> authCode in background
# ---------------------------------------------------------------------------


def test_proxied_login_rpc_auto_switches_loopback_to_auth_code(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-auto-switch", encoding="utf-8")
        port_holder = {"port": 0}
        rpc_log: List[Dict[str, Any]] = []
        switch_called = asyncio.Event()

        def on_get_session(_req: web.Request, count: int) -> Tuple[int, Dict[str, Any]]:
            if count == 1:
                return 200, {"active": False}
            return 200, {"active": True, "mode": MODE_LOOPBACK}

        def on_switch(_req: web.Request, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
            switch_called.set()
            return 200, {
                "active": True,
                "mode": MODE_AUTH_CODE,
                "authUrl": "https://accounts.google.com/o/oauth2/v2/auth?auto=1",
                "gotPayload": payload,
            }

        hub_app = _build_mock_hub(
            lambda: port_holder["port"],
            session_token="sess-auto-token",
            rpc_log=rpc_log,
            on_get_session=on_get_session,
            on_switch=on_switch,
        )

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        f"http://127.0.0.1:{proxy_server.port}{LOGIN_RPC}",
                        json={},
                        headers={"X-Ingress-Path": INGRESS_PREFIX},
                    ) as resp:
                        assert resp.status == 200
                    await asyncio.wait_for(switch_called.wait(), timeout=5.0)

        switch_entries = [entry for entry in rpc_log if entry["path"] == SWITCH_MODE_RPC]
        assert len(switch_entries) == 1
        assert switch_entries[0]["payload"] == {"openBrowser": False}
        assert switch_entries[0]["csrf"] == "sess-auto-token"

    asyncio.run(scenario())


def test_proxied_login_rpc_does_not_switch_when_already_auth_code(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-already-auth-code", encoding="utf-8")
        port_holder = {"port": 0}
        rpc_log: List[Dict[str, Any]] = []
        session_checked = asyncio.Event()

        def on_get_session(_req: web.Request, _count: int) -> Tuple[int, Dict[str, Any]]:
            session_checked.set()
            return 200, {"active": True, "mode": MODE_AUTH_CODE}

        hub_app = _build_mock_hub(
            lambda: port_holder["port"],
            rpc_log=rpc_log,
            on_get_session=on_get_session,
        )

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        f"http://127.0.0.1:{proxy_server.port}{LOGIN_RPC}",
                        json={},
                    ) as resp:
                        assert resp.status == 200
                    await asyncio.wait_for(session_checked.wait(), timeout=5.0)
                    pending = list(proxy_app["login_tasks"])
                    if pending:
                        await asyncio.wait_for(
                            asyncio.gather(*pending, return_exceptions=True),
                            timeout=5.0,
                        )

        assert not any(entry["path"] == SWITCH_MODE_RPC for entry in rpc_log)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 6. Legacy oauth_token_file parameter does not block GET /
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("token_file_state", ["missing", "empty"])
def test_legacy_oauth_token_file_param_accepted_without_blocking_root(
    tmp_path: Path, token_file_state: str
) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-legacy", encoding="utf-8")
        oauth_file = tmp_path / "legacy-oauth.json"
        if token_file_state == "empty":
            oauth_file.write_text("", encoding="utf-8")

        hub_hits: List[str] = []
        port_holder = {"port": 0}
        hub_app = _build_mock_hub(
            lambda: port_holder["port"],
            session_token="sess-legacy-ok",
            hub_hits=hub_hits,
        )

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
                oauth_token_file=str(oauth_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.get(
                        f"http://127.0.0.1:{proxy_server.port}/",
                        headers={"X-Ingress-Path": INGRESS_PREFIX},
                    ) as resp:
                        assert resp.status == 200
                        body = await resp.text()

        assert "Hub OK" in body
        assert _extract_app_config(body)["csrfToken"] == "sess-legacy-ok"
        assert hub_hits == ["/"]

    asyncio.run(scenario())
