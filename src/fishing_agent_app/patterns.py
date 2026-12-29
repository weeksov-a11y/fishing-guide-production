"""Embedded fish-pattern reference knowledge base.

Deterministic rules first, LLM explains. Only the relevant slice for the
species + real-time conditions is injected into the generation prompt, so
agents stop re-deriving basic patterns (and burning Groq free-tier tokens)
on every tap.

Sources consulted for the general patterns below (qualitative ranges, not
precise claims -- always check current state regulations/seasons):
- Washington Dept. of Fish and Wildlife fishing pages: https://wdfw.wa.gov/fishing
- U.S. Fish & Wildlife Service species profiles: https://www.fws.gov/species
- State university extension / Sea Grant angling guides (general seasonal
  depth, temperature-preference, and lure-presentation patterns).
Barometric/wind/light rules are widely used angling heuristics, presented
to the model as guidance to explain, not as guaranteed fish behavior.
"""

# temp_f: (low, preferred_low, preferred_high, high) general activity range
SPECIES = {
    "largemouth bass": dict(env="fresh", temp_f=(45, 60, 80, 90),
        seasons={"winter": "deep, slow, near channel edges", "spring": "shallow staging then beds", "summer": "shade, vegetation edges, dawn/dusk shallow", "fall": "follow baitfish, points and creek arms"},
        structure="vegetation edges, docks, submerged timber, points",
        lures=[("jig / Texas-rigged soft plastic", "slow hops and pauses on bottom"), ("spinnerbait / chatterbait", "steady retrieve along edges"), ("topwater frog/plug", "dawn/dusk, pause after twitches")]),
    "smallmouth bass": dict(env="fresh", temp_f=(40, 55, 72, 82),
        seasons={"winter": "deep rock, very slow", "spring": "rocky shallows, beds", "summer": "rock points, current seams", "fall": "rocky points, follow bait"},
        structure="rock, gravel, current seams, drop-offs",
        lures=[("tube / Ned rig", "drag and pause on rock"), ("jerkbait", "twitch-pause in clear water"), ("small swimbait", "slow roll near bottom")]),
    "rainbow trout": dict(env="fresh", temp_f=(38, 50, 65, 72),
        seasons={"winter": "slow, deeper, midday best", "spring": "shallow, active, stocking season", "summer": "cold inflows, deeper, dawn", "fall": "shallow again, aggressive"},
        structure="inflows, drop-offs, shade, current seams",
        lures=[("small spoon / spinner", "steady slow retrieve"), ("power bait / worm under bobber", "still, 2-4 ft off bottom"), ("small jig / fly", "slow strip or drift")]),
    "cutthroat trout": dict(env="fresh", temp_f=(38, 48, 62, 70),
        seasons={"winter": "slow pools", "spring": "inflows and shallows", "summer": "cold water, dawn/dusk", "fall": "aggressive pre-spawn"},
        structure="inflows, logs, undercut banks",
        lures=[("small spinner/spoon", "slow retrieve"), ("fly / small jig", "drift and strip")]),
    "kokanee": dict(env="fresh", temp_f=(40, 48, 58, 65),
        seasons={"winter": "deep schools", "spring": "upper water column", "summer": "thermocline depth, troll", "fall": "staging near inflows"},
        structure="open water over deep basins, thermocline",
        lures=[("dodger + hoochie/wedding ring", "troll 1-1.5 mph at marked depth"), ("small jig", "vertical jig over schools")]),
    "black crappie": dict(env="fresh", temp_f=(42, 55, 72, 84),
        seasons={"winter": "deep brush, slow", "spring": "shallow brush, spawning", "summer": "brush piles, docks, shade", "fall": "follow shad, creek channels"},
        structure="brush, docks, submerged timber",
        lures=[("1/16 oz jig", "slow swim or vertical over brush"), ("minnow under bobber", "still at school depth")]),
    "bluegill": dict(env="fresh", temp_f=(50, 65, 82, 92),
        seasons={"winter": "deep, slow", "spring": "shallow beds", "summer": "vegetation edges, docks", "fall": "deeper edges"},
        structure="vegetation, docks, beds",
        lures=[("worm/cricket under bobber", "still"), ("tiny jig / fly", "slow twitch")]),
    "yellow perch": dict(env="fresh", temp_f=(40, 52, 70, 80),
        seasons={"winter": "deep flats, schools", "spring": "shallow spawning", "summer": "weed edges, flats", "fall": "deep flats, aggressive schools"},
        structure="flats, weed edges, drop-offs",
        lures=[("small jig + worm piece", "hop on bottom"), ("perch rig / drop shot", "still to slow drag")]),
    "walleye": dict(env="fresh", temp_f=(40, 52, 70, 80),
        seasons={"winter": "deep, slow, low light", "spring": "river mouths, spawning runs", "summer": "deep structure, dawn/dusk/night", "fall": "points, follow bait"},
        structure="rock/gravel points, drop-offs, current",
        lures=[("jig + minnow/leech", "slow lift-drop"), ("crawler harness", "slow troll near bottom"), ("jerkbait", "low light, pause")]),
    "channel catfish": dict(env="fresh", temp_f=(50, 65, 85, 95),
        seasons={"winter": "deep holes, slow", "spring": "inflows, shallows at night", "summer": "night, channels and flats", "fall": "deep channels"},
        structure="channel edges, holes, timber",
        lures=[("cut bait / stink bait on bottom rig", "still, scent trail"), ("live bait under bobber", "dusk/night near structure")]),
    "northern pike": dict(env="fresh", temp_f=(40, 55, 70, 80),
        seasons={"winter": "slow, deep edges", "spring": "shallow bays", "summer": "weed edges, cooler water", "fall": "aggressive, baitfish areas"},
        structure="weed edges, bays, points",
        lures=[("spoon / spinnerbait", "steady with pauses"), ("large jerkbait/swimbait", "twitch-pause")]),
    "steelhead": dict(env="fresh", temp_f=(38, 45, 58, 65),
        seasons={"winter": "slow pools, low light", "spring": "tailouts, riffle edges", "summer": "cold inflows, dawn", "fall": "aggressive, moving fish"},
        structure="tailouts, seams, boulders, slots",
        lures=[("jig under bobber", "dead drift"), ("spoon/spinner", "swing across current"), ("bead / egg pattern", "dead drift near bottom")]),
    "chinook salmon": dict(env="both", temp_f=(42, 50, 62, 70),
        seasons={"winter": "deep, slow troll", "spring": "bait schools", "summer": "thermocline, dawn bite", "fall": "staging near river mouths"},
        structure="bait schools, drop-offs, river mouths",
        lures=[("flasher + hoochie/spoon", "troll at marked depth"), ("plug / herring", "slow troll or mooch")]),
    "coho salmon": dict(env="both", temp_f=(42, 50, 62, 70),
        seasons={"winter": "surface bait", "spring": "bait schools", "summer": "upper column, fast troll", "fall": "nearshore staging"},
        structure="bait schools, tide rips, points",
        lures=[("spoon / hoochie behind flasher", "faster troll"), ("casting spoon/jig", "retrieve through schools")]),
    "lingcod": dict(env="salt", temp_f=(42, 48, 58, 65),
        seasons={"winter": "rocky reefs, spawning guard", "spring": "reefs and pinnacles", "summer": "kelp/rock edges", "fall": "reefs, aggressive"},
        structure="rocky reef, pinnacles, kelp edges",
        lures=[("large jig / swimbait", "lift-drop on bottom"), ("live bait rig", "still near structure")]),
    "rockfish": dict(env="salt", temp_f=(42, 48, 60, 68),
        seasons={"winter": "deep reef", "spring": "reef edges", "summer": "kelp and reef", "fall": "reef, schools"},
        structure="reef, kelp, pinnacles",
        lures=[("shrimp fly / small jig", "vertical jig"), ("swimbait", "slow retrieve over reef")]),
    "surfperch": dict(env="salt", temp_f=(45, 52, 65, 72),
        seasons={"winter": "troughs, calm days", "spring": "shallow troughs", "summer": "troughs, incoming tide", "fall": "troughs"},
        structure="sand troughs, rip edges",
        lures=[("sand shrimp / clam neck on hi-lo rig", "still in trough"), ("small grub", "slow retrieve")]),
    "halibut": dict(env="salt", temp_f=(40, 45, 55, 62),
        seasons={"winter": "deep", "spring": "banks and flats", "summer": "banks, tide movement", "fall": "deep edges"},
        structure="sand/gravel banks, drop-offs",
        lures=[("large jig / herring rig", "bounce bottom on drift")]),
}

