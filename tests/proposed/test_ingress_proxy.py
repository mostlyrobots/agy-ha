"""Independent property-based and live aiohttp integration tests for ingress_proxy."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import gzip
import json
from pathlib import Path
import random
import re
import socket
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
EMPTY_CATCH_RE = re.compile(r"catch\s*(?:\([^)]*\))?\s*\{\s*\}")
SHIM_MARKER = "window.__AGY_INGRESS_SHIM__"
APP_CONFIG_MARKER = "window.__APP_CONFIG__"


def _find_unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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


def _extract_shim_script(html: str) -> str:
    idx = html.find(SHIM_MARKER)
    assert idx != -1, "injected ingress shim marker not found"
    start = html.rfind("<script", 0, idx)
    assert start != -1, "opening <script> tag for shim not found"
    end = html.find("</script>", idx)
    assert end != -1, "closing </script> tag for shim not found"
    return html[start : end + len("</script>")]


def _random_token(rng: random.Random, *, allow_special: bool = True) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_."
    if allow_special:
        specials = ['"', "\\", "'", " ", "/", ":", ";", "{", "}", "é", "日", "🔑", "\t", "\n"]
    else:
        specials = []
    length = rng.randint(1, 24)
    chars: List[str] = []
    for _ in range(length):
        if specials and rng.random() < 0.35:
            chars.append(rng.choice(specials))
        else:
            chars.append(rng.choice(alphabet))
    return "".join(chars)


def _random_ingress_path(rng: random.Random) -> Tuple[str, str]:
    segments = [
        "".join(rng.choices("abcdefghijklmnopqrstuvwxyz0123456789_-", k=rng.randint(1, 8)))
        for _ in range(rng.randint(1, 4))
    ]
    canonical = "/" + "/".join(segments)
    lead_ws = rng.choice(["", " ", "  ", "\t", "\n"])
    lead_slash = rng.choice(["", "/"])
    trail_slash = "/" * rng.randint(0, 5)
    trail_ws = rng.choice(["", " ", "  ", "\t", "\r\n"])
    raw = f"{lead_ws}{lead_slash}{'/'.join(segments)}{trail_slash}{trail_ws}"
    return raw, canonical


def _assert_no_empty_catch(js_source: str) -> None:
    match = EMPTY_CATCH_RE.search(js_source)
    assert match is None, f"empty catch block found in shim: {match.group(0)!r}"


@asynccontextmanager
async def _running_server(app: web.Application) -> AsyncIterator[TestServer]:
    server = TestServer(app)
    await server.start_server()
    try:
        yield server
    finally:
        await server.close()


@asynccontextmanager
async def _running_stack(
    hub_app: web.Application,
    token_file: Path,
    terminal_app: Optional[web.Application] = None,
    *,
    disable_terminal: bool = False,
) -> AsyncIterator[Tuple[TestServer, TestServer, Optional[TestServer]]]:
    async with _running_server(hub_app) as hub_server:
        hub_url = f"http://127.0.0.1:{hub_server.port}"
        if terminal_app is not None:
            async with _running_server(terminal_app) as term_server:
                term_url = "" if disable_terminal else f"http://127.0.0.1:{term_server.port}"
                proxy_app = ingress_proxy.create_app(
                    hub_url=hub_url,
                    token_file=str(token_file),
                    terminal_url=term_url,
                )
                async with _running_server(proxy_app) as proxy_server:
                    yield proxy_server, hub_server, term_server
        else:
            term_url = "" if disable_terminal else ""
            proxy_app = ingress_proxy.create_app(
                hub_url=hub_url,
                token_file=str(token_file),
                terminal_url=term_url,
            )
            async with _running_server(proxy_app) as proxy_server:
                yield proxy_server, hub_server, None


def _strict_hub_guard(
    request: web.Request,
    *,
    expected_host: str,
    expected_origin: str,
) -> Optional[web.Response]:
    if request.headers.get("Host") != expected_host:
        return web.Response(status=401, text="Unauthorized Host (Localhost only)")
    is_ws = request.headers.get("Upgrade", "").lower() == "websocket"
    must_check_origin = (
        "Origin" in request.headers
        or request.method not in ("GET", "HEAD", "OPTIONS")
        or is_ws
    )
    if must_check_origin and request.headers.get("Origin") != expected_origin:
        return web.Response(status=403, text="Forbidden Origin")
    return None


def _build_strict_hub_app(
    get_port: Callable[[], int],
    *,
    token_map: Dict[str, str],
    auth_calls: Optional[List[str]] = None,
    html_body: Optional[str] = None,
    recorded_headers: Optional[List[Dict[str, str]]] = None,
) -> web.Application:
    app = web.Application(client_max_size=16 * 1024 * 1024)

    def _guard(request: web.Request) -> Optional[web.Response]:
        port = get_port()
        return _strict_hub_guard(
            request,
            expected_host=f"localhost:{port}",
            expected_origin=f"http://localhost:{port}",
        )

    async def handle_auth(request: web.Request) -> web.Response:
        denied = _guard(request)
        if denied is not None:
            return denied
        payload = await request.json()
        bootstrap = str(payload.get("bootstrapToken", ""))
        if auth_calls is not None:
            auth_calls.append(bootstrap)
        session_tok = token_map.get(bootstrap)
        if not session_tok:
            return web.json_response({"error": "invalid token"}, status=401)
        return web.json_response({"sessionToken": session_tok})

    default_html = (
        "<!doctype html>"
        '<html><head lang="en">'
        '<script src="/early.js"></script>'
        "<script>"
        'window.__APP_CONFIG__ = {"csrfToken":"placeholder","mode":"hub"};'
        "</script>"
        "<link rel=\"stylesheet\" href='/assets/app.css'>"
        '<script src="//cdn.example.com/lib.js"></script>'
        '<link rel="icon" href="https://example.com/icon.png">'
        "</head><body>"
        '<img src="/logo.png" alt="logo">'
        '<img src="data:image/png;base64,AA==" alt="inline">'
        '<a href="/workspace">go</a>'
        "</body></html>"
    )

    async def handle_index(request: web.Request) -> web.Response:
        denied = _guard(request)
        if denied is not None:
            return denied
        if recorded_headers is not None:
            recorded_headers.append(dict(request.headers))
        return web.Response(
            text=html_body if html_body is not None else default_html,
            content_type="text/html",
        )

    app.router.add_post("/auth", handle_auth)
    app.router.add_get("/", handle_index)
    app.router.add_get("/index.html", handle_index)
    return app


# ---------------------------------------------------------------------------
# Property / Fuzz Tests: normalize_ingress_path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        ("/", ""),
        ("///", ""),
        ("   ", ""),
        ("  /  ", ""),
        ("\t///\n", ""),
        ("/api/hassio_ingress/abc", "/api/hassio_ingress/abc"),
        ("/api/hassio_ingress/abc/", "/api/hassio_ingress/abc"),
        ("/api/hassio_ingress/abc///", "/api/hassio_ingress/abc"),
        ("api/hassio_ingress/abc", "/api/hassio_ingress/abc"),
        ("api/hassio_ingress/abc/", "/api/hassio_ingress/abc"),
        ("  api/hassio_ingress/abc///  ", "/api/hassio_ingress/abc"),
        ("/a/b///", "/a/b"),
        ("single", "/single"),
        ("  /single/ ", "/single"),
    ],
)
def test_normalize_ingress_path_cases(raw: str, expected: str) -> None:
    assert ingress_proxy.normalize_ingress_path(raw) == expected


def test_normalize_ingress_path_fuzz_properties() -> None:
    rng = random.Random(20261222)
    for _ in range(250):
        raw, canonical = _random_ingress_path(rng)
        norm = ingress_proxy.normalize_ingress_path(raw)
        assert norm == canonical, f"raw={raw!r} -> {norm!r}, expected {canonical!r}"
        assert ingress_proxy.normalize_ingress_path(norm) == norm
        assert norm.startswith("/")
        assert not norm.endswith("/")
        assert norm == norm.strip()

    for empty_raw in ("", " ", "\t\n", "/", "////", "  ///  ", "\r\n/\t"):
        assert ingress_proxy.normalize_ingress_path(empty_raw) == ""
        assert ingress_proxy.normalize_ingress_path(
            ingress_proxy.normalize_ingress_path(empty_raw)
        ) == ""


# ---------------------------------------------------------------------------
# Property / Fuzz Tests: rewrite_hub_html
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("head_tag", "quote"),
    [
        ("<head>", '"'),
        ("<HEAD>", '"'),
        ('<Head lang="en" data-mode="hub">', "'"),
        ('<head class="dark">', '"'),
    ],
)
def test_rewrite_hub_html_attributes_and_head_shim(head_tag: str, quote: str) -> None:
    prefix = INGRESS_PREFIX
    html = (
        f"<!doctype html><html>{head_tag}"
        f"<script src={quote}/main.js{quote}></script>"
        f"<link href={quote}/styles/app.css{quote} rel={quote}stylesheet{quote}>"
        f"<a href={quote}/{quote}>home</a>"
        f"<a href={quote}/?tab=1#top{quote}>query</a>"
        f"<script src={quote}//cdn.example.com/x.js{quote}></script>"
        f"<a href={quote}https://example.com/ext{quote}>ext</a>"
        f"<a href={quote}http://example.com/ext{quote}>ext2</a>"
        f"<img src={quote}data:image/png;base64,abc{quote}>"
        f"<video src={quote}blob:http://localhost/123{quote}></video>"
        f"<a href={quote}mailto:user@example.com{quote}>mail</a>"
        f"<a href={quote}#anchor{quote}>anchor</a>"
        f"<script src={quote}relative/mod.js{quote}></script>"
        f"<a href={quote}{prefix}{quote}>self</a>"
        f"<a href={quote}{prefix}/{quote}>self-slash</a>"
        f"<script src={quote}{prefix}/already.js{quote}></script>"
        f"<script src={quote}{prefix}2/boundary.js{quote}></script>"
        "<script>"
        'window.__APP_CONFIG__ = {"csrfToken":"old","theme":"dark"};'
        "</script>"
        "</head><body></body></html>"
    )
    out = ingress_proxy.rewrite_hub_html(html, f"  {prefix}/// ", "tok-123")

    assert f"src={quote}{prefix}/main.js{quote}" in out
    assert f"href={quote}{prefix}/styles/app.css{quote}" in out
    assert f"href={quote}{prefix}/{quote}" in out
    assert f"href={quote}{prefix}/?tab=1#top{quote}" in out
    assert f"src={quote}//cdn.example.com/x.js{quote}" in out
    assert f"href={quote}https://example.com/ext{quote}" in out
    assert f"href={quote}http://example.com/ext{quote}" in out
    assert f"src={quote}data:image/png;base64,abc{quote}" in out
    assert f"src={quote}blob:http://localhost/123{quote}" in out
    assert f"href={quote}mailto:user@example.com{quote}" in out
    assert f"href={quote}#anchor{quote}" in out
    assert f"src={quote}relative/mod.js{quote}" in out
    assert f"href={quote}{prefix}{quote}" in out
    assert f"href={quote}{prefix}/{quote}" in out
    assert f"src={quote}{prefix}/already.js{quote}" in out
    assert f"src={quote}{prefix}{prefix}2/boundary.js{quote}" in out

    shim = _extract_shim_script(out)
    assert out.count(SHIM_MARKER) == 1
    assert out.find(SHIM_MARKER) < out.find(f"src={quote}{prefix}/main.js{quote}")
    assert f"window.__AGY_INGRESS_PATH__ = {json.dumps(prefix)}" in shim
    assert f'window.localStorage.setItem("agy_session_csrf_token", {json.dumps("tok-123")})' in shim
    _assert_no_empty_catch(shim)

    for expected_hook in (
        "replaceState",
        "window.fetch",
        "window.WebSocket",
        "EventSource",
        "XMLHttpRequest",
        "Worker",
        "setAttribute",
    ):
        assert expected_hook in shim, f"missing {expected_hook} in injected shim"

    config = _extract_app_config(out)
    assert config == {"csrfToken": "tok-123", "theme": "dark"}

    # Idempotence when called again with the same normalized or unnormalized prefix.
    assert ingress_proxy.rewrite_hub_html(out, prefix, "tok-123") == out
    assert ingress_proxy.rewrite_hub_html(out, f"{prefix}/", "tok-123") == out


def test_rewrite_hub_html_empty_ingress_and_empty_csrf() -> None:
    html = (
        "<html><head>"
        '<script src="/main.js"></script>'
        "<script>"
        'window.__APP_CONFIG__ = {"csrfToken":"keep-me","x":1};'
        "</script>"
        "</head><body>"
        '<a href="/dashboard">dash</a>'
        "</body></html>"
    )
    out = ingress_proxy.rewrite_hub_html(html, "", "")
    assert 'src="/main.js"' in out
    assert 'href="/dashboard"' in out

    config = _extract_app_config(out)
    assert config == {"csrfToken": "keep-me", "x": 1}

    shim = _extract_shim_script(out)
    assert out.count(SHIM_MARKER) == 1
    assert 'window.__AGY_INGRESS_PATH__ = ""' in shim
    assert "replaceState" not in shim
    assert "localStorage.setItem" not in shim
    _assert_no_empty_catch(shim)

    # Whitespace/root-only ingress_path behaves identically to empty string.
    assert ingress_proxy.rewrite_hub_html(html, "  /// ", "") == out
    assert ingress_proxy.rewrite_hub_html(out, "", "") == out


def test_rewrite_hub_html_csrf_special_chars_and_update() -> None:
    special_tokens = [
        'quote"inside',
        r"back\slash\path",
        'combo"\\/\n\t{a:1}',
        "café-日本語-🔑",
        "leading space and trailing ",
    ]
    base_html = (
        "<html><head>"
        "<script>"
        'window.__APP_CONFIG__ = {"csrfToken": "initial", "k": "v"};'
        "</script>"
        "</head><body></body></html>"
    )
    for token in special_tokens:
        rewritten = ingress_proxy.rewrite_hub_html(base_html, INGRESS_PREFIX, token)
        config = _extract_app_config(rewritten)
        assert config == {"csrfToken": token, "k": "v"}

        shim = _extract_shim_script(rewritten)
        expected_call = f'setItem("agy_session_csrf_token", {json.dumps(token)})'
        assert expected_call in shim, f"missing properly JSON-escaped token in shim for {token!r}"
        _assert_no_empty_catch(shim)

    # Updating CSRF on already-rewritten HTML must not inject a duplicate shim.
    first = ingress_proxy.rewrite_hub_html(base_html, INGRESS_PREFIX, "token-one")
    second = ingress_proxy.rewrite_hub_html(first, INGRESS_PREFIX, "token-two")
    assert second.count(SHIM_MARKER) == 1
    assert _extract_app_config(second) == {"csrfToken": "token-two", "k": "v"}

    # Replacing an existing csrfToken that itself contains escaped quotes/backslashes.
    escaped_html = (
        "<html><head><script>"
        r'window.__APP_CONFIG__ = {"csrfToken":"old\"val\\1","keep":true};'
        "</script></head><body></body></html>"
    )
    replaced = ingress_proxy.rewrite_hub_html(escaped_html, INGRESS_PREFIX, "clean-tok")
    assert _extract_app_config(replaced) == {"csrfToken": "clean-tok", "keep": True}


def test_rewrite_hub_html_missing_csrf_property_and_empty_config() -> None:
    for config_literal, expected_extra in [
        ('{"mode":"hub"}', {"mode": "hub"}),
        ("{}", {}),
    ]:
        html = (
            "<html><head><script>"
            f"window.__APP_CONFIG__ = {config_literal};"
            "</script></head><body></body></html>"
        )
        out = ingress_proxy.rewrite_hub_html(html, INGRESS_PREFIX, "fresh-csrf")
        config = _extract_app_config(out)
        assert config["csrfToken"] == "fresh-csrf"
        for key, value in expected_extra.items():
            assert config[key] == value


def test_rewrite_hub_html_without_head_tag() -> None:
    html = (
        '<script src="/app.js"></script>'
        "<script>"
        'window.__APP_CONFIG__ = {"csrfToken":"old"};'
        "</script>"
    )
    out = ingress_proxy.rewrite_hub_html(html, INGRESS_PREFIX, "new-csrf")
    assert f'src="{INGRESS_PREFIX}/app.js"' in out
    assert _extract_app_config(out)["csrfToken"] == "new-csrf"


def test_rewrite_hub_html_fuzz_idempotence_and_invariants() -> None:
    rng = random.Random(909042)
    head_variants = ["<head>", "<HEAD>", "<Head>", '<head lang="en">', '<HEAD data-x="1">']
    for _ in range(120):
        raw_path, prefix = _random_ingress_path(rng)
        use_empty_prefix = rng.random() < 0.2
        if use_empty_prefix:
            raw_path = rng.choice(["", "/", "  /// "])
            prefix = ""

        csrf = "" if rng.random() < 0.2 else _random_token(rng, allow_special=True)
        head_tag = rng.choice(head_variants)
        existing_csrf = _random_token(rng, allow_special=False)
        config_kind = rng.choice(["with_csrf", "spaced_csrf", "no_csrf", "empty"])
        if config_kind == "with_csrf":
            cfg = f'{{"csrfToken":{json.dumps(existing_csrf)},"n":1}}'
        elif config_kind == "spaced_csrf":
            cfg = f'{{"csrfToken": {json.dumps(existing_csrf)}, "n": 1}}'
        elif config_kind == "no_csrf":
            cfg = '{"n":1}'
        else:
            cfg = "{}"

        root_slug = "".join(rng.choices("abcdef0123456789", k=rng.randint(1, 10)))
        quote = rng.choice(['"', "'"])
        attr_name = rng.choice(["src", "href"])
        ext_url = f"https://example.org/{root_slug}"
        proto_rel = f"//cdn.example.org/{root_slug}.js"
        boundary_ref = f"{prefix}x/{root_slug}" if prefix else f"/other/{root_slug}"
        already_ref = f"{prefix}/{root_slug}" if prefix else f"/{root_slug}"

        tag = rng.choice(["script", "link", "img"])
        root_elem = (
            f"<script {attr_name}={quote}/{root_slug}{quote}></script>"
            if tag == "script"
            else f"<{tag} {attr_name}={quote}/{root_slug}{quote}>"
        )

        parts = [
            root_elem,
            f"<a href={quote}{ext_url}{quote}>ext</a>",
            f"<script src={quote}{proto_rel}{quote}></script>",
            f'<img src="data:image/svg+xml,<svg/>">',
            f'<script src="blob:https://local/{root_slug}"></script>',
            f"<a href={quote}{boundary_ref}{quote}>b</a>",
            f"<a href={quote}{already_ref}{quote}>a</a>",
        ]
        rng.shuffle(parts)

        html = (
            f"<!doctype html><html>{head_tag}"
            f"<script>window.__APP_CONFIG__ = {cfg};</script>"
            + "".join(parts)
            + "</head><body></body></html>"
        )

        once = ingress_proxy.rewrite_hub_html(html, raw_path, csrf)
        twice = ingress_proxy.rewrite_hub_html(once, raw_path, csrf)
        canonical_once = ingress_proxy.rewrite_hub_html(html, prefix, csrf)

        assert twice == once, "rewrite_hub_html must be strictly idempotent"
        assert once == canonical_once, "unnormalized ingress path must match normalized output"
        assert once.count(SHIM_MARKER) == 1

        shim = _extract_shim_script(once)
        _assert_no_empty_catch(shim)
        assert f"window.__AGY_INGRESS_PATH__ = {json.dumps(prefix)}" in shim

        parsed_cfg = _extract_app_config(once)
        if csrf:
            assert parsed_cfg["csrfToken"] == csrf
            assert f'setItem("agy_session_csrf_token", {json.dumps(csrf)})' in shim
        else:
            assert "localStorage.setItem" not in shim
            if config_kind in ("with_csrf", "spaced_csrf"):
                assert parsed_cfg["csrfToken"] == existing_csrf

        if prefix:
            assert f"{attr_name}={quote}{prefix}/{root_slug}{quote}" in once
            assert f"href={quote}{prefix}{boundary_ref}{quote}" in once
            assert f"href={quote}{prefix}{prefix}/" not in once
        else:
            assert f"{attr_name}={quote}/{root_slug}{quote}" in once
            assert "replaceState" not in shim

        assert f"href={quote}{ext_url}{quote}" in once
        assert f"src={quote}{proto_rel}{quote}" in once


# ---------------------------------------------------------------------------
# Unit Tests: HubSessionAuth
# ---------------------------------------------------------------------------


def test_hub_session_auth_lifecycle_caching_and_concurrency(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        auth_calls: List[str] = []
        port_holder = {"port": 0}
        hub_app = _build_strict_hub_app(
            lambda: port_holder["port"],
            token_map={"boot-1": "sess-1", "boot-2": "sess-2"},
            auth_calls=auth_calls,
        )

        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            auth = ingress_proxy.HubSessionAuth(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
            )
            async with aiohttp.ClientSession() as session:
                # Missing token file -> "".
                assert await auth.get_session_token(session) == ""

                # Empty/whitespace token file -> "".
                token_file.write_text("   \n\t ", encoding="utf-8")
                assert await auth.get_session_token(session) == ""
                assert auth_calls == []

                # Concurrent callers exchange only once.
                token_file.write_text("  boot-1\n", encoding="utf-8")
                results = await asyncio.gather(
                    *(auth.get_session_token(session) for _ in range(8))
                )
                assert results == ["sess-1"] * 8
                assert auth_calls == ["boot-1"]

                # Cached on repeated call.
                assert await auth.get_session_token(session) == "sess-1"
                assert auth_calls == ["boot-1"]

                # Explicit invalidate forces re-exchange even with same file content.
                auth.invalidate()
                assert await auth.get_session_token(session) == "sess-1"
                assert auth_calls == ["boot-1", "boot-1"]

                # Rotating file content triggers re-exchange.
                token_file.write_text("boot-2", encoding="utf-8")
                assert await auth.get_session_token(session) == "sess-2"
                assert auth_calls == ["boot-1", "boot-1", "boot-2"]

                # Invalid bootstrap token returning 401 yields "" without crashing.
                token_file.write_text("bad-boot", encoding="utf-8")
                assert await auth.get_session_token(session) == ""

    asyncio.run(scenario())


def test_hub_session_auth_unreachable_and_malformed_json(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-ok", encoding="utf-8")

        closed_port = _find_unused_port()
        dead_auth = ingress_proxy.HubSessionAuth(
            hub_url=f"http://127.0.0.1:{closed_port}",
            token_file=str(token_file),
        )
        async with aiohttp.ClientSession() as session:
            assert await dead_auth.get_session_token(session) == ""

        bad_app = web.Application()

        async def bad_auth(_request: web.Request) -> web.Response:
            return web.Response(text="not-json", content_type="application/json")

        bad_app.router.add_post("/auth", bad_auth)
        async with _running_server(bad_app) as server:
            malformed_auth = ingress_proxy.HubSessionAuth(
                hub_url=f"http://127.0.0.1:{server.port}",
                token_file=str(token_file),
            )
            async with aiohttp.ClientSession() as session:
                assert await malformed_auth.get_session_token(session) == ""

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Live aiohttp Integration Tests
# ---------------------------------------------------------------------------


def test_proxy_html_rewrite_and_header_sanitization(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("secret-bootstrap-tok", encoding="utf-8")
        recorded_headers: List[Dict[str, str]] = []
        port_holder = {"port": 0}
        hub_app = _build_strict_hub_app(
            lambda: port_holder["port"],
            token_map={"secret-bootstrap-tok": "session-uuid-123"},
            recorded_headers=recorded_headers,
        )

        async with _running_stack(hub_app, token_file) as (proxy_server, hub_server, _):
            port_holder["port"] = hub_server.port
            async with aiohttp.ClientSession(auto_decompress=False) as client:
                url = f"http://127.0.0.1:{proxy_server.port}/"
                async with client.get(
                    url,
                    headers={
                        "X-Ingress-Path": f"{INGRESS_PREFIX}/",
                        "Accept": "text/html",
                        "Accept-Encoding": "gzip, deflate",
                        "Host": "evil.example.com",
                        "Origin": "https://hass.example.com",
                        "Referer": f"https://hass.example.com{INGRESS_PREFIX}/chat?id=42",
                        "Connection": "keep-alive, x-custom-hop",
                        "X-Custom-Hop": "should-be-stripped",
                    },
                ) as resp:
                    assert resp.status == 200
                    assert resp.headers.get("Content-Type", "").startswith("text/html")
                    assert "Content-Encoding" not in resp.headers
                    body = await resp.text()

            assert f'src="{INGRESS_PREFIX}/early.js"' in body
            assert f"href='{INGRESS_PREFIX}/assets/app.css'" in body
            assert f'src="{INGRESS_PREFIX}/logo.png"' in body
            assert f'href="{INGRESS_PREFIX}/workspace"' in body
            assert 'src="//cdn.example.com/lib.js"' in body
            assert 'href="https://example.com/icon.png"' in body
            assert 'src="data:image/png;base64,AA=="' in body
            assert "secret-bootstrap-tok" not in body

            config = _extract_app_config(body)
            assert config == {"csrfToken": "session-uuid-123", "mode": "hub"}

            shim = _extract_shim_script(body)
            assert body.find(SHIM_MARKER) < body.find(f'src="{INGRESS_PREFIX}/early.js"')
            _assert_no_empty_catch(shim)

            assert len(recorded_headers) == 1
            seen = {k.lower(): v for k, v in recorded_headers[0].items()}
            assert seen["host"] == f"localhost:{hub_server.port}"
            assert seen["origin"] == f"http://localhost:{hub_server.port}"
            assert seen["referer"] == f"http://localhost:{hub_server.port}/chat?id=42"
            assert seen.get("accept-encoding") == "identity"
            assert "x-ingress-path" not in seen
            assert "x-custom-hop" not in seen

    asyncio.run(scenario())


def test_proxy_strict_host_origin_enforcement_and_hop_headers(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-1", encoding="utf-8")
        port_holder = {"port": 0}
        hub_app = _build_strict_hub_app(
            lambda: port_holder["port"],
            token_map={"boot-1": "sess-1"},
        )

        async def handle_rpc(request: web.Request) -> web.Response:
            port = port_holder["port"]
            denied = _strict_hub_guard(
                request,
                expected_host=f"localhost:{port}",
                expected_origin=f"http://localhost:{port}",
            )
            if denied is not None:
                return denied
            data = await request.read()
            return web.Response(
                body=data,
                content_type="application/octet-stream",
                headers={
                    "Connection": "x-upstream-hop",
                    "X-Upstream-Hop": "strip-me",
                    "X-Echo-Query": request.query_string,
                },
            )

        hub_app.router.add_post("/rpc/echo", handle_rpc)

        async with _running_stack(hub_app, token_file) as (proxy_server, hub_server, _):
            port_holder["port"] = hub_server.port
            payload = b"\x00\x01payload-bytes\xff"
            async with aiohttp.ClientSession() as client:
                # Confirm the mock Hub itself rejects bad Host (401) and bad/missing Origin (403).
                async with client.post(
                    f"http://127.0.0.1:{hub_server.port}/rpc/echo",
                    data=b"x",
                    headers={"Host": "evil.example.com"},
                ) as hub_bad_host:
                    assert hub_bad_host.status == 401
                async with client.post(
                    f"http://127.0.0.1:{hub_server.port}/rpc/echo",
                    data=b"x",
                    headers={"Host": f"localhost:{hub_server.port}"},
                ) as hub_missing_origin:
                    assert hub_missing_origin.status == 403

                # POST with no Origin header from client must still get rewritten Origin upstream.
                async with client.post(
                    f"http://127.0.0.1:{proxy_server.port}/rpc/echo?a=1&b=2",
                    data=payload,
                    headers={
                        "Host": "untrusted.host:9999",
                        "X-Ingress-Path": INGRESS_PREFIX,
                    },
                ) as resp:
                    assert resp.status == 200
                    assert await resp.read() == payload
                    assert resp.headers.get("X-Echo-Query") == "a=1&b=2"
                    assert "X-Upstream-Hop" not in resp.headers

    asyncio.run(scenario())


def test_proxy_token_rotation_and_401_invalidation(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-v1", encoding="utf-8")
        auth_calls: List[str] = []
        active_session = {"value": "sess-v1"}
        port_holder = {"port": 0}
        hub_app = _build_strict_hub_app(
            lambda: port_holder["port"],
            token_map={"boot-v1": "sess-v1", "boot-v2": "sess-v2"},
            auth_calls=auth_calls,
        )

        async def handle_check(request: web.Request) -> web.Response:
            port = port_holder["port"]
            denied = _strict_hub_guard(
                request,
                expected_host=f"localhost:{port}",
                expected_origin=f"http://localhost:{port}",
            )
            if denied is not None:
                return denied
            if request.headers.get("x-codeium-csrf-token") != active_session["value"]:
                return web.Response(status=401, text="stale csrf")
            return web.json_response({"ok": True})

        hub_app.router.add_get("/rpc/check", handle_check)

        async with _running_stack(hub_app, token_file) as (proxy_server, hub_server, _):
            port_holder["port"] = hub_server.port
            base = f"http://127.0.0.1:{proxy_server.port}"
            async with aiohttp.ClientSession() as client:
                async with client.get(f"{base}/", headers={"X-Ingress-Path": INGRESS_PREFIX}) as r1:
                    assert r1.status == 200
                    assert _extract_app_config(await r1.text())["csrfToken"] == "sess-v1"
                assert auth_calls == ["boot-v1"]

                # 401 while token file is unchanged must not invalidate/re-exchange cached token.
                async with client.get(
                    f"{base}/rpc/check",
                    headers={"x-codeium-csrf-token": "wrong-token"},
                ) as r_unchanged:
                    assert r_unchanged.status == 401
                async with client.get(f"{base}/", headers={"X-Ingress-Path": INGRESS_PREFIX}) as r2:
                    assert r2.status == 200
                    assert _extract_app_config(await r2.text())["csrfToken"] == "sess-v1"
                assert auth_calls == ["boot-v1"]

                # Rotate token file; 401 must trigger invalidation and subsequent exchange.
                active_session["value"] = "sess-v2"
                token_file.write_text("boot-v2", encoding="utf-8")

                async with client.get(
                    f"{base}/rpc/check",
                    headers={"x-codeium-csrf-token": "sess-v1"},
                ) as r_rot:
                    assert r_rot.status == 401

                async with client.get(f"{base}/", headers={"X-Ingress-Path": INGRESS_PREFIX}) as r3:
                    assert r3.status == 200
                    assert _extract_app_config(await r3.text())["csrfToken"] == "sess-v2"
                assert auth_calls == ["boot-v1", "boot-v2"]

    asyncio.run(scenario())


@pytest.mark.parametrize("terminal_url", ["http://127.0.0.1:8098", ""])
def test_proxy_hub_down_returns_503_dark_refresh_page(
    tmp_path: Path,
    terminal_url: str,
) -> None:
    async def scenario() -> None:
        closed_port = _find_unused_port()
        token_file = tmp_path / "hub-token"
        proxy_app = ingress_proxy.create_app(
            hub_url=f"http://127.0.0.1:{closed_port}",
            token_file=str(token_file),
            terminal_url=terminal_url,
        )
        async with _running_server(proxy_app) as proxy_server:
            async with aiohttp.ClientSession() as client:
                async with client.get(
                    f"http://127.0.0.1:{proxy_server.port}/",
                    headers={"X-Ingress-Path": INGRESS_PREFIX},
                ) as resp:
                    assert resp.status == 503
                    assert "text/html" in resp.headers.get("Content-Type", "")
                    body = await resp.text()

        assert '<meta http-equiv="refresh" content="2">' in body
        assert "Starting Antigravity Web UI..." in body
        assert "#11111b" in body
        assert "#cdd6f4" in body
        if terminal_url:
            assert "./_terminal/" in body
        else:
            assert "./_terminal/" not in body

    asyncio.run(scenario())


def test_proxy_streaming_chunked_post_forwards_incrementally(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-1", encoding="utf-8")
        allow_second_chunk = asyncio.Event()
        port_holder = {"port": 0}
        hub_app = _build_strict_hub_app(
            lambda: port_holder["port"],
            token_map={"boot-1": "sess-1"},
        )

        async def handle_stream(request: web.Request) -> web.StreamResponse:
            port = port_holder["port"]
            denied = _strict_hub_guard(
                request,
                expected_host=f"localhost:{port}",
                expected_origin=f"http://localhost:{port}",
            )
            if denied is not None:
                return denied
            resp = web.StreamResponse(status=200, headers={"Content-Type": "text/plain"})
            await resp.prepare(request)
            await resp.write(b"chunk-1\n")
            await asyncio.wait_for(allow_second_chunk.wait(), timeout=5.0)
            await resp.write(b"chunk-2\n")
            await resp.write_eof()
            return resp

        hub_app.router.add_post("/rpc/stream", handle_stream)

        async with _running_stack(hub_app, token_file) as (proxy_server, hub_server, _):
            port_holder["port"] = hub_server.port
            async with aiohttp.ClientSession() as client:
                async with client.post(
                    f"http://127.0.0.1:{proxy_server.port}/rpc/stream",
                    data=b'{"stream":true}',
                ) as resp:
                    assert resp.status == 200
                    received = bytearray()
                    while b"chunk-1\n" not in received:
                        chunk = await asyncio.wait_for(resp.content.readany(), timeout=5.0)
                        assert chunk, "stream ended before chunk-1 arrived"
                        received.extend(chunk)
                    assert b"chunk-2\n" not in received
                    allow_second_chunk.set()
                    rest = await asyncio.wait_for(resp.content.read(), timeout=5.0)
                    received.extend(rest)
                    assert bytes(received) == b"chunk-1\nchunk-2\n"

    asyncio.run(scenario())


def test_proxy_gzipped_js_passthrough_preserves_exact_bytes(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-1", encoding="utf-8")
        raw_js = ("console.log('antigravity-bundle');\n" * 120).encode("utf-8")
        gz_js = gzip.compress(raw_js)
        port_holder = {"port": 0}
        hub_app = _build_strict_hub_app(
            lambda: port_holder["port"],
            token_map={"boot-1": "sess-1"},
        )

        async def handle_js(_request: web.Request) -> web.Response:
            return web.Response(
                body=gz_js,
                headers={
                    "Content-Type": "application/javascript",
                    "Content-Encoding": "gzip",
                },
            )

        hub_app.router.add_get("/main.js", handle_js)

        async with _running_stack(hub_app, token_file) as (proxy_server, hub_server, _):
            port_holder["port"] = hub_server.port
            async with aiohttp.ClientSession(auto_decompress=False) as client:
                async with client.get(
                    f"http://127.0.0.1:{proxy_server.port}/main.js",
                    headers={"Accept-Encoding": "gzip"},
                ) as resp:
                    assert resp.status == 200
                    assert resp.headers.get("Content-Encoding") == "gzip"
                    body = await resp.read()
                    assert body == gz_js
                    assert gzip.decompress(body) == raw_js

    asyncio.run(scenario())


@pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
def test_proxy_3xx_location_header_rewriting(tmp_path: Path, status_code: int) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-1", encoding="utf-8")
        port_holder = {"port": 0}
        hub_app = _build_strict_hub_app(
            lambda: port_holder["port"],
            token_map={"boot-1": "sess-1"},
        )

        async def handle_redir(request: web.Request) -> web.Response:
            target = request.query["target"]
            return web.Response(status=status_code, headers={"Location": target})

        hub_app.router.add_get("/redir", handle_redir)

        cases = [
            ("/login?next=/home", f"{INGRESS_PREFIX}/login?next=/home"),
            (f"{INGRESS_PREFIX}/done", f"{INGRESS_PREFIX}/done"),
            (f"{INGRESS_PREFIX}4/other", f"{INGRESS_PREFIX}{INGRESS_PREFIX}4/other"),
            ("//cdn.example.com/file", "//cdn.example.com/file"),
            ("https://accounts.example.com/oauth", "https://accounts.example.com/oauth"),
        ]

        async with _running_stack(hub_app, token_file) as (proxy_server, hub_server, _):
            port_holder["port"] = hub_server.port
            async with aiohttp.ClientSession() as client:
                for target, expected in cases:
                    async with client.get(
                        f"http://127.0.0.1:{proxy_server.port}/redir",
                        params={"target": target},
                        headers={"X-Ingress-Path": f"{INGRESS_PREFIX}/"},
                        allow_redirects=False,
                    ) as resp:
                        assert resp.status == status_code
                        assert resp.headers.get("Location") == expected

                # Empty X-Ingress-Path leaves root-absolute Location unchanged.
                async with client.get(
                    f"http://127.0.0.1:{proxy_server.port}/redir",
                    params={"target": "/login"},
                    allow_redirects=False,
                ) as resp:
                    assert resp.status == status_code
                    assert resp.headers.get("Location") == "/login"

    asyncio.run(scenario())


def test_proxy_websocket_voice_subprotocol_and_bidirectional_relay(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-1", encoding="utf-8")
        port_holder = {"port": 0}
        hub_app = _build_strict_hub_app(
            lambda: port_holder["port"],
            token_map={"boot-1": "sess-1"},
        )
        hub_seen_protocol: List[Optional[str]] = []

        async def handle_voice_ws(request: web.Request) -> web.StreamResponse:
            port = port_holder["port"]
            denied = _strict_hub_guard(
                request,
                expected_host=f"localhost:{port}",
                expected_origin=f"http://localhost:{port}",
            )
            if denied is not None:
                return denied
            ws = web.WebSocketResponse(protocols=("agy-mic.v1",), autoping=False)
            await ws.prepare(request)
            hub_seen_protocol.append(ws.ws_protocol)
            await ws.send_str("hub-welcome")
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await ws.send_str(f"echo:{msg.data}")
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    await ws.send_bytes(b"bin:" + msg.data)
                elif msg.type == aiohttp.WSMsgType.PING:
                    await ws.pong(msg.data)
                elif msg.type == aiohttp.WSMsgType.CLOSE:
                    break
            return ws

        hub_app.router.add_get("/voice/ws", handle_voice_ws)

        async with _running_stack(hub_app, token_file) as (proxy_server, hub_server, _):
            port_holder["port"] = hub_server.port
            ws_url = f"ws://127.0.0.1:{proxy_server.port}/voice/ws"
            async with aiohttp.ClientSession() as client:
                async with client.ws_connect(
                    ws_url,
                    protocols=("other.v1", "agy-mic.v1"),
                    autoping=False,
                    headers={
                        "Host": "evil.example.com",
                        "Origin": "https://hass.example.com",
                        "X-Ingress-Path": INGRESS_PREFIX,
                    },
                ) as ws:
                    assert ws.protocol == "agy-mic.v1"
                    assert hub_seen_protocol == ["agy-mic.v1"]

                    welcome = await asyncio.wait_for(ws.receive(), timeout=5.0)
                    assert welcome.type == aiohttp.WSMsgType.TEXT
                    assert welcome.data == "hub-welcome"

                    await ws.send_str("hello-voice")
                    text_echo = await asyncio.wait_for(ws.receive(), timeout=5.0)
                    assert text_echo.type == aiohttp.WSMsgType.TEXT
                    assert text_echo.data == "echo:hello-voice"

                    audio_bytes = b"\x00\x01\xfe\xffpcm-sample"
                    await ws.send_bytes(audio_bytes)
                    bin_echo = await asyncio.wait_for(ws.receive(), timeout=5.0)
                    assert bin_echo.type == aiohttp.WSMsgType.BINARY
                    assert bin_echo.data == b"bin:" + audio_bytes

                    await ws.ping(b"hb-42")
                    pong_msg = await asyncio.wait_for(ws.receive(), timeout=5.0)
                    assert pong_msg.type == aiohttp.WSMsgType.PONG
                    assert pong_msg.data == b"hb-42"

                    await ws.close()

    asyncio.run(scenario())


def test_proxy_terminal_redirect_http_and_ws_relay(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-1", encoding="utf-8")
        port_holder = {"hub_port": 0, "term_port": 0}
        hub_app = _build_strict_hub_app(
            lambda: port_holder["hub_port"],
            token_map={"boot-1": "sess-1"},
        )

        term_app = web.Application()
        term_seen_paths: List[str] = []
        term_seen_protos: List[Optional[str]] = []

        async def term_index(request: web.Request) -> web.Response:
            term_seen_paths.append(request.raw_path)
            assert request.headers.get("Host") == f"localhost:{port_holder['term_port']}"
            return web.Response(text="<html><body>ttyd-ok</body></html>", content_type="text/html")

        async def term_ws(request: web.Request) -> web.WebSocketResponse:
            term_seen_paths.append(request.raw_path)
            ws = web.WebSocketResponse(protocols=("tty",))
            await ws.prepare(request)
            term_seen_protos.append(ws.ws_protocol)
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await ws.send_str(f"tty:{msg.data}")
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    await ws.send_bytes(b"\x30" + msg.data)
            return ws

        term_app.router.add_get("/", term_index)
        term_app.router.add_get("/index.html", term_index)
        term_app.router.add_get("/ws", term_ws)

        async with _running_stack(hub_app, token_file, terminal_app=term_app) as (
            proxy_server,
            hub_server,
            term_server,
        ):
            assert term_server is not None
            port_holder["hub_port"] = hub_server.port
            port_holder["term_port"] = term_server.port
            base = f"http://127.0.0.1:{proxy_server.port}"

            async with aiohttp.ClientSession() as client:
                # Exact /_terminal redirects to {ingress_path}/_terminal/
                async with client.get(
                    f"{base}/_terminal",
                    headers={"X-Ingress-Path": f"{INGRESS_PREFIX}///"},
                    allow_redirects=False,
                ) as r_redir:
                    assert r_redir.status == 302
                    assert r_redir.headers.get("Location") == f"{INGRESS_PREFIX}/_terminal/"

                # Exact /_terminal without X-Ingress-Path redirects to /_terminal/
                async with client.get(f"{base}/_terminal", allow_redirects=False) as r_redir_root:
                    assert r_redir_root.status == 302
                    assert r_redir_root.headers.get("Location") == "/_terminal/"

                # /_terminal/ forwards to / on mock Terminal
                async with client.get(
                    f"{base}/_terminal/",
                    headers={"X-Ingress-Path": INGRESS_PREFIX},
                ) as r_root:
                    assert r_root.status == 200
                    assert "ttyd-ok" in await r_root.text()

                # /_terminal/index.html?foo=bar strips /_terminal prefix
                async with client.get(
                    f"{base}/_terminal/index.html?foo=bar",
                    headers={"X-Ingress-Path": INGRESS_PREFIX},
                ) as r_http:
                    assert r_http.status == 200
                    assert "ttyd-ok" in await r_http.text()

                # /_terminal/ws negotiates tty subprotocol and relays frames
                async with client.ws_connect(
                    f"ws://127.0.0.1:{proxy_server.port}/_terminal/ws",
                    protocols=("tty",),
                    headers={"X-Ingress-Path": INGRESS_PREFIX},
                ) as ws:
                    assert ws.protocol == "tty"
                    await ws.send_str("ls")
                    t_msg = await asyncio.wait_for(ws.receive(), timeout=5.0)
                    assert t_msg.type == aiohttp.WSMsgType.TEXT
                    assert t_msg.data == "tty:ls"

                    await ws.send_bytes(b"whoami\n")
                    b_msg = await asyncio.wait_for(ws.receive(), timeout=5.0)
                    assert b_msg.type == aiohttp.WSMsgType.BINARY
                    assert b_msg.data == b"\x30whoami\n"
                    await ws.close()

            assert "/" in term_seen_paths
            assert "/index.html?foo=bar" in term_seen_paths
            assert "/ws" in term_seen_paths
            assert term_seen_protos == ["tty"]

    asyncio.run(scenario())


def test_proxy_terminal_disabled_and_concurrent_requests(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-1", encoding="utf-8")
        port_holder = {"port": 0}
        hub_app = _build_strict_hub_app(
            lambda: port_holder["port"],
            token_map={"boot-1": "sess-1"},
        )

        large_blob = bytes(range(256)) * 8192  # 2 MiB binary payload

        async def handle_upload(request: web.Request) -> web.Response:
            body = await request.read()
            return web.json_response({"size": len(body), "prefix": body[:4].hex()})

        async def handle_term_fallback(_request: web.Request) -> web.Response:
            return web.Response(status=404, text="hub-404")

        hub_app.router.add_post("/rpc/upload", handle_upload)
        hub_app.router.add_get("/_terminal", handle_term_fallback)

        async with _running_stack(hub_app, token_file, disable_terminal=True) as (
            proxy_server,
            hub_server,
            _,
        ):
            port_holder["port"] = hub_server.port
            base = f"http://127.0.0.1:{proxy_server.port}"
            async with aiohttp.ClientSession() as client:
                # When terminal_url is empty, /_terminal is NOT redirected; it goes to Hub.
                async with client.get(f"{base}/_terminal", allow_redirects=False) as r_term:
                    assert r_term.status == 404
                    assert await r_term.text() == "hub-404"

                # Concurrent HTML + large binary POST requests succeed cleanly.
                async def fetch_html() -> str:
                    async with client.get(
                        f"{base}/",
                        headers={"X-Ingress-Path": INGRESS_PREFIX},
                    ) as resp:
                        assert resp.status == 200
                        return await resp.text()

                async def post_large() -> Dict[str, Any]:
                    async with client.post(f"{base}/rpc/upload", data=large_blob) as resp:
                        assert resp.status == 200
                        return await resp.json()

                results = await asyncio.gather(
                    fetch_html(),
                    fetch_html(),
                    post_large(),
                    fetch_html(),
                )
                assert _extract_app_config(results[0])["csrfToken"] == "sess-1"
                assert _extract_app_config(results[1])["csrfToken"] == "sess-1"
                assert results[2] == {"size": len(large_blob), "prefix": "00010203"}
                assert _extract_app_config(results[3])["csrfToken"] == "sess-1"

    asyncio.run(scenario())


def test_proxy_terminal_down_returns_503(tmp_path: Path) -> None:
    async def scenario() -> None:
        token_file = tmp_path / "hub-token"
        token_file.write_text("boot-1", encoding="utf-8")
        port_holder = {"port": 0}
        hub_app = _build_strict_hub_app(
            lambda: port_holder["port"],
            token_map={"boot-1": "sess-1"},
        )
        dead_term_port = _find_unused_port()
        async with _running_server(hub_app) as hub_server:
            port_holder["port"] = hub_server.port
            proxy_app = ingress_proxy.create_app(
                hub_url=f"http://127.0.0.1:{hub_server.port}",
                token_file=str(token_file),
                terminal_url=f"http://127.0.0.1:{dead_term_port}",
            )
            async with _running_server(proxy_app) as proxy_server:
                async with aiohttp.ClientSession() as client:
                    async with client.get(
                        f"http://127.0.0.1:{proxy_server.port}/_terminal/",
                        headers={"X-Ingress-Path": INGRESS_PREFIX},
                    ) as resp:
                        assert resp.status == 503

    asyncio.run(scenario())
