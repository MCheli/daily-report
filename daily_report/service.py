"""Long-running service: scheduled prints + HTTP API for ad-hoc runs.

Designed to run as a single container on the homelab. Two responsibilities:

1. **Schedule loop** — runs the configured report at a list of daily
   times via the `schedule` library. Configured via `REPORT_TIMES`
   (comma-separated `HH:MM`, 24-hour, in the container's TZ).
2. **HTTP API** on `0.0.0.0:DAILY_REPORT_PORT` (default 8080):
     GET  /health           -> 200 {"status":"ok"}
     GET  /                 -> HTML preview (same renderer as the
                              `preview` command)
     GET  /version.json     -> {"build": "<id>"}; open preview tabs
                              reload when it changes
     POST /trigger          -> run a real print to the thermal printer
                              now. Body: {"sections": ["weather", ...]}
                              omit `sections` (or empty list) for the
                              default order.
     POST /preview          -> render a preview only (no print)
                              same body shape as /trigger.

Auth: if `DAILY_REPORT_API_TOKEN` is set, all POST endpoints require
`Authorization: Bearer <token>`. GET endpoints are always open since
they're behind the homelab's LAN-only nginx anyway.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import schedule

from . import preview, report

DEFAULT_PORT = 8080
# POST bodies are a tiny JSON object ({"sections": [...]}); refuse anything bigger so a
# stray client can't make the handler buffer an arbitrary amount of memory.
MAX_BODY_BYTES = 64 * 1024


def _compute_build_id() -> str:
    """Short hash of the package source. The preview page and everything it
    renders come from these files, so the id changes exactly when a deploy
    ships new code. Computed once at start-up."""
    pkg = Path(__file__).resolve().parent
    h = hashlib.sha256()
    for p in sorted(pkg.rglob("*.py")):
        h.update(p.relative_to(pkg).as_posix().encode() + b"\0")
        h.update(p.read_bytes())
    return h.hexdigest()[:12]


BUILD_ID = _compute_build_id()

# Reloads an open preview tab once a new build is deployed: compares the page's
# <meta name="build-id"> with /version.json when the tab becomes visible,
# regains focus, and every 5 minutes while visible (at most once per 30 s).
_VERSION_CHECK_JS = """\
(function () {
  var meta = document.querySelector('meta[name="build-id"]');
  var current = meta && meta.content;
  if (!current || !window.fetch) return;

  var MIN_GAP_MS = 30 * 1000;
  var POLL_MS = 5 * 60 * 1000;
  var GUARD_KEY = "build-id-reload";
  var lastCheck = 0;
  var pending = null;  // newer build seen while the user was typing; loaded
                       // when the tab next becomes visible

  function typing() {
    var el = document.activeElement;
    if (!el) return false;
    if (el.isContentEditable) return true;
    var tag = el.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
  }

  function reloadTo(next) {
    // Loop guard: one reload per target build per 5 minutes, so a stale pod
    // still serving the old page can't make the tab reload forever.
    try {
      var prev = JSON.parse(sessionStorage.getItem(GUARD_KEY) || "null");
      if (prev && prev.id === next && Date.now() - prev.at < POLL_MS) return;
      sessionStorage.setItem(GUARD_KEY, JSON.stringify({ id: next, at: Date.now() }));
    } catch (e) { /* storage blocked: reload anyway, the throttle still applies */ }
    location.reload();
  }

  function apply(next) {
    if (typing()) { pending = next; return; }
    pending = null;
    reloadTo(next);
  }

  function check(returning) {
    if (document.visibilityState !== "visible") return;
    if (pending) return returning ? reloadTo(pending) : apply(pending);
    var now = Date.now();
    if (now - lastCheck < MIN_GAP_MS) return;
    lastCheck = now;
    fetch("/version.json", { cache: "no-store", credentials: "same-origin", redirect: "manual" })
      .then(function (r) {
        // Ignore errors, auth challenges and redirects (opaque or followed).
        if (r.status !== 200 || r.redirected || r.type === "opaqueredirect") return null;
        return r.json();
      })
      .then(function (data) {
        var next = data && data.build;
        if (typeof next === "string" && next && next !== current) apply(next);
      })
      .catch(function () {});
  }

  document.addEventListener("visibilitychange", function () { check(true); });
  window.addEventListener("focus", function () { check(); });
  window.addEventListener("pageshow", function (e) { if (e.persisted) check(); });
  setInterval(function () { check(); }, POLL_MS);
})();
"""


def _stamp_html(page: str) -> str:
    """Put the build id and the version-check script into a page's <head>."""
    stamp = (f'<meta name="build-id" content="{BUILD_ID}">\n'
             f"<script>\n{_VERSION_CHECK_JS}</script>\n</head>")
    return page.replace("</head>", stamp, 1)


