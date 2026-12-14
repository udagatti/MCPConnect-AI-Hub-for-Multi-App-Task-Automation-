"""Live trip tracking. Positions are SIMULATED from elapsed time (x SIM_SPEED); a real ride app would stream GPS
through a `track_ride` tool and the same status() shape would be filled from that instead."""
import hashlib
import math
import time

from connectors.maps import haversine


def _lerp(a, b, t):
    return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]


def _along(poly, t):
    seg = [haversine(poly[i], poly[i + 1]) for i in range(len(poly) - 1)]
    total, target = sum(seg) or 1e-9, max(0.0, min(1.0, t)) * (sum(seg) or 1e-9)
    for i, s in enumerate(seg):
        if target <= s or i == len(seg) - 1:
            return _lerp(poly[i], poly[i + 1], 0 if s == 0 else min(1.0, target / s))
        target -= s
    return poly[-1]


def _bearing(a, b):
    y = math.sin(math.radians(b[1] - a[1])) * math.cos(math.radians(b[0]))
    x = math.cos(math.radians(a[0])) * math.sin(math.radians(b[0])) - math.sin(math.radians(a[0])) * math.cos(math.radians(b[0])) * math.cos(math.radians(b[1] - a[1]))
    return round((math.degrees(math.atan2(y, x)) + 360) % 360)


class TripTracker:
    def __init__(self, store, clock=time.time, speed=30.0):
        self.store, self.clock, self.speed = store, clock, speed

    def start(self, trip_id, booking, route, pickup, drop, budget=None):
        data = {"booking": booking, "polyline": route["polyline"], "route": {k: route[k] for k in ("name", "eta_min", "traffic", "distance_km")},
                "pickup": pickup, "drop": drop, "started": self.clock(), "pickup_eta": booking["pickup_eta_min"]}
        self.store.add_trip(trip_id, "ride", booking["provider"], booking["fare"], pickup["name"], drop["name"], data)

    def status(self, trip_id):
        t = self.store.get_trip(trip_id)
        if not t:
            return None
        d, b = t["data"], t["data"]["booking"]
        sim_min = (self.clock() - d["started"]) / 60 * self.speed
        pe, re_ = d["pickup_eta"], d["route"]["eta_min"]
        pk = [d["pickup"]["lat"], d["pickup"]["lng"]]
        h = int(hashlib.sha256(trip_id.encode()).hexdigest(), 16) % 360
        km = pe * 0.35
        start = [pk[0] + km / 111 * math.cos(math.radians(h)), pk[1] + km / (111 * math.cos(math.radians(pk[0]))) * math.sin(math.radians(h))]
        if t["status"] == "CANCELLED":
            phase, pos, label, left = "CANCELLED", start, "Ride cancelled", 0
        elif sim_min < pe:
            f = sim_min / pe
            phase, pos, left = "ARRIVING", _lerp(start, pk, f), math.ceil(pe - sim_min)
            label = f"{b['driver']['name']} is {left} min away"
        elif sim_min < pe + re_:
            f = (sim_min - pe) / re_
            phase, pos, left = "IN_PROGRESS", _along(d["polyline"], f), math.ceil(pe + re_ - sim_min)
            label = f"On the way, {left} min to destination"
        else:
            phase, pos, left, label = "COMPLETED", d["polyline"][-1], 0, "You have arrived"
            if t["status"] != "COMPLETED":
                self.store.update_trip(trip_id, status="COMPLETED")
        ahead = _along(d["polyline"], min(1.0, max(0.0, (sim_min - pe) / re_) + 0.05)) if phase == "IN_PROGRESS" else pk
        return {"trip_id": trip_id, "phase": phase, "label": label, "minutes_left": left,
                "progress": round(min(1.0, sim_min / (pe + re_)), 3), "position": {"lat": round(pos[0], 5), "lng": round(pos[1], 5)},
                "bearing": _bearing(pos, ahead), "polyline": d["polyline"], "pickup": d["pickup"], "drop": d["drop"], "route": d["route"],
                "booking": {k: b[k] for k in ("booking_id", "provider", "vehicle", "vehicle_model", "vehicle_no", "fare", "driver", "rating", "pickup_eta_min")},
                "simulated": True, "speed": self.speed}

    def cancel(self, trip_id):
        t = self.store.get_trip(trip_id)
        if not t or t["status"] in ("COMPLETED", "CANCELLED"):
            return False
        self.store.update_trip(trip_id, status="CANCELLED")
        return True
