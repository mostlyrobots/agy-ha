#!/usr/bin/env python3
"""Reverse proxy exposing Antigravity Web UI (`agy --hub`) behind Home Assistant Ingress."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import html as html_lib
import json
import logging
import os
import re
import time
from typing import Any, List, Optional, Tuple
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from multidict import CIMultiDict

LOGGER = logging.getLogger("ingress_proxy")

SHIM_MARKER = "window.__AGY_INGRESS_SHIM__"

LOGIN_SERVICE_PREFIX = "/exa.language_server_pb.LanguageServerService"
LOGIN_RPC_PATH = f"{LOGIN_SERVICE_PREFIX}/Login"
GET_LOGIN_SESSION_PATH = f"{LOGIN_SERVICE_PREFIX}/GetLoginSession"
SWITCH_LOGIN_MODE_PATH = f"{LOGIN_SERVICE_PREFIX}/SwitchLoginToAuthCode"
SUBMIT_LOGIN_CODE_PATH = f"{LOGIN_SERVICE_PREFIX}/SubmitLoginAuthCode"
LOGIN_MODE_LOOPBACK = "LOGIN_SESSION_MODE_LOOPBACK"
LOGIN_MODE_AUTH_CODE = "LOGIN_SESSION_MODE_AUTH_CODE"
LOGIN_POLL_TIMEOUT_S = 5.0
LOGIN_POLL_INTERVAL_S = 0.25

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
    }
)

_HEAD_OPEN_RE = re.compile(r"<head(?:\s[^>]*)?>", re.IGNORECASE)
_SCRIPT_BLOCK_RE = re.compile(
    r"(<script\b(?:\"[^\"]*\"|'[^']*'|[^\"'>])*>)(.*?)(</script\s*>)",
    re.IGNORECASE | re.DOTALL,
)
_ATTR_RE = re.compile(r'(?<![A-Za-z0-9_.\-$])((?:src|href)\s*=\s*)(["\'])(/(?!/)[^"\']*)\2', re.IGNORECASE)
_APP_CONFIG_START_RE = re.compile(r"window\.__APP_CONFIG__\s*=\s*\{")
_CSRF_QUOTED_RE = re.compile(
    r'"csrfToken"\s*:\s*(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|null)'
)
_CSRF_UNQUOTED_RE = re.compile(
    r'\bcsrfToken\s*:\s*(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|null)'
)


def _json_for_script(value: str) -> str:
    """Serialize a string safely for embedding inside an inline <script> tag."""
    return json.dumps(value).replace("</", "<\\/")


def normalize_ingress_path(raw: str) -> str:
    """Normalize a Home Assistant X-Ingress-Path value."""
    path = (raw or "").strip()
    if not path:
        return ""
    path = path.rstrip("/")
    if not path:
        return ""
    if not path.startswith("/"):
        path = "/" + path
    return path


def _has_path_prefix(path: str, prefix: str) -> bool:
    if not prefix:
        return False
    base = re.split(r"[?#]", path, maxsplit=1)[0]
    return base == prefix or base.startswith(prefix + "/")


def _find_matching_brace(text: str, open_index: int) -> int:
    """Find the index of the closing '}' matching text[open_index] == '{'."""
    depth = 0
    in_quote: Optional[str] = None
    escaped = False
    for idx in range(open_index, len(text)):
        ch = text[idx]
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _inject_csrf_into_app_config(html: str, csrf_token: str) -> str:
    if not csrf_token:
        return html
    match = _APP_CONFIG_START_RE.search(html)
    if match is None:
        return html
    open_idx = match.end() - 1
    close_idx = _find_matching_brace(html, open_idx)
    if close_idx == -1:
        return html

    obj_text = html[open_idx : close_idx + 1]
    replacement = f'"csrfToken": {_json_for_script(csrf_token)}'
    if _CSRF_QUOTED_RE.search(obj_text):
        new_obj = _CSRF_QUOTED_RE.sub(lambda _m: replacement, obj_text, count=1)
    elif _CSRF_UNQUOTED_RE.search(obj_text):
        new_obj = _CSRF_UNQUOTED_RE.sub(lambda _m: replacement, obj_text, count=1)
    else:
        inner = obj_text[1:-1]
        if inner.strip():
            new_obj = "{" + replacement + ", " + obj_text[1:]
        else:
            new_obj = "{" + replacement + "}"
    return html[:open_idx] + new_obj + html[close_idx + 1 :]


def _rewrite_static_attributes(html: str, prefix: str) -> str:
    if not prefix:
        return html

    def _replace_attr(match: re.Match[str]) -> str:
        attr_lead, quote, value = match.group(1), match.group(2), match.group(3)
        if _has_path_prefix(value, prefix):
            return match.group(0)
        return f"{attr_lead}{quote}{prefix}{value}{quote}"

    chunks: List[str] = []
    pos = 0
    for match in _SCRIPT_BLOCK_RE.finditer(html):
        chunks.append(_ATTR_RE.sub(_replace_attr, html[pos : match.start()]))
        open_tag, body, close_tag = match.group(1), match.group(2), match.group(3)
        chunks.append(_ATTR_RE.sub(_replace_attr, open_tag))
        chunks.append(body)
        chunks.append(close_tag)
        pos = match.end()
    chunks.append(_ATTR_RE.sub(_replace_attr, html[pos:]))
    return "".join(chunks)


def _build_ingress_shim(prefix: str, csrf_token: str) -> str:
    prefix_js = _json_for_script(prefix)
    lines = [
        "<script>(function() {",
        f"  {SHIM_MARKER} = true;",
        f"  window.__AGY_INGRESS_PATH__ = {prefix_js};",
    ]
    if csrf_token:
        token_js = _json_for_script(csrf_token)
        lines.extend(
            [
                "  try {",
                f'    window.localStorage.setItem("agy_session_csrf_token", {token_js});',
                "  } catch (_err) {",
                "    void _err;",
                "  }",
            ]
        )
    # WHY: HA Ingress iframes (and plain HTTP LAN) block navigator.clipboard.writeText and some popups.
    lines.extend(
        [
            "  function agyFallbackCopy(text) {",
            '    var prevFocus = document.activeElement;',
            '    var ta = document.createElement("textarea");',
            "    ta.value = text;",
            '    ta.setAttribute("readonly", "");',
            '    ta.style.position = "fixed";',
            '    ta.style.left = "-9999px";',
            '    ta.style.top = "0";',
            "    document.body.appendChild(ta);",
            "    ta.focus();",
            "    ta.select();",
            "    try { ta.setSelectionRange(0, text.length); } catch (_err) { void _err; }",
            "    var ok = false;",
            '    try { ok = document.execCommand("copy"); } catch (_err) { void _err; ok = false; }',
            "    document.body.removeChild(ta);",
            "    if (prevFocus && typeof prevFocus.focus === \"function\") {",
            "      try { prevFocus.focus(); } catch (_err) { void _err; }",
            "    }",
            "    return ok;",
            "  }",
            "  function agyShowCopyOverlay(text) {",
            '    var existing = document.getElementById("__agy_copy_fallback__");',
            "    if (existing && existing.parentNode) {",
            "      existing.parentNode.removeChild(existing);",
            "    }",
            '    var box = document.createElement("div");',
            '    box.id = "__agy_copy_fallback__";',
            '    box.style.cssText = "position:fixed;left:16px;right:16px;bottom:16px;z-index:2147483647;background:#181825;color:#cdd6f4;border:1px solid #45475a;border-radius:10px;padding:12px 14px;box-shadow:0 8px 32px rgba(0,0,0,0.5);font-family:-apple-system,BlinkMacSystemFont,sans-serif;font-size:13px;";',
            '    var title = document.createElement("div");',
            '    title.style.cssText = "margin:0 0 8px;font-weight:600;color:#f9e2af;";',
            '    var isHttpUrl = /^https?:\\/\\//i.test(text);',
            '    title.textContent = isHttpUrl ? "Clipboard blocked — copy or open this link:" : "Clipboard blocked — press Ctrl+C / Cmd+C to copy:";',
            "    box.appendChild(title);",
            '    var row = document.createElement("div");',
            '    row.style.cssText = "display:flex;gap:8px;flex-wrap:wrap;align-items:center;";',
            '    var input = document.createElement("input");',
            '    input.type = "text";',
            "    input.readOnly = true;",
            "    input.value = text;",
            '    input.style.cssText = "flex:1;min-width:180px;padding:6px 8px;border:1px solid #45475a;border-radius:6px;background:#11111b;color:#89b4fa;font-family:monospace;font-size:12px;";',
            '    input.addEventListener("click", function() { input.select(); });',
            "    row.appendChild(input);",
            "    if (isHttpUrl) {",
            '      var openLink = document.createElement("a");',
            "      openLink.href = text;",
            '      openLink.target = "_blank";',
            '      openLink.rel = "noopener noreferrer";',
            '      openLink.textContent = "Open in New Tab";',
            '      openLink.style.cssText = "padding:6px 12px;border-radius:6px;background:#89b4fa;color:#11111b;font-weight:600;text-decoration:none;white-space:nowrap;";',
            "      row.appendChild(openLink);",
            "    }",
            '    var closeBtn = document.createElement("button");',
            '    closeBtn.type = "button";',
            '    closeBtn.textContent = "Close";',
            '    closeBtn.style.cssText = "padding:6px 10px;border:none;border-radius:6px;background:#313244;color:#cdd6f4;cursor:pointer;";',
            '    closeBtn.addEventListener("click", function() { if (box.parentNode) { box.parentNode.removeChild(box); } });',
            "    row.appendChild(closeBtn);",
            "    box.appendChild(row);",
            "    if (document.body) {",
            "      document.body.appendChild(box);",
            "      input.focus();",
            "      input.select();",
            "    }",
            "  }",
            '  if (typeof navigator !== "undefined") {',
            '    var existingClipboard = navigator.clipboard;',
            '    var origWriteText = existingClipboard && typeof existingClipboard.writeText === "function" ? existingClipboard.writeText.bind(existingClipboard) : null;',
            "    var patchedWriteText = function(rawText) {",
            '      var text = rawText == null ? "" : String(rawText);',
            "      if (origWriteText) {",
            "        return origWriteText(text).catch(function(err) {",
            "          if (agyFallbackCopy(text)) {",
            "            return;",
            "          }",
            "          agyShowCopyOverlay(text);",
            "          throw err;",
            "        });",
            "      }",
            "      if (agyFallbackCopy(text)) {",
            "        return Promise.resolve();",
            "      }",
            "      agyShowCopyOverlay(text);",
            '      return Promise.reject(new Error("Clipboard unavailable; copy manually."));',
            "    };",
            "    if (existingClipboard && origWriteText) {",
            "      try {",
            '        Object.defineProperty(existingClipboard, "writeText", { value: patchedWriteText, configurable: true, writable: true });',
            "      } catch (_err) {",
            "        void _err;",
            "      }",
            "    } else if (!existingClipboard) {",
            "      try {",
            '        Object.defineProperty(navigator, "clipboard", { value: { writeText: patchedWriteText }, configurable: true });',
            "      } catch (_err) {",
            "        void _err;",
            "      }",
            "    }",
            "  }",
            '  if (typeof window.open === "function") {',
            "    var origWindowOpen = window.open;",
            "    window.open = function(url) {",
            "      var popup = null;",
            "      try {",
            "        popup = origWindowOpen.apply(this, arguments);",
            "      } catch (_err) {",
            "        void _err;",
            "        popup = null;",
            "      }",
            '      if (!popup && typeof url === "string" && /^https?:\\/\\//i.test(url)) {',
            "        agyShowCopyOverlay(url);",
            "      }",
            "      return popup;",
            "    };",
            "  }",
        ]
    )
    if prefix:
        lines.extend(
            [
                f"  var prefix = {prefix_js};",
                "  function hasPrefix(rawPath) {",
                '    var pathOnly = rawPath.split(/[?#]/, 1)[0];',
                '    return pathOnly === prefix || pathOnly.indexOf(prefix + "/") === 0;',
                "  }",
                "  function stripPrefix(rawPath) {",
                "    if (!hasPrefix(rawPath)) {",
                "      return rawPath;",
                "    }",
                '    var stripped = rawPath.slice(prefix.length);',
                '    return stripped || "/";',
                "  }",
                "  if (hasPrefix(window.location.pathname)) {",
                "    try {",
                "      var nextUrl = stripPrefix(window.location.pathname) + window.location.search + window.location.hash;",
                '      window.history.replaceState(window.history.state, "", nextUrl);',
                "    } catch (_err) {",
                "      void _err;",
                "    }",
                "  }",
                "  function rewriteUrl(raw) {",
                '    if (!raw || typeof raw !== "string") {',
                "      return raw;",
                "    }",
                '    if (raw.indexOf("data:") === 0 || raw.indexOf("blob:") === 0) {',
                "      return raw;",
                "    }",
                '    if (raw.charAt(0) === "/" && raw.charAt(1) !== "/") {',
                "      return hasPrefix(raw) ? raw : prefix + raw;",
                "    }",
                "    if (/^(?:https?|wss?):\\/\\//i.test(raw)) {",
                "      try {",
                "        var parsed = new URL(raw);",
                "        if (parsed.host === window.location.host && !hasPrefix(parsed.pathname)) {",
                "          parsed.pathname = prefix + parsed.pathname;",
                "          return parsed.toString();",
                "        }",
                "      } catch (_err) {",
                "        void _err;",
                "      }",
                "    }",
                "    return raw;",
                "  }",
                '  if (typeof window.fetch === "function") {',
                "    var origFetch = window.fetch;",
                "    window.fetch = function(input, init) {",
                '      if (typeof input === "string") {',
                "        return origFetch.call(this, rewriteUrl(input), init);",
                "      }",
                '      if (typeof URL !== "undefined" && input instanceof URL) {',
                "        var rewrittenHref = rewriteUrl(input.href);",
                "        return origFetch.call(this, rewrittenHref !== input.href ? rewrittenHref : input, init);",
                "      }",
                '      if (typeof Request !== "undefined" && input instanceof Request) {',
                "        var rewrittenReqUrl = rewriteUrl(input.url);",
                "        if (rewrittenReqUrl !== input.url) {",
                "          return origFetch.call(this, new Request(rewrittenReqUrl, input), init);",
                "        }",
                "      }",
                "      return origFetch.call(this, input, init);",
                "    };",
                "  }",
                '  if (typeof window.WebSocket === "function") {',
                "    var OrigWebSocket = window.WebSocket;",
                "    var PatchedWebSocket = function(url, protocols) {",
                '      var target = typeof URL !== "undefined" && url instanceof URL ? rewriteUrl(url.href) : rewriteUrl(url);',
                "      if (arguments.length >= 2) {",
                "        return new OrigWebSocket(target, protocols);",
                "      }",
                "      return new OrigWebSocket(target);",
                "    };",
                "    PatchedWebSocket.CONNECTING = OrigWebSocket.CONNECTING;",
                "    PatchedWebSocket.OPEN = OrigWebSocket.OPEN;",
                "    PatchedWebSocket.CLOSING = OrigWebSocket.CLOSING;",
                "    PatchedWebSocket.CLOSED = OrigWebSocket.CLOSED;",
                "    PatchedWebSocket.prototype = OrigWebSocket.prototype;",
                "    window.WebSocket = PatchedWebSocket;",
                "  }",
                '  if (typeof window.EventSource === "function") {',
                "    var OrigEventSource = window.EventSource;",
                "    var PatchedEventSource = function(url, config) {",
                '      var target = typeof URL !== "undefined" && url instanceof URL ? rewriteUrl(url.href) : rewriteUrl(url);',
                "      if (arguments.length >= 2) {",
                "        return new OrigEventSource(target, config);",
                "      }",
                "      return new OrigEventSource(target);",
                "    };",
                "    PatchedEventSource.CONNECTING = OrigEventSource.CONNECTING;",
                "    PatchedEventSource.OPEN = OrigEventSource.OPEN;",
                "    PatchedEventSource.CLOSED = OrigEventSource.CLOSED;",
                "    PatchedEventSource.prototype = OrigEventSource.prototype;",
                "    window.EventSource = PatchedEventSource;",
                "  }",
                '  if (typeof window.XMLHttpRequest === "function" && window.XMLHttpRequest.prototype) {',
                "    var origXhrOpen = window.XMLHttpRequest.prototype.open;",
                "    window.XMLHttpRequest.prototype.open = function(method, url) {",
                "      var args = Array.prototype.slice.call(arguments);",
                '      if (typeof url === "string") {',
                "        args[1] = rewriteUrl(url);",
                '      } else if (typeof URL !== "undefined" && url instanceof URL) {',
                "        args[1] = rewriteUrl(url.href);",
                "      }",
                "      return origXhrOpen.apply(this, args);",
                "    };",
                "  }",
                '  if (typeof window.Worker === "function") {',
                "    var OrigWorker = window.Worker;",
                "    var PatchedWorker = function(scriptURL, options) {",
                '      var rawUrl = typeof URL !== "undefined" && scriptURL instanceof URL ? scriptURL.href : scriptURL;',
                "      var target = scriptURL;",
                '      if (typeof rawUrl === "string" && rawUrl.indexOf("blob:") !== 0 && rawUrl.indexOf("data:") !== 0) {',
                "        target = rewriteUrl(rawUrl);",
                "      }",
                "      if (arguments.length >= 2) {",
                "        return new OrigWorker(target, options);",
                "      }",
                "      return new OrigWorker(target);",
                "    };",
                "    PatchedWorker.prototype = OrigWorker.prototype;",
                "    window.Worker = PatchedWorker;",
                "  }",
                '  if (typeof window.Element === "function" && window.Element.prototype && window.Element.prototype.setAttribute) {',
                "    var origSetAttribute = window.Element.prototype.setAttribute;",
                "    var rewriteTags = {",
                "      IMG: true,",
                "      SCRIPT: true,",
                "      LINK: true,",
                "      AUDIO: true,",
                "      VIDEO: true,",
                "      SOURCE: true,",
                "      IFRAME: true",
                "    };",
                "    window.Element.prototype.setAttribute = function(name, value) {",
                '      if (typeof name === "string" && typeof value === "string") {',
                "        var lowerName = name.toLowerCase();",
                '        if ((lowerName === "src" || lowerName === "href") && rewriteTags[this.tagName]) {',
                "          return origSetAttribute.call(this, name, rewriteUrl(value));",
                "        }",
                "      }",
                "      return origSetAttribute.call(this, name, value);",
                "    };",
                "  }",
            ]
        )
    lines.append("})();</script>")
    return "\n".join(lines)


def rewrite_hub_html(html: str, ingress_path: str, csrf_token: str) -> str:
    """Inject CSRF session token, Ingress URL shim, and rewrite static asset paths."""
    prefix = normalize_ingress_path(ingress_path)
    result = _inject_csrf_into_app_config(html, csrf_token)
    result = _rewrite_static_attributes(result, prefix)

    if SHIM_MARKER not in result:
        shim = _build_ingress_shim(prefix, csrf_token)
        head_match = _HEAD_OPEN_RE.search(result)
        if head_match is not None:
            insert_at = head_match.end()
            result = result[:insert_at] + "\n" + shim + result[insert_at:]
    return result


class _UpstreamTarget:
    """Parsed upstream HTTP/WebSocket endpoint details."""

    def __init__(self, base_url: str) -> None:
        cleaned = base_url.rstrip("/")
        parsed = urlsplit(cleaned)
        scheme = (parsed.scheme or "http").lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"Unsupported upstream URL scheme: {scheme}")
        self.base_url = cleaned
        self.origin_scheme = scheme
        self.ws_scheme = "wss" if scheme == "https" else "ws"
        self.host = parsed.hostname or "127.0.0.1"
        default_port = 443 if scheme == "https" else 80
        self.port = parsed.port if parsed.port is not None else default_port
        self.base_path = parsed.path.rstrip("/")
        netloc_host = f"[{self.host}]" if ":" in self.host else self.host
        self.connect_netloc = f"{netloc_host}:{self.port}"
        self.localhost_header = f"localhost:{self.port}"
        self.localhost_origin = f"{self.origin_scheme}://localhost:{self.port}"

    def build_http_url(self, path_and_query: str) -> str:
        if not path_and_query.startswith("/"):
            path_and_query = "/" + path_and_query
        return f"{self.origin_scheme}://{self.connect_netloc}{self.base_path}{path_and_query}"

    def build_ws_url(self, path_and_query: str) -> str:
        if not path_and_query.startswith("/"):
            path_and_query = "/" + path_and_query
        return f"{self.ws_scheme}://{self.connect_netloc}{self.base_path}{path_and_query}"


class HubSessionAuth:
    """Exchanges the agy --hub bootstrap token for a reusable session CSRF token."""

    def __init__(self, hub_url: str, token_file: str) -> None:
        self.hub_url = hub_url.rstrip("/")
        self.token_file = token_file
        self._target = _UpstreamTarget(self.hub_url)
        self._lock = asyncio.Lock()
        self._cached_bootstrap = ""
        self._cached_session = ""

    def _read_bootstrap_token(self) -> str:
        try:
            with open(self.token_file, "r", encoding="utf-8") as handle:
                return handle.read().strip()
        except OSError:
            return ""

    def bootstrap_changed(self) -> bool:
        return self._read_bootstrap_token() != self._cached_bootstrap

    def invalidate(self) -> None:
        self._cached_bootstrap = ""
        self._cached_session = ""

    async def get_session_token(self, session: aiohttp.ClientSession) -> str:
        async with self._lock:
            bootstrap = self._read_bootstrap_token()
            if not bootstrap:
                self._cached_bootstrap = ""
                self._cached_session = ""
                return ""
            if bootstrap == self._cached_bootstrap and self._cached_session:
                return self._cached_session

            auth_url = self._target.build_http_url("/auth")
            headers = {
                "Host": self._target.localhost_header,
                "Origin": self._target.localhost_origin,
                "Content-Type": "application/json",
                "Accept-Encoding": "identity",
            }
            try:
                async with session.post(
                    auth_url,
                    json={"bootstrapToken": bootstrap},
                    headers=headers,
                ) as resp:
                    if resp.status != 200:
                        LOGGER.warning("Hub /auth returned HTTP %s", resp.status)
                        return ""
                    raw = await resp.read()
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        return ""
                    session_token = payload.get("sessionToken")
                    if isinstance(session_token, str) and session_token:
                        self._cached_bootstrap = bootstrap
                        self._cached_session = session_token
                        return session_token
                    return ""
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError, TypeError) as exc:
                LOGGER.warning("Hub /auth exchange failed: %s", exc)
                return ""


def _connection_tokens(headers: object) -> frozenset[str]:
    get_all = getattr(headers, "getall", None)
    if get_all is None:
        return frozenset()
    tokens: set[str] = set()
    for raw_val in get_all("Connection", []):
        for item in raw_val.split(","):
            name = item.strip().lower()
            if name:
                tokens.add(name)
    return frozenset(tokens)


def _rewrite_referer(
    raw_referer: str,
    target: _UpstreamTarget,
    ingress_path: str,
    mount_prefix: str = "",
) -> str:
    parsed = urlsplit(raw_referer)
    ref_path = parsed.path or "/"
    if ingress_path and _has_path_prefix(ref_path, ingress_path):
        ref_path = ref_path[len(ingress_path) :] or "/"
    if mount_prefix and _has_path_prefix(ref_path, mount_prefix):
        ref_path = ref_path[len(mount_prefix) :] or "/"
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{target.localhost_origin}{ref_path}{query}"


def _build_upstream_headers(
    request: web.BaseRequest,
    target: _UpstreamTarget,
    ingress_path: str,
    *,
    is_websocket: bool,
    expect_html: bool,
    mount_prefix: str = "",
) -> CIMultiDict[str]:
    blocked = set(HOP_BY_HOP_HEADERS) | set(_connection_tokens(request.headers))
    blocked.add("x-ingress-path")
    if is_websocket:
        blocked.add("origin")

    headers: CIMultiDict[str] = CIMultiDict()
    has_origin = False
    raw_referer: Optional[str] = None

    for name, value in request.headers.items():
        lower = name.lower()
        if lower in blocked:
            if lower == "origin":
                has_origin = True
            continue
        if is_websocket and lower.startswith("sec-websocket-"):
            continue
        if expect_html and lower == "accept-encoding":
            continue
        if lower == "origin":
            has_origin = True
            continue
        if lower == "referer":
            raw_referer = value
            continue
        headers.add(name, value)

    headers["Host"] = target.localhost_header
    if has_origin or is_websocket or request.method not in ("GET", "HEAD", "OPTIONS"):
        headers["Origin"] = target.localhost_origin
    if raw_referer is not None:
        headers["Referer"] = _rewrite_referer(raw_referer, target, ingress_path, mount_prefix)
    if expect_html:
        headers["Accept-Encoding"] = "identity"
    return headers


def _build_downstream_headers(
    upstream_headers: object,
    status: int,
    ingress_path: str,
    *,
    drop_content_encoding: bool = False,
    mount_prefix: str = "",
) -> CIMultiDict[str]:
    blocked = set(HOP_BY_HOP_HEADERS) | set(_connection_tokens(upstream_headers))
    if drop_content_encoding:
        blocked.add("content-encoding")
        blocked.add("content-length")

    redirect_prefix = f"{ingress_path}{mount_prefix}"
    headers: CIMultiDict[str] = CIMultiDict()
    items = getattr(upstream_headers, "items", lambda: ())()
    for name, value in items:
        lower = name.lower()
        if lower in blocked:
            continue
        if 300 <= status < 400 and lower == "location" and redirect_prefix:
            if value.startswith("/") and not value.startswith("//") and not _has_path_prefix(value, redirect_prefix):
                value = redirect_prefix + value
        # WHY: HA Ingress runs inside an iframe; same-origin COOP severs window.open() popups.
        if lower == "cross-origin-opener-policy" and value.strip().lower() == "same-origin":
            value = "same-origin-allow-popups"
        headers.add(name, value)
    return headers


def _schedule_login_task(app: web.Application, coro: Any) -> asyncio.Task[Any]:
    tasks: set[asyncio.Task[Any]] = app["login_tasks"]
    task: asyncio.Task[Any] = asyncio.create_task(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return task


async def _hub_rpc_post(
    session: aiohttp.ClientSession,
    target: _UpstreamTarget,
    auth: HubSessionAuth,
    rpc_path: str,
    payload: dict[str, Any],
) -> Tuple[int, Any]:
    """Call a hub Connect-RPC endpoint with localhost Host/Origin and CSRF token."""
    token = await auth.get_session_token(session)
    headers: dict[str, str] = {
        "Host": target.localhost_header,
        "Origin": target.localhost_origin,
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
    }
    if token:
        headers["x-codeium-csrf-token"] = token
    url = target.build_http_url(rpc_path)
    async with session.post(url, json=payload, headers=headers) as resp:
        if resp.status == 401 and auth.bootstrap_changed():
            auth.invalidate()
        raw = await resp.read()
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return resp.status, {}
        try:
            return resp.status, json.loads(text)
        except ValueError:
            return resp.status, {"raw": text}


async def _auto_switch_login_to_auth_code(
    session: aiohttp.ClientSession,
    target: _UpstreamTarget,
    auth: HubSessionAuth,
    *,
    timeout_s: float = LOGIN_POLL_TIMEOUT_S,
    interval_s: float = LOGIN_POLL_INTERVAL_S,
) -> None:
    """Poll GetLoginSession after Login starts and switch loopback mode to authCode."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    try:
        while loop.time() < deadline:
            status, data = await _hub_rpc_post(session, target, auth, GET_LOGIN_SESSION_PATH, {})
            if status == 200 and isinstance(data, dict) and data.get("active"):
                if data.get("mode") == LOGIN_MODE_LOOPBACK:
                    await _hub_rpc_post(
                        session,
                        target,
                        auth,
                        SWITCH_LOGIN_MODE_PATH,
                        {"openBrowser": False},
                    )
                return
            await asyncio.sleep(interval_s)
    except (aiohttp.ClientError, OSError, asyncio.CancelledError, asyncio.TimeoutError, ValueError, TypeError):
        return


