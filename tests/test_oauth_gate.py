"""Focused tests for the v1.2.1 OAuth sign-in gate and COOP header rewrite."""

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
TERMINAL_LINK_RE = re.compile(r"<a\b[^>]*>", re.IGNORECASE)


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


def _assert_has_blank_terminal_link(html: str, expected_href: str) -> None:
    href_re = re.compile(
        rf"""href\s*=\s*["']{re.escape(expected_href)}["']""",
        re.IGNORECASE,
    )
    blank_re = re.compile(r"""target\s*=\s*["']_blank["']""", re.IGNORECASE)
    for match in TERMINAL_LINK_RE.finditer(html):
        tag = match.group(0)
        if href_re.search(tag) and blank_re.search(tag):
            return
    raise AssertionError(
        f'Expected an <a> tag with target="_blank" and href="{expected_href}" in HTML: {html!r}'
    )


def _random_ingress_path(rng: random.Random) -> Tuple[str, str]:
    segments = [
        "".join(rng.choices("abcdefghijklmnopqrstuvwxyz0123456789_-", k=rng.randint(1, 8)))
        for _ in range(rng.randint(1, 4))
    ]
    canonical = "/" + "/".join(segments)
    trail_slash = "/" * rng.randint(0, 3)
    return f"{canonical}{trail_slash}", canonical


