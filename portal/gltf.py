"""
A small binary glTF (GLB) writer: skinned meshes, embedded PNG textures,
unlit materials, a node tree, one skin and one animation. Enough for a
character with its attachments; nothing more.

Coordinates: WoW models are Z-up with +X forward; glTF is Y-up with -Z
forward. The conversion is a pure rotation (determinant +1), applied to
positions, normals, translations and quaternions alike:

    gltf = (-y, z, -x)
"""

from __future__ import annotations

import json
import math
import struct


def conv_vec(v) -> tuple[float, float, float]:
    x, y, z = v
    return (-y, z, -x)


def conv_quat(q) -> tuple[float, float, float, float]:
    x, y, z, w = q
    return (-y, z, -x, w)


def normalize_quat(q):
    n = math.sqrt(sum(c * c for c in q)) or 1.0
    return tuple(c / n for c in q)


class GLB:
    def __init__(self):
        self.buffer = bytearray()
        self.views: list[dict] = []
        self.accessors: list[dict] = []
        self.images: list[dict] = []
        self.textures: list[dict] = []
        self.materials: list[dict] = []
        self.meshes: list[dict] = []
        self.nodes: list[dict] = []
        self.skins: list[dict] = []
        self.animations: list[dict] = []
        self.scene_nodes: list[int] = []

    # -- raw data -------------------------------------------------------------
    def _view(self, data: bytes, target: int | None = None, stride: int | None = None) -> int:
        while len(self.buffer) % 4:
            self.buffer.append(0)
        view = {"buffer": 0, "byteOffset": len(self.buffer), "byteLength": len(data)}
        if target:
            view["target"] = target
        if stride:
            view["byteStride"] = stride
        self.buffer += data
        self.views.append(view)
        return len(self.views) - 1

    def accessor(self, values, kind: str, component: int, fmt: str, target: int | None = None,
                 minmax: bool = False, normalized: bool = False) -> int:
        """values: list of tuples (or scalars when kind == 'SCALAR')."""
        flat = []
        for v in values:
            flat.extend(v if isinstance(v, (tuple, list)) else (v,))
        data = struct.pack("<%d%s" % (len(flat), fmt), *flat)
        view = self._view(data, target)
        acc = {"bufferView": view, "componentType": component, "count": len(values), "type": kind}
        if normalized:
            acc["normalized"] = True
        if minmax and values:
            n = len(values[0]) if isinstance(values[0], (tuple, list)) else 1
            if n == 1:
                acc["min"], acc["max"] = [min(flat)], [max(flat)]
            else:
                acc["min"] = [min(v[i] for v in values) for i in range(n)]
                acc["max"] = [max(v[i] for v in values) for i in range(n)]
        self.accessors.append(acc)
        return len(self.accessors) - 1

    # -- materials ------------------------------------------------------------
    def texture(self, png: bytes) -> int:
        view = self._view(png)
        self.images.append({"bufferView": view, "mimeType": "image/png"})
        self.textures.append({"source": len(self.images) - 1, "sampler": 0})
        return len(self.textures) - 1

    def material(self, texture: int | None, alpha_mode: str = "OPAQUE", double_sided: bool = False,
                 name: str = "") -> int:
        mat = {"name": name, "pbrMetallicRoughness": {"metallicFactor": 0.0, "roughnessFactor": 1.0},
               "extensions": {"KHR_materials_unlit": {}}, "doubleSided": double_sided}
        if texture is not None:
            mat["pbrMetallicRoughness"]["baseColorTexture"] = {"index": texture}
        if alpha_mode != "OPAQUE":
            mat["alphaMode"] = alpha_mode
            if alpha_mode == "MASK":
                mat["alphaCutoff"] = 0.5
        self.materials.append(mat)
        return len(self.materials) - 1

    # -- geometry -------------------------------------------------------------
    def mesh(self, name: str, primitives: list[dict]) -> int:
        """primitives: [{positions, normals, uvs, joints, weights, indices, material}]."""
        prims = []
        for p in primitives:
            attrs = {"POSITION": self.accessor(p["positions"], "VEC3", 5126, "f", 34962, minmax=True),
                     "NORMAL": self.accessor(p["normals"], "VEC3", 5126, "f", 34962),
                     "TEXCOORD_0": self.accessor(p["uvs"], "VEC2", 5126, "f", 34962)}
            if p.get("joints") is not None:
                attrs["JOINTS_0"] = self.accessor(p["joints"], "VEC4", 5123, "H", 34962)
                attrs["WEIGHTS_0"] = self.accessor(p["weights"], "VEC4", 5126, "f", 34962)
            prim = {"attributes": attrs,
                    "indices": self.accessor(p["indices"], "SCALAR", 5125, "I", 34963),
                    "mode": 4}
            if p.get("material") is not None:
                prim["material"] = p["material"]
            prims.append(prim)
        self.meshes.append({"name": name, "primitives": prims})
        return len(self.meshes) - 1

    def node(self, name: str, translation=None, rotation=None, scale=None, mesh: int | None = None,
             skin: int | None = None, children: list[int] | None = None) -> int:
        node = {"name": name}
        if translation is not None:
            node["translation"] = list(translation)
        if rotation is not None:
            node["rotation"] = list(rotation)
        if scale is not None:
            node["scale"] = list(scale)
        if mesh is not None:
            node["mesh"] = mesh
        if skin is not None:
            node["skin"] = skin
        if children:
            node["children"] = list(children)
        self.nodes.append(node)
        return len(self.nodes) - 1

    def add_child(self, parent: int, child: int) -> None:
        self.nodes[parent].setdefault("children", []).append(child)

    def skin(self, joints: list[int], inverse_bind: list[tuple]) -> int:
        """inverse_bind: 16 floats (column-major) per joint."""
        acc = self.accessor(inverse_bind, "MAT4", 5126, "f")
        self.skins.append({"joints": joints, "inverseBindMatrices": acc})
        return len(self.skins) - 1

    def animation(self, name: str, channels: list[dict]) -> int:
        """channels: [{node, path, times (s), values}]."""
        samplers, chans = [], []
        for ch in channels:
            if not ch["times"]:
                continue
            kind = "VEC4" if ch["path"] == "rotation" else "VEC3"
            t = self.accessor(ch["times"], "SCALAR", 5126, "f", minmax=True)
            v = self.accessor(ch["values"], kind, 5126, "f")
            samplers.append({"input": t, "output": v, "interpolation": "LINEAR"})
            chans.append({"sampler": len(samplers) - 1,
                          "target": {"node": ch["node"], "path": ch["path"]}})
        if not chans:
            return -1
        self.animations.append({"name": name, "samplers": samplers, "channels": chans})
        return len(self.animations) - 1

    # -- output --------------------------------------------------------------
    def build(self) -> bytes:
        while len(self.buffer) % 4:
            self.buffer.append(0)
        doc = {
            "asset": {"version": "2.0", "generator": "acbuild-portal armory"},
            "extensionsUsed": ["KHR_materials_unlit"],
            "buffers": [{"byteLength": len(self.buffer)}],
            "bufferViews": self.views,
            "accessors": self.accessors,
            "samplers": [{"magFilter": 9729, "minFilter": 9987, "wrapS": 10497, "wrapT": 10497}],
            "images": self.images,
            "textures": self.textures,
            "materials": self.materials,
            "meshes": self.meshes,
            "nodes": self.nodes,
            "skins": self.skins,
            "animations": self.animations,
            "scenes": [{"nodes": self.scene_nodes}],
            "scene": 0,
        }
        for key in ("images", "textures", "materials", "skins", "animations"):
            if not doc[key]:
                del doc[key]
        js = json.dumps(doc, separators=(",", ":")).encode()
        while len(js) % 4:
            js += b" "
        header = struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(js) + 8 + len(self.buffer))
        return (header + struct.pack("<I4s", len(js), b"JSON") + js
                + struct.pack("<I4s", len(self.buffer), b"BIN\0") + bytes(self.buffer))
