"""A local server that answers like Horizon and Soroban RPC."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


class FakeStellar:
    """Serves fixed payments, one asset record and pages of contract events."""

    def __init__(self, payments=(), assets=(), event_pages=(), failures=()):
        self.payments = list(payments)
        self.assets = list(assets)
        self.event_pages = list(event_pages)
        self.failures = list(failures)  # statuses to send before answering
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fake.requests.append(self.path)
                if fake.failures:
                    self._send(fake.failures.pop(0), {})
                    return
                url = urlparse(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                records = fake.assets
                if url.path.endswith("/payments"):
                    after = int(query.get("cursor", "0"))
                    limit = int(query["limit"])
                    records = [p for p in fake.payments if int(p["paging_token"]) > after][:limit]
                self._send(200, {"_embedded": {"records": records}})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append(body)
                if body["method"] == "getHealth":
                    result = {"status": "healthy", "oldestLedger": 100, "latestLedger": 300}
                else:
                    result = fake.event_pages.pop(0)
                self._send(200, {"jsonrpc": "2.0", "id": body["id"], "result": result})

            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
