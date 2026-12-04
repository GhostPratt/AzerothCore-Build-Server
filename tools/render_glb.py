#!/usr/bin/env python3
"""Draw a GLB the way a GPU would, without a GPU: for checking the armory's
character models from a shell.

    python3 tools/render_glb.py model.glb out.png [--back] [--nocull]

Orthographic, painter's algorithm, flat colour per triangle sampled from the
material's texture at the triangle centre, back-face culling for single-sided
materials (so a wrongly wound mesh disappears here exactly as in a browser).
Bind pose only - animation and skinning are ignored. Needs Pillow.
"""

from __future__ import annotations

import io
import json
import struct
import sys

from PIL import Image, ImageDraw


def load(path):
    data = open(path, "rb").read()
    jl = struct.unpack_from("<I", data, 12)[0]
    doc = json.loads(data[20:20 + jl])
    bl = struct.unpack_from("<I", data, 20 + jl)[0]
    return doc, data[28 + jl:28 + jl + bl]


def accessor(doc, bin_, index, fmt, comps):
    a = doc["accessors"][index]
    v = doc["bufferViews"][a["bufferView"]]
    raw = bin_[v["byteOffset"]:v["byteOffset"] + v["byteLength"]]
    flat = struct.unpack_from("<%d%s" % (a["count"] * comps, fmt), raw, 0)
    return [flat[i:i + comps] for i in range(0, len(flat), comps)]


def node_world(doc, index, parent_matrix=None):
    """Translation-only world transform (enough for pivots and attachments)."""
    n = doc["nodes"][index]
    t = n.get("translation", [0, 0, 0])
    px, py, pz = parent_matrix or (0, 0, 0)
    return (px + t[0], py + t[1], pz + t[2])


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    if len(args) != 2:
        sys.exit(__doc__)
    doc, bin_ = load(args[0])
    images = {}
    for i, img in enumerate(doc.get("images", [])):
        v = doc["bufferViews"][img["bufferView"]]
        images[i] = Image.open(io.BytesIO(bin_[v["byteOffset"]:v["byteOffset"] + v["byteLength"]])).convert("RGBA")
    mats = doc.get("materials", [])

    # world offset per node that carries a mesh (attachments hang off bones)
    offsets = {}

    def walk(index, parent):
        world = node_world(doc, index, parent)
        if "mesh" in doc["nodes"][index] and "skin" not in doc["nodes"][index]:
            offsets[doc["nodes"][index]["mesh"]] = world
        for c in doc["nodes"][index].get("children", []):
            walk(c, world)
    for root in doc["scenes"][0]["nodes"]:
        walk(root, None)

    tris = []
    for mi, mesh in enumerate(doc["meshes"]):
        off = offsets.get(mi, (0, 0, 0))
        for prim in mesh["primitives"]:
            pos = accessor(doc, bin_, prim["attributes"]["POSITION"], "f", 3)
            uv = accessor(doc, bin_, prim["attributes"]["TEXCOORD_0"], "f", 2)
            idx = [i[0] for i in accessor(doc, bin_, prim["indices"], "I", 1)]
            mat = mats[prim["material"]] if prim.get("material") is not None else {}
            tex = mat.get("pbrMetallicRoughness", {}).get("baseColorTexture", {}).get("index")
            image = images.get(doc["textures"][tex]["source"]) if tex is not None else None
            double = bool(mat.get("doubleSided"))
            for k in range(0, len(idx), 3):
                a, b, c = idx[k], idx[k + 1], idx[k + 2]
                p = [tuple(pos[i][j] + off[j] for j in range(3)) for i in (a, b, c)]
                u = [uv[i] for i in (a, b, c)]
                tris.append((p, u, image, double))

    xs = [v[0] for t in tris for v in t[0]]
    ys = [v[1] for t in tris for v in t[0]]
    scale = 900 / max(max(ys) - min(ys), 1e-6)
    W, H = int((max(xs) - min(xs)) * scale) + 80, 980
    canvas = Image.new("RGB", (W, H), (32, 36, 44))
    draw = ImageDraw.Draw(canvas)
    back = "--back" in flags
    nocull = "--nocull" in flags

    def project(v):
        x, y, z = v
        sx = (max(xs) - x) if not back else (x - min(xs))     # front view mirrors x
        return (sx * scale + 40, H - 40 - (y - min(ys)) * scale)

    drawn = culled = 0
    # painter's algorithm, far to near. The model faces -Z: the front view has the
    # camera at -Z looking +Z (far = large z), the back view the opposite.
    def depth(t):
        z = sum(v[2] for v in t[0]) / 3
        return -z if not back else z
    for p, u, image, double in sorted(tris, key=depth):
        (x0, y0), (x1, y1), (x2, y2) = [project(v) for v in p]
        A, B, C = p
        nx = (B[1] - A[1]) * (C[2] - A[2]) - (B[2] - A[2]) * (C[1] - A[1])
        ny = (B[2] - A[2]) * (C[0] - A[0]) - (B[0] - A[0]) * (C[2] - A[2])
        nz = (B[0] - A[0]) * (C[1] - A[1]) - (B[1] - A[1]) * (C[0] - A[0])
        facing = -nz if not back else nz                         # towards the camera
        if not double and not nocull and facing <= 0:
            culled += 1
            continue
        colour = (200, 200, 200)
        if image is not None:
            cu = sum(x[0] for x in u) / 3
            cv = sum(x[1] for x in u) / 3
            px = int((cu % 1.0) * (image.width - 1))
            py = int((cv % 1.0) * (image.height - 1))
            r, g, b, al = image.getpixel((px, py))
            colour = (r, g, b) if al > 20 else None
        if colour is None:
            continue
        draw.polygon([(x0, y0), (x1, y1), (x2, y2)], fill=colour)
        drawn += 1
    canvas.save(args[1])
    print(f"{args[1]}: {drawn} triangles drawn, {culled} culled, {len(tris)} total")


if __name__ == "__main__":
    main()