async def _background_login_rpc(
    session: aiohttp.ClientSession,
    target: _UpstreamTarget,
    auth: HubSessionAuth,
) -> None:
    """Run the blocking hub Login RPC in the background."""
    try:
        await _hub_rpc_post(session, target, auth, LOGIN_RPC_PATH, {})
    except (aiohttp.ClientError, OSError, asyncio.CancelledError, asyncio.TimeoutError, ValueError, TypeError):
        return


def _signin_page_response(ingress_path: str) -> web.Response:
    signin_base = f"{ingress_path}/_signin/" if ingress_path else "/_signin/"
    home_url = f"{ingress_path}/" if ingress_path else "/"
    safe_home_url = html_lib.escape(home_url, quote=True)
    base_js = _json_for_script(signin_base)
    home_js = _json_for_script(home_url)
    html = (
        "<!DOCTYPE html>"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Sign in to Google Antigravity</title>"
        "<style>"
        "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "background:#11111b;color:#cdd6f4;font-family:-apple-system,BlinkMacSystemFont,sans-serif;}"
        ".card{width:100%;max-width:34rem;padding:2rem;background:#181825;border-radius:12px;"
        "box-shadow:0 8px 32px rgba(0,0,0,0.4);box-sizing:border-box;}"
        "h1{margin:0 0 0.75rem;font-size:1.5rem;}"
        "p{margin:0 0 1rem;color:#a6adc8;line-height:1.5;font-size:0.95rem;}"
        "button,.btn{display:inline-block;padding:0.65rem 1.2rem;border:none;border-radius:6px;"
        "background:#89b4fa;color:#11111b;font-weight:600;font-size:0.95rem;cursor:pointer;"
        "text-decoration:none;}"
        "button.secondary,.btn.secondary{background:#313244;color:#cdd6f4;}"
        "button:disabled{opacity:0.6;cursor:not-allowed;}"
        ".row{display:flex;gap:0.5rem;flex-wrap:wrap;align-items:center;margin:0.75rem 0;}"
        ".url-box{word-break:break-all;background:#11111b;padding:0.75rem;border-radius:6px;"
        "font-family:monospace;font-size:0.8rem;color:#89b4fa;margin:0.75rem 0;}"
        "input[type=text]{flex:1;min-width:14rem;padding:0.65rem 0.8rem;border:1px solid #45475a;"
        "border-radius:6px;background:#11111b;color:#cdd6f4;font-size:0.95rem;box-sizing:border-box;}"
        ".status{min-height:1.25rem;margin-top:0.75rem;font-size:0.9rem;color:#a6e3a1;}"
        ".status.error{color:#f38ba8;}"
        ".hidden{display:none;}"
        "</style></head><body><div class='card'>"
        "<h1>Sign in to Google Antigravity</h1>"
        "<p>Sign in directly from your browser using a one-time authorization code — no terminal needed.</p>"
        "<div class='row'><button id='start-btn' type='button'>Get Google Sign-In Link</button></div>"
        "<div id='link-section' class='hidden'>"
        "<p>1. Open this link in a new tab (or copy it), sign in with Google, and copy the code shown:</p>"
        "<input id='auth-url-text' type='text' readonly class='url-box' style='width:100%;border:1px solid #45475a;box-sizing:border-box;'>"
        "<div class='row'>"
        "<a id='auth-link' class='btn' href='#' target='_blank' rel='noopener'>Open Sign-In Page</a>"
        "<button id='copy-btn' class='secondary' type='button'>Copy Link</button>"
        "</div>"
        "<p>2. Paste the authorization code below:</p>"
        "<div class='row'>"
        "<input id='code-input' type='text' placeholder='Paste authorization code here' autocomplete='off'>"
        "<button id='submit-btn' type='button'>Submit Code</button>"
        "</div></div>"
        "<p style='margin:1rem 0 0.5rem;font-size:0.85rem;color:#a6adc8;'>"
        "Or landed on a <code>http://localhost:&lt;port&gt;/auth/callback?...</code> page? Paste that full URL here:</p>"
        "<div class='row'>"
        "<input id='cb-input' type='text' placeholder='http://localhost:.../auth/callback?...' autocomplete='off'>"
        "<button id='cb-btn' class='secondary' type='button'>Forward Callback</button>"
        "</div>"
        "<div id='status' class='status'></div>"
        "<p style='margin:1.25rem 0 0;font-size:0.85rem;'>"
        f"<a href='{safe_home_url}' style='color:#6c7086;text-decoration:underline;'>Back to Web UI</a></p>"
        "</div><script>(function(){"
        f"var base={base_js};"
        f"var home={home_js};"
        "var startBtn=document.getElementById('start-btn');"
        "var linkSection=document.getElementById('link-section');"
        "var authUrlText=document.getElementById('auth-url-text');"
        "var authLink=document.getElementById('auth-link');"
        "var copyBtn=document.getElementById('copy-btn');"
        "var codeInput=document.getElementById('code-input');"
        "var submitBtn=document.getElementById('submit-btn');"
        "var cbInput=document.getElementById('cb-input');"
        "var cbBtn=document.getElementById('cb-btn');"
        "var statusEl=document.getElementById('status');"
        "var currentUrl='';"
        "function setStatus(msg,isErr){statusEl.textContent=msg;statusEl.className=isErr?'status error':'status';}"
        "function fallbackCopy(text){"
        "var ta=document.createElement('textarea');"
        "ta.value=text;ta.setAttribute('readonly','');"
        "ta.style.position='fixed';ta.style.left='-9999px';ta.style.top='0';"
        "document.body.appendChild(ta);ta.focus();ta.select();"
        "try{ta.setSelectionRange(0,text.length);}catch(_err){void _err;}"
        "var ok=false;"
        "try{ok=document.execCommand('copy');}catch(_err){void _err;ok=false;}"
        "document.body.removeChild(ta);return ok;}"
        "authUrlText.addEventListener('click',function(){authUrlText.select();});"
        "startBtn.addEventListener('click',function(){"
        "startBtn.disabled=true;setStatus('Requesting Google sign-in link...',false);"
        "fetch(base+'start',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})"
        ".then(function(r){return r.json().then(function(d){return{ok:r.ok,data:d};});})"
        ".then(function(res){"
        "if(!res.ok||!res.data||!res.data.authUrl){"
        "setStatus((res.data&&res.data.error)||'Could not get sign-in link.',true);return;}"
        "currentUrl=res.data.authUrl;"
        "authUrlText.value=currentUrl;"
        "authLink.href=currentUrl;"
        "linkSection.className='';"
        "setStatus('Sign-in link ready.',false);})"
        ".catch(function(err){setStatus('Request failed: '+String(err),true);})"
        ".finally(function(){startBtn.disabled=false;});});"
        "copyBtn.addEventListener('click',function(){"
        "if(!currentUrl){return;}"
        "function showCopyResult(ok){"
        "if(ok){setStatus('Link copied to clipboard.',false);return;}"
        "authUrlText.focus();authUrlText.select();"
        "setStatus('Copy blocked by browser; link selected — press Ctrl+C / Cmd+C.',true);}"
        "if(navigator.clipboard&&navigator.clipboard.writeText){"
        "navigator.clipboard.writeText(currentUrl).then(function(){showCopyResult(true);})"
        ".catch(function(){showCopyResult(fallbackCopy(currentUrl));});"
        "}else{showCopyResult(fallbackCopy(currentUrl));}});"
        "submitBtn.addEventListener('click',function(){"
        "var code=(codeInput.value||'').trim();"
        "if(!code){setStatus('Please paste the authorization code first.',true);return;}"
        "submitBtn.disabled=true;setStatus('Submitting authorization code...',false);"
        "fetch(base+'submit',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({code:code})})"
        ".then(function(r){return r.json().then(function(d){return{ok:r.ok,data:d};});})"
        ".then(function(res){"
        "if(!res.ok){setStatus((res.data&&res.data.error)||'Code was rejected. Please try again.',true);return;}"
        "setStatus('Signed in! Redirecting to Web UI...',false);"
        "window.location.href=home;})"
        ".catch(function(err){setStatus('Submit failed: '+String(err),true);})"
        ".finally(function(){submitBtn.disabled=false;});});"
        "cbBtn.addEventListener('click',function(){"
        "var cbUrl=(cbInput.value||'').trim();"
        "if(!cbUrl){setStatus('Please paste the full localhost callback URL first.',true);return;}"
        "cbBtn.disabled=true;setStatus('Forwarding OAuth callback to local listener...',false);"
        "fetch(base+'callback',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:cbUrl})})"
        ".then(function(r){return r.json().then(function(d){return{ok:r.ok,data:d};});})"
        ".then(function(res){"
        "if(!res.ok){setStatus((res.data&&res.data.error)||'Callback forwarding failed.',true);return;}"
        "setStatus('Callback delivered! Redirecting to Web UI...',false);"
        "window.location.href=home;})"
        ".catch(function(err){setStatus('Callback request failed: '+String(err),true);})"
        ".finally(function(){cbBtn.disabled=false;});});"
        "})();</script></body></html>"
    )
    return web.Response(status=200, text=html, content_type="text/html", charset="utf-8")


