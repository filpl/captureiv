"""Generate the sample project data used in the promo recording.

Everything here is sample content for a fictional project ("Harbor Street Offices"):
  - a Level 1 floor-plan drawing (PNG)               -> Site walkthrough, 2D drawings
  - a 4-storey building model under construction (GLB) -> Site walkthrough, 3D model viewer
  - a georeferenced laser scan of the same building (LAS) -> Laser scans / point clouds

The 360° panorama is rendered from the GLB by render_pano.html (see README).
Run:  python gen_assets.py <out_dir>
"""
import json
import struct
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "out")
OUT.mkdir(parents=True, exist_ok=True)

# Building: 48 m x 24 m footprint, 8 m column grid, 4 levels of 4 m.
W, D, H, LEVELS, GRID = 48.0, 24.0, 4.0, 4, 8.0


# ------------------------------------------------------------------ floor plan
def floor_plan(path):
    S = 60  # px per metre
    pad_l, pad_t = 260, 260
    img = Image.new("RGB", (int(W * S) + 1300, int(D * S) + 560), "white")
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 34)
        bold = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 44)
        big = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 120)
        small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 26)
    except OSError:
        font = bold = big = small = ImageFont.load_default()
    X = lambda m: pad_l + m * S
    Y = lambda m: pad_t + m * S
    grey, blue = (150, 160, 175), (90, 140, 220)
    # grid lines + bubbles
    for i in range(int(W / GRID) + 1):
        x = X(i * GRID)
        d.line([(x, Y(-2.6)), (x, Y(D + 2.6))], fill=grey, width=2)
        d.ellipse([x - 34, Y(-3.8) - 34, x + 34, Y(-3.8) + 34], outline=(60, 70, 90), width=3)
        d.text((x, Y(-3.8)), "ABCDEFG"[i], fill=(30, 40, 60), font=font, anchor="mm")
    for j in range(int(D / GRID) + 1):
        y = Y(j * GRID)
        d.line([(X(-2.6), y), (X(W + 2.6), y)], fill=grey, width=2)
        d.ellipse([X(-3.8) - 34, y - 34, X(-3.8) + 34, y + 34], outline=(60, 70, 90), width=3)
        d.text((X(-3.8), y), str(j + 1), fill=(30, 40, 60), font=font, anchor="mm")
    # exterior wall
    d.rectangle([X(0), Y(0), X(W), Y(D)], outline=(15, 20, 30), width=14)
    # interior partitions (x0, y0, x1, y1)
    walls = [(16, 0, 16, 10), (32, 0, 32, 10), (0, 10, 48, 10), (0, 14, 48, 14),
             (12, 14, 12, 24), (24, 14, 24, 18), (36, 14, 36, 24), (24, 18, 36, 18)]
    for x0, y0, x1, y1 in walls:
        d.line([(X(x0), Y(y0)), (X(x1), Y(y1))], fill=(25, 30, 40), width=7)
    # door gaps on the corridor
    for gx in (6, 22, 40):
        d.line([(X(gx), Y(10)), (X(gx + 1.6), Y(10))], fill="white", width=11)
        d.arc([X(gx), Y(10) - 1.6 * S, X(gx) + 3.2 * S, Y(10) + 1.6 * S], 180, 270, fill=blue, width=3)
    for gx in (4, 18, 30, 42):
        d.line([(X(gx), Y(14)), (X(gx + 1.6), Y(14))], fill="white", width=11)
    # columns
    for i in range(int(W / GRID) + 1):
        for j in range(int(D / GRID) + 1):
            cx, cy = X(i * GRID), Y(j * GRID)
            d.rectangle([cx - 14, cy - 14, cx + 14, cy + 14], fill=(30, 35, 45))
    # stair + lift core
    d.rectangle([X(24.4), Y(18.4), X(30), Y(23.6)], outline=(25, 30, 40), width=4)
    for k in range(10):
        d.line([(X(24.4), Y(18.4 + k * 0.52)), (X(30), Y(18.4 + k * 0.52))], fill=grey, width=2)
    d.rectangle([X(30.4), Y(18.4), X(35.6), Y(23.6)], outline=(25, 30, 40), width=4)
    d.line([(X(30.4), Y(18.4)), (X(35.6), Y(23.6))], fill=grey, width=2)
    d.line([(X(35.6), Y(18.4)), (X(30.4), Y(23.6))], fill=grey, width=2)
    rooms = [(8, 5, "LOBBY 101"), (24, 5, "OPEN OFFICE 102"), (40, 5, "TENANT 103"), (24, 12, "CORRIDOR"),
             (6, 19, "UNIT 104"), (18, 19, "MEETING 105"), (27.2, 16, "STAIR 1"), (33, 16, "LIFT"),
             (42, 19, "UNIT 106")]
    for x, y, label in rooms:
        d.text((X(x), Y(y)), label, fill=(40, 50, 70), font=font, anchor="mm")
    # dimension line
    d.line([(X(0), Y(D + 3.6)), (X(W), Y(D + 3.6))], fill=(60, 70, 90), width=2)
    d.text((X(W / 2), Y(D + 4.3)), "48 000", fill=(60, 70, 90), font=small, anchor="mm")
    # title block
    tb = int(W * S) + pad_l + 330
    d.rectangle([tb, 60, img.width - 60, img.height - 60], outline=(20, 25, 35), width=5)
    d.text((tb + 40, 120), "CAPTURE IV", fill=(20, 25, 35), font=bold)
    d.text((tb + 40, 190), "HARBOR STREET OFFICES", fill=(60, 70, 90), font=small)
    d.text((tb + 40, 230), "LEVEL 1 FLOOR PLAN", fill=(60, 70, 90), font=small)
    d.text((tb + 40, 270), "SCALE 1:100", fill=(60, 70, 90), font=small)
    d.line([(tb, img.height - 380), (img.width - 60, img.height - 380)], fill=(20, 25, 35), width=4)
    d.text((tb + 40, img.height - 350), "SAMPLE DRAWING", fill=(60, 70, 90), font=small)
    d.text((tb + 40, img.height - 270), "A-101", fill=(20, 25, 35), font=big)
    img.save(path, optimize=True)


