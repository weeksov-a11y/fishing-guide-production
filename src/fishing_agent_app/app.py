import streamlit as st
import sys
import os
import requests
import urllib.parse
import re
import time
import math
import sqlite3
import uuid
import pandas as pd
import folium
from streamlit_folium import st_folium
from datetime import datetime, timedelta, timezone
# Streamlit Cloud now runs Python 3.14, where concurrent first imports of
# heavy packages (litellm, crewai) across session threads can raise
# _DeadlockError from the import lock. It is transient: retry briefly and
# the import completes once the other thread finishes.
def _import_with_retry(_name, _attempts=6):
    import importlib as _importlib
    for _i in range(_attempts):
        try:
            return _importlib.import_module(_name)
        except RuntimeError as _e:
            if "deadlock" not in str(_e).lower() or _i == _attempts - 1:
                raise
            time.sleep(1 + _i)

litellm = _import_with_retry("litellm")
# A deadlock-retried import can return a partially initialized litellm
# missing lazily loaded submodules CrewAI reaches for at generation time
# (litellm.exceptions). Force-load it and attach it explicitly.
litellm.exceptions = _import_with_retry("litellm.exceptions")

# CrewAI marks messages with a cache_breakpoint flag for prompt caching.
# Groq rejects that property outright, and litellm does not strip it on
# this path, so remove it right before the API call (same guard main.py
# already had; the Streamlit entrypoint was missing it).
_original_completion = litellm.completion
def _clean_groq_completion(*args, **kwargs):
    for _msg in kwargs.get("messages") or []:
        if isinstance(_msg, dict):
            _msg.pop("cache_breakpoint", None)
    return _original_completion(*args, **kwargs)
litellm.completion = _clean_groq_completion

# Groq 429 handling: do NOT let litellm retry internally.
# Free tier is 8k TPM; internal retries with short backoff just burn more budget and
# guarantee the next attempt also 429s (retry death spiral). One clean attempt per call --
# the app waits out the TPM window itself.
litellm.num_retries = 0

# 🛰️ Native Universal Hardware Geolocation Link
from streamlit_geolocation import streamlit_geolocation

sys.path.append(os.path.join(os.path.dirname(__file__), ".."))

# 🔑 Load the Groq Key from Secrets Vault
try:
    groq_key_fallback = st.secrets.get("GROQ_API_KEY", "") or os.environ.get("GROQ_API_KEY", "")
except Exception:
    # Current Streamlit raises SecretNotFoundError when no secrets exist at all;
    # the app must still load and fall back to the environment variable.
    groq_key_fallback = os.environ.get("GROQ_API_KEY", "")

os.environ["GROQ_API_KEY"] = groq_key_fallback
os.environ["LITELLM_DROP_PARAMS"] = "True"
os.environ["CREWAI_DISABLE_PROMPT_CACHING"] = "true"

LLM = _import_with_retry("crewai").LLM
FishingAgentApp = _import_with_retry("fishing_agent_app.crew").FishingAgentApp
try:
    from fishing_agent_app.patterns import pattern_slice, REGIONAL, GAME_FISH_WORDS, match_species, rank_for_system
except Exception:
    from patterns import pattern_slice, REGIONAL, GAME_FISH_WORDS, match_species, rank_for_system

# 🚀 Configured with Groq's active gpt-oss-20b model and token limits to prevent TPM rate limits
production_llm = LLM(
    model="groq/openai/gpt-oss-20b",
    api_key=groq_key_fallback,
    temperature=0.1,
    # gpt-oss is a reasoning model: its thinking counts against max_tokens.
    # At 1000 it can spend the whole budget reasoning and return no content.
    # Low reasoning effort + headroom keeps answers coming within free TPM.
    max_tokens=3000,
    reasoning_effort="low"
)
logo_path = os.path.join(os.path.dirname(__file__), "app_icon.png")
st.set_page_config(page_title="Global Mobile Fishing Crew", page_icon=logo_path, layout="wide")
st.title("🎣 Mobile Fishing Advisor")
st.logo(logo_path)

# =====================================================================
# ⚡ CENTRAL ANTI-LAG CACHING MATRIX
# =====================================================================
@st.cache_data(ttl=600)
def get_coordinates_from_osm(search_query, lat=None, lon=None, limit=5):
    # Nominatim search biased toward the anchor point.
    # Returns up to `limit` candidates (with address details) so callers
    # can rank by state match and distance instead of trusting one blind hit.
    headers = {'User-Agent': 'PNWFishingAdvisorApp/2.0'}
    try:
        params = {
            "q": search_query,
            # No countrycodes restriction: this is a global app. Restricting
            # to us,ca,mx made "Nairobi" match a Busch Gardens tram stop in
            # Tampa, Florida instead of Nairobi, Kenya.
            "format": "json",
            "limit": limit,
            "addressdetails": 1,
        }
        if lat is not None and lon is not None:
            d = 1.5  # ~100-mile viewbox bias around the anchor
            params["viewbox"] = f"{lon-d},{lat+d},{lon+d},{lat-d}"
        url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(params)
        res = requests.get(url, headers=headers, timeout=8).json()
        return res if isinstance(res, list) else []
    except Exception:
        return []

@st.cache_data(ttl=600)
def get_address_from_gps(lat, lon):
    headers = {'User-Agent': 'PNWFishingAdvisorApp/2.0'}
    try:
        url = f"https://nominatim.openstreetmap.org/reverse?lat={lat}&lon={lon}&format=json"
        res = requests.get(url, headers=headers, timeout=5).json()
        address = res.get('address', {})
        
        city = address.get('city', address.get('town', address.get('suburb', address.get('county', address.get('village', 'Local Area')))))
        state = address.get('state', address.get('state_district', address.get('region', '')))
        country = address.get('country', '')
        return {'city': city, 'state': state, 'country': country}
    except Exception:
        return {'city': 'Local Area', 'state': '', 'country': ''}

def haversine_miles(lat1, lon1, lat2, lon2):
    # Great-circle distance in miles.
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin(math.radians(lat2 - lat1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))

def pick_best_osm_result(results, anchor_lat, anchor_lon, state):
    # Pick the candidate in the right state and closest to the anchor.
    # State match first, then haversine distance. Never trusts
    # Nominatim's importance ranking alone.
    if not results:
        return None
    want_state = (state or "").strip().lower()
    state_known = bool(want_state) and want_state != "local region"
    scored = []
    for res in results:
        try:
            rlat, rlon = float(res["lat"]), float(res["lon"])
        except (KeyError, ValueError, TypeError):
            continue
        addr = res.get("address") or {}
        rstate = (addr.get("state") or "").lower()
        state_ok = bool(state_known and rstate and (want_state in rstate or rstate in want_state))
        if anchor_lat is not None and anchor_lon is not None:
            dist = haversine_miles(anchor_lat, anchor_lon, rlat, rlon)
        else:
            dist = float("inf")
        scored.append((0 if state_ok else 1, dist, res))
    if not scored:
        return None
    scored.sort(key=lambda t: (t[0], t[1]))
    return scored[0][2]

def rank_manual_location(results, query):
    # A typed place name must resolve to the place, not a same-named tram
    # stop, park, or business. Prefer settlements/administrative areas and
    # real water bodies; penalize minor POIs. Nominatim importance breaks ties.
    if not results:
        return None
    q = (query or "").strip().lower()
    def score(res):
        cls = (res.get("class") or "").lower()
        typ = (res.get("type") or "").lower()
        name = (res.get("name") or "").strip().lower()
        try:
            importance = float(res.get("importance") or 0)
        except (TypeError, ValueError):
            importance = 0.0
        pts = importance * 10
        if name and (name == q or q.startswith(name + ",")):
            pts += 2  # small: must not let Munich, ND beat München on spelling alone
        if cls in ("place", "boundary") and typ in ("city", "town", "village", "municipality", "county", "state", "country", "administrative", "suburb", "hamlet"):
            pts += 50
        elif cls == "natural" and typ in ("water", "lake", "river", "bay", "strait", "reservoir"):
            pts += 40
        elif cls == "waterway":
            pts += 35
        elif cls in ("leisure", "tourism", "amenity", "railway", "building", "shop", "highway"):
            pts -= 50
        return pts
    return max(results, key=score)

