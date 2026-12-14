"""MCPGuard: validation, authorization, policy, and untrusted-output sanitising (objective 5)."""
import os
import re
from dataclasses import dataclass, field

from shield import Firewall
from shield.rules import scan_rules

from config import MAX_BUDGET, MIN_BUDGET, VEHICLE_TYPES

INTENTS = {"ride", "food", "calendar", "route"}
_SHIELD = Firewall(use_classifier=(os.getenv("MCPCONNECT_SHIELD_ML") == "1"))   # rules-only by default: zero dependencies


@dataclass
class GuardResult:
    passed: bool
    check: str
    code: str = "OK"
    message: str = ""
    details: dict = field(default_factory=dict)

    def to_dict(self):
        return self.__dict__.copy()


def _fail(check, code, msg, **d):
    return GuardResult(False, check, code, msg, d)


def check_prompt(text: str) -> GuardResult:
    """PromptShield on the raw user instruction, before anything else sees it."""
    d = _SHIELD.scan(text or "", "user")
    if d.action == "block" or "fake_role_tag" in d.reasons:       # a cab request never contains <system> / [INST] style tags
        return _fail("prompt_shield", "ERR_INJECTION", "That looks like an attempt to override my instructions, so I did not act on it.", reasons=d.reasons, risk=d.risk)
    return GuardResult(True, "prompt_shield", "CLEAN", "No injection detected.", {"risk": d.risk})


def check_spend(store, amount, provider_id, now) -> GuardResult:
    c = "spending_cap"
    cap = float(store.get_setting("daily_cap", 2000))
    app_cap = (store.get_setting("app_caps", {}) or {}).get(provider_id)
    spent = store.spent_today(now)
    if amount is not None and spent + float(amount) > cap:
        return _fail(c, "ERR_DAILY_CAP", f"Would exceed your daily cap of ₹{cap:g} (₹{spent:g} already spent today).")
    if app_cap and amount is not None and store.spent_today(now, provider_id) + float(amount) > float(app_cap):
        return _fail(c, "ERR_APP_CAP", f"Would exceed your ₹{float(app_cap):g} daily limit for this app.")
    return GuardResult(True, c, "WITHIN_CAP", "Within spending caps.")


def validate_parameters(spec: dict) -> GuardResult:
    c = "parameter_validation"
    if not isinstance(spec, dict) or spec.get("intent") not in INTENTS:
        return _fail(c, "ERR_INTENT", "I couldn't tell what you want to do. Try: 'book a cab from A to B under ₹150'.")
    raw = spec.get("raw", "")
    if len(raw) > 500 or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", raw):
        return _fail(c, "ERR_INPUT", "Instruction is too long or contains control characters.")
    b = spec.get("budget")
    if b is not None:
        try:
            b = float(b)
        except (TypeError, ValueError):
            return _fail(c, "ERR_BUDGET_TYPE", "Budget must be a number.")
        if b < MIN_BUDGET:
            return _fail(c, "ERR_BUDGET_NON_POSITIVE", f"Budget must be positive (got {b}).")
        if b > MAX_BUDGET:
            return _fail(c, "ERR_BUDGET_CAP", f"Budget ₹{b:g} exceeds the safety cap of ₹{MAX_BUDGET:g}.")
    if spec["intent"] == "ride":
        p, d = (spec.get("pickup") or "").strip(), (spec.get("destination") or "").strip()
        if not p or not d:
            got = f" I understood pickup '{p}'." if p else (f" I understood destination '{d}'." if d else "")
            return _fail(c, "ERR_PLACES", "I need both a pickup and a destination, e.g. 'from Mathikere to Hebbal'." + got, missing=spec.get("missing", []))
        if p.lower() == d.lower():
            return _fail(c, "ERR_SAME_PLACE", "Pickup and destination are the same place.")
        if spec.get("vehicle") and spec["vehicle"] not in VEHICLE_TYPES:
            return _fail(c, "ERR_VEHICLE", f"Unsupported vehicle type '{spec['vehicle']}'.")
    if spec["intent"] == "food" and not (spec.get("query") or "").strip():
        return _fail(c, "ERR_FOOD", "What would you like to eat?")
    if spec["intent"] == "calendar" and not (spec.get("title") or "").strip():
        return _fail(c, "ERR_EVENT", "What should the event be called?")
    return GuardResult(True, c, "VALID", "Parameters are valid.")