# ------------------------------------------------------------------ GLB model
class Mesh:
    def __init__(self):
        self.parts = {}  # material -> (positions, normals, indices)

    def box(self, mat, x0, y0, z0, x1, y1, z1):
        """Axis-aligned box; model is Y-up (x east, y up, z south)."""
        P, N, I = self.parts.setdefault(mat, ([], [], []))
        faces = [((1, 0, 0), [(x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)]),
                 ((-1, 0, 0), [(x0, y0, z1), (x0, y1, z1), (x0, y1, z0), (x0, y0, z0)]),
                 ((0, 1, 0), [(x0, y1, z0), (x0, y1, z1), (x1, y1, z1), (x1, y1, z0)]),
                 ((0, -1, 0), [(x0, y0, z1), (x0, y0, z0), (x1, y0, z0), (x1, y0, z1)]),
                 ((0, 0, 1), [(x1, y0, z1), (x1, y1, z1), (x0, y1, z1), (x0, y0, z1)]),
                 ((0, 0, -1), [(x0, y0, z0), (x0, y1, z0), (x1, y1, z0), (x1, y0, z0)])]
        for n, quad in faces:
            base = len(P)
            P.extend(quad); N.extend([n] * 4)
            I.extend([base, base + 1, base + 2, base, base + 2, base + 3])


MATERIALS = {
    "concrete": ([0.72, 0.72, 0.70, 1], 0.0, 0.9),
    "slab_edge": ([0.60, 0.61, 0.62, 1], 0.0, 0.9),
    "steel": ([0.95, 0.68, 0.10, 1], 0.6, 0.45),
    "glass": ([0.35, 0.55, 0.78, 0.55], 0.1, 0.08),
    "mullion": ([0.18, 0.20, 0.24, 1], 0.5, 0.4),
    "drywall": ([0.90, 0.89, 0.86, 1], 0.0, 0.95),
    "stud": ([0.70, 0.73, 0.78, 1], 0.7, 0.4),
    "ground": ([0.42, 0.38, 0.32, 1], 0.0, 1.0),
    "duct": ([0.80, 0.82, 0.85, 1], 0.8, 0.35),
    "pipe": ([0.15, 0.55, 0.30, 1], 0.2, 0.5),
}


