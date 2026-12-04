"""
Readers for the 3.3.5a model formats: M2 (version 264) and its .skin files.

Only what the character showcase needs is parsed: vertices, bones with their
animation tracks, textures and lookups, materials, attachments, sequences,
and the skin's submeshes (geosets) and batches. Offsets follow the format as
documented on wowdev.wiki and were checked against the client's own files
(see tests). Values are left in the model's coordinate system; the glTF
writer converts them.
"""

from __future__ import annotations

import struct

VERTEX_SIZE = 48
BONE_SIZE = 88
SEQUENCE_SIZE = 64
TEXTURE_SIZE = 16
ATTACHMENT_SIZE = 40
MATERIAL_SIZE = 4
SKIN_SECTION_SIZE = 48
BATCH_SIZE = 24


class M2Error(Exception):
    pass


def _arr(data: bytes, off: int) -> tuple[int, int]:
    return struct.unpack_from("<II", data, off)


class Track:
    """An M2Track: per-sequence timestamps and values."""

    def __init__(self, data: bytes, off: int, kind: str):
        self.interpolation, self.global_sequence = struct.unpack_from("<Hh", data, off)
        self.n_ts, self.o_ts = _arr(data, off + 4)
        self.n_val, self.o_val = _arr(data, off + 12)
        self.data = data
        self.kind = kind

    def keys(self, seq_index: int) -> list[tuple[int, tuple]]:
        """[(time_ms, value)] for one sequence; empty when the bone is static."""
        if seq_index >= self.n_ts or seq_index >= self.n_val:
            return []
        d = self.data
        n_t, o_t = _arr(d, self.o_ts + seq_index * 8)
        n_v, o_v = _arr(d, self.o_val + seq_index * 8)
        n = min(n_t, n_v)
        if n == 0:
            return []
        times = struct.unpack_from("<%dI" % n, d, o_t)
        if self.kind == "vec3":
            vals = [struct.unpack_from("<fff", d, o_v + i * 12) for i in range(n)]
        elif self.kind == "quat16":
            vals = []
            for i in range(n):
                q = struct.unpack_from("<hhhh", d, o_v + i * 8)
                vals.append(tuple((c + 32768 if c < 0 else c - 32767) / 32767.0 for c in q))
        else:
            raise M2Error(self.kind)
        return list(zip(times, vals))


