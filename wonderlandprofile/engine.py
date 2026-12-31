"""Pure profile rules. Missing appearance keys mean follow the avatar."""
from calendar import monthrange
from colorsys import rgb_to_hsv, hsv_to_rgb
from collections import Counter
from dataclasses import dataclass

SCENES = ("Rose Court|Dragon Ridge|Garnet Abbey|Maple Lake|Canyon Arch|Firefly Grove|Coral Coast|Clocktower|"
          "Sky Keys|Honey Library|Sunflowers|Golden Dunes|Lotus Springs|Olive Hills|Tea Garden|Emerald Wood|"
          "Jade Falls|Northern Lights|Mint Cavern|Island Cove|Sunken Temple|Winterglass|Cloud Kingdom|Star Lake|"
          "Moon Palace|Observatory|Alpine Village|Wisteria|Glowcaps|Violet Gate|Night Market|Neon City|"
          "Lotus Night|Candy Kingdom|Cherry Blossom|Twilight Castle|Ink Forest|Eclipse|Silver City|Snow Peaks").split("|")
HUES = [0,6,352,358,20,34,15,27,39,31,51,43,78,63,95,132,151,140,165,185,
        181,195,206,214,232,245,222,268,280,293,334,308,324,318,345,339]
LIGHT = [70,42,27,55,53,42,82,38,90,62,82,78,63,44,78,40,72,40,75,88,
         42,78,92,33,52,44,78,90,51,67,29,65,50,94,89,76]
LAYOUTS = ["Wonderland","Classic","Minimal","Gaming","Showcase","Collector"]
STATS = ["Messages","Voice hours","Stars","Coins","XP","Days here","Puzzle wins","Pieces",
         "Trades","Unique cards","Sets","Prismatic","Quest streak","Quest sets","Pet best",
         "Duel wins","Arena wins","Predictions","Bumps","Minigame wins","Casino wins","Badges"]


DEFAULT_STATS = ("Messages", "Voice hours", "Badges", "Coins")


def stat_label(key):
    return {"Coins": "Wondercoins", "Badges": "Badges earned"}.get(key, key)


def match(image):
    if image is None:
        return 24,"#9abaff"
    # Weight vibrant clusters so a white backdrop doesn't drown out the subject.
    sample = image.convert("RGBA").resize((36,36))
    pixels = sample.get_flattened_data() if hasattr(sample,"get_flattened_data") else sample.getdata()
    clusters = {}
    bins = Counter()
    for r,g,b,a in pixels:
        if a < 100:
            continue
        h,s,v = rgb_to_hsv(r/255,g/255,b/255)
        if s < .14 or v < .11:
            bins[(-1,round(v*3))] += a/255
        else:
            bucket = (round(h*36)%36,round(v*5))
            bins[bucket] += (1+4*s)*a/255
            clusters.setdefault(bucket,[]).append((r,g,b))
    if not bins:
        return match(None)
    (h,v),_ = bins.most_common(1)[0]
    if h < 0:
        return 36+v,["#b2a6ed","#a2b4d7","#c7e0f6","#d9f5ff"][v]
    # Use the cluster's true average hue and brightness for close shades.
    cluster=clusters[(h,v)]
    h,_,v=rgb_to_hsv(*(sum(ch)/len(cluster)/255 for ch in zip(*cluster)))
    def distance(i):
        d = abs(h*360-HUES[i])
        return min(d,360-d)**2 + ((v*100-LIGHT[i])*.27)**2
    accent = "#%02x%02x%02x" % tuple(round(n*255) for n in hsv_to_rgb(h,.55,1))
    return min(range(36),key=distance),accent


def resolve(avatar, style):
    index,color = match(avatar)
    return {"background":index,"name":"#ffffff","stats":"#ffffff","accent":color,
            "bar":color,"border":color,"labels":"#c8d4ec","titlecolor":color, **style}


@dataclass(frozen=True)
class Rule:
    metric: str
    target: int
    rarity: str


