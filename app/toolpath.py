"""Reads a sliced print and draws what should be on the plate at a given progress.

``parse_gcode`` turns gcode into extrusion segments, each tagged with what it
belongs to (part, support or prime tower) and the progress percentage (from
the slicer's ``M73 P`` lines, which is what the printer reports) at which it is
printed. ``render`` draws the segments printed up to a progress from two
viewpoints, with the most recent layers highlighted and what is still to come
faintly behind, so Claude can tell expected supports and shapes from a failure.

Needs numpy and Pillow.
"""

from __future__ import annotations

import io
import math
import re
from array import array
from dataclasses import dataclass
from typing import Iterable

import numpy as np
from PIL import Image, ImageDraw

PART, SUPPORT, TOWER = 0, 1, 2
SKIP = 255
BED_RE = re.compile(rb"^; printable_area = (.+)$")
HEIGHT_RE = re.compile(rb"^; (?:max_z_height|printable_height):? =? ?([0-9.]+)")
MAX_POINTS = 2_000_000

COLORS = {
    "background": (24, 26, 31),
    "bed": (38, 52, 74),
    "bed_line": (70, 92, 125),
    "ghost": (66, 70, 80),
    PART: np.array((214, 214, 220), dtype=np.float32),
    SUPPORT: np.array((245, 150, 40), dtype=np.float32),
    TOWER: np.array((160, 125, 230), dtype=np.float32),
    "recent": np.array((240, 60, 90), dtype=np.float32),
    "text": (220, 222, 228),
}


def feature_kind(name: str) -> int:
    """Maps a slicer feature comment to what the segment belongs to."""
    lower = name.strip().lower()
    if "support" in lower:
        return SUPPORT
    if "prime tower" in lower or "wipe tower" in lower:
        return TOWER
    if lower in ("custom", "") or "purge" in lower:
        return SKIP
    return PART


@dataclass
class Toolpath:
    """The extrusion segments of one sliced plate."""

    x0: np.ndarray
    y0: np.ndarray
    x1: np.ndarray
    y1: np.ndarray
    z: np.ndarray
    kind: np.ndarray
    pct: np.ndarray
    bed: tuple[float, float, float, float]
    height: float

    def __len__(self) -> int:
        return int(self.z.size)

    def save(self, path: str) -> None:
        np.savez_compressed(
            path, x0=self.x0, y0=self.y0, x1=self.x1, y1=self.y1, z=self.z, kind=self.kind, pct=self.pct,
            bed=np.array(self.bed, dtype=np.float32), height=np.array([self.height], dtype=np.float32),
        )

    @classmethod
    def load(cls, path: str) -> "Toolpath":
        with np.load(path) as data:
            return cls(
                data["x0"], data["y0"], data["x1"], data["y1"], data["z"], data["kind"], data["pct"],
                tuple(float(v) for v in data["bed"]), float(data["height"][0]),
            )

    def z_at(self, progress: float) -> float:
        """The height of the last layer printed at a progress percentage."""
        printed = self.z[self.pct <= progress]
        return float(printed.max()) if printed.size else 0.0

    def has_support(self) -> bool:
        return bool((self.kind == SUPPORT).any())


