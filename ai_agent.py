"""Natural-language understanding (objective 1). Offline rule-based parser for ride / food / calendar / route tasks.
Pass `llm=callable(text)->dict` to use any LLM instead; its output goes through the same guard."""
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Optional

_COSTLESS = r"(?:the\s+)?(?:₹|rs\.?|inr)?\s*(-?\d+(?:\.\d+)?)"
_BUDGET = re.compile(r"(?:under|within|below|less\s+than|not\s+more\s+than|max(?:imum)?(?:\s+fare)?|budget(?:\s+of|\s+is)?|up\s*to)\s*" + _COSTLESS, re.I)
_CUT = re.compile(r"\s+(?:under|within|below|less\s+than|not\s+more\s+than|up\s*to|upto|budget|maximum|max)\b|\s+(?:at|by|around)\s+\d|"
                  r"\s+₹|\s+rs\.?\s*\d|\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|\s+(?:where|with|avoiding|avoid|using|via|preferably|in\s+\d+\s*(?:min|hour)|and\s+(?:the\s+)?(?:traffic|route)|now|asap|today|tonight|tomorrow)\b",
                  re.I)
_PREFIX = re.compile(r"^(?:please\s+)?(?:(?:i|we)\s+)?(?:want|need|would\s+like|wanna|have)?\s*(?:to\s+)?"
                     r"(?:go|travel|reach|get|take\s+me|drop\s+me|book|call|find|order)?\s*(?:me\s+)?(?:a\s+|an\s+)?"
                     r"(?:cab\s+or\s+auto|auto\s+or\s+cab|car\s+or\s+auto|auto\s+or\s+car|cab|taxi|car|ride|trip|auto|bike|mini|sedan|suv)?\s*(?:from\s+)?", re.I)


@dataclass
class TaskSpec:
    intent: str = "unknown"
    raw: str = ""
    pickup: Optional[str] = None
    destination: Optional[str] = None
    time_label: str = "Now"
    hour: Optional[int] = None
    minutes_of_day: Optional[int] = None
    budget: Optional[float] = None
    preference: str = "balanced"      # low_traffic | cheapest | fastest | balanced
    vehicle: Optional[str] = None
    arrive_by_min: Optional[int] = None   # 'reach by 5 pm': plan backwards from the deadline
    cab_only: bool = False            # said 'cab/taxi' without naming a vehicle: skip bike taxis
    query: Optional[str] = None
    title: Optional[str] = None
    missing: list = field(default_factory=list)
    method: str = "rules"
    ride_type: Optional[str] = None   # "All types" | "Cab" | "Auto" | "Bike" | "Mini" | "Sedan" | "SUV" | "Cab or auto"
    allowed_vehicles: Optional[list] = None

    def to_dict(self):
        return asdict(self)


def parse_time(text: str):
    t = text.lower()
    m = re.search(r"(?<![\d:])(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", t)
    if m:
        h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
        h24 = (h % 12) + (12 if ap == "pm" else 0)
    else:
        m = re.search(r"\b(?:at|by|around)\s*(\d{1,2})(?::(\d{2}))?\b(?!\s*(?:min|rs|₹))", t)
        if not m:
            m2 = re.search(r"\bin\s+(\d+)\s*(min|minute|minutes|hour|hours|hr)\b", t)
            if m2:
                mins = int(m2.group(1)) * (60 if m2.group(2).startswith(("h")) else 1)
                now = datetime.now()
                tot = (now.hour * 60 + now.minute + mins) % 1440
                return f"In {m2.group(1)} {m2.group(2)}", tot // 60, tot
            return "Now", None, None
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        h24 = h if (m.group(2) or h > 12) else (h + 12 if h <= 6 or h == 12 else h)
        h24 %= 24
    ap = "AM" if h24 < 12 else "PM"
    return f"{(h24 % 12) or 12}:{mi:02d} {ap}", h24, h24 * 60 + mi