LEVEL_ROLES = {
    1: ("Mint Sprout", "🌱"),
    5: ("Bubble Blaster", "🌸"),
    10: ("Cotton Core", "💖"),
    15: ("Pixel Rider", "🎮"),
    20: ("Rainbow Racer", "🌈"),
    30: ("Dream Chaser", "🦄"),
    40: ("Star Guardian", "💫"),
    50: ("Candy Crusader", "🍭"),
    60: ("Bunny Queen/King", "🐰"),
    70: ("Arcade Legend", "👑"),
    80: ("Glitch Hunter", "👾"),
    90: ("Stardust Champion", "🌠"),
    100: ("Wonderland Icon", "💖"),
}
LEVEL_EMOJIS = {name: emoji for name, emoji in LEVEL_ROLES.values()}
LEGACY_LEVEL_BADGES = {"Noobling": 1, "Apprentice": 10, "Adventurer": 25, "Knight": 50, "Royalty": 100}
LEGACY_LEVEL_NAMES = {
    name: LEVEL_ROLES[max(level for level in LEVEL_ROLES if level <= old_level)][0]
    for name, old_level in LEGACY_LEVEL_BADGES.items()
}

RETIRED_PUZZLE_GUESS_METRIC = "First guesses"

RULES = {}
for metric, targets, names in [
    ("Pieces",[1,100,500],"First Steps|Dedicated Collector|Mosaic"),
    ("Puzzle wins",[1,5,25],"Last Piece|Puzzle Master|Grandmaster"),
    ("Trades",[1,10,50],"Exchange|Master Trader|Merchant"),
    (RETIRED_PUZZLE_GUESS_METRIC,[1,5,20],"Sleuth|Detective|Inspector"),
    ("Halfway",[1],"Getting Somewhere"),("Near misses",[1],"So Close"),
    ("Late wins",[1],"Underdog"),("Team wins",[1],"Team Player"),
    ("Unique cards",[10,100,250],"First Binder|Curator|Archivist"),
    ("Sets",[1,5,10],"Full House|Librarian|Museum Keeper"),
    ("Prismatic",[1,5,20],"Prism|Spectrum|Kaleidoscope"),
    ("Quest best",[3,7,30],"Return Ticket|Creature of Habit|Unstoppable"),
    ("Quest sets",[1,25,100],"Quest Seeker|Pathfinder|Cartographer"),
    ("Pet best",[3,14,30],"Helping Paw|Loyal Companion|Guardian"),
    ("Duel wins",[1,10,100],"Challenger|Duelist|Arena Champion"),
    ("Arena wins",[1,3,10],"Last One Standing|Victor|Immortal"),
    ("Arena awards",[1,5,20],"Crowd Pleaser|Showstopper|Capitol Icon"),
    ("Predictions",[5,50,200],"Reader|Crowd Reader|Oracle"),
    ("Bumps",[5,50,100],"Messenger|Herald|Town Crier"),
    ("Minigame wins",[1,50,200],"Quick Draw|Reflex|Lightning"),
    ("Stars",[1,25,100],"First Light|Stardust|Starstruck"),
    ("Messages",[100,1000,10000],"Hello World|Storyteller|Familiar Face"),
    ("Voice hours",[5,100,500],"Listener|The Regular|Echo"),
    ("Level", list(LEVEL_ROLES), "|".join(name for name, _ in LEVEL_ROLES.values())),
    ("Prestige",[1,3,5],"Ascended|Reborn|Phoenix"),
    ("Days here",[30,365,1095],"Resident|Wonderland Veteran|Elder"),
    ("Badges",[10,25,50],"Explorer|Collector|Keeper of Keys"),
]:
    for tier,(target,name) in enumerate(zip(targets,names.split("|"),strict=True)):
        if metric == "Level":
            tier = sum(target >= cutoff for cutoff in (20, 50, 100))
        RULES[name]=Rule(metric,target,["Common","Rare","Epic","Legendary"][tier])


def level_badge_key(level):
    """Keep the keys already stored for existing badges and use levels for new ones."""
    return LEVEL_ROLES.get(level, (f"level:{level}", ""))[0]


