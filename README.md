# MCPConnect v3: one prompt, many apps, you stay in control

Type one sentence. PromptShield checks it, the hub understands it, asks every connected app, compares the answers,
explains its pick, and **only acts after you confirm**.

> *"Book a cab under 100 from Ramaiah College gate 10 to Yeshwanthpur railway station and reach by 5 pm"*

## Run
```bash
pip install cryptography            # recommended: encryption at rest (everything else is standard library)
python server.py                    # http://127.0.0.1:8000  -> create an account on first visit
MCPCONNECT_AUTH=off python server.py   # single local user, no login
python -m unittest discover -s tests -v     # 46 tests
python tests/e2e_browser.py         # 21 real-browser checks (needs: pip install playwright; playwright install chromium)
python evaluate.py                  # 149 generated prompts -> evaluation.md
```
All settings are environment variables: see `.env.example`. HTTPS: put Caddy/nginx in front (`deploy/Caddyfile`) and set `MCPCONNECT_HTTPS=1`.

## What v3 adds
| Improvement | How |
|---|---|
| Real maps | `connectors/osm.py`: OpenStreetMap geocoding (Nominatim) + real road routes (OSRM). Enable with `MCPCONNECT_MAPS=osm`; the offline place list stays as fallback. |
| Real calendar | `connectors/gcal.py`: Google Calendar REST (read today, create events with retry-safe ids). Enable with Google env vars. |
| Real ride apps | Cab apps have no public booking API, so the hub **hands off**: "Open in Uber / Google Maps" with the trip pre-filled (`connectors/handoff.py`). Prices of those aren't compared. |
| LLM understanding | `llm.py` (Anthropic API, `ANTHROPIC_API_KEY`): messy phrasing, Hindi, Kannada. Output is a proposal that still goes through the guard; falls back to the rule parser. |
| Multi-task prompts | "book a cab to X and order biryani": each task gets its own card and its own confirmation. |
| Arrive-by | "reach by 5 pm" plans backwards: route + pickup + 10 min buffer, and warns if your calendar overlaps. |
| Learns your habits | After 2+ trips on a route, your usual app+vehicle gets a small ranking nudge and a "Your usual" tag; shows your usual fare. |
| Fallbacks | If a booking fails, the next-best options from the same comparison appear (still needs your confirm). |
| Voice | 🎤 button with English / Hindi / Kannada (browser speech recognition; Chrome/Edge). Hindi/Kannada *understanding* needs the LLM parser. |
| Login | Accounts (scrypt password hashes, HttpOnly + SameSite cookies, login lockout). Each user has a separate data folder. |
| Spending caps | Daily cap and per-app caps; enforced when proposing **and** again at execution. |
| Encryption at rest | Addresses, trips (driver phone etc.), pending actions and audit details are Fernet-encrypted. |
| Rate limiting | Per-user limits on prompt/confirm/attach; separate limit on login/register. |
| PromptShield as guard | Vendored in `shield/`. Scans every user prompt and every string returned by any app. Rules-only by default; ML layer with `MCPCONNECT_SHIELD_ML=1`. |
| Restart-safe | Pending confirmations are stored (encrypted) and survive a restart. |
| Timeouts, retries, idempotency | Slow apps are skipped after 4 s; READ calls retry once; every booking carries an idempotency key, so retries/double clicks can't double-book. |
| Tests | 46 unit/integration tests, 21 real-browser checks, CI workflow, 149-prompt evaluation. |

## How a request flows
`prompt → PromptShield → (split tasks) → parser → guard → resolve places → plan (apps in parallel, timeouts) → validate quotes → caps → rank → explain → [you confirm] → HMAC-checked, server-held action → app → ledger + audit`

## Adding your own app
Apps tab → **Attach another app**, or `POST /api/apps` with `{"type":"rest","id":"localcabs","name":"LocalCabs","endpoint":"https://...","tools":[{"name":"quote_rides","kind":"READ"},{"name":"book_ride","kind":"WRITE"}]}`.
Tool names decide where it plugs in; it joins every cab comparison automatically. Undeclared kinds default to WRITE (safe).

## Honest status: what is real, simulated, or unverified
- **Simulated:** all ride and food apps, driver names/phones/plates, driver photos (placeholder portraits), live driver movement (30x speed), and traffic level (a time-of-day model, even with OSRM, which has no live traffic).
- **Written from public docs and tested only against local stand-in servers, NOT the live services:** OpenStreetMap connector, Google Calendar connector, Anthropic LLM parser, MCP stdio connector, `mcp_bridge.py`. Try each once with your own keys before relying on it.
- **Browser features:** voice input and map tiles need a real browser and internet; I could not test speech recognition or the live map here.
- **Encryption scope:** address text, trips, pending actions and audit details are encrypted. Place labels, coordinates and settings are not (they must be queryable). The key sits next to the data (`.dbkey`), so this protects a copied database file, not a compromised server. Use disk encryption too.
- **Login:** fine for personal/small use. No email verification, password reset or 2FA.
- **PromptShield default is rules-only.** It blocks clear override attempts and fake role tags; subtle attacks can get through, which is why every action still needs your confirmation.
- **Evaluation:** cases are generated from my templates. The first run scored 139/155 and exposed two real bugs ("...in a cab" parsed into the place name; `<system>` tags not blocked), both fixed. 100% now means the parser handles these templates, not every sentence. Hindi/Kannada: 0/6 without the LLM parser, by design.
