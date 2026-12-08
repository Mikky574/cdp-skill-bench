"""Declarative local Mock HTTP upstream server for service-delivery grading."""
from __future__ import annotations

import http.server
import json
import socketserver
import threading
import urllib.parse


class MockUpstream:
    def __init__(self, spec: dict):
        self.spec = spec
        self.hits = []
        self.enabled = True
        self._httpd = None
        self._thread = None
        self.port = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if not parent.enabled:
                    self.connection.close()
                    return
                parsed = urllib.parse.urlsplit(self.path)
                expected_path = parent.spec.get("path", "/api/search")
                if parsed.path != expected_path:
                    self.send_response(404)
                    self.end_headers()
                    return
                param_name = parent.spec.get("queryParam", "q")
                params = dict(urllib.parse.parse_qsl(parsed.query))
                q = params.get(param_name, "").strip()
                parent.hits.append({"path": parsed.path, "q": q})
                if not q:
                    body = json.dumps({"error": "missing_query"}).encode("utf-8")
                    self.send_response(400)
                else:
                    body = json.dumps({
                        "query": q,
                        "total": 2,
                        "items": [
                            {"title": f"{q} Guide", "url": f"https://bench.example.test/docs/{urllib.parse.quote(q)}", "snippet": f"Reference for {q}"},
                            {"title": f"{q} Spec", "url": f"https://bench.example.test/spec/{urllib.parse.quote(q)}", "snippet": f"API spec for {q}"},
                        ],
                    }, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