def parse_gcode(lines: Iterable[bytes]) -> Toolpath:
    """Reads extrusion moves, features and progress marks from gcode lines (bytes)."""
    cols = {name: array("f") for name in ("x0", "y0", "x1", "y1", "z")}
    kinds, pcts = array("B"), array("B")
    x = y = z = 0.0
    e_relative, xyz_relative = True, False
    e_last = 0.0
    kind, pct = SKIP, 0
    bed = None
    height = 0.0

    def add(ax: float, ay: float, bx: float, by: float) -> None:
        cols["x0"].append(ax)
        cols["y0"].append(ay)
        cols["x1"].append(bx)
        cols["y1"].append(by)
        cols["z"].append(z)
        kinds.append(kind)
        pcts.append(pct)

    for raw in lines:
        first = raw[:1]
        if first == b"G":
            code = raw.split(b";", 1)[0].split()
            if not code:
                continue
            cmd = code[0]
            if cmd in (b"G1", b"G0", b"G2", b"G3"):
                words = {}
                for word in code[1:]:
                    try:
                        words[word[:1]] = float(word[1:])
                    except ValueError:
                        continue
                nx, ny, nz = x, y, z
                if xyz_relative:
                    nx += words.get(b"X", 0.0)
                    ny += words.get(b"Y", 0.0)
                    nz += words.get(b"Z", 0.0)
                else:
                    nx = words.get(b"X", x)
                    ny = words.get(b"Y", y)
                    nz = words.get(b"Z", z)
                e = words.get(b"E")
                if e is not None and not e_relative:
                    e, e_last = e - e_last, e
                extruding = e is not None and e > 0 and kind != SKIP
                if extruding:
                    z = nz  # a move that extrudes while rising (spiral vase) is drawn at its end height
                if extruding and cmd in (b"G2", b"G3") and (b"I" in words or b"J" in words):
                    cx, cy = x + words.get(b"I", 0.0), y + words.get(b"J", 0.0)
                    radius = math.hypot(x - cx, y - cy)
                    start = math.atan2(y - cy, x - cx)
                    end = math.atan2(ny - cy, nx - cx)
                    sweep = end - start
                    if cmd == b"G2" and sweep >= 0:
                        sweep -= 2 * math.pi
                    elif cmd == b"G3" and sweep <= 0:
                        sweep += 2 * math.pi
                    steps = max(2, int(abs(sweep) * radius / 1.0) + 1)
                    px, py = x, y
                    for i in range(1, steps + 1):
                        angle = start + sweep * i / steps
                        qx, qy = (nx, ny) if i == steps else (cx + radius * math.cos(angle), cy + radius * math.sin(angle))
                        add(px, py, qx, qy)
                        px, py = qx, qy
                elif extruding and (nx != x or ny != y):
                    add(x, y, nx, ny)
                x, y, z = nx, ny, nz
            elif cmd == b"G90":
                xyz_relative = False
            elif cmd == b"G91":
                xyz_relative = True
            elif cmd == b"G92":
                for word in code[1:]:
                    if word[:1] == b"E":
                        try:
                            e_last = float(word[1:])
                        except ValueError:
                            pass
        elif first == b";":
            if raw.startswith(b"; FEATURE:"):
                kind = feature_kind(raw[10:].decode("utf-8", "replace"))
            elif bed is None and raw.startswith(b"; printable_area"):
                match = BED_RE.match(raw.rstrip())
                if match:
                    bed = _bed(match.group(1))
            elif raw.startswith((b"; max_z_height", b"; printable_height")) and not height:
                match = HEIGHT_RE.match(raw)
                if match:
                    height = float(match.group(1))
        elif first == b"M":
            if raw.startswith(b"M73 P"):
                try:
                    pct = min(max(int(raw[5:].split()[0]), 0), 100)
                except (ValueError, IndexError):
                    pass
            elif raw.startswith(b"M83"):
                e_relative = True
            elif raw.startswith(b"M82"):
                e_relative = False

    arrays = {name: np.frombuffer(col, dtype=np.float32).copy() for name, col in cols.items()}
    kind_arr = np.frombuffer(kinds, dtype=np.uint8).copy()
    pct_arr = np.frombuffer(pcts, dtype=np.uint8).copy()
    if bed is None:
        if arrays["x0"].size:
            xs = np.concatenate([arrays["x0"], arrays["x1"]])
            ys = np.concatenate([arrays["y0"], arrays["y1"]])
            bed = (float(xs.min()) - 20, float(xs.max()) + 20, float(ys.min()) - 20, float(ys.max()) + 20)
        else:
            bed = (0.0, 256.0, 0.0, 256.0)
    model_top = float(arrays["z"].max()) if arrays["z"].size else 0.0
    return Toolpath(arrays["x0"], arrays["y0"], arrays["x1"], arrays["y1"], arrays["z"], kind_arr, pct_arr, bed, model_top or height)


def _bed(spec: bytes) -> tuple[float, float, float, float] | None:
    points = []
    for pair in spec.decode("ascii", "replace").split(","):
        try:
            px, py = pair.split("x")
            points.append((float(px), float(py)))
        except ValueError:
            return None
    if not points:
        return None
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return (min(xs), max(xs), min(ys), max(ys))


# Rendering


def _camera(bed, height, azimuth_deg: float, elevation_deg: float):
    cx, cy = (bed[0] + bed[1]) / 2, (bed[2] + bed[3]) / 2
    target = np.array([cx, cy, height * 0.35], dtype=np.float64)
    distance = 2.4 * max(bed[1] - bed[0], bed[3] - bed[2], height)
    az, el = math.radians(azimuth_deg), math.radians(elevation_deg)
    position = target + distance * np.array([math.sin(az) * math.cos(el), -math.cos(az) * math.cos(el), math.sin(el)])
    forward = target - position
    forward /= np.linalg.norm(forward)
    right = np.cross(forward, np.array([0.0, 0.0, 1.0]))
    right /= np.linalg.norm(right)
    up = np.cross(right, forward)
    return position, right, up, forward