class Model:
    def __init__(self, data: bytes, name: str = ""):
        if data[:4] != b"MD20":
            raise M2Error(f"{name}: not an M2")
        self.data = data
        self.version = struct.unpack_from("<I", data, 4)[0]
        if self.version != 264:
            raise M2Error(f"{name}: M2 version {self.version}, expected 264")
        n, o = _arr(data, 8)
        self.name = data[o:o + n].rstrip(b"\0").decode(errors="replace") or name
        self.flags = struct.unpack_from("<I", data, 0x10)[0]
        self.n_global_loops, self.o_global_loops = _arr(data, 0x14)
        self.n_seq, self.o_seq = _arr(data, 0x1C)
        self.n_bones, self.o_bones = _arr(data, 0x2C)
        self.n_verts, self.o_verts = _arr(data, 0x3C)
        self.num_skins = struct.unpack_from("<I", data, 0x44)[0]
        self.n_tex, self.o_tex = _arr(data, 0x50)
        self.n_mat, self.o_mat = _arr(data, 0x70)
        self.n_tex_lookup, self.o_tex_lookup = _arr(data, 0x80)
        self.n_att, self.o_att = _arr(data, 0xF0)
        self.n_att_lookup, self.o_att_lookup = _arr(data, 0xF8)
        self.bbox = struct.unpack_from("<6f", data, 0xA0)
        self._vertices = None
        self._bones = None

    # -- tables -------------------------------------------------------------
    @property
    def vertices(self) -> list[tuple]:
        """(pos, weights, bone_indices, normal, uv) per vertex."""
        if self._vertices is None:
            out = []
            d, o = self.data, self.o_verts
            for i in range(self.n_verts):
                v = struct.unpack_from("<fff4B4Bfffff", d, o + i * VERTEX_SIZE)
                out.append((v[0:3], v[3:7], v[7:11], v[11:14], v[14:16]))
            self._vertices = out
        return self._vertices

    @property
    def bones(self) -> list[dict]:
        if self._bones is None:
            out = []
            d, o = self.data, self.o_bones
            for i in range(self.n_bones):
                base = o + i * BONE_SIZE
                # key_bone i32, flags u32, parent i16, submesh u16, name crc u32 (WotLK),
                # then the three 20-byte tracks and the pivot
                key_bone, flags, parent, submesh = struct.unpack_from("<iIhH", d, base)
                out.append({
                    "key_bone": key_bone, "flags": flags, "parent": parent,
                    "translation": Track(d, base + 16, "vec3"),
                    "rotation": Track(d, base + 36, "quat16"),
                    "scale": Track(d, base + 56, "vec3"),
                    "pivot": struct.unpack_from("<fff", d, base + 76),
                })
            self._bones = out
        return self._bones

    def sequences(self) -> list[dict]:
        out = []
        for i in range(self.n_seq):
            sid, var, dur, speed, flags = struct.unpack_from("<HHIfI", self.data, self.o_seq + i * SEQUENCE_SIZE)
            out.append({"index": i, "id": sid, "variation": var, "duration": dur, "flags": flags})
        return out

    def sequence_index(self, anim_id: int = 0) -> int | None:
        """The first in-file variation of an animation id (0 = Stand)."""
        for s in self.sequences():
            if s["id"] == anim_id and s["flags"] & 0x20 and s["duration"] > 0:
                return s["index"]
        return None

    def textures(self) -> list[dict]:
        out = []
        for i in range(self.n_tex):
            typ, flags, n, o = struct.unpack_from("<IIII", self.data, self.o_tex + i * TEXTURE_SIZE)
            out.append({"type": typ, "flags": flags,
                        "filename": self.data[o:o + n].rstrip(b"\0").decode(errors="replace")})
        return out

    def texture_lookup(self) -> list[int]:
        return list(struct.unpack_from("<%dH" % self.n_tex_lookup, self.data, self.o_tex_lookup))

    def materials(self) -> list[tuple[int, int]]:
        """(flags, blending_mode) per material."""
        return [struct.unpack_from("<HH", self.data, self.o_mat + i * MATERIAL_SIZE) for i in range(self.n_mat)]

    def attachments(self) -> dict:
        """attachment id -> (bone index, position)."""
        out = {}
        for i in range(self.n_att):
            aid, bone, _, x, y, z = struct.unpack_from("<IHHfff", self.data, self.o_att + i * ATTACHMENT_SIZE)
            out[aid] = (bone, (x, y, z))
        return out


class Skin:
    def __init__(self, data: bytes, name: str = ""):
        if data[:4] != b"SKIN":
            raise M2Error(f"{name}: not a skin file")
        n_v, o_v = _arr(data, 4)
        n_i, o_i = _arr(data, 12)
        n_s, o_s = _arr(data, 28)
        n_b, o_b = _arr(data, 36)
        self.vertex_map = struct.unpack_from("<%dH" % n_v, data, o_v)       # skin vertex -> model vertex
        self.indices = struct.unpack_from("<%dH" % n_i, data, o_i)          # into vertex_map
        self.sections = []
        for i in range(n_s):
            s = struct.unpack_from("<HHHHHHHHHH", data, o_s + i * SKIN_SECTION_SIZE)
            self.sections.append({"id": s[0], "vertex_start": s[2], "vertex_count": s[3],
                                  "index_start": s[4], "index_count": s[5]})
        self.batches = []
        for i in range(n_b):
            b = struct.unpack_from("<bbHHHHHHHHHHH", data, o_b + i * BATCH_SIZE)
            self.batches.append({"flags": b[0], "section": b[3], "material": b[6],
                                 "texture_count": b[8], "texture_combo": b[9]})

    def section_triangles(self, section: dict) -> list[int]:
        """Model vertex indices of a section's triangles."""
        start, count = section["index_start"], section["index_count"]
        return [self.vertex_map[self.indices[start + k]] for k in range(count)]
