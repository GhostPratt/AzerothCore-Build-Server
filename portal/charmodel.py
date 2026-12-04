"""
Build a character's 3D model from the client's files: the race model, the
body texture composited from skin, face, hair and the equipped armour's
texture regions, the geosets the gear turns on, and the helm, shoulder and
weapon models attached to their bones - written as one GLB with the Stand
animation.

The rules here follow what the client itself does (as documented for 3.3.5
on wowdev.wiki and in WoW Model Viewer's CharControl): CharSections.dbc
supplies the skin and face textures, CharHairGeosets and
CharacterFacialHairStyles the hair and facial geosets, ItemDisplayInfo the
armour textures, geoset groups and attached models, HelmetGeosetVisData what
a helm hides.

Everything reads from the client through portal.mpq; results are cached as
files under portal/cache/models keyed by appearance and gear.
"""

from __future__ import annotations

import hashlib
import json
import struct
import threading
from pathlib import Path

from PIL import Image

import common
from portal import blp, gltf, m2, mpq

CACHE_DIR = Path(__file__).resolve().parent / "cache" / "models"
GENDER = {0: "Male", 1: "Female"}

# body texture regions, in units of a 256x256 skin (the client's are 512)
REGIONS = {
    "ArmUpper": (0, 0, 128, 64), "ArmLower": (0, 64, 128, 64), "Hand": (0, 128, 128, 32),
    "FaceUpper": (0, 160, 128, 32), "FaceLower": (0, 192, 128, 64),
    "TorsoUpper": (128, 0, 128, 64), "TorsoLower": (128, 64, 128, 32),
    "LegUpper": (128, 96, 128, 64), "LegLower": (128, 160, 128, 64), "Foot": (128, 224, 128, 32),
}
# ItemDisplayInfo texture fields 15..22, in this order, and their folders
ITEM_REGIONS = ["ArmUpper", "ArmLower", "Hand", "TorsoUpper", "TorsoLower", "LegUpper",
                "LegLower", "Foot"]
ITEM_REGION_DIR = {r: r + "Texture" for r in ITEM_REGIONS}

# equipment slot index (EQUIPMENT_SLOT_*) -> which geoset groups its
# ItemDisplayInfo geosetGroup[0..2] drive (WMV's CharControl table)
SLOT_HEAD, SLOT_SHOULDER, SLOT_SHIRT, SLOT_CHEST, SLOT_WAIST, SLOT_LEGS, SLOT_FEET, \
    SLOT_WRISTS, SLOT_HANDS, SLOT_BACK, SLOT_MAIN, SLOT_OFF, SLOT_RANGED, SLOT_TABARD = \
    0, 2, 3, 4, 5, 6, 7, 8, 9, 14, 15, 16, 17, 18
GEOSET_GROUPS = {
    SLOT_SHIRT: [8, 10], SLOT_CHEST: [8, 10, 13], SLOT_WAIST: [18], SLOT_LEGS: [11, 9, 13],
    SLOT_FEET: [5], SLOT_HANDS: [4], SLOT_BACK: [15],
}
# the order armour textures are painted onto the body, lowest first
PAINT_ORDER = [SLOT_SHIRT, SLOT_LEGS, SLOT_FEET, SLOT_CHEST, SLOT_TABARD, SLOT_WAIST,
               SLOT_WRISTS, SLOT_HANDS]
# attachment ids on the character model
ATT_SHIELD, ATT_HAND_RIGHT, ATT_HAND_LEFT, ATT_SHOULDER_RIGHT, ATT_SHOULDER_LEFT, ATT_HELM = \
    0, 1, 2, 5, 6, 11


class ModelError(Exception):
    pass


# --------------------------------------------------------------------------
# client and DBC access, cached for the process
# --------------------------------------------------------------------------

_lock = threading.Lock()
_client: mpq.Client | None = None
_dbc: dict = {}
_models: dict = {}


def client() -> mpq.Client:
    global _client
    with _lock:
        if _client is None:
            root = common.portal_settings(common.load_raw_config()).get("client_root") or ""
            if not root:
                raise ModelError("portal.client_root is not set")
            _client = mpq.Client(Path(root))
        return _client


def available() -> bool:
    try:
        client()
        return True
    except (ModelError, mpq.MPQError):
        return False