def _build_mock_hub(
    get_port: Callable[[], int],
    *,
    session_token: str = "sess-oauth-ok",
    extra_headers: Optional[Dict[str, str]] = None,
    hub_hits: Optional[List[str]] = None,
) -> web.Application:
    app = web.Application()
    html = (
        "<!doctype html><html><head>"
        "<script>"
        'window.__APP_CONFIG__ = {"csrfToken":"placeholder","mode":"hub"};'
        "</script>"
        "</head><body>Hub OK</body></html>"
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
        headers = dict(extra_headers or {})
        return web.Response(text=html, content_type="text/html", headers=headers)

    async def handle_asset(request: web.Request) -> web.Response:
        if hub_hits is not None:
            hub_hits.append(request.raw_path)
        headers = dict(extra_headers or {})
        return web.Response(
            text="console.log('ok');",
            content_type="application/javascript",
            headers=headers,
        )

    app.router.add_post("/auth", handle_auth)
    app.router.add_get("/", handle_index)
    app.router.add_get("/index.html", handle_index)
    app.router.add_get("/app.js", handle_asset)
    return app


def _build_mock_terminal() -> web.Application:
    app = web.Application()

    async def handle_root(_request: web.Request) -> web.Response:
        return web.Response(text="<html><body>Terminal Ready</body></html>", content_type="text/html")

    app.router.add_get("/", handle_root)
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
# Cross-Origin-Opener-Policy Rewrite Tests
# ---------------------------------------------------------------------------


def test_coop_header_rewritten_and_other_headers_preserved(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-coop", encoding="utf-8")
        port_holder = {"port": 0}
        extra_headers = {
            "Cross-Origin-Opener-Policy": "same-origin",
            "X-Custom-Header": "preserve-me",
            "Cache-Control": "no-store",
            "X-Frame-Options": "SAMEORIGIN",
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
                            assert resp.headers.get("X-Custom-Header") == "preserve-me"
                            assert resp.headers.get("Cache-Control") == "no-store"
                            assert resp.headers.get("X-Frame-Options") == "SAMEORIGIN"

    asyncio.run(scenario())


def test_coop_header_fuzz_preserves_arbitrary_non_coop_headers(tmp_path: Path) -> None:
    async def scenario() -> None:
        rng = random.Random(20261223)
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-fuzz", encoding="utf-8")
        port_holder = {"port": 0}
        generated: Dict[str, str] = {}
        for idx in range(12):
            key = f"X-Fuzz-Header-{idx}"
            val = "".join(rng.choices("abcdefghijklmnopqrstuvwxyz0123456789-_.", k=rng.randint(1, 24)))
            generated[key] = val
        coop_headers = {"Cross-Origin-Opener-Policy": "same-origin", **generated}
        hub_app = _build_mock_hub(lambda: port_holder["port"], extra_headers=coop_headers)

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.get(
                        f"http://127.0.0.1:{proxy_server.port}/",
                        headers={"X-Ingress-Path": INGRESS_PREFIX},
                    ) as resp:
                        assert resp.status == 200
                        assert (
                            resp.headers.get("Cross-Origin-Opener-Policy")
                            == "same-origin-allow-popups"
                        )
                        for key, val in generated.items():
                            assert resp.headers.get(key) == val

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# OAuth Sign-In Gate Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("file_content", [None, ""])
def test_oauth_gate_shown_when_token_file_missing_or_empty(
    tmp_path: Path, file_content: Optional[str]
) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-token", encoding="utf-8")
        oauth_file = tmp_path / "oauth-token.json"
        if file_content is not None:
            oauth_file.write_text(file_content, encoding="utf-8")

        hub_hits: List[str] = []
        port_holder = {"port": 0}
        hub_app = _build_mock_hub(lambda: port_holder["port"], hub_hits=hub_hits)
        term_app = _build_mock_terminal()

        async with _running_server(hub_app) as hub_server, _running_server(term_app) as term_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
                terminal_url=f"http://127.0.0.1:{term_server.port}",
                oauth_token_file=str(oauth_file),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.get(
                        f"http://127.0.0.1:{proxy_server.port}/",
                        headers={"X-Ingress-Path": INGRESS_PREFIX},
                    ) as resp:
                        assert resp.status == 200
                        assert resp.headers.get("Content-Type", "").startswith("text/html")
                        body = await resp.text()

        assert '<meta http-equiv="refresh" content="3">' in body
        assert "Sign in to Google Antigravity" in body
        _assert_has_blank_terminal_link(body, f"{INGRESS_PREFIX}/_terminal/")
        assert hub_hits == []

    asyncio.run(scenario())


def test_oauth_gate_ingress_path_fuzz(tmp_path: Path) -> None:
    async def scenario() -> None:
        rng = random.Random(20261224)
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-token", encoding="utf-8")
        missing_oauth = tmp_path / "does-not-exist-oauth.json"

        port_holder = {"port": 0}
        hub_app = _build_mock_hub(lambda: port_holder["port"])
        term_app = _build_mock_terminal()

        async with _running_server(hub_app) as hub_server, _running_server(term_app) as term_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
                terminal_url=f"http://127.0.0.1:{term_server.port}",
                oauth_token_file=str(missing_oauth),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    for _ in range(15):
                        raw_prefix, canonical_prefix = _random_ingress_path(rng)
                        async with client.get(
                            f"http://127.0.0.1:{proxy_server.port}/",
                            headers={"X-Ingress-Path": raw_prefix},
                        ) as resp:
                            assert resp.status == 200
                            body = await resp.text()
                        assert '<meta http-equiv="refresh" content="3">' in body
                        assert "Sign in to Google Antigravity" in body
                        _assert_has_blank_terminal_link(body, f"{canonical_prefix}/_terminal/")

    asyncio.run(scenario())


def test_oauth_gate_skip_auth_gate_query_bypasses_to_hub(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-token", encoding="utf-8")
        missing_oauth = tmp_path / "missing-oauth.json"
        hub_hits: List[str] = []
        port_holder = {"port": 0}
        hub_app = _build_mock_hub(
            lambda: port_holder["port"],
            session_token="sess-bypass-123",
            hub_hits=hub_hits,
        )

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
                oauth_token_file=str(missing_oauth),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.get(
                        f"http://127.0.0.1:{proxy_server.port}/?skip_auth_gate=1",
                        headers={"X-Ingress-Path": INGRESS_PREFIX},
                    ) as resp:
                        assert resp.status == 200
                        body = await resp.text()

        assert "Hub OK" in body
        assert "Sign in to Google Antigravity" not in body
        assert _extract_app_config(body)["csrfToken"] == "sess-bypass-123"
        assert len(hub_hits) == 1

    asyncio.run(scenario())


def test_oauth_gate_bypasses_once_token_file_populated(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-token", encoding="utf-8")
        oauth_file = tmp_path / "oauth-token.json"
        hub_hits: List[str] = []
        port_holder = {"port": 0}
        hub_app = _build_mock_hub(
            lambda: port_holder["port"],
            session_token="sess-authed-456",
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
                    # Gate blocks while missing.
                    async with client.get(
                        f"http://127.0.0.1:{proxy_server.port}/",
                        headers={"X-Ingress-Path": INGRESS_PREFIX},
                    ) as gate_resp:
                        assert gate_resp.status == 200
                        gate_body = await gate_resp.text()
                    assert "Sign in to Google Antigravity" in gate_body
                    assert hub_hits == []

                    # Populate token file -> immediately proxies to Hub with injected csrfToken.
                    oauth_file.write_text('{"access_token":"tok"}', encoding="utf-8")
                    async with client.get(
                        f"http://127.0.0.1:{proxy_server.port}/",
                        headers={"X-Ingress-Path": INGRESS_PREFIX},
                    ) as resp:
                        assert resp.status == 200
                        body = await resp.text()

        assert "Hub OK" in body
        assert "Sign in to Google Antigravity" not in body
        assert _extract_app_config(body)["csrfToken"] == "sess-authed-456"
        assert hub_hits == ["/"]

    asyncio.run(scenario())


@pytest.mark.parametrize("pass_explicit_empty", [False, True])
def test_oauth_gate_disabled_when_oauth_token_file_empty_or_default(
    tmp_path: Path, pass_explicit_empty: bool
) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-token", encoding="utf-8")
        hub_hits: List[str] = []
        port_holder = {"port": 0}
        hub_app = _build_mock_hub(
            lambda: port_holder["port"],
            session_token="sess-default-789",
            hub_hits=hub_hits,
        )

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            if pass_explicit_empty:
                proxy_app = ingress_proxy.create_app(
                    hub_url=f"http://127.0.0.1:{hub_server.port}",
                    token_file=str(token_file),
                    oauth_token_file="",
                )
            else:
                proxy_app = ingress_proxy.create_app(
                    hub_url=f"http://127.0.0.1:{hub_server.port}",
                    token_file=str(token_file),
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
        assert "Sign in to Google Antigravity" not in body
        assert _extract_app_config(body)["csrfToken"] == "sess-default-789"
        assert hub_hits == ["/"]

    asyncio.run(scenario())


def test_terminal_routes_remain_accessible_when_oauth_token_missing(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-token", encoding="utf-8")
        missing_oauth = tmp_path / "missing-oauth.json"
        port_holder = {"port": 0}
        hub_app = _build_mock_hub(lambda: port_holder["port"])
        term_app = _build_mock_terminal()

        async with _running_server(hub_app) as hub_server, _running_server(term_app) as term_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
                terminal_url=f"http://127.0.0.1:{term_server.port}",
                oauth_token_file=str(missing_oauth),
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.get(
                        f"http://127.0.0.1:{proxy_server.port}/_terminal",
                        headers={"X-Ingress-Path": INGRESS_PREFIX},
                        allow_redirects=False,
                    ) as redir:
                        assert redir.status == 302
                        assert redir.headers.get("Location") == f"{INGRESS_PREFIX}/_terminal/"

                    async with client.get(
                        f"http://127.0.0.1:{proxy_server.port}/_terminal/",
                        headers={"X-Ingress-Path": INGRESS_PREFIX},
                    ) as term_resp:
                        assert term_resp.status == 200
                        term_body = await term_resp.text()
                    assert "Terminal Ready" in term_body

    asyncio.run(scenario())