def _bool(env: str, default: bool = False) -> bool:
    v = os.environ.get(env, "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "y", "on")


def _generate_kwargs() -> dict:
    """Pick up the per-section knobs from env so /trigger uses the
    same defaults as the CLI without us re-declaring them everywhere."""
    return {
        "check_urls": _bool("CHECK_URLS"),
        "github_lookback_hours": int(os.environ.get("GITHUB_LOOKBACK_HOURS", 168)),
        "stock_ticker": os.environ.get("STOCK_TICKER", "PTC"),
        "weather_location": os.environ.get("WEATHER_LOCATION", "Ashland,MA"),
        "tallied_days": int(os.environ.get("TALLIED_DAYS", 3)),
    }


def _run_print(sections: list[str] | None) -> dict:
    """Run a real print on the thermal printer. Returns a result dict."""
    started = time.time()
    try:
        report.generate(sections=sections, **_generate_kwargs())
        return {
            "status": "ok",
            "sections": sections or "all",
            "duration_s": round(time.time() - started, 2),
        }
    except Exception as e:
        traceback.print_exc()
        return {
            "status": "error",
            "error": f"{type(e).__name__}: {e}",
            "duration_s": round(time.time() - started, 2),
        }


def _run_preview_only(sections: list[str] | None) -> str:
    """Render a preview to HTML without touching the printer."""
    return preview.generate_preview_html(sections=sections, **_generate_kwargs())


def _scheduled_print() -> None:
    print("[schedule] running daily report ...", flush=True)
    result = _run_print(None)
    print(f"[schedule] {result}", flush=True)


# ---------- HTTP handler ----------

class _Handler(BaseHTTPRequestHandler):
    api_token: str | None = None
    report_kwargs: dict = {}

    # Suppress the default per-request stdout dump; print our own concise line.
    def log_message(self, fmt, *args):
        print(f"[http] {self.address_string()} - {fmt % args}", flush=True)

    # ----- helpers -----

    def _session_value(self) -> str:
        # Derived from the token so the raw bearer token is never handed
        # out in a Set-Cookie to whoever loads the preview page.
        return hmac.new(
            self.api_token.encode(), b"dr_session", hashlib.sha256
        ).hexdigest()

    def _check_auth(self) -> bool:
        if not self.api_token:
            return True
        # Bearer header (CLI, scripts)
        got = self.headers.get("Authorization", "")
        if hmac.compare_digest(got.encode(), f"Bearer {self.api_token}".encode()):
            return True
        # Session cookie set by GET / so the in-browser Print button on
        # the preview page can trigger without exposing the token to JS.
        for chunk in self.headers.get("Cookie", "").split(";"):
            if "=" not in chunk:
                continue
            k, v = chunk.split("=", 1)
            if k.strip() == "dr_session" and hmac.compare_digest(
                v.strip().encode(), self._session_value().encode()
            ):
                return True
        return False

    def _session_cookie_header(self) -> str | None:
        """Return a Set-Cookie value if we should issue a session cookie."""
        if not self.api_token:
            return None
        return (
            f"dr_session={self._session_value()}; HttpOnly; SameSite=Strict; "
            f"Path=/; Max-Age=86400"
        )

    def _read_json(self) -> dict | None:
        """Parse the JSON body. Returns None when the body is too large or
        Content-Length is malformed (the caller answers 413 / 400)."""
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            return None
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return body if isinstance(body, dict) else {}

    def end_headers(self) -> None:
        # Baseline hardening on every response, including the raw 404/500 paths.
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def _send_json(self, code: int, body: dict, *, cache_control: str | None = None) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if cache_control:
            self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, code: int, body: str, *, set_session: bool = False) -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        # Revalidate every load so a deploy is picked up on the next visit.
        self.send_header("Cache-Control", "no-cache")
        if set_session:
            cookie = self._session_cookie_header()
            if cookie:
                self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    # ----- routing -----

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {"status": "ok"})
            return
        if self.path == "/version.json":
            self._send_json(200, {"build": BUILD_ID}, cache_control="no-store")
            return
        # Fast-load shell. Sets the session cookie so the in-browser Print
        # button can call /trigger same-origin without bearer auth.
        if self.path in ("/", "/preview"):
            self._send_html(200, _stamp_html(preview.shell_html()), set_session=True)
            return
        # Heavy work: collect data + render. Returns JSON {html, meta}.
        if self.path == "/render":
            try:
                payload = preview.generate_preview_data(**_generate_kwargs())
                self._send_json(200, payload)
            except Exception:
                err = traceback.format_exc()
                self.send_response(500)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(err.encode("utf-8"))
            return
        if self.path in ("/favicon.ico", "/favicon.png"):
            self.send_response(404); self.end_headers(); return

        self._send_json(404, {"error": f"unknown path: {self.path}"})

    def do_POST(self):
        if not self._check_auth():
            self._send_json(401, {"error": "missing or invalid bearer token"})
            return

        body = self._read_json()
        if body is None:
            self._send_json(413, {"error": f"body must be JSON under {MAX_BODY_BYTES} bytes"})
            return
        sections = body.get("sections") or None
        if sections is not None and not isinstance(sections, list):
            self._send_json(400, {"error": "`sections` must be an array"})
            return

        if self.path == "/trigger":
            self._send_json(200, _run_print(sections))
            return
        if self.path == "/preview":
            try:
                self._send_html(200, _run_preview_only(sections))
            except Exception:
                err = traceback.format_exc()
                self._send_html(
                    500,
                    f"<pre style='color:#faa;background:#2b2b2b;padding:16px'>"
                    f"{html.escape(err)}</pre>",
                )
            return

        self._send_json(404, {"error": f"unknown path: {self.path}"})