async def _signin_get_handler(request: web.Request) -> web.Response:
    ingress_path = normalize_ingress_path(request.headers.get("X-Ingress-Path", ""))
    return _signin_page_response(ingress_path)


def _parse_token_expiry(raw_expiry: Any) -> Optional[float]:
    def _normalize_epoch(val: float) -> float:
        return val / 1000.0 if val > 1e12 else val

    if isinstance(raw_expiry, (int, float)) and not isinstance(raw_expiry, bool):
        return _normalize_epoch(float(raw_expiry))
    if isinstance(raw_expiry, str):
        text = raw_expiry.strip()
        if not text:
            return None
        try:
            return _normalize_epoch(float(text))
        except ValueError:
            pass
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _inspect_oauth_token_file(oauth_token_file: str) -> dict[str, Any]:
    """Inspect token file metadata without ever returning or logging secret values."""
    if not oauth_token_file:
        return {
            "tokenFileConfigured": False,
            "tokenFilePresent": False,
            "tokenFileValidJson": None,
            "hasRefreshToken": None,
            "tokenExpired": None,
            "authenticated": None,
            "reason": "oauth_token_file_not_configured",
        }
    try:
        with open(oauth_token_file, "r", encoding="utf-8", errors="replace") as handle:
            raw = handle.read().strip()
    except FileNotFoundError:
        return {
            "tokenFileConfigured": True,
            "tokenFilePresent": False,
            "tokenFileValidJson": None,
            "hasRefreshToken": None,
            "tokenExpired": None,
            "authenticated": False,
            "reason": "token_file_missing",
        }
    except OSError:
        return {
            "tokenFileConfigured": True,
            "tokenFilePresent": False,
            "tokenFileValidJson": None,
            "hasRefreshToken": None,
            "tokenExpired": None,
            "authenticated": None,
            "reason": "token_file_unreadable",
        }

    if not raw:
        return {
            "tokenFileConfigured": True,
            "tokenFilePresent": False,
            "tokenFileValidJson": None,
            "hasRefreshToken": None,
            "tokenExpired": None,
            "authenticated": False,
            "reason": "token_file_empty",
        }

    if not raw.startswith("{"):
        # Non-JSON opaque token format: do not falsely mark invalid without hub verification.
        return {
            "tokenFileConfigured": True,
            "tokenFilePresent": True,
            "tokenFileValidJson": False,
            "hasRefreshToken": None,
            "tokenExpired": None,
            "authenticated": None,
            "reason": "token_file_opaque_format",
        }

    try:
        data = json.loads(raw)
    except ValueError:
        return {
            "tokenFileConfigured": True,
            "tokenFilePresent": True,
            "tokenFileValidJson": False,
            "hasRefreshToken": None,
            "tokenExpired": None,
            "authenticated": False,
            "reason": "token_file_invalid_json",
        }

    if not isinstance(data, dict):
        return {
            "tokenFileConfigured": True,
            "tokenFilePresent": True,
            "tokenFileValidJson": False,
            "hasRefreshToken": None,
            "tokenExpired": None,
            "authenticated": False,
            "reason": "token_file_not_object",
        }

    has_refresh = bool(data.get("refresh_token") or data.get("refreshToken"))
    has_access = bool(data.get("access_token") or data.get("accessToken") or data.get("token"))
    raw_expiry = next(
        (data[k] for k in ("expiry", "expires_at", "expiresAt", "exp") if data.get(k) not in (None, "")),
        None,
    )
    expiry_ts = _parse_token_expiry(raw_expiry)
    token_expired: Optional[bool] = None if expiry_ts is None else (expiry_ts <= time.time())

    if token_expired is True and not has_refresh:
        authenticated: Optional[bool] = False
        reason = "token_expired_no_refresh"
    elif has_access or has_refresh:
        authenticated = True
        reason = "token_present_refreshable" if (token_expired is True and has_refresh) else "token_present"
    else:
        authenticated = False
        reason = "token_fields_missing"

    return {
        "tokenFileConfigured": True,
        "tokenFilePresent": True,
        "tokenFileValidJson": True,
        "hasRefreshToken": has_refresh,
        "tokenExpired": token_expired,
        "authenticated": authenticated,
        "reason": reason,
    }


