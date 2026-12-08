# SPDX-License-Identifier: GPL-3.0-or-later
"""
WT Skin Studio
Paint War Thunder *fixed* camouflages (set_tex + camo_skin_tex) directly on a
3D model ripped from the War Thunder CDK Asset Viewer, then export the edited
albedo textures and a matching .blk config.

Workflow (sidebar tab "WT Skin" in the 3D Viewport):
  1. Clean Up Rip        - remove billboards / flat screen-space copies
  2. Load Template       - read the UserSkins template folder made in-game
     Auto-Match          - link ripped materials to template textures
  3. Recolor Base        - new base colour that keeps panel lines / dirt
  4. Projector + Apply   - project an image (anime art, emblem...) and bake it
  5. Export Skin         - write .tga (alpha = white) + .blk using set_tex
"""

bl_info = {
    "name": "WT Skin Studio",
    "author": "Jun Nguyen",
    "version": (1, 6, 0),
    "blender": (4, 2, 0),
    "location": "View3D > Sidebar > WT Skin",
    "description": "Paint War Thunder fixed camouflages on a ripped model",
    "category": "Paint",
}

import os
import re

import bpy
import numpy as np
from bpy.app.handlers import persistent
from mathutils import Vector
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)

PREFIX = "WTSS_"
PROJECTOR_NAME = "WTSS_Projector"
GROUP_NAME = "WTSS_Decal"
UV_NAME = "WTSS_UV"
TEX_EXT = (".tga", ".dds", ".png")

# One undo snapshot per target (uint8 RGBA), filled before every destructive edit.
_UNDO = {}
# Cached image signatures for auto-matching.
_SIG_CACHE = {}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def srgb_to_lin(c):
    c = np.clip(c, 0.0, 1.0)
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def lin_to_srgb(c):
    c = np.clip(c, 0.0, 1.0)
    return np.where(c <= 0.0031308, c * 12.92, 1.055 * np.power(c, 1.0 / 2.4) - 0.055)


LUM_W = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)


def get_pixels(img):
    w, h = img.size
    arr = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(arr)
    return arr.reshape(h, w, 4)


def set_pixels(img, arr):
    img.pixels.foreach_set(np.ascontiguousarray(arr, dtype=np.float32).ravel())
    img.update()


def props(context):
    return context.scene.wtss


def skin_image(t):
    return bpy.data.images.get(PREFIX + "SKIN_" + t.name)


def orig_image(t):
    return bpy.data.images.get(PREFIX + "ORIG_" + t.name)


def target_material(t):
    return bpy.data.materials.get(PREFIX + "MAT_" + t.name)


def find_target(p, name):
    for t in p.targets:
        if t.name == name:
            return t
    return None


def wtss_objects(scene, target_name=None):
    out = []
    for ob in scene.objects:
        if ob.type != 'MESH':
            continue
        tn = ob.get("wtss_target")
        if not tn:
            continue
        if target_name is None or tn == target_name:
            out.append(ob)
    return out


def ensure_object_mode(context):
    if context.mode != 'OBJECT' and context.view_layer.objects.active:
        bpy.ops.object.mode_set(mode='OBJECT')


def snapshot(t):
    img = skin_image(t)
    if img is not None:
        _UNDO[t.name] = np.round(get_pixels(img) * 255.0).astype(np.uint8)


def pack_safely(img):
    try:
        img.pack()
    except RuntimeError:
        pass


def _backup_candidates(tdir):
    tdir = os.path.normpath(tdir)
    base = os.path.basename(tdir)
    root = os.path.dirname(os.path.dirname(tdir))  # War Thunder folder (outside UserSkins)
    return [os.path.join(root, "WTSS_backups", base), os.path.join(tdir, "_wtss_backup")]


def _has_files(d):
    return os.path.isdir(d) and any(f.lower().endswith(TEX_EXT + (".blk",)) for f in os.listdir(d))


def _file_blank(path):
    """True if a file cannot be read or holds only zero bytes at the start.
    Cloud-sync folders (OneDrive, Google Drive...) can leave placeholders that
    have the right size but no content."""
    try:
        if os.path.getsize(path) == 0:
            return True
        with open(path, "rb") as fh:
            head = fh.read(65536)
        return not any(head)
    except OSError:
        return True


def blank_files(d):
    if not os.path.isdir(d):
        return []
    return sorted(f for f in os.listdir(d)
                  if f.lower().endswith(TEX_EXT + (".blk",)) and _file_blank(os.path.join(d, f)))


def find_backup(tdir):
    for d in _backup_candidates(tdir):
        if _has_files(d) and not blank_files(d):
            return d
    return None


def ensure_backup(tdir):
    """Copy the untouched template once, so exports into the template folder are reversible."""
    import shutil
    found = find_backup(tdir)
    if found:
        return found
    files = [f for f in os.listdir(tdir) if f.lower().endswith(TEX_EXT + (".blk",))]
    # a backup made from broken files earlier is replaced, not reused
    for d in _backup_candidates(tdir):
        try:
            os.makedirs(d, exist_ok=True)
            for f in files:
                shutil.copy2(os.path.join(tdir, f), os.path.join(d, f))
            return d
        except OSError:
            continue
    return tdir


# --------------------------------------------------------------------------
# .blk parsing / writing
# --------------------------------------------------------------------------

BLOCK_RE = re.compile(r"(replace_tex|set_tex)\s*\{([^{}]*)\}", re.S)


def _field(body, key):
    m = re.search(key + r'\s*:\s*t\s*=\s*"([^"]*)"', body)
    return m.group(1) if m else ""


def parse_blk(text):
    entries = []
    for m in BLOCK_RE.finditer(text):
        body = m.group(2)
        entries.append({
            "kind": m.group(1),
            "from": _field(body, "from"),
            "to": _field(body, "to"),
            "param": _field(body, "param"),
            "raw": m.group(0),
        })
    header = BLOCK_RE.sub("", text)
    header = "\n".join(l for l in header.splitlines() if l.strip())
    return header, entries


def is_part_albedo(entry):
    """Part albedo textures are replaced from '<part>_c*' patterns."""
    stem = entry["from"].rstrip("*").lower()
    return stem.endswith("_c") and not stem.endswith("_n")


# --------------------------------------------------------------------------
# Image matching
# --------------------------------------------------------------------------

