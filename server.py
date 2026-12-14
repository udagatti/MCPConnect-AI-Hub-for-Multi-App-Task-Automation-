"""Zero-dependency HTTP server (standard library only). Run: python server.py  ->  http://127.0.0.1:8000
Accounts are ON by default (each user gets a separate, encrypted data folder). MCPCONNECT_AUTH=off = single local user.
Behind HTTPS (Caddy/nginx) set MCPCONNECT_HTTPS=1 so the session cookie gets the Secure flag."""
import json
import mimetypes
import os
import re
import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import config
from auth import AuthStore, RateLimiter
from orchestrator import Hub

STATIC = Path(__file__).resolve().parent / "static"
COOKIE = "mc_session"


class App:
    def __init__(self, hub=None, data_dir=None, auth=True, env=None, rate_per_min=None):
        self.env = os.environ if env is None else env
        self.dir = Path(data_dir or config.DATA_DIR)
        self.single = hub or (None if auth else Hub(self.dir, env=env))
        self.auth = AuthStore(self.dir / "auth.db") if (auth and not hub) else None
        self.hubs, self.locks, self.guard = {}, {}, threading.RLock()
        self.limiter = RateLimiter(rate_per_min or config.RATE_LIMIT_PER_MIN)
        self.login_limiter = RateLimiter(10)

    def hub_for(self, user):
        if self.single:
            return self.single, self.locks.setdefault("single", threading.RLock())
        with self.guard:
            uid = user["id"]
            if uid not in self.hubs:
                self.hubs[uid] = Hub(self.dir / "users" / str(uid), env=self.env)
                self.locks[uid] = threading.RLock()
            return self.hubs[uid], self.locks[uid]


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj, ctype="application/json", extra=None):
            data = obj if isinstance(obj, bytes) else json.dumps(obj, default=str).encode()
            self.send_response(code)
            for k, v in {"Content-Type": ctype, "Content-Length": str(len(data)), "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
                         "Referrer-Policy": "strict-origin-when-cross-origin", "X-Frame-Options": "DENY", **(extra or {})}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 20000:
                raise ValueError("Request too large")
            return json.loads(self.rfile.read(n) or b"{}")

        def _token(self):
            c = SimpleCookie(self.headers.get("Cookie", ""))
            return c[COOKIE].value if COOKIE in c else None

        def _same_origin(self):
            o = self.headers.get("Origin")
            return not o or o.split("//")[-1] == self.headers.get("Host")

        def _cookie(self, token, clear=False):
            secure = "; Secure" if app.env.get("MCPCONNECT_HTTPS") == "1" else ""
            return {"Set-Cookie": f"{COOKIE}={'' if clear else token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={0 if clear else 604800}{secure}"}

        def _user(self):
            if not app.auth:
                return {"id": 0, "username": "local"}
            return app.auth.user_for(self._token())

        def do_GET(self):
            path = self.path.split("?")[0]
            try:
                if path == "/api/me":
                    u = self._user()
                    return self._send(200, {"auth": bool(app.auth), "user": u["username"] if u else None})
                if path.startswith("/api/"):
                    u = self._user()
                    if not u:
                        return self._send(401, {"error": "Please log in."})
                    hub, lock = app.hub_for(u)
                    with lock:
                        if path == "/api/state":
                            return self._send(200, hub.state())
                        m = re.match(r"^/api/trips/([\w-]+)$", path)
                        if m:
                            st = hub.trips.status(m.group(1))
                            return self._send(200 if st else 404, st or {"error": "Unknown trip"})
                        if path == "/api/logs":
                            return self._send(200, hub.audit.recent(80))
                        if path == "/api/metrics":
                            return self._send(200, hub.audit.metrics())
                    return self._send(404, {"error": "Not found"})
                f = STATIC / ("index.html" if path in ("/", "") else path.lstrip("/"))
                if f.resolve().parent == STATIC.resolve() and f.is_file():
                    return self._send(200, f.read_bytes(), mimetypes.guess_type(str(f))[0] or "text/plain")
                self._send(404, {"error": "Not found"})
            except Exception as e:
                self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def do_POST(self):
            if not self._same_origin():
                return self._send(403, {"error": "Cross-origin request blocked"})
            path, ip = self.path.split("?")[0], self.client_address[0]
            try:
                b = self._body()
                if path in ("/api/register", "/api/login", "/api/logout") and app.auth:
                    ok, wait = app.login_limiter.allow(ip)
                    if not ok:
                        return self._send(429, {"error": "Too many requests"}, extra={"Retry-After": str(wait)})
                    if path == "/api/logout":
                        app.auth.logout(self._token())
                        return self._send(200, {"ok": True}, extra=self._cookie("", clear=True))
                    if path == "/api/register":
                        uid, msg = app.auth.register(b.get("username"), b.get("password"))
                        if not uid:
                            return self._send(400, {"error": msg})
                    tok, msg = app.auth.login(b.get("username"), b.get("password"), ip)
                    if not tok:
                        return self._send(401, {"error": msg})
                    return self._send(200, {"ok": True, "user": b.get("username")}, extra=self._cookie(tok))
                u = self._user()
                if not u:
                    return self._send(401, {"error": "Please log in."})
                if path in ("/api/prompt", "/api/confirm", "/api/apps"):
                    ok, wait = app.limiter.allow(("u", u["id"]))
                    if not ok:
                        return self._send(429, {"error": "Slow down: too many requests. Try again shortly."}, extra={"Retry-After": str(wait)})
                hub, lock = app.hub_for(u)
                with lock:
                    if path == "/api/prompt":
                        return self._send(200, hub.handle_prompt(str(b.get("prompt", ""))))
                    if path == "/api/confirm":
                        return self._send(200, hub.confirm_action(str(b.get("action_id")), str(b.get("signature"))))
                    if path == "/api/decline":
                        return self._send(200, hub.decline(str(b.get("action_id"))))
                    if path == "/api/addresses":
                        r = hub.save_address(b.get("label"), b.get("address"), b.get("lat"), b.get("lng"))
                        return self._send(200 if r["ok"] else 400, r)
                    if path == "/api/settings":
                        r = hub.set_settings(b)
                        return self._send(200 if r["ok"] else 400, r)
                    if path == "/api/apps":
                        return self._send(200, hub.registry.attach(b).manifest())
                    m = re.match(r"^/api/apps/([\w-]+)/enabled$", path)
                    if m:
                        return self._send(200, {"ok": hub.registry.set_enabled(m.group(1), b.get("enabled", True))})
                    m = re.match(r"^/api/trips/([\w-]+)/cancel$", path)
                    if m:
                        return self._send(200, {"ok": hub.trips.cancel(m.group(1))})
                self._send(404, {"error": "Not found"})
            except (ValueError, KeyError, json.JSONDecodeError) as e:
                self._send(400, {"error": str(e)})
            except Exception as e:
                self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def do_DELETE(self):
            m = re.match(r"^/api/(addresses|apps)/([\w %-]+)$", self.path.split("?")[0])
            u = self._user()
            if not m or not self._same_origin():
                return self._send(404, {"error": "Not found"})
            if not u:
                return self._send(401, {"error": "Please log in."})
            hub, lock = app.hub_for(u)
            with lock:
                if m.group(1) == "addresses":
                    hub.store.delete_place(m.group(2).replace("%20", " "))
                    return self._send(200, {"ok": True})
                return self._send(200, {"ok": hub.registry.detach(m.group(2))})
    return Handler


def serve(hub=None, host="127.0.0.1", port=8000, data_dir=None, auth=None, env=None, rate_per_min=None):
    if auth is None:
        auth = (os.environ if env is None else env).get("MCPCONNECT_AUTH", "on") != "off"
    app = App(hub=hub, data_dir=data_dir, auth=auth, env=env, rate_per_min=rate_per_min)
    srv = ThreadingHTTPServer((host, port), make_handler(app))
    srv.app = app
    return srv


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    srv = serve(port=port)
    print(f"MCPConnect running at http://127.0.0.1:{port}  (accounts {'ON' if srv.app.auth else 'OFF'}; Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
