# Copied from cad-runner/ppcad/__init__.py by build.py: edit the original.
"""PrintPal CAD helpers for CadQuery programs: printable threads and involute gears.

    rod = ppcad.threaded_rod(d=30, pitch=3, length=20)            # external thread on a core
    nut = body.cut(ppcad.thread_cutter(d=30, pitch=3, length=22))  # matching internal thread
    g = ppcad.spur_gear(module=1.5, teeth=20, thickness=8, bore=5)
    ring = ppcad.ring_gear(module=1.5, teeth=52, thickness=8, rim=4)
    lay = ppcad.planetary_layout(module=1.5, sun_teeth=12, planet_teeth=20, planets=4)

Every function returns a cq.Workplane with its base on Z = 0, centred on the
Z axis (spur gears: tooth 0 on +X).
"""
import math

import cadquery as cq

__all__ = ['threaded_rod', 'thread_cutter', 'spur_gear', 'ring_gear', 'planetary_layout', 'gear_outline',
           'PRINT_IN_PLACE_BACKLASH']


# --------------------------------------------------------------------------- threads

def _thread_ridge(r_root, pitch, length, depth, flank_deg, crest, overlap, starts=1, lefthand=False):
    """Helical trapezoid ridge whose base sits at r_root - overlap."""
    half_crest = crest / 2
    half_root = min(half_crest + depth * math.tan(math.radians(flank_deg)), 0.47 * pitch)
    x0 = r_root - overlap
    x1 = r_root + depth
    pts = [(x0, -half_root - overlap * 0.5), (x1, -half_crest), (x1, half_crest), (x0, half_root + overlap * 0.5)]
    lead = pitch * starts
    turns_len = length + 2 * pitch
    ridge = None
    for s in range(starts):
        helix = cq.Wire.makeHelix(pitch=lead, height=turns_len, radius=x0, lefthand=lefthand)
        prof = cq.Workplane('XZ').polyline(pts).close()
        one = prof.sweep(cq.Workplane(obj=helix), isFrenet=True)
        one = one.translate((0, 0, -pitch))
        if s:
            one = one.rotate((0, 0, 0), (0, 0, 1), 360.0 * s / starts)
        ridge = one if ridge is None else ridge.union(one)
    return ridge


def threaded_rod(d, pitch, length, depth=None, flank_deg=30.0, crest=None, starts=1, lefthand=False,
                 chamfer=True):
    """Externally threaded cylinder of major diameter `d`, from Z = 0 to `length`.
    Defaults give a printable ISO-like profile (depth 0.55 * pitch, 30° flanks)."""
    depth = depth if depth is not None else 0.55 * pitch
    crest = crest if crest is not None else 0.15 * pitch
    r_root = d / 2 - depth
    core = cq.Workplane('XY').circle(r_root).extrude(length)
    ridge = _thread_ridge(r_root, pitch, length, depth, flank_deg, crest, overlap=0.05, starts=starts,
                          lefthand=lefthand)
    clip = cq.Workplane('XY').circle(d / 2 + 0.5).extrude(length)
    if chamfer:
        c = min(depth, length / 4)
        clip = clip.faces('>Z').edges().chamfer(c + 0.5).faces('<Z').edges().chamfer(c + 0.5)
    return core.union(ridge.intersect(clip))


def thread_cutter(d, pitch, length, clearance=0.25, depth=None, flank_deg=30.0, crest=None, starts=1,
                  lefthand=False):
    """Solid to subtract for an internal thread that mates with
    threaded_rod(d, pitch, ...). `clearance` is radial. Make `length` longer
    than the part so the cutter breaks through."""
    depth = depth if depth is not None else 0.55 * pitch
    crest = crest if crest is not None else 0.15 * pitch
    r_root = d / 2 - depth + clearance
    core = cq.Workplane('XY').circle(r_root).extrude(length)
    ridge = _thread_ridge(r_root, pitch, length, depth, flank_deg, crest + clearance, overlap=0.05,
                          starts=starts, lefthand=lefthand)
    clip = cq.Workplane('XY').circle(d / 2 + clearance + 0.5).extrude(length)
    return core.union(ridge.intersect(clip))


# --------------------------------------------------------------------------- gears

def _involute_flank(rb, r_from, r_to, n=10):
    pts = []
    r_from = max(r_from, rb)
    t0 = math.sqrt(max((r_from / rb) ** 2 - 1, 0))
    t1 = math.sqrt(max((r_to / rb) ** 2 - 1, 0))
    for i in range(n + 1):
        t = t0 + (t1 - t0) * i / n
        r = rb * math.sqrt(1 + t * t)
        phi = t - math.atan(t)
        pts.append((r, phi))
    return pts