def dbc(name: str):
    """(rows as int lists, string getter) for DBFilesClient\\<name>.dbc."""
    with _lock:
        if name in _dbc:
            return _dbc[name]
    data = client().read(f"DBFilesClient\\{name}.dbc")
    magic, recs, fields, size, _ = struct.unpack_from("<4sIIII", data, 0)
    if magic != b"WDBC":
        raise ModelError(f"{name}.dbc: bad header")
    strings = 20 + recs * size
    rows = [list(struct.unpack_from("<%di" % fields, data, 20 + i * size)) for i in range(recs)]

    def text(off: int) -> str:
        if off <= 0:
            return ""
        end = data.find(b"\0", strings + off)
        return data[strings + off:end].decode(errors="replace")
    with _lock:
        _dbc[name] = (rows, text)
    return rows, text


def load_model(path: str) -> tuple[m2.Model, m2.Skin]:
    key = path.lower()
    with _lock:
        if key in _models:
            return _models[key]
    c = client()
    model = m2.Model(c.read(path), path)
    skin = m2.Skin(c.read(path[:-3] + "00.skin"), path)
    with _lock:
        if len(_models) > 64:
            _models.clear()
        _models[key] = (model, skin)
    return model, skin


def read_image(path: str) -> Image.Image | None:
    c = client()
    for candidate in (path, path.lower(), path.upper()):
        if c.has(candidate):
            return blp.to_image(c.read(candidate))
    return None


# --------------------------------------------------------------------------
# DBC lookups
# --------------------------------------------------------------------------


def race_info(race: int) -> tuple[str, str]:
    """(client prefix like 'Hu', file name like 'Human')."""
    rows, text = dbc("ChrRaces")
    for r in rows:
        if r[0] == race:
            return text(r[6]), text(r[11])
    raise ModelError(f"unknown race {race}")


def char_section(race: int, gender: int, kind: int, section: int, variation: int):
    rows, text = dbc("CharSections")
    for r in rows:
        if r[1] == race and r[2] == gender and r[3] == kind and r[8] == section and r[9] == variation:
            return [text(r[4]), text(r[5]), text(r[6])], r[7]
    # fall back to the first entry of that kind so a bad variation still renders
    for r in rows:
        if r[1] == race and r[2] == gender and r[3] == kind:
            return [text(r[4]), text(r[5]), text(r[6])], r[7]
    return ["", "", ""], 0


def hair_geoset(race: int, gender: int, style: int) -> tuple[int, bool]:
    rows, _ = dbc("CharHairGeosets")
    for r in rows:
        if r[1] == race and r[2] == gender and r[3] == style:
            return r[4], bool(r[5])
    return 1, False


def facial_geosets(race: int, gender: int, style: int) -> list[int]:
    rows, _ = dbc("CharacterFacialHairStyles")
    for r in rows:
        if r[0] == race and r[1] == gender and r[2] == style:
            return r[3:8]
    return [1, 1, 1, 0, 0]


def item_display(display_id: int) -> dict | None:
    rows, text = dbc("ItemDisplayInfo")
    for r in rows:
        if r[0] == display_id:
            return {"models": [text(r[1]), text(r[2])], "textures": [text(r[3]), text(r[4])],
                    "geosets": r[7:10], "helm_vis": r[13:15],
                    "regions": [text(r[15 + i]) for i in range(8)]}
    return None


def helm_hides(vis_id: int, race: int) -> set:
    """Geoset groups a helm hides for this race (HelmetGeosetVisData)."""
    if not vis_id:
        return set()
    rows, _ = dbc("HelmetGeosetVisData")
    groups = [0, 1, 2, 3, 7, 16, 17]
    for r in rows:
        if r[0] == vis_id:
            return {g for g, mask in zip(groups, r[1:8]) if (mask >> (race - 1)) & 1}
    return set()


# --------------------------------------------------------------------------
# the body texture
# --------------------------------------------------------------------------


def paste_region(canvas: Image.Image, image: Image.Image | None, region: str) -> None:
    if image is None:
        return
    scale = canvas.width // 256
    x, y, w, h = REGIONS[region]
    box = (x * scale, y * scale, w * scale, h * scale)
    if image.size != (box[2], box[3]):
        image = image.resize((box[2], box[3]), Image.BILINEAR)
    canvas.alpha_composite(image, (box[0], box[1]))


def item_region_image(name: str, region: str, gender: int) -> Image.Image | None:
    if not name:
        return None
    folder = ITEM_REGION_DIR[region]
    for suffix in ("M" if gender == 0 else "F", "U"):
        im = read_image(f"Item\\TextureComponents\\{folder}\\{name}_{suffix}.blp")
        if im is not None:
            return im
    return None