def resolve_lake_location(query_body, anchor_lat, anchor_lon, state, quiet=False, max_miles=60):
    # Resolve a lake name to (lat, lon) near the anchor.
    # Tries state-qualified then bare queries, always proximity-ranked.
    # Returns None instead of a far-away guess.
    candidates = []
    want_state = (state or "").strip()
    if want_state and want_state.lower() != "local region":
        candidates = get_coordinates_from_osm(f"{query_body}, {want_state}", lat=anchor_lat, lon=anchor_lon)
    if not candidates:
        candidates = get_coordinates_from_osm(query_body, lat=anchor_lat, lon=anchor_lon)
    best = pick_best_osm_result(candidates, anchor_lat, anchor_lon, want_state)
    if not best:
        return None
    try:
        blat, blon = float(best["lat"]), float(best["lon"])
    except (KeyError, ValueError, TypeError):
        return None
    if anchor_lat is not None and haversine_miles(anchor_lat, anchor_lon, blat, blon) > max_miles:
        if not quiet:
            st.warning("Lake '" + query_body + "' only matched places far from your location - keeping your anchor point instead.")
        return None
    return (blat, blon)

@st.cache_data(ttl=600)
def fetch_cached_weather(lat, lon):
    # Primary: Open-Meteo. Its free daily cap is per-IP and Streamlit
    # Cloud shares egress IPs, so a 429 there must not blank the weather:
    # fall back to MET Norway (free, no key) normalized to the same shape.
    try:
        url = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current=temperature_2m,cloud_cover,surface_pressure,pressure_msl,wind_speed_10m,wind_direction_10m,wind_gusts_10m,is_day&hourly=surface_pressure,pressure_msl,precipitation,temperature_2m&daily=sunrise,sunset&past_days=3&temperature_unit=fahrenheit&wind_speed_unit=mph&timezone=auto"
        _r = requests.get(url, timeout=6)
        if _r.status_code == 200:
            _d = _r.json()
            if _d.get("current"):
                _d["_source"] = "Open-Meteo"
                return _d
    except Exception:
        pass
    try:
        _r = requests.get(
            "https://api.met.no/weatherapi/locationforecast/2.0/compact",
            params={"lat": round(float(lat), 4), "lon": round(float(lon), 4)},
            headers={"User-Agent": "fishing-guide-production/1.0"},
            timeout=8,
        )
        if _r.status_code != 200:
            return None
        _series = _r.json()["properties"]["timeseries"]
        _now = datetime.now(timezone.utc)
        _cur = min(_series, key=lambda e: abs(datetime.fromisoformat(e["time"].replace("Z", "+00:00")) - _now))
        _det = _cur["data"]["instant"]["details"]
        _hourly = {"time": [], "surface_pressure": [], "precipitation": [], "temperature_2m": []}
        for _e in _series:
            _d2 = _e["data"]["instant"]["details"]
            _hourly["time"].append(_e["time"])
            _hourly["surface_pressure"].append(_d2.get("air_pressure_at_sea_level"))
            _hourly["temperature_2m"].append(_d2.get("air_temperature", 0) * 9 / 5 + 32)
            _hourly["precipitation"].append((_e["data"].get("next_1_hours", {}).get("details", {}) or {}).get("precipitation_amount", 0.0))
        return {
            "_source": "MET Norway (Open-Meteo limit reached)",
            "current": {
                "time": _cur["time"],
                "temperature_2m": _det.get("air_temperature", 0) * 9 / 5 + 32,
                "cloud_cover": _det.get("cloud_area_fraction", 0),
                "surface_pressure": _det.get("air_pressure_at_sea_level"),
                "pressure_msl": _det.get("air_pressure_at_sea_level"),
                "wind_speed_10m": _det.get("wind_speed", 0) * 2.23694,
                "wind_direction_10m": _det.get("wind_from_direction"),
                "wind_gusts_10m": (_det.get("wind_speed_of_gust") or _det.get("wind_speed", 0)) * 2.23694,
                "is_day": 1 if 7 <= _now.hour <= 19 else 0,
            },
            "hourly": _hourly,
            "daily": {},
        }
    except Exception:
        return None

def scout_real_water_bodies(lat, lon, saltwater=False, radius_m=60000):
    """Real named water bodies near the anchor from OpenStreetMap.
    The LLM used to invent these names (garbled 'lake 2000' etc.);
    geography must come from geographic data, ranked by distance."""
    if saltwater:
        _q = f'''[out:json][timeout:25];(node["leisure"~"fishing|marina"]["name"](around:{radius_m},{lat},{lon});way["leisure"~"fishing|marina"]["name"](around:{radius_m},{lat},{lon});way["man_made"="pier"]["name"](around:{radius_m},{lat},{lon});way["natural"="bay"]["name"](around:{radius_m},{lat},{lon}););out center tags 200;'''
        _queries = [_q]
    else:
        # Separate queries: one capped union lets creeks crowd out big
        # lakes/rivers (Austin lost Colorado River, Munich lost Isar).
        _queries = [
            f'''[out:json][timeout:25];(way["natural"="water"]["water"~"lake|reservoir"]["name"](around:{radius_m},{lat},{lon});relation["natural"="water"]["water"~"lake|reservoir"]["name"](around:{radius_m},{lat},{lon}););out center tags 300;''',
            f'''[out:json][timeout:25];(way["waterway"="river"]["name"](around:{radius_m},{lat},{lon});relation["waterway"="river"]["name"](around:{radius_m},{lat},{lon}););out center tags 300;''',
            f'''[out:json][timeout:25];(way["natural"="water"]["name"](around:25000,{lat},{lon});way["waterway"="stream"]["name"](around:25000,{lat},{lon}););out center tags 200;''',
        ]
    for _ep in ("https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter"):
        try:
            _elements = []
            for _q in _queries:
                _r = requests.post(_ep, data={"data": _q}, timeout=30, headers={"User-Agent": "fishing-guide-production/1.0"})
                if _r.status_code == 200:
                    _elements += _r.json().get("elements", [])
            if not _elements:
                continue
            _seen, _out = {}, []
            for _e in _elements:
                _tags = _e.get("tags", {}) or {}
                _name = (_tags.get("name") or "").strip()
                _c = _e.get("center") or {"lat": _e.get("lat"), "lon": _e.get("lon")}
                if not _name or _c.get("lat") is None:
                    continue
                _low = _name.lower()
                if any(_b in _low for _b in ("holding pond", "retention", "detention", "wastewater", "sewage", "stormwater", "fountain", "water quality", "drying basin", "observation deck", "cruise terminal", "reflecting pool", "pool of reflection", "swimming", " baths")) or (_tags.get("water") or "") in ("reflecting_pool", "swimming_pool", "swimming_area") or re.match(r"pond [0-9]", _low):
                    continue
                _dist = haversine_miles(lat, lon, float(_c["lat"]), float(_c["lon"]))
                if _low in _seen and _seen[_low] <= _dist:
                    continue
                _seen[_low] = _dist
                _kind = _tags.get("water") or _tags.get("waterway") or _tags.get("leisure") or _tags.get("natural") or "water"
                _small = _kind in ("stream", "pond") or any(w in _low for w in (" creek", "bach", " slough", " branch", " pond"))
                _bonus = 8.0 if _small else 0 if _kind in ("lake", "reservoir", "river") else 2.0
                _out.append((_dist + _bonus, _dist, _name, _kind))
            _out.sort()
            _uniq, _names = [], set()
            for _row in _out:
                if _row[2].lower() not in _names:
                    _names.add(_row[2].lower()); _uniq.append(_row)
            if _uniq:
                return [(n, round(d, 1), k) for _, d, n, k in _uniq[:8]]
        except Exception:
            continue
    return []

@st.cache_data(ttl=86400)
def species_near(lat, lon, state="", saltwater=False, system_type=""):
    """Likely game fish near coords from real occurrence records
    (iNaturalist species counts, free/no key), regional fallback.
    Presence in a specific lake is never claimed from area records."""
    try:
        _r = requests.get("https://api.inaturalist.org/v1/observations/species_counts",
            params={"lat": lat, "lng": lon, "radius": 40, "taxon_id": 47178, "per_page": 100},
            headers={"User-Agent": "fishing-guide-production/1.0"}, timeout=10)
        if _r.status_code == 200:
            _out = []
            for _res in _r.json().get("results", []):
                _name = ((_res.get("taxon") or {}).get("preferred_common_name") or "").strip()
                _nl = _name.lower()
                _fw_only = any(w in _nl for w in ("peacock bass", "florida bass", "largemouth", "smallmouth", "bluegill", "sunfish", "crappie", "walking catfish", "sailfin catfish", "tilapia", "carp"))
                _sw_only = any(w in _nl for w in ("seabass", "seaperch", "snook", "tarpon", "snapper", "grouper", "mackerel", "flathead", "trevally", "kingfish", "bream", "whiting", "mullet"))
                if _name and any(w in _nl for w in GAME_FISH_WORDS) and not (saltwater and _fw_only) and not (not saltwater and _sw_only):
                    _out.append((_name.title(), int(_res.get("count", 0))))
            if _out:
                # Rivers vs Lakes must change the list: rank real area
                # candidates by habitat fit (tilapia/crappie up for
                # lakes, river catfish/trout up for rivers). This arg
                # is in the cache key, so pills cannot go stale.
                _out = rank_for_system(_out, system_type if not saltwater else "")
                return _out[:10], "iNaturalist occurrence records within ~25 mi (area records, not proof for one lake)"
    except Exception:
        pass
    _reg = REGIONAL.get((state or "").strip().lower(), [])
    _pairs = rank_for_system([(n.title(), 0) for n in _reg], system_type if not saltwater else "")
    return _pairs, "regional range fallback (occurrence lookup unavailable)"

