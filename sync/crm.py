"""Thin CRM API client.

The pipeline builds it with read_only=True, so a proposal run cannot write even
by accident. Only the approval path (apply.py) gets a writable client.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config

MUTABLE_FIELDS = {
    "name", "parent_id", "status", "note", "care_type", "phone", "billing_street",
    "billing_city", "billing_state", "billing_zip", "chow_current_account", "duplicate_of_account",
}


class CRMError(RuntimeError):
    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status, self.body = status, body


class CRM:
    def __init__(self, token=None, read_only=True, audit=None):
        self.token = token or config.CRM_TOKEN
        if not self.token:
            raise CRMError("CRM_TOKEN is not set. Copy .env.example to .env and paste your token.")
        self.read_only = read_only
        self.audit = audit  # callable(method, path, body, status, response) for writes

    def _request(self, method, path, body=None, retries=0):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            config.API_URL + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                     "User-Agent": config.USER_AGENT},
        )
        for attempt in range(retries + 1):
            try:
                with urllib.request.urlopen(request, timeout=config.HTTP_TIMEOUT) as response:
                    return response.status, json.loads(response.read().decode() or "null")
            except urllib.error.HTTPError as error:
                text = error.read().decode(errors="replace")
                if error.code >= 500 and attempt < retries:
                    time.sleep(1 + attempt)
                    continue
                raise CRMError(f"{method} {path} -> HTTP {error.code}: {text[:300]}", error.code, text)
            except (urllib.error.URLError, TimeoutError) as error:
                if attempt < retries:
                    time.sleep(1 + attempt)
                    continue
                raise CRMError(f"{method} {path} failed: {error}")

    # reads (safe to retry)
    def _list(self, resource):
        rows, page = [], 1
        while True:
            _, payload = self._request("GET", f"/{resource}?page={page}&page_size=100", retries=2)
            rows.extend(payload["data"])
            if not payload["data"] or len(rows) >= payload.get("total", 0):
                return rows
            page += 1

    def list_accounts(self):
        return self._list("accounts")

    def list_contacts(self):
        return self._list("contacts")

    def get_account(self, account_id):
        return self._request("GET", f"/accounts/{urllib.parse.quote(account_id)}", retries=2)[1]

    # writes (never retried blindly; apply.py decides)
    def _write(self, method, path, body):
        if self.read_only:
            raise CRMError("this CRM client is read only; writes happen only on approval")
        unknown = set(body) - MUTABLE_FIELDS
        if unknown:
            raise CRMError(f"refusing to send non-mutable fields: {sorted(unknown)}")
        try:
            status, response = self._request(method, path, body)
        except CRMError as error:
            if self.audit:
                self.audit(method, path, body, error.status, error.body or str(error))
            raise
        if self.audit:
            self.audit(method, path, body, status, response)
        return response

    def update_account(self, account_id, fields):
        return self._write("PATCH", f"/accounts/{urllib.parse.quote(account_id)}", fields)

    def create_account(self, fields):
        return self._write("POST", "/accounts", fields)