# ---------- entry point ----------

def serve(
    port: int | None = None,
    *,
    schedule_times: list[str] | None = None,
    api_token: str | None = None,
) -> None:
    """Start the schedule loop + HTTP API. Blocks until Ctrl-C."""
    port = port or int(os.environ.get("DAILY_REPORT_PORT", DEFAULT_PORT))
    api_token = api_token or os.environ.get("DAILY_REPORT_API_TOKEN")
    if schedule_times is None:
        schedule_times = [
            t.strip() for t in os.environ.get("REPORT_TIMES", "").split(",")
            if t.strip()
        ]

    # Wire the scheduler
    if schedule_times:
        for t in schedule_times:
            schedule.every().day.at(t).do(_scheduled_print)
            print(f"[schedule] daily print at {t}", flush=True)
    else:
        print("[schedule] no REPORT_TIMES configured; "
              "scheduled prints disabled (API still works)", flush=True)

    def _scheduler_loop():
        while True:
            schedule.run_pending()
            time.sleep(30)
    threading.Thread(target=_scheduler_loop, daemon=True).start()

    _Handler.api_token = api_token

    addr = ("0.0.0.0", port)
    httpd = ThreadingHTTPServer(addr, _Handler)
    print(f"daily-report service on http://{addr[0]}:{addr[1]} "
          f"(auth={'on' if api_token else 'off'})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[shutdown] stopping http server", flush=True)
        httpd.shutdown()


if __name__ == "__main__":
    serve()
