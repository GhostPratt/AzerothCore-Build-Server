"""
The character showcase: read-only views over every realm's characters and
world databases, plus the two DBC lookups the pages need.

Nothing here writes to a game database. Each realm is read with its own
characters/world pool credentials from secrets.json, exactly as the
worldserver would, and results are cached for a short while because the
list page would otherwise cost one mysql process per visitor per second.

Stats come from `character_stats`, which the core writes for online
characters every PlayerSave.Interval and on logout (PlayerSave.Stats.*), so
"agility" here is the value after gear, buffs and talents at the last save.
"""

from __future__ import annotations

import re
import struct
import threading
import time
from pathlib import Path

import common
import realms
from portal import db

NAME_RE = re.compile(r"^[A-Za-zÀ-ɏ]{2,12}$")      # character names, accented letters allowed
PAGE_SIZE = 50
LIST_TTL, CHAR_TTL, BOT_TTL = 60, 30, 600

RACES = {1: "Human", 2: "Orc", 3: "Dwarf", 4: "Night Elf", 5: "Undead", 6: "Tauren", 7: "Gnome",
         8: "Troll", 10: "Blood Elf", 11: "Draenei"}
CLASSES = {1: "Warrior", 2: "Paladin", 3: "Hunter", 4: "Rogue", 5: "Priest", 6: "Death Knight",
           7: "Shaman", 8: "Mage", 9: "Warlock", 11: "Druid"}
HORDE = {2, 5, 6, 8, 10}
QUALITY = {0: "Poor", 1: "Common", 2: "Uncommon", 3: "Rare", 4: "Epic", 5: "Legendary",
           6: "Artifact", 7: "Heirloom"}

# EQUIPMENT_SLOT_* order, which is also the order of equipmentCache
SLOTS = ["Head", "Neck", "Shoulders", "Shirt", "Chest", "Waist", "Legs", "Feet", "Wrists",
         "Hands", "Finger", "Finger", "Trinket", "Trinket", "Back", "Main hand", "Off hand",
         "Ranged", "Tabard"]

# character_stats columns the list may sort by, with their labels
STAT_COLUMNS = [
    ("maxhealth", "Health"), ("strength", "Strength"), ("agility", "Agility"),
    ("stamina", "Stamina"), ("intellect", "Intellect"), ("spirit", "Spirit"), ("armor", "Armor"),
    ("attackPower", "Attack power"), ("rangedAttackPower", "Ranged AP"), ("spellPower", "Spell power"),
    ("critPct", "Crit %"), ("rangedCritPct", "Ranged crit %"), ("spellCritPct", "Spell crit %"),
    ("dodgePct", "Dodge %"), ("parryPct", "Parry %"), ("blockPct", "Block %"),
    ("resilience", "Resilience"),
]
STAT_SET = {c for c, _ in STAT_COLUMNS}
# the PvP view's columns: `characters` counters, the best arena team rating,
# and per-character totals over pvpstats_players (NULL until a first match)
PVP_COLUMNS = [
    ("kills", "Kills"), ("today_kills", "Kills today"), ("honor", "Honor"),
    ("arena_points", "Arena points"), ("arena_rating", "Arena rating"),
    ("bg_played", "BGs"), ("bg_wins", "BG wins"), ("bg_win_pct", "BG win %"),
    ("bg_kb", "Killing blows"), ("bg_deaths", "Deaths"), ("bg_hk", "BG kills"),
    ("bg_damage", "Damage"), ("bg_healing", "Healing"),
]
PVP_SQL = {"kills": "c.totalKills", "today_kills": "c.todayKills", "honor": "c.totalHonorPoints",
           "arena_points": "c.arenaPoints", "arena_rating": "a.rating", "bg_played": "b.played",
           "bg_wins": "b.wins", "bg_win_pct": "b.win_pct", "bg_kb": "b.kb", "bg_deaths": "b.deaths",
           "bg_hk": "b.hk", "bg_damage": "b.damage", "bg_healing": "b.healing"}
