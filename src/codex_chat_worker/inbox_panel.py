"""Authenticated loopback inbox UI. No endpoint can invoke an agent or send."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
from importlib.resources import files
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit

from .models import WorkerError
from .passive_inbox import read_inbox


def make_server(cfg):
    if not cfg.session_inbox_only or cfg.delivery_enabled or cfg.mode != "draft":
        raise WorkerError("panel_requires_inbox_only")
    token, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    page = files("codex_chat_worker").joinpath("inbox.html").read_text(encoding="utf-8").replace("__NONCE__", nonce).encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "LocalInbox"

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, *args):
            pass  # Requests can contain private selectors.

        def respond(self, status, body=b"", content_type="application/json; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'nonce-" + nonce + "'; "
                             "style-src 'nonce-" + nonce + "'; connect-src 'self'; "
                             "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            host = "127.0.0.1:" + str(self.server.server_port)
            if (self.headers.get("Host") != host
                    or self.headers.get("Origin", "http://" + host) != "http://" + host
                    or self.headers.get("Sec-Fetch-Site", "none") not in {"none", "same-origin"}):
                self.respond(403)
                return
            target = urlsplit(self.path)
            if target.path == "/" and not target.query:
                self.respond(200, page, "text/html; charset=utf-8")
                return
            if target.path != "/api/inbox":
                self.respond(404)
                return
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode("utf-8"),
                                       ("Bearer " + token).encode("ascii")):
                self.respond(401)
                return
            try:
                query = parse_qs(target.query, strict_parsing=True, max_num_fields=2)
                if set(query) - {"limit", "before"} or any(len(v) != 1 for v in query.values()):
                    raise ValueError()
                payload = read_inbox(cfg, limit=int(query.get("limit", ["50"])[0]),
                                     before=int(query["before"][0]) if "before" in query else None)
                self.respond(200, json.dumps(payload, ensure_ascii=False).encode())
            except (ValueError, WorkerError):
                self.respond(400, b'{"error":"local_inbox_read_failed"}')

        def do_POST(self):
            self.respond(405)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    return server, f"http://127.0.0.1:{server.server_port}/#token={token}"


@contextmanager
def running_panel(cfg):
    server, url = make_server(cfg)
    path = cfg.state_dir / "inbox-panel.json"
    temporary = None
    thread = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            os.chmod(handle.fileno(), 0o600)
            json.dump(dict(url=url, automatic_ai=False, pid=os.getpid()), handle)
        os.replace(temporary, path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield url
    finally:
        if thread is not None and thread.is_alive():
            server.shutdown()
            thread.join(timeout=5)
        server.server_close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        try:
            if json.loads(path.read_text())["url"] == url:
                path.unlink()
        except (OSError, ValueError, KeyError):
            pass


def serve_worker(cfg, config_path):
    from .cli import main
    with running_panel(cfg):
        return main(["--config", str(config_path), "session-run"])
