"""Local review app. Standard library only: `python -m sync serve`.

GET  /                              the review page
GET  /api/state                     queue, clean matches, history, last run
POST /api/proposals/<id>/approve    {note, survivor_id?}  -> writes to the CRM
POST /api/proposals/<id>/reject     {note}                -> records the decision, no write
POST /api/run                       run the pipeline now (read only)
"""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config, pipeline
from .apply import StaleProposal, apply_proposal, reject_proposal
from .crm import CRMError
from .store import Store

STATIC = Path(__file__).parent / "static"
WRITE_LOCK = threading.Lock()  # one approval or run at a time
ACTION_RE = re.compile(r"^/api/proposals/(\d+)/(approve|reject)$")


class Handler(BaseHTTPRequestHandler):
    store = None

    def _send(self, status, body, content_type="application/json"):
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _state(self):
        state = self.store.snapshot()
        state["operator"] = config.TARGET_PARENT_NAME
        state["site_url"] = config.BASE_URL
        # The CRM browser link carries the personal token, so it is built here at runtime and never stored.
        state["crm_browser"] = f"{config.BASE_URL}/crm/{config.CRM_TOKEN}/accounts/"
        return state

    def do_GET(self):
        if self.path == "/":
            self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
            with WRITE_LOCK:
                state = self._state()
            self._send(200, state)
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        # Custom header that a cross-site form post cannot set: only this page can trigger writes.
        if self.headers.get("X-Review-App") != "1":
            return self._send(403, {"error": "forbidden"})
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        action = ACTION_RE.match(self.path)
        try:
            with WRITE_LOCK:
                if self.path == "/api/run":
                    lines = []
                    pipeline.run(store=self.store, log=lines.append)
                    return self._send(200, {"ok": True, "log": lines, "state": self._state()})
                if not action:
                    return self._send(404, {"error": "not found"})
                proposal_id, verb = int(action.group(1)), action.group(2)
                if verb == "approve":
                    apply_proposal(self.store, proposal_id, body.get("note", ""), body.get("survivor_id"))
                else:
                    reject_proposal(self.store, proposal_id, body.get("note", ""))
            self._send(200, {"ok": True, "state": self._state()})
        except StaleProposal as error:
            self._send(409, {"error": f"Not applied, the CRM changed: {error}. Run the sync again for a fresh proposal.", "state": self._state()})
        except (CRMError, ValueError, RuntimeError) as error:
            self._send(400, {"error": str(error), "state": self._state()})

    def log_message(self, fmt, *args):
        pass


def serve(port=8765):
    Handler.store = Store()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Review app: http://127.0.0.1:{port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