def achievement_rules(data=None, archived=()):
    configured = (data or {}).get("_roles", {})
    rules = {
        key: rule for key, rule in RULES.items()
        if key in archived or (
            rule.metric != RETIRED_PUZZLE_GUESS_METRIC
            and (rule.metric != "Level" or not configured or rule.target in configured)
        )
    }
    levels = set(configured)
    levels.update(int(key[6:]) for key in archived if key.startswith("level:") and key[6:].isdigit())
    for level in sorted(levels - LEVEL_ROLES.keys()):
        if level > 0:
            rules[level_badge_key(level)] = Rule("Level", level, "Rare")
    return rules


def badge_identity(key, data=None):
    rule = achievement_rules(data, (key,)).get(key)
    if not rule or rule.metric != "Level":
        return key, ""
    return (data or {}).get("_roles", {}).get(
        rule.target, LEVEL_ROLES.get(rule.target, (f"Level {rule.target}", ""))
    )


def saved_badge_slots(style, data):
    """Return the three raw pins, retaining intentionally empty positions."""
    if "pins" not in style:
        return showcase_pins(style, data)
    owned = data["_owned"]
    pins = [key if key in owned else None for key in style["pins"][:3]]
    return (pins + [None] * 3)[:3]


def showcase_pins(style, data):
    owned = data["_owned"]
    custom = "pins" in style
    slots = saved_badge_slots(style, data) if custom else list(owned)
    if custom and not style.get("highest_pins"):
        return slots
    rules = achievement_rules(data, owned)
    strongest = {}
    for key in owned:
        rule = rules[key]
        if rule.metric not in strongest or rule.target > rules[strongest[rule.metric]].target:
            strongest[rule.metric] = key
    picked = set()
    visible = []
    for key in slots:
        promoted = strongest[rules[key].metric] if key is not None else None
        if promoted is None or promoted in picked:
            if custom:
                visible.append(None)
            continue
        visible.append(promoted)
        picked.add(promoted)
    return (visible + [None] * 3)[:3]


def replace_showcase_badge(style, data, index, badge):
    if not 0 <= index < 3:
        raise ValueError("Choose a badge position.")
    if badge is not None and badge not in data["_owned"]:
        raise ValueError("Choose a badge you have earned.")
    pins = saved_badge_slots(style, data)
    if badge is not None and badge in pins:
        pins[pins.index(badge)] = pins[index]
    pins[index] = badge
    return pins


def earned(data, previous=()):
    archived = set(previous) | set(data.get("_badges", ()))
    observed_level = max([data.get("Level", 0), *(
        LEGACY_LEVEL_BADGES.get(name, 0) for name in archived
    )])
    rules = achievement_rules(data, archived)
    result = archived & rules.keys()
    # Evaluate the cumulative badge count after all activity milestones.
    for name, rule in sorted(rules.items(), key=lambda item: item[1].metric == "Badges"):
        value = data.get(rule.metric, 0)
        if rule.metric == "Badges":
            value = len(result)
        elif rule.metric == "Level":
            value = observed_level
        if value>=rule.target:
            result.add(name)
    return sorted(result)


def visible(data,privacy):
    """Filter both highlights and detail pages before sending to anyone else."""
    display=data.copy()
    groups=data.get("_groups",{}).copy()
    for section in privacy:
        if section == "Birthday":
            display.pop("Birthday", None)
        for key in groups.pop(section,{}):
            display.pop(key,None)
    display["_groups"]=groups
    return display


def shared_style(style):
    # No attachment, profile text, pins, privacy choices or earned items transfer.
    allowed={"layout","top","bottom","shape","size","x","y","zoom","mirror","right",
             "font","titlefont","statsfont","scale","outline","brightness","shade",
             "contrast","saturation","blur","name","stats","bar","accent","titlecolor","labels","border"}
    clean={k:v for k,v in style.items() if k in allowed}
    if style.get("background") not in ("upload","banner",None):
        clean["background"]=style["background"]
    return clean


def order(data,owned):
    rules = achievement_rules(data, owned)
    def key(name):
        rule=rules[name]
        return (name in owned,-data.get(rule.metric,-1)/rule.target,name)
    return sorted(rules,key=key)

FRAMES={"Crown":"Wonderland Icon","Thorns":"Full House","Crystal":"Puzzle Master","Laurel":"Duelist",
        "Starlight":"Starstruck","Aurora":"Prism","Ember":"Ascended","Moon":"Guardian",
        "Clockwork":"Creature of Habit","Lantern":"Wonderland Veteran"}


