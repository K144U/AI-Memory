"""One-use SSH-issued browser tickets and HttpOnly sessions for the local web UI."""
from http.cookies import SimpleCookie
import re
import secrets
import threading
import time

from .errors import MemoryServiceError


class BrowserAuth:
    def __init__(self):
        self.tickets = {}
        self.sessions = {}
        self.lock = threading.Lock()

    def prune(self):
        now = time.monotonic()
        for pool in [self.tickets, self.sessions]:
            for key, (_, expiry) in list(pool.items()):
                if expiry <= now:
                    del pool[key]

    def issue(self, token):
        with self.lock:
            self.prune()
            if len(self.tickets) >= 64:
                raise MemoryServiceError("temporarily_unavailable", "Too many unused browser tickets", retryable=True)
            ticket = secrets.token_urlsafe(32)
            self.tickets[ticket] = (token, time.monotonic() + 60)
            return ticket

    def login(self, ticket):
        with self.lock:
            self.prune()
            entry = self.tickets.pop(ticket, None) if isinstance(ticket, str) else None
            if not entry:
                raise MemoryServiceError("authentication_required", "Browser ticket expired or was already used")
            if len(self.sessions) >= 64:
                raise MemoryServiceError("temporarily_unavailable", "Too many browser sessions", retryable=True)
            session = secrets.token_urlsafe(32)
            self.sessions[session] = (entry[0], time.monotonic() + 12 * 3600)
            return session

    def token(self, cookie_header):
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header or "")
        except Exception:
            return None
        session = cookie.get("ghostshell_ui")
        with self.lock:
            self.prune()
            return self.sessions.get(session.value, (None, 0))[0] if session else None

    def logout(self, cookie_header):
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header or "")
            if cookie.get("ghostshell_ui"):
                with self.lock:
                    self.sessions.pop(cookie["ghostshell_ui"].value, None)
        except Exception:
            pass


def check_browser_origin(headers):
    host = headers.get("Host", "")
    if not re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?", host):
        raise MemoryServiceError("authentication_required", "Use the localhost SSH tunnel")
    if headers.get("Origin") != "http://" + host or headers.get("X-Ghostshell-UI") != "1":
        raise MemoryServiceError("authentication_required", "Browser origin check failed")