PVP_SET = {c for c, _ in PVP_COLUMNS}
PVP_JOINED = {c for c, sql in PVP_SQL.items() if not sql.startswith("c.")}   # need the pvp joins
VIEWS = ("stats", "pvp")
SORTABLE = {"name": "c.name", "level": "c.level", "race": "c.race", "class": "c.class",
            "guild": "g.name", "online": "c.online",
            **{c: f"s.{c}" for c in STAT_SET}, **PVP_SQL}

# BattlegroundTypeId -> name (SharedDefines.h); pvpstats_battlegrounds.type holds the
# real battleground even when the player queued for a random one
BG_TYPES = {1: "Alterac Valley", 2: "Warsong Gulch", 3: "Arathi Basin", 7: "Eye of the Storm",
            9: "Strand of the Ancients", 30: "Isle of Conquest", 32: "Random Battleground"}
ARENA_TYPES = {2: "2v2", 3: "3v3", 5: "5v5"}
RECENT_MATCHES = 20


def bracket_label(bracket_id) -> str:
    """pvpstats_battlegrounds.bracket_id is the bracket's top level / 10
    (Battleground::GetUniqueBracketId): 1 = 10-19 ... 7 = 70-79, 8 = 80."""
    b = int(bracket_id or 0)
    if b >= 8:
        return "80"
    if b < 1:
        return "?"
    return f"{b * 10}-{b * 10 + 9}"


def pvp_summary(matches: list[dict]) -> dict:
    """Totals over a character's pvpstats_players rows (already decorated)."""
    out = {"played": len(matches), "wins": 0, "killing_blows": 0, "deaths": 0,
           "honorable_kills": 0, "damage": 0, "healing": 0}
    for m in matches:
        out["wins"] += 1 if m["win"] else 0
        for k in ("killing_blows", "deaths", "honorable_kills", "damage", "healing"):
            out[k] += int(m.get(k) or 0)
    out["losses"] = out["played"] - out["wins"]
    out["win_pct"] = round(100 * out["wins"] / out["played"]) if out["played"] else 0
    return out


class ArmoryError(Exception):
    pass


# --------------------------------------------------------------------------
# realms and credentials
# --------------------------------------------------------------------------


def realm_list() -> list[dict]:
    """Every enabled realm with the credentials to read it."""
    cfg = common.load_config()
    raw = common.load_raw_config()
    sec = common.load_secrets()
    auth = realms.auth_settings(raw)
    out = []
    for index, inst in enumerate(cfg["instances"].values()):
        r = realms.realm_settings(inst, index, raw.get("realm_address") or "127.0.0.1")
        if not r.get("enabled", True):
            continue
        creds = realms.resolve_creds(auth, sec, inst)
        cu, cp = creds["characters"]
        wu, wp = creds["world"]
        if not (cu and cp and wu and wp):
            continue
        out.append({
            "key": inst["id"], "name": r["name"], "id": int(r["id"]),
            "characters_db": r["characters_db"], "world_db": r["world_db"],
            "chars": {"host": auth["host"], "port": auth["port"], "user": cu, "password": cp},
            "world": {"host": auth["host"], "port": auth["port"], "user": wu, "password": wp},
            "install": inst["install"],
        })
    return out


def realm(key: str) -> dict | None:
    return next((r for r in realm_list() if r["key"] == key), None)


def _q(creds: dict, database: str, sql: str) -> list[dict]:
    return db.query_with(sql, creds, database)


# --------------------------------------------------------------------------
# cache
# --------------------------------------------------------------------------

_cache: dict = {}
_lock = threading.Lock()


def cached(key, ttl: float, build):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    value = build()
    with _lock:
        _cache[key] = (now + ttl, value)
        if len(_cache) > 2000:
            for k in [k for k, v in _cache.items() if v[0] <= now]:
                _cache.pop(k, None)
    return value


