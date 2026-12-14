"""The Hub: one prompt in, a guarded and explained plan out.
agent -> PromptShield -> guard -> planner -> confirmation -> apps -> audit (all data per user, encrypted at rest)."""
import os
import re
import time
import uuid
from pathlib import Path

import config
import mcp_guard as guard
from ai_agent import AIAgent
from audit_logger import AuditLogger
from confirmation import ConfirmationManager, load_secret
from crypto import make_cipher
from planner import Planner
from service_registry import ServiceRegistry
from store import Store
from trips import TripTracker

_SPLIT = re.compile(r"\s*(?:;|,?\s+and\s+then\s+|,?\s+then\s+|,?\s+and\s+(?=(?:also\s+)?(?:please\s+)?(?:order|book|remind|schedule|add|get\s+me|find)\b))", re.I)


class Hub:
    def __init__(self, data_dir=None, clock=time.time, sim_speed=None, llm=None, env=None):
        d = Path(data_dir or config.DATA_DIR)
        d.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.cipher = make_cipher(d / ".dbkey")                     # None if `cryptography` isn't installed
        self.store, self.audit = Store(d / "mcpconnect.db", self.cipher), AuditLogger(d / "mcpconnect.db", self.cipher)
        self.registry = ServiceRegistry(self.store, clock, env)
        if llm is None and (os.environ if env is None else env).get("ANTHROPIC_API_KEY"):
            from llm import AnthropicParser
            llm = AnthropicParser()
        self.agent, self.planner = AIAgent(llm), Planner(self.registry)
        self.planner.spend_check = lambda amt, pid: guard.check_spend(self.store, amt, pid, self.clock())
        self.confirm = ConfirmationManager(load_secret(d / ".secret"), config.CONFIRM_TTL_SEC, clock, self.store)
        self.trips = TripTracker(self.store, clock, sim_speed or config.SIM_SPEED)

    # ------------------------------------------------------------------ entry point
    def handle_prompt(self, text: str) -> dict:
        t0, text = time.perf_counter(), " ".join(str(text or "").split())
        g = guard.check_prompt(text)                                 # PromptShield first: nothing else sees a hostile prompt
        if not g.passed:
            rid = f"REQ-{uuid.uuid4().hex[:8].upper()}"
            self.audit.log(rid, "prompt_shield", "blocked", detail=g.to_dict())
            return self._done(rid, t0, text, {"status": "BLOCKED", "message": g.message, "guard": g.to_dict(), "trace": []})
        parts = [p.strip() for p in _SPLIT.split(text) if p and p.strip()]
        if len(parts) > 1 and all(self.agent.parse(p).intent in ("ride", "food", "calendar") for p in parts):
            results = [self._single(p) for p in parts]
            return {"status": "MULTI", "message": f"I found {len(parts)} tasks. Each one needs its own confirmation.", "results": results,
                    "request_id": results[0]["request_id"], "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}
        return self._single(text)

    def _single(self, text):
        t0, rid = time.perf_counter(), f"REQ-{uuid.uuid4().hex[:8].upper()}"
        spec = self.agent.parse(text)
        sd = spec.to_dict()
        trace = [{"app": "AI agent", "icon": "🧠", "tool": "understand", "status": "ok", "note": f"Task: {spec.intent} ({spec.method} parser)", "ms": 0}]
        g = guard.validate_parameters(sd)
        if not g.passed:
            self.audit.log(rid, "validation", "blocked", detail=g.to_dict())
            return self._done(rid, t0, text, {"status": "VALIDATION_FAILED", "message": g.message, "task": sd, "trace": trace, "guard": g.to_dict()})
        resp = {"request_id": rid, "task": sd}
        resp.update({"ride": self._ride, "food": self._food, "calendar": self._calendar}.get(spec.intent, self._route_info)(rid, spec, trace))
        return self._done(rid, t0, text, resp)

    def _done(self, rid, t0, text, resp):
        ms = round((time.perf_counter() - t0) * 1000, 1)
        resp.update(request_id=rid, elapsed_ms=ms)
        self.audit.log(rid, "request", resp.get("status", "ok"), detail={"text": text[:200], "status": resp.get("status")}, latency_ms=ms)
        return resp

    # ------------------------------------------------------------------ ride
    def _ride(self, rid, spec, trace):
        (p, mp), (d, md) = self.planner.resolve(spec.pickup, self.store, trace), self.planner.resolve(spec.destination, self.store, trace)
        missing = [m for m in (mp, md) if m]
        if missing:
            center = next(({"lat": x["lat"], "lng": x["lng"]} for x in (p, d) if x), {"lat": 12.9716, "lng": 77.5946})
            self.audit.log(rid, "needs_address", "ok", detail={"labels": [m["label"] for m in missing]})
            return {"status": "NEEDS_ADDRESS", "message": missing[0]["reason"], "missing": missing, "map_center": center, "trace": trace}
        hab = self.store.habits(p["name"], d["name"])
        plan = self.planner.plan_ride(spec, p, d, hab)
        trace += plan["trace"]
        base = {"trace": trace, "routes": plan["routes"], "pickup": p, "drop": d, "rejected": plan["rejected"], "handoff": plan.get("handoff", [])}
        if not plan["options"]:
            self.audit.log(rid, "proposal", "no_options")
            cap = next((x["reason"] for x in plan["rejected"] if "daily" in x["reason"]), None)      # say WHY, don't hide it in a list
            rtype = getattr(spec, "ride_type", None) or "ride"
            type_label = "cab" if rtype == "Cab" else ("auto" if rtype == "Auto" else ("bike" if rtype == "Bike" else "ride"))
            msg = plan.get("error") or cap or (f"No {type_label} fits your ₹{spec.budget:g} budget." if spec.budget else "No ride is available right now.")
            return {**base, "status": "NO_OPTIONS", "message": msg, "suggestion": None if cap else plan.get("suggestion")}
        route = plan["chosen_route"]
        for o in plan["options"][:6]:
            if not guard.check_tool_permission(self.registry, o["provider_id"], "book_ride", "WRITE").passed:
                continue
            requote = {"pickup": p, "drop": d, "route": route, "depart_hour": plan["depart_hour"], **({"vehicle": spec.vehicle} if spec.vehicle else {})}
            params = {"quote_id": o["quote_id"], "pickup": p["name"], "drop": d["name"], "time_label": plan.get("leave_label") or spec.time_label, "requote": requote}
            prev = {"Provider": f"{o['provider']} · {o['vehicle']}", "Fare": f"₹{o['fare']:g}", "Driver": o["driver"].get("name"),
                    "Pickup in": f"{o['pickup_eta_min']} min", "From": p["name"], "To": d["name"], "Route": route["name"]}
            act = self.confirm.create(o["provider_id"], "book_ride", params, prev,
                                      {"budget": spec.budget, "amount": o["fare"], "route": route, "pickup": p, "drop": d, "option": dict(o),
                                       "keys": [spec.pickup, spec.destination], "group": rid, "rank": o.get("rank", 0), "kind": "ride"})
            o["action_id"], o["signature"] = act["action_id"], act["signature"]
        self.audit.log(rid, "proposal", "ok", detail={"options": len(plan["options"]), "best": plan["options"][0]["quote_id"]})
        resp = {**base, "status": "AWAITING_CONFIRMATION", "options": plan["options"], "chosen_route": route, "reasons": self.planner.explain_ride(spec, plan),
                "warnings": plan.get("warnings", []), "message": "Here's what I found. Confirm to book.", "expires_in": config.CONFIRM_TTL_SEC}
        best = plan["options"][0]
        if (self.store.get_setting("auto_book", False) and spec.budget is not None and best["fare"] <= spec.budget and not plan.get("warnings")
                and self.store.repeat_count(p["name"], d["name"]) >= 1 and "action_id" in best):
            out = self.confirm_action(best["action_id"], best["signature"], auto=True)
            out["trace"] = trace + out.get("trace", [])
            out["reasons"] = resp["reasons"] + ["Booked automatically: repeat trip, within budget and caps, auto-book is ON."]
            out["options"], out["routes"], out["handoff"] = plan["options"], plan["routes"], plan.get("handoff", [])
            return out
        return resp

    # ------------------------------------------------------------------ food / calendar / route
    def _food(self, rid, spec, trace):
        addr = self.store.get_place("home")
        if not addr:
            self.audit.log(rid, "needs_address", "ok", detail={"labels": ["Home"]})
            return {"status": "NEEDS_ADDRESS", "message": "Where should I deliver? Pick your address on the map once.", "trace": trace,
                    "missing": [{"label": "Home", "personal": True, "reason": "Delivery address needed."}], "map_center": {"lat": 12.9716, "lng": 77.5946}}
        plan = self.planner.plan_food(spec)
        trace += plan["trace"]
        if not plan["options"]:
            return {"status": "NO_OPTIONS", "message": f"Nothing matches '{spec.query}'" + (f" under ₹{spec.budget:g}." if spec.budget else " within your limits."), "trace": trace}
        for o in plan["options"]:
            if guard.check_tool_permission(self.registry, o["provider_id"], "place_order", "WRITE").passed:
                act = self.confirm.create(o["provider_id"], "place_order", {"option_id": o["option_id"], "address": addr["address"]},
                                          {"Item": o["item"], "From": f"{o['restaurant']} via {o['provider']}", "Total": f"₹{o['total']:g}", "Deliver to": addr["address"]},
                                          {"budget": spec.budget, "amount": o["total"], "kind": "food", "group": rid, "rank": o.get("rank", 0), "option": dict(o)})
                o["action_id"], o["signature"] = act["action_id"], act["signature"]
        self.audit.log(rid, "proposal", "ok", detail={"options": len(plan["options"])})
        return {"status": "AWAITING_CONFIRMATION", "kind": "food", "trace": trace, "options": plan["options"], "expires_in": config.CONFIRM_TTL_SEC,
                "reasons": [f"Compared {len(plan['apps_compared'])} food apps, {len(plan['options'])} options fit; ranked by total price (incl. fees), delivery time and rating."],
                "message": "Pick a dish to order. Nothing is ordered until you confirm."}

    def _calendar(self, rid, spec, trace):
        plan = self.planner.plan_calendar(spec)
        trace += plan["trace"]
        if plan.get("error"):
            return {"status": "ERROR", "message": plan["error"], "trace": trace}
        cal = plan["calendar"]
        params = {"title": spec.title, "start_min": plan["start_min"], "duration_min": 60, "label": spec.time_label}
        act = self.confirm.create(cal.id, "create_event", params, {"Event": spec.title, "When": spec.time_label, "Length": "60 min"}, {"kind": "calendar", "group": rid})
        self.audit.log(rid, "proposal", "ok")
        msg = "Add this event?" + (f" Heads up: it overlaps with {', '.join(plan['conflicts'])}." if plan["conflicts"] else "")
        return {"status": "AWAITING_CONFIRMATION", "kind": "calendar", "trace": trace, "message": msg, "conflicts": plan["conflicts"],
                "options": [{"action_id": act["action_id"], "signature": act["signature"], "item": spec.title, "provider": cal.name, "icon": cal.icon,
                             "tags": ["Best match"], "when": spec.time_label}], "expires_in": config.CONFIRM_TTL_SEC, "reasons": []}

    def _route_info(self, rid, spec, trace):
        if spec.missing:
            return {"status": "VALIDATION_FAILED", "message": "Tell me both places, e.g. 'traffic from Hebbal to Indiranagar'.", "trace": trace}
        (p, mp), (d, md) = self.planner.resolve(spec.pickup, self.store, trace), self.planner.resolve(spec.destination, self.store, trace)
        if mp or md:
            return {"status": "NEEDS_ADDRESS", "message": (mp or md)["reason"], "missing": [m for m in (mp, md) if m], "trace": trace, "map_center": {"lat": 12.9716, "lng": 77.5946}}
        hour = spec.hour if spec.hour is not None else int(time.strftime("%H", time.localtime(self.clock())))
        routes = self.planner._routes(p, d, hour, trace)
        if not routes:
            return {"status": "ERROR", "message": "No maps app could find a route.", "trace": trace}
        best = min(routes, key=lambda r: r["eta_min"])
        return {"status": "INFO", "message": f"Fastest: {best['name']}, {best['eta_min']} min with {best['traffic']} traffic.", "trace": trace, "routes": routes, "pickup": p, "drop": d}

    # ------------------------------------------------------------------ confirm / decline / execute
    def confirm_action(self, action_id, signature, auto=False):
        rid = f"REQ-{uuid.uuid4().hex[:8].upper()}"
        ap = self.confirm.approve(action_id, signature)
        if not ap["ok"]:
            self.audit.log(rid, "approval", "rejected", detail={"action_id": action_id, "reason": ap["reason"]})
            return {"status": "APPROVAL_FAILED", "message": ap["reason"], "request_id": rid}
        self.audit.log(rid, "approval", "ok", detail={"action_id": action_id, "mode": "standing_rule" if auto else "user_click"})
        act, trace, m = ap["action"], [], ap["action"]["meta"]
        perm = guard.check_tool_permission(self.registry, act["connector"], act["tool"], "WRITE")
        checks = [perm, guard.check_policy(m.get("amount"), m.get("budget")), guard.check_spend(self.store, m.get("amount"), act["connector"], self.clock())]
        bad = next((c for c in checks if not c.passed), None)          # fresh re-check using SERVER-held values
        if bad:
            self.confirm.finish(act["action_id"], "BLOCKED")
            self.audit.log(rid, "executed", "blocked", tool=act["tool"], detail=bad.to_dict())
            return {"status": "BLOCKED_POLICY", "message": bad.message, "request_id": rid, "trace": trace}
        conn = self.registry.get(act["connector"])
        args = dict(act["params"], idempotency_key=act["action_id"])       # a retry or double click can never double-book
        if not conn.builtin:
            args.pop("requote", None)
        raw = self.planner.call(conn, act["tool"], args, trace, f"{act['tool']} confirmed", kind="WRITE")
        if not isinstance(raw, dict):
            return self._fallback(rid, act, trace)
        self.confirm.finish(act["action_id"])
        self.confirm.supersede(m.get("group"), exclude=act["action_id"])
        self.store.add_ledger(self.clock(), act["connector"], m.get("kind", ""), m.get("amount"))
        self.audit.log(rid, "executed", "ok", tool=act["tool"], detail={"budget": m.get("budget"), "amount": m.get("amount"), "ref": raw.get("booking_id") or raw.get("order_id") or raw.get("event_id")})
        kind = m.get("kind")
        if kind == "ride":
            raw["driver"] = guard.clean_driver(raw.get("driver"))
            trip_id = raw["booking_id"]
            self.trips.start(trip_id, raw, m["route"], m["pickup"], m["drop"])
            for k in m["keys"]:
                self.store.touch_place(k)
            return {"status": "BOOKED", "message": "Booked! Your driver is on the way.", "request_id": rid, "trip_id": trip_id, "trace": trace,
                    "receipt": {**{k: raw[k] for k in ("booking_id", "provider", "vehicle", "vehicle_model", "vehicle_no", "fare", "rating", "driver", "pickup_eta_min")},
                                "pickup": m["pickup"], "drop": m["drop"], "route": m["route"]["name"], "auto": auto}, "tracking": self.trips.status(trip_id)}
        if kind == "food":
            return {"status": "ORDERED", "message": "Order placed.", "request_id": rid, "receipt": raw, "trace": trace}
        return {"status": "CREATED", "message": "Event added to your calendar.", "request_id": rid, "receipt": raw, "trace": trace}

    def _fallback(self, rid, act, trace):
        """A booking failed: offer the next-best options from the same comparison. Still needs the user's confirmation."""
        m = act["meta"]
        self.confirm.finish(act["action_id"], "FAILED")
        self.audit.log(rid, "executed", "error", tool=act["tool"], detail={"trace": trace})
        sibs = self.confirm.siblings(m.get("group"))
        if not sibs:
            return {"status": "ERROR", "message": "The app could not confirm that. If you retry, you won't be charged twice.", "request_id": rid, "trace": trace}
        opts = []
        for r in sibs[:5]:
            o = dict(r["meta"].get("option") or {})
            o.update(action_id=r["action_id"], signature=r["signature"])
            opts.append(o)
        name = (m.get("option") or {}).get("provider", "That app")
        resp = {"status": "FALLBACK", "kind": m.get("kind"), "options": opts, "request_id": rid, "trace": trace, "expires_in": max(0, int(sibs[0]["expires_at"] - self.clock())),
                "message": f"{name} couldn't complete that. Nothing was charged. Here are the next-best options.",
                "reasons": [f"{name} failed, so I kept the rest of the comparison ready. Pick one to continue."]}
        if m.get("route"):
            resp.update(routes=[m["route"]], chosen_route=m["route"], pickup=m["pickup"], drop=m["drop"])
        return resp

    def decline(self, action_id):
        ok = self.confirm.reject(action_id)
        self.audit.log(f"REQ-{uuid.uuid4().hex[:8].upper()}", "approval", "declined", detail={"action_id": action_id})
        return {"status": "DECLINED" if ok else "ERROR", "message": "Okay, nothing was booked." if ok else "Nothing to decline."}

    # ------------------------------------------------------------------ address book & settings
    def save_address(self, label, address, lat=None, lng=None):
        label, address = str(label or "").strip(), str(address or "").strip()
        if not label or not address or len(label) > 40 or len(address) > 200:
            return {"ok": False, "error": "Give a short label and an address."}
        try:
            lat, lng = float(lat), float(lng)
            assert -90 <= lat <= 90 and -180 <= lng <= 180
        except Exception:
            return {"ok": False, "error": "Pick the spot on the map so I have exact coordinates."}
        return {"ok": True, "place": self.store.save_place(label, address, lat, lng)}

    def set_settings(self, b):
        try:
            if "auto_book" in b:
                self.store.set_setting("auto_book", bool(b["auto_book"]))
            if "daily_cap" in b:
                cap = float(b["daily_cap"])
                assert 1 <= cap <= config.MAX_BUDGET * 10
                self.store.set_setting("daily_cap", cap)
            if "app_caps" in b:
                caps = {str(k): float(v) for k, v in dict(b["app_caps"]).items() if float(v) > 0}
                self.store.set_setting("app_caps", caps)
        except (AssertionError, TypeError, ValueError):
            return {"ok": False, "error": "Caps must be positive numbers."}
        return {"ok": True, **self.state()["settings"]}

    def state(self):
        return {"apps": self.registry.manifests(), "places": self.store.list_places(),
                "settings": {"auto_book": self.store.get_setting("auto_book", False), "daily_cap": self.store.get_setting("daily_cap", config.DEFAULT_DAILY_CAP),
                             "app_caps": self.store.get_setting("app_caps", {}), "spent_today": self.store.spent_today(self.clock())},
                "security": {"encrypted": self.cipher is not None, "llm": bool(self.agent.llm), "shield_ml": os.getenv("MCPCONNECT_SHIELD_ML") == "1"},
                "trips": [{"id": t["id"], "provider": t["provider"], "fare": t["fare"], "status": t["status"], "from": t["data"]["pickup"]["name"],
                           "to": t["data"]["drop"]["name"], "ts": t["ts"]} for t in self.store.list_trips(10)]}
