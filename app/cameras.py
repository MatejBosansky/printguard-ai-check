"""Where a printer's camera sits, so the drawing of the sliced print can match its photos.

A camera is a pinhole with radial lens distortion, placed in the printer's
coordinates: millimetres, x to the right and y to the back from the front left
corner of the printable area, z up from the plate at the first layer. ``yaw`` is
the direction it looks in (0 towards the back, 90 towards the right), ``pitch``
how far it looks down (negative), ``roll`` its tilt about that direction.
``hfov`` is the horizontal field of view of the camera's whole frame, before
PrintGuard's crop, and ``k1`` the radial distortion (negative for the barrel of
a wide-angle lens).

``bed_drops`` says what moves as a print grows. On most enclosed printers the
camera is fixed to the frame and the bed sinks layer by layer, so the plate
moves away from the camera. On bed slingers the bed stays at its height (and
moves back and forth, which a drawing cannot follow) while the print head rises.

The H2 presets were measured from photos of an H2C. The others are estimates
of where the stock camera usually sits; adjust them per printer if the drawing
does not line up with the photos.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace
from typing import Any, Mapping

FIELDS = ("x", "y", "z", "yaw", "pitch", "roll", "hfov", "k1")
RANGES = {
    "x": (-1000.0, 1000.0),
    "y": (-1000.0, 1000.0),
    "z": (-500.0, 1000.0),
    "yaw": (-360.0, 360.0),
    "pitch": (-89.0, 89.0),
    "roll": (-45.0, 45.0),
    "hfov": (20.0, 170.0),
    "k1": (-1.0, 1.0),
}


@dataclass(frozen=True)
class Camera:
    x: float
    y: float
    z: float
    yaw: float
    pitch: float
    roll: float
    hfov: float
    k1: float
    bed_drops: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Preset:
    label: str
    camera: Camera
    measured: bool
    models: tuple[str, ...]  # regular expressions matched against "<provider> <model>", lower case


FRONT_LEFT_DROP = Camera(-25.0, -20.0, 40.0, 45.0, -25.0, 0.0, 80.0, -0.2, True)

PRESETS: dict[str, Preset] = {
    "bambu-h2": Preset(
        "Bambu Lab H2D, H2S, H2C (measured on an H2C)",
        Camera(-56.6, 6.6, 23.4, 54.6, -14.7, 4.7, 75.9, -0.279, True),
        True,
        (r"^bambu h2",),
    ),
    "bambu-x1": Preset("Bambu Lab X1 Carbon, X1E (estimate)", FRONT_LEFT_DROP, False, (r"^bambu x1",)),
    "bambu-p1": Preset("Bambu Lab P1S, P1P (estimate)", FRONT_LEFT_DROP, False, (r"^bambu p1",)),
    "bambu-p2": Preset("Bambu Lab P2S (estimate)", FRONT_LEFT_DROP, False, (r"^bambu p2",)),
    "bambu-a1": Preset(
        "Bambu Lab A1 (estimate)",
        Camera(-60.0, 128.0, 330.0, 90.0, -45.0, 0.0, 90.0, -0.2, False),
        False,
        (r"^bambu a1(?!.*mini)",),
    ),
    "bambu-a1-mini": Preset(
        "Bambu Lab A1 mini (estimate)",
        Camera(-40.0, 150.0, 260.0, 110.0, -50.0, 0.0, 90.0, -0.2, False),
        False,
        (r"^bambu a1.*mini",),
    ),
    "prusa-core-one": Preset(
        "Prusa Core One, Core One L (estimate)",
        Camera(-10.0, -30.0, 60.0, 30.0, -30.0, 0.0, 90.0, -0.2, True),
        False,
        (r"^prusa .*core",),
    ),
    "prusa-xl": Preset(
        "Prusa XL (estimate)",
        Camera(-30.0, -40.0, 80.0, 40.0, -30.0, 0.0, 90.0, -0.2, True),
        False,
        (r"^prusa .*\bxl\b",),
    ),
    "prusa-mk4": Preset(
        "Prusa MK4S, MK4, MK3.9, MK3.5 (estimate)",
        Camera(-40.0, -40.0, 220.0, 40.0, -40.0, 0.0, 90.0, -0.2, False),
        False,
        (r"^prusa .*mk ?[34]",),
    ),
    "prusa-mini": Preset(
        "Prusa MINI, MINI+ (estimate)",
        Camera(-40.0, -40.0, 200.0, 40.0, -40.0, 0.0, 90.0, -0.2, False),
        False,
        (r"^prusa .*mini",),
    ),
    "front-left-drop": Preset("Other: camera at the front left, bed moves down (estimate)", FRONT_LEFT_DROP, False, ()),
    "front-left-fixed": Preset(
        "Other: camera at the front left, bed stays at its height (estimate)",
        Camera(-40.0, -40.0, 220.0, 40.0, -40.0, 0.0, 90.0, -0.2, False),
        False,
        (),
    ),
}
DEFAULT_PRESET = "front-left-drop"
CHOICES = ("auto", *PRESETS, "custom")


def auto_preset(printer: Mapping[str, Any] | None) -> str:
    """The preset for a printer, from its provider and model as PrintGuard reports them."""
    if not printer:
        return DEFAULT_PRESET
    name = f"{printer.get('provider') or ''} {printer.get('model') or ''}".strip().lower()
    for preset_id, preset in PRESETS.items():
        if any(re.search(pattern, name) for pattern in preset.models):
            return preset_id
    return DEFAULT_PRESET


def resolve(settings: Mapping[str, Any] | None, printer: Mapping[str, Any] | None) -> tuple[Camera, str]:
    """The camera a monitor's settings describe, and the preset it came from ("custom" for hand-set values)."""
    settings = settings or {}
    choice = settings.get("preset", "auto")
    if choice == "custom":
        base = PRESETS[auto_preset(printer)].camera
        values = {name: float(settings[name]) for name in FIELDS if isinstance(settings.get(name), (int, float))}
        bed_drops = settings.get("bed_drops")
        return replace(base, **values, bed_drops=base.bed_drops if not isinstance(bed_drops, bool) else bed_drops), "custom"
    preset_id = choice if choice in PRESETS else auto_preset(printer)
    return PRESETS[preset_id].camera, preset_id


def validate(patch: Any) -> dict[str, Any]:
    """Checks a monitor's camera settings from the UI and clamps the numbers."""
    if not isinstance(patch, dict):
        raise ValueError("camera must be an object")
    out: dict[str, Any] = {}
    for key, value in patch.items():
        if key == "preset":
            if value not in CHOICES:
                raise ValueError(f"unknown camera preset {value!r}")
            out[key] = value
        elif key in RANGES:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
                raise ValueError(f"camera {key} must be a number")
            low, high = RANGES[key]
            out[key] = float(min(max(value, low), high))
        elif key == "bed_drops":
            if not isinstance(value, bool):
                raise ValueError("camera bed_drops must be true or false")
            out[key] = value
        else:
            raise ValueError(f"unknown camera setting {key!r}")
    return out


def catalogue() -> list[dict[str, Any]]:
    """The presets for the UI."""
    return [{"id": pid, "label": p.label, "measured": p.measured, **p.camera.as_dict()} for pid, p in PRESETS.items()]