def invalidate(*prefix) -> None:
    """Drop every cached entry whose tuple key starts with `prefix`."""
    with _lock:
        for k in [k for k in _cache if isinstance(k, tuple) and k[:len(prefix)] == prefix]:
            _cache.pop(k, None)


# --------------------------------------------------------------------------
# DBC: item display -> icon name  (ItemDisplayInfo.dbc, 3.3.5: 25 fields,
# field 5 is the inventory icon)
# --------------------------------------------------------------------------

_icons: dict | None = None


def icon_names() -> dict:
    global _icons
    if _icons is not None:
        return _icons
    out: dict = {}
    for r in realm_list():
        path = Path(r["install"]) / "data" / "dbc" / "ItemDisplayInfo.dbc"
        if not path.is_file():
            continue
        data = path.read_bytes()
        magic, recs, fields, size, _ = struct.unpack_from("<4sIIII", data, 0)
        if magic != b"WDBC" or fields < 6:
            continue
        strings = 20 + recs * size
        for i in range(recs):
            display_id, off = struct.unpack_from("<I", data, 20 + i * size)[0], \
                struct.unpack_from("<I", data, 20 + i * size + 20)[0]
            end = data.find(b"\0", strings + off)
            name = data[strings + off:end].decode(errors="replace")
            if name:
                out[display_id] = name.lower()
        break
    _icons = out
    return out


ICON_DIR = Path(__file__).resolve().parent / "static" / "icons"

_names: dict = {}


def dbc_names(name: str, field: int) -> dict:
    """id -> string from one field of a DBC in the server's data directory."""
    if name in _names:
        return _names[name]
    out: dict = {}
    for r in realm_list():
        path = Path(r["install"]) / "data" / "dbc" / f"{name}.dbc"
        if not path.is_file():
            continue
        data = path.read_bytes()
        magic, recs, fields, size, sblock = struct.unpack_from("<4sIIII", data, 0)
        if magic != b"WDBC" or field >= fields:
            continue
        strings = 20 + recs * size
        for i in range(recs):
            rid = struct.unpack_from("<I", data, 20 + i * size)[0]
            off = struct.unpack_from("<I", data, 20 + i * size + field * 4)[0]
            if 0 < off < sblock:
                end = data.find(b"\0", strings + off)
                text = data[strings + off:end].decode(errors="replace")
                if text:
                    out[rid] = text
        break
    _names[name] = out
    return out



_rows: dict = {}


def dbc_rows(name: str) -> dict:
    """id -> row of ints for a DBC in the server's data directory."""
    if name in _rows:
        return _rows[name]
    out: dict = {}
    for r in realm_list():
        path = Path(r["install"]) / "data" / "dbc" / f"{name}.dbc"
        if not path.is_file():
            continue
        data = path.read_bytes()
        magic, recs, fields, size, _ = struct.unpack_from("<4sIIII", data, 0)
        if magic != b"WDBC":
            continue
        for i in range(recs):
            row = struct.unpack_from("<%di" % fields, data, 20 + i * size)
            out[row[0]] = row
        break
    _rows[name] = out
    return out


# ItemEnchantmentMgr::GenerateEnchSuffixFactor: which RandPropPoints column a slot uses
SUFFIX_GROUP = {1: 0, 4: 0, 5: 0, 7: 0, 17: 0, 20: 0,        # head, shirt, chest, legs, 2h, robe
                3: 1, 6: 1, 8: 1, 10: 1, 12: 1,               # shoulders, waist, feet, hands, trinket
                2: 2, 9: 2, 11: 2, 14: 2, 16: 2, 23: 2,       # neck, wrists, finger, shield, back, held
                13: 3, 21: 3, 22: 3,                          # one-hand, main hand, off hand
                15: 4, 25: 4, 26: 4}                          # ranged, thrown, wand