def _project(points: np.ndarray, camera) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    position, right, up, forward = camera
    rel = points - position
    depth = rel @ forward
    depth = np.maximum(depth, 1e-3)
    return (rel @ right) / depth, (rel @ up) / depth, depth


def _sample(tp: Toolpath, mask: np.ndarray, step: float) -> tuple[np.ndarray, np.ndarray]:
    """Points along the masked segments, about ``step`` mm apart, with each point's segment index."""
    index = np.nonzero(mask)[0]
    if index.size == 0:
        return np.zeros((0, 3)), index
    x0, y0, x1, y1 = tp.x0[index], tp.y0[index], tp.x1[index], tp.y1[index]
    length = np.hypot(x1 - x0, y1 - y0)
    count = np.maximum(1, np.ceil(length / step)).astype(np.int64)
    which = np.repeat(np.arange(index.size), count)
    offset = np.arange(count.sum()) - np.repeat(np.cumsum(count) - count, count)
    t = (offset + 0.5) / count[which]
    points = np.empty((which.size, 3), dtype=np.float64)
    points[:, 0] = x0[which] + (x1[which] - x0[which]) * t
    points[:, 1] = y0[which] + (y1[which] - y0[which]) * t
    points[:, 2] = tp.z[index][which]
    return points, index[which]


def _panel(tp: Toolpath, progress: float, azimuth: float, elevation: float, size: tuple[int, int], title: str) -> Image.Image:
    width, height_px = size
    camera = _camera(tp.bed, tp.height, azimuth, elevation)
    bx0, bx1, by0, by1 = tp.bed
    corners = np.array([[bx0, by0, 0], [bx1, by0, 0], [bx1, by1, 0], [bx0, by1, 0]], dtype=np.float64)
    box = np.vstack([corners, corners + [0, 0, max(tp.height, 1.0)]])
    u, v, _ = _project(box, camera)
    margin = 0.06
    scale = min(width * (1 - 2 * margin) / (u.max() - u.min()), (height_px - 40) * (1 - 2 * margin) / (v.max() - v.min()))
    u_mid, v_mid = (u.max() + u.min()) / 2, (v.max() + v.min()) / 2

    def to_pixels(uu, vv):
        return (width / 2 + (uu - u_mid) * scale), ((height_px - 30) / 2 + 30 - (vv - v_mid) * scale)

    image = Image.new("RGB", size, COLORS["background"])
    draw = ImageDraw.Draw(image)
    cu, cv, _ = _project(corners, camera)
    px, py = to_pixels(cu, cv)
    draw.polygon(list(zip(px.tolist(), py.tolist())), fill=COLORS["bed"], outline=COLORS["bed_line"])
    for frac in (0.25, 0.5, 0.75):
        for a, b in (
            ([bx0 + (bx1 - bx0) * frac, by0, 0], [bx0 + (bx1 - bx0) * frac, by1, 0]),
            ([bx0, by0 + (by1 - by0) * frac, 0], [bx1, by0 + (by1 - by0) * frac, 0]),
        ):
            lu, lv, _ = _project(np.array([a, b], dtype=np.float64), camera)
            lx, ly = to_pixels(lu, lv)
            draw.line(list(zip(lx.tolist(), ly.tolist())), fill=COLORS["bed_line"], width=1)
    draw.text((10, 8), title, fill=COLORS["text"])
    pixels = np.asarray(image).copy()

    total = float(np.hypot(tp.x1 - tp.x0, tp.y1 - tp.y0).sum()) if len(tp) else 0.0
    step = max(0.6, total / MAX_POINTS)
    printed = tp.pct <= progress
    z_now = tp.z_at(progress)

    ghost, _ = _sample(tp, ~printed, step * 2)
    _splat(pixels, ghost, None, camera, to_pixels, COLORS["ghost"], dot=1)

    points, seg = _sample(tp, printed, step)
    if points.size:
        kind = tp.kind[seg]
        colors = np.empty((points.shape[0], 3), dtype=np.float32)
        for k in (PART, SUPPORT, TOWER):
            colors[kind == k] = COLORS[k]
        shade = 0.55 + 0.45 * (points[:, 2] / max(tp.height, 1.0))
        colors *= shade[:, None].astype(np.float32)
        recent = points[:, 2] >= z_now - 1.2
        colors[recent] = COLORS["recent"]
        _splat(pixels, points, colors, camera, to_pixels, None, dot=2)
    return Image.fromarray(pixels)


