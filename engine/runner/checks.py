# Copied from cad-runner/runner/checks.py by build.py: edit the original.
"""Measured printability checks on an exported mesh, engine-agnostic.

Runs in the trusted check worker, never in the process that executed model
code. Everything here is measured from the STL; nothing is self-reported.
"""
import math

import numpy as np
import trimesh

NOZZLE = 0.4
DEFAULT_BED = (256.0, 256.0, 256.0)
CONTACT_EPS = 0.05
MAX_TRIS = 3_000_000


def load_mesh(path):
    return trimesh.load(path, force='mesh', process=True)


def _section_loops(m, origin, normal):
    try:
        sec = m.section(plane_origin=origin, plane_normal=normal)
        if sec is None:
            return []
        planar, _ = sec.to_2D()
        polys = planar.polygons_full
    except Exception:
        return []
    from shapely.geometry import Polygon
    holes = []
    for p in polys:
        for ring in p.interiors:
            hp = Polygon(ring)
            if hp.area <= 0:
                continue
            circ = 4 * math.pi * hp.area / max(hp.length ** 2, 1e-9)
            holes.append((round(2 * math.sqrt(hp.area / math.pi), 2), round(circ, 2)))
    return holes


SECTION_FRACTIONS = (0.03, 0.08, 0.15, 0.25, 0.35, 0.5, 0.65, 0.75, 0.85, 0.92, 0.97)


def hole_census(m):
    """Round-ish holes in planar sections across each axis.
    Returns {'x': [[d, ...] per section], 'y': [...], 'z': [...]} (circular holes only).
    Sections are kept separately: a slice through raised text can have more
    (letter) holes than the slice through a plate's mounting holes."""
    lo, hi = m.bounds
    out = {}
    for ax in range(3):
        sections = []
        for f in SECTION_FRACTIONS:
            o = [0.0, 0.0, 0.0]
            o[ax] = lo[ax] + f * (hi[ax] - lo[ax])
            n = [0.0, 0.0, 0.0]
            n[ax] = 1.0
            holes = [d for d, circ in _section_loops(m, o, n) if circ > 0.75 and d < 0.9 * max(hi - lo)]
            if holes:
                sections.append(sorted(holes)[:60])
        out['xyz'[ax]] = sections
    return out


def count_holes(census, diameter, tol):
    """Most holes of ~diameter seen in any single section."""
    return max((sum(1 for d in sec if abs(d - diameter) <= tol)
                for secs in (census or {}).values() for sec in secs), default=0)


def wall_thickness(m, samples=1500, seed=0):
    if len(m.faces) == 0:
        return np.array([])
    pts, fidx = trimesh.sample.sample_surface(m, samples, seed=seed)
    nrm = m.face_normals[fidx]
    origins = pts - nrm * 1e-3
    try:
        locs, ray_idx, _ = m.ray.intersects_location(origins, -nrm, multiple_hits=False)
    except Exception:
        return np.array([])
    th = np.full(len(pts), np.nan)
    th[ray_idx] = np.linalg.norm(locs - origins[ray_idx], axis=1)
    return th[~np.isnan(th)]


def overhangs(m, bed_z, angle_deg=45.0):
    n = m.face_normals
    a = m.area_faces
    cz = m.triangles_center[:, 2]
    down = (n[:, 2] < -math.cos(math.radians(angle_deg))) & (cz > bed_z + 0.3)
    flat = down & (n[:, 2] < -0.985)
    return {
        'overhang_mm2': round(float(a[down].sum()), 1),
        'overhang_pct': round(float(a[down].sum() / max(a.sum(), 1e-9) * 100), 2),
        'flat_bridge_mm2': round(float(a[flat].sum()), 1),
        'bed_contact_mm2': round(float(a[(n[:, 2] < -0.985) & (cz <= bed_z + 0.3)].sum()), 1),
    }