def image_signature(img, n=32):
    key = img.name
    if key in _SIG_CACHE:
        return _SIG_CACHE[key]
    sig = None
    try:
        w, h = img.size
        if w >= n and h >= n:
            a = get_pixels(img)[..., :3]
            hh, ww = (h // n) * n, (w // n) * n
            a = a[:hh, :ww].reshape(n, hh // n, n, ww // n, 3).mean(axis=(1, 3))
            a = a - a.mean()
            s = a.std()
            if s > 1e-5:
                sig = (a / s).astype(np.float32)
    except Exception:
        sig = None
    _SIG_CACHE[key] = sig
    return sig


def _stems_of(pattern):
    """'type_90_body_c*' -> ['type_90_body_c', 'type_90_body'].
    Game-file exporters (WT 3D Scale Model Manager / Dagor Asset Explorer)
    drop the short texture-kind suffix when they name materials."""
    s = pattern.split("*")[0].lower().strip()
    if not s:
        return []
    out = [s]
    parts = s.split("_")
    if "tex" in parts[1:]:
        i = len(parts) - 1 - parts[::-1].index("tex")
        cut = parts[:i] + parts[i + 2 if i + 1 < len(parts) and len(parts[i + 1]) <= 2 else i + 1:]
        out.append("_".join(cut))
    elif len(parts) > 1 and len(parts[-1]) < 2:
        out.append("_".join(parts[:-1]))
    return [x for x in out if x]


_BL_SUFFIX = re.compile(r"\.\d{3,}$")


def name_match(names, targets):
    """Pick the template texture a material belongs to, by name.
    A material name that STARTS with the albedo name wins over one that only
    contains it; among equals the longest name wins, so 'type_90b_add' beats
    'type_90b' for 'type_90b_add_type_90b_add'."""
    best, best_score = None, 0
    for raw in names:
        name = _BL_SUFFIX.sub("", os.path.splitext(raw)[0] if raw.lower().endswith(TEX_EXT) else raw)
        name = name.lower().strip()
        if not name:
            continue
        for t in targets:
            for stem in _stems_of(t.from_pattern):
                if name == stem or name.startswith(stem + "_"):
                    score = 1000 + len(stem)
                elif re.search(r"(?<![a-z0-9])" + re.escape(stem) + r"(?![a-z0-9])", name):
                    score = len(stem)
                else:
                    continue
                if score > best_score:
                    best, best_score = t, score
    return best


_NORMAL_SUFFIX = re.compile(r"_(n|nm|norm|normal)$")


def material_albedo_stems(mat):
    """Colour-texture file stems a material uses (e.g. 'j_35_interior_c'),
    taken from its image nodes. Empty when the material has no images."""
    if mat is None or not mat.node_tree:
        return []
    linked, others = [], []
    for node in mat.node_tree.nodes:
        if node.type != 'TEX_IMAGE' or node.image is None:
            continue
        raw = os.path.basename(node.image.filepath) or node.image.name
        stem = _BL_SUFFIX.sub("", os.path.splitext(raw)[0]).lower().strip()
        if not stem or _NORMAL_SUFFIX.search(stem):
            continue
        to_base = any(l.to_socket.name == "Base Color" for out in node.outputs for l in out.links)
        (linked if to_base else others).append(stem)
    return linked or others


def texture_match(stems, targets):
    """Exact match of a material's colour texture against the template.
    'j_35_c' matches template 'j_35_c*'; 'j_35_interior_c' does not."""
    for stem in stems:
        for t in targets:
            if stem in _stems_of(t.from_pattern):
                return t
    return None


def material_texts(mat):
    out = [mat.name]
    if mat.node_tree:
        for node in mat.node_tree.nodes:
            if node.type == 'TEX_IMAGE' and node.image is not None:
                out.append(node.image.name)
                out.append(os.path.basename(node.image.filepath))
    return out


def compare(sig_a, sig_b):
    """Correlation of two signatures; also tries a vertical flip."""
    if sig_a is None or sig_b is None:
        return -1.0, False
    straight = float((sig_a * sig_b).mean())
    flipped = float((sig_a * sig_b[::-1]).mean())
    if flipped > straight:
        return flipped, True
    return straight, False


# --------------------------------------------------------------------------
# UV handling
# --------------------------------------------------------------------------

def source_uv_layers(me):
    return [u for u in me.uv_layers if u.name != UV_NAME]


def score_uv_layer(me, layer):
    """Albedo UVs span about one tile; detail/tiling UVs span many."""
    n = len(me.loops)
    if n == 0:
        return -1.0
    a = np.empty(n * 2, dtype=np.float32)
    layer.data.foreach_get("uv", a)
    a = a.reshape(n, 2)
    pu, pv = float(np.ptp(a[:, 0])), float(np.ptp(a[:, 1]))
    one_tile = 2.0 if (pu <= 1.05 and pv <= 1.05) else 0.0
    return one_tile + min(pu * pv, 1.0)


def wrap_uvs_per_face(me, a):
    """Shift every face by whole tiles so it lands in 0..1.
    Some exporters write V as -v (range -1..0); a texture repeats every tile,
    but baking only writes inside 0..1."""
    n = len(me.loops)
    a = a.reshape(n, 2)
    if len(me.polygons) == 0:
        return a.ravel()
    starts = np.empty(len(me.polygons), dtype=np.int64)
    totals = np.empty(len(me.polygons), dtype=np.int64)
    me.polygons.foreach_get("loop_start", starts)
    me.polygons.foreach_get("loop_total", totals)
    order = np.argsort(starts)
    starts, totals = starts[order], totals[order]
    sums = np.add.reduceat(a, starts, axis=0)
    centre = sums / totals[:, None]
    shift = np.floor(centre)
    a = a - np.repeat(shift, totals, axis=0)
    return a.astype(np.float32).ravel()


def build_wtss_uv(ob, src_index=None, flip=None):
    me = ob.data
    srcs = source_uv_layers(me)
    if not srcs:
        return False
    if src_index is None:
        src_index = int(ob.get("wtss_uv_src", -1))
        if src_index < 0 or src_index >= len(srcs):
            src_index = max(range(len(srcs)), key=lambda i: score_uv_layer(me, srcs[i]))
    src_index %= len(srcs)
    if flip is None:
        flip = bool(ob.get("wtss_uv_flip", False))
    src = srcs[src_index]
    n = len(me.loops)
    a = np.empty(n * 2, dtype=np.float32)
    src.data.foreach_get("uv", a)
    if flip:
        a = a.reshape(n, 2)
        a[:, 1] = 1.0 - a[:, 1]
        a = a.ravel()
    a = wrap_uvs_per_face(me, a)
    dst = me.uv_layers.get(UV_NAME) or me.uv_layers.new(name=UV_NAME)
    dst.data.foreach_set("uv", a)
    me.uv_layers.active = dst
    dst.active_render = True
    ob["wtss_uv_src"] = src_index
    ob["wtss_uv_flip"] = flip
    me.update()
    return True


# --------------------------------------------------------------------------
# Node setup
# --------------------------------------------------------------------------

def get_projector(include_orphan=False):
    """The projector object, only if it is in the current view layer.
    A deleted projector can linger in the file (the preview nodes still point
    at it); treat that one as missing unless include_orphan is set."""
    ob = bpy.data.objects.get(PROJECTOR_NAME)
    if ob is None or include_orphan:
        return ob
    try:
        vl = bpy.context.view_layer
    except AttributeError:
        vl = None
    if vl is not None and vl.objects.get(ob.name) is None:
        return None
    return ob


GROUP_VERSION = 2


def ensure_decal_group():
    ng = bpy.data.node_groups.get(GROUP_NAME)
    if ng is not None and ng.get("wtss_version", 1) >= GROUP_VERSION:
        return ng
    if ng is not None:  # file made with an older add-on: rebuild in place
        ng.name = GROUP_NAME + "_old"
        old = ng
        ng = _build_decal_group()
        old.user_remap(ng)
        bpy.data.node_groups.remove(old)
        return ng
    return _build_decal_group()


def _build_decal_group():
    ng = bpy.data.node_groups.new(GROUP_NAME, "ShaderNodeTree")
    ng["wtss_version"] = GROUP_VERSION
    itf = ng.interface
    itf.new_socket("Base", in_out='INPUT', socket_type='NodeSocketColor')
    itf.new_socket("Detail Source", in_out='INPUT', socket_type='NodeSocketColor')
    s = itf.new_socket("Mean Lum", in_out='INPUT', socket_type='NodeSocketFloat')
    s.default_value = 0.2
    itf.new_socket("Preview", in_out='OUTPUT', socket_type='NodeSocketColor')
    itf.new_socket("Decal Color", in_out='OUTPUT', socket_type='NodeSocketColor')
    itf.new_socket("Mask", in_out='OUTPUT', socket_type='NodeSocketFloat')

    N, L = ng.nodes, ng.links
    gi = N.new("NodeGroupInput"); gi.location = (-1400, 0)
    go = N.new("NodeGroupOutput"); go.location = (900, 0)

    def val(name, v, loc):
        n = N.new("ShaderNodeValue"); n.name = n.label = name
        n.outputs[0].default_value = v; n.location = loc
        return n

    def math(op, loc, a=None, b=None, c=None, name=None):
        n = N.new("ShaderNodeMath"); n.operation = op; n.location = loc
        if name:
            n.name = n.label = name
        for i, v in enumerate((a, b, c)):
            if v is None:
                continue
            if isinstance(v, bpy.types.NodeSocket):
                L.new(v, n.inputs[i])
            else:
                n.inputs[i].default_value = v
        return n

    enable = val("WTSS_ENABLE", 0.0, (-600, -700))
    opacity = val("WTSS_OPACITY", 1.0, (-600, -800))
    keep = val("WTSS_KEEP", 0.7, (-600, 500))
    fx = val("WTSS_FX", 1.0, (-1200, 300))
    fy = val("WTSS_FY", 1.0, (-1200, 200))

    tc = N.new("ShaderNodeTexCoord"); tc.name = "WTSS_COORD"; tc.location = (-1400, 400)
    sep = N.new("ShaderNodeSeparateXYZ"); sep.location = (-1200, 450)
    L.new(tc.outputs["Object"], sep.inputs[0])

    hx = math('MULTIPLY', (-1000, 350), fx.outputs[0], 0.5)
    hy = math('MULTIPLY', (-1000, 250), fy.outputs[0], 0.5)
    u = math('MULTIPLY_ADD', (-800, 450), sep.outputs[0], hx.outputs[0], 0.5)
    v = math('MULTIPLY_ADD', (-800, 350), sep.outputs[1], hy.outputs[0], 0.5)
    comb = N.new("ShaderNodeCombineXYZ"); comb.location = (-600, 400)
    L.new(u.outputs[0], comb.inputs[0]); L.new(v.outputs[0], comb.inputs[1])

    tex = N.new("ShaderNodeTexImage"); tex.name = "WTSS_DECAL_TEX"
    tex.extension = 'CLIP'; tex.location = (-400, 400)
    L.new(comb.outputs[0], tex.inputs[0])

    # depth: only |z| < 1 (local box of the projector)
    absz = math('ABSOLUTE', (-1000, -100), sep.outputs[2])
    zin = math('LESS_THAN', (-800, -100), absz.outputs[0], 1.0)

    # facing: geometric face normal vs projector +Z axis (True Normal ignores
    # smoothing and custom normals stored in imported files)
    axis = N.new("ShaderNodeCombineXYZ"); axis.name = "WTSS_AXIS"; axis.location = (-1000, -300)
    axis.inputs[2].default_value = 1.0
    geo = N.new("ShaderNodeNewGeometry"); geo.location = (-1000, -500)
    dot = N.new("ShaderNodeVectorMath"); dot.operation = 'DOT_PRODUCT'; dot.location = (-800, -350)
    L.new(geo.outputs["True Normal"], dot.inputs[0]); L.new(axis.outputs[0], dot.inputs[1])
    face = N.new("ShaderNodeMapRange"); face.interpolation_type = 'SMOOTHSTEP'
    face.location = (-600, -350)
    face.inputs["From Min"].default_value = 0.10
    face.inputs["From Max"].default_value = 0.35
    L.new(dot.outputs["Value"], face.inputs["Value"])

    m1 = math('MULTIPLY', (-200, -100), tex.outputs["Alpha"], zin.outputs[0])
    m2 = math('MULTIPLY', (0, -100), m1.outputs[0], face.outputs["Result"])
    m3 = math('MULTIPLY', (200, -100), m2.outputs[0], opacity.outputs[0])
    mask = math('MULTIPLY', (400, -100), m3.outputs[0], enable.outputs[0], name="WTSS_MASK")

    # keep-detail factor: mix(1, lum(detail)/meanLum, keep)
    bw = N.new("ShaderNodeRGBToBW"); bw.location = (-1000, 650)
    L.new(gi.outputs["Detail Source"], bw.inputs[0])
    ratio = math('DIVIDE', (-800, 650), bw.outputs[0], gi.outputs["Mean Lum"])
    ratio_c = math('MINIMUM', (-600, 650), ratio.outputs[0], 3.0)
    fac = N.new("ShaderNodeMix"); fac.data_type = 'FLOAT'; fac.location = (-400, 650)
    L.new(keep.outputs[0], fac.inputs[0])
    fac.inputs[2].default_value = 1.0
    L.new(ratio_c.outputs[0], fac.inputs[3])

    detailed = N.new("ShaderNodeMix"); detailed.data_type = 'RGBA'; detailed.blend_type = 'MULTIPLY'
    detailed.location = (0, 500)
    detailed.inputs[0].default_value = 1.0
    L.new(tex.outputs["Color"], detailed.inputs[6])
    L.new(fac.outputs[0], detailed.inputs[7])

    prev = N.new("ShaderNodeMix"); prev.data_type = 'RGBA'; prev.location = (600, 300)
    L.new(mask.outputs[0], prev.inputs[0])
    L.new(gi.outputs["Base"], prev.inputs[6])
    L.new(detailed.outputs[2], prev.inputs[7])

    L.new(prev.outputs[2], go.inputs["Preview"])
    L.new(tex.outputs["Color"], go.inputs["Decal Color"])
    L.new(mask.outputs[0], go.inputs["Mask"])
    return ng


def group_node(name):
    ng = ensure_decal_group()
    return ng.nodes.get(name)


def sync_group(scene):
    """Push projector / decal settings into the shared node group."""
    p = scene.wtss
    ng = ensure_decal_group()
    proj = get_projector()
    tex = ng.nodes["WTSS_DECAL_TEX"]
    img = p.decal_image
    if tex.image != img:
        tex.image = img
    ok = proj is not None and img is not None and p.show_preview

    def setv(node_name, v):
        sock = ng.nodes[node_name].outputs[0]
        if abs(sock.default_value - v) > 1e-6:
            sock.default_value = v

    setv("WTSS_ENABLE", 1.0 if ok else 0.0)
    setv("WTSS_OPACITY", p.decal_opacity)
    setv("WTSS_KEEP", p.decal_keep_detail)
    if img is not None and img.size[0] > 0 and img.size[1] > 0:
        w, h = img.size
        setv("WTSS_FX", max(1.0, h / w))
        setv("WTSS_FY", max(1.0, w / h))
    coord = ng.nodes["WTSS_COORD"]
    if coord.object != proj:
        coord.object = proj
    if proj is not None:
        z = proj.matrix_world.to_3x3().col[2].normalized()
        ax = ng.nodes["WTSS_AXIS"]
        for i in range(3):
            if abs(ax.inputs[i].default_value - z[i]) > 1e-5:
                ax.inputs[i].default_value = z[i]


def build_target_material(t):
    name = PREFIX + "MAT_" + t.name
    mat = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    if hasattr(mat, "use_nodes") and not mat.use_nodes:
        try:
            mat.use_nodes = True
        except Exception:
            pass
    nt = mat.node_tree
    nt.nodes.clear()
    N, L = nt.nodes, nt.links
    skin = N.new("ShaderNodeTexImage"); skin.name = "WTSS_SKIN"; skin.location = (-700, 200)
    skin.image = skin_image(t)
    orig = N.new("ShaderNodeTexImage"); orig.name = "WTSS_ORIG"; orig.location = (-700, -100)
    orig.image = orig_image(t)
    mean = N.new("ShaderNodeValue"); mean.name = "WTSS_MEAN"; mean.location = (-700, -350)
    mean.outputs[0].default_value = t.mean_lum
    grp = N.new("ShaderNodeGroup"); grp.node_tree = ensure_decal_group(); grp.location = (-400, 100)
    L.new(skin.outputs["Color"], grp.inputs["Base"])
    L.new(orig.outputs["Color"], grp.inputs["Detail Source"])
    L.new(mean.outputs[0], grp.inputs["Mean Lum"])
    bsdf = N.new("ShaderNodeBsdfPrincipled"); bsdf.name = "WTSS_BSDF"; bsdf.location = (200, 200)
    bsdf.inputs["Roughness"].default_value = 0.65
    # "Show Shared Areas" overlay: red tint where this texture is reused elsewhere
    sh = N.new("ShaderNodeTexImage"); sh.name = "WTSS_SHARED"; sh.location = (-400, 450)
    sh.interpolation = 'Closest'
    sh.image = bpy.data.images.get(PREFIX + "SHARED_" + t.name)
    show = N.new("ShaderNodeValue"); show.name = "WTSS_SHOW_SHARED"; show.location = (-400, 600)
    show.outputs[0].default_value = 0.0
    fac = N.new("ShaderNodeMath"); fac.operation = 'MULTIPLY'; fac.location = (-150, 500)
    L.new(sh.outputs["Color"], fac.inputs[0]); L.new(show.outputs[0], fac.inputs[1])
    fac2 = N.new("ShaderNodeMath"); fac2.operation = 'MULTIPLY'; fac2.location = (-150, 380)
    L.new(fac.outputs[0], fac2.inputs[0]); fac2.inputs[1].default_value = 0.6
    mix = N.new("ShaderNodeMix"); mix.data_type = 'RGBA'; mix.name = "WTSS_SHARED_MIX"
    mix.location = (0, 300)
    L.new(fac2.outputs[0], mix.inputs[0])
    L.new(grp.outputs["Preview"], mix.inputs[6])
    mix.inputs[7].default_value = (1.0, 0.05, 0.05, 1.0)
    L.new(mix.outputs[2], bsdf.inputs["Base Color"])
    ec = N.new("ShaderNodeEmission"); ec.name = "WTSS_EMIT_C"; ec.location = (-100, -200)
    L.new(grp.outputs["Decal Color"], ec.inputs["Color"])
    em = N.new("ShaderNodeEmission"); em.name = "WTSS_EMIT_M"; em.location = (-100, -350)
    L.new(grp.outputs["Mask"], em.inputs["Color"])
    bake = N.new("ShaderNodeTexImage"); bake.name = "WTSS_BAKE"; bake.location = (-100, -550)
    out = N.new("ShaderNodeOutputMaterial"); out.name = "WTSS_OUT"; out.location = (200, 200)
    L.new(bsdf.outputs[0], out.inputs["Surface"])
    nt.nodes.active = skin
    return mat


# --------------------------------------------------------------------------
# Shared texture areas. Game textures reuse the same pixels for several
# surfaces: mirrored left/right sides, every road wheel, repeated bolts.
# Paint there and it shows up on all of them.
# --------------------------------------------------------------------------

_SHARED = {}   # target name -> (signature, bool mask rows=v cols=u)


SHARED_DIST = 0.10   # metres: surfaces this far apart using one texel = reuse


def _target_triangles(scene, t):
    """UV triangles (n,3,2) and their world positions (n,3,3) for one texture."""
    tris, pos = [], []
    for ob in wtss_objects(scene, t.name):
        me = ob.data
        uvl = me.uv_layers.get(UV_NAME)
        if uvl is None:
            continue
        me.calc_loop_triangles()
        n = len(me.loop_triangles)
        if n == 0:
            continue
        loops = np.empty(n * 3, np.int64); me.loop_triangles.foreach_get("loops", loops)
        uv = np.empty(len(me.loops) * 2, np.float32); uvl.data.foreach_get("uv", uv)
        vidx = np.empty(len(me.loops), np.int64); me.loops.foreach_get("vertex_index", vidx)
        co = np.empty(len(me.vertices) * 3, np.float64); me.vertices.foreach_get("co", co)
        mw = np.array(ob.matrix_world)
        co = co.reshape(-1, 3) @ mw[:3, :3].T + mw[:3, 3]
        tris.append(uv.reshape(-1, 2)[loops].reshape(n, 3, 2))
        pos.append(co[vidx[loops]].reshape(n, 3, 3))
    if not tris:
        return np.zeros((0, 3, 2), np.float32), np.zeros((0, 3, 3))
    return np.concatenate(tris), np.concatenate(pos)


def _raster_shared(T, Q, rw, rh, dist):
    """Texels reached from surfaces more than `dist` apart in 3D. Samples only
    triangle interiors; tiny triangles of one surface landing in the same
    texel are close in 3D, so they do not count as reuse."""
    npx = rw * rh
    if len(T) == 0:
        return np.zeros((rh, rw), bool)
    P = T * np.array([rw, rh], np.float32)
    e1, e2 = P[:, 1] - P[:, 0], P[:, 2] - P[:, 0]
    area = np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]) / 2
    k = np.clip(np.ceil(np.sqrt(area * 4)).astype(np.int64) + 2, 2, 300)
    tid = np.arange(len(P), dtype=np.int64)
    lo = np.full((npx, 3), np.inf); hi = np.full((npx, 3), -np.inf)
    for kk in np.unique(k):
        sel = np.nonzero(k == kk)[0]
        a, b = np.meshgrid(np.arange(kk), np.arange(kk))
        m = a + b <= kk - 1
        w1 = (a[m] + 1 / 3) / kk; w2 = (b[m] + 1 / 3) / kk; w0 = 1 - w1 - w2
        step = max(1, int(3e6 // len(w0)))
        for s in range(0, len(sel), step):
            ss = sel[s:s + step]
            Ts, Qs = P[ss], Q[ss]
            X = Ts[:, 0, None, 0] * w0 + Ts[:, 1, None, 0] * w1 + Ts[:, 2, None, 0] * w2
            Y = Ts[:, 0, None, 1] * w0 + Ts[:, 1, None, 1] * w1 + Ts[:, 2, None, 1] * w2
            lin = (np.clip(Y.astype(np.int64), 0, rh - 1) * rw
                   + np.clip(X.astype(np.int64), 0, rw - 1))
            keys, first = np.unique((tid[ss, None] * npx + lin).ravel(), return_index=True)
            li = keys % npx
            r, c = np.divmod(first, len(w0))
            W = np.stack([w0[c], w1[c], w2[c]], 1)
            xyz = np.einsum("nk,nkd->nd", W, Qs[r])
            np.minimum.at(lo, li, xyz)
            np.maximum.at(hi, li, xyz)
    spread = np.linalg.norm(np.nan_to_num(hi - lo, nan=0.0, posinf=0.0, neginf=0.0), axis=1)
    return (spread > dist).reshape(rh, rw)


def shared_mask(scene, t):
    """Bool mask (rows = v, cols = u) of texels reused by surfaces far apart."""
    img = skin_image(t)
    w, h = img.size
    rw, rh = min(1024, w), min(1024, h)
    T, Q = _target_triangles(scene, t)
    sig = (len(T), float(T.sum()) if len(T) else 0.0, float(Q.sum()) if len(Q) else 0.0, rw, rh)
    hit = _SHARED.get(t.name)
    if hit is not None and hit[0] == sig:
        return hit[1]
    sh = _raster_shared(T, Q, rw, rh, SHARED_DIST)
    d = sh.copy()                       # grow by one texel to cover edge gaps
    d[1:] |= sh[:-1]; d[:-1] |= sh[1:]; d[:, 1:] |= sh[:, :-1]; d[:, :-1] |= sh[:, 1:]
    _SHARED[t.name] = (sig, d)
    return d


def upsample_mask(mask, w, h):
    rh, rw = mask.shape
    return mask[(np.arange(h) * rh // h)][:, (np.arange(w) * rw // w)]


def update_shared_overlay(scene):
    p = scene.wtss
    for t in p.targets:
        mat = target_material(t)
        if mat is None:
            continue
        if "WTSS_SHARED" not in mat.node_tree.nodes:
            build_target_material(t)
        nodes = mat.node_tree.nodes
        if p.show_shared:
            m = shared_mask(scene, t)
            rh, rw = m.shape
            nm = PREFIX + "SHARED_" + t.name
            im = bpy.data.images.get(nm)
            if im is None or tuple(im.size) != (rw, rh):
                if im is not None:
                    bpy.data.images.remove(im)
                im = bpy.data.images.new(nm, rw, rh, alpha=False, float_buffer=False)
                im.colorspace_settings.name = 'Non-Color'
            px = np.zeros((rh, rw, 4), np.float32)
            px[..., 0] = px[..., 1] = px[..., 2] = m
            px[..., 3] = 1.0
            set_pixels(im, px)
            pack_safely(im)
            nodes["WTSS_SHARED"].image = im
        nodes["WTSS_SHOW_SHARED"].outputs[0].default_value = 1.0 if p.show_shared else 0.0


def _shared_update(self, context):
    update_shared_overlay(context.scene)


PATTERN_PRESETS = {
    # name: (colours sRGB, shares)
    'PLA_OCEAN': ([(0.56, 0.72, 0.86), (0.31, 0.53, 0.76), (0.15, 0.20, 0.38), (0.84, 0.89, 0.93)],
                  [0.38, 0.27, 0.20, 0.15]),
    'PLA_WOODLAND': ([(0.40, 0.43, 0.30), (0.27, 0.33, 0.21), (0.56, 0.48, 0.34), (0.14, 0.14, 0.12)],
                     [0.35, 0.30, 0.20, 0.15]),
    'PLA_DESERT': ([(0.78, 0.68, 0.50), (0.88, 0.81, 0.64), (0.56, 0.44, 0.31), (0.50, 0.48, 0.36)],
                   [0.40, 0.25, 0.20, 0.15]),
    'URBAN': ([(0.62, 0.63, 0.65), (0.80, 0.81, 0.83), (0.40, 0.41, 0.43), (0.17, 0.17, 0.18)],
              [0.35, 0.25, 0.25, 0.15]),
    'WINTER': ([(0.92, 0.93, 0.94), (0.70, 0.72, 0.74), (0.42, 0.44, 0.46), (0.20, 0.21, 0.22)],
               [0.55, 0.20, 0.15, 0.10]),
}


def _preset_update(self, context):
    pr = PATTERN_PRESETS.get(self.pattern_preset)
    if pr is None:
        return
    cols, _ = pr
    for i, c in enumerate(cols):
        setattr(self, f"pattern_c{i + 1}", c)
    self.pattern_count = len(cols)


def material_output_to(mat, node_name):
    nt = mat.node_tree
    out = nt.nodes["WTSS_OUT"]
    for l in list(out.inputs["Surface"].links):
        nt.links.remove(l)
    nt.links.new(nt.nodes[node_name].outputs[0], out.inputs["Surface"])


def assign_object(ob, t, flip=None):
    mat = target_material(t) or build_target_material(t)
    me = ob.data
    if "wtss_orig_mats" not in ob:
        olds = [m for m in me.materials if m is not None and not m.name.startswith(PREFIX)]
        ob["wtss_orig_mats"] = [m.name for m in olds]
        for m in olds:
            m.use_fake_user = True          # keep it in the file so Unassign can restore it
    ob.pop("wtss_excluded", None)
    if len(me.materials) == 0:
        me.materials.append(mat)
    else:
        for i in range(len(me.materials)):
            me.materials[i] = mat
    ob["wtss_target"] = t.name
    build_wtss_uv(ob, flip=flip)


# --------------------------------------------------------------------------
# Property groups
# --------------------------------------------------------------------------

class WTSS_Target(bpy.types.PropertyGroup):
    name: StringProperty()
    file_name: StringProperty(description="Texture file name in the template folder")
    from_pattern: StringProperty(description="Game texture pattern replaced by this file")
    enabled: BoolProperty(name="Export", default=True,
                          description="Include this texture when exporting")
    mean_lum: FloatProperty(default=0.2)


def _decal_update(self, context):
    sync_group(context.scene)


def _target_items(self, context):
    p = context.scene.wtss
    items = [(t.name, t.name, t.file_name) for t in p.targets]
    return items or [("NONE", "(load a template first)", "")]


class WTSS_Props(bpy.types.PropertyGroup):
    template_dir: StringProperty(
        name="Template Folder", subtype='DIR_PATH',
        description="UserSkins folder created by the in-game 'create camouflage example' button")
    output_dir: StringProperty(
        name="Export Folder", subtype='DIR_PATH',
        description="Where to write the finished skin. Empty = the template folder")
    min_verts: IntProperty(name="Min Vertices", default=24, min=0,
                           description="Meshes with fewer vertices are treated as billboards/effects")
    match_threshold: FloatProperty(name="Match Threshold", default=0.85, min=0.0, max=1.0)
    targets: CollectionProperty(type=WTSS_Target)
    target_index: IntProperty()
    base_color: FloatVectorProperty(name="Base Color", subtype='COLOR_GAMMA', size=3,
                                    min=0.0, max=1.0, default=(0.92, 0.92, 0.94))
    detail_strength: FloatProperty(name="Keep Detail", default=0.8, min=0.0, max=1.0,
                                   description="How much of the original panel lines/dirt to keep")
    base_mode: EnumProperty(name="Base", items=[
        ('SOLID', "Solid", "One colour over the whole vehicle"),
        ('PATTERN', "Pattern", "Camouflage pattern (digital, blotch, splinter, tiger)")],
        default='SOLID')
    pattern_kind: EnumProperty(name="Pattern", items=[
        ('DIGITAL', "Digital", "Pixel camo made of square blocks (PLA, MARPAT style)"),
        ('BLOTCH', "Blotch", "Soft organic patches (woodland style)"),
        ('SPLINTER', "Splinter", "Sharp angular patches"),
        ('TIGER', "Tiger Stripes", "Wavy stripes")], default='DIGITAL')
    pattern_preset: EnumProperty(name="Colours", items=[
        ('PLA_OCEAN', "PLA Ocean Digital", "Blue naval digital camo"),
        ('PLA_WOODLAND', "PLA Woodland Digital", "Green / brown / black"),
        ('PLA_DESERT', "PLA Desert Digital", "Tan and brown"),
        ('URBAN', "Urban Grey", "Greys"),
        ('WINTER', "Winter", "White with greys"),
        ('CUSTOM', "Custom", "Pick your own colours below")],
        default='PLA_OCEAN', update=_preset_update)
    pattern_c1: FloatVectorProperty(name="Colour 1", subtype='COLOR_GAMMA', size=3, min=0.0,
                                    max=1.0, default=(0.56, 0.72, 0.86))
    pattern_c2: FloatVectorProperty(name="Colour 2", subtype='COLOR_GAMMA', size=3, min=0.0,
                                    max=1.0, default=(0.31, 0.53, 0.76))
    pattern_c3: FloatVectorProperty(name="Colour 3", subtype='COLOR_GAMMA', size=3, min=0.0,
                                    max=1.0, default=(0.15, 0.20, 0.38))
    pattern_c4: FloatVectorProperty(name="Colour 4", subtype='COLOR_GAMMA', size=3, min=0.0,
                                    max=1.0, default=(0.84, 0.89, 0.93))
    pattern_count: IntProperty(name="Colours", default=4, min=2, max=4)
    pattern_scale: FloatProperty(name="Pixel / Detail Size", default=0.12, min=0.02, max=2.0,
                                 unit='LENGTH',
                                 description="Size of one digital pixel, or of the pattern detail")
    pattern_seed: IntProperty(name="Variation", default=1, min=0,
                              description="Change to get a different layout")
    recolor_scope: EnumProperty(name="Apply To", items=[
        ('SELECTED', "Selected parts", "Only textures used by selected objects"),
        ('ALL', "All textures", "Every enabled texture")], default='ALL')
    decal_image: PointerProperty(name="Decal Image", type=bpy.types.Image, update=_decal_update)
    decal_opacity: FloatProperty(name="Opacity", default=1.0, min=0.0, max=1.0, update=_decal_update)
    decal_keep_detail: FloatProperty(name="Keep Detail", default=0.6, min=0.0, max=1.0,
                                     update=_decal_update,
                                     description="Let panel lines/dirt show through the decal")
    show_preview: BoolProperty(name="Live Preview", default=True, update=_decal_update)
    shape_kind: EnumProperty(name="Shape", items=[
        ('RECT', "Rectangle", "Rectangle / bar (use Corner for rounded)"),
        ('ELLIPSE', "Circle / Ellipse", "Circle, or ellipse when Width:Height is not 1"),
        ('TRIANGLE', "Triangle", "Triangle pointing up"),
        ('CHEVRON', "Chevron", "V-shaped chevron pointing up"),
        ('ARROW', "Arrow", "Arrow pointing right"),
        ('STAR', "Star", "Five-pointed star"),
        ('DIAMOND', "Diamond", "Rhombus"),
        ('STRIPES', "Diagonal Stripes", "Hazard-style stripes using both colours")],
        default='RECT')
    shape_color: FloatVectorProperty(name="Color", subtype='COLOR_GAMMA', size=4, min=0.0, max=1.0,
                                     default=(0.85, 0.15, 0.45, 1.0))
    shape_color2: FloatVectorProperty(name="Second Color", subtype='COLOR_GAMMA', size=4,
                                      min=0.0, max=1.0, default=(1.0, 1.0, 1.0, 0.0),
                                      description="Stripes only. Alpha 0 = see-through gaps")
    shape_aspect: FloatProperty(name="Width : Height", default=1.0, min=0.05, max=20.0,
                                description="Proportions of the shape image (4 = a long bar)")
    shape_outline: BoolProperty(name="Outline Only", default=False)
    shape_thickness: FloatProperty(name="Thickness", default=0.2, min=0.01, max=0.5,
                                   description="Outline / chevron / arrow thickness, as a share "
                                               "of the shorter side")
    shape_corner: FloatProperty(name="Corner", default=0.0, min=0.0, max=0.5,
                                description="Rounded corners (rectangle and stripes)")
    shape_count: IntProperty(name="Stripes", default=6, min=2, max=60)
    show_shared: BoolProperty(
        name="Show Shared Areas", default=False, update=_shared_update,
        description="Tint red the areas whose texture is reused by another surface "
                    "(mirrored side, every road wheel). Art painted there appears on all of them")
    protect_shared: BoolProperty(
        name="Protect Shared Areas", default=False,
        description="Apply Decal paints only areas used by a single surface, so the art "
                    "shows on one side only (it gets cut off where the texture is shared)")
    apply_scope: EnumProperty(name="Apply To", items=[
        ('ALL', "All parts", "Every part inside the projector box"),
        ('SELECTED', "Selected parts", "Only selected objects")], default='ALL')
    bake_margin: IntProperty(name="Bake Margin", default=2, min=0, max=16)
    target_enum: EnumProperty(name="Texture", items=_target_items)


# --------------------------------------------------------------------------
# Operators
# --------------------------------------------------------------------------

class WTSS_OT_cleanup(bpy.types.Operator):
    bl_idname = "wtss.cleanup"
    bl_label = "Clean Up Rip"
    bl_description = ("Delete billboards, effects and the flat screen-space copies "
                      "that Ninja Ripper adds (Ctrl+Z to undo)")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ensure_object_mode(context)
        p = props(context)
        small = flat = 0
        doomed = []
        for ob in list(context.scene.objects):
            if ob.type != 'MESH' or ob.name == PROJECTOR_NAME:
                continue
            nv = len(ob.data.vertices)
            if nv < p.min_verts or len(ob.data.polygons) == 0:
                doomed.append(ob); small += 1
                continue
            d = sorted(ob.dimensions)
            if d[2] > 0 and d[0] < d[2] * 1e-3 and nv > 200:
                doomed.append(ob); flat += 1
        for ob in doomed:
            bpy.data.objects.remove(ob, do_unlink=True)
        self.report({'INFO'}, f"Removed {small} small/effect meshes and {flat} flat copies")
        return {'FINISHED'}


class WTSS_OT_fix_normals(bpy.types.Operator):
    bl_idname = "wtss.fix_normals"
    bl_label = "Fix Normals"
    bl_description = ("Make every face point outwards. Needed when a decal shows in the "
                      "preview but Apply paints nothing")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        import bmesh
        ensure_object_mode(context)
        n = 0
        for ob in context.scene.objects:
            if ob.type != 'MESH' or ob.name == PROJECTOR_NAME:
                continue
            bm = bmesh.new()
            bm.from_mesh(ob.data)
            bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
            bm.to_mesh(ob.data)
            bm.free()
            ob.data.update()
            n += 1
        self.report({'INFO'}, f"Recalculated normals on {n} objects")
        return {'FINISHED'}


class WTSS_OT_load_template(bpy.types.Operator):
    bl_idname = "wtss.load_template"
    bl_label = "Load Template"
    bl_description = "Read the .blk and textures from the template folder"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        p = props(context)
        folder = bpy.path.abspath(p.template_dir)
        if not os.path.isdir(folder):
            self.report({'ERROR'}, "Template folder not found")
            return {'CANCELLED'}
        bad = blank_files(folder)
        if bad and find_backup(folder) is None:
            names = ", ".join(bad[:4]) + (" ..." if len(bad) > 4 else "")
            self.report({'ERROR'}, f"These files are empty or unreadable: {names}. Usually a cloud "
                                   "folder (OneDrive...) that has not downloaded them. Recreate the "
                                   "template in game and load it from War Thunder\\UserSkins")
            return {'CANCELLED'}
        backup = ensure_backup(folder)
        files = sorted(os.listdir(backup))
        blks = [f for f in files if f.lower().endswith(".blk")]
        texs = {f.lower(): f for f in files if f.lower().endswith(TEX_EXT)}
        wanted = []  # (file, from_pattern)
        if blks:
            with open(os.path.join(backup, blks[0]), encoding="utf-8", errors="replace") as fh:
                _, entries = parse_blk(fh.read())
            for e in entries:
                if is_part_albedo(e) and e["to"].lower() in texs:
                    wanted.append((texs[e["to"].lower()], e["from"]))
        if not wanted:  # fallback: every texture that is not a normal map
            for f in texs.values():
                stem = os.path.splitext(f)[0]
                if stem.lower().endswith("_n") or "camo" in stem.lower():
                    continue
                wanted.append((f, stem + "_c*"))
        if not wanted:
            self.report({'ERROR'}, "No part textures found in that folder")
            return {'CANCELLED'}

        p.targets.clear()
        for f, pat in wanted:
            stem = os.path.splitext(f)[0]
            for kind in ("SKIN", "ORIG"):
                # ORIG always comes from the untouched backup; SKIN resumes from
                # whatever is in the template folder now (earlier exports included).
                path = os.path.join(backup if kind == "ORIG" else folder, f)
                if not os.path.isfile(path):
                    path = os.path.join(backup, f)
                nm = PREFIX + kind + "_" + stem
                old = bpy.data.images.get(nm)
                if old is not None:
                    bpy.data.images.remove(old)
                if kind == "SKIN" and _file_blank(path):
                    path = os.path.join(backup, f)     # template copy broken: use the backup
                img = bpy.data.images.load(path, check_existing=False)
                img.name = nm
                img.alpha_mode = 'CHANNEL_PACKED'
                if img.size[0] == 0 or not img.has_data:
                    bpy.data.images.remove(img)
                    self.report({'ERROR'}, f"Blender cannot read {f}. Recreate the template in "
                                           "game, or open the file once to check it is not empty")
                    return {'CANCELLED'}
                pack_safely(img)
                _SIG_CACHE.pop(nm, None)
            t = p.targets.add()
            t.name, t.file_name, t.from_pattern = stem, f, pat
            orig = orig_image(t)
            lin = srgb_to_lin(get_pixels(orig)[..., :3])
            lum = lin @ LUM_W
            valid = lum[lum > 0.005]
            t.mean_lum = float(np.median(valid)) if valid.size else 0.2
            mat = build_target_material(t)
            mat.node_tree.nodes["WTSS_MEAN"].outputs[0].default_value = t.mean_lum
        sync_group(context.scene)
        self.report({'INFO'}, f"Loaded {len(p.targets)} textures: "
                              + ", ".join(t.name for t in p.targets)
                              + f" | original backup: {backup}")
        return {'FINISHED'}


# --------------------------------------------------------------------------
# Seam matching: for exports whose materials carry no texture names
# (e.g. 'unknown_0'). Where a UV seam cuts the model, the two sides of the
# cut sit at different UV spots, but the right texture shows the same paint
# on both. Compare that against random spots at the same UV distance.
# --------------------------------------------------------------------------

# Tuned on Type 90 (B): every correct match had margin >= 0.22, every wrong
# guess (headlight glass, smooth barrel) <= 0.16.
SEAM_MAX_SCORE = 0.75     # best texture must be clearly continuous across seams
SEAM_MIN_MARGIN = 0.20    # ...and clearly better than the runner-up
# Only materials that carry no real name are guessed by seams; a named material
# that is not in the template (glass, nets, tracks) is simply not part of the skin.
GENERIC_MAT = re.compile(r"^(unknown|error|none)(_.*)?$|^material$|^default", re.I)
_SMALL_TEX = {}


def _small_texture(t, res=512):
    key = (t.name, res)
    if key not in _SMALL_TEX:
        a = get_pixels(orig_image(t))[..., :3]
        h, w = a.shape[:2]
        f, g = max(1, w // res), max(1, h // res)
        _SMALL_TEX[key] = a[:h // g * g, :w // f * f].reshape(h // g, g, w // f, f, 3).mean((1, 3))
    return _SMALL_TEX[key]


def _sample(b, P):
    h, w = b.shape[:2]
    P = np.mod(P, 1.0)
    return b[np.clip((P[:, 1] * h).astype(np.int64), 0, h - 1),
             np.clip((P[:, 0] * w).astype(np.int64), 0, w - 1)]


def seam_pairs(ob):
    """UV sample pairs on both sides of every UV seam of a mesh, grouped by
    material name. Uses the raw source UV, wrapped per face into 0..1."""
    me = ob.data
    srcs = source_uv_layers(me)
    if not srcs or len(me.polygons) == 0:
        return {}
    src = max(srcs, key=lambda l: score_uv_layer(me, l))
    nl, npoly = len(me.loops), len(me.polygons)
    uv = np.empty(nl * 2, np.float32); src.data.foreach_get("uv", uv)
    uv = wrap_uvs_per_face(me, uv).reshape(nl, 2)
    vidx = np.empty(nl, np.int64); me.loops.foreach_get("vertex_index", vidx)
    co = np.empty(len(me.vertices) * 3, np.float64); me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3)
    pid = np.unique(np.round(co * 1e4).astype(np.int64), axis=0, return_inverse=True)[1].ravel()
    starts = np.empty(npoly, np.int64); me.polygons.foreach_get("loop_start", starts)
    totals = np.empty(npoly, np.int64); me.polygons.foreach_get("loop_total", totals)
    mats = np.empty(npoly, np.int64); me.polygons.foreach_get("material_index", mats)
    poly_of = np.repeat(np.arange(npoly), totals)
    k = np.arange(nl) - np.repeat(starts, totals)
    nxt = np.repeat(starts, totals) + (k + 1) % np.repeat(totals, totals)
    a, b = pid[vidx], pid[vidx[nxt]]
    ua, ub = uv, uv[nxt]
    swap = a > b
    a2, b2 = np.where(swap, b, a), np.where(swap, a, b)
    ua2 = np.where(swap[:, None], ub, ua); ub2 = np.where(swap[:, None], ua, ub)
    order = np.lexsort((b2, a2))
    a2, b2, ua2, ub2, pp = a2[order], b2[order], ua2[order], ub2[order], poly_of[order]
    same = (a2[1:] == a2[:-1]) & (b2[1:] == b2[:-1]) & (pp[1:] != pp[:-1])
    i = np.nonzero(same)[0]
    moved = (np.abs(ua2[i] - ua2[i + 1]).max(1) > 2e-3) | (np.abs(ub2[i] - ub2[i + 1]).max(1) > 2e-3)
    i = i[moved]
    out = {}
    names = [(_BL_SUFFIX.sub("", s.material.name) if s.material else None) for s in ob.material_slots]
    for t in (0.3, 0.5, 0.7):
        p1 = ua2[i] + t * (ub2[i] - ua2[i])
        p2 = ua2[i + 1] + t * (ub2[i + 1] - ua2[i + 1])
        mi = mats[pp[i]]
        for m in np.unique(mi):
            if m >= len(names) or names[m] is None or names[m].startswith(PREFIX):
                continue
            sel = mi == m
            l1, l2 = out.setdefault(names[m], ([], []))
            l1.append(p1[sel]); l2.append(p2[sel])
    return {k: (np.concatenate(v[0]), np.concatenate(v[1])) for k, v in out.items()}


def seam_score(b, P1, P2):
    c1, c2 = _sample(b, P1), _sample(b, P2)
    d = np.abs(c1 - c2).mean(1)
    D = P2 - P1
    keep = np.linalg.norm(D, axis=1) > 2.0 / b.shape[0]
    if keep.sum() < 20:
        return None
    rng = np.random.default_rng(1)
    base = 0.0
    for _ in range(4):
        th = rng.uniform(0, 2 * np.pi, len(D))
        R = np.stack([D[:, 0] * np.cos(th) - D[:, 1] * np.sin(th),
                      D[:, 0] * np.sin(th) + D[:, 1] * np.cos(th)], 1)
        base = base + np.abs(c1 - _sample(b, P1 + R)).mean(1) / 4.0
    return float(d[keep].mean() / (base[keep].mean() + 1e-6))


def seam_match(objects, targets):
    """Return ({material name: target}, {material name: [(score, target name), ...]})."""
    pairs = {}
    for ob in objects:
        for m, (p1, p2) in seam_pairs(ob).items():
            l = pairs.setdefault(m, ([], []))
            l[0].append(p1); l[1].append(p2)
    result, scores = {}, {}
    for m, (l1, l2) in pairs.items():
        P1, P2 = np.concatenate(l1), np.concatenate(l2)
        if len(P1) < 30:
            continue
        rng = np.random.default_rng(0)
        if len(P1) > 60000:
            pick = rng.choice(len(P1), 60000, replace=False)
            P1, P2 = P1[pick], P2[pick]
        sc = []
        for t in targets:
            s = seam_score(_small_texture(t), P1, P2)
            if s is not None:
                sc.append((s, t.name))
        sc.sort()
        scores[m] = sc
        if len(sc) >= 2 and sc[0][0] <= SEAM_MAX_SCORE and sc[1][0] - sc[0][0] >= SEAM_MIN_MARGIN:
            result[m] = sc[0][1]
        elif len(sc) == 1 and sc[0][0] <= SEAM_MAX_SCORE - SEAM_MIN_MARGIN:
            result[m] = sc[0][1]
    return result, scores


def split_multi_material(context):
    """An imported part can use several textures (hull + add-on armour).
    Split such objects so each piece maps to exactly one skin texture."""
    multi = []
    for ob in context.scene.objects:
        if ob.type != 'MESH' or ob.get("wtss_target") or ob.name == PROJECTOR_NAME:
            continue
        mats = {s.material.name for s in ob.material_slots if s.material is not None}
        if len(mats) > 1:
            multi.append(ob)
    if not multi:
        return 0
    view_layer = context.view_layer
    for o in context.selected_objects:
        o.select_set(False)
    n = 0
    for ob in multi:
        if not ob.visible_get():
            continue
        view_layer.objects.active = ob
        ob.select_set(True)
        try:
            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.mesh.select_all(action='SELECT')
            bpy.ops.mesh.separate(type='MATERIAL')
            n += 1
        except RuntimeError:
            pass
        finally:
            if context.mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
        for o in context.selected_objects:
            o.select_set(False)
    return n


class WTSS_OT_auto_match(bpy.types.Operator):
    bl_idname = "wtss.auto_match"
    bl_label = "Auto-Match Textures"
    bl_description = ("Link each part to its template texture (by material name, or by "
                      "comparing ripped textures) and switch it to the editable skin material")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ensure_object_mode(context)
        p = props(context)
        if not p.targets:
            self.report({'ERROR'}, "Load a template first")
            return {'CANCELLED'}
        split = split_multi_material(context)
        tsigs = None
        mat_cache = {}
        matched = by_name = unmatched = 0
        missed_names = {}
        left = []
        _SMALL_TEX.clear()
        for ob in list(context.scene.objects):
            if (ob.type != 'MESH' or ob.get("wtss_target") or ob.get("wtss_excluded")
                    or ob.name == PROJECTOR_NAME):
                continue
            # 1) by texture file, then by name: OBJ exported straight from game files
            hit = None
            known_other = False        # uses a named game texture that is not in the template
            for slot in ob.material_slots:
                mat = slot.material
                if mat is None or mat.name.startswith(PREFIX):
                    continue
                stems = material_albedo_stems(mat)
                if stems:
                    hit = texture_match(stems, p.targets)
                    if hit is None and any(s.endswith("_c") for s in stems):
                        known_other = True     # e.g. j_35_interior_c: cockpit, not skin
                        missed_names[_BL_SUFFIX.sub("", mat.name)] = True
                        continue
                if hit is None and not stems:
                    hit = name_match(material_texts(mat), p.targets)
                if hit is not None:
                    break
                missed_names[_BL_SUFFIX.sub("", mat.name)] = True
            if hit is not None:
                assign_object(ob, hit, flip=False)
                matched += 1
                by_name += 1
                continue
            if known_other:
                unmatched += 1
                continue
            # 2) by picture: for rips whose texture names are hashes
            if tsigs is None:
                tsigs = [(t, image_signature(orig_image(t))) for t in p.targets]
            best = (-1.0, None, False)
            for slot in ob.material_slots:
                mat = slot.material
                if mat is None or mat.name.startswith(PREFIX) or not mat.node_tree:
                    continue
                if mat.name not in mat_cache:
                    mb = (-1.0, None, False)
                    for node in mat.node_tree.nodes:
                        if node.type != 'TEX_IMAGE' or node.image is None:
                            continue
                        sig = image_signature(node.image)
                        for t, ts in tsigs:
                            score, flip = compare(ts, sig)
                            if score > mb[0]:
                                mb = (score, t.name, flip)
                    mat_cache[mat.name] = mb
                if mat_cache[mat.name][0] > best[0]:
                    best = mat_cache[mat.name]
            if best[1] is not None and best[0] >= p.match_threshold:
                assign_object(ob, find_target(p, best[1]), flip=best[2])
                matched += 1
            else:
                left.append(ob)
        # 3) by seams: materials with no texture name and no picture
        by_seam = 0
        generic = []
        for ob in left:
            ms = [_BL_SUFFIX.sub("", s.material.name) for s in ob.material_slots if s.material]
            if ms and all(GENERIC_MAT.match(m) for m in ms):
                generic.append(ob)
            else:
                unmatched += 1
        left = generic
        if left:
            mapping, scores = seam_match(left, list(p.targets))
            for m, sc in sorted(scores.items()):
                top = ", ".join(f"{n} {s:.2f}" for s, n in sc[:3])
                print(f"[WT Skin Studio] seam scores {m}: {top} -> {mapping.get(m, 'no match')}")
            for ob in left:
                ms = {_BL_SUFFIX.sub("", s.material.name) for s in ob.material_slots if s.material}
                hits = {mapping[m] for m in ms if m in mapping}
                if len(hits) == 1:
                    assign_object(ob, find_target(p, hits.pop()), flip=False)
                    matched += 1
                    by_seam += 1
                    for m in ms:
                        missed_names.pop(m, None)
                else:
                    unmatched += 1
        names = sorted(missed_names)
        print("[WT Skin Studio] template names:",
              ", ".join(s for t in p.targets for s in _stems_of(t.from_pattern)))
        print("[WT Skin Studio] unmatched material names:", ", ".join(names) or "(none)")
        sample = ", ".join(names[:6]) + (" ..." if len(names) > 6 else "")
        msg = (f"Matched {matched} objects ({by_name} by name, {by_seam} by seams), "
               f"{unmatched} left unchanged"
               + (f", split {split} multi-material objects" if split else ""))
        if matched == 0:
            self.report({'WARNING'}, msg + f". Material names seen: {sample or '(no materials)'}")
        else:
            self.report({'INFO'}, msg + " (tracks, glass, details...)")
        return {'FINISHED'}


class WTSS_OT_assign(bpy.types.Operator):
    bl_idname = "wtss.assign"
    bl_label = "Assign Texture to Selected"
    bl_description = "Manually link the selected objects to one template texture"
    bl_options = {'REGISTER', 'UNDO'}

    target: EnumProperty(name="Texture", items=_target_items)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        ensure_object_mode(context)
        t = find_target(props(context), self.target)
        if t is None:
            self.report({'ERROR'}, "Load a template first")
            return {'CANCELLED'}
        n = 0
        for ob in context.selected_objects:
            if ob.type == 'MESH' and ob.name != PROJECTOR_NAME:
                assign_object(ob, t)
                n += 1
        self.report({'INFO'}, f"Assigned {t.name} to {n} objects")
        return {'FINISHED'}


def unassign_object(ob):
    """Undo assign_object: original materials back, no longer part of the skin."""
    me = ob.data
    names = list(ob.get("wtss_orig_mats", []))
    mats = [bpy.data.materials.get(n) for n in names]
    mats = [m for m in mats if m is not None]
    if not mats:
        grey = bpy.data.materials.get(PREFIX + "Excluded")
        if grey is None:
            grey = bpy.data.materials.new(PREFIX + "Excluded")
            grey.diffuse_color = (0.25, 0.25, 0.25, 1.0)
            try:
                bsdf = grey.node_tree.nodes.get("Principled BSDF")
                if bsdf is not None:
                    bsdf.inputs["Base Color"].default_value = (0.25, 0.25, 0.25, 1.0)
            except AttributeError:
                pass
        mats = [grey]
    for i in range(len(me.materials)):
        me.materials[i] = mats[min(i, len(mats) - 1)]
    for key in ("wtss_target", "wtss_orig_mats"):
        ob.pop(key, None)


class WTSS_OT_exclude(bpy.types.Operator):
    bl_idname = "wtss.exclude"
    bl_label = "Exclude Selected"
    bl_description = ("Take the selected parts out of the skin (cockpit, glass, weapons...). "
                      "They get their original material back, decals and patterns skip them, "
                      "and Auto-Match leaves them alone")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ensure_object_mode(context)
        n = 0
        for ob in context.selected_objects:
            if ob.type != 'MESH' or ob.name == PROJECTOR_NAME:
                continue
            if ob.get("wtss_target"):
                unassign_object(ob)
            ob["wtss_excluded"] = True
            n += 1
        self.report({'INFO'}, f"Excluded {n} objects from the skin")
        return {'FINISHED'}


class WTSS_OT_reset_match(bpy.types.Operator):
    bl_idname = "wtss.reset_match"
    bl_label = "Reset Matching"
    bl_description = ("Unlink every part from the skin (original materials back) so you can run "
                      "Auto-Match again. Painted textures are kept")
    bl_options = {'REGISTER', 'UNDO'}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        ensure_object_mode(context)
        n = lost = 0
        for ob in context.scene.objects:
            if ob.type != 'MESH':
                continue
            ob.pop("wtss_excluded", None)
            if ob.get("wtss_target"):
                if not ob.get("wtss_orig_mats"):
                    lost += 1
                unassign_object(ob)
                n += 1
        if lost:
            self.report({'WARNING'}, f"Reset {n} objects. {lost} were matched by an older add-on "
                                     "version and lost their original material: re-import the "
                                     "model for a clean Auto-Match")
        else:
            self.report({'INFO'}, f"Reset {n} objects; run Auto-Match again")
        return {'FINISHED'}


class WTSS_OT_cycle_uv(bpy.types.Operator):
    bl_idname = "wtss.cycle_uv"
    bl_label = "Next UV Map"
    bl_description = "Try the next UV map on the selected objects (use when the texture looks scrambled)"
    bl_options = {'REGISTER', 'UNDO'}

    flip_only: BoolProperty(default=False)

    def execute(self, context):
        ensure_object_mode(context)
        n = 0
        for ob in context.selected_objects:
            if ob.type != 'MESH' or not ob.get("wtss_target"):
                continue
            if self.flip_only:
                build_wtss_uv(ob, src_index=int(ob.get("wtss_uv_src", 0)),
                              flip=not bool(ob.get("wtss_uv_flip", False)))
            else:
                build_wtss_uv(ob, src_index=int(ob.get("wtss_uv_src", 0)) + 1)
            n += 1
        if n == 0:
            self.report({'WARNING'}, "Select parts that already use a WT skin texture")
            return {'CANCELLED'}
        ob = context.selected_objects[0]
        srcs = source_uv_layers(ob.data) if ob.type == 'MESH' else []
        if srcs:
            i = int(ob.get("wtss_uv_src", 0))
            self.report({'INFO'}, f"Now using UV '{srcs[i].name}' "
                                  f"({i + 1}/{len(srcs)}), flip={bool(ob.get('wtss_uv_flip'))}")
        return {'FINISHED'}


def scoped_targets(context, scope):
    p = props(context)
    if scope == 'SELECTED':
        names = {ob.get("wtss_target") for ob in context.selected_objects if ob.get("wtss_target")}
        return [t for t in p.targets if t.name in names]
    return [t for t in p.targets if t.enabled]


class WTSS_OT_recolor(bpy.types.Operator):
    bl_idname = "wtss.recolor"
    bl_label = "Recolor Base"
    bl_description = ("Repaint the whole texture in the base colour while keeping the original "
                      "panel lines, rivets and dirt. This replaces earlier decals - do it first")
    bl_options = {'REGISTER'}

    def execute(self, context):
        p = props(context)
        ts = scoped_targets(context, p.recolor_scope)
        if not ts:
            self.report({'ERROR'}, "No textures to recolor (load a template / select parts)")
            return {'CANCELLED'}
        base_lin = srgb_to_lin(np.array(p.base_color, dtype=np.float32))
        k = p.detail_strength
        for t in ts:
            skin, orig = skin_image(t), orig_image(t)
            snapshot(t)
            o = get_pixels(orig)
            lum = srgb_to_lin(o[..., :3]) @ LUM_W
            ratio = np.minimum(lum / max(t.mean_lum, 1e-4), 3.0)
            fac = 1.0 + (ratio - 1.0) * k
            out = np.empty_like(o)
            out[..., :3] = lin_to_srgb(base_lin[None, None, :] * fac[..., None])
            out[..., 3] = 1.0
            set_pixels(skin, out)
            pack_safely(skin)
        self.report({'INFO'}, f"Recolored {len(ts)} textures (Undo Last Edit to revert)")
        return {'FINISHED'}


# --------------------------------------------------------------------------
# Pattern camouflage: computed from each texel's real 3D position, so the
# pattern runs on unbroken across UV seams, parts and textures.
# --------------------------------------------------------------------------

_HASH_TABLES = {}


def _hash3(ix, iy, iz, seed):
    """Integer lattice -> float in [0, 1), via permutation-table lookups
    (period 256 cells, far larger than a vehicle at any useful scale)."""
    tab = _HASH_TABLES.get(seed)
    if tab is None:
        rng = np.random.default_rng(seed & 0x7FFFFFFF)
        tab = (rng.permutation(256).astype(np.int64), rng.random(256))
        _HASH_TABLES[seed] = tab
    perm, val = tab
    return val[perm[(perm[(perm[ix & 255] + iy) & 255] + iz) & 255]]


def _value_noise(P, seed):
    f = np.floor(P)
    t = P - f
    t = t * t * (3 - 2 * t)
    i = f.astype(np.int64)
    out = 0.0
    for dx in (0, 1):
        wx = t[:, 0] if dx else 1 - t[:, 0]
        for dy in (0, 1):
            wy = t[:, 1] if dy else 1 - t[:, 1]
            for dz in (0, 1):
                wz = t[:, 2] if dz else 1 - t[:, 2]
                out = out + wx * wy * wz * _hash3(i[:, 0] + dx, i[:, 1] + dy, i[:, 2] + dz, seed)
    return out


def _fbm(P, seed, octaves=4):
    v, amp, tot = 0.0, 1.0, 0.0
    for o in range(octaves):
        v = v + amp * _value_noise(P * (2.0 ** o), seed + 101 * o)
        tot += amp
        amp *= 0.5
    return v / tot


def pattern_field(P, kind, scale, seed):
    """Scalar field over world positions P (n,3, metres); thresholded later."""
    s = max(scale, 1e-3)
    if kind == 'DIGITAL':
        cell = s
        qi = np.floor(P / cell).astype(np.int64)        # snap to a cubic pixel grid
        # many texels share one pixel cell: evaluate each cell once
        key = ((qi[:, 0] + 100000) * 200000 + (qi[:, 1] + 100000)) * 200000 + (qi[:, 2] + 100000)
        ukey, inv = np.unique(key, return_inverse=True)
        uq = np.stack([ukey // (200000 * 200000) - 100000,
                       (ukey // 200000) % 200000 - 100000,
                       ukey % 200000 - 100000], 1)
        Q = (uq + 0.5) * cell
        v = _fbm(Q / (cell * 9.0), seed)
        v = v + 0.10 * (_hash3(uq[:, 0], uq[:, 1], uq[:, 2], seed + 7) - 0.5)   # ragged edges
        return v[inv.ravel()]
    if kind == 'BLOTCH':
        return _fbm(P / (s * 6.0), seed, 5)
    if kind == 'SPLINTER':
        rng = np.random.default_rng(seed)
        ids = []
        warp = 0.35 * _fbm(P / (s * 10.0), seed + 13, 3)
        for _ in range(3):
            d = rng.normal(size=3); d[2] *= 0.6; d /= np.linalg.norm(d)
            ids.append(np.floor(P @ d / (s * 7.0) + warp + rng.random()).astype(np.int64))
        return _hash3(ids[0], ids[1], ids[2], seed + 29)
    if kind == 'TIGER':
        d = np.array([1.0, 0.25, 0.9]); d /= np.linalg.norm(d)
        warp = 2.5 * _fbm(P / (s * 9.0), seed)
        return 0.5 + 0.5 * np.sin(2 * np.pi * (P @ d) / (s * 5.0) + warp)
    return _fbm(P / s, seed)


def pattern_colors_for(p, field, valid):
    """Map a field to colour indices with set shares of each colour."""
    n = p.pattern_count
    shares = PATTERN_PRESETS.get(p.pattern_preset, (None, [0.4, 0.25, 0.2, 0.15]))[1][:n]
    shares = np.array(shares, np.float64)
    if len(shares) < n:
        shares = np.full(n, 1.0 / n)
    shares = shares / shares.sum()
    sample = field[valid] if valid.any() else field
    if len(sample) > 200000:
        sample = sample[np.random.default_rng(0).choice(len(sample), 200000, replace=False)]
    cuts = np.quantile(sample, np.cumsum(shares)[:-1])
    return np.searchsorted(cuts, field)


class WTSS_OT_pattern(bpy.types.Operator):
    bl_idname = "wtss.apply_pattern"
    bl_label = "Apply Pattern"
    bl_description = ("Paint the chosen camouflage pattern over the whole vehicle. The pattern "
                      "follows the 3D shape, so it runs on across parts and seams. Do this "
                      "before decals - it replaces what is painted")
    bl_options = {'REGISTER'}

    def execute(self, context):
        import time
        t0 = time.time()
        ensure_object_mode(context)
        p = props(context)
        scene = context.scene
        ts = scoped_targets(context, p.recolor_scope)
        if not ts:
            self.report({'ERROR'}, "No textures to paint (load a template / select parts)")
            return {'CANCELLED'}
        objs = {t.name: wtss_objects(scene, t.name) for t in ts}
        ts = [t for t in ts if objs[t.name]]
        if not ts:
            self.report({'ERROR'}, "No parts use these textures (run Auto-Match first)")
            return {'CANCELLED'}
        # common bounding box -> positions are baked as colours in 0..1
        pts = [o.matrix_world @ Vector(c) for t in ts for o in objs[t.name] for c in o.bound_box]
        lo = Vector([min(v[i] for v in pts) for i in range(3)]) - Vector((0.05, 0.05, 0.05))
        hi = Vector([max(v[i] for v in pts) for i in range(3)]) + Vector((0.05, 0.05, 0.05))
        ext = hi - lo
        pos_imgs = bake_positions(context, ts, objs, lo, ext, margin=max(4, p.bake_margin * 2))
        if pos_imgs is None:
            self.report({'ERROR'}, "Bake failed (see the system console)")
            return {'CANCELLED'}
        cols = np.array([getattr(p, f"pattern_c{i + 1}") for i in range(p.pattern_count)],
                        np.float32)
        k = p.detail_strength
        for t in ts:
            img = pos_imgs[t.name]
            a = get_pixels(img)
            h, w = a.shape[:2]
            valid = a[..., 3] > 0.5
            vi = np.flatnonzero(valid.ravel())               # only texels on the model
            P = (a.reshape(-1, 4)[vi, :3].astype(np.float64) * np.array(ext) + np.array(lo))
            fv = np.empty(len(vi))
            for s in range(0, len(vi), 1 << 20):              # 1M texels at a time
                fv[s:s + (1 << 20)] = pattern_field(P[s:s + (1 << 20)], p.pattern_kind,
                                                    p.pattern_scale, p.pattern_seed)
            field = np.zeros(h * w)
            field[vi] = fv
            field = field.reshape(h, w)
            idx = pattern_colors_for(p, field, valid)
            idx[~valid] = 0
            base_lin = srgb_to_lin(cols[idx])
            o = get_pixels(orig_image(t))
            lum = srgb_to_lin(o[..., :3]) @ LUM_W
            ratio = np.minimum(lum / max(t.mean_lum, 1e-4), 3.0)
            fac = 1.0 + (ratio - 1.0) * k
            snapshot(t)
            out = np.empty_like(o)
            out[..., :3] = lin_to_srgb(base_lin * fac[..., None])
            out[..., 3] = 1.0
            set_pixels(skin_image(t), out)
            pack_safely(skin_image(t))
            bpy.data.images.remove(img)
        self.report({'INFO'}, f"Pattern painted on {len(ts)} textures in {time.time() - t0:.0f} s "
                              "(Undo Last Edit to revert)")
        return {'FINISHED'}


def _use_gpu(scene):
    """Bake on the GPU when the user has enabled one in Preferences > System."""
    prev = scene.cycles.device
    try:
        prefs = bpy.context.preferences.addons["cycles"].preferences
        if prefs.compute_device_type != 'NONE' and any(d.use for d in prefs.devices):
            scene.cycles.device = 'GPU'
    except Exception:
        pass
    return prev


def _merged_copy(context, scene, objects, name):
    copies = []
    for o in objects:
        c = o.copy()
        c.data = o.data.copy()
        if "wtss_target" in c:
            del c["wtss_target"]
        scene.collection.objects.link(c)
        copies.append(c)
    for o in context.selected_objects:
        o.select_set(False)
    for c in copies:
        c.select_set(True)
    context.view_layer.objects.active = copies[0]
    if len(copies) > 1:
        bpy.ops.object.join()
    j = context.view_layer.objects.active
    j.name = name
    uvl = j.data.uv_layers.get(UV_NAME)
    if uvl is not None:
        uvl.active_render = True
        j.data.uv_layers.active = uvl
    return j


def bake_positions(context, ts, objs, lo, ext, margin=4):
    """Bake each texel's world position (normalised to the bounding box) into
    a float image per texture. Alpha marks texels that belong to the model."""
    scene = context.scene
    r = scene.render
    saved = (r.engine, scene.cycles.samples, r.bake.margin, r.bake.use_clear,
             r.bake.use_selected_to_active, r.bake.target)
    sel_before = list(context.selected_objects)
    active_before = context.view_layer.objects.active
    bake_objs, mats, imgs = [], [], {}
    prev_dev = scene.cycles.device
    try:
        r.engine = 'CYCLES'
        prev_dev = _use_gpu(scene)
        scene.cycles.samples = 1
        r.bake.margin = margin
        r.bake.use_clear = True
        r.bake.use_selected_to_active = False
        r.bake.target = 'IMAGE_TEXTURES'
        for t in ts:
            w, h = skin_image(t).size
            nm = PREFIX + "POS_" + t.name
            old = bpy.data.images.get(nm)
            if old is not None:
                bpy.data.images.remove(old)
            im = bpy.data.images.new(nm, w, h, alpha=True, float_buffer=True)
            im.colorspace_settings.name = 'Non-Color'
            imgs[t.name] = im
            mat = bpy.data.materials.new(PREFIX + "POSMAT_" + t.name)
            if hasattr(mat, "use_nodes") and not mat.use_nodes:
                try:
                    mat.use_nodes = True
                except Exception:
                    pass
            nt = mat.node_tree
            nt.nodes.clear()
            geo = nt.nodes.new("ShaderNodeNewGeometry")
            sub = nt.nodes.new("ShaderNodeVectorMath"); sub.operation = 'SUBTRACT'
            sub.inputs[1].default_value = lo
            div = nt.nodes.new("ShaderNodeVectorMath"); div.operation = 'DIVIDE'
            div.inputs[1].default_value = ext
            em = nt.nodes.new("ShaderNodeEmission")
            out = nt.nodes.new("ShaderNodeOutputMaterial")
            nt.links.new(geo.outputs["Position"], sub.inputs[0])
            nt.links.new(sub.outputs[0], div.inputs[0])
            nt.links.new(div.outputs[0], em.inputs["Color"])
            nt.links.new(em.outputs[0], out.inputs["Surface"])
            tex = nt.nodes.new("ShaderNodeTexImage"); tex.image = im
            nt.nodes.active = tex
            mats.append(mat)
            j = _merged_copy(context, scene, objs[t.name], PREFIX + "POSBAKE_" + t.name)
            for i in range(len(j.material_slots)):
                j.material_slots[i].material = mat
            if len(j.material_slots) == 0:
                j.data.materials.append(mat)
            bake_objs.append(j)
        for o in context.selected_objects:
            o.select_set(False)
        for o in bake_objs:
            o.select_set(True)
        context.view_layer.objects.active = bake_objs[0]
        bpy.ops.object.bake(type='EMIT')
    except RuntimeError as ex:
        print("[WT Skin Studio] position bake failed:", ex)
        for im in imgs.values():
            bpy.data.images.remove(im)
        imgs = None
    finally:
        for j in bake_objs:
            me = j.data
            bpy.data.objects.remove(j, do_unlink=True)
            if me.users == 0:
                bpy.data.meshes.remove(me)
        for m in mats:
            bpy.data.materials.remove(m)
        scene.cycles.device = prev_dev
        (r.engine, scene.cycles.samples, r.bake.margin, r.bake.use_clear,
         r.bake.use_selected_to_active, r.bake.target) = saved
        for o in context.selected_objects:
            o.select_set(False)
        for o in sel_before:
            if o.name in scene.objects:
                o.select_set(True)
        context.view_layer.objects.active = active_before
    return imgs


class WTSS_OT_revert(bpy.types.Operator):
    bl_idname = "wtss.revert"
    bl_label = "Revert to Template"
    bl_description = "Throw away all edits on the chosen textures and restore the game default"
    bl_options = {'REGISTER'}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        p = props(context)
        ts = scoped_targets(context, p.recolor_scope)
        for t in ts:
            snapshot(t)
            set_pixels(skin_image(t), get_pixels(orig_image(t)))
            pack_safely(skin_image(t))
        self.report({'INFO'}, f"Reverted {len(ts)} textures")
        return {'FINISHED'}


class WTSS_OT_undo(bpy.types.Operator):
    bl_idname = "wtss.undo"
    bl_label = "Undo Last Edit"
    bl_description = "Restore the textures to how they were before the last Recolor/Apply/Revert"
    bl_options = {'REGISTER'}

    def execute(self, context):
        p = props(context)
        if not _UNDO:
            self.report({'WARNING'}, "Nothing to undo (undo history is lost after reopening Blender)")
            return {'CANCELLED'}
        n = 0
        for name, snap in list(_UNDO.items()):
            t = find_target(p, name)
            if t is not None and skin_image(t) is not None:
                cur = np.round(get_pixels(skin_image(t)) * 255.0).astype(np.uint8)
                set_pixels(skin_image(t), snap.astype(np.float32) / 255.0)
                pack_safely(skin_image(t))
                _UNDO[name] = cur  # pressing again = redo
                n += 1
        self.report({'INFO'}, f"Swapped {n} textures with their previous state (press again to redo)")
        return {'FINISHED'}


# --------------------------------------------------------------------------
# Shape generator: draws a crisp, anti-aliased shape into an image that the
# projector then places like any other decal.
# --------------------------------------------------------------------------

def _sd_polygon(X, Y, verts):
    """Signed distance (pixels) to a polygon; negative inside."""
    d = np.full(X.shape, np.inf)
    s = np.ones(X.shape)
    n = len(verts)
    for i in range(n):
        ax, ay = verts[i]
        bx, by = verts[i - 1]
        ex, ey = bx - ax, by - ay
        wx, wy = X - ax, Y - ay
        t = np.clip((wx * ex + wy * ey) / (ex * ex + ey * ey + 1e-12), 0.0, 1.0)
        dx, dy = wx - ex * t, wy - ey * t
        d = np.minimum(d, dx * dx + dy * dy)
        c1 = Y >= ay
        c2 = Y < by
        c3 = ex * wy > ey * wx
        flip = (c1 & c2 & c3) | (~c1 & ~c2 & ~c3)
        s = np.where(flip, -s, s)
    return s * np.sqrt(d)


def _sd_box(X, Y, hw, hh, r):
    r = min(r, hw, hh)
    qx = np.abs(X) - (hw - r)
    qy = np.abs(Y) - (hh - r)
    out = np.hypot(np.maximum(qx, 0), np.maximum(qy, 0))
    return out + np.minimum(np.maximum(qx, qy), 0) - r


def make_shape_pixels(p, longest=1024):
    a = p.shape_aspect
    if a >= 1:
        w, h = longest, max(8, int(round(longest / a)))
    else:
        w, h = max(8, int(round(longest * a))), longest
    m = 4.0                                    # margin in pixels
    hw, hh = w / 2 - m, h / 2 - m
    short = min(hw, hh)
    th = max(1.5, p.shape_thickness * short * 2)
    X, Y = np.meshgrid(np.arange(w) + 0.5 - w / 2, np.arange(h) + 0.5 - h / 2)
    kind = p.shape_kind
    if kind in ('RECT', 'STRIPES'):
        sd = _sd_box(X, Y, hw, hh, p.shape_corner * short * 2)
    elif kind == 'ELLIPSE':
        k = np.hypot(X / hw, Y / hh)
        sd = (k - 1.0) * short
    elif kind == 'TRIANGLE':
        sd = _sd_polygon(X, Y, [(-hw, -hh), (hw, -hh), (0, hh)])
    elif kind == 'DIAMOND':
        sd = _sd_polygon(X, Y, [(0, -hh), (hw, 0), (0, hh), (-hw, 0)])
    elif kind == 'CHEVRON':
        t = min(th, hh)
        dip = t * np.hypot(hw, 2 * hh) / hw          # keeps the arms about t thick
        sd = _sd_polygon(X, Y, [(-hw, -hh), (-hw, -hh + t), (0, hh), (hw, -hh + t),
                                (hw, -hh), (0, hh - dip)])
    elif kind == 'ARROW':
        sh = min(th, hh) / 2
        head = min(hw, hh * 1.2)
        sd = _sd_polygon(X, Y, [(-hw, -sh), (hw - head, -sh), (hw - head, -hh), (hw, 0),
                                (hw - head, hh), (hw - head, sh), (-hw, sh)])
    elif kind == 'STAR':
        R = short
        pts = []
        for i in range(10):
            ang = np.pi / 2 + i * np.pi / 5
            rr = R if i % 2 == 0 else R * 0.4
            pts.append((rr * np.cos(ang) * hw / short, rr * np.sin(ang) * hh / short))
        sd = _sd_polygon(X, Y, pts)
    else:
        sd = _sd_box(X, Y, hw, hh, 0)
    if p.shape_outline and kind != 'STRIPES':
        sd = np.abs(sd + th / 2) - th / 2
    cover = np.clip(0.5 - sd, 0.0, 1.0)          # 1-pixel anti-aliased edge
    c1 = np.array(p.shape_color, np.float32)
    px = np.zeros((h, w, 4), np.float32)
    if kind == 'STRIPES':
        period = (w + h) / p.shape_count               # 45 degree bands
        s = np.sin(2 * np.pi * (X + Y) / period)
        wf = np.clip(0.5 + s * period / (2 * np.pi * np.sqrt(2)), 0.0, 1.0)  # AA edges
        c2 = np.array(p.shape_color2, np.float32)
        a = wf * c1[3] + (1 - wf) * c2[3]
        rgb = (wf[..., None] * c1[3] * c1[:3] + (1 - wf)[..., None] * c2[3] * c2[:3])
        px[..., :3] = rgb / np.maximum(a, 1e-6)[..., None]
        px[..., 3] = cover * a
    else:
        px[..., :3] = c1[:3]
        px[..., 3] = cover * c1[3]
    return w, h, px


class WTSS_OT_make_shape(bpy.types.Operator):
    bl_idname = "wtss.make_shape"
    bl_label = "Make Shape"
    bl_description = ("Draw the chosen shape into an image and use it as the decal. "
                      "Place it with the projector, then Apply Decal")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        p = props(context)
        w, h, px = make_shape_pixels(p)
        nm = PREFIX + "Shape"
        img = bpy.data.images.get(nm)
        if img is None or tuple(img.size) != (w, h):
            if img is not None:
                img.name = nm + "_old"
            img = bpy.data.images.new(nm, w, h, alpha=True)
        img.alpha_mode = 'STRAIGHT'
        set_pixels(img, px)
        pack_safely(img)
        old = bpy.data.images.get(nm + "_old")
        p.decal_image = img
        proj = get_projector()
        if proj is not None:
            proj.data = img
        sync_group(context.scene)
        if old is not None and old.users == 0:
            bpy.data.images.remove(old)
        self.report({'INFO'}, f"Shape ready ({w}x{h}). Place it with Projector From View "
                              "(or move the projector), then Apply Decal")
        return {'FINISHED'}


class WTSS_OT_add_projector(bpy.types.Operator):
    bl_idname = "wtss.add_projector"
    bl_label = "Projector From View"
    bl_description = ("Place the projector at the 3D cursor, facing the current view. "
                      "Tip: Shift+Right-click on the hull first, use a side view (Numpad 3)")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ensure_object_mode(context)
        p = props(context)
        proj = get_projector(include_orphan=True)
        fresh = proj is None
        if fresh:
            proj = bpy.data.objects.new(PROJECTOR_NAME, None)
        if context.view_layer.objects.get(proj.name) is None:
            # new, deleted earlier, or sitting in an excluded collection:
            # (re)link it to the scene's own collection, which is always visible
            if context.scene.collection.objects.get(proj.name) is None:
                context.scene.collection.objects.link(proj)
        proj.hide_viewport = False
        try:
            proj.hide_set(False)
        except RuntimeError:
            pass
        if fresh or proj.empty_display_type != 'IMAGE':
            proj.empty_display_type = 'IMAGE'
            proj.empty_display_size = 2.0
            proj.empty_image_offset = (-0.5, -0.5)
            proj.use_empty_image_alpha = True
            proj.color[3] = 0.35
            proj.show_in_front = True
            size = 1.0
            obs = wtss_objects(context.scene) or [o for o in context.scene.objects if o.type == 'MESH']
            if obs:
                size = max(max(o.dimensions) for o in obs) * 0.15
            proj.scale = (size, size, size)
        proj.data = p.decal_image
        proj.location = context.scene.cursor.location
        rv3d = getattr(context, "region_data", None)
        if rv3d is not None and hasattr(rv3d, "view_rotation"):
            proj.rotation_mode = 'QUATERNION'
            proj.rotation_quaternion = rv3d.view_rotation
        for ob in context.selected_objects:
            ob.select_set(False)
        try:
            proj.select_set(True)
            context.view_layer.objects.active = proj
        except RuntimeError:
            self.report({'WARNING'}, "Projector placed but could not be selected; "
                                     "click it in the Outliner to move it")
        if p.decal_image is None:
            self.report({'WARNING'}, "Projector placed - now pick a Decal Image")
        sync_group(context.scene)
        return {'FINISHED'}


class WTSS_OT_apply_decal(bpy.types.Operator):
    bl_idname = "wtss.apply_decal"
    bl_label = "Apply Decal"
    bl_description = "Bake the projected image permanently into the skin textures"
    bl_options = {'REGISTER'}

    def execute(self, context):
        ensure_object_mode(context)
        p = props(context)
        scene = context.scene
        proj = get_projector()
        if proj is None or p.decal_image is None:
            self.report({'ERROR'}, "Add a projector and pick a decal image first")
            return {'CANCELLED'}
        p.show_preview = True
        sync_group(scene)

        if p.apply_scope == 'SELECTED':
            obs = [o for o in context.selected_objects if o.get("wtss_target")]
        else:
            obs = wtss_objects(scene)
        # hidden parts are left alone (hide side skirts to paint the hull behind them)
        obs = [o for o in obs if o.visible_get()]
        # keep only objects whose bounds touch the projector box
        inv = proj.matrix_world.inverted()
        hit = []
        for ob in obs:
            pts = [inv @ (ob.matrix_world @ Vector(c)) for c in ob.bound_box]
            lo = [min(v[i] for v in pts) for i in range(3)]
            hi = [max(v[i] for v in pts) for i in range(3)]
            if all(lo[i] <= 1.0 and hi[i] >= -1.0 for i in range(3)):
                hit.append(ob)
        if not hit:
            self.report({'WARNING'}, "The projector box does not touch any skin part")
            return {'CANCELLED'}

        targets = []
        for ob in hit:
            t = find_target(p, ob.get("wtss_target"))
            if t is not None and t not in targets:
                targets.append(t)

        # temp float images per target
        temps = {}
        for t in targets:
            w, h = skin_image(t).size
            imgs = []
            for kind in ("C", "M"):
                nm = PREFIX + "TMP" + kind + "_" + t.name
                old = bpy.data.images.get(nm)
                if old is not None:
                    bpy.data.images.remove(old)
                im = bpy.data.images.new(nm, w, h, alpha=True, float_buffer=True)
                im.colorspace_settings.name = 'Non-Color'
                imgs.append(im)
            temps[t.name] = imgs

        # remember render settings
        r = scene.render
        saved = (r.engine, scene.cycles.samples, r.bake.margin, r.bake.use_clear,
                 r.bake.use_selected_to_active, r.bake.target)
        sel_before = [o for o in context.selected_objects]
        active_before = context.view_layer.objects.active
        bake_objs = []
        prev_dev = scene.cycles.device
        try:
            r.engine = 'CYCLES'
            prev_dev = _use_gpu(scene)
            scene.cycles.samples = 1
            r.bake.margin = p.bake_margin
            r.bake.use_clear = True
            r.bake.use_selected_to_active = False
            r.bake.target = 'IMAGE_TEXTURES'
            # Cycles bakes every selected object over the whole image, so many
            # small parts are slow. Bake one temporary merged copy per texture.
            for t in targets:
                copies = []
                for o in hit:
                    if o.get("wtss_target") != t.name:
                        continue
                    c = o.copy()
                    c.data = o.data.copy()
                    if "wtss_target" in c:
                        del c["wtss_target"]
                    scene.collection.objects.link(c)
                    copies.append(c)
                if not copies:
                    continue
                for o in context.selected_objects:
                    o.select_set(False)
                for c in copies:
                    c.select_set(True)
                context.view_layer.objects.active = copies[0]
                if len(copies) > 1:
                    bpy.ops.object.join()
                j = context.view_layer.objects.active
                j.name = PREFIX + "BAKE_" + t.name
                uvl = j.data.uv_layers.get(UV_NAME)
                if uvl is not None:
                    uvl.active_render = True
                    j.data.uv_layers.active = uvl
                bake_objs.append(j)
            for o in context.selected_objects:
                o.select_set(False)
            for o in bake_objs:
                o.select_set(True)
            context.view_layer.objects.active = bake_objs[0]
            for idx, emit in ((0, "WTSS_EMIT_C"), (1, "WTSS_EMIT_M")):
                for t in targets:
                    mat = target_material(t)
                    bn = mat.node_tree.nodes["WTSS_BAKE"]
                    bn.image = temps[t.name][idx]
                    mat.node_tree.nodes.active = bn
                    material_output_to(mat, emit)
                bpy.ops.object.bake(type='EMIT')
        except RuntimeError as ex:
            self.report({'ERROR'}, f"Bake failed: {ex}")
            return {'CANCELLED'}
        finally:
            for j in bake_objs:
                me = j.data
                bpy.data.objects.remove(j, do_unlink=True)
                if me.users == 0:
                    bpy.data.meshes.remove(me)
            for t in targets:
                mat = target_material(t)
                material_output_to(mat, "WTSS_BSDF")
                mat.node_tree.nodes.active = mat.node_tree.nodes["WTSS_SKIN"]
            scene.cycles.device = prev_dev
            (r.engine, scene.cycles.samples, r.bake.margin, r.bake.use_clear,
             r.bake.use_selected_to_active, r.bake.target) = saved
            for o in context.selected_objects:
                o.select_set(False)
            for o in sel_before:
                if o.name in scene.objects:
                    o.select_set(True)
            context.view_layer.objects.active = active_before

        k = p.decal_keep_detail
        changed = 0
        painted = shared_px = 0
        for t in targets:
            c_img, m_img = temps[t.name]
            m = np.clip(get_pixels(m_img)[..., 0], 0.0, 1.0)
            if m.max() <= 1e-4:
                continue
            h, w = m.shape
            sh = upsample_mask(shared_mask(scene, t), w, h)
            on = m > 0.05
            painted += int(on.sum())
            shared_px += int((on & sh).sum())
            print(f"[WT Skin Studio] {t.name}: {int(on.sum())} texels hit, "
                  f"{100.0 * (on & sh).sum() / max(1, on.sum()):.0f}% on shared areas")
            if p.protect_shared:
                m = m * (~sh)
                if m.max() <= 1e-4:
                    continue
            snapshot(t)
            c = get_pixels(c_img)[..., :3]
            o = get_pixels(orig_image(t))
            lum = srgb_to_lin(o[..., :3]) @ LUM_W
            ratio = np.minimum(lum / max(t.mean_lum, 1e-4), 3.0)
            fac = 1.0 + (ratio - 1.0) * k
            dec = lin_to_srgb(c * fac[..., None])
            skin = get_pixels(skin_image(t))
            skin[..., :3] = skin[..., :3] * (1.0 - m[..., None]) + dec * m[..., None]
            set_pixels(skin_image(t), skin)
            pack_safely(skin_image(t))
            changed += 1
        for imgs in temps.values():
            for im in imgs:
                bpy.data.images.remove(im)
        pct = 100.0 * shared_px / painted if painted else 0.0
        if changed == 0:
            if p.protect_shared and painted:
                self.report({'WARNING'}, "Nothing was painted: the whole decal sits on shared "
                                         "areas. Move it to a non-red area or turn off Protect")
            else:
                self.report({'WARNING'}, "Nothing was painted: no surface in the box faces the "
                                         "projector. Try Fix Normals (panel 1) or a deeper box")
            return {'CANCELLED'}
        if p.protect_shared:
            note = (f" Skipped {pct:.0f}% that sat on shared areas." if pct >= 1 else "")
            self.report({'INFO'}, f"Decal applied to {changed} texture(s), one side only.{note}")
        elif pct >= 5:
            self.report({'WARNING'}, f"Decal applied, but {pct:.0f}% of it is on shared areas and "
                                     "also shows elsewhere (mirrored side / wheels). "
                                     "Undo, then use Protect Shared Areas for one side only")
        else:
            self.report({'INFO'}, f"Decal applied to {changed} texture(s). "
                                  "Undo Last Edit if you don't like it")
        if p.show_shared:
            update_shared_overlay(scene)
        return {'FINISHED'}


class WTSS_OT_export(bpy.types.Operator):
    bl_idname = "wtss.export"
    bl_label = "Export Skin"
    bl_description = "Write the textures (.tga, alpha = white) and a .blk using set_tex"
    bl_options = {'REGISTER'}

    def execute(self, context):
        p = props(context)
        tdir = bpy.path.abspath(p.template_dir)
        odir = bpy.path.abspath(p.output_dir) if p.output_dir else tdir
        if not odir:
            self.report({'ERROR'}, "Set a template or export folder")
            return {'CANCELLED'}
        os.makedirs(odir, exist_ok=True)
        ts = [t for t in p.targets if t.enabled and skin_image(t) is not None]
        if not ts:
            self.report({'ERROR'}, "Nothing to export")
            return {'CANCELLED'}

        written = {}
        for t in ts:
            src = skin_image(t)
            w, h = src.size
            px = get_pixels(src).copy()
            px[..., 3] = 1.0  # fixed camouflage: alpha must be fully white
            fname = os.path.splitext(t.file_name)[0] + ".tga"
            out = bpy.data.images.new(PREFIX + "EXPORT", w, h, alpha=True)
            set_pixels(out, px)
            out.filepath_raw = os.path.join(odir, fname)
            out.file_format = 'TARGA_RAW'
            out.save()
            bpy.data.images.remove(out)
            written[t.file_name.lower()] = (fname, t.from_pattern)

        # .blk
        blk_name, header, entries = None, 'name:t="user"', []
        src = (find_backup(tdir) or tdir) if os.path.isdir(tdir) else None
        if src:
            blks = [f for f in sorted(os.listdir(src)) if f.lower().endswith(".blk")]
            if blks:
                blk_name = blks[0]
                with open(os.path.join(src, blk_name), encoding="utf-8", errors="replace") as fh:
                    header, entries = parse_blk(fh.read())
                if "name:t" not in header:
                    header = 'name:t="user"\n' + header
        if blk_name is None:
            blk_name = "skin.blk"
        out_dir_files = {f.lower() for f in os.listdir(odir)}
        lines = [header.strip(), ""]
        done = set()

        def set_block(frm, to):
            return ("set_tex{\n"
                    f'  from:t="{frm}"\n'
                    f'  to:t="{to}"\n'
                    '  param:t="camo_skin_tex"\n'
                    "}")

        for e in entries:
            key = e["to"].lower()
            if key in written:
                fname, pat = written[key]
                lines.append(set_block(e["from"] or pat, fname))
                done.add(key)
            elif key in out_dir_files:
                lines.append(e["raw"].strip())  # untouched texture still in the folder
        for key, (fname, pat) in written.items():
            if key not in done:
                lines.append(set_block(pat, fname))
        with open(os.path.join(odir, blk_name), "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")
        self.report({'INFO'}, f"Exported {len(written)} textures + {blk_name} to {odir}. "
                              "In game: Customization > refresh custom camouflages")
        return {'FINISHED'}


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------

class WTSS_UL_targets(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_prop, index):
        row = layout.row(align=True)
        row.prop(item, "enabled", text="")
        n = len(wtss_objects(context.scene, item.name))
        row.label(text=item.name, icon='IMAGE_DATA')
        row.label(text=f"{n} obj")


class WTSS_PT_base(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "WT Skin"


class WTSS_PT_rip(WTSS_PT_base):
    bl_label = "1. Prepare Model"
    bl_idname = "WTSS_PT_rip"

    def draw(self, context):
        p = props(context)
        col = self.layout.column()
        col.operator("wtss.fix_normals", icon='NORMALS_FACE')
        box = col.box()
        box.label(text="Ninja Ripper imports only:")
        box.prop(p, "min_verts")
        box.operator("wtss.cleanup", icon='BRUSH_DATA')


class WTSS_PT_template(WTSS_PT_base):
    bl_label = "2. Template"
    bl_idname = "WTSS_PT_template"

    def draw(self, context):
        p = props(context)
        col = self.layout.column()
        col.prop(p, "template_dir", text="")
        col.operator("wtss.load_template", icon='FILE_FOLDER')
        if p.targets:
            col.template_list("WTSS_UL_targets", "", p, "targets", p, "target_index", rows=3)
            col.prop(p, "match_threshold")
            col.operator("wtss.auto_match", icon='VIEWZOOM')
            col.operator("wtss.assign", icon='LINKED')
            row = col.row(align=True)
            row.operator("wtss.exclude", icon='CANCEL')
            row.operator("wtss.reset_match", icon='FILE_REFRESH')
            row = col.row(align=True)
            row.operator("wtss.cycle_uv", text="Next UV", icon='UV').flip_only = False
            row.operator("wtss.cycle_uv", text="Flip UV", icon='ARROW_LEFTRIGHT').flip_only = True


class WTSS_PT_base_paint(WTSS_PT_base):
    bl_label = "3. Base Paint"
    bl_idname = "WTSS_PT_base_paint"

    def draw(self, context):
        p = props(context)
        col = self.layout.column()
        col.row().prop(p, "base_mode", expand=True)
        if p.base_mode == 'SOLID':
            col.prop(p, "base_color")
        else:
            col.prop(p, "pattern_kind")
            col.prop(p, "pattern_preset")
            col.prop(p, "pattern_count")
            row = col.row(align=True)
            for i in range(p.pattern_count):
                row.prop(p, f"pattern_c{i + 1}", text="")
            col.prop(p, "pattern_scale")
            col.prop(p, "pattern_seed")
        col.prop(p, "detail_strength", slider=True)
        col.prop(p, "recolor_scope")
        if p.base_mode == 'SOLID':
            col.operator("wtss.recolor", icon='BRUSH_DATA')
        else:
            col.operator("wtss.apply_pattern", icon='TEXTURE')
        col.operator("wtss.revert", icon='LOOP_BACK')


class WTSS_PT_decal(WTSS_PT_base):
    bl_label = "4. Decal / Anime Art"
    bl_idname = "WTSS_PT_decal"

    def draw(self, context):
        p = props(context)
        col = self.layout.column()
        shp = col.box()
        shp.label(text="Shape (instead of a picture):", icon='MESH_CIRCLE')
        shp.prop(p, "shape_kind", text="")
        row = shp.row(align=True)
        row.prop(p, "shape_color", text="")
        if p.shape_kind == 'STRIPES':
            row.prop(p, "shape_color2", text="")
        shp.prop(p, "shape_aspect")
        if p.shape_kind in ('RECT', 'STRIPES'):
            shp.prop(p, "shape_corner", slider=True)
        if p.shape_kind == 'STRIPES':
            shp.prop(p, "shape_count")
        else:
            shp.prop(p, "shape_outline")
        if p.shape_outline or p.shape_kind in ('CHEVRON', 'ARROW'):
            shp.prop(p, "shape_thickness", slider=True)
        shp.operator("wtss.make_shape", icon='ADD')
        col.label(text="Picture:")
        col.template_ID(p, "decal_image", open="image.open")
        col.operator("wtss.add_projector", icon='OUTLINER_OB_IMAGE')
        col.prop(p, "show_preview")
        col.prop(p, "decal_opacity", slider=True)
        col.prop(p, "decal_keep_detail", slider=True)
        col.prop(p, "apply_scope")
        box = col.box()
        box.prop(p, "show_shared")
        box.prop(p, "protect_shared")
        col.operator("wtss.apply_decal", icon='CHECKMARK')
        col.operator("wtss.undo", icon='LOOP_BACK')
        if get_projector() is not None:
            col.label(text="Move: G  Rotate: R  Size: S  Depth: S then Z", icon='INFO')


class WTSS_PT_export(WTSS_PT_base):
    bl_label = "5. Export"
    bl_idname = "WTSS_PT_export"

    def draw(self, context):
        p = props(context)
        col = self.layout.column()
        col.prop(p, "output_dir", text="")
        if not p.output_dir:
            col.label(text="Empty = write into template folder", icon='INFO')
        col.prop(p, "bake_margin")
        col.operator("wtss.export", icon='EXPORT')


# --------------------------------------------------------------------------
# Handler: keep the live preview in sync when the projector moves
# --------------------------------------------------------------------------

@persistent
def _depsgraph_handler(scene, depsgraph):
    if not hasattr(scene, "wtss"):
        return
    proj = get_projector()
    if proj is None:
        return
    for upd in depsgraph.updates:
        if getattr(upd.id, "name", "") == PROJECTOR_NAME:
            sync_group(scene)
            return


@persistent
def _load_handler(_):
    _UNDO.clear()
    _SIG_CACHE.clear()
    _SHARED.clear()


classes = (
    WTSS_Target,
    WTSS_Props,
    WTSS_OT_cleanup,
    WTSS_OT_fix_normals,
    WTSS_OT_load_template,
    WTSS_OT_auto_match,
    WTSS_OT_assign,
    WTSS_OT_exclude,
    WTSS_OT_reset_match,
    WTSS_OT_cycle_uv,
    WTSS_OT_recolor,
    WTSS_OT_pattern,
    WTSS_OT_revert,
    WTSS_OT_undo,
    WTSS_OT_make_shape,
    WTSS_OT_add_projector,
    WTSS_OT_apply_decal,
    WTSS_OT_export,
    WTSS_UL_targets,
    WTSS_PT_rip,
    WTSS_PT_template,
    WTSS_PT_base_paint,
    WTSS_PT_decal,
    WTSS_PT_export,
)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.wtss = PointerProperty(type=WTSS_Props)
    if _depsgraph_handler not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_depsgraph_handler)
    if _load_handler not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_load_handler)


def unregister():
    if _depsgraph_handler in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_depsgraph_handler)
    if _load_handler in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_load_handler)
    del bpy.types.Scene.wtss
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
