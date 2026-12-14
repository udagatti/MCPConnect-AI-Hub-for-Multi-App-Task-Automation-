"""Server-held, HMAC-signed pending actions. The client only ever holds an id + signature, so it cannot
change what gets executed; execution always uses the parameters stored here."""
import hashlib
import hmac
import json
import secrets
import threading
import time
import uuid


class ConfirmationManager:
    def __init__(self, secret: bytes, ttl=300, clock=time.time, store=None):
        self._secret, self.ttl, self.clock, self.db = secret, ttl, clock, store
        self._store, self._lock = {}, threading.RLock()
        if store:                                         # restart-safe: reload proposals that were still pending
            for rec in store.load_pending():
                self._store[rec["action_id"]] = rec

    def _save(self, rec):
        if self.db:
            self.db.save_pending(rec)

    def _sig(self, action_id, connector, tool, params, expires):
        msg = json.dumps([action_id, connector, tool, params, round(expires, 3)], sort_keys=True, default=str)
        return hmac.new(self._secret, msg.encode(), hashlib.sha256).hexdigest()

    def create(self, connector, tool, params, preview, meta=None):
        aid, exp = f"ACT-{uuid.uuid4().hex[:10].upper()}", self.clock() + self.ttl
        rec = {"action_id": aid, "connector": connector, "tool": tool, "params": params, "preview": preview,
               "meta": meta or {}, "status": "PENDING", "expires_at": exp,
               "signature": self._sig(aid, connector, tool, params, exp)}
        with self._lock:
            self._store[aid] = rec
            self._save(rec)
        return rec

    def approve(self, action_id, signature):
        with self._lock:
            rec = self._store.get(action_id)
            if not rec:
                return {"ok": False, "reason": "Unknown action."}
            if not hmac.compare_digest(str(signature), rec["signature"]):
                return {"ok": False, "reason": "Invalid approval signature."}
            if rec["status"] != "PENDING":
                return {"ok": False, "reason": f"Action already {rec['status'].lower()}."}
            if self.clock() > rec["expires_at"]:
                rec["status"] = "EXPIRED"
                self._save(rec)
                return {"ok": False, "reason": "Proposal expired. Please ask again."}
            expected = self._sig(action_id, rec["connector"], rec["tool"], rec["params"], rec["expires_at"])
            if not hmac.compare_digest(expected, rec["signature"]):
                return {"ok": False, "reason": "Stored parameters failed integrity check."}
            rec["status"] = "APPROVED"
            self._save(rec)
            return {"ok": True, "action": rec}

    def finish(self, action_id, status="EXECUTED"):
        with self._lock:
            if action_id in self._store:
                self._store[action_id]["status"] = status
                self._save(self._store[action_id])

    def reject(self, action_id):
        with self._lock:
            rec = self._store.get(action_id)
            if rec and rec["status"] == "PENDING":
                rec["status"] = "REJECTED"
                self._save(rec)
                return True
            return False

    def siblings(self, group, exclude=None):
        with self._lock:
            return sorted([r for r in self._store.values() if r["meta"].get("group") == group and r["status"] == "PENDING"
                           and r["action_id"] != exclude], key=lambda r: r["meta"].get("rank", 0))

    def supersede(self, group, exclude=None):
        with self._lock:
            for r in self.siblings(group, exclude):
                r["status"] = "SUPERSEDED"
                self._save(r)


def load_secret(path) -> bytes:
    import os
    try:
        with open(path) as f:
            return bytes.fromhex(f.read().strip())
    except Exception:
        key = secrets.token_hex(32)
        with open(path, "w") as f:
            f.write(key)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return bytes.fromhex(key)