QUALITY_COLUMN = {2: 11, 3: 6, 4: 1}                          # uncommon, rare, epic


def suffix_values(random_property_id: int, item_level: int, quality: int, inventory_type: int) -> dict:
    """enchant id -> the '$i' amount for a random-suffix item, as the core
    computes it: ItemRandomSuffix.allocationPct * RandPropPoints / 10000."""
    rp = int(random_property_id or 0)
    if rp >= 0:
        return {}
    suffix = dbc_rows("ItemRandomSuffix").get(-rp)
    points = dbc_rows("RandPropPoints").get(int(item_level or 0))
    group = SUFFIX_GROUP.get(int(inventory_type or 0))
    column = QUALITY_COLUMN.get(int(quality or 0))
    if not suffix or not points or group is None or column is None:
        return {}
    factor = points[column + group]
    out = {}
    for k in range(5):
        enchant, pct = suffix[19 + k], suffix[24 + k]
        if enchant:
            out[enchant] = pct * factor // 10000
    return out


def enchant_name(enchant_id: int) -> str:
    """SpellItemEnchantment: the text the client shows, e.g. '+15 Agility'."""
    return dbc_names("SpellItemEnchantment", 14).get(int(enchant_id), "")


def random_suffix(random_property_id: int) -> str:
    """'of the Monkey' and friends: ItemRandomSuffix for negative ids,
    ItemRandomProperties for positive ones, as the client resolves them."""
    rp = int(random_property_id or 0)
    if rp < 0:
        return dbc_names("ItemRandomSuffix", 1).get(-rp, "")
    if rp > 0:
        return dbc_names("ItemRandomProperties", 7).get(rp, "")
    return ""


def parse_enchantments(text: str) -> list[int]:
    """item_instance.enchantments: 12 slots of 'id duration charges'; the
    enchant ids in use, permanent first, each once."""
    parts = (text or "").split()
    ids = []
    for slot in range(12):
        try:
            eid = int(parts[slot * 3]) if slot * 3 < len(parts) else 0
        except ValueError:
            eid = 0
        if eid and eid not in ids:
            ids.append(eid)
    return ids



def icon_url(display_id: int | None) -> str:
    """From the configured client (served by /icons/), or an imported PNG,
    or Wowhead's icon CDN as the last resort."""
    name = icon_names().get(int(display_id or 0), "")
    if not name:
        name = "inv_misc_questionmark"
    if (ICON_DIR / f"{name}.png").is_file():
        return f"/static/icons/{name}.png"
    if common.portal_settings(common.load_raw_config()).get("client_root"):
        return f"/icons/{name}.png"
    return f"https://wow.zamimg.com/images/wow/icons/medium/{name}.jpg"


# --------------------------------------------------------------------------
# bots and opt-outs
# --------------------------------------------------------------------------


def optouts(realm_key: str) -> set:
    def build():
        rows = db.query(f"SELECT guid FROM armory_optout WHERE realm = {db.sql_str(realm_key)}")
        return {int(r["guid"]) for r in rows}
    return cached(("optout", realm_key), 15, build)


# --------------------------------------------------------------------------
# the list
# --------------------------------------------------------------------------


BRACKETS = ["10-19", "20-29", "30-39", "40-49", "50-59", "60-69", "70-80"]


def bracket_bounds(bracket: str) -> tuple[int, int] | None:
    if bracket not in BRACKETS:
        return None
    lo, hi = bracket.split("-")
    return int(lo), int(hi)


def guilds(r: dict) -> list[dict]:
    """Every guild on the realm with its member count, for the filter."""
    def build():
        rows = _q(r["chars"], r["characters_db"],
                  "SELECT g.guildid, g.name, COUNT(gm.guid) AS members FROM guild g "
                  "LEFT JOIN guild_member gm ON gm.guildid = g.guildid "
                  "GROUP BY g.guildid, g.name ORDER BY g.name")
        return [{"id": int(x["guildid"]), "name": x["name"], "members": int(x["members"] or 0)}
                for x in rows]
    return cached(("guilds", r["key"]), LIST_TTL * 5, build)