async def _signin_status_handler(request: web.Request) -> web.Response:
    """Report real login-session state from the hub plus non-secret token metadata."""
    session: aiohttp.ClientSession = request.app["client_session"]
    target: _UpstreamTarget = request.app["hub_target"]
    auth: HubSessionAuth = request.app["auth"]
    oauth_token_file: str = request.app.get("oauth_token_file", "")

    result: dict[str, Any] = _inspect_oauth_token_file(oauth_token_file)
    result["hubReady"] = False
    result["loginActive"] = False
    result["loginMode"] = ""

    try:
        status, data = await _hub_rpc_post(session, target, auth, GET_LOGIN_SESSION_PATH, {})
        if status == 200 and isinstance(data, dict):
            result["hubReady"] = True
            result["loginActive"] = bool(data.get("active"))
            mode = data.get("mode")
            result["loginMode"] = mode if isinstance(mode, str) else ""
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
        LOGGER.debug("Sign-in status hub check failed: %s", exc)

    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def _signin_start_handler(request: web.Request) -> web.Response:
    session: aiohttp.ClientSession = request.app["client_session"]
    target: _UpstreamTarget = request.app["hub_target"]
    auth: HubSessionAuth = request.app["auth"]

    try:
        status, data = await _hub_rpc_post(session, target, auth, GET_LOGIN_SESSION_PATH, {})
        if status != 200 or not isinstance(data, dict):
            return web.json_response(
                {"error": f"Hub GetLoginSession returned HTTP {status}"},
                status=502,
            )

        if not data.get("active"):
            _schedule_login_task(request.app, _background_login_rpc(session, target, auth))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + LOGIN_POLL_TIMEOUT_S
            while loop.time() < deadline:
                await asyncio.sleep(LOGIN_POLL_INTERVAL_S)
                status, data = await _hub_rpc_post(session, target, auth, GET_LOGIN_SESSION_PATH, {})
                if status == 200 and isinstance(data, dict) and data.get("active"):
                    break
            else:
                return web.json_response(
                    {"error": "Timed out waiting for login session to become active."},
                    status=502,
                )

        if data.get("mode") != LOGIN_MODE_AUTH_CODE:
            sw_status, sw_data = await _hub_rpc_post(
                session,
                target,
                auth,
                SWITCH_LOGIN_MODE_PATH,
                {"openBrowser": False},
            )
            if sw_status != 200 or not isinstance(sw_data, dict):
                return web.json_response(
                    {"error": f"Hub SwitchLoginToAuthCode returned HTTP {sw_status}"},
                    status=502,
                )
            data = sw_data

        auth_url = data.get("authUrl")
        if not isinstance(auth_url, str) or not auth_url:
            return web.json_response(
                {"error": "Hub did not return an authorization URL."},
                status=502,
            )
        return web.json_response({"authUrl": auth_url, "mode": data.get("mode", "")})
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
        LOGGER.warning("Sign-in start failed: %s", exc)
        return web.json_response({"error": f"Hub unavailable: {exc}"}, status=503)