def body_texture(race: int, gender: int, look: dict, gear: dict) -> tuple[Image.Image, str]:
    """The composited skin, and the hair texture path (may be empty)."""
    skin_tex, _ = char_section(race, gender, 0, 0, look["skin"])
    base = read_image(skin_tex[0]) if skin_tex[0] else None
    if base is None:
        raise ModelError("no base skin texture")
    canvas = base.convert("RGBA")
    under, _ = char_section(race, gender, 4, 0, look["skin"])
    paste_region(canvas, read_image(under[0]) if under[0] else None, "LegUpper")
    paste_region(canvas, read_image(under[1]) if under[1] else None, "TorsoUpper")
    face, _ = char_section(race, gender, 1, look["face"], look["skin"])
    paste_region(canvas, read_image(face[0]) if face[0] else None, "FaceLower")
    paste_region(canvas, read_image(face[1]) if face[1] else None, "FaceUpper")
    facial, _ = char_section(race, gender, 2, look["facialStyle"], look["hairColor"])
    paste_region(canvas, read_image(facial[0]) if facial[0] else None, "FaceLower")
    paste_region(canvas, read_image(facial[1]) if facial[1] else None, "FaceUpper")
    hair, _ = char_section(race, gender, 3, look["hairStyle"], look["hairColor"])
    _, show_scalp = hair_geoset(race, gender, look["hairStyle"])
    if show_scalp or not gear.get(SLOT_HEAD):
        paste_region(canvas, read_image(hair[1]) if hair[1] else None, "FaceLower")
        paste_region(canvas, read_image(hair[2]) if hair[2] else None, "FaceUpper")
    for slot in PAINT_ORDER:
        info = gear.get(slot)
        if not info:
            continue
        for i, region in enumerate(ITEM_REGIONS):
            paste_region(canvas, item_region_image(info["regions"][i], region, gender), region)
    return canvas, hair[0]


# --------------------------------------------------------------------------
# geosets
# --------------------------------------------------------------------------


def enabled_geosets(race: int, gender: int, look: dict, gear: dict, available: set) -> set:
    groups = {g: 1 for g in (4, 5, 7, 8, 9, 10, 11, 12, 13, 15, 18)}
    groups[7] = 2                                            # ears
    hair, _ = hair_geoset(race, gender, look["hairStyle"])
    groups[0] = hair
    f = facial_geosets(race, gender, look["facialStyle"])
    groups[1], groups[3], groups[2], groups[16], groups[17] = f[0], f[1], f[2], f[3], f[4]
    for slot, targets in GEOSET_GROUPS.items():
        info = gear.get(slot)
        if not info:
            continue
        for target, value in zip(targets, info["geosets"]):
            groups[target] = 1 + value
    if gear.get(SLOT_TABARD):
        groups[12] = 2
    chest = gear.get(SLOT_CHEST)
    if chest and chest["geosets"][2] > 0:                    # a robe: skirt over the legs
        groups[13] = 1 + chest["geosets"][2]
        groups[12] = 1
    hidden = set()
    head = gear.get(SLOT_HEAD)
    if head:
        hidden = helm_hides(head["helm_vis"][gender], race)
    ids = {0}                                                # geoset 0 is the body itself
    for group, value in groups.items():
        if group in hidden or value <= 0:
            continue
        gid = value if group == 0 else group * 100 + value
        if gid in available:
            ids.add(gid)
        elif group != 0 and group * 100 + 1 in available:
            ids.add(group * 100 + 1)
    return ids


# --------------------------------------------------------------------------
# geometry helpers
# --------------------------------------------------------------------------


def alpha_mode(blend: int) -> str:
    return "OPAQUE" if blend == 0 else ("MASK" if blend == 1 else "BLEND")