def building_mesh():
    m = Mesh()
    t = 0.3  # slab thickness
    m.box("ground", -14, -0.4, -12, W + 14, 0.0, D + 12)
    for lv in range(LEVELS + 1):
        y = lv * H
        if lv < LEVELS:
            m.box("concrete", 0, y, 0, W, y + t, D)  # slab
        elif lv == LEVELS:
            m.box("concrete", 0, y, 0, W * 0.5, y + t, D)  # roof partly poured
    for i in range(int(W / GRID) + 1):
        for j in range(int(D / GRID) + 1):
            x, z = i * GRID, j * GRID
            for lv in range(LEVELS):
                mat = "steel" if lv == LEVELS - 1 else "concrete"
                s = 0.28 if mat == "steel" else 0.4
                m.box(mat, x - s, lv * H + t, z - s, x + s, (lv + 1) * H, z + s)
    # steel beams on top level
    for j in range(int(D / GRID) + 1):
        m.box("steel", 0, LEVELS * H - 0.5, j * GRID - 0.15, W, LEVELS * H, j * GRID + 0.15)
    for i in range(int(W / GRID) + 1):
        m.box("steel", i * GRID - 0.15, LEVELS * H - 0.5, 0, i * GRID + 0.15, LEVELS * H, D)
    # curtain wall on level 1-2 (south + east faces), glass + mullions
    for lv in (0, 1):
        y0, y1 = lv * H + t, (lv + 1) * H
        m.box("glass", 0, y0, D - 0.06, W, y1, D)
        m.box("glass", W - 0.06, y0, 0, W, y1, D)
        for k in range(int(W / 2) + 1):
            m.box("mullion", k * 2 - 0.05, y0, D - 0.12, k * 2 + 0.05, y1, D + 0.04)
        for k in range(int(D / 2) + 1):
            m.box("mullion", W - 0.12, y0, k * 2 - 0.05, W + 0.04, y1, k * 2 + 0.05)
        m.box("mullion", 0, y1 - 0.12, D - 0.12, W, y1, D + 0.04)
    # level 1 partitions: drywall on some, exposed studs on others
    walls = [(16, 0, 16, 10, "drywall"), (32, 0, 32, 10, "stud"), (0, 10, 48, 10, "drywall"),
             (0, 14, 48, 14, "stud"), (12, 14, 12, 24, "drywall"), (36, 14, 36, 24, "stud")]
    for x0, z0, x1, z1, kind in walls:
        y0, y1 = t, H - 0.1
        if kind == "drywall":
            m.box("drywall", min(x0, x1) - 0.08, y0, min(z0, z1) - 0.08, max(x0, x1) + 0.08, y1, max(z0, z1) + 0.08)
        else:
            length = max(abs(x1 - x0), abs(z1 - z0))
            for k in range(int(length / 0.6) + 1):
                if x0 == x1:
                    m.box("stud", x0 - 0.05, y0, z0 + k * 0.6 - 0.02, x0 + 0.05, y1, z0 + k * 0.6 + 0.02)
                else:
                    m.box("stud", x0 + k * 0.6 - 0.02, y0, z0 - 0.05, x0 + k * 0.6 + 0.02, y1, z0 + 0.05)
            if x0 == x1:
                m.box("stud", x0 - 0.05, y0, z0, x0 + 0.05, y0 + 0.06, z1)
                m.box("stud", x0 - 0.05, y1 - 0.06, z0, x0 + 0.05, y1, z1)
            else:
                m.box("stud", x0, y0, z0 - 0.05, x1, y0 + 0.06, z0 + 0.05)
                m.box("stud", x0, y1 - 0.06, z0 - 0.05, x1, y1, z0 + 0.05)
    # MEP under level 2 slab: a duct run along the corridor and a sprinkler main
    m.box("duct", 0.5, H - 0.9, 11.4, W - 0.5, H - 0.4, 12.6)
    m.box("pipe", 0.5, H - 0.32, 13.2, W - 0.5, H - 0.2, 13.32)
    return m


def write_glb(mesh, path):
    names = list(mesh.parts)
    bin_chunks, accessors, views, meshes_prims = [], [], [], []
    offset = 0

    def add(data, target, comp, typ, count, minv=None, maxv=None):
        nonlocal offset
        raw = data.tobytes()
        raw += b"\x00" * ((4 - len(raw) % 4) % 4)
        views.append({"buffer": 0, "byteOffset": offset, "byteLength": len(data.tobytes()), "target": target})
        acc = {"bufferView": len(views) - 1, "componentType": comp, "count": count, "type": typ}
        if minv is not None:
            acc["min"], acc["max"] = minv, maxv
        accessors.append(acc)
        bin_chunks.append(raw)
        offset += len(raw)
        return len(accessors) - 1

    for mat_index, name in enumerate(names):
        P, N, I = mesh.parts[name]
        p = np.asarray(P, dtype=np.float32); n = np.asarray(N, dtype=np.float32)
        idx = np.asarray(I, dtype=np.uint32)
        pa = add(p, 34962, 5126, "VEC3", len(p), p.min(0).tolist(), p.max(0).tolist())
        na = add(n, 34962, 5126, "VEC3", len(n))
        ia = add(idx, 34963, 5125, "SCALAR", len(idx))
        meshes_prims.append({"attributes": {"POSITION": pa, "NORMAL": na}, "indices": ia, "material": mat_index})
    materials = []
    for name in names:
        color, metal, rough = MATERIALS[name]
        mat = {"name": name, "pbrMetallicRoughness": {"baseColorFactor": color, "metallicFactor": metal,
                                                       "roughnessFactor": rough}}
        if color[3] < 1:
            mat["alphaMode"] = "BLEND"; mat["doubleSided"] = True
        materials.append(mat)
    gltf = {"asset": {"version": "2.0", "generator": "Capture IV sample"},
            "scene": 0, "scenes": [{"nodes": [0]}],
            "nodes": [{"mesh": 0, "name": "Harbor Street Offices"}],
            "meshes": [{"primitives": meshes_prims}], "materials": materials,
            "accessors": accessors, "bufferViews": views, "buffers": [{"byteLength": offset}]}
    js = json.dumps(gltf, separators=(",", ":")).encode()
    js += b" " * ((4 - len(js) % 4) % 4)
    binary = b"".join(bin_chunks)
    total = 12 + 8 + len(js) + 8 + len(binary)
    with open(path, "wb") as f:
        f.write(struct.pack("<4sII", b"glTF", 2, total))
        f.write(struct.pack("<I4s", len(js), b"JSON")); f.write(js)
        f.write(struct.pack("<I4s", len(binary), b"BIN\x00")); f.write(binary)