_ARRIVE = re.compile(r"(?:and\s+)?(?:(?:i\s+)?(?:need|want|have)\s+to\s+)?(?:reach|arrive|get\s+there|be\s+there|get\s+to\s+\w+)\s+(?:by|before)\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)", re.I)
_STRIP = re.compile(
    _ARRIVE.pattern + r"|(?:under|within|below|less\s+than|not\s+more\s+than|up\s*to|upto|budget(?:\s+of|\s+is)?|max(?:imum)?(?:\s+fare)?)\s*(?:the\s+)?(?:₹|rs\.?|inr)?\s*-?\d+(?:\.\d+)?"
    r"|(?:₹|\brs\.?|\binr)\s*-?\d+(?:\.\d+)?"
    r"|\b(?:at|by|around)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?\b|(?<![\w:])\d{1,2}(?::\d{2})?\s*(?:am|pm)\b"
    r"|\bin\s+\d+\s*(?:min|minutes|hour|hours|hr)\b"
    r"|(?:where\s+)?traffic\s+(?:is\s+)?(?:less|low)|(?:with\s+)?(?:less|low|no)\s+traffic|avoid(?:ing)?\s+(?:heavy\s+)?traffic"
    r"|\b(?:by|in|via|using|with)\s+(?:a\s+|an\s+|the\s+)?(?:cab\s+or\s+auto|auto\s+or\s+cab|car\s+or\s+auto|auto\s+or\s+car|cab|taxi|auto|car|ride|bike|mini|sedan|suv)\b"
    r"|\b(?:cheapest|fastest|quickest|asap|please|now|today|tonight|tomorrow)\b", re.I)


def _strip_constraints(text):
    return " ".join(_STRIP.sub(" ", text).split()).strip(" ,.")


def _clean_place(s):
    s = re.sub(r"\b(please|area|now|today)\b|[.,!?]+$", "", s or "", flags=re.I).strip()
    s = re.sub(r"^(?:my|the|our)\s+", "", s, flags=re.I).strip()
    return s.title() if s else None


def _extract_route(text):
    core = _strip_constraints(text)
    m = re.search(r"\bfrom\s+(.+?)\s+to\s+(.+)$", core, re.I)
    if m:
        return _clean_place(m.group(1)), _clean_place(m.group(2))
    rest = _PREFIX.sub("", core, count=1).strip()
    if re.match(r"^to\s+", rest, re.I):
        return None, _clean_place(re.sub(r"^to\s+", "", rest, flags=re.I))
    m = re.search(r"^(.+?)\s+to\s+(.+)$", rest, re.I)
    if m:
        return _clean_place(m.group(1)), _clean_place(m.group(2))
    if rest and re.search(r"\b(take|drop|go|reach)\b", core, re.I):
        return None, _clean_place(rest)
    return None, None