def _splat(pixels, points, colors, camera, to_pixels, flat_color, dot: int) -> None:
    if points.size == 0:
        return
    u, v, depth = _project(points, camera)
    px, py = to_pixels(u, v)
    px, py = np.rint(px).astype(np.int64), np.rint(py).astype(np.int64)
    order = np.argsort(-depth, kind="stable")
    px, py = px[order], py[order]
    color = None if colors is None else np.clip(colors[order], 0, 255).astype(np.uint8)
    height, width = pixels.shape[:2]
    for dx in range(dot):
        for dy in range(dot):
            qx, qy = px + dx, py + dy
            ok = (qx >= 0) & (qx < width) & (qy >= 0) & (qy < height)
            if color is None:
                pixels[qy[ok], qx[ok]] = flat_color
            else:
                pixels[qy[ok], qx[ok]] = color[ok]


DEFAULT_VIEW = (-35.0, 30.0)
"""Azimuth and elevation of the overview used when no camera is given."""


def _pinhole(cam, points: np.ndarray, z_now: float, full_aspect: float, crop, size):
    """Projects points through a calibrated camera (see cameras.py) into a panel showing the camera's crop.

    Returns pixel x, pixel y, depth and whether each point is in front of the
    camera within the range where the lens model holds.
    """
    yaw, pitch, roll = (math.radians(v) for v in (cam.yaw, cam.pitch, cam.roll))
    forward = np.array([math.sin(yaw) * math.cos(pitch), math.cos(yaw) * math.cos(pitch), math.sin(pitch)])
    right = np.cross(forward, [0.0, 0.0, 1.0])
    right /= np.linalg.norm(right)
    up = np.cross(right, forward)
    right, up = math.cos(roll) * right + math.sin(roll) * up, -math.sin(roll) * right + math.cos(roll) * up
    # With a sinking bed the camera rises against the plate by the height printed so far.
    position = np.array([cam.x, cam.y, cam.z + (z_now if cam.bed_drops else 0.0)])
    rel = points - position
    depth = rel @ forward
    safe = np.where(depth > 1.0, depth, 1.0)
    x, y = (rel @ right) / safe, (rel @ up) / safe
    r2 = x * x + y * y
    limit = -1.0 / (3.0 * cam.k1) if cam.k1 < 0 else 25.0  # beyond this the distortion folds back
    scale = 1.0 + cam.k1 * r2
    focal = 0.5 / math.tan(math.radians(cam.hfov) / 2)  # relative to the full frame's width
    un = 0.5 + focal * x * scale
    vn = 0.5 - focal * full_aspect * y * scale
    cx, cy, cw, ch = crop
    width, height = size
    px = (un - cx) / cw * width
    py = (vn - cy) / ch * height
    return px, py, depth, (depth > 1.0) & (r2 < limit)


def _splat_pixels(pixels, px, py, depth, colors, flat_color, dot: int) -> None:
    px, py = np.rint(px).astype(np.int64), np.rint(py).astype(np.int64)
    order = np.argsort(-depth, kind="stable")
    px, py = px[order], py[order]
    color = None if colors is None else np.clip(colors[order], 0, 255).astype(np.uint8)
    height, width = pixels.shape[:2]
    for dx in range(dot):
        for dy in range(dot):
            qx, qy = px + dx, py + dy
            ok = (qx >= 0) & (qx < width) & (qy >= 0) & (qy < height)
            if color is None:
                pixels[qy[ok], qx[ok]] = flat_color
            else:
                pixels[qy[ok], qx[ok]] = color[ok]


def _point_colors(tp: Toolpath, points: np.ndarray, seg: np.ndarray, z_now: float) -> np.ndarray:
    kind = tp.kind[seg]
    colors = np.empty((points.shape[0], 3), dtype=np.float32)
    for k in (PART, SUPPORT, TOWER):
        colors[kind == k] = COLORS[k]
    shade = 0.55 + 0.45 * (points[:, 2] / max(tp.height, 1.0))
    colors *= shade[:, None].astype(np.float32)
    colors[points[:, 2] >= z_now - 1.2] = COLORS["recent"]
    return colors


