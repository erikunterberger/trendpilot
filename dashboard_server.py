"""Local server for the dashboard — serves the static files and exposes
/api/refresh-prices for the manual Refresh button and /api/risk for the
paper risk-level slider (GET reads it, POST saves it for the next run).

Run with: venv\\Scripts\\python.exe dashboard_server.py
Then open: http://localhost:8765

Opening dashboard/index.html directly (double-click) still works for
viewing, but the Refresh button only works when the page is loaded through
this server, since a plain file:// page has nothing to call.
"""
import json
import sys
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from src.analysis import strategy
from src.report.dashboard import DASHBOARD_DIR, refresh_prices_only

PORT = 8765
ALLOWED_HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
# Writes must carry this header. A page on another site can't send a custom
# header to this server without a CORS preflight, which is never approved,
# so only the dashboard itself can change the risk level.
WRITE_HEADER = "X-TrendPilot"


def risk_state() -> dict:
    autotrade = strategy.paper_autotrade_on()
    return {
        "saved": strategy.saved_risk_level(),
        "next_run": strategy.paper_risk_level() if autotrade else 1,
        "paper_autotrade": autotrade,
        "max": strategy.MAX_RISK_LEVEL,
        "levels": strategy.risk_levels_table(),
    }


class DashboardHandler(SimpleHTTPRequestHandler):
    # HTTP/1.0 (the default) closes the socket right after each response. On
    # Windows that intermittently reset the connection before a large file
    # finished sending: chart.umd.min.js (207 KB) arrived truncated, Chart was
    # undefined, and app.js died before rendering most of the page. Measured:
    # 5 of 75 parallel downloads truncated under HTTP/1.0, 0 of 75 under 1.1.
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(DASHBOARD_DIR), **kwargs)

    def end_headers(self):
        # Without this, browsers guessed how long to cache data.js from its
        # age — a two-month-old file got cached for days, so a fresh agent
        # run didn't show up until a hard refresh. "no-cache" makes the
        # browser check with the server every time (a 304 if unchanged).
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_GET(self):
        if self.path == "/api/refresh-prices":
            self._handle_refresh()
        elif self.path == "/api/risk":
            self._json(200, risk_state())
        else:
            super().do_GET()

    def do_POST(self):
        # Read the body before any early answer: on Windows, closing a socket
        # with unread request data resets the connection instead of
        # delivering the response.
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 1024:
            return self._json(413, {"error": "request too large"})
        raw = self.rfile.read(length) if length else b""
        if self.path != "/api/risk":
            return self._json(404, {"error": "not found"})
        # DNS-rebinding guard: only requests addressed to this local server.
        if self.headers.get("Host") not in ALLOWED_HOSTS or self.headers.get(WRITE_HEADER) != "1":
            return self._json(403, {"error": "forbidden"})
        try:
            body = json.loads(raw or b"{}")
            level = strategy.save_risk_level(body.get("level") if isinstance(body, dict) else None)
        except (ValueError, TypeError) as e:
            return self._json(400, {"error": str(e)})
        print(f"[risk] saved level {level} for the next run")
        self._json(200, risk_state())

    def _json(self, status: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _handle_refresh(self):
        try:
            portfolio = refresh_prices_only()
            body = json.dumps(portfolio).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:  # noqa: BLE001 - surface any failure to the button
            print(f"[refresh] ERROR: {e!r}")
            error = json.dumps({"error": str(e)}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(error)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(error)

    def log_message(self, format, *args):
        # Base class calls this with non-string args (e.g. an HTTPStatus enum)
        # on error responses -- stringify everything so logging itself never
        # crashes the request it's trying to log.
        print(f"[{self.address_string()}] {format % args}")


if __name__ == "__main__":
    server = ThreadingHTTPServer(("localhost", PORT), DashboardHandler)
    url = f"http://localhost:{PORT}"
    print(f"Dashboard server running at {url}  (Ctrl+C to stop)")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