def primitives_for(model: m2.Model, skin: m2.Skin, wanted_ids: set | None, texture_of,
                   materials: list, skinned: bool) -> list[dict]:
    """One glTF primitive per skin section that is enabled."""
    verts = model.vertices
    mats = model.materials()
    lookup = model.texture_lookup()
    out = []
    for i, section in enumerate(skin.sections):
        if wanted_ids is not None and section["id"] not in wanted_ids:
            continue
        batch = next((b for b in skin.batches if b["section"] == i), None)
        mat_index = None
        if batch is not None:
            tex_index = lookup[batch["texture_combo"]] if batch["texture_combo"] < len(lookup) else 0
            flags, blend = mats[batch["material"]] if batch["material"] < len(mats) else (0, 0)
            key = (tex_index, blend, bool(flags & 0x04))
            if key not in materials[0]:
                tex = texture_of(tex_index)
                materials[0][key] = materials[1].material(tex, alpha_mode(blend), bool(flags & 0x04),
                                                           f"tex{tex_index}")
            mat_index = materials[0][key]
        tri = skin.section_triangles(section)
        local = {}
        positions, normals, uvs, joints, weights, indices = [], [], [], [], [], []
        for vi in tri:
            if vi not in local:
                local[vi] = len(positions)
                pos, w, b, n, uv = verts[vi]
                positions.append(gltf.conv_vec(pos))
                normals.append(gltf.conv_vec(n))
                uvs.append((uv[0], uv[1]))
                if skinned:
                    total = sum(w) or 255
                    joints.append(tuple(b))
                    weights.append(tuple(x / total for x in w))
            indices.append(local[vi])
        if not indices:
            continue
        out.append({"positions": positions, "normals": normals, "uvs": uvs,
                    "joints": joints if skinned else None, "weights": weights if skinned else None,
                    "indices": indices, "material": mat_index})
    return out


def quat_identity():
    return (0.0, 0.0, 0.0, 1.0)


# --------------------------------------------------------------------------
# attachments: helm, shoulders, weapons
# --------------------------------------------------------------------------


def item_model_path(slot: int, info: dict, which: int, prefix: str, gender: int,
                    inventory_type: int) -> tuple[str, str] | None:
    """(m2 path, texture folder) for an attached item model."""
    name = info["models"][which]
    if not name:
        return None
    base = name.rsplit(".", 1)[0]
    if slot == SLOT_HEAD:
        return (f"Item\\ObjectComponents\\Head\\{base}_{prefix}{'M' if gender == 0 else 'F'}.m2",
                "Item\\ObjectComponents\\Head")
    if slot == SLOT_SHOULDER:
        return f"Item\\ObjectComponents\\Shoulder\\{base}.m2", "Item\\ObjectComponents\\Shoulder"
    if slot == SLOT_OFF and inventory_type == 14:
        return f"Item\\ObjectComponents\\Shield\\{base}.m2", "Item\\ObjectComponents\\Shield"
    return f"Item\\ObjectComponents\\Weapon\\{base}.m2", "Item\\ObjectComponents\\Weapon"


def attach_item(out: gltf.GLB, bone_nodes: list[int], bones: list[dict], attachments: dict,
                att_id: int, path: str, folder: str, texture_name: str, name: str) -> bool:
    if att_id not in attachments:
        return False
    try:
        model, skin = load_model(path)
    except (FileNotFoundError, m2.M2Error):
        return False
    bone_index, pos = attachments[att_id]
    if bone_index >= len(bone_nodes):
        return False
    textures = model.textures()
    cache = {}

    def texture_of(i: int):
        if i in cache:
            return cache[i]
        tex = None
        if i < len(textures):
            t = textures[i]
            img = None
            if t["type"] == 0 and t["filename"]:
                img = read_image(t["filename"])
            elif texture_name:
                img = read_image(f"{folder}\\{texture_name}.blp")
            if img is not None:
                tex = out.texture(blp.image_png(img))
        cache[i] = tex
        return tex
    materials = ({}, out)
    prims = primitives_for(model, skin, None, texture_of, materials, skinned=False)
    if not prims:
        return False
    mesh = out.mesh(name, prims)
    pivot = bones[bone_index]["pivot"]
    rel = gltf.conv_vec((pos[0] - pivot[0], pos[1] - pivot[1], pos[2] - pivot[2]))
    node = out.node(name, translation=rel, mesh=mesh)
    out.add_child(bone_nodes[bone_index], node)
    return True


# --------------------------------------------------------------------------
# the character
# --------------------------------------------------------------------------


def cache_key(race: int, gender: int, look: dict, items: list) -> str:
    payload = json.dumps([race, gender, look, sorted(items)], sort_keys=True)
    return hashlib.sha1(payload.encode()).hexdigest()


