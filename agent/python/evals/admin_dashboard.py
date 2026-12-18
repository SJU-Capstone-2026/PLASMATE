"""Serve the private automatic-improvement dashboard on localhost."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from urllib.parse import urlsplit

from .dashboard_data import list_runs, read_arm, registry_for, run_details

ASSETS = Path(__file__).with_name("dashboard")
FILES = {"/": ("index.html", "text/html"), "/dashboard.css": ("dashboard.css", "text/css"),
         "/dashboard.js": ("dashboard.js", "text/javascript")}


def handler_for(baseline, registry):
    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def respond(self, status, data=b"", media="text/plain"):
            self.send_response(status)
            self.send_header("Content-Type", media + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            port = self.server.server_port
            if self.headers.get("Host") not in {f"localhost:{port}", f"127.0.0.1:{port}"}:
                self.respond(403)
                return
            path = urlsplit(self.path).path
            if path.startswith("/api/") and self.headers.get("Sec-Fetch-Site") == "cross-site":
                self.respond(403)
                return
            try:
                if path in FILES:
                    file, mime = FILES[path]
                    self.respond(200, (ASSETS / file).read_bytes(), mime)
                    return
                if path == "/api/baseline":
                    data = baseline
                elif path == "/api/runs":
                    data = list_runs(registry)
                elif path.startswith("/api/runs/"):
                    data = run_details(registry, path.removeprefix("/api/runs/"))
                else:
                    self.respond(404)
                    return
                self.respond(200, json.dumps(data, ensure_ascii=False).encode(), "application/json")
            except FileNotFoundError:
                self.respond(404)
            except (OSError, ValueError, KeyError):
                self.respond(500)

    return DashboardHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--port", default=8786, type=int)
    args = parser.parse_args()
    baseline = read_arm(args.baseline)
    registry = registry_for(args.baseline)
    with ThreadingHTTPServer(("127.0.0.1", args.port),
                             handler_for(baseline, registry)) as server:
        print(f"PLASMATE 관리자 대시보드 http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