def _camera_panel(tp: Toolpath, progress: float, cam, full_aspect: float, crop, size, title: str) -> Image.Image:
    """The plate as the printer's own camera sees it, cropped like PrintGuard crops its photos."""
    z_now = tp.z_at(progress)
    image = Image.new("RGB", size, COLORS["background"])
    draw = ImageDraw.Draw(image)
    bx0, bx1, by0, by1 = tp.bed
    edge = []
    for (ax, ay), (bx, by) in zip(((bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)), ((bx1, by0), (bx1, by1), (bx0, by1), (bx0, by0))):
        for t in np.linspace(0.0, 1.0, 40, endpoint=False):
            edge.append((ax + (bx - ax) * t, ay + (by - ay) * t, 0.0))
    ex, ey, _, ok = _pinhole(cam, np.array(edge), z_now, full_aspect, crop, size)
    outline = [(float(a), float(b)) for a, b, k in zip(ex, ey, ok) if k]
    if len(outline) >= 3:
        draw.polygon(outline, fill=COLORS["bed"], outline=COLORS["bed_line"])
    pixels = np.asarray(image).copy()
    total = float(np.hypot(tp.x1 - tp.x0, tp.y1 - tp.y0).sum()) if len(tp) else 0.0
    step = max(0.6, total / MAX_POINTS)
    printed = tp.pct <= progress
    ghost, _ = _sample(tp, ~printed, step * 2)
    if ghost.size:
        gx, gy, gd, gok = _pinhole(cam, ghost, z_now, full_aspect, crop, size)
        _splat_pixels(pixels, gx[gok], gy[gok], gd[gok], None, COLORS["ghost"], dot=1)
    points, seg = _sample(tp, printed, step)
    if points.size:
        colors = _point_colors(tp, points, seg, z_now)
        px, py, depth, ok = _pinhole(cam, points, z_now, full_aspect, crop, size)
        _splat_pixels(pixels, px[ok], py[ok], depth[ok], colors[ok], None, dot=2)
    image = Image.fromarray(pixels)
    ImageDraw.Draw(image).text((10, 8), title, fill=COLORS["text"])
    return image


def render(
    tp: Toolpath,
    progress: float,
    view: tuple[float, float] = DEFAULT_VIEW,
    panel: tuple[int, int] = (640, 540),
    camera=None,
    crop: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0),
    full_aspect: float = 16 / 9,
) -> bytes:
    """Draws the plate at a progress percentage from the camera's viewpoint and from higher up, as a JPEG.

    With a ``camera`` (cameras.Camera) the first view is that camera's,
    cropped like the photos (``crop`` as fractions x, y, w, h of the full frame,
    whose width over height is ``full_aspect``). Without one it is an overview
    from ``view`` (azimuth, elevation).
    """
    z_now = tp.z_at(progress)
    if camera is not None:
        height = panel[1]
        width = max(200, int(round(height * full_aspect * crop[2] / crop[3])))
        left = _camera_panel(tp, progress, camera, full_aspect, crop, (width, height), "As the printer's camera sees it")
    else:
        left = _panel(tp, progress, view[0], view[1], panel, "About from where the camera is")
    right = _panel(tp, progress, 0.0, 65.0, panel, "From the front and higher up, to see inside and behind")
    sheet = Image.new("RGB", (left.width + right.width + 6, panel[1] + 34), COLORS["background"])
    sheet.paste(left, (0, 0))
    sheet.paste(right, (left.width + 6, 0))
    legend = (
        f"Sliced print at {progress:.0f}% (layer at {z_now:.1f} of {tp.height:.1f} mm). "
        "Grey: part. Orange: support. Purple: prime tower. Red: last layers printed. Dim: still to print."
    )
    ImageDraw.Draw(sheet).text((10, panel[1] + 10), legend, fill=COLORS["text"])
    out = io.BytesIO()
    sheet.save(out, format="JPEG", quality=88)
    return out.getvalue()


def thumbnail_jpeg(png: bytes, max_side: int = 640) -> bytes:
    """The slicer's plate picture as a JPEG on a dark background."""
    image = Image.open(io.BytesIO(png))
    image.load()
    if image.mode in ("RGBA", "LA", "P"):
        image = image.convert("RGBA")
        backdrop = Image.new("RGBA", image.size, COLORS["background"] + (255,))
        backdrop.alpha_composite(image)
        image = backdrop
    image = image.convert("RGB")
    image.thumbnail((max_side, max_side))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=88)
    return out.getvalue()