# ------------------------------------------------------------------ LAS scan
def laser_scan(mesh, path, total=1_400_000, seed=7):
    """Sample points on every model surface (area weighted) plus a site around it, georeferenced in
    UTM 18N near the demo site so the scan overlay lands on the site map."""
    import laspy
    from pyproj import CRS, Transformer
    rng = np.random.default_rng(seed)
    tris, cols = [], []
    for name, (P, N, I) in mesh.parts.items():
        if name == "ground":
            continue
        p = np.asarray(P, dtype=np.float64); idx = np.asarray(I).reshape(-1, 3)
        t = p[idx]
        tris.append(t)
        c = np.asarray(MATERIALS[name][0][:3])
        if name == "glass":
            c = np.array([0.45, 0.62, 0.80])
        cols.append(np.repeat(c[None], len(t), 0))
    tris = np.concatenate(tris); cols = np.concatenate(cols)
    area = 0.5 * np.linalg.norm(np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]), axis=1)
    n_bld = int(total * 0.62)
    pick = rng.choice(len(tris), n_bld, p=area / area.sum())
    u, v = rng.random(n_bld), rng.random(n_bld)
    flip = u + v > 1; u[flip], v[flip] = 1 - u[flip], 1 - v[flip]
    t = tris[pick]
    pts = t[:, 0] + u[:, None] * (t[:, 1] - t[:, 0]) + v[:, None] * (t[:, 2] - t[:, 0])
    rgb = cols[pick] * rng.uniform(0.85, 1.1, (n_bld, 1))
    # site: graded dirt, gravel laydown, a few stockpiles, parked equipment
    n_site = total - n_bld
    gx = rng.uniform(-9, W + 9, n_site); gz = rng.uniform(-9, D + 9, n_site)
    gy = 0.05 * np.sin(gx / 7) + 0.04 * np.cos(gz / 5)
    for cx, cz, r, h in ((-5, -5, 4, 1.6), (W + 5, D + 5, 4, 2.0), (W + 5, -5, 3, 1.2)):
        dist = np.hypot(gx - cx, gz - cz)
        gy += np.clip(1 - dist / r, 0, None) ** 1.5 * h
    inside = (gx > -0.3) & (gx < W + 0.3) & (gz > -0.3) & (gz < D + 0.3)
    gx, gy, gz = gx[~inside], gy[~inside], gz[~inside]
    dirt = np.array([0.55, 0.45, 0.34]) * rng.uniform(0.8, 1.15, (len(gx), 1))
    gravel = (gz < -3) & (gx > 0) & (gx < 30)
    dirt[gravel] = np.array([0.62, 0.62, 0.60]) * rng.uniform(0.8, 1.15, (gravel.sum(), 1))
    pts = np.concatenate([pts, np.stack([gx, gy, gz], 1)])
    rgb = np.concatenate([rgb, dirt])
    # model is Y-up with +z south -> easting = x, northing = -z, elevation = y
    from app_site import SITE_CENTER  # noqa: E402  (lat, lng of the building centre)
    to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32618", always_xy=True)
    e0, n0 = to_utm.transform(SITE_CENTER[1], SITE_CENTER[0])
    east = pts[:, 0] - W / 2 + e0
    north = -(pts[:, 2] - D / 2) + n0
    elev = pts[:, 1] + 110.0
    header = laspy.LasHeader(point_format=3, version="1.4")
    header.offsets = [np.floor(east.min()), np.floor(north.min()), 100.0]
    header.scales = [0.001, 0.001, 0.001]
    header.add_crs(CRS.from_epsg(32618))
    las = laspy.LasData(header)
    las.x, las.y, las.z = east, north, elev
    c = (np.clip(rgb, 0, 1) * 65535).astype("u2")
    las.red, las.green, las.blue = c[:, 0], c[:, 1], c[:, 2]
    las.write(path)
    return len(east)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    floor_plan(OUT / "A-101-level-1-floor-plan.png")
    mesh = building_mesh()
    write_glb(mesh, OUT / "harbor-street-offices.glb")
    print("scan points", laser_scan(mesh, OUT / "harbor-street-scan.las"))