# =====================================================================
# 🗄️ DATABASE SYSTEM (SQLite Permanent Local Storage)
# =====================================================================
DB_FILE = "premium_catches.db"

def init_db():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS catch_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            lake_name TEXT,
            species TEXT,
            weight REAL,
            latitude REAL,
            longitude REAL,
            substrate TEXT,
            user_id TEXT
        )
    """)
    # Migration for databases created before per-user logs: add the column.
    # Rows logged before this change have user_id NULL and are shown to
    # nobody -- pre-launch catches must not leak into a stranger's log.
    cols = [row[1] for row in cursor.execute("PRAGMA table_info(catch_log)")]
    if "user_id" not in cols:
        cursor.execute("ALTER TABLE catch_log ADD COLUMN user_id TEXT")
    # Quota guard + shared caches (ad-funded launch: protect the shared
    # Groq free tier so one heavy user cannot drain it for everyone).
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS usage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            day TEXT,
            kind TEXT,
            est_tokens INTEGER,
            via_bonus INTEGER DEFAULT 0
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS bonus_grants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            kind TEXT,
            credits INTEGER,
            ts TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS shared_cache (
            cache_key TEXT PRIMARY KEY,
            kind TEXT,
            payload TEXT,
            created_at REAL
        )
    """)
    conn.commit()
    conn.close()

init_db()

def get_user_id():
    # Per-user catch log without accounts: each visitor gets a private
    # random code carried in the page URL (?uid=...). Bookmarking the page
    # keeps the same log on that device; the code is the key, so the link
    # should not be shared. Nothing about the person is collected.
    if st.session_state.get("user_id"):
        return st.session_state.user_id
    uid = ""
    try:
        uid = st.query_params.get("uid", "") or ""
    except Exception:
        uid = ""
    if not uid:
        uid = uuid.uuid4().hex
        try:
            st.query_params["uid"] = uid
        except Exception:
            pass
    st.session_state.user_id = uid
    return uid

USER_ID = get_user_id()

def fetch_user_catches(user_id):
    conn = sqlite3.connect(DB_FILE)
    try:
        return pd.read_sql_query(
            "SELECT * FROM catch_log WHERE user_id = ?", conn, params=(user_id,)
        )
    finally:
        conn.close()

