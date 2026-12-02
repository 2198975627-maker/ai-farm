"""Loopback office server with owner pairing and scoped member credentials."""
from __future__ import annotations

import json
import mimetypes
import secrets
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .mcp_relay import FarmMCPRelay
from .office_auth import AccessDenied, OfficeAccess
from .office_store import OfficeStore

WEB_DIR = Path(__file__).resolve().parents[1] / "web"
MAX_ACTION_BODY_BYTES = 1_048_576
MAX_UPLOAD_BODY_BYTES = 8 * 1024 * 1024


class OfficeHTTPHandler(BaseHTTPRequestHandler):
    store: OfficeStore
    access: OfficeAccess

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _mcp_token(self) -> str:
        auth = (self.headers.get("Authorization") or self.headers.get("X-API-Key") or "").strip()
        if not auth:
            return ""
        return auth[7:].strip() if auth.lower().startswith("bearer ") else auth

    def _has_bearer_auth(self) -> bool:
        return bool(self._mcp_token()) if urlparse(self.path).path == "/mcp" else self.headers.get("Authorization", "").lower().startswith("bearer ")

    def _origin(self):
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = self.headers.get("Host", "")
        path = urlparse(self.path).path
        mcp_bearer = path == "/mcp" and self._has_bearer_auth()
        if host not in hosts and not mcp_bearer:
            raise AccessDenied("Forbidden Host")
        origin = self.headers.get("Origin")
        allowed = {f"http://{host}"}
        if origin and origin not in allowed:
            parsed = urlparse(origin)
            extension = parsed.scheme in ("chrome-extension", "moz-extension") and parsed.netloc and not parsed.path
            if not (extension and self._has_bearer_auth()):
                raise AccessDenied("Forbidden Origin")
        return origin

    def _can_auto_pair(self) -> bool:
        """Allow automatic pairing only for non-cross-site loopback requests."""
        return (
            bool(getattr(self.server, "auto_pair", False))
            and self.client_address[0] in ("127.0.0.1", "::1")
            and self.headers.get("Sec-Fetch-Site") != "cross-site"
        )

    @staticmethod
    def _session_cookie(session) -> str:
        return f"farm_session={session['token']}; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800"

    def _principal(self, mutate=False):
        path = urlparse(self.path).path
        authorization = self.headers.get("Authorization", "")
        if path == "/mcp":
            token = self._mcp_token()
            if not token:
                raise AccessDenied("Invalid authorization")
            principal = self.access.authenticate(token)
            if principal["role"] == "owner":
                raise AccessDenied("主人只使用本机浏览器会话，不能向成员分发主人凭据。")
            return principal
        if authorization:
            if not authorization.lower().startswith("bearer "):
                raise AccessDenied("Invalid authorization")
            principal = self.access.authenticate(authorization[7:].strip())
            if principal["role"] == "owner":
                raise AccessDenied("主人只使用本机浏览器会话，不能向成员分发主人凭据。")
            return principal
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            raise AccessDenied("Invalid session") from None
        value = cookie.get("farm_session")
        principal = self.access.authenticate(value.value if value else "")
        if principal["role"] != "owner":
            raise AccessDenied("Invalid browser session")
        if mutate and not secrets.compare_digest(self.headers.get("X-Farm-CSRF", ""), principal["csrf"]):
            raise AccessDenied("CSRF check failed")
        return principal

    def _json(self, status, data, cookie=None):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        origin = self.headers.get("Origin")
        if origin and self.headers.get("Authorization", "").startswith("Bearer "):
            try:
                self._origin()
            except AccessDenied:
                pass
            else:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self):
        try:
            self._origin()
        except AccessDenied:
            self._json(403, {"ok": False, "error": "Cross-origin browser requests are not permitted"})
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Farm-CSRF")
        self.end_headers()

    def _events(self, principal):
        self.access.require_owner(principal)
        with self.store._lock:
            if self.server.event_clients >= 8:
                self._json(429, {"ok": False, "error": "Too many open event streams"})
                return
            self.server.event_clients += 1
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.connection.settimeout(15)
            seen = -1
            while True:
                with self.access.lock:
                    self.access._revalidate(principal)
                    remaining = principal["expires"] - time.monotonic()
                with self.store._state_events:
                    if self.server.events_closed:
                        return
                    if seen == self.store._state_revision:
                        self.store._state_events.wait(min(30, max(0, remaining)))
                    if self.server.events_closed:
                        return
                    revision = self.store._state_revision
                with self.access.lock:
                    self.access._revalidate(principal)
                packet = (f"event: state\ndata: {revision}\n\n" if revision != seen else ": keep-alive\n\n")
                self.wfile.write(packet.encode("utf-8"))
                self.wfile.flush()
                seen = revision
        except (AccessDenied, OSError):
            return
        finally:
            with self.store._lock:
                self.server.event_clients -= 1

    def do_GET(self):
        try:
            self._origin()
            path = urlparse(self.path).path
            if path.startswith("/api/icons/"):
                principal = self._principal()
                self.access.require_owner(principal)
                fname = Path(unquote(path[len("/api/icons/"):])).name
                icons_root = (self.store.state_path.parent / "icons").resolve()
                icon_file = (icons_root / fname).resolve()
                if not fname or icon_file.parent != icons_root or not icon_file.is_file():
                    self._json(404, {"ok": False, "error": "Icon not found"})
                    return
                data = icon_file.read_bytes()
                mime, _ = mimetypes.guess_type(str(icon_file))
                self.send_response(200)
                self.send_header("Content-Type", mime or "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/mcp":
                print(f"[MCP] GET {path} accept={self.headers.get('Accept','')} has_tok={bool(self._mcp_token())}", flush=True)
                principal = self._principal()
                if not self._has_bearer_auth():
                    raise AccessDenied("MCP HTTP 端点必须提供成员 Bearer 凭据。")
                accept = self.headers.get("Accept", "")
                if "text/event-stream" in accept:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    self.connection.settimeout(15)
                    self.wfile.write(b"event: endpoint\ndata: /mcp\n\n")
                    self.wfile.flush()
                    while not self.server.events_closed:
                        with self.access.lock:
                            self.access._revalidate(principal)
                        with self.store._state_events:
                            self.store._state_events.wait(20)
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    return
                self._json(200, {"ok": True, "protocol": "mcp", "endpoint": "/mcp"})
                return
            if path.startswith("/api/"):
                principal = self._principal()
                if path == "/api/session":
                    self.access.require_owner(principal)
                    self._json(200, {"ok": True, "csrf": principal["csrf"]})
                elif path == "/api/connections":
                    self._json(200, {"ok": True, "connections": self.access.connections(principal)})
                elif path == "/api/state":
                    self._json(200, {"ok": True, **self.access.snapshot(principal)})
                elif path == "/api/events":
                    self._events(principal)
                else:
                    self._json(404, {"ok": False, "error": "Unknown endpoint"})
                return
            root = WEB_DIR.resolve()
            target = (root / ("index.html" if path == "/" else unquote(path).lstrip("/"))).resolve()
            if not target.is_relative_to(root):
                self._json(403, {"ok": False, "error": "Forbidden"})
                return
            if not target.is_file():
                self._json(404, {"ok": False, "error": "Not found"})
                return
            content = target.read_bytes()
            mime, _ = mimetypes.guess_type(str(target))
            auto_cookie = None
            if path in ("/", "/index.html") and self._can_auto_pair():
                has_valid_session = False
                try:
                    self._principal()
                    has_valid_session = True
                except AccessDenied:
                    pass
                if not has_valid_session:
                    auto_cookie = self._session_cookie(self.access.auto_pair_owner())
            self.send_response(200)
            ct = mime or "application/octet-stream"
            if ct.startswith("text/") or ct in ("application/javascript", "application/json"):
                ct = f"{ct}; charset=utf-8"
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(content)))
            if auto_cookie:
                self.send_header("Set-Cookie", auto_cookie)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(content)
        except AccessDenied as error:
            self._json(401 if str(error).startswith("请先") else 403, {"ok": False, "error": str(error)})

    def do_POST(self):
        try:
            self._origin()
            if self.headers.get("Transfer-Encoding"):
                raise ValueError("Transfer-Encoding is not supported")
            path = urlparse(self.path).path
            max_bytes = MAX_UPLOAD_BODY_BYTES if path == "/api/upload" else MAX_ACTION_BODY_BYTES
            length = int(self.headers.get("Content-Length", "0"))
            if length > max_bytes:
                self._json(413, {"ok": False, "error": "Request body too large"})
                return
            if length < 0 or self.headers.get_content_type() != "application/json":
                raise ValueError("Expected a JSON request")
            principal = None if path in ("/api/pair", "/api/auto-pair") else self._principal(mutate=True)
            self.connection.settimeout(15)
            request = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(request, dict) and not (path == "/mcp" and isinstance(request, list)):
                raise ValueError("Expected a JSON object")
            if path == "/mcp":
                print(f"[MCP] POST {path} has_tok={bool(self._mcp_token())} ct={self.headers.get_content_type()}", flush=True)
                if not self._has_bearer_auth():
                    raise AccessDenied("MCP HTTP 端点必须提供成员 Bearer 凭据。")
                relay = FarmMCPRelay(_PrincipalMCPBackend(self.access, principal))
                session_id = self.headers.get("Mcp-Session-Id") or secrets.token_hex(16)
                if isinstance(request, list):
                    responses = [r for r in (relay.handle_request(item) for item in request) if r is not None]
                    resp = responses if responses else None
                else:
                    resp = relay.handle_request(request)
                if resp is None:
                    self.send_response(202)
                    self.send_header("Mcp-Session-Id", session_id)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Mcp-Session-Id", session_id)
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    self.wfile.write(raw)
            elif path == "/api/auto-pair":
                if not self._can_auto_pair():
                    raise AccessDenied("自动配对仅限本机回环访问。")
                session = self.access.auto_pair_owner()
                self._json(200, {"ok": True, "csrf": session["csrf"]}, self._session_cookie(session))
            elif path == "/api/pair":
                session = self.access.pair_owner(request.get("code"))
                self._json(200, {"ok": True, "csrf": session["csrf"]}, self._session_cookie(session))
            elif path == "/api/connections":
                self._json(200, {"ok": True, **self.access.issue_member(principal, request)})
            elif path == "/api/revoke":
                self._json(200, {"ok": True, **self.access.revoke(principal, request.get("credential_id"))})
            elif path == "/api/logout":
                self.access.revoke(principal, principal["id"])
                self._json(200, {"ok": True}, "farm_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
            elif path == "/api/upload":
                self.access.require_owner(principal)
                self._json(200, {"ok": True, "attachment": self.store.uploadattachment(request)})
            elif path == "/api/action":
                action, payload = request.get("action"), request.get("payload", {})
                if not isinstance(action, str) or not isinstance(payload, dict):
                    raise ValueError("Invalid action or payload")
                action = action.strip().lower()
                result = self.access.action(principal, action, payload)
                response = {"ok": True, "action": action, "result": result}
                if principal["role"] == "owner":
                    response["snapshot"] = self.access.snapshot(principal)
                self._json(200, response)
            else:
                self._json(404, {"ok": False, "error": "Unknown endpoint"})
        except AccessDenied as error:
            self._json(401 if str(error).startswith("请先") else 403, {"ok": False, "error": str(error)})
        except (ValueError, KeyError, TypeError) as error:
            self._json(400, {"ok": False, "error": str(error)})
        except Exception:
            self._json(500, {"ok": False, "error": "操作未确认完成，请核查任务状态；不要盲目重试。"})

    def do_DELETE(self):
        try:
            self._origin()
            path = urlparse(self.path).path
            if path != "/mcp":
                self._json(405, {"ok": False, "error": "Method not allowed"})
                return
            self._principal(mutate=True)
            if not self._has_bearer_auth():
                raise AccessDenied("MCP HTTP 端点必须提供成员 Bearer 凭据。")
            self._json(200, {"ok": True})
        except AccessDenied as error:
            self._json(401 if str(error).startswith("请先") else 403, {"ok": False, "error": str(error)})


class _PrincipalMCPBackend:
    """Adapts OfficeAccess + authenticated member principal for HTTP MCPRelay."""

    def __init__(self, access: OfficeAccess, principal: dict[str, Any]):
        self._access = access
        self._principal = principal

    def snapshot(self) -> dict[str, Any]:
        return self._access.snapshot(self._principal)

    def action(self, name: str, payload: dict[str, Any]) -> Any:
        return self._access.action(self._principal, name, payload)


def create_server(host: str = "127.0.0.1", port: int = 8765, state_path: Path | None = None, auto_pair: bool = False) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("办公室只能绑定本机 loopback 地址。")
    store = OfficeStore(state_path=state_path)

    class BoundHandler(OfficeHTTPHandler):
        pass

    BoundHandler.store = store
    BoundHandler.access = OfficeAccess(store)
    class OfficeServer(ThreadingHTTPServer):
        def server_close(self):
            # Revoke/wake waiters before ThreadingMixIn joins request threads.
            with store._state_events:
                self.events_closed = True
                store._state_events.notify_all()
            try:
                store.closeautomation()
            except AttributeError:
                pass
            try:
                BoundHandler.access.collaboration.close()
            finally:
                super().server_close()

    server = OfficeServer((host, port), BoundHandler)
    server.access = BoundHandler.access
    server.event_clients = 0
    server.events_closed = False
    server.auto_pair = bool(auto_pair)
    return server


def _copy_to_clipboard(text: str) -> bool:
    import subprocess
    import sys
    try:
        if sys.platform == "win32":
            proc = subprocess.run(["clip"], input=text, text=True, check=False, timeout=3)
            return proc.returncode == 0
        if sys.platform == "darwin":
            proc = subprocess.run(["pbcopy"], input=text, text=True, check=False, timeout=3)
            return proc.returncode == 0
        for cmd in (["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
            proc = subprocess.run(cmd, input=text, text=True, check=False, timeout=3)
            if proc.returncode == 0:
                return True
    except Exception:
        pass
    return False


def run_office_server(host: str = "127.0.0.1", port: int = 8765, state_path: Path | None = None, open_browser: bool = True, auto_pair: bool = True) -> None:
    import webbrowser
    server = create_server(host, port, state_path, auto_pair=auto_pair)
    url = f"http://{host}:{server.server_address[1]}"
    print(f"AI 农场办公室已启动: {url}", flush=True)
    if auto_pair:
        print("已开启本机打开即自动配对（无需手动输入配对码）。", flush=True)
    else:
        copied = _copy_to_clipboard(server.access.pair_code)
        print(f"本机一次性配对码（10 分钟有效，不要分享）: {server.access.pair_code}", flush=True)
        if copied:
            print("配对码已自动复制到剪贴板。", flush=True)
    print("按 Ctrl+C 停止服务。", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
