"""Intelligent task planning: call every relevant app (with timeouts + retries), validate, compare, rank, explain."""
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime

import config
import mcp_guard as guard
from store import PERSONAL, norm

WEIGHTS = {"cheapest": (0.80, 0.10, 0.10), "fastest": (0.20, 0.65, 0.15),
           "low_traffic": (0.45, 0.25, 0.30), "balanced": (0.45, 0.30, 0.25)}   # fare, total ETA, rating
BUFFER_MIN, TYPICAL_PICKUP_MIN = 10, 8


def _norm(v, lo, hi, invert=True):
    x = 0.0 if hi == lo else (v - lo) / (hi - lo)
    return 1 - x if invert else x


def hhmm(mins):
    mins %= 1440
    return f"{(mins // 60 % 12) or 12}:{mins % 60:02d} {'AM' if mins < 720 else 'PM'}"


class Planner:
    def __init__(self, registry, timeout=None):
        self.registry, self.timeout = registry, timeout or config.APP_TIMEOUT_SEC
        self.spend_check = None                                   # set by Hub: fn(amount, provider_id) -> GuardResult

    # ---- guarded tool call: permission -> (timeout, retry) call -> sanitize -> trace ----
    def call(self, conn, tool, args, trace, label=None, kind="READ"):
        t0 = time.perf_counter()
        perm = guard.check_tool_permission(self.registry, conn.id, tool, kind)
        if not perm.passed:
            trace.append({"app": conn.name, "icon": conn.icon, "tool": tool, "status": "blocked", "note": perm.message, "ms": 0})
            return None
        safe_retry = kind == "READ" or bool(args.get("idempotency_key"))          # never retry a WRITE that could double-charge
        timeout = self.timeout * (2 if kind == "WRITE" else 1)
        out, status, note = None, "error", ""
        for attempt in range(1 + (config.APP_RETRIES if safe_retry else 0)):
            ex = ThreadPoolExecutor(max_workers=1)
            fut = ex.submit(conn.call, tool, args)
            try:
                out, status, note = guard.sanitize_tool_output(fut.result(timeout=timeout)), "ok", label or tool
                ex.shutdown(wait=False)
                break
            except FutureTimeout:
                out, status, note = None, "timeout", f"{conn.name} did not answer within {timeout:g}s"
                ex.shutdown(wait=False)
                break                                                              # a slow app is skipped, not retried
            except Exception as e:
                out, status, note = None, "error", f"{type(e).__name__}: {e}"[:120]
                ex.shutdown(wait=False)
                time.sleep(0.05 * (attempt + 1))
        trace.append({"app": conn.name, "icon": conn.icon, "tool": tool, "status": status, "note": note,
                      "ms": round((time.perf_counter() - t0) * 1000, 1)})
        return out

    # ---- place resolution: saved address -> geocoder apps -> ask the user ----
    def resolve(self, label, store, trace):
        saved = store.get_place(label)
        if saved:
            trace.append({"app": "Address book", "icon": "📍", "tool": "resolve", "status": "ok",
                          "note": f"'{label}' is saved, no need to ask", "ms": 0})
            return {"name": saved["label"], "address": saved["address"], "lat": saved["lat"], "lng": saved["lng"], "source": "saved"}, None
        if norm(label) not in PERSONAL:
            for m in self.registry.with_tool("geocode"):
                g = self.call(m, "geocode", {"query": label}, trace, f"Located '{label}'")
                if g and g.get("found"):
                    return {**{k: g[k] for k in ("name", "address", "lat", "lng")}, "source": "maps", "corrected": g.get("corrected", False)}, None
        trace.append({"app": "Address book", "icon": "📍", "tool": "resolve", "status": "needs_input",
                      "note": f"'{label}' has no saved address yet", "ms": 0})
        return None, {"label": norm(label).title(), "personal": norm(label) in PERSONAL,
                      "reason": f"I don't know where '{label}' is yet. Pick it on the map once and I'll remember it."}

    def _routes(self, pickup, drop, hour, trace):
        for m in self.registry.with_tool("route"):                                  # first provider that answers wins
            r = self.call(m, "route", {"origin": pickup, "dest": drop, "depart_hour": hour}, trace, "Compared routes & traffic")
            if r:
                return r
        return None

    def _events(self, trace):
        for c in self.registry.with_tool("list_events"):
            return self.call(c, "list_events", {}, trace, "Checked your calendar") or []
        return []

    # ---- ride ----
    def plan_ride(self, spec, pickup, drop, habit=None):
        trace, warnings = [], []
        arrive = getattr(spec, "arrive_by_min", None)
        hour = (arrive // 60) if arrive is not None else spec.hour if spec.hour is not None else 9
        routes = self._routes(pickup, drop, hour, trace)
        if not routes:
            return {"trace": trace, "options": [], "rejected": [], "routes": [], "error": "No maps app available."}
        pref = spec.preference
        pick = lambda rs: (min(rs, key=lambda r: (r["congestion"], r["eta_min"])) if pref == "low_traffic"
                           else min(rs, key=lambda r: r["eta_min"]) if pref == "fastest" else min(rs, key=lambda r: r["eta_min"] + 0.3 * r["distance_km"]))
        chosen, leave_min, leave_label = pick(routes), None, None
        if arrive is not None:                                                      # work backwards from the arrival deadline
            leave_min = arrive - chosen["eta_min"] - TYPICAL_PICKUP_MIN - BUFFER_MIN
            if (leave_min // 60) % 24 != hour % 24:
                hour = (leave_min // 60) % 24
                routes = self._routes(pickup, drop, hour, trace) or routes
                chosen = pick(routes)
                leave_min = arrive - chosen["eta_min"] - TYPICAL_PICKUP_MIN - BUFFER_MIN
            leave_label = f"Leave {hhmm(leave_min)} (arrive by {hhmm(arrive)})"
            for e in self._events(trace):
                if leave_min < e["start_min"] + e["duration_min"] and e["start_min"] < arrive:
                    warnings.append(f"You have '{e['title']}' at {hhmm(e['start_min'])}, which overlaps this trip.")
        apps = self.registry.with_tool("quote_rides")
        args = {"pickup": pickup, "drop": drop, "route": chosen, "depart_hour": hour}
        tr = [[] for _ in apps]
        with ThreadPoolExecutor(max_workers=max(1, len(apps))) as ex:
            results = list(ex.map(lambda i: self.call(apps[i], "quote_rides", args, tr[i], f"Got quotes from {apps[i].name}"), range(len(apps))))
        for t in tr:
            trace.extend(t)

        allowed = set(getattr(spec, "allowed_vehicles", None) or (config.VEHICLE_TYPES if not spec.vehicle else {spec.vehicle}))
        if getattr(spec, "cab_only", False):
            allowed = {"Mini", "Sedan", "SUV"}

        options, rejected, hidden_fitting = [], [], []
        apps_with_allowed = set()

        for conn, res in zip(apps, results):
            for q in (res or []):
                vtype = q.get("vehicle")
                if not vtype:
                    continue
                v = guard.validate_quote(q)
                if not v.passed:
                    if vtype in allowed:
                        rejected.append({"provider": q.get("provider", conn.name), "vehicle": vtype, "reason": v.message})
                    continue
                q["driver"] = guard.clean_driver(q.get("driver"))
                q["provider_id"] = q.get("provider_id", conn.id)
                q["trip_eta_min"] = chosen["eta_min"]
                q["total_eta_min"] = round(float(q.get("pickup_eta_min", 0)) + chosen["eta_min"])
                p = guard.check_policy(q["fare"], spec.budget)
                sp = self.spend_check(q["fare"], q["provider_id"]) if (p.passed and self.spend_check) else p
                fits_budget = p.passed and sp.passed

                if vtype in allowed:
                    apps_with_allowed.add(conn.name)
                    if fits_budget:
                        options.append(q)
                    else:
                        bad = p if not p.passed else sp
                        rejected.append({"provider": q["provider"], "vehicle": q["vehicle"], "fare": q["fare"], "reason": bad.message})
                else:
                    if fits_budget:
                        hidden_fitting.append(q)

        habit = habit or {}
        if options:
            wf, we, wr = WEIGHTS.get(pref, WEIGHTS["balanced"])
            fares, etas, rats = [o["fare"] for o in options], [o["total_eta_min"] for o in options], [o["rating"] for o in options]
            for o in options:
                o["score"] = round(wf * _norm(o["fare"], min(fares), max(fares)) + we * _norm(o["total_eta_min"], min(etas), max(etas))
                                   + wr * _norm(o["rating"], min(rats), max(rats), invert=False), 3)
                o["usual"] = habit.get("n", 0) >= 2 and o["provider_id"] == habit.get("provider") and o["vehicle"] == habit.get("vehicle")
                if o["usual"]:
                    o["score"] = round(o["score"] + 0.06, 3)                        # small nudge toward what you usually pick on this route
            options.sort(key=lambda o: -o["score"])
            tags = {id(min(options, key=lambda o: o["fare"])): "Cheapest", id(min(options, key=lambda o: o["pickup_eta_min"])): "Closest driver",
                    id(max(options, key=lambda o: o["rating"])): "Top rated"}
            for i, o in enumerate(options):
                o["rank"] = i
                o["tags"] = ([tags[id(o)]] if id(o) in tags else []) + (["Your usual"] if o["usual"] else [])
            options[0]["tags"].insert(0, "Best match")
        hand = []
        for h in self.registry.with_tool("handoff_links"):
            hand += self.call(h, "handoff_links", {"pickup": pickup, "drop": drop}, trace, "Prepared links to real apps") or []
        apps_compared = [a.name for a in apps if a.name in apps_with_allowed] or [a.name for a in apps]
        out = {"trace": trace, "options": options, "rejected": rejected, "routes": routes, "chosen_route": chosen, "depart_hour": hour,
               "apps_compared": apps_compared, "leave_label": leave_label, "warnings": warnings, "handoff": hand, "habit": habit,
               "hidden_fitting": hidden_fitting}
        valid_all = [o for o in rejected if o.get("fare") and "budget" in o.get("reason", "")]
        if not options:
            if hidden_fitting:
                cheapest_h = min(hidden_fitting, key=lambda o: o["fare"])
                cabs_available = [o for o in rejected if o.get("fare") and o.get("vehicle") in ("Mini", "Sedan", "SUV")]
                cab_info = f", or raise your budget to ₹{min(c['fare'] for c in cabs_available):g} for a cab" if cabs_available else ""
                out["suggestion"] = f"{cheapest_h['vehicle']} options start at ₹{cheapest_h['fare']:g} ({cheapest_h['provider']} {cheapest_h['vehicle']}). Say 'ride' to see all types{cab_info}."
            elif valid_all:
                cheapest = min(valid_all, key=lambda o: o["fare"])
                out["suggestion"] = f"Cheapest available is ₹{cheapest['fare']:g} ({cheapest['provider']} {cheapest['vehicle']}). Raise your budget to ₹{cheapest['fare']:g} or more?"
        return out

    def explain_ride(self, spec, plan):
        best, ch, opts = plan["options"][0], plan["chosen_route"], plan["options"]
        lines = [f"Compared {len(plan['apps_compared'])} apps ({', '.join(plan['apps_compared'])}): {len(opts)} options fit"
                 + (f" your ₹{spec.budget:g} budget" if spec.budget else "") + f", {len(plan['rejected'])} filtered out."]
        lines.append(f"Route: {ch['name']}, {ch['traffic']} traffic, about {ch['eta_min']} min"
                 + (" (least congested of the routes; traffic is a time-of-day estimate)." if spec.preference == "low_traffic" else "."))
        if plan.get("leave_label"):
            lines.append(f"{plan['leave_label']}: route {ch['eta_min']} min + ~{TYPICAL_PICKUP_MIN} min pickup + {BUFFER_MIN} min buffer.")
        lines.append(f"{best['provider']} {best['vehicle']} at ₹{best['fare']:g} scores best on price, arrival time and rating"
                     + (f" and leaves ₹{spec.budget - best['fare']:g} of your budget unspent." if spec.budget else "."))
        if plan.get("hidden_fitting"):
            hf = plan["hidden_fitting"]
            types = []
            if any(o["vehicle"] == "Bike" for o in hf):
                types.append("bike")
            if any(o["vehicle"] == "Auto" for o in hf):
                types.append("auto")
            if any(o["vehicle"] in ("Mini", "Sedan", "SUV") for o in hf):
                types.append("cab")
            tstr = "/".join(types) or "other"
            lines.append(f"{len(hf)} other {tstr} options also fit your ₹{spec.budget:g} budget; say 'ride' to see all types.")
        h = plan.get("habit") or {}
        if h.get("median_fare"):
            lines.append(f"You've taken this route {h['n']}x before; your usual fare is about ₹{h['median_fare']:g}.")
        lines += [f"⚠️ {w}" for w in plan.get("warnings", [])]
        return lines

    # ---- food ----
    def plan_food(self, spec):
        trace, apps, allopts = [], self.registry.with_tool("search_food"), []
        for a in apps:
            for o in (self.call(a, "search_food", {"query": spec.query or ""}, trace, f"Searched {a.name}") or []):
                allopts.append(o)
        options = []
        for o in allopts:
            if guard.check_policy(o.get("total"), spec.budget).passed and (not self.spend_check or self.spend_check(o.get("total"), o.get("provider_id", "")).passed):
                options.append(o)
        if options:
            t, e, r = [o["total"] for o in options], [o["eta_min"] for o in options], [o["rating"] for o in options]
            for o in options:
                o["score"] = round(0.5 * _norm(o["total"], min(t), max(t)) + 0.3 * _norm(o["eta_min"], min(e), max(e))
                                   + 0.2 * _norm(o["rating"], min(r), max(r), invert=False), 3)
            options.sort(key=lambda o: -o["score"])
            for i, o in enumerate(options):
                o["rank"] = i
            options[0]["tags"] = ["Best match"]
        return {"trace": trace, "options": options[:8], "rejected": len(allopts) - len(options), "apps_compared": [a.name for a in apps]}

    # ---- calendar ----
    def plan_calendar(self, spec):
        trace, apps = [], self.registry.with_tool("create_event")
        if not apps:
            return {"trace": trace, "error": "No calendar app connected."}
        cal = apps[0]
        start = spec.minutes_of_day if spec.minutes_of_day is not None else 9 * 60
        events = self.call(cal, "list_events", {}, trace, "Checked your schedule") or []
        clash = [e["title"] for e in events if start < e["start_min"] + e["duration_min"] and e["start_min"] < start + 60]
        return {"trace": trace, "calendar": cal, "start_min": start, "conflicts": clash}