REQUIREMENTS = {
    "Pieces": "Collect {n} puzzle {unit}.",
    "Puzzle wins": "Win {n} {unit}.",
    "Trades": "Complete {n} puzzle {unit}.",
    "Halfway": "Collect at least half the pieces in a puzzle.",
    "Near misses": "Finish a puzzle round just one piece short.",
    "Late wins": "Win a puzzle after joining late.",
    "Team wins": "Contribute a piece to a winning team puzzle.",
    "Unique cards": "Collect {n} unique {unit}.",
    "Sets": "Complete {n} card {unit}.",
    "Prismatic": "Own {n} prismatic {unit}.",
    "Quest best": "Reach a {n}-day daily quest streak.",
    "Quest sets": "Complete {n} full daily quest {unit}.",
    "Pet best": "Reach a {n}-day WonderPet care streak.",
    "Duel wins": "Win {n} {unit}.",
    "Arena wins": "Win {n} Hunger Games {unit}.",
    "Arena awards": "Earn {n} Hunger Games {unit} at a Crowning, as a tribute, sponsor or fan.",
    "Predictions": "Predict {n} Verdict {unit} correctly.",
    "Bumps": "Bump the server {n} {unit}.",
    "Minigame wins": "Win {n} chat {unit}.",
    "Stars": "Receive {n} {unit} from other members.",
    "Messages": "Send {n} {unit} in the server.",
    "Voice hours": "Spend {n} {unit} in server voice channels.",
    "Level": "Reach level {n}.",
    "Prestige": "Reach prestige {n}.",
    "Days here": "Be a server member for {n} {unit}.",
    "Badges": "Earn {n} achievement {unit}.",
}

UNITS = {
    "Pieces": "piece", "Puzzle wins": "puzzle", "Trades": "trade",
    "Unique cards": "card", "Sets": "set", "Prismatic": "card", "Quest sets": "set",
    "Duel wins": "duel", "Arena wins": "edition", "Arena awards": "award", "Predictions": "result", "Bumps": "time",
    "Minigame wins": "minigame", "Stars": "star", "Messages": "message", "Voice hours": "hour",
    "Days here": "day", "Badges": "badge",
}


def badge_requirement(name, data=None):
    if name == LIVE_TITLE:
        return "Complete profile and one personalization point."
    rule = achievement_rules(data, (name,))[name]
    if rule.metric == RETIRED_PUZZLE_GUESS_METRIC:
        return "Retired puzzle guessing achievement."
    unit = UNITS.get(rule.metric, "")
    if unit and rule.target != 1:
        unit += "s"
    return REQUIREMENTS[rule.metric].format(n=f"{rule.target:,}", unit=unit)


def next_badges(data, owned):
    """Suggest reachable milestones with progress, closest first."""
    suggestions = []
    seen_metrics = set()
    rules = achievement_rules(data, owned)
    for name in order(data, owned):
        rule = rules[name]
        if name in owned or rule.metric in seen_metrics:
            continue
        if 0 < data.get(rule.metric, 0) < rule.target:
            suggestions.append(name)
            seen_metrics.add(rule.metric)
    return suggestions


def tenure_label(joined, today):
    if joined is None:
        return "Join date unknown"
    months = (today.year - joined.year) * 12 + today.month - joined.month
    anniversary_day = min(joined.day, monthrange(today.year, today.month)[1])
    if today.day < anniversary_day:
        months -= 1
    if months < 1:
        return "New member"
    if months < 12:
        return "1 month" if months == 1 else f"{months} months"
    years = months // 12
    return "1 year" if years == 1 else f"{years} years"


def role_badge_style(style, owned):
    updated = style.copy()
    if "pins" in updated:
        seen = set()
        pins = []
        for old in updated["pins"]:
            key = LEGACY_LEVEL_NAMES.get(old, old)
            pins.append(None if key in seen else key)
            if key is not None:
                seen.add(key)
        updated["pins"] = pins
    title = updated.get("title")
    replacement = LEGACY_LEVEL_NAMES.get(title)
    if replacement in owned:
        updated["title"] = replacement
    return updated


