"""The icon: the dashboard's Penrose tribar, drawn small.

Same figure as static/art.js: three bars of cubes at right angles (along x, then y, then
z), seen from the one side where the open path looks closed. Drawn when asked, so there
is no image file to ship: `svg()` for the browser tab needs nothing, `render()` and
`write_ico()` for the tray and shortcuts need Pillow (the `tray` extra).
"""
from __future__ import annotations

from pathlib import Path

L = 5
#: The cubes, in the order the loop runs through them.
CUBES = ([(i, 0, 0) for i in range(L + 1)] + [(L, j, 0) for j in range(1, L + 1)]
         + [(L, L, k) for k in range(1, L)])
# the three faces the viewer sees of each cube: top, +x, +y
FACES = (((0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)), ((1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1)),
         ((0, 1, 0), (1, 1, 0), (1, 1, 1), (0, 1, 1)))
# brighter than the dashboard's background art: this has to read at 16 px on any taskbar
SHADES = {
    "olive": ((176, 198, 158), (118, 140, 102), (74, 90, 64)),
    "amber": ((240, 200, 136), (196, 152, 92), (138, 108, 66)),
    "bad": ((236, 176, 152), (196, 122, 100), (140, 84, 70)),
    "grey": ((170, 172, 164), (120, 122, 116), (80, 82, 78)),
}
#: Which cubes carry the accent colour in each state: two bands at rest, more under load.
STATES = {
    "idle": ("olive", "amber", (2, 9)),
    "busy": ("olive", "amber", (0, 2, 4, 7, 9, 11, 13)),
    "trouble": ("olive", "bad", (2, 6, 9, 13)),
    "stopped": ("grey", "grey", ()),
}


def _project(x: float, y: float, z: float) -> tuple[float, float]:
    return (x - y) * 0.7071, -(2 * z - x - y) * 0.40825


def faces(box: float, state: str = "idle") -> list[tuple[list[tuple[float, float]], tuple[int, int, int]]]:
    """Every visible face as `(corner points, colour)`, back to front, fitted to a square of
    side `box`."""
    base, accent, hot = STATES.get(state, STATES["idle"])
    pts = [_project(c[0] + dx, c[1] + dy, c[2] + dz) for c in CUBES for dx in (0, 1) for dy in (0, 1) for dz in (0, 1)]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    scale = box * 0.94 / max(max(xs) - min(xs), max(ys) - min(ys))
    ox = box / 2 - (max(xs) + min(xs)) / 2 * scale
    oy = box / 2 - (max(ys) + min(ys)) / 2 * scale
    out = []
    # far cubes first; the loop's first cube goes last, over the top of the z bar, which is
    # what makes the figure look closed
    for i in sorted(range(1, len(CUBES)), key=lambda i: sum(CUBES[i])) + [0]:
        cx, cy, cz = CUBES[i]
        for face, colour in zip(FACES, SHADES[accent if i in hot else base]):
            out.append(([(ox + px * scale, oy + py * scale)
                         for px, py in (_project(cx + fx, cy + fy, cz + fz) for fx, fy, fz in face)], colour))
    return out


def render(size: int = 64, state: str = "idle"):
    """The icon as a square RGBA image."""
    from PIL import Image, ImageDraw
    big = size * 4                                   # drawn large, then scaled down for clean edges
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    for poly, colour in faces(big, state):
        draw.polygon(poly, fill=colour + (255,), outline=(28, 34, 24, 255), width=max(1, big // 96))
    return img.resize((size, size), Image.LANCZOS)


def svg(state: str = "idle") -> str:
    """The icon as an SVG document (the browser tab's)."""
    shapes = "".join('<path d="M{}Z" fill="#{:02x}{:02x}{:02x}"/>'.format(
        "L".join(f"{x:.1f} {y:.1f}" for x, y in poly), *colour) for poly, colour in faces(64, state))
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" stroke="#1c2218" stroke-width=".6" '
            f'stroke-linejoin="round">{shapes}</svg>')


def write_ico(path: str | Path, state: str = "idle") -> Path:
    """Save the icon as a Windows .ico (for shortcuts), every usual size in one file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    render(256, state).save(path, format="ICO", sizes=[(s, s) for s in (16, 20, 24, 32, 48, 64, 128, 256)])
    return path