def contact_groups(bodies, eps=CONTACT_EPS, max_checks=600):
    """Union bodies that touch (within eps) into groups. Face-touching solids are
    separate shells in a mesh, but they print as one piece."""
    from trimesh.proximity import closest_point
    n = len(bodies)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    bounds = np.array([b.bounds for b in bodies]) if n else np.zeros((0, 2, 3))
    checks = 0
    order = np.argsort(-np.array([b.area for b in bodies])) if n else []
    for ii in range(n):
        i = order[ii]
        for jj in range(ii + 1, n):
            j = order[jj]
            if find(i) == find(j):
                continue
            lo = np.maximum(bounds[i][0], bounds[j][0])
            hi = np.minimum(bounds[i][1], bounds[j][1])
            if np.any(lo - hi > eps):
                continue
            checks += 1
            if checks > max_checks:
                break
            small, big = (bodies[i], bodies[j]) if bodies[i].area < bodies[j].area else (bodies[j], bodies[i])
            pts = small.vertices
            if len(pts) > 800:
                pts = pts[np.random.default_rng(0).choice(len(pts), 800, replace=False)]
            try:
                _, d, _ = closest_point(big, pts)
            except Exception:
                continue
            if d.min() < eps:
                parent[find(i)] = find(j)
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def group_clearances(bodies, groups, limit=40):
    """Smallest gap between neighbouring groups (print-in-place parts)."""
    from trimesh.proximity import closest_point
    meshes = [trimesh.util.concatenate([bodies[i] for i in g]) for g in groups]
    out = []
    for i in range(len(meshes)):
        for j in range(i + 1, len(meshes)):
            if len(out) >= limit:
                return out
            a, b = meshes[i], meshes[j]
            lo = np.maximum(a.bounds[0], b.bounds[0])
            hi = np.minimum(a.bounds[1], b.bounds[1])
            if np.any(lo - hi > 2.0):
                continue
            small, big = (a, b) if a.area < b.area else (b, a)
            pts, _ = trimesh.sample.sample_surface(small, 600, seed=1)
            try:
                _, dist, _ = closest_point(big, pts)
                inside = big.contains(pts) if big.is_watertight else np.zeros(len(pts), bool)
            except Exception:
                continue
            gap = float(dist.min())
            out.append({'a': i, 'b': j, 'min_gap_mm': round(-gap if inside.any() else gap, 3)})
    return out


def _parts_count(spec):
    parts = spec.get('parts')
    if isinstance(parts, list):
        return len(parts)
    if isinstance(parts, (int, float)) and parts > 0:
        return int(parts)
    return None


def _num_list(v, n):
    if isinstance(v, (list, tuple)) and len(v) == n:
        try:
            return [float(x) for x in v]
        except (TypeError, ValueError):
            return None
    return None


def measure(path):
    """Engine-agnostic facts about the mesh (no spec needed)."""
    m = load_mesh(path)
    if m.is_empty or len(m.faces) == 0:
        return None, {'empty': True}
    if len(m.faces) > MAX_TRIS:
        return None, {'too_many_triangles': int(len(m.faces))}
    ext = (m.bounds[1] - m.bounds[0]).tolist()
    bodies = [b for b in m.split(only_watertight=False) if b.area > 0.5]
    groups = contact_groups(bodies)
    zmin = float(m.bounds[0][2])
    gfacts = []
    for g in groups:
        gb = np.array([bodies[i].bounds for i in g])
        lo, hi = gb[:, 0].min(axis=0), gb[:, 1].max(axis=0)
        gfacts.append({'bbox': [round(float(x), 2) for x in (hi - lo)], 'lo': lo.tolist(), 'hi': hi.tolist(),
                       'area': float(sum(bodies[i].area for i in g))})
    th = wall_thickness(m)
    # Edge use counts: 1 = open boundary (a hole in the surface), > 2 = solids
    # meeting along an edge or face without fusing.
    _, edge_use = np.unique(m.edges_sorted, axis=0, return_counts=True)
    facts = {
        'bbox': [round(x, 2) for x in ext],
        'bbox_min': [round(float(x), 2) for x in m.bounds[0]],
        'tris': int(len(m.faces)),
        'watertight': bool(m.is_watertight),
        'open_edges': int((edge_use == 1).sum()),
        'nonmanifold_edges': int((edge_use > 2).sum()),
        'winding_ok': bool(m.is_winding_consistent),
        'shells': len(bodies),
        'parts': len(groups),
        'part_bboxes': [g['bbox'] for g in sorted(gfacts, key=lambda g: -g['area'])][:20],
        'volume_cm3': round(float(m.volume) / 1000, 3) if m.is_watertight else None,
        'holes': hole_census(m),
    }
    if len(th):
        facts['wall_p05_mm'] = round(float(np.percentile(th, 5)), 2)
        facts['wall_min_mm'] = round(float(th.min()), 2)
        facts['thin_frac'] = round(float((th < 2 * NOZZLE).mean()), 3)
    facts.update(overhangs(m, zmin))
    ctx = {'mesh': m, 'bodies': bodies, 'groups': groups, 'gfacts': gfacts, 'zmin': zmin}
    return ctx, facts