def gear_outline(module, teeth, pressure_angle=20.0, backlash=0.0, addendum=1.0, dedendum=1.25,
                 thickness_bonus=0.0, flank_points=10):
    """2D involute outline as a list of (x, y) points, tooth 0 centred on +X."""
    m, z = module, int(teeth)
    alpha = math.radians(pressure_angle)
    rp = m * z / 2
    rb = rp * math.cos(alpha)
    ra = rp + addendum * m
    rf = max(rp - dedendum * m, 0.3 * rp)
    s = math.pi * m / 2 - backlash / 2 + thickness_bonus
    half = s / (2 * rp) + (math.tan(alpha) - alpha)
    flank = _involute_flank(rb, rf, ra, flank_points)
    # Small tooth counts get pointed tips; stop the flank before the two sides cross.
    flank = [(r, phi) for r, phi in flank if half - phi > 0.02 / max(z, 1)] or flank[:2]
    pitch_ang = 2 * math.pi / z
    pts = []
    for k in range(z):
        c = k * pitch_ang
        right = [(r, c - (half - phi)) for r, phi in flank]
        left = [(r, c + (half - phi)) for r, phi in reversed(flank)]
        if rf < rb:
            right.insert(0, (rf, right[0][1]))
            left.append((rf, left[-1][1]))
        tip_a0, tip_a1 = right[-1][1], left[0][1]
        r_tip = right[-1][0]
        tip = [(r_tip, tip_a0 + (tip_a1 - tip_a0) * i / 3) for i in (1, 2)]
        tooth = right + tip + left
        nxt = c + pitch_ang - (half - flank[0][1])
        gap = [(rf, left[-1][1] + (nxt - left[-1][1]) * i / 3) for i in (1, 2)]
        for r, a in tooth + gap:
            pts.append((r * math.cos(a), r * math.sin(a)))
    return pts


PRINT_IN_PLACE_BACKLASH = 0.7


def spur_gear(module, teeth, thickness, pressure_angle=20.0, backlash=0.15, bore=0.0, hub=None):
    """Involute spur gear. `backlash` (mm, along the pitch circle) is split
    between the two meshing gears, so pass the same value to both. 0.15 suits
    separately printed gears; print-in-place trains need
    PRINT_IN_PLACE_BACKLASH (0.7, about a 0.3 mm gap per flank)."""
    pts = gear_outline(module, teeth, pressure_angle, backlash)
    g = cq.Workplane('XY').polyline(pts).close().extrude(thickness)
    if hub:
        d, h = hub
        g = g.union(cq.Workplane('XY').circle(d / 2).extrude(thickness + h))
    if bore:
        g = g.cut(cq.Workplane('XY').circle(bore / 2).extrude(thickness + (hub[1] if hub else 0) + 1))
    return g


def ring_gear(module, teeth, thickness, rim=3.0, pressure_angle=20.0, backlash=0.15, outer_diameter=None):
    """Internal ring gear: a disc with an involute tooth hole. The tooth spaces
    are cut by an external-gear-shaped cutter, so it meshes with spur_gear()
    planets of the same module."""
    rp = module * teeth / 2
    od = outer_diameter or 2 * (rp + 1.25 * module + rim)
    cutter = gear_outline(module, teeth, pressure_angle, backlash=-backlash, addendum=1.25, dedendum=1.0)
    hole = cq.Workplane('XY').polyline(cutter).close().extrude(thickness + 2).translate((0, 0, -1))
    return cq.Workplane('XY').circle(od / 2).extrude(thickness).cut(hole)


def planetary_layout(module, sun_teeth, planet_teeth, planets=3):
    """Tooth counts, centre distance, planet positions and rotations (degrees)
    that make a planetary train assemble and mesh. Raises ValueError otherwise.

    Ratio (ring fixed, sun in, carrier out) = 1 + ring/sun."""
    zs, zp, n = int(sun_teeth), int(planet_teeth), int(planets)
    zr = zs + 2 * zp
    if (zs + zr) % n:
        raise ValueError(f'sun {zs} + ring {zr} must be divisible by {n} planets; try other tooth counts')
    a = module * (zs + zp) / 2
    if 2 * a * math.sin(math.pi / n) <= module * (zp + 2):
        raise ValueError('planets would collide; use fewer planets or a larger sun')
    base = (math.pi - math.pi / zp) % (2 * math.pi / zp)
    out = []
    for i in range(n):
        th = 2 * math.pi * i / n
        rot = base + th * (1 + zs / zp)
        out.append({'x': a * math.cos(th), 'y': a * math.sin(th), 'rotation_deg': math.degrees(rot)})
    ring_rot = 0.0 if zp % 2 else 180.0 / zr
    return {'sun_teeth': zs, 'planet_teeth': zp, 'ring_teeth': zr, 'center_distance': a, 'planets': out,
            'ring_rotation_deg': ring_rot, 'ratio': 1 + zr / zs}
