"""Conservative MapKit centre-line accounting shared by import and road fitting."""
import math

PAINT_SEGMENTS = 128
TURN_SLACK = 0.005  # Radians: map-centimetre rounding of the adopted vertices.
ROAD_FLOOR_CM = 1  # Quantized width only; imported source roads are not widened.


def _arc(a, p, b, width):
    """Points of MapKit's fillet at p (road_plan.rs fillet): an upper bound
    (no rounding dedupe, a little extra turn for adopted-vertex rounding)."""
    la, lb = math.dist(a, p), math.dist(p, b)
    if la < 2 or lb < 2: return 1
    u = ((p[0] - a[0]) / la, (p[1] - a[1]) / la)
    v = ((b[0] - p[0]) / lb, (b[1] - p[1]) / lb)
    turn = abs(math.atan2(u[0] * v[1] - u[1] * v[0], u[0] * v[0] + u[1] * v[1])) + TURN_SLACK
    radius = width / 2 + min(max(width * 0.15, 20.0), 100.0)
    tangent = math.tan(turn / 2)
    r = min(radius * tangent, 0.45 * la, 0.45 * lb) / tangent
    step = min(math.pi / 18, 2 * math.acos(min(1.0, max(-1.0, 1 - 1 / max(r, 1)))))
    return math.ceil(math.ceil(turn / step) / 2) * 2 + 1


def paint_segments(points, widths, scale, before=None, after=None):
    """MapKit paint path segments of one marked road record (road_paint.rs):
    one point per free end, a fillet arc per interior vertex and, at a
    two-arm end joined to the neighbour vertex `before`/`after` (point,
    width), half of that join's arc. Source metres in, map centimetres used."""
    factor = 100 / scale
    xy = [(x * factor, y * factor) for x, y in points]
    w = [max(v * factor, ROAD_FLOOR_CM) for v in widths]
    total = 0
    for n in range(1, len(xy) - 1):
        total += _arc(xy[n - 1], xy[n], xy[n + 1], max(w[n - 1], w[n]))
    for end, join in ((0, before), (1, after)):
        if join is None:
            total += 1
            continue
        q = (join[0][0] * factor, join[0][1] * factor)
        wq = max(join[1] * factor, ROAD_FLOOR_CM)
        arc = _arc(q, xy[0], xy[1], max(wq, w[0])) if end == 0 else _arc(xy[-2], xy[-1], q, max(w[-1], wq))
        half = (arc - 1) // 2
        total += arc - half if end == 0 else half + 1
    return total - 1
