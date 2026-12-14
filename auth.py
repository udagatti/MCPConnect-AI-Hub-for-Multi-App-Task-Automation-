"""Accounts, sessions, login throttling and rate limiting. Standard library only (scrypt password hashing)."""
import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

SESSION_TTL = 7 * 24 * 3600


class AuthStore:
    def __init__(self, path, clock=time.time):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path, self.clock, self._lock, self._fails = str(path), clock, threading.RLock(), {}
        self._run("CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE, salt BLOB, hash BLOB, created REAL)")
        self._run("CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id INTEGER, expires REAL)")

    def _run(self, sql, args=(), fetch=False):
        with self._lock, closing(sqlite3.connect(self.path, timeout=10)) as c:
            c.row_factory = sqlite3.Row
            cur = c.execute(sql, args)
            rows = cur.fetchall() if fetch else None
            c.commit()
            return rows

    @staticmethod
    def _hash(password, salt):
        return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32, maxmem=64 * 1024 * 1024)

    def register(self, username, password):
        username = str(username or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
            return None, "Username must be 3-32 letters, digits, dots, dashes or underscores."
        if len(str(password or "")) < 8:
            return None, "Password must be at least 8 characters."
        if self._run("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (username,), fetch=True):
            return None, "That username is taken."
        salt = secrets.token_bytes(16)
        self._run("INSERT INTO users(username,salt,hash,created) VALUES(?,?,?,?)", (username, salt, self._hash(password, salt), self.clock()))
        return self._run("SELECT id FROM users WHERE username=?", (username,), fetch=True)[0]["id"], ""

    def login(self, username, password, ip="-"):
        key, now = (str(username).lower(), ip), self.clock()
        recent = [t for t in self._fails.get(key, []) if now - t < 60]
        if len(recent) >= 5:
            return None, "Too many attempts. Try again in a minute."
        rows = self._run("SELECT * FROM users WHERE username=? COLLATE NOCASE", (str(username),), fetch=True)
        salt = rows[0]["salt"] if rows else b"\0" * 16                       # same work whether or not the user exists
        ok = hmac.compare_digest(self._hash(str(password), salt), rows[0]["hash"] if rows else b"\1" * 32) and bool(rows)
        if not ok:
            self._fails[key] = recent + [now]
            return None, "Wrong username or password."
        self._fails.pop(key, None)
        token = secrets.token_urlsafe(32)
        self._run("INSERT INTO sessions VALUES(?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), rows[0]["id"], now + SESSION_TTL))
        return token, ""

    def user_for(self, token):
        if not token:
            return None
        r = self._run("SELECT u.id, u.username, s.expires FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?",
                      (hashlib.sha256(token.encode()).hexdigest(),), fetch=True)
        return {"id": r[0]["id"], "username": r[0]["username"]} if r and r[0]["expires"] > self.clock() else None

    def logout(self, token):
        if token:
            self._run("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))


class RateLimiter:
    """Token bucket per key: `per_min` requests per minute, burst of the same size."""
    def __init__(self, per_min, clock=time.time):
        self.rate, self.clock, self.b, self._lock = per_min / 60.0, clock, {}, threading.Lock()

    def allow(self, key):
        with self._lock:
            now = self.clock()
            tokens, last = self.b.get(key, (self.rate * 60, now))
            tokens = min(self.rate * 60, tokens + (now - last) * self.rate)
            if tokens < 1:
                self.b[key] = (tokens, now)
                return False, max(1, int((1 - tokens) / self.rate))
            self.b[key] = (tokens - 1, now)
            return True, 0
