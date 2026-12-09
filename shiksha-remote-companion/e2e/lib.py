"""A simulated browser for the collaboration API: real login, cookies, CSRF, Origin, idempotency."""
import json
import re
import uuid

import os

import requests

# Must match `settings_e2e.BASE` exactly: it is the DPoP `htu` the server checks.
BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8000")
API = BASE + "/api/sessions/collaboration/v1"
ORIGIN = "http://localhost:5173"

# 🔴 Derived, not hard-coded "127.0.0.1". A run with a REAL browser has to put
# the app and the API on the same host or the session cookie is cross-site and
# SameSite=Lax drops it on every XHR — so those runs set
# E2E_BASE=http://localhost:8100, and a cookie pinned to 127.0.0.1 would then
# never be sent and every call would 401.
#
# 🔴 ...and "localhost" is not a domain `http.cookiejar` will ever match. Its
# policy turns a dotless request host into an "effective" one by appending
# ".local" (RFC 2965's rule, still in CPython), so a cookie stored for
# "localhost" is silently never sent and every call 401s with nothing in the
# server log to explain it. Store it the way the jar will look it up.
_HOST = BASE.split("//", 1)[-1].split(":", 1)[0]
COOKIE_DOMAIN = _HOST + ".local" if "." not in _HOST else _HOST


class Browser:
    def __init__(self, email, password, name):
        self.name = name
        self.s = requests.Session()
        self.email, self.password = email, password
        self.csrf_token = None

    def login(self):
        r = self.s.post(BASE + "/api/accounts/login/", json={"email": self.email, "password": self.password},
                        headers={"Origin": ORIGIN}, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"{self.name} login failed: {r.status_code} {r.text[:300]}")
        # The auth cookies are hard-coded Secure; over plain HTTP requests would not send them,
        # so copy their values into the jar as ordinary cookies.
        for raw in r.raw.headers.getlist("Set-Cookie"):
            m = re.match(r"(access|refresh)=([^;]+)", raw)
            if m:
                self.s.cookies.set(m.group(1), m.group(2), domain=COOKIE_DOMAIN, path="/")
        body = r.json()
        # A learner who has not picked a profile gets the picker first.
        if body.get("context") == "account" and body.get("profiles"):
            pid = body["profiles"][0]["id"]
            r2 = self.s.post(BASE + "/api/accounts/profile/select/", json={"profile_id": pid},
                             headers={"Origin": ORIGIN, **self._csrf_headers(False)}, timeout=30)
            for raw in r2.raw.headers.getlist("Set-Cookie"):
                m = re.match(r"(access|refresh)=([^;]+)", raw)
                if m:
                    self.s.cookies.set(m.group(1), m.group(2), domain=COOKIE_DOMAIN, path="/")
            body = r2.json() if r2.status_code == 200 else {"error": r2.text[:200]}
        return body

    def _csrf_headers(self, need=True):
        return {"X-CSRFToken": self.csrf_token} if self.csrf_token else {}

    def csrf(self):
        r = self.s.get(API + "/csrf/", headers={"Origin": ORIGIN}, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"{self.name} csrf failed: {r.status_code} {r.text[:200]}")
        self.csrf_token = r.json()["csrf_token"]
        return self.csrf_token

    def post(self, path, body=None, method="POST"):
        if not self.csrf_token:
            self.csrf()
        headers = {"Origin": ORIGIN, "X-CSRFToken": self.csrf_token, "Idempotency-Key": str(uuid.uuid4())}
        return self.s.request(method, API + path, json=body if body is not None else {}, headers=headers, timeout=60)

    def get(self, path):
        return self.s.get(API + path, headers={"Origin": ORIGIN}, timeout=60)


def show(r):
    try:
        return f"{r.status_code} {json.dumps(r.json())[:400]}"
    except Exception:
        return f"{r.status_code} {r.text[:300]}"