def _validate_callback_url(raw_url: str) -> Optional[str]:
    """Validate and rewrite a local OAuth callback URL to 127.0.0.1, preventing SSRF."""
    try:
        parsed = urlsplit(raw_url.strip())
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme != "http":
        return None
    if parsed.hostname not in ("localhost", "127.0.0.1"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if port is None or port < 1024 or port > 65535 or port in (4400, 8098, 8099):
        return None
    if parsed.path not in ("/auth/callback", "/auth/callback/"):
        return None
    query = f"?{parsed.query}" if parsed.query else ""
    return f"http://127.0.0.1:{port}{parsed.path}{query}"


async def _signin_callback_handler(request: web.Request) -> web.Response:
    """Forward a pasted http://localhost:<port>/auth/callback?... URL inside the container."""
    try:
        payload = await request.json()
    except (ValueError, TypeError, UnicodeDecodeError):
        return web.json_response({"error": "Invalid JSON body."}, status=400)

    if not isinstance(payload, dict):
        return web.json_response({"error": "JSON body must be an object."}, status=400)
    raw_url = payload.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return web.json_response({"error": "Callback URL is required."}, status=400)

    safe_url = _validate_callback_url(raw_url)
    if safe_url is None:
        return web.json_response(
            {"error": "URL must be http://localhost:<port>/auth/callback?... (port 1024-65535)."},
            status=400,
        )

    session: aiohttp.ClientSession = request.app["client_session"]
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with session.get(safe_url, allow_redirects=False, timeout=timeout) as resp:
            if 200 <= resp.status < 400:
                return web.json_response({"ok": True, "status": resp.status})
            return web.json_response(
                {"error": f"Local callback listener returned HTTP {resp.status}."},
                status=502,
            )
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
        return web.json_response(
            {"error": f"Could not reach local callback listener: {exc}"},
            status=502,
        )


async def _signin_submit_handler(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except (ValueError, TypeError, UnicodeDecodeError):
        return web.json_response({"error": "Invalid JSON body."}, status=400)

    if not isinstance(payload, dict):
        return web.json_response({"error": "JSON body must be an object."}, status=400)
    raw_code = payload.get("code")
    if not isinstance(raw_code, str) or not raw_code.strip():
        return web.json_response({"error": "Authorization code is required."}, status=400)
    code = raw_code.strip()

    session: aiohttp.ClientSession = request.app["client_session"]
    target: _UpstreamTarget = request.app["hub_target"]
    auth: HubSessionAuth = request.app["auth"]
    try:
        status, data = await _hub_rpc_post(
            session,
            target,
            auth,
            SUBMIT_LOGIN_CODE_PATH,
            {"code": code},
        )
        body = data if isinstance(data, dict) else {"result": data}
        return web.json_response(body, status=status)
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
        LOGGER.warning("Sign-in submit failed: %s", exc)
        return web.json_response({"error": f"Hub unavailable: {exc}"}, status=503)


def _unavailable_response(has_terminal: bool) -> web.Response:
    terminal_link = ""
    if has_terminal:
        terminal_link = (
            '<p><a href="./_terminal/" '
            'style="color: #89b4fa; text-decoration: underline;">'
            "Open fallback terminal (/_terminal/)</a></p>"
        )
    html = (
        "<!DOCTYPE html>"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta http-equiv="refresh" content="2">'
        "<title>Starting Antigravity Web UI...</title>"
        "</head>"
        '<body style="margin: 0; min-height: 100vh; display: flex; '
        "align-items: center; justify-content: center; "
        "background: #11111b; color: #cdd6f4; "
        'font-family: -apple-system, BlinkMacSystemFont, sans-serif;">'
        '<div style="text-align: center; padding: 2rem;">'
        '<h1 style="margin: 0 0 0.75rem; font-size: 1.5rem;">Starting Antigravity Web UI...</h1>'
        '<p style="margin: 0 0 1rem; color: #a6adc8;">Waiting for the local hub server to become ready.</p>'
        f"{terminal_link}"
        "</div></body></html>"
    )
    return web.Response(status=503, text=html, content_type="text/html", charset="utf-8")


def _strip_mount_from_raw_path(raw_path: str, mount_prefix: str) -> str:
    if "?" in raw_path:
        path_part, query_part = raw_path.split("?", 1)
        suffix = "?" + query_part
    else:
        path_part, suffix = raw_path, ""
    if mount_prefix and _has_path_prefix(path_part, mount_prefix):
        path_part = path_part[len(mount_prefix) :] or "/"
    if not path_part.startswith("/"):
        path_part = "/" + path_part
    return path_part + suffix


def _expects_html(request: web.BaseRequest, path_part: str) -> bool:
    if request.method not in ("GET", "HEAD"):
        return False
    if path_part in ("/", "/index.html"):
        return True
    return "text/html" in request.headers.get("Accept", "").lower()


async def _relay_ws_messages(
    src: aiohttp.ClientWebSocketResponse | web.WebSocketResponse,
    dst: aiohttp.ClientWebSocketResponse | web.WebSocketResponse,
) -> None:
    try:
        async for msg in src:
            if msg.type == aiohttp.WSMsgType.TEXT:
                await dst.send_str(msg.data)
            elif msg.type == aiohttp.WSMsgType.BINARY:
                await dst.send_bytes(msg.data)
            elif msg.type == aiohttp.WSMsgType.PING:
                await dst.ping(msg.data)
            elif msg.type == aiohttp.WSMsgType.PONG:
                await dst.pong(msg.data)
            elif msg.type == aiohttp.WSMsgType.CLOSE:
                reason = msg.extra
                if isinstance(reason, str):
                    reason = reason.encode("utf-8", errors="replace")
                await dst.close(code=msg.data or 1000, message=reason or b"")
                break
            elif msg.type == aiohttp.WSMsgType.ERROR:
                break
    except (aiohttp.ClientError, ConnectionResetError, OSError):
        return


async def _proxy_websocket(
    request: web.Request,
    session: aiohttp.ClientSession,
    target: _UpstreamTarget,
    upstream_path_query: str,
    ingress_path: str,
    *,
    is_hub: bool,
    auth: HubSessionAuth,
    has_terminal: bool,
    mount_prefix: str = "",
) -> web.StreamResponse:
    raw_protocols = request.headers.get("Sec-WebSocket-Protocol", "")
    protocols: List[str] = [p.strip() for p in raw_protocols.split(",") if p.strip()]
    ws_headers = _build_upstream_headers(
        request,
        target,
        ingress_path,
        is_websocket=True,
        expect_html=False,
        mount_prefix=mount_prefix,
    )
    ws_url = target.build_ws_url(upstream_path_query)

    try:
        upstream_ws = await session.ws_connect(
            ws_url,
            headers=ws_headers,
            protocols=protocols or (),
            autoping=False,
            autoclose=False,
        )
    except (aiohttp.ClientError, OSError) as exc:
        if is_hub and getattr(exc, "status", None) == 401 and auth.bootstrap_changed():
            auth.invalidate()
        LOGGER.debug("WebSocket upstream unavailable (%s): %s", ws_url, exc)
        return _unavailable_response(has_terminal)

    negotiated = [upstream_ws.protocol] if upstream_ws.protocol else ()
    client_ws = web.WebSocketResponse(protocols=negotiated, autoping=False, autoclose=False)
    await client_ws.prepare(request)

    t_client = asyncio.create_task(_relay_ws_messages(client_ws, upstream_ws))
    t_upstream = asyncio.create_task(_relay_ws_messages(upstream_ws, client_ws))
    try:
        _done, pending = await asyncio.wait(
            {t_client, t_upstream},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    finally:
        if not upstream_ws.closed:
            await upstream_ws.close()
        if not client_ws.closed:
            await client_ws.close()
    return client_ws


async def _proxy_http(
    request: web.Request,
    session: aiohttp.ClientSession,
    target: _UpstreamTarget,
    upstream_path_query: str,
    ingress_path: str,
    *,
    is_hub: bool,
    auth: HubSessionAuth,
    has_terminal: bool,
    mount_prefix: str = "",
) -> web.StreamResponse:
    path_only = upstream_path_query.split("?", 1)[0]
    if is_hub and request.method == "POST" and path_only == LOGIN_RPC_PATH:
        _schedule_login_task(
            request.app,
            _auto_switch_login_to_auth_code(session, target, auth),
        )
    expect_html = is_hub and _expects_html(request, path_only)
    req_headers = _build_upstream_headers(
        request,
        target,
        ingress_path,
        is_websocket=False,
        expect_html=expect_html,
        mount_prefix=mount_prefix,
    )
    upstream_url = target.build_http_url(upstream_path_query)

    body_data: object = None
    if request.can_read_body:
        if request.content_length is not None and request.content_length == 0:
            body_data = None
        elif request.content_length is not None and request.content_length <= 1024 * 1024:
            body_data = await request.read()
        else:
            body_data = request.content

    try:
        async with session.request(
            request.method,
            upstream_url,
            headers=req_headers,
            data=body_data,
            allow_redirects=False,
        ) as upstream:
            if is_hub and upstream.status == 401 and auth.bootstrap_changed():
                auth.invalidate()

            content_type = upstream.headers.get("Content-Type", "").strip().lower()
            if is_hub and request.method in ("GET", "HEAD") and content_type.startswith("text/html"):
                resp_headers = _build_downstream_headers(
                    upstream.headers,
                    upstream.status,
                    ingress_path,
                    drop_content_encoding=True,
                    mount_prefix=mount_prefix,
                )
                if request.method == "HEAD":
                    return web.Response(status=upstream.status, reason=upstream.reason, headers=resp_headers)
                raw_html = await upstream.read()
                charset = upstream.charset or "utf-8"
                text = raw_html.decode(charset, errors="replace")
                csrf_token = await auth.get_session_token(session)
                rewritten = rewrite_hub_html(text, ingress_path, csrf_token)
                resp_headers["Content-Type"] = "text/html; charset=utf-8"
                return web.Response(
                    status=upstream.status,
                    reason=upstream.reason,
                    headers=resp_headers,
                    body=rewritten.encode("utf-8"),
                )

            resp_headers = _build_downstream_headers(
                upstream.headers,
                upstream.status,
                ingress_path,
                drop_content_encoding=False,
                mount_prefix=mount_prefix,
            )
            stream_resp = web.StreamResponse(
                status=upstream.status,
                reason=upstream.reason,
                headers=resp_headers,
            )
            await stream_resp.prepare(request)
            if request.method != "HEAD" and upstream.status not in (204, 304):
                async for chunk in upstream.content.iter_any():
                    await stream_resp.write(chunk)
            await stream_resp.write_eof()
            return stream_resp
    except (aiohttp.ClientError, OSError) as exc:
        LOGGER.debug("HTTP upstream unavailable (%s): %s", upstream_url, exc)
        return _unavailable_response(has_terminal)


def _create_proxy_handler(
    target: _UpstreamTarget,
    *,
    is_hub: bool,
    mount_prefix: str = "",
):
    async def _handler(request: web.Request) -> web.StreamResponse:
        session: aiohttp.ClientSession = request.app["client_session"]
        auth: HubSessionAuth = request.app["auth"]
        has_terminal: bool = bool(request.app["terminal_url"])
        ingress_path = normalize_ingress_path(request.headers.get("X-Ingress-Path", ""))
        upstream_path_query = _strip_mount_from_raw_path(request.raw_path, mount_prefix)

        if request.headers.get("Upgrade", "").strip().lower() == "websocket":
            return await _proxy_websocket(
                request,
                session,
                target,
                upstream_path_query,
                ingress_path,
                is_hub=is_hub,
                auth=auth,
                has_terminal=has_terminal,
                mount_prefix=mount_prefix,
            )
        return await _proxy_http(
            request,
            session,
            target,
            upstream_path_query,
            ingress_path,
            is_hub=is_hub,
            auth=auth,
            has_terminal=has_terminal,
            mount_prefix=mount_prefix,
        )

    return _handler


async def _terminal_redirect_handler(request: web.Request) -> web.Response:
    ingress_path = normalize_ingress_path(request.headers.get("X-Ingress-Path", ""))
    location = f"{ingress_path}/_terminal/" if ingress_path else "/_terminal/"
    return web.Response(status=302, headers={"Location": location})


async def _on_startup(app: web.Application) -> None:
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
    app["client_session"] = aiohttp.ClientSession(
        timeout=timeout,
        auto_decompress=False,
    )


async def _on_cleanup(app: web.Application) -> None:
    tasks: set[asyncio.Task[Any]] = app.get("login_tasks", set())
    if tasks:
        pending = [t for t in tasks if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        tasks.clear()
    session: Optional[aiohttp.ClientSession] = app.get("client_session")
    if session is not None and not session.closed:
        await session.close()


def create_app(
    hub_url: str,
    token_file: str,
    terminal_url: str = "",
    oauth_token_file: str = "",
) -> web.Application:
    """Create the aiohttp reverse proxy application."""
    cleaned_hub = hub_url.rstrip("/")
    cleaned_terminal = terminal_url.strip().rstrip("/") if terminal_url else ""
    hub_target = _UpstreamTarget(cleaned_hub)

    app = web.Application(client_max_size=64 * 1024 * 1024)
    app["hub_url"] = cleaned_hub
    app["hub_target"] = hub_target
    app["token_file"] = token_file
    app["terminal_url"] = cleaned_terminal
    app["oauth_token_file"] = oauth_token_file
    app["auth"] = HubSessionAuth(cleaned_hub, token_file)
    app["login_tasks"] = set()
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)

    app.router.add_get("/_signin", _signin_get_handler)
    app.router.add_get("/_signin/", _signin_get_handler)
    app.router.add_get("/_signin/status", _signin_status_handler)
    app.router.add_post("/_signin/start", _signin_start_handler)
    app.router.add_post("/_signin/callback", _signin_callback_handler)
    app.router.add_post("/_signin/submit", _signin_submit_handler)

    if cleaned_terminal:
        terminal_target = _UpstreamTarget(cleaned_terminal)
        app.router.add_route("*", "/_terminal", _terminal_redirect_handler)
        app.router.add_route(
            "*",
            "/_terminal/{tail:.*}",
            _create_proxy_handler(terminal_target, is_hub=False, mount_prefix="/_terminal"),
        )

    app.router.add_route("*", "/{tail:.*}", _create_proxy_handler(hub_target, is_hub=True))
    return app


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Antigravity Hub Ingress reverse proxy")
    parser.add_argument(
        "--listen-host",
        default=os.environ.get("INGRESS_LISTEN_HOST", "0.0.0.0"),
        help="Interface to bind the proxy listener",
    )
    parser.add_argument(
        "--listen-port",
        type=int,
        default=int(os.environ.get("INGRESS_LISTEN_PORT", "8099")),
        help="Port to bind the proxy listener",
    )
    parser.add_argument(
        "--hub-url",
        default=os.environ.get("AGY_HUB_URL", "http://127.0.0.1:4400"),
        help="Upstream agy --hub base URL",
    )
    parser.add_argument(
        "--token-file",
        default=os.environ.get("AGY_HUB_TOKEN_FILE", "/tmp/agy-hub-token"),
        help="Path to the agy --hub bootstrap token file",
    )
    parser.add_argument(
        "--terminal-url",
        default=os.environ.get("AGY_TERMINAL_URL", "http://127.0.0.1:8098"),
        help="Upstream ttyd fallback terminal URL (empty disables /_terminal)",
    )
    parser.add_argument(
        "--oauth-token-file",
        default=os.environ.get("AGY_OAUTH_TOKEN_FILE", ""),
        help="Path to the Antigravity OAuth token file for first-run sign-in gating",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> None:
    logging.basicConfig(level=logging.INFO, format="[ingress_proxy] %(levelname)s: %(message)s")
    args = _parse_args(argv)
    app = create_app(args.hub_url, args.token_file, args.terminal_url, args.oauth_token_file)
    LOGGER.info(
        "Listening on %s:%s -> hub=%s terminal=%s",
        args.listen_host,
        args.listen_port,
        args.hub_url,
        args.terminal_url or "disabled",
    )
    web.run_app(app, host=args.listen_host, port=args.listen_port, access_log=None)


if __name__ == "__main__":
    main()