ALIASES = {"bass": "largemouth bass", "trout": "rainbow trout", "salmon": "chinook salmon",
           "perch": "yellow perch", "crappie": "black crappie", "catfish": "channel catfish",
           "pike": "northern pike", "panfish": "bluegill", "kokanee salmon": "kokanee"}

# Regional fallback when occurrence APIs return nothing. Broad ranges only.
REGIONAL = {
    "washington": ["rainbow trout", "cutthroat trout", "largemouth bass", "smallmouth bass", "black crappie", "yellow perch", "kokanee", "steelhead", "chinook salmon", "coho salmon", "lingcod", "rockfish", "surfperch"],
    "oregon": ["rainbow trout", "largemouth bass", "smallmouth bass", "black crappie", "yellow perch", "steelhead", "chinook salmon", "coho salmon", "lingcod", "rockfish"],
    "texas": ["largemouth bass", "black crappie", "bluegill", "channel catfish"],
    "pennsylvania": ["smallmouth bass", "largemouth bass", "rainbow trout", "yellow perch", "walleye", "channel catfish"],
}

GAME_FISH_WORDS = ("bass", "trout", "salmon", "steelhead", "crappie", "perch", "walleye", "catfish",
                   "pike", "muskie", "kokanee", "lingcod", "rockfish", "halibut", "surfperch",
                   "bluegill", "sunfish", "sturgeon", "cod", "flounder", "snook", "tarpon",
                   "snapper", "grouper", "mackerel", "tuna", "mahi", "cobia", "redfish", "drum",
                   "sheepshead", "bream", "flathead", "trevally", "kingfish", "barramundi",
                   "tilapia", "carp", "barbel", "seabass", "seaperch", "whiting", "mullet")