def evaluate(path, spec=None, bed=DEFAULT_BED, previous=None):
    """Measure the mesh and compare it with the model's own design spec.

    Returns {'facts', 'failures', 'warnings', 'passed'}. Failures block the
    turn (the agent repairs them); warnings are reported to the user.
    """
    spec = spec if isinstance(spec, dict) else {}
    ctx, facts = measure(path)
    failures, warnings = [], []
    if ctx is None:
        if facts.get('empty'):
            failures.append('The program produced no geometry.')
        else:
            failures.append(f"Mesh has {facts.get('too_many_triangles')} triangles; reduce detail.")
        return {'facts': facts, 'failures': failures, 'warnings': warnings, 'changes': [], 'passed': False}

    pip = bool(spec.get('print_in_place'))
    if not facts['watertight']:
        # A real gap in the surface is a loop of >= 3 open edges; one or two
        # are tessellation slivers that slicers close.
        few = facts['open_edges'] <= 2 and facts['nonmanifold_edges'] <= max(8, facts['tris'] // 20000)
        if few:
            warnings.append(f"{facts['nonmanifold_edges']} edge(s) where two solids meet exactly along an edge; "
                            'slicers repair this, but a 0.01 mm overlap or gap is cleaner.')
        else:
            failures.append(f"Mesh is not watertight ({facts['open_edges']} open edges, {facts['nonmanifold_edges']} "
                            'edges shared by more than two faces): solids that should be one piece only touch, or '
                            'separate parts touch. Fuse touching solids with a small overlap (CadQuery: union them; '
                            'OpenSCAD: overlap by 0.01 mm) and keep separate parts >= 0.3 mm apart.')

    want_parts = _parts_count(spec)
    if want_parts is not None and facts['parts'] != want_parts:
        failures.append(f"Output has {facts['parts']} separate pieces but the spec declares {want_parts}. "
                        f"Piece sizes: {facts['part_bboxes'][:6]}.")

    zmin = ctx['zmin']
    floating = []
    for i, g in enumerate(ctx['gfacts']):
        if g['lo'][2] <= zmin + 0.5:
            continue
        if not pip:
            floating.append(g['bbox'])
            continue
        overlaps = any(j != i and h['lo'][0] < g['hi'][0] and h['hi'][0] > g['lo'][0]
                       and h['lo'][1] < g['hi'][1] and h['hi'][1] > g['lo'][1]
                       for j, h in enumerate(ctx['gfacts']))
        if not overlaps:
            floating.append(g['bbox'])
    facts['floating_parts'] = len(floating)
    if floating:
        failures.append(f"{len(floating)} piece(s) start above the bed (sizes {floating[:4]}). "
                        "Every printed piece must rest on Z = 0 in its print orientation.")

    env = _num_list(spec.get('envelope_mm'), 3)
    if env:
        got = sorted(facts['bbox'])
        tgt = sorted(env)
        worst = max(abs(g - t) for g, t in zip(got, tgt))
        if worst > max(1.0, 0.03 * max(tgt)):
            failures.append(f"Measured bounding box {facts['bbox']} mm differs from the spec envelope {env} mm "
                            f"(worst axis off by {worst:.1f} mm).")

    for p in spec.get('parts') if isinstance(spec.get('parts'), list) else []:
        pb = _num_list(p.get('bbox_mm') if isinstance(p, dict) else None, 3)
        if not pb:
            continue
        tgt = sorted(pb)
        ok = any(max(abs(a - b) for a, b in zip(sorted(g), tgt)) <= max(1.0, 0.04 * max(tgt))
                 for g in facts['part_bboxes'])
        if not ok:
            failures.append(f"No piece matches part '{p.get('name', '?')}' at {pb} mm "
                            f"(pieces: {facts['part_bboxes'][:6]}).")

    for feat in spec.get('features') or []:
        if not isinstance(feat, dict) or feat.get('type') != 'hole':
            continue
        try:
            d = float(feat.get('diameter'))
            cnt = int(feat.get('count', 1))
        except (TypeError, ValueError):
            continue
        found = count_holes(facts['holes'], d, max(0.4, 0.08 * d))
        if found < cnt:
            failures.append(f"Expected {cnt} hole(s) of {d} mm; found {found} in any cross-section.")

    bed = tuple(float(x) for x in (spec.get('bed_mm') or bed))
    if not all(e <= b + 0.01 for e, b in zip(sorted(facts['bbox']), sorted(bed))):
        failures.append(f"Bounding box {facts['bbox']} mm does not fit the {bed} mm bed.")

    if pip and facts['parts'] > 1:
        gaps = group_clearances(ctx['bodies'], ctx['groups'])
        facts['clearances'] = gaps
        tight = [g for g in gaps if g['min_gap_mm'] < 0.2]
        if tight:
            failures.append(f"Print-in-place parts are fused or too tight: {len(tight)} neighbouring pairs with a "
                            f"gap below 0.2 mm (smallest {min(g['min_gap_mm'] for g in tight)} mm).")
    elif pip and facts['parts'] == 1:
        failures.append('Spec says print-in-place but everything is one fused piece; moving parts need a '
                        '>= 0.3 mm gap so they print as separate bodies.')

    wall = facts.get('wall_p05_mm')
    if wall is not None and wall < 2 * NOZZLE:
        failures.append(f"Thin walls: 5% of the surface is thinner than {wall} mm (< {2 * NOZZLE} mm will not print).")
    elif wall is not None and wall < 1.2:
        warnings.append(f"Some walls are only ~{wall} mm thick; 1.2 mm or more is sturdier.")

    if spec.get('supports_allowed') is False and facts['overhang_mm2'] - facts['flat_bridge_mm2'] > 25:
        failures.append(f"About {facts['overhang_mm2'] - facts['flat_bridge_mm2']:.0f} mm² overhangs past 45° but "
                        "the spec says no supports. Chamfer or reorient those faces.")
    elif facts['overhang_pct'] > 15:
        warnings.append(f"{facts['overhang_pct']}% of the surface overhangs past 45°; it will need supports.")

    changes = diff_features(previous, facts) if previous else []
    return {'facts': facts, 'failures': failures, 'warnings': warnings, 'changes': changes,
            'passed': not failures}


def diff_features(prev, cur):
    """Measured before/after differences for edits. The agent decides whether
    the user asked for them."""
    notes = []
    pb, cb = prev.get('bbox'), cur.get('bbox')
    if pb and cb:
        moved = [f"{'XYZ'[i]} {pb[i]:g}→{cb[i]:g}" for i in range(3) if abs(pb[i] - cb[i]) > 0.5]
        if moved:
            notes.append('Size changed: ' + ', '.join(moved) + ' mm.')
    if prev.get('parts') is not None and prev.get('parts') != cur.get('parts'):
        notes.append(f"Piece count changed {prev.get('parts')} → {cur.get('parts')}.")
    ph, chh = prev.get('holes') or {}, cur.get('holes') or {}

    def hist(census):
        h = {}
        for secs in census.values():
            for sec in secs:
                local = {}
                for d in sec:
                    k = round(d * 2) / 2
                    local[k] = local.get(k, 0) + 1
                for k, c in local.items():
                    h[k] = max(h.get(k, 0), c)
        return h
    hp, hc = hist(ph), hist(chh)
    for d in sorted(set(hp) | set(hc)):
        if hp.get(d, 0) != hc.get(d, 0):
            notes.append(f"Ø{d:g} mm holes: {hp.get(d, 0)} → {hc.get(d, 0)}.")
    if prev.get('volume_cm3') and cur.get('volume_cm3'):
        r = cur['volume_cm3'] / max(prev['volume_cm3'], 1e-6)
        if r < 0.85 or r > 1.15:
            notes.append(f"Volume changed {prev['volume_cm3']} → {cur['volume_cm3']} cm³.")
    return notes