def build(race: int, gender: int, look: dict, items: list[tuple[int, int, int]]) -> bytes:
    """GLB bytes for a character.

    look: skin, face, hairStyle, hairColor, facialStyle.
    items: (equipment slot index, display id, inventory type).
    """
    key = cache_key(race, gender, look, items)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = CACHE_DIR / f"{key}.glb"
    if cached.is_file():
        return cached.read_bytes()

    prefix, file_name = race_info(race)
    g = GENDER[gender]
    path = f"Character\\{file_name}\\{g}\\{file_name}{g}.m2"
    model, skin = load_model(path)
    gear = {}
    for slot, display_id, inv_type in items:
        info = item_display(display_id)
        if info:
            info = dict(info, inventory_type=inv_type)
            gear[slot] = info

    body, hair_path = body_texture(race, gender, look, gear)
    available = {s["id"] for s in skin.sections}
    wanted = enabled_geosets(race, gender, look, gear, available)

    out = gltf.GLB()
    textures = model.textures()
    tex_cache = {}

    def texture_of(i: int):
        if i in tex_cache:
            return tex_cache[i]
        tex = None
        if i < len(textures):
            t = textures[i]
            img = None
            if t["type"] == 1:
                img = body
            elif t["type"] == 6 and hair_path:
                img = read_image(hair_path)
            elif t["type"] == 2 and gear.get(SLOT_BACK):
                img = read_image(f"Item\\ObjectComponents\\Cape\\{gear[SLOT_BACK]['textures'][0]}.blp")
            elif t["type"] == 0 and t["filename"]:
                img = read_image(t["filename"])
            if img is not None:
                tex = out.texture(blp.image_png(img))
        tex_cache[i] = tex
        return tex

    materials = ({}, out)
    prims = primitives_for(model, skin, wanted, texture_of, materials, skinned=True)
    if not prims:
        raise ModelError("no geometry enabled")

    # skeleton: one node per bone, parented, bind pose from pivots
    bones = model.bones
    bone_nodes = []
    for i, b in enumerate(bones):
        parent = bones[b["parent"]]["pivot"] if b["parent"] >= 0 else (0.0, 0.0, 0.0)
        p = b["pivot"]
        rel = gltf.conv_vec((p[0] - parent[0], p[1] - parent[1], p[2] - parent[2]))
        bone_nodes.append(out.node(f"bone{i}", translation=rel))
    roots = []
    for i, b in enumerate(bones):
        if b["parent"] >= 0:
            out.add_child(bone_nodes[b["parent"]], bone_nodes[i])
        else:
            roots.append(bone_nodes[i])
    inverse = []
    for b in bones:
        px, py, pz = gltf.conv_vec(b["pivot"])
        inverse.append((1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, -px, -py, -pz, 1))
    skin_index = out.skin(bone_nodes, inverse)
    mesh = out.mesh("body", prims)
    body_node = out.node("character", mesh=mesh, skin=skin_index)
    root = out.node("root", children=roots + [body_node])
    out.scene_nodes.append(root)

    # the Stand animation
    seq = model.sequence_index(0)
    if seq is not None:
        channels = []
        for i, b in enumerate(bones):
            parent = bones[b["parent"]]["pivot"] if b["parent"] >= 0 else (0.0, 0.0, 0.0)
            p = b["pivot"]
            base = (p[0] - parent[0], p[1] - parent[1], p[2] - parent[2])
            for kind, track in (("translation", b["translation"]), ("rotation", b["rotation"]),
                                ("scale", b["scale"])):
                keys = track.keys(0 if track.global_sequence >= 0 else seq)
                if not keys:
                    continue
                times = [t / 1000.0 for t, _ in keys]
                if kind == "translation":
                    values = [gltf.conv_vec((base[0] + v[0], base[1] + v[1], base[2] + v[2])) for _, v in keys]
                elif kind == "rotation":
                    values = [gltf.conv_quat(gltf.normalize_quat(v)) for _, v in keys]
                else:
                    values = [(v[1], v[2], v[0]) for _, v in keys]
                channels.append({"node": bone_nodes[i], "path": kind, "times": times, "values": values})
        out.animation("Stand", channels)

    # attachments
    attachments = model.attachments()
    for slot, att, which in ((SLOT_HEAD, ATT_HELM, 0), (SLOT_SHOULDER, ATT_SHOULDER_LEFT, 0),
                             (SLOT_SHOULDER, ATT_SHOULDER_RIGHT, 1), (SLOT_MAIN, ATT_HAND_RIGHT, 0),
                             (SLOT_OFF, ATT_HAND_LEFT, 0)):
        info = gear.get(slot)
        if not info:
            continue
        if slot == SLOT_OFF and info["inventory_type"] == 14:
            att = ATT_SHIELD
        found = item_model_path(slot, info, which, prefix, gender, info["inventory_type"])
        if not found:
            continue
        m2_path, folder = found
        attach_item(out, bone_nodes, bones, attachments, att, m2_path, folder,
                    info["textures"][which] or info["textures"][0], f"{slot}-{which}")

    data = out.build()
    tmp = cached.with_name(cached.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(cached)
    return data