# Habitat leaning (lake_score, river_score), specific names first.
# Occurrence records say what lives in the AREA; this ranks those real
# candidates for the water type the user picked. -2 = wrong water type
# (excluded when alternatives exist), 3 = classic for that water.
HABITAT = [
    (("stargazer", "mountain catfish", "barbel", "mahseer"), -2, 3),
    (("kokanee",), 3, -2),
    (("tilapia", "crappie"), 3, -1),
    (("largemouth", "florida bass", "peacock bass", "bluegill", "sunfish"), 3, 0),
    (("sharptooth",), 0, 3),
    (("smallmouth", "trout", "steelhead", "sturgeon"), 1, 3),
    (("salmon",), -1, 3),
    (("catfish",), 1, 2),
    (("perch", "pike", "muskie"), 2, 1),
    (("walleye",), 2, 2),
    (("bass",), 2, 1),
    (("carp", "mullet", "gudgeon"), -1, -1),
]

def habitat_score(name, system_type):
    """Lake/river leaning for a species name; system_type 'lakes'|'rivers'."""
    n = (name or "").lower()
    for words, lake, river in HABITAT:
        if any(w in n for w in words):
            return lake if system_type == "lakes" else river
    return 1

def rank_for_system(pairs, system_type):
    """Rank (name, count) occurrence pairs for lakes vs rivers.
    Habitat fit first, record count breaks ties. Wrong-water species
    (-2) drop out only if something else remains -- honest lists,
    never padded with fish the records do not support."""
    if system_type not in ("lakes", "rivers") or not pairs:
        return list(pairs)
    scored = [(habitat_score(n, system_type), c, n) for n, c in pairs]
    kept = [t for t in scored if t[0] > -2] or scored
    kept.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [(n, c) for _, c, n in kept]

def season_for_month(month, lat=None):
    if lat is not None and lat < 0:
        month = ((month + 5) % 12) + 1  # southern hemisphere seasons flip
    return "winter" if month in (12, 1, 2) else "spring" if month in (3, 4, 5) else "summer" if month in (6, 7, 8) else "fall"


def match_species(name):
    n = (name or "").strip().lower()
    if n in SPECIES:
        return n
    if n in ALIASES:
        return ALIASES[n]
    for key in SPECIES:
        if key in n or n in key:
            return key
    return None


def pattern_slice(species_name, month, pressure_trend, wind_mph, cloud_pct, is_day, water_temp_f, lat=None):
    """Deterministic relevant slice; returns compact text for the prompt."""
    key = match_species(species_name)
    season = season_for_month(month, lat)
    lines = [f"Season: {season}."]
    if key:
        sp = SPECIES[key]
        lines.append(f"{key.title()} pattern ({season}): {sp['seasons'][season]}. Structure: {sp['structure']}.")
        lo, plo, phi, hi = sp["temp_f"]
        if water_temp_f:
            zone = "below preferred range - slow down, deeper, smaller" if water_temp_f < plo else \
                   "in preferred range - active presentations" if water_temp_f <= phi else \
                   "above preferred range - dawn/dusk, shade, deeper/cooler water"
            lines.append(f"Water ~{water_temp_f:.0f}F vs preferred {plo}-{phi}F: {zone}.")
        lines.append("Proven lures/actions: " + "; ".join(f"{a} ({b})" for a, b in sp["lures"]) + ".")
    # Condition heuristics (guidance, not guarantees)
    if "falling" in (pressure_trend or "").lower():
        lines.append("Falling barometer: often a feeding window before a front - fish shallower/more aggressive, moving baits.")
    elif "rising" in (pressure_trend or "").lower():
        lines.append("Rising barometer after a front: often slower - deeper, tighter to structure, slow finesse.")
    else:
        lines.append("Stable barometer: normal seasonal pattern, dawn/dusk peaks.")
    if wind_mph is not None:
        lines.append("Wind: " + ("light - finesse, natural colors" if wind_mph < 7 else
                     "moderate - wind-blown banks/points concentrate bait, reaction baits" if wind_mph <= 15 else
                     "strong - sheltered water, heavier rigs, safety first"))
    if cloud_pct is not None:
        lines.append("Light: " + ("bright - deeper/shade, natural/translucent colors" if cloud_pct < 25 and is_day else
                     "overcast/low light - shallower, bolder colors, topwater/reaction possible" if cloud_pct > 65 or not is_day else
                     "mixed light - transition depths"))
    return " ".join(lines)