TITLE_ICONS = {
    "Pieces": "🧩", "Puzzle wins": "🧩", "Trades": "🧩", RETIRED_PUZZLE_GUESS_METRIC: "🔎",
    "Unique cards": "🃏", "Sets": "🃏", "Prismatic": "💎", "Duel wins": "⚔️",
    "Quest sets": "📜", "Quest best": "📜", "Pet best": "🐾", "Stars": "⭐",
    "Arena wins": "🏆", "Arena awards": "🏅", "Predictions": "🔮", "Minigame wins": "🎮", "Bumps": "📣",
    "Messages": "💬", "Voice hours": "🎙️", "Prestige": "👑", "Days here": "⌛", "Badges": "🏅",
}


def title_style(style, owned):
    """Move legacy equipped achievement titles from the old subtitle field."""
    updated = role_badge_style(style, owned)
    if "earned_title" not in updated and updated.get("title") in owned:
        updated["earned_title"] = updated.pop("title")
    return updated


def equipped_title(style, data):
    owned = data.get("_owned", ())
    key = title_style(style, owned).get("earned_title")
    if key == LIVE_TITLE:
        return (key, key, "🌸") if perk_points(data) else None
    if key not in owned:
        return None
    rules = achievement_rules(data, owned)
    rule = rules.get(key)
    if rule is None:
        return None
    name, emoji = badge_identity(key, data)
    return key, name, emoji or TITLE_ICONS.get(rule.metric, "🏅")


def spoken_title(style, data):
    title = equipped_title(style, data) if style.get("title_in_replies", True) else None
    if title:
        _, name, emoji = title
        return f"{emoji} {name}"
    return None


CARD_FINISHES = {1: "Holo", 2: "Prismatic"}


def card_quality_label(quality):
    rarity, finish = quality
    return " · ".join(part for part in (rarity.title(), CARD_FINISHES.get(finish, "")) if part)


def banner_role(level, configured=None):
    roles = configured or LEVEL_ROLES
    if level in roles:
        return level, roles[level]
    return next(((target, role) for target, role in sorted(roles.items())
                 if target > level), None)


def banner_path(level, configured=None):
    """Show adjacent milestones on the ladder without asserting the member's prior XP."""
    roles = configured or LEVEL_ROLES
    destination = banner_role(level, configured)
    if destination is None:
        return None
    target, (next_name, _) = destination
    earlier = [milestone for milestone in roles if milestone < target]
    if not earlier:
        return None
    previous = max(earlier)
    name, _ = roles[previous]
    return f"{name} (Lv {previous}) → {next_name} (Lv {target})"


def banner_lines(level, rank, configured=None):
    rank_line = f"Server Rank #{rank:,}" if rank is not None else None
    role = banner_role(level, configured)
    if not role:
        return rank_line, None
    target, (name, _) = role
    if target == level:
        return rank_line, f"Badge unlocked · {name}"
    return rank_line, f"Next badge · {name} at Level {target}"


LIVE_TITLE = "Wonderland Muse"
LIVE_FRAME = "Bloom"


def completion(rules, roles, style, owned):
    """Return required checks and independent personalization points, or suppress setup."""
    held = set(roles)
    if not all(rules.get(k) for k in ("age", "region", "restricted")) or held.intersection(rules["restricted"]):
        return None
    age = len(held.intersection(rules["age"])) == 1
    region = bool(held.intersection(rules["region"]))
    points = len(held.intersection(rules.get("optional", [])))
    points += style.get("background") not in (None, "auto")
    points += bool(style.get("title")) or style.get("earned_title") in owned
    points += any(style.get(k) for k in ("mirror", "right", "font", "accent", "bio", "shape", "layout"))
    return age, region, points


def perk_points(data):
    status = data.get("_completion")
    return status[2] if status and all(status[:2]) else 0


def available_titles(data):
    return ([LIVE_TITLE] if perk_points(data) else []) + list(data["_owned"])


def frame_allowed(frame, data):
    if frame == LIVE_FRAME:
        return perk_points(data) >= 3
    return FRAMES.get(frame) in data["_owned"]
