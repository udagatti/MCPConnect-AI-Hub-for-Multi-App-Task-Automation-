"""Append-only audit trail + evaluation metrics (objective 7)."""
import json
import sqlite3
import threading
import time
from contextlib import closing


class AuditLogger:
    def __init__(self, path, cipher=None):
        self.path, self._lock, self.cipher = str(path), threading.RLock(), cipher
        self._run("""CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, request_id TEXT,
                     event TEXT, status TEXT, tool TEXT, detail TEXT, latency_ms REAL)""")

    def _run(self, sql, args=(), fetch=False):
        with self._lock, closing(sqlite3.connect(self.path, timeout=10)) as c:
            c.row_factory = sqlite3.Row
            cur = c.execute(sql, args)
            rows = cur.fetchall() if fetch else None
            c.commit()
            return rows

    def _e(self, s):
        return self.cipher.enc(s) if self.cipher else s

    def _d(self, s):
        return self.cipher.dec(s) if self.cipher else s

    def log(self, request_id, event, status="ok", tool="", detail=None, latency_ms=None):
        self._run("INSERT INTO audit(ts,request_id,event,status,tool,detail,latency_ms) VALUES(?,?,?,?,?,?,?)",
                  (time.time(), request_id, event, status, tool, self._e(json.dumps(detail or {}, default=str)), latency_ms))

    def recent(self, limit=60):
        out = []
        for r in self._run("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,), fetch=True):
            d = dict(r); d["detail"] = json.loads(self._d(d["detail"])); out.append(d)
        return out

    def metrics(self):
        rows = [dict(r) for r in self._run("SELECT * FROM audit", fetch=True)]
        ev = lambda name, st=None: [r for r in rows if r["event"] == name and (st is None or r["status"] == st)]
        reqs, executed = ev("request"), ev("executed", "ok")
        budgeted = [json.loads(self._d(r["detail"])) for r in executed]
        budgeted = [d for d in budgeted if d.get("budget") and d.get("amount") is not None]
        ok_budget = [d for d in budgeted if d["amount"] <= d["budget"]]
        lat = [r["latency_ms"] for r in reqs if r["latency_ms"] is not None]
        proposals = [r for r in rows if r["event"] == "proposal"]
        return {
            "requests": len(reqs),
            "proposals": len(proposals),
            "completed_actions": len(executed),
            "blocked_by_guard": len([r for r in rows if r["status"] == "blocked"]),
            "approval_rejections": len(ev("approval", "rejected")),
            "task_completion_pct": round(100 * len(executed) / max(len(proposals), 1), 1) if proposals else None,
            "constraint_compliance_pct": round(100 * len(ok_budget) / len(budgeted), 1) if budgeted else None,
            "avg_response_ms": round(sum(lat) / len(lat), 1) if lat else None,
        }
