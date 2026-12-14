"""Registry of connected apps. Planner finds apps by CAPABILITY (tool name), so a new app that exposes
`quote_rides` automatically joins every cab comparison. No code changes needed."""
import os

from connectors.base import Connector
from connectors.calendar_app import CalendarConnector
from connectors.external import McpStdioConnector, RestConnector
from connectors.food import FoodConnector, PROVIDERS as FOOD
from connectors.gcal import GoogleCalendarConnector
from connectors.handoff import HandoffConnector
from connectors.maps import MapsConnector
from connectors.osm import OsmMapsConnector
from connectors.rides import PROVIDERS as RIDES, RideConnector


class ServiceRegistry:
    def __init__(self, store, clock, env=None):
        env = os.environ if env is None else env
        self.store, self._c = store, {}
        for spec in RIDES:
            self.register(RideConnector(spec, clock))
        for f in FOOD:
            self.register(FoodConnector(*f))
        if env.get("MCPCONNECT_MAPS") == "osm":                       # real geocoding + roads first, offline gazetteer as fallback
            self.register(OsmMapsConnector(env.get("NOMINATIM_URL", "https://nominatim.openstreetmap.org"), env.get("OSRM_URL", "https://router.project-osrm.org")))
        self.register(MapsConnector())
        self.register(GoogleCalendarConnector() if (env.get("GOOGLE_ACCESS_TOKEN") or env.get("GOOGLE_REFRESH_TOKEN")) else CalendarConnector())
        self.register(HandoffConnector())
        for spec in store.get_setting("external_apps", []):
            try:
                self._build(spec, persist=False)
            except Exception:
                pass
        for cid, on in store.get_setting("disabled_apps", {}).items():
            if cid in self._c:
                self._c[cid].enabled = False

    def register(self, c: Connector):
        self._c[c.id] = c

    def get(self, cid):
        return self._c.get(cid)

    def all(self):
        return list(self._c.values())

    def with_tool(self, tool):
        return [c for c in self._c.values() if c.enabled and c.has(tool)]

    def _build(self, spec, persist=True):
        c = McpStdioConnector(spec) if spec.get("type") == "mcp" else RestConnector(spec)
        if c.id in self._c and self._c[c.id].builtin:
            raise ValueError("That id belongs to a built-in app.")
        self.register(c)
        if persist:
            ext = [s for s in self.store.get_setting("external_apps", []) if s["id"] != c.id] + [c.spec()]
            self.store.set_setting("external_apps", ext)
        return c

    def attach(self, spec):
        return self._build(spec)

    def detach(self, cid):
        c = self._c.get(cid)
        if not c or c.builtin:
            return False
        del self._c[cid]
        self.store.set_setting("external_apps", [s for s in self.store.get_setting("external_apps", []) if s["id"] != cid])
        return True

    def set_enabled(self, cid, on):
        c = self._c.get(cid)
        if not c:
            return False
        c.enabled = bool(on)
        d = self.store.get_setting("disabled_apps", {})
        d.pop(cid, None) if on else d.__setitem__(cid, True)
        self.store.set_setting("disabled_apps", d)
        return True

    def manifests(self):
        return [c.manifest() for c in self._c.values()]