def insert_catch(user_id, timestamp, lake_name, species, weight, latitude, longitude, notes):
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.execute("""
            INSERT INTO catch_log (timestamp, lake_name, species, weight, latitude, longitude, substrate, user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (timestamp, lake_name, species, weight, latitude, longitude, notes, user_id))
        conn.commit()
    finally:
        conn.close()

# =====================================================================
# 🛡️ QUOTA GUARD (ad-funded launch)
# The Groq free tier is shared by every public user (~200k tokens/day).
# Per-user daily allowances + a global daily token budget keep one heavy
# user from draining it. Repeat locations are served from a shared cache
# and never charged. Rewarded ads in the Android app will grant bonus
# credits via grant_bonus_credits(); until then the daily allowance is it.
# Limits are env-overridable so they can be raised when ad revenue funds
# the paid tier, without a code change.
# =====================================================================
def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default

FREE_LIMITS = {
    "strategy": _env_int("FISHING_FREE_STRATEGIES_PER_DAY", 3),
    "scout": _env_int("FISHING_FREE_SCOUTS_PER_DAY", 5),
}
EST_TOKENS = {"strategy": 6500, "scout": 450}
GLOBAL_DAILY_TOKEN_BUDGET = _env_int("FISHING_GLOBAL_DAILY_TOKEN_BUDGET", 180000)
STRATEGY_CACHE_TTL = _env_int("FISHING_STRATEGY_CACHE_TTL_SECONDS", 3 * 3600)
SCOUT_CACHE_TTL = _env_int("FISHING_SCOUT_CACHE_TTL_SECONDS", 7 * 24 * 3600)
QUOTA_EXEMPT_UIDS = {u.strip() for u in os.environ.get("FISHING_QUOTA_EXEMPT_UIDS", "").split(",") if u.strip()}

def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")

def _usage_count(user_id, kind, day=None):
    conn = sqlite3.connect(DB_FILE)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM usage_events WHERE user_id = ? AND kind = ? AND day = ?",
            (user_id, kind, day or _today()),
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()

def _global_tokens_today(day=None):
    conn = sqlite3.connect(DB_FILE)
    try:
        row = conn.execute(
            "SELECT COALESCE(SUM(est_tokens), 0) FROM usage_events WHERE day = ?",
            (day or _today(),),
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()

def bonus_balance(user_id, kind):
    conn = sqlite3.connect(DB_FILE)
    try:
        granted = conn.execute(
            "SELECT COALESCE(SUM(credits), 0) FROM bonus_grants WHERE user_id = ? AND kind = ?",
            (user_id, kind),
        ).fetchone()[0]
        spent = conn.execute(
            "SELECT COUNT(*) FROM usage_events WHERE user_id = ? AND kind = ? AND via_bonus = 1",
            (user_id, kind),
        ).fetchone()[0]
        return max(0, int(granted) - int(spent))
    finally:
        conn.close()

def grant_bonus_credits(user_id, kind, credits=1):
    # Called by the Android shell after a rewarded ad completes.
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.execute(
            "INSERT INTO bonus_grants (user_id, kind, credits, ts) VALUES (?, ?, ?, ?)",
            (user_id, kind, int(credits), datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()

def quota_check(user_id, kind):
    """Return (allowed, remaining_free, reason). reason: '', 'user', 'global'."""
    if user_id in QUOTA_EXEMPT_UIDS:
        return True, FREE_LIMITS.get(kind, 0), ""
    used = _usage_count(user_id, kind)
    remaining = max(0, FREE_LIMITS.get(kind, 0) - used)
    if _global_tokens_today() + EST_TOKENS.get(kind, 0) > GLOBAL_DAILY_TOKEN_BUDGET:
        return False, remaining, "global"
    if remaining > 0:
        return True, remaining, ""
    if bonus_balance(user_id, kind) > 0:
        return True, 0, ""
    return False, 0, "user"

def record_usage(user_id, kind):
    # Charge one use. Uses beyond the free allowance consume a bonus credit.
    if user_id in QUOTA_EXEMPT_UIDS:
        return
    via_bonus = 1 if _usage_count(user_id, kind) >= FREE_LIMITS.get(kind, 0) else 0
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.execute(
            "INSERT INTO usage_events (user_id, day, kind, est_tokens, via_bonus) VALUES (?, ?, ?, ?, ?)",
            (user_id, _today(), kind, EST_TOKENS.get(kind, 0), via_bonus),
        )
        conn.commit()
    finally:
        conn.close()

def shared_cache_get(cache_key, ttl_seconds):
    conn = sqlite3.connect(DB_FILE)
    try:
        row = conn.execute(
            "SELECT payload, created_at FROM shared_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if row and (time.time() - float(row[1])) <= ttl_seconds:
            return row[0]
        return None
    finally:
        conn.close()

def shared_cache_put(cache_key, kind, payload):
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO shared_cache (cache_key, kind, payload, created_at) VALUES (?, ?, ?, ?)",
            (cache_key, kind, payload, time.time()),
        )
        conn.commit()
    finally:
        conn.close()

if "scouted_lakes_options" not in st.session_state:
    st.session_state.scouted_lakes_options = []
if "active_water_body" not in st.session_state:
    st.session_state.active_water_body = ""

# =====================================================================
# 🛰️ STEP 1: POSITION & LOCATION ROUTING MODULE
# =====================================================================
st.subheader("📡 Step 1: Destination Routing Mode")
routing_mode = st.radio(
    "Set your search anchor method:",
    options=["🛰️ Use My Live GPS Coordinates", "📍 Enter a Location / City / Water Body"],
    horizontal=True
)

# Clear stale lake selections when the routing mode changes, otherwise
# an old state's lake can linger and resolve far away (P0-2).
if "prev_routing_mode" not in st.session_state:
    st.session_state.prev_routing_mode = routing_mode
if st.session_state.prev_routing_mode != routing_mode:
    st.session_state.active_water_body = ""
    st.session_state.scouted_lakes_options = []
    st.session_state.prev_routing_mode = routing_mode

lat, lon, location_name, base_anchor_city = None, None, "", ""
detected_state = ""
detected_country = ""
region_label = ""

if routing_mode == "🛰️ Use My Live GPS Coordinates":
    st.markdown("### 🛰️ Mobile Satellite Link")
    location_data = streamlit_geolocation()
    
    if location_data and location_data.get('latitude') is not None:
        lat = float(location_data['latitude'])
        lon = float(location_data['longitude'])
        
        geo_info = get_address_from_gps(lat, lon)
        city = geo_info['city']
        state = geo_info['state']
        
        detected_state = state
        detected_country = geo_info.get('country', '')
        region_label = ", ".join(x for x in [state, geo_info.get('country', '')] if x) or city
        location_name = f"{city}, {state}" if state else city
        base_anchor_city = location_name
        
        st.session_state.geo_miss_streak = 0
        st.success(f"🎯 Locked Position: **{location_name}** ({lat:.4f}, {lon:.4f})")
    else:
        st.session_state.geo_miss_streak = st.session_state.get("geo_miss_streak", 0) + 1
        st.write("⏳ *Awaiting satellite link activation...*")
        if st.session_state.geo_miss_streak >= 3:
            st.warning("📡 GPS is not responding (this needs HTTPS + location permission). Try the text search mode instead.")

elif routing_mode == "📍 Enter a Location / City / Water Body":
    user_location = st.text_input("📍 Type a City, State, ZIP, or specific Water Body:", value="")
    _q = user_location.strip()
    # Changing the typed place invalidates everything from the old place:
    # scouted spots, active water body, and any generated strategy.
    if st.session_state.get("prev_manual_query") != _q:
        st.session_state.prev_manual_query = _q
        st.session_state.scouted_lakes_options = []
        st.session_state.active_water_body = ""
        st.session_state.pop("current_raw_output", None)
        st.session_state.pop("scouted_lake_select", None)
    if _q:
        base_anchor_city = _q
        osm_res = get_coordinates_from_osm(_q, limit=8)
        best = rank_manual_location(osm_res, _q)
        if best:
            lat = float(best["lat"])
            lon = float(best["lon"])
            _addr = best.get("address") or {}
            _display = best.get("display_name") or _q
            # Show what it actually resolved to, never just echo the typing:
            # a wrong match must be visible, not silently catalogued.
            location_name = _display
            base_anchor_city = _display
            st.session_state.active_water_body = _q
            detected_state = _addr.get("state") or ""
            detected_country = _addr.get("country", "")
            region_label = ", ".join(x for x in [detected_state, _addr.get("country", "")] if x) or _display.split(",")[0]
            st.success(f"🎯 Position Resolved: **{_display}** ({lat:.4f}, {lon:.4f})")
        else:
            st.error(f"📍 Could not find '{_q}' on the map. Check the spelling or add a state/country (e.g. 'Nairobi, Kenya'). No location is set, so no species catalog is shown.")

input_state = detected_state

# =====================================================================
# 🎨 STEP 2, 3 & 4: CONFIGURATION MENUS
# =====================================================================
st.markdown("---")
config_col1, config_col2 = st.columns(2)

with config_col1:
    st.markdown("### 🌊 2. Environment")
    env_choice = st.segmented_control("System framework:", options=["Freshwater", "Saltwater (Marine)"], default="Freshwater", label_visibility="collapsed")

with config_col2:
    st.markdown("### 🗺️ 3. System Type")
    if env_choice == "Freshwater":
        fw_category = st.segmented_control("Water body type:", options=["🏞️ Rivers", "🏡 Lakes"], default="🏡 Lakes", label_visibility="collapsed")
    else:
        st.markdown(f"<p style='color: #22c55e; font-size: 14px; margin-top: 8px;'>⚓ Marine Management Active</p>", unsafe_allow_html=True)
        fw_category = "🏡 Lakes"

st.markdown("---")
st.markdown(f"### 🎣 4. Select Target Species ({region_label} Catalog)" if region_label else "### 🎣 4. Select Target Species")

if input_state == "Washington":
    species_options = ["Crappie", "Rainbow Trout", "Largemouth Bass", "Smallmouth Bass", "Yellow Perch", "King Salmon (Chinook)", "Silver Salmon (Coho)", "Cutthroat Trout", "Walleye"] if env_choice == "Freshwater" else ["Resident Coho Salmon", "Blackmouth (Chinook)", "Puget Sound Surfperch", "Flounder", "Lingcod", "Halibut"]
elif input_state == "Oregon":
    species_options = ["Rainbow Trout", "Largemouth Bass", "Smallmouth Bass", "Crappie", "Yellow Perch", "Spring Chinook"] if env_choice == "Freshwater" else ["Ocean Chinook", "Ocean Coho", "Rockfish", "Lingcod", "Pacific Halibut"]
else:
    _occ, _occ_src = species_near(round(float(lat), 2), round(float(lon), 2), input_state, saltwater=(env_choice != "Freshwater"), system_type=("rivers" if "Rivers" in fw_category else "lakes")) if lat and lon else ([], "")
    species_options = [n for n, c in _occ[:8]] or (["Local Freshwater Gamefish"] if env_choice == "Freshwater" else ["Coastal Gamefish"])
if env_choice == "Freshwater" and input_state in ("Washington", "Oregon"):
    species_options = [n for n, c in rank_for_system([(n, 0) for n in species_options], "rivers" if "Rivers" in fw_category else "lakes")]

target_fish = st.pills("Choose target profile:", options=species_options, default=species_options[0] if species_options else "", label_visibility="collapsed", key=f"species_pills_{round(float(lat),2) if lat else 'none'}_{round(float(lon),2) if lon else 'none'}_{env_choice}_{fw_category}")

# Switching environment invalidates the other environment's selections:
# clear scouted spots, the active water body, and any stale strategy output.
if st.session_state.get("last_env_choice") != env_choice:
    st.session_state["last_env_choice"] = env_choice
    st.session_state.scouted_lakes_options = []
    st.session_state.active_water_body = ""
    st.session_state.pop("current_raw_output", None)
    st.session_state.pop("scouted_lake_select", None)

# =====================================================================
# 🔍 PHASE 1 ENGINE: REGIONAL SCOUTING ENGINE
# =====================================================================
st.markdown("---")
# 🗺️ State-aware offline fallback lakes (used only if the AI scout call fails)
FALLBACK_LAKES_BY_STATE = {
    "Washington": ["Lake Washington", "Lake Sammamish", "Lake Tapps", "American Lake", "Lake Whatcom"],
    "Oregon": ["Hagg Lake", "Detroit Lake", "Timothy Lake", "Trillium Lake", "Wallowa Lake"],
    "California": ["Clear Lake", "Lake Berryessa", "Lake Shasta", "Diamond Valley Lake", "Lake Tahoe"],
    "Texas": ["Lake Fork", "Lake Travis", "Toledo Bend Reservoir", "Sam Rayburn Reservoir", "Lake Conroe"],
    "Pennsylvania": ["Raystown Lake", "Lake Wallenpaupack", "Pymatuning Reservoir", "Lake Nockamixon", "Blue Marsh Lake"],
}
DEFAULT_FALLBACK_LAKES = ["Lake Washington", "Clear Lake", "Lake Fork", "Raystown Lake", "Lake Tahoe"]

def get_fallback_lakes(state):
    """Return offline backup lakes for the detected state."""
    return FALLBACK_LAKES_BY_STATE.get(state, DEFAULT_FALLBACK_LAKES)

# Saltwater (marine) equivalents: public piers, jetties, and marine parks.
FALLBACK_PIERS_BY_STATE = {
    "Washington": ["Edmonds Fishing Pier", "Des Moines Fishing Pier", "Les Davis Pier", "Alki Beach Park", "Mukilteo Lighthouse Park"],
    "Oregon": ["Yaquina Bay South Jetty", "Tillamook Bay South Jetty", "Siuslaw River South Jetty", "Winchester Bay South Jetty", "Columbia River South Jetty"],
    "California": ["Santa Monica Pier", "Manhattan Beach Pier", "Redondo Beach Pier", "Huntington Beach Pier", "San Clemente Pier"],
    "Texas": ["Port Aransas South Jetty", "San Luis Pass", "Packery Channel", "Galveston Seawall", "Matagorda Beach"],
    "Pennsylvania": ["Presque Isle Bay", "Erie Harbor North Pier", "Walnut Creek Access", "Trout Run", "Godfrey Run"],
}
DEFAULT_FALLBACK_PIERS = ["Santa Monica Pier", "Edmonds Fishing Pier", "Huntington Beach Pier", "Port Aransas South Jetty", "Redondo Beach Pier"]

def get_fallback_piers(state):
    """Return offline backup saltwater access points for the detected state."""
    return FALLBACK_PIERS_BY_STATE.get(state, DEFAULT_FALLBACK_PIERS)

def get_offline_spots(state, env_choice):
    """Offline backup spots honoring the selected environment."""
    if env_choice == "Freshwater":
        return get_fallback_lakes(state)
    return get_fallback_piers(state)

@st.cache_data(ttl=1800, show_spinner=False)
def run_tactical_crew(target_fish, environment, current_state, water_temp, barometric_pressure, cloud_cover, wind_speed, water_clarity):
    # Builds the crew fresh on each uncached call and runs one kickoff.
    # Cached by inputs for 30 min so repeat taps do not re-burn Groq tokens.
    _crew = FishingAgentApp().crew()
    for _agent in _crew.agents:
        _agent.llm = production_llm
    if hasattr(_crew, 'tasks'):
        for _task in _crew.tasks:
            if hasattr(_task, 'agent') and _task.agent:
                _task.agent.llm = production_llm
    _res = _crew.kickoff(inputs={
        'target_fish': target_fish,
        'environment': environment,
        'current_state': current_state,
        'water_temp': water_temp,
        'barometric_pressure': barometric_pressure,
        'cloud_cover': cloud_cover,
        'wind_speed': wind_speed,
        'water_clarity': water_clarity,
    })
    return _res.raw if hasattr(_res, 'raw') else str(_res)

st.subheader("🔍 Phase 1: Scout Regional Hotspots (Optional)")
_is_saltwater = env_choice != "Freshwater"
st.info("Find top rated saltwater access points nearby, or proceed directly using your anchor location." if _is_saltwater else "Find top rated water bodies nearby, or proceed directly using your anchor location.")

anchor_ready = lat is not None and lon is not None
if not anchor_ready:
    st.caption("📍 Set your location above to enable scouting.")
if st.button("🔍 Scout Top 5 Saltwater Access Points" if _is_saltwater else "🔍 Scout Top 5 Local Water Bodies", type="secondary", use_container_width=True, disabled=not anchor_ready):
    search_anchor = base_anchor_city if base_anchor_city else f"{lat}, {lon}"
    target_species = target_fish if target_fish else "Gamefish"
    spot_kinds = "public saltwater fishing access points (fishing piers, jetties, marine parks, boat launches, or shoreline access)" if _is_saltwater else "public fishing spots (lakes, rivers, reservoirs, or access parks)"

    # Shared cache first: repeat locations cost no Groq tokens and are
    # never charged against the user's daily allowance.
    _scout_key = f"scout|{search_anchor.strip().lower()}|{target_species.strip().lower()}|{env_choice}"
    _cached_scout = shared_cache_get(_scout_key, SCOUT_CACHE_TTL)
    _scout_allowed, _scout_left, _scout_reason = quota_check(USER_ID, "scout")

    # Real geography first: named water bodies from OpenStreetMap,
    # ranked by distance. No LLM-invented names, no Groq quota used.
    cleaned_list = []
    with st.spinner(f"🗺️ Finding real {'saltwater access points' if _is_saltwater else 'lakes and rivers'} near {search_anchor}..."):
        _real = scout_real_water_bodies(lat, lon, saltwater=_is_saltwater)
    if _real:
        st.session_state.scouted_details = {n: f"{d} mi · {k}" for n, d, k in _real}
        cleaned_list = [n for n, d, k in _real[:5]]
        st.caption("📍 Real places from OpenStreetMap, nearest first: " + " · ".join(f"{n} ({d} mi)" for n, d, k in _real[:5]))
    else:
        st.warning("⚠️ Map data lookup did not return nearby water bodies — showing offline backup spots.")
        cleaned_list = get_offline_spots(detected_state, env_choice)

    st.session_state.scouted_lakes_options = cleaned_list[:5]
    st.success(f"🎯 Found {len(cleaned_list[:5])} real nearby locations!")

if st.session_state.scouted_lakes_options:
    selected_suggested = st.selectbox(
        "🎯 Select a scouted hotspot to refine your target (optional):",
        options=["(Use Main Anchor Location)"] + st.session_state.scouted_lakes_options,
        index=0,
        key="scouted_lake_select",
    )
    if selected_suggested and selected_suggested != "(Use Main Anchor Location)":
        st.session_state.active_water_body = selected_suggested

active_water_body = st.session_state.active_water_body if st.session_state.active_water_body else location_name

if active_water_body and active_water_body != location_name:
    try:
        display_name = active_water_body.strip()
        query_body = display_name
        if input_state == "Washington":
            if re.search(r"kapow", query_body, re.IGNORECASE):
                query_body = "Lake Kapowsin"
            elif re.search(r"ohop", query_body, re.IGNORECASE):
                query_body = "Lake Ohop"
        if env_choice == "Freshwater" and fw_category == "🏡 Lakes" and not re.search(r"\b(lake|river|reservoir|creek|pond|park|bay)\b", query_body, re.IGNORECASE):
            query_body = f"Lake {query_body}"

        # Proximity-ranked resolution: state match first, then distance.
        # Never silently accepts a far-away guess.
        resolved = resolve_lake_location(query_body, lat, lon, input_state)
        if resolved:
            lat, lon = resolved
            active_water_body = display_name
        else:
            st.warning("Could not pin down '" + display_name + "' on the map - showing your anchor location instead.")
    except Exception:
        pass

# =====================================================================
# 📋 STEP 4.5: MICRO-TARGETING SURVEY FACTORS
# =====================================================================
water_clarity, cover_type, spawn_phase, fishing_style = None, None, None, None
if lat and lon:
    st.markdown("---")
    st.markdown("### 🛠️ Step 4.5: Micro-Targeting Survey Factors")
    with st.expander("🔬 Fine-Tune Algorithmic Factor Controls", expanded=True):
        s_col1, s_col2 = st.columns(2)
        with s_col1:
            water_clarity = st.radio("💧 Current Water Clarity Observation:", options=["🤖 Let AI Agents Decide", "Clear Water Visibility", "Slightly Stained / Milky", "Stained / Muddy Runoff"], horizontal=True)
            _cover_options = ["🤖 Let AI Agents Decide", "Pier Pilings & Structure", "Rocky Jetty & Riprap", "Sandy Beach Troughs", "Kelp Beds & Eelgrass"] if env_choice != "Freshwater" else ["🤖 Let AI Agents Decide", "Submerged Timber/Logs", "Heavy Vegetation/Lily Pads", "Rocky Drop-offs & Riprap", "Docks & Structural Pilings"]
            cover_type = st.radio("🌿 Dominant Visible Structure/Cover:", options=_cover_options, horizontal=True)
        with s_col2:
            spawn_phase = st.radio("🐟 Lifecycle Breeding Target Stage:", options=["🤖 Let AI Agents Decide", "Deep Winter Staging", "Pre-Spawn Staging Flocks", "Shallow Spawning Beds", "Summer Post-Spawn Patterns"], horizontal=True)
            fishing_style = st.radio("👟 Mobility / Angler Framework:", options=["🤖 Let AI Agents Decide", "Foot / Shoreline Angler", "Power Boat / Deep Hull", "Kayak / Stealth Shallow"], horizontal=True)

# =====================================================================
# 🚀 STEP 5: RUN COMPILATION ENGINE & RENDER DASHBOARD UI (3 TABS)
# =====================================================================
if lat and lon:
    st.markdown("---")
    st.subheader("⚡ Step 5: Dashboard & Strategy Analysis")
    execute_crew = st.button("🚀 Generate Tactical Strategy Plan", type="primary", use_container_width=True)
    _cap_allowed, _cap_left, _cap_reason = quota_check(USER_ID, "strategy")
    _cap_bonus = bonus_balance(USER_ID, "strategy")
    st.caption(f"🎣 Free AI strategies left today: {_cap_left} of {FREE_LIMITS['strategy']}" + (f" (+{_cap_bonus} bonus)" if _cap_bonus else "") + ". Repeat locations are served from cache and don't count.")

    try:
        weather = fetch_cached_weather(lat, lon)
        if not weather or 'current' not in weather:
            current = {'temperature_2m': 68.0, 'cloud_cover': 40, 'surface_pressure': 1013.25, 'wind_speed_10m': 6.0}
            trend, cloud_word, clarity_estimate = "Stable", "Partially Cloudy", "Clear Water Visibility"
            estimated_water_temp, current_air_temp = 64.0, 68.0
            _local_dt = datetime.now()

            diff = 0.0
            recent_rain = 0.0
        else:
            current = weather['current']
            # Hourly arrays span past+future; anchor every window to NOW.
            # (Old code compared pressure to the end of the forecast and
            # summed future rain -- the barometer trend was fiction.)
            _htimes = weather.get('hourly', {}).get('time', [])
            _now_i = len(_htimes) - 1
            try:
                _now_dt = datetime.now(timezone.utc)
                _parsed = []
                for _t in _htimes:
                    _dt = datetime.fromisoformat(str(_t).replace("Z", "+00:00"))
                    if _dt.tzinfo is None:
                        _dt = (_dt - timedelta(seconds=weather.get('utc_offset_seconds', 0) or 0)).replace(tzinfo=timezone.utc)  # Open-Meteo local naive times
                    _parsed.append(_dt)
                if _parsed:
                    _now_i = min(range(len(_parsed)), key=lambda i: abs((_parsed[i] - _now_dt).total_seconds()))
            except Exception:
                pass
            _press = weather.get('hourly', {}).get('pressure_msl') or weather.get('hourly', {}).get('surface_pressure', [])
            _p_now = current.get('pressure_msl') or current.get('surface_pressure') or (_press[_now_i] if _press else 1013.25)
            _p_3h = _press[max(0, _now_i - 3)] if _press else _p_now
            diff = (_p_now or 1013.25) - (_p_3h or _p_now or 1013.25)
            trend = "Rising rapidly" if diff > 1.5 else "Rising slowly" if diff > 0.4 else "Falling rapidly" if diff < -1.5 else "Falling slowly" if diff < -0.4 else "Stable"
            cloud_word = "Clear/Sunny" if current['cloud_cover'] < 20 else "Partially Cloudy" if current['cloud_cover'] < 60 else "Overcast"
            _precip = weather.get('hourly', {}).get('precipitation', [])
            recent_rain = sum(v or 0 for v in _precip[max(0, _now_i - 11):_now_i + 1]) / 25.4
            clarity_estimate = water_clarity if water_clarity and water_clarity != "🤖 Let AI Agents Decide" else ("Stained / Muddy Runoff" if (recent_rain > 0.50 or current['wind_speed_10m'] > 15) else "Slightly Stained / Milky" if recent_rain > 0.15 else "Clear Water Visibility")
            _temps = [v for v in weather.get('hourly', {}).get('temperature_2m', [])[max(0, _now_i - 71):_now_i + 1] if v is not None]
            estimated_water_temp = (0.7 * (sum(_temps) / len(_temps)) + 0.3 * current['temperature_2m']) if _temps else current['temperature_2m']
            current_air_temp = current['temperature_2m']
            try:
                _local_dt = datetime.fromisoformat(str(current.get('time')).replace('Z', '+00:00')).replace(tzinfo=None)
            except Exception:
                _local_dt = datetime.now()

        agency_name = "TPWD" if detected_state == "Texas" else "ODFW" if detected_state == "Oregon" else "PFBC" if detected_state == "Pennsylvania" else "WDFW" if detected_state == "Washington" else f"{detected_state} Wildlife"
        live_gauge_data = "Station data unavailable for static land locations."
        if env_choice == "Freshwater":
            try:
                # USGS Water Data API (api.waterdata.usgs.gov). The legacy
                # WaterServices IV endpoint is being decommissioned (Feb 2027).
                # latest-continuous = most recent observation per time series
                # ("instantaneous values" / IV): streamflow 00060 + gage height 00065.
                _gbbox = f"{lon-0.45:.4f},{lat-0.45:.4f},{lon+0.45:.4f},{lat+0.45:.4f}"
                _usgs = requests.get(
                    "https://api.waterdata.usgs.gov/ogcapi/v1/collections/latest-continuous/items",
                    params={"f": "json", "bbox": _gbbox, "parameter_code": "00060,00065", "limit": 25},
                    timeout=6,
                ).json()
                _cutoff = datetime.now(timezone.utc) - timedelta(days=7)
                _best = None
                for _ft in _usgs.get("features", []):
                    _pp = _ft.get("properties", {}) or {}
                    if _pp.get("value") in (None, ""):
                        continue
                    try:
                        _gdt = datetime.fromisoformat(str(_pp.get("time")))
                    except (ValueError, TypeError):
                        continue
                    if _gdt.tzinfo is None:
                        _gdt = _gdt.replace(tzinfo=timezone.utc)
                    if _gdt >= _cutoff and (_best is None or _gdt > _best[0]):
                        _best = (_gdt, _pp)
                if _best:
                    _pp = _best[1]
                    _gval = _pp.get("value")
                    _gunit = "CFS (Flow)" if "00060" in str(_pp.get("parameter_code", "")) else "ft (Height)"
                    _gloc = str(_pp.get("monitoring_location_id") or "")
                    _gsite = _gloc.split("-", 1)[-1] if "-" in _gloc else (_gloc or "unknown site")
                    try:
                        _gml = requests.get(
                            f"https://api.waterdata.usgs.gov/ogcapi/v1/collections/monitoring-locations/items/{_gloc}",
                            params={"f": "json"}, timeout=4,
                        ).json()
                        _gsite = _gml.get("properties", {}).get("monitoring_location_name") or _gsite
                    except Exception:
                        pass
                    live_gauge_data = f"\U0001f30a Gauge: {_gsite} | State: {_gval} {_gunit}"
            except Exception: pass

        bite_score = max(10, min(100, 50 + (20 if "Rising" in trend else 10 if "Stable" in trend else -15) + (15 if "Cloudy" in cloud_word or "Overcast" in cloud_word else 0) + (15 if current['wind_speed_10m'] < 10 else -20 if current['wind_speed_10m'] > 18 else 0)))
        card_border, score_color, rating_text = ("#22c55e", "#22c55e", "🏆 EXCELLENT CONDITIONS") if bite_score >= 75 else ("#eab308", "#eab308", "🟡 FAIR CONDITIONS") if bite_score >= 45 else ("#ef4444", "#ef4444", "🚨 TOUGH BITE WINDOW")

        major_start = "5:30 AM" if "Rising" in trend else "6:15 AM" if "Stable" in trend else "7:00 AM"
        major_end = "7:30 AM" if "Rising" in trend else "8:15 AM" if "Stable" in trend else "8:30 AM"
        minor_start = "4:30 PM" if current['cloud_cover'] > 50 else "6:00 PM"
        minor_end = "6:00 PM" if current['cloud_cover'] > 50 else "7:30 PM"
        bite_windows_text = f"🟢 **Major Peak:** {major_start} - {major_end} | 🟡 **Minor Window:** {minor_start} - {minor_end}"

        st.markdown(f"""
            <style>
                .bite-card {{ background-color: #1e293b; border-radius: 12px; padding: 20px; border-left: 6px solid {card_border}; margin-bottom: 20px; }}
                .bite-score {{ font-size: 32px; font-weight: bold; color: {score_color}; }}
                .window-text {{ color: #e2e8f0; font-size: 16px; margin-top: 10px; font-family: sans-serif; }}
            </style>
            <div class="bite-card">
                <span style="color: #94a3b8; font-size: 14px; font-weight: bold;">Live Tactical Analytics ({active_water_body})</span>
                <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 5px;">
                    <div class="bite-score">{bite_score}%</div>
                    <div style="font-weight: bold; color: {score_color};">{rating_text}</div>
                </div>
                <div class="window-text">⏱️ {bite_windows_text}</div>
            </div>
        """, unsafe_allow_html=True)

        tab_strat, tab_telemetry, tab_maps = st.tabs(["🎣 Fishing Strategy", "🌦️ Weather & Stats", "🗺️ Maps"])

        # TAB 1: FISHING STRATEGY
        with tab_strat:
            if execute_crew:
                with st.spinner("🤖 Formulating tactical operations..."):
                    selected_clarity = "dynamically determine water clarity based on recent rain/wind telemetry" if water_clarity == "🤖 Let AI Agents Decide" else water_clarity
                    selected_cover = "predict high-probability structure zones for this water body type" if cover_type == "🤖 Let AI Agents Decide" else f"focus around {cover_type}"
                    selected_spawn = f"automatically calculate the exact biological lifecycle phase for {target_fish} using the current month ({_local_dt.strftime('%B')}), location climate, and water temperature vectors" if spawn_phase == "🤖 Let AI Agents Decide" else f"utilize the {spawn_phase} lifecycle framework"
                    selected_style = "provide general tactical approaches for both shore and watercraft setups" if fishing_style == "🤖 Let AI Agents Decide" else f"tailored for a {fishing_style} approach pattern"

                    water_context = f"the area or water body named {active_water_body} in {detected_state}."
                    env_label = "saltwater (marine)" if env_choice != "Freshwater" else "freshwater"
                    
                    # Free-tier friendly: the 3-agent crew can exceed Groq's
                    # 8k TPM free limit in one kickoff. On a 429, wait out the
                    # token window and retry instead of surfacing the error.
                    _crew_inputs = {
                        'target_fish': target_fish,
                        'environment': f"{env_label} environment at {water_context} holding active targets. RIGHT NOW: {_local_dt.strftime('%A %B %d %Y %I:%M %p')} local, {cloud_word.lower()} skies, air {current_air_temp:.0f}F, recent rain {recent_rain:.2f} in/12h. Base depth, lure action and color on this date, light and weather. REFERENCE PATTERN (use, do not contradict without reason): " + pattern_slice(target_fish, _local_dt.month, trend, current.get('wind_speed_10m'), current.get('cloud_cover'), current.get('is_day', 1), estimated_water_temp, lat=lat) + " Your primary directive is to {selected_spawn}, optimize hot spots targeting areas to {selected_cover} under a setting of {selected_style}.",
                        'current_state': detected_state,
                        'water_temp': f"{estimated_water_temp:.1f}°F",
                        'barometric_pressure': f"{(current.get('pressure_msl') or current.get('surface_pressure') or 1013.25):.1f} hPa sea-level ({(current.get('pressure_msl') or current.get('surface_pressure') or 1013.25) * 0.02953:.2f} inHg), {trend.lower()} ({diff:+.1f} hPa in 3h)",
                        'cloud_cover': cloud_word,
                        'wind_speed': f"{current['wind_speed_10m']:.0f} mph from {current.get('wind_direction_10m', '?')} degrees, gusts {current.get('wind_gusts_10m', current['wind_speed_10m']):.0f} mph",
                        'water_clarity': selected_clarity,
                    }
                    # Shared cache first: a recent plan for the same inputs
                    # costs no Groq tokens and is never charged.
                    _strategy_key = "strategy|" + "|".join(str(_crew_inputs[k]).strip().lower() for k in sorted(_crew_inputs))
                    _cached_plan = shared_cache_get(_strategy_key, STRATEGY_CACHE_TTL)
                    _strat_allowed, _strat_left, _strat_reason = quota_check(USER_ID, "strategy")
                    _plan_text = None
                    _plan_error = None
                    if _cached_plan:
                        _plan_text = _cached_plan
                        st.caption("♻️ Served from the shared cache for this location — no AI budget used.")
                    elif not _strat_allowed:
                        if _strat_reason == "global":
                            st.warning("⏳ Today's free AI budget is used up. AI strategies reset tomorrow — weather, maps, and your catch log still work.")
                        else:
                            st.warning(f"⏳ You've used today's {FREE_LIMITS['strategy']} free AI strategies. Your allowance resets tomorrow, and the Android app will let you watch a short ad for more. Weather, maps, and your catch log still work.")
                    else:
                        for _attempt in range(2):
                            try:
                                _plan_text = run_tactical_crew(**_crew_inputs)
                                _plan_error = None
                                break
                            except Exception as _e:
                                _plan_error = _e
                                _msg = str(_e)
                                _flat = _msg.lower().replace(" ", "").replace("_", "")
                                _is_rl = "ratelimit" in _flat or "rate limit" in _msg.lower()
                                if _is_rl and _attempt == 0:
                                    # One deliberate retry after the TPM window clears.
                                    # Retrying sooner just burns budget and guarantees another 429.
                                    _m = re.search(r"try again in ([\d.]+)s", _msg)
                                    _wait = min(max((float(_m.group(1)) + 10) if _m else 70, 70), 95)
                                    st.info(f"\u23f3 Groq free tier is at its token limit \u2014 waiting ~{int(_wait)}s for it to reset, then retrying once...")
                                    time.sleep(_wait)
                                    continue
                                break
                        if _plan_text:
                            record_usage(USER_ID, "strategy")
                            shared_cache_put(_strategy_key, "strategy", _plan_text)
                    if _plan_text:
                        st.session_state.current_raw_output = _plan_text
                    elif _plan_error:
                        _emsg = str(_plan_error)
                        _eflat = _emsg.lower().replace(" ", "").replace("_", "")
                        if "ratelimit" in _eflat or "rate limit" in _emsg.lower():
                            st.warning("⏳ Groq\u2019s free tier is still at its token limit. Wait a minute or two, then tap **Generate** again \u2014 your settings are saved.")
                        else:
                            st.error(f"Strategy generation failed: {_plan_error}")
                    
            if "current_raw_output" in st.session_state:
                st.markdown(st.session_state.current_raw_output.split("### 🎣 Tactical Strategy Plan")[1].strip() if "### 🎣 Tactical Strategy Plan" in st.session_state.current_raw_output else st.session_state.current_raw_output)
            else:
                st.info("👈 Click **'🚀 Generate Tactical Strategy Plan'** above to run AI tactical analysis for this location.")

        # TAB 2: WEATHER & STATS
        with tab_telemetry:
            st.caption(f"🗺️ Fixed Anchor: {lat:.4f}, {lon:.4f} | Target Context: {active_water_body}")
            _sp_list, _sp_src = species_near(round(float(lat), 2), round(float(lon), 2), detected_state, saltwater=(env_choice != "Freshwater"), system_type=("rivers" if "Rivers" in fw_category else "lakes"))
            if _sp_list:
                st.markdown("### 🐟 Likely Species Near Here")
                st.write(" · ".join(f"{n}" + (f" ({c} records)" if c else "") for n, c in _sp_list))
                st.caption(f"Source: {_sp_src}. Check the pamphlet for seasons/limits before targeting.")
            _compass = ["N","NE","E","SE","S","SW","W","NW"]
            _wdir = current.get('wind_direction_10m')
            _wdir_txt = _compass[int((_wdir + 22.5) // 45) % 8] if _wdir is not None else "?"
            _press_hpa = current.get('pressure_msl') or current.get('surface_pressure') or 1013.25  # sea-level: surface pressure at altitude (Denver/Nairobi) is not a fishing barometer
            w_col1, w_col2, w_col3, w_col4 = st.columns(4)
            w_col1.metric("🌡️ Water Temp (est.)", f"{estimated_water_temp:.1f}°F")
            w_col2.metric("🌤️ Air Temp", f"{current_air_temp:.1f}°F")
            w_col3.metric("💨 Wind", f"{current['wind_speed_10m']:.0f} mph {_wdir_txt}", f"gusts {current.get('wind_gusts_10m', current['wind_speed_10m']):.0f} mph")
            w_col4.metric("☁️ Sky", cloud_word, f"{current.get('cloud_cover', '?')}% cloud")
            w2_col1, w2_col2, w2_col3, w2_col4 = st.columns(4)
            w2_col1.metric("🧭 Barometer", f"{_press_hpa * 0.02953:.2f} inHg", f"{trend} ({diff:+.1f} hPa/3h)")
            w2_col2.metric("🌧️ Rain (12h)", f"{recent_rain:.2f} in")
            _daily = (weather or {}).get('daily', {}) if isinstance(weather, dict) else {}
            _sun = ""
            try:
                _sun = f"☀️ {str(_daily['sunrise'][3])[-5:]} · 🌙 {str(_daily['sunset'][3])[-5:]}"
            except Exception:
                _sun = "Daylight" if current.get('is_day', 1) else "Dark"
            w2_col3.metric("💡 Light", "Daylight" if current.get('is_day', 1) else "Dark", _sun)
            w2_col4.metric("📅 Date/Time", _local_dt.strftime("%b %d"), _local_dt.strftime("%I:%M %p"))
            st.caption(f"Weather source: {(weather or {}).get('_source', 'fallback estimate') if isinstance(weather, dict) else 'fallback estimate'} · pressure {_press_hpa:.1f} hPa")
            
            st.markdown("---")
            st.markdown("### 🌊 Real-Time Water Gauges")
            st.info(live_gauge_data)
            
            st.markdown("---")
            st.markdown(f"### 🚨 Legal Compliance ({detected_state})")
            regulation_links = {"Washington": "https://wdfw.wa.gov/fishing/regulations", "Oregon": "https://myodfw.com/fishing/regulations", "Texas": "https://tpwd.texas.gov/regulations/outdoor-annual/fishing/", "Pennsylvania": "https://www.fishandboat.com/Fish/Regulations/Pages/default.aspx"}
            pamphlet_url = regulation_links.get(detected_state, "https://www.eregulations.com/")
            st.link_button(f"📖 Open Official {detected_state} Fishing Pamphlet", pamphlet_url, type="secondary")

        # TAB 3: MAPS (GOOGLE HYBRID SATELLITE ENGINE & IN-APP SQLITE LOGGING)
        with tab_maps:
            st.markdown(f"### 🗺️ Topographic Map: {active_water_body}")

            # Chart coverage is regional: USGS Topo is US-only and i-Boating
            # HD depth exists only for selected waters in listed countries
            # (US/Canada/UK-Ireland/Germany/Netherlands/Australia/NZ, parts of
            # Europe, Brazil, Argentina, South Africa...). Kenya is not listed.
            # Never promise a depth chart we cannot deliver.
            _country_l = (detected_country or "").strip().lower()
            _is_us = _country_l in ("united states", "united states of america", "usa", "us")
            _iboating_countries = {"united states","united states of america","usa","canada","united kingdom","ireland","germany","deutschland","netherlands","nederland","australia","new zealand","norway","norge","finland","suomi","sweden","sverige","croatia","hrvatska","ukraine","spain","españa","brazil","brasil","argentina","cyprus","denmark","danmark","malta","south africa","seychelles","mauritius","malaysia"}
            _iboating_ok = _country_l in _iboating_countries
            if _is_us:
                st.caption("USGS Topo by default — switch to Imagery/OpenTopoMap in the layer control (top right).")
            else:
                st.caption("OpenTopoMap by default here — USGS Topo covers the US only. Topographical and depth charts may not be available in your location; the layer control (top right) has OpenStreetMap too.")
                st.info("ℹ️ Topographical / HD depth charts may not be available in your location. The map above uses free OpenTopoMap/OpenStreetMap data, which shows land contours and water, but not lake depth everywhere.")
            st.caption("💡 **Tip:** Tap anywhere on the map below to capture the spot and log a new catch!")
            st.caption("🔒 **Your catch log is private to you.** It is keyed to a personal code in this page's address bar -- bookmark the page to keep your log on this device, and don't share the link.")
            
            if "map_view" not in st.session_state or st.session_state.get("last_water_body") != active_water_body:
                st.session_state.map_view = {"center": [lat, lon], "zoom": 14}
                st.session_state.last_water_body = active_water_body
            # NOTE: do NOT reset map_view["center"] here on every rerun.
            # Doing so snaps the map back to the anchor whenever the script
            # re-executes, fighting the user's pan/zoom gestures.

            # USGS National Map layers: free, no key, public domain.
            # NOTE: ArcGIS REST endpoints use {z}/{y}/{x} order - do not 'fix'.
            # USGS retired USGSImageryTopo 2026-11-16 (now 404s); ImageryOnly is the live replacement.
            m = folium.Map(
                location=st.session_state.map_view["center"], 
                zoom_start=st.session_state.map_view["zoom"],
                tiles=("https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile/{z}/{y}/{x}" if _is_us else "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png"),
                attr=("USGS The National Map" if _is_us else "Map data: © OpenStreetMap contributors, SRTM | Map style: © OpenTopoMap (CC-BY-SA)"),
                name=("USGS Topo (National Map)" if _is_us else "OpenTopoMap")
            )

            folium.TileLayer(
                tiles="https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}",
                attr="USGS The National Map",
                name="USGS Imagery (US only)",
                overlay=False,
                control=True,
                max_zoom=16
            ).add_to(m)

            folium.TileLayer(
                tiles="https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
                attr="Map data: © OpenStreetMap contributors, SRTM | Map style: © OpenTopoMap (CC-BY-SA)",
                name="OpenTopoMap (global topo)",
                overlay=False,
                control=True,
                max_zoom=17
            ).add_to(m)

            folium.TileLayer(
                tiles="OpenStreetMap",
                name="Standard Navigation Roadmap",
                overlay=False,
                control=True
            ).add_to(m)

            folium.Marker(
                location=[lat, lon],
                popup=f"🎯 Target Zone: {active_water_body}",
                icon=folium.Icon(color='red', icon='crosshairs', prefix='fa')
            ).add_to(m)

            try:
                saved_catches = fetch_user_catches(USER_ID)
                for _, row in saved_catches.iterrows():
                    notes_display = f"<br>📝 <i>{row['substrate']}</i>" if 'substrate' in row and row['substrate'] else ""
                    folium.Marker(
                        location=[row['latitude'], row['longitude']],
                        popup=f"🎣 <b>{row['species']}</b> ({row['weight']} lbs)<br>📅 {row['timestamp']}{notes_display}",
                        icon=folium.Icon(color='blue', icon='fish', prefix='fa')
                    ).add_to(m)
            except Exception:
                saved_catches = pd.DataFrame()

            folium.LayerControl(position="topright", collapsed=True).add_to(m)
            m.add_child(folium.LatLngPopup())

            map_data = st_folium(
                m,
                use_container_width=True,
                height=450,
                # Constant key: st_folium hashes the map content itself, so a
                # float-based key only triggers spurious full remounts (tile
                # reload + view reset) when GPS coords jitter between runs.
                key="structural_grid",
                returned_objects=["last_clicked"]
            )

            last_click = map_data.get("last_clicked") if map_data else None
            
            if last_click:
                clicked_lat = last_click["lat"]
                clicked_lon = last_click["lng"]
                
                st.markdown("---")
                st.success(f"📍 **Map Spot Captured!** ({clicked_lat:.4f}, {clicked_lon:.4f})")
                
                with st.form("log_catch_form", clear_on_submit=True):
                    st.markdown("#### 📝 Log Your Catch Details")
                    
                    c_col1, c_col2 = st.columns(2)
                    with c_col1:
                        log_date = st.date_input("📅 Date Captured", value=datetime.today())
                        log_time = st.time_input("⏰ Time Captured", value=datetime.now().time())
                        log_species = st.text_input("🐟 Fish Species", value=target_fish if target_fish else "Crappie")
                    
                    with c_col2:
                        log_weight = st.number_input("⚖️ Weight (lbs)", min_value=0.0, max_value=200.0, value=1.5, step=0.1)
                        log_notes = st.text_area("📝 Tactical Notes / Lure Used", placeholder="e.g. 1/16oz jig along submerged logs, slow retrieve...")

                    submit_catch = st.form_submit_button("💾 Save Waypoint to Local Database", type="primary", use_container_width=True)
                    
                    if submit_catch:
                        formatted_dt = f"{log_date.strftime('%Y-%m-%d')} {log_time.strftime('%I:%M %p')}"
                        insert_catch(USER_ID, formatted_dt, active_water_body, log_species, log_weight, clicked_lat, clicked_lon, log_notes)
                        st.toast("🎉 Catch logged to local SQLite database! Refreshing map pins...", icon="🎣")
                        st.rerun()

            st.markdown("---")
            b_col1, b_col2 = st.columns(2)
            
            with b_col1:
                clean_lake_name = active_water_body.replace("Lake", "").strip()
                if _iboating_ok:
                    url_encoded_title = urllib.parse.quote(f"{clean_lake_name} Fishing Chart")
                    universal_chart_url = f"https://fishing-app.gpsnauticalcharts.com/i-boating-fishing-web-app/fishing-marine-charts-navigation.html?title={url_encoded_title}&background=satellite&bmi=3#13.5/{lat:.4f}/{lon:.4f}"
                    st.link_button(f"🌊 Open {clean_lake_name} Depth Chart (i-Boating)", universal_chart_url, use_container_width=True, type="primary")
                    st.caption("i-Boating covers this country, but HD depth is only charted for selected waters — this spot may show a basic chart instead.")
                else:
                    st.info(f"🌊 HD depth charts (i-Boating) aren't available for {detected_country or 'this location'} yet, so there's no depth-chart link to open here. Use the OpenTopoMap layer above for contours.")
                    st.link_button("🗺️ Open this spot in OpenTopoMap (free)", f"https://opentopomap.org/#map=14/{lat:.4f}/{lon:.4f}", use_container_width=True, type="primary")
                    st.link_button("🧭 Open this spot in OpenStreetMap (free)", f"https://www.openstreetmap.org/#map=14/{lat:.4f}/{lon:.4f}", use_container_width=True)

            with b_col2:
                try:
                    export_df = fetch_user_catches(USER_ID)
                    export_df = export_df.drop(columns=["id", "user_id"], errors="ignore")
                    if not export_df.empty:
                        csv_data = export_df.to_csv(index=False).encode('utf-8')
                        st.download_button(
                            label="📥 Download Database Copy to Phone (.CSV)",
                            data=csv_data,
                            file_name=f"my_fishing_log_{datetime.now().strftime('%Y%m%d')}.csv",
                            mime="text/csv",
                            use_container_width=True
                        )
                except Exception:
                    pass

    except Exception as err: 
        st.error(f"Telemetry stream parsing failed: {err}")
