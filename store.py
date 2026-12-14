"""SQLite persistence: address book, trip history, settings."""
import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

ALIASES = {"house": "home", "pg": "home", "campus": "college", "university": "college",
           "work": "office", "workplace": "office"}
PERSONAL = {"home", "college", "office", "hostel", "school"}


def norm(label: str) -> str:
    s = " ".join(str(label or "").lower().replace("'s", "").split())
    for pre in ("my ", "the ", "our "):
        if s.startswith(pre):
            s = s[len(pre):]
    return ALIASES.get(s, s)


class Store:
    def __init__(self, path, cipher=None):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path, self._lock, self.cipher = str(path), threading.RLock(), cipher
        self._run("""CREATE TABLE IF NOT EXISTS places(key TEXT PRIMARY KEY, label TEXT, address TEXT,
                     lat REAL, lng REAL, uses INTEGER DEFAULT 0, updated REAL)""")
        self._run("""CREATE TABLE IF NOT EXISTS trips(id TEXT PRIMARY KEY, ts REAL, kind TEXT, provider TEXT,
                     fare REAL, pickup_key TEXT, drop_key TEXT, status TEXT, data TEXT)""")
        self._run("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
        self._run("CREATE TABLE IF NOT EXISTS pending(action_id TEXT PRIMARY KEY, status TEXT, expires REAL, data TEXT)")
        self._run("CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, provider TEXT, kind TEXT, amount REAL)")

    def _e(self, s):
        return self.cipher.enc(s) if self.cipher else s

    def _d(self, s):
        return self.cipher.dec(s) if self.cipher else s

    def _run(self, sql, args=(), fetch=None):
        with self._lock, closing(sqlite3.connect(self.path, timeout=10)) as c:
            c.row_factory = sqlite3.Row
            cur = c.execute(sql, args)
            rows = cur.fetchall() if fetch else None
            c.commit()
            return rows

    # ---- address book ----
    def get_place(self, label):
        r = self._run("SELECT * FROM places WHERE key=?", (norm(label),), fetch=True)
        return self._place(r[0]) if r else None

    def _place(self, row):
        d = dict(row)
        d["address"] = self._d(d["address"])
        return d

    def save_place(self, label, address, lat, lng):
        key = norm(label)
        self._run("""INSERT INTO places(key,label,address,lat,lng,updated) VALUES(?,?,?,?,?,?)
                     ON CONFLICT(key) DO UPDATE SET label=excluded.label,address=excluded.address,
                     lat=excluded.lat,lng=excluded.lng,updated=excluded.updated""",
                  (key, key.title(), self._e(address.strip()), float(lat), float(lng), time.time()))
        return self.get_place(key)

    def list_places(self):
        return [self._place(r) for r in self._run("SELECT * FROM places ORDER BY label", fetch=True)]

    def delete_place(self, key):
        self._run("DELETE FROM places WHERE key=?", (norm(key),))

    def touch_place(self, label):
        self._run("UPDATE places SET uses=uses+1 WHERE key=?", (norm(label),))

    # ---- settings ----
    def get_setting(self, key, default=None):
        r = self._run("SELECT value FROM settings WHERE key=?", (key,), fetch=True)
        return json.loads(r[0]["value"]) if r else default

    def set_setting(self, key, value):
        self._run("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value)))

    # ---- trips ----
    def add_trip(self, trip_id, kind, provider, fare, pickup_key, drop_key, data):
        self._run("INSERT OR REPLACE INTO trips VALUES(?,?,?,?,?,?,?,?,?)",
                  (trip_id, time.time(), kind, provider, fare, norm(pickup_key), norm(drop_key), "BOOKED", self._e(json.dumps(data))))

    def get_trip(self, trip_id):
        r = self._run("SELECT * FROM trips WHERE id=?", (trip_id,), fetch=True)
        if not r:
            return None
        d = dict(r[0]); d["data"] = json.loads(self._d(d["data"])); return d

    def update_trip(self, trip_id, status=None, data=None):
        if status:
            self._run("UPDATE trips SET status=? WHERE id=?", (status, trip_id))
        if data is not None:
            self._run("UPDATE trips SET data=? WHERE id=?", (self._e(json.dumps(data)), trip_id))

    def list_trips(self, limit=20):
        rows = self._run("SELECT * FROM trips ORDER BY ts DESC LIMIT ?", (limit,), fetch=True)
        out = []
        for r in rows:
            d = dict(r); d["data"] = json.loads(self._d(d["data"])); out.append(d)
        return out

    def repeat_count(self, pickup_key, drop_key):
        r = self._run("SELECT COUNT(*) n FROM trips WHERE kind='ride' AND pickup_key=? AND drop_key=? AND status!='CANCELLED'",
                      (norm(pickup_key), norm(drop_key)), fetch=True)
        return r[0]["n"]

    # ---- pending (confirmation) actions survive restarts ----
    def save_pending(self, rec):
        self._run("INSERT OR REPLACE INTO pending VALUES(?,?,?,?)", (rec["action_id"], rec["status"], rec["expires_at"], self._e(json.dumps(rec, default=str))))

    def load_pending(self):
        return [json.loads(self._d(r["data"])) for r in self._run("SELECT data FROM pending WHERE status='PENDING'", fetch=True)]

    # ---- spending ledger (daily caps) ----
    def add_ledger(self, now, provider, kind, amount):
        self._run("INSERT INTO ledger(ts,provider,kind,amount) VALUES(?,?,?,?)", (now, provider, kind, float(amount or 0)))

    def spent_today(self, now, provider=None):
        t = time.localtime(now)
        start = now - (t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec)
        q, a = "SELECT COALESCE(SUM(amount),0) s FROM ledger WHERE ts>=?", [start]
        if provider:
            q, a = q + " AND provider=?", a + [provider]
        return float(self._run(q, tuple(a), fetch=True)[0]["s"])

    # ---- habits learned from past rides on a route ----
    def habits(self, pickup_key, drop_key):
        rows = self._run("SELECT fare,data FROM trips WHERE kind='ride' AND pickup_key=? AND drop_key=? AND status!='CANCELLED'",
                         (norm(pickup_key), norm(drop_key)), fetch=True)
        prov, veh, fares = {}, {}, []
        for r in rows:
            b = json.loads(self._d(r["data"]))["booking"]
            prov[b.get("provider_id", b["provider"])] = prov.get(b.get("provider_id", b["provider"]), 0) + 1
            veh[b["vehicle"]] = veh.get(b["vehicle"], 0) + 1
            fares.append(r["fare"])
        fares.sort()
        return {"n": len(rows), "provider": max(prov, key=prov.get) if prov else None, "vehicle": max(veh, key=veh.get) if veh else None,
                "median_fare": fares[len(fares) // 2] if fares else None}