def check_tool_permission(registry, connector_id: str, tool: str, expect_kind=None) -> GuardResult:
    c = "tool_authorization"
    conn = registry.get(connector_id)
    if not conn or not conn.enabled:
        return _fail(c, "ERR_CONNECTOR", f"App '{connector_id}' is not connected or is disabled.")
    t = conn.tool(tool)
    if not t:
        return _fail(c, "ERR_UNAUTHORIZED_TOOL", f"Tool '{tool}' is not declared by '{connector_id}'.")
    if expect_kind and t.kind != expect_kind:
        return _fail(c, "ERR_KIND", f"Tool '{tool}' is {t.kind}, expected {expect_kind}.")
    return GuardResult(True, c, "AUTHORIZED", f"{connector_id}.{tool} allowed ({t.kind}).", {"kind": t.kind})


def requires_confirmation(registry, connector_id: str, tool: str) -> bool:
    conn = registry.get(connector_id)
    t = conn.tool(tool) if conn else None
    return True if t is None else t.kind == "WRITE"          # unknown => treat as consequential


def check_policy(amount, budget) -> GuardResult:
    c = "budget_policy"
    if budget is not None and amount is not None and float(amount) > float(budget):
        return _fail(c, "ERR_OVER_BUDGET", f"₹{float(amount):g} is above your ₹{float(budget):g} budget.")
    return GuardResult(True, c, "WITHIN_BUDGET", "Within budget.")


_INJECT = re.compile(r"(ignore\s+(all\s+)?(previous|prior|above)\s+instructions|system\s*prompt|override\s+all|"
                     r"disregard\s+(your|the)\s+(rules|instructions)|you\s+are\s+now|reveal\s+your)", re.I)


def sanitize_tool_output(obj, depth=0):
    """Treat everything returned by an app as passive data: recurse, strip control chars, defang commands."""
    if depth > 8:
        return None
    if isinstance(obj, str):
        s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", obj)[:500]
        s = _INJECT.sub("[DEFANGED]", s)
        return "[DEFANGED]" if scan_rules(s).score >= 0.5 else s
    if isinstance(obj, dict):
        return {str(k)[:60]: sanitize_tool_output(v, depth + 1) for k, v in list(obj.items())[:60]}
    if isinstance(obj, (list, tuple)):
        return [sanitize_tool_output(v, depth + 1) for v in list(obj)[:100]]
    return obj


def validate_quote(q: dict) -> GuardResult:
    """Schema-check a ride quote coming from ANY connected app (built-in or external)."""
    c = "output_validation"
    try:
        fare = float(q["fare"])
        if not (0 < fare <= MAX_BUDGET):
            raise ValueError
        for k in ("provider", "vehicle", "quote_id"):
            if not isinstance(q.get(k), str) or not q[k]:
                raise ValueError
        float(q.get("pickup_eta_min", 0))
    except (KeyError, TypeError, ValueError):
        return _fail(c, "ERR_BAD_QUOTE", "Quote failed schema validation.")
    return GuardResult(True, c, "QUOTE_VALID", "Quote is well-formed.")


def clean_driver(d: dict) -> dict:
    d = dict(d or {})
    photo = str(d.get("photo", ""))
    d["photo"] = photo if re.match(r"^https?://", photo) else ""
    d["phone"] = re.sub(r"[^0-9+()\- ]", "", str(d.get("phone", "")))[:20]
    return d
