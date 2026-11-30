# Copied from cad-runner/runner/render.py by build.py: edit the original.
"""Headless multi-view technical sheet (ISO / FRONT / TOP / RIGHT / SECTION).

Painter's-algorithm rendering with Matplotlib's Agg backend through the
object API (no pyplot global state), so it needs no GPU or display.
"""
import math

import numpy as np
import trimesh
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.collections import PolyCollection
from matplotlib.figure import Figure

PART_COLORS = np.array([
    [0.36, 0.56, 0.86], [0.93, 0.60, 0.29], [0.44, 0.74, 0.47], [0.78, 0.45, 0.72],
    [0.85, 0.36, 0.36], [0.55, 0.55, 0.60], [0.95, 0.80, 0.35], [0.35, 0.75, 0.78],
])

VIEWS = {
    'ISO': (math.radians(-45), math.radians(35)),
    'FRONT': (0.0, 0.0),
    'TOP': (0.0, math.radians(90)),
    'RIGHT': (math.radians(-90), 0.0),
}
LIGHT = np.array([0.35, -0.75, 0.55]) / np.linalg.norm([0.35, -0.75, 0.55])


def _face_colors(m):
    """Colour faces by connected body so separate parts are distinguishable."""
    cols = np.tile(PART_COLORS[0], (len(m.faces), 1))
    try:
        labels = trimesh.graph.connected_component_labels(m.face_adjacency, node_count=len(m.faces))
        cols = PART_COLORS[labels % len(PART_COLORS)]
    except Exception:
        pass
    return cols


def _draw(ax, m, center, az, el, title, extent):
    Rz = np.array([[math.cos(az), -math.sin(az), 0], [math.sin(az), math.cos(az), 0], [0, 0, 1]])
    Rx = np.array([[1, 0, 0], [0, math.cos(el), -math.sin(el)], [0, math.sin(el), math.cos(el)]])
    P = (m.vertices - center) @ Rz.T @ Rx.T
    tri = P[m.faces]
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    n /= (np.linalg.norm(n, axis=1, keepdims=True) + 1e-12)
    facing = n[:, 1] < 0
    order = np.argsort(-tri[:, :, 1].mean(axis=1))
    sel = order[facing[order]]
    shade = np.clip(np.abs(n @ LIGHT), 0.25, 1.0)[:, None]
    base = _face_colors(m)
    cols = np.clip(base * (0.45 + 0.55 * shade), 0, 1)
    ax.add_collection(PolyCollection(tri[sel][:, :, [0, 2]], facecolors=cols[sel], edgecolors='none',
                                     antialiased=False))
    lim = float(np.abs(P[:, [0, 2]]).max()) * 1.08 + 1e-6 if len(P) else extent
    ax.set_xlim(-lim, lim)
    ax.set_ylim(-lim, lim)
    ax.set_aspect('equal')
    ax.set_xticks([])
    ax.set_yticks([])
    ax.set_title(title, fontsize=9)


def render_sheet(stl_path, out_png, tile=360, section=True):
    m = trimesh.load(stl_path, force='mesh')
    if len(m.faces) > 600_000:
        m = m.simplify_quadric_decimation(face_count=500_000)
    center = m.bounds.mean(axis=0)
    ext = m.bounds[1] - m.bounds[0]
    extent = float(np.linalg.norm(ext))
    panels = list(VIEWS.items())
    cut = None
    if section:
        try:
            cut = trimesh.intersections.slice_mesh_plane(m, plane_normal=[0, 1, 0], plane_origin=center, cap=True)
            if cut is None or len(cut.faces) == 0:
                cut = None
        except Exception:
            cut = None
    ncols = len(panels) + (1 if cut is not None else 0)
    fig = Figure(figsize=(ncols * tile / 100, tile / 100 + 0.35), dpi=100)
    FigureCanvasAgg(fig)
    for i, (name, (az, el)) in enumerate(panels):
        _draw(fig.add_subplot(1, ncols, i + 1), m, center, az, el, name, extent)
    if cut is not None:
        _draw(fig.add_subplot(1, ncols, ncols), cut, center, math.radians(-20), math.radians(15),
              'SECTION (front half removed)', extent)
    fig.suptitle(f'{ext[0]:.1f} × {ext[1]:.1f} × {ext[2]:.1f} mm  (X × Y × Z)', fontsize=9)
    fig.tight_layout()
    fig.savefig(out_png, facecolor='white')
    return out_png