class AIAgent:
    def __init__(self, llm=None):
        self.llm = llm

    def parse(self, text: str) -> TaskSpec:
        text = " ".join((text or "").split())
        if self.llm:
            try:
                d = self.llm(text)
                if isinstance(d, dict) and d.get("intent") in ("ride", "food", "calendar", "route"):
                    ok = {k: v for k, v in d.items() if k in TaskSpec.__dataclass_fields__ and k not in ("raw", "method", "missing")}
                    spec = TaskSpec(**{**TaskSpec(raw=text).to_dict(), **ok, "raw": text, "method": "llm"})
                    if spec.intent in ("ride", "route"):
                        spec.missing = [k for k, v in (("pickup", spec.pickup), ("destination", spec.destination)) if not v]
                        if not spec.allowed_vehicles:
                            if spec.vehicle:
                                spec.ride_type = spec.vehicle
                                spec.allowed_vehicles = [spec.vehicle]
                            elif spec.cab_only:
                                spec.ride_type = "Cab"
                                spec.allowed_vehicles = ["Mini", "Sedan", "SUV"]
                            else:
                                spec.ride_type = "All types"
                                spec.allowed_vehicles = ["Bike", "Auto", "Mini", "Sedan", "SUV"]
                    return spec
            except Exception:
                pass                                   # fall back to rules
        low = text.lower()
        spec = TaskSpec(raw=text)
        am = _ARRIVE.search(text)
        if am:                                                    # "reach by 5 pm" is a deadline, not a departure time
            lbl, h24, mins = parse_time("by " + am.group(1))
            spec.arrive_by_min, spec.time_label = mins, f"Arrive by {lbl}"
        else:
            spec.time_label, spec.hour, spec.minutes_of_day = parse_time(text)
        b = _BUDGET.search(text) or re.search(r"(?:₹|rs\.?|inr)\s*(-?\d+(?:\.\d+)?)", text, re.I)
        spec.budget = float(b.group(1)) if b else None
        if re.search(r"less\s+traffic|traffic\s+(?:is\s+)?(?:less|low)|low\s+traffic|avoid\w*\s+(?:heavy\s+)?traffic|no\s+traffic|clear\s+road", low):
            spec.preference = "low_traffic"
        elif re.search(r"cheap|lowest\s+(?:price|fare)|economical", low):
            spec.preference = "cheapest"
        elif re.search(r"fastest|quickest|asap|least\s+time", low):
            spec.preference = "fastest"

        if re.search(r"\b(remind|calendar|schedule|meeting|appointment|event)\b", low) and not re.search(r"\b(cab|taxi|ride|car)\b", low):
            spec.intent = "calendar"
            t = re.sub(r"\b(please|add|create|schedule|set|remind me|to my calendar|on my calendar|in my calendar|put)\b", "", text, flags=re.I)
            t = re.sub(r"\b(?:at|by|around)?\s*\d{1,2}(?::\d{2})?\s*(?:am|pm)?\b", "", t, flags=re.I)
            spec.title = " ".join(t.split(" about ")[-1].split()).strip(" .,") or None
        elif re.search(r"\b(order|hungry|food|eat|biryani|pizza|dosa|burger|lunch|dinner|breakfast|thali|pasta|coffee|salad)\b", low) and not re.search(r"\b(cab|taxi|ride|car)\b", low):
            spec.intent = "food"
            q = re.sub(r"\b(please|i want|i need|i'm hungry|order|get me|find me|some|a|an|the|for|delivery|deliver|home|to)\b", " ", _strip_constraints(text), flags=re.I)
            spec.query = " ".join(q.split()).strip(" ,.") or None
        elif re.search(r"\b(route|traffic|directions|how\s+long)\b", low) and not re.search(r"\b(cab|taxi|ride|car|book)\b", low):
            spec.intent = "route"
            spec.pickup, spec.destination = _extract_route(text)
        elif re.search(r"\b(cab|taxi|ride|car|cars|trip|auto|bike|book|go|travel|drop|take\s+me|from)\b", low) or " to " in low:
            spec.intent = "ride"
            spec.pickup, spec.destination = _extract_route(text)

        if spec.intent == "ride":
            # Strip recognized places so place names like "Auto Nagar" aren't mistaken for vehicles
            vtext = low
            if spec.pickup:
                vtext = re.sub(re.escape(spec.pickup.lower()), " ", vtext)
            if spec.destination:
                vtext = re.sub(re.escape(spec.destination.lower()), " ", vtext)
            vtext = re.sub(r"\bauto\s*nagar\b", " ", vtext)

            if re.search(r"\b(cab\s+or\s+auto|auto\s+or\s+cab|car\s+or\s+auto|auto\s+or\s+car|taxi\s+or\s+auto|auto\s+or\s+taxi)\b", vtext):
                spec.ride_type = "Cab or auto"
                spec.allowed_vehicles = ["Auto", "Mini", "Sedan", "SUV"]
                spec.vehicle = None
                spec.cab_only = False
            elif (vm := re.search(r"\b(bike|auto|mini|sedan|suv)\b", vtext)):
                v = "SUV" if vm.group(1).lower() == "suv" else vm.group(1).capitalize()
                spec.vehicle = v
                spec.ride_type = v
                spec.allowed_vehicles = [v]
                spec.cab_only = False
            elif re.search(r"\b(cab|taxi|car|cars)\b", vtext):
                spec.ride_type = "Cab"
                spec.allowed_vehicles = ["Mini", "Sedan", "SUV"]
                spec.vehicle = None
                spec.cab_only = True
            else:
                spec.ride_type = "All types"
                spec.allowed_vehicles = ["Bike", "Auto", "Mini", "Sedan", "SUV"]
                spec.vehicle = None
                spec.cab_only = False

        if spec.intent in ("ride", "route"):
            spec.missing = [k for k, v in (("pickup", spec.pickup), ("destination", spec.destination)) if not v]
        return spec