def list_characters(r: dict, sort: str = "level", desc: bool = True, search: str = "",
                    page: int = 1, guild_id: int | None = None, bracket: str = "",
                    view: str = "stats") -> dict:
    bounds = bracket_bounds(bracket)
    bracket = bracket if bounds else ""
    guild_id = int(guild_id) if guild_id else None
    view = view if view in VIEWS else "stats"
    sort = sort if sort in SORTABLE else "level"
    if view != "pvp" and sort in PVP_JOINED:
        sort = "level"                      # those columns are only fetched in the PvP view
    if view == "pvp" and sort in STAT_SET:
        sort = "level"
    search = search.strip()[:12]
    if search and not re.fullmatch(r"[A-Za-zÀ-ɏ]+", search):
        search = ""
    page = max(1, int(page))

    def build():
        hidden = optouts(r["key"])
        where = ["c.deleteInfos_Account IS NULL"]
        if search:
            where.append(f"c.name LIKE {db.sql_str(search + '%')}")
        if guild_id:
            where.append(f"gm.guildid = {guild_id}")
        if bounds:
            where.append(f"c.level BETWEEN {bounds[0]} AND {bounds[1]}")
        if hidden:
            where.append("c.guid NOT IN (" + ",".join(str(g) for g in sorted(hidden)) + ")")
        order = SORTABLE[sort] + (" DESC" if desc else " ASC")
        if sort in STAT_SET or sort in PVP_JOINED or sort == "guild":
            # unknown values last whichever way you sort
            order = f"({SORTABLE[sort]} IS NULL), " + order
        if view == "pvp":
            cols = ", ".join(f"{sql} AS {col}" for col, sql in PVP_SQL.items())
            joins = (
                "LEFT JOIN (SELECT character_guid, COUNT(*) AS played, SUM(winner) AS wins, "
                "ROUND(100 * SUM(winner) / COUNT(*)) AS win_pct, SUM(score_killing_blows) AS kb, "
                "SUM(score_deaths) AS deaths, SUM(score_honorable_kills) AS hk, "
                "SUM(score_damage_done) AS damage, SUM(score_healing_done) AS healing "
                "FROM pvpstats_players GROUP BY character_guid) b ON b.character_guid = c.guid "
                "LEFT JOIN (SELECT m.guid, MAX(t.rating) AS rating FROM arena_team_member m "
                "JOIN arena_team t ON t.arenaTeamId = m.arenaTeamId GROUP BY m.guid) a ON a.guid = c.guid ")
        else:
            cols = "c.totalKills AS kills, " + ", ".join(f"s.{c}" for c in STAT_SET)
            joins = "LEFT JOIN character_stats s ON s.guid = c.guid "
        sql = (f"SELECT COUNT(*) AS n FROM characters c "
               f"LEFT JOIN guild_member gm ON gm.guid = c.guid WHERE {' AND '.join(where)};\n"
               f"SELECT c.guid, c.name, c.race, c.class, c.gender, c.level, c.online, c.account, "
               f"g.name AS guild, gm.guildid AS guild_id, {cols} FROM characters c "
               f"{joins}"
               f"LEFT JOIN guild_member gm ON gm.guid = c.guid "
               f"LEFT JOIN guild g ON g.guildid = gm.guildid "
               f"WHERE {' AND '.join(where)} ORDER BY {order}, c.name ASC "
               f"LIMIT {PAGE_SIZE} OFFSET {(page - 1) * PAGE_SIZE};")
        out = db.run(sql, r["chars"], r["characters_db"])
        # two result sets: a count line pair, then the rows
        first, _, rest = out.partition("\n")
        count_line, _, rest = rest.partition("\n")
        total = int(count_line.strip() or 0) if first.strip() == "n" else 0
        rows = db.parse_batch(rest)
        for row in rows:
            decorate(row)
        return {"rows": rows, "total": total, "page": page,
                "pages": max(1, -(-total // PAGE_SIZE)), "sort": sort, "desc": desc,
                "search": search, "guild_id": guild_id, "bracket": bracket, "view": view}
    return cached(("list", r["key"], sort, desc, search, page, guild_id, bracket, view), LIST_TTL, build)


def decorate(row: dict) -> None:
    row["guid"] = int(row["guid"])
    row["race_name"] = RACES.get(int(row["race"] or 0), "?")
    row["class_name"] = CLASSES.get(int(row["class"] or 0), "?")
    row["faction"] = "Horde" if int(row["race"] or 0) in HORDE else "Alliance"
    row["online"] = row.get("online") in ("1", 1)
    row.pop("account", None)          # never shown: nothing identifying leaves this module


# --------------------------------------------------------------------------
# one character
# --------------------------------------------------------------------------


def parse_equipment(cache_text: str) -> list[tuple[int, int]]:
    """equipmentCache: 'entry enchant' pairs in EQUIPMENT_SLOT order."""
    parts = (cache_text or "").split()
    out = []
    for i in range(len(SLOTS)):
        try:
            entry = int(parts[2 * i]) if 2 * i < len(parts) else 0
            enchant = int(parts[2 * i + 1]) if 2 * i + 1 < len(parts) else 0
        except ValueError:
            entry, enchant = 0, 0
        out.append((entry, enchant))
    return out


def viewer_slot(slot_index: int, inventory_type: int) -> int | None:
    """The slot number Wowhead's viewer wants for an equipped item, or None
    when the slot is not drawn (neck, rings, trinkets, relics)."""
    armour = {0: 1, 2: 3, 3: 4, 5: 6, 6: 7, 7: 8, 8: 9, 9: 10, 14: 16, 18: 19}
    if slot_index in armour:
        return armour[slot_index]
    if slot_index == 4:                       # chest or robe
        return 20 if inventory_type == 20 else 5
    if slot_index == 15:                      # main hand
        return 17 if inventory_type == 17 else 21
    if slot_index == 16:                      # off hand: weapon, shield or held item
        return {14: 14, 23: 23}.get(inventory_type, 22)
    if slot_index == 17:                      # ranged: bow/gun/crossbow, wand, thrown
        return {15: 15, 26: 26, 25: 25}.get(inventory_type)
    return None


def character(r: dict, name: str) -> dict | None:
    name = (name or "").strip()
    if not NAME_RE.fullmatch(name):
        return None

    def build():
        rows = _q(r["chars"], r["characters_db"],
                  f"SELECT c.guid, c.name, c.race, c.class, c.gender, c.level, c.online, c.account, "
                  f"c.skin, c.face, c.hairStyle, c.hairColor, c.facialStyle, c.equipmentCache, "
                  f"c.totaltime, c.logout_time, c.totalKills, c.todayKills, c.yesterdayKills, "
                  f"c.totalHonorPoints, c.arenaPoints, g.name AS guild, "
                  + ", ".join(f"s.{c}" for c in STAT_SET) + " FROM characters c "
                  f"LEFT JOIN character_stats s ON s.guid = c.guid "
                  f"LEFT JOIN guild_member gm ON gm.guid = c.guid "
                  f"LEFT JOIN guild g ON g.guildid = gm.guildid "
                  f"WHERE c.name = {db.sql_str(name)} AND c.deleteInfos_Account IS NULL LIMIT 1")
        if not rows:
            return None
        row = rows[0]
        if int(row["guid"]) in optouts(r["key"]):
            return None
        decorate(row)
        pairs = parse_equipment(row.pop("equipmentCache", ""))
        # the item instances themselves: every enchant slot and the random suffix
        instances = {}
        for inv in _q(r["chars"], r["characters_db"],
                      f"SELECT ci.slot, ii.enchantments, ii.randomPropertyId FROM character_inventory ci "
                      f"JOIN item_instance ii ON ii.guid = ci.item "
                      f"WHERE ci.guid = {int(row['guid'])} AND ci.bag = 0 AND ci.slot < {len(SLOTS)}"):
            instances[int(inv["slot"])] = inv
        entries = sorted({e for e, _ in pairs if e})
        items = {}
        if entries:
            for it in _q(r["world"], r["world_db"],
                         f"SELECT entry, name, Quality, displayid, InventoryType, ItemLevel "
                         f"FROM item_template WHERE entry IN ({','.join(map(str, entries))})"):
                items[int(it["entry"])] = it
        equipment, viewer_items, model_items = [], [], []
        for i, (entry, enchant) in enumerate(pairs):
            it = items.get(entry)
            if not it:
                equipment.append({"slot": SLOTS[i], "empty": True})
                continue
            display = int(it["displayid"] or 0)
            inv = int(it["InventoryType"] or 0)
            inst = instances.get(i, {})
            enchant_ids = parse_enchantments(inst.get("enchantments", "")) or ([enchant] if enchant else [])
            amounts = suffix_values(inst.get("randomPropertyId") or 0, it["ItemLevel"], it["Quality"], inv)
            enchants = []
            for e in enchant_ids:
                n = enchant_name(e)
                if n and "$i" in n:
                    n = n.replace("$i", str(amounts.get(e, "?")))
                if n:
                    enchants.append(n)
            suffix = random_suffix(inst.get("randomPropertyId") or 0)
            equipment.append({
                "slot": SLOTS[i], "entry": entry,
                "name": f"{it['name']} {suffix}".strip(),
                "quality": int(it["Quality"] or 0), "ilvl": int(it["ItemLevel"] or 0),
                "enchanted": bool(enchants), "enchants": enchants, "icon": icon_url(display),
            })
            vs = viewer_slot(i, inv)
            if vs and display:
                viewer_items.append([vs, display])
            if display:
                model_items.append((i, display, inv))
        row["equipment"] = equipment
        row["model_items"] = model_items
        row["viewer"] = {
            "race": int(row["race"]), "gender": int(row["gender"]),
            "skin": int(row.get("skin") or 0), "face": int(row.get("face") or 0),
            "hairStyle": int(row.get("hairStyle") or 0), "hairColor": int(row.get("hairColor") or 0),
            "facialStyle": int(row.get("facialStyle") or 0), "items": viewer_items,
        }
        row["stats"] = [(label, row.get(col)) for col, label in STAT_COLUMNS if row.get(col) not in (None, "")]
        row["played_hours"] = int(int(row.get("totaltime") or 0) / 3600)
        row["pvp"] = pvp_record(r, int(row["guid"]), row)
        return row
    return cached(("char", r["key"], name.lower()), CHAR_TTL, build)


def pvp_record(r: dict, guid: int, row: dict) -> dict:
    """Everything the core keeps about a character's PvP: the honor counters
    on `characters`, arena team membership, and - when the realm runs with
    Battleground.StoreStatistics.Enable = 1 - a row per battleground match in
    pvpstats_players. Arena matches and world PvP are not recorded per match."""
    teams = []
    for t in _q(r["chars"], r["characters_db"],
                f"SELECT t.name, t.type, t.rating, t.seasonGames, t.seasonWins, t.weekGames, "
                f"t.weekWins, m.personalRating, m.seasonGames AS mySeasonGames, "
                f"m.seasonWins AS mySeasonWins FROM arena_team_member m "
                f"JOIN arena_team t ON t.arenaTeamId = m.arenaTeamId "
                f"WHERE m.guid = {guid} ORDER BY t.type"):
        teams.append({
            "name": t["name"], "bracket": ARENA_TYPES.get(int(t["type"] or 0), "?"),
            "rating": int(t["rating"] or 0), "personal_rating": int(t["personalRating"] or 0),
            "season_games": int(t["seasonGames"] or 0), "season_wins": int(t["seasonWins"] or 0),
            "week_games": int(t["weekGames"] or 0), "week_wins": int(t["weekWins"] or 0),
            "my_season_games": int(t["mySeasonGames"] or 0), "my_season_wins": int(t["mySeasonWins"] or 0),
        })
    matches = []
    for m in _q(r["chars"], r["characters_db"],
                f"SELECT b.id, b.type, b.bracket_id, b.date, CAST(p.winner AS UNSIGNED) AS winner, p.score_killing_blows, "
                f"p.score_deaths, p.score_honorable_kills, p.score_bonus_honor, "
                f"p.score_damage_done, p.score_healing_done FROM pvpstats_players p "
                f"JOIN pvpstats_battlegrounds b ON b.id = p.battleground_id "
                f"WHERE p.character_guid = {guid} ORDER BY b.id DESC"):
        matches.append({
            "id": int(m["id"]), "name": BG_TYPES.get(int(m["type"] or 0), f"Battleground {m['type']}"),
            "bracket": bracket_label(m["bracket_id"]), "date": m["date"] or "",
            "win": m["winner"] == "1",          # bit(1), cast so the client prints a digit
            "killing_blows": int(m["score_killing_blows"] or 0), "deaths": int(m["score_deaths"] or 0),
            "honorable_kills": int(m["score_honorable_kills"] or 0),
            "bonus_honor": int(m["score_bonus_honor"] or 0),
            "damage": int(m["score_damage_done"] or 0), "healing": int(m["score_healing_done"] or 0),
        })
    return {
        "kills": int(row.get("totalKills") or 0), "today": int(row.get("todayKills") or 0),
        "yesterday": int(row.get("yesterdayKills") or 0),
        "honor": int(row.get("totalHonorPoints") or 0), "arena_points": int(row.get("arenaPoints") or 0),
        "teams": teams, "summary": pvp_summary(matches), "recent": matches[:RECENT_MATCHES],
    }


# --------------------------------------------------------------------------
# the signed-in player's own characters (for the opt-out toggles)
# --------------------------------------------------------------------------


def own_characters(acore_ids: list[int]) -> list[dict]:
    if not acore_ids:
        return []
    ids = ",".join(str(int(i)) for i in acore_ids)
    out = []
    for r in realm_list():
        try:
            rows = _q(r["chars"], r["characters_db"],
                      f"SELECT guid, name, race, class, level FROM characters "
                      f"WHERE account IN ({ids}) AND deleteInfos_Account IS NULL ORDER BY level DESC")
        except db.Error:
            continue
        hidden = optouts(r["key"])
        for row in rows:
            out.append({"realm": r["key"], "realm_name": r["name"], "guid": int(row["guid"]),
                        "name": row["name"], "level": int(row["level"] or 0),
                        "race_name": RACES.get(int(row["race"] or 0), "?"),
                        "class_name": CLASSES.get(int(row["class"] or 0), "?"),
                        "hidden": int(row["guid"]) in hidden})
    return out


def set_optout(realm_key: str, guid: int, portal_account_id: int, hide: bool) -> None:
    if hide:
        db.execute(f"INSERT IGNORE INTO armory_optout (realm, guid, portal_account_id, created_at) "
                   f"VALUES ({db.sql_str(realm_key)}, {int(guid)}, {int(portal_account_id)}, "
                   f"{db.sql_dt(db.utcnow())})")
    else:
        db.execute(f"DELETE FROM armory_optout WHERE realm = {db.sql_str(realm_key)} "
                   f"AND guid = {int(guid)}")
    invalidate("optout", realm_key)
    invalidate("list", realm_key)
    invalidate("char", realm_key)
