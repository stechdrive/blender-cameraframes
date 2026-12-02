# SPDX-License-Identifier: GPL-3.0-or-later
"""Paper-space geometry, independent of Blender and of the drawing backend.

Coordinates are pixels at 100 percent output size, with Y increasing downwards.
Handle vectors are relative to their FRAME centre; angles are clockwise.
"""
from functools import lru_cache
from math import atan, ceil, cos, degrees, hypot, isfinite, pi, sin, sqrt

AXIS_COLOR = (1.0, 0.35, 0.35)
HORIZON_COLOR = (0.4, 1.0, 0.5)
FULL_FRAME_LONG_EDGE = 36.0
FULL_FRAME_DIAGONAL = hypot(36.0, 24.0)
FRAME_COORD_LIMIT = 1000000.0
FRAME_MIN_WIDTH = 1.0
FRAME_MAX_WIDTH = 1000000.0
MAX_FRAMES = 128
FRAME_COLORS = (
    (0.95, 0.08, 0.08),  # Red, blue, green, yellow, purple, cyan.
    (0.10, 0.35, 1.00),
    (0.08, 0.80, 0.22),
    (1.00, 0.78, 0.02),
    (0.75, 0.12, 0.95),
    (0.02, 0.82, 0.90),
)


def check_frame_count(frames):
    if len(frames) > MAX_FRAMES:
        raise ValueError('This camera exceeds the limit of 128 FRAMEs')


def axis_strokes(point):
    """A cross with a 16px span in the 100% paper coordinate system."""
    x, y = point
    return [[(x - 8, y), (x + 8, y)], [(x, y - 8), (x, y + 8)]]


def rotate(point, angle):
    x, y = point
    c, s = cos(angle), sin(angle)
    return (c * x - s * y, s * x + c * y)


def locked_dimensions(width, height, base_width, base_height, axis='X'):
    ratio = base_width / base_height
    if axis == 'X':
        height = round(width / ratio)
        if not 4 <= height <= 30000:
            height = max(4, min(30000, height))
            width = round(height * ratio)
    else:
        width = round(height * ratio)
        if not 4 <= width <= 30000:
            width = max(4, min(30000, width))
            height = round(width / ratio)
    return width, height


def corners(frame, ratio):
    w, h = frame.width / 2, frame.width / (2 * ratio)
    return [(frame.x + x, frame.y + y) for x, y in
            (rotate(p, frame.angle) for p in ((-w, -h), (w, -h), (w, h), (-w, h)))]


def pixel_alignment(frames, ratio, scale, reference=0):
    """One translation for the entire selection, in final output pixels.

    The small tolerance absorbs RNA's float32 representation of quarter turns;
    it is not an angle snap or permission to change dimensions.
    """
    tolerance = 1e-4
    if not frames or not all(isfinite(v) and v > 0 for v in (*scale, ratio)):
        raise ValueError('No FRAMEs selected for pixel alignment')
    bounds = []
    for f in frames:
        quarter = round(f.angle / (pi / 2))
        if abs(f.angle - quarter * pi / 2) > max(1, abs(f.angle)) * 6e-8:
            raise ValueError('Select axis-aligned FRAMEs. Pixel alignment keeps their rotation')
        points = [(x * scale[0], y * scale[1]) for x, y in corners(f, ratio)]
        for a, b in zip(points, points[1:] + points[:1]):
            if min(abs(a[0] - b[0]), abs(a[1] - b[1])) > .001:
                raise ValueError('Select axis-aligned FRAMEs. Pixel alignment keeps their rotation')
        w, h = (f.width, f.width / ratio) if quarter % 2 == 0 else (f.width / ratio, f.width)
        left, right = (f.x - w / 2) * scale[0], (f.x + w / 2) * scale[0]
        top, bottom = (f.y - h / 2) * scale[1], (f.y + h / 2) * scale[1]
        if any(abs(v - round(v)) > tolerance for v in (right - left, bottom - top)):
            raise ValueError('Inner dimensions are not whole pixels at the current output scale. Pixel alignment keeps their size')
        bounds.append((left, top, right, bottom))
    left, top = bounds[reference][:2]
    delta = (round(left) - left, round(top) - top)
    if any(abs(edge + delta[i % 2] - round(edge + delta[i % 2])) > tolerance
           for box in bounds for i, edge in enumerate(box)):
        raise ValueError('Cannot align these FRAMEs together while preserving relative positions. Select one at a time')
    result = (delta[0] / scale[0], delta[1] / scale[1])
    if any(abs(value + change) > FRAME_COORD_LIMIT for f in frames
           for value, change in zip((f.x, f.y), result)):
        raise ValueError('Pixel alignment would exceed the FRAME coordinate limit')
    return result


def outward_edges(points):
    """Unit outward normals for a clockwise polygon in paper coordinates."""
    result = []
    for a, b in zip(points, points[1:] + points[:1]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = hypot(dx, dy)
        if length <= 0:
            raise ValueError('Invalid FRAME edge length')
        result.append((dy / length, -dx / length))
    return result


def outset_corners(points, distance):
    """Offset the edges, retaining square joins and the original inner bounds."""
    normals = outward_edges(points)
    result = []
    for i, point in enumerate(points):
        a, b = normals[i - 1], normals[i]
        denominator = 1 + a[0] * b[0] + a[1] * b[1]
        if denominator <= 1e-12:
            raise ValueError('Invalid FRAME shape')
        result.append((point[0] + distance * (a[0] + b[0]) / denominator,
                       point[1] + distance * (a[1] + b[1]) / denominator))
    return result


def pivot(frame, ratio):
    x, y = rotate((frame.anchor[0] * frame.width / 2,
                   frame.anchor[1] * frame.width / (2 * ratio)), frame.angle)
    return frame.x + x, frame.y + y


def transform_frames(frames, operation, pivot_point, *, delta=(0, 0), factor=1, turn=0):
    """Prepare one bounded group transform before changing any Blender data.

    Move and scale share one limited delta/factor. A rotation outside the safe
    coordinate range is rejected as a whole, never clamped per FRAME.
    """
    if not frames:
        return []
    if not all(isfinite(v) for v in (*pivot_point, *delta, factor, turn)):
        raise ValueError('Invalid transform values')
    limit = FRAME_COORD_LIMIT
    px, py = pivot_point
    if operation != 'MOVE' and max(abs(px), abs(py)) > limit + 0.25:
        raise ValueError('Pivot coordinate limit reached. Reposition the pivot')
    if operation == 'MOVE':
        dx, dy = (max(-limit - min(f[key] for f in frames),
                      min(limit - max(f[key] for f in frames), value))
                  for key, value in zip(('x', 'y'), delta))
    elif operation == 'SCALE':
        low = max(FRAME_MIN_WIDTH / f['width'] for f in frames)
        high = min(FRAME_MAX_WIDTH / f['width'] for f in frames)
        for f in frames:
            for key, p in (('x', px), ('y', py)):
                offset = f[key] - p
                if offset:
                    a, b = (-limit - p) / offset, (limit - p) / offset
                    low, high = max(low, min(a, b)), min(high, max(a, b))
        if low > high:
            raise ValueError('The selected FRAMEs cannot be scaled together within the supported range')
        factor = max(low, min(high, factor))
    elif operation != 'ROTATE':
        raise ValueError('Unsupported FRAME transform')
    result = []
    for f in frames:
        if operation == 'MOVE':
            values = {'x': f['x'] + dx, 'y': f['y'] + dy}
        elif operation == 'SCALE':
            values = {'x': px + (f['x'] - px) * factor, 'y': py + (f['y'] - py) * factor,
                      'width': f['width'] * factor,
                      'handle_in': tuple(v * factor for v in f['handle_in']),
                      'handle_out': tuple(v * factor for v in f['handle_out'])}
        else:
            x, y = rotate((f['x'] - px, f['y'] - py), turn)
            values = {'x': px + x, 'y': py + y, 'angle': f['angle'] + turn,
                      'handle_in': rotate(f['handle_in'], turn), 'handle_out': rotate(f['handle_out'], turn)}
        flat = [v for value in values.values() for v in (value if isinstance(value, tuple) else (value,))]
        if not all(isfinite(v) and abs(v) <= 3e38 for v in flat):
            raise ValueError('FRAME transform is out of range')
        if max(abs(values['x']), abs(values['y'])) > limit + 1e-7:
            raise ValueError('FRAME coordinate limit reached')
        result.append(values)
    return result


def handles(frames, index):
    f = frames[index]
    if f.handle_mode == 'MIRRORED':
        return tuple(f.handle_in), tuple(-v for v in f.handle_in)
    if f.handle_mode == 'FREE':
        return tuple(f.handle_in), tuple(f.handle_out)
    if f.handle_mode == 'CORNER' or len(frames) < 2:
        return (0.0, 0.0), (0.0, 0.0)
    a, b = frames[max(0, index - 1)], frames[min(len(frames) - 1, index + 1)]
    dx, dy = b.x - a.x, b.y - a.y
    length = hypot(dx, dy)
    if length < 1e-9:
        return (0.0, 0.0), (0.0, 0.0)
    before, after = hypot(f.x - a.x, f.y - a.y) / 3, hypot(b.x - f.x, b.y - f.y) / 3
    return (-dx / length * before, -dy / length * before), (dx / length * after, dy / length * after)


def editable_handles(frames, index):
    """Only tangents used by a preceding or following segment are editable."""
    if len(frames) < 2:
        return ()
    pair = handles(frames, index)
    return tuple((side, pair[side]) for side in (0, 1)
                 if (index > 0 if side == 0 else index < len(frames) - 1))


def cubic(a, b, c, d, t):
    u = 1 - t
    return tuple(u ** 3 * a[k] + 3 * u * u * t * b[k] +
                 3 * u * t * t * c[k] + t ** 3 * d[k] for k in (0, 1))


MOTION_ERROR = 0.15  # Paper pixels, independent of viewport zoom and output %.
MAX_MOTION_SAMPLES = 65536


def motion_key(frames, ratio, curved=True):
    """Only effective geometry: names, colours, visibility and selection are absent."""
    check_frame_count(frames)
    return (ratio, curved if len(frames) > 1 else False, tuple(
        (f.x, f.y, f.width, f.angle, handles(frames, i) if curved and len(frames) > 1 else ((0, 0), (0, 0)))
        for i, f in enumerate(frames)))


def motion_rectangle(center, width, angle, ratio):
    return tuple((center[0] + x, center[1] + y) for x, y in
                 (rotate((u * width / 2, v * width / (2 * ratio)), angle)
                  for u, v in ((-1, -1), (1, -1), (1, 1), (-1, 1))))


@lru_cache(maxsize=4)
def sample_motion(key):
    """Shared centre/corner samples with a bound on linear interpolation error.

    For a twice differentiable curve, chord error <= max|p''| * dt**2 / 8.
    The cubic's second derivative is linear; check both ends, not just its
    midpoint (which misses symmetric S curves). Add the derivative bound for
    linearly changing width and shortest-turn rotation at the farthest corner.
    Failures are cached too, so an unsupported shape is not retried each draw.
    """
    ratio, curved, frames = key
    result = []
    try:
        if not isfinite(ratio) or ratio <= 0:
            raise ValueError('Invalid FRAME aspect ratio')
        for f in frames:
            if not all(isfinite(v) for v in (*f[:4], *f[4][0], *f[4][1])) or f[2] <= 0:
                raise ValueError('Invalid FRAME or motion path values')
        if frames:
            f = frames[0]
            result.append((f[:2], motion_rectangle(f[:2], f[2], f[3], ratio)))
        radius = hypot(1, 1 / ratio) / 2
        for f, g in zip(frames, frames[1:]):
            a, d = f[:2], g[:2]
            b = tuple(a[k] + f[4][1][k] for k in (0, 1))
            c = tuple(d[k] + g[4][0][k] for k in (0, 1))
            turn = (g[3] - f[3] + pi) % (2 * pi) - pi
            acceleration = 6 * max(hypot(*(c[k] - 2 * b[k] + a[k] for k in (0, 1))),
                                   hypot(*(d[k] - 2 * c[k] + b[k] for k in (0, 1)))) if curved else 0
            acceleration += radius * (2 * abs(g[2] - f[2]) * abs(turn) + max(f[2], g[2]) * turn * turn)
            count = max(1, ceil(sqrt(acceleration / (8 * MOTION_ERROR))), ceil(abs(turn) / (pi / 12)))
            if len(result) + count > MAX_MOTION_SAMPLES:
                raise ValueError('The motion path is too complex. Reduce FRAME sizes, aspect ratio or handle lengths')
            for j in range(1, count + 1):
                t = j / count
                p = cubic(a, b, c, d, t) if curved else tuple(a[k] + (d[k] - a[k]) * t for k in (0, 1))
                result.append((p, motion_rectangle(p, f[2] + (g[2] - f[2]) * t, f[3] + turn * t, ratio)))
        return tuple(result)
    except (ValueError, OverflowError) as error:
        return str(error)


def motion_for_key(key):
    result = sample_motion(key)
    if isinstance(result, str):
        raise ValueError(result)
    return result


PATH_POINTS = {'CENTER': (None,), 'CORNERS': (0, 1, 2, 3),
               'TOP_LEFT': (0,), 'TOP_RIGHT': (1,), 'BOTTOM_RIGHT': (2,), 'BOTTOM_LEFT': (3,),
               'ALL': (None, 0, 1, 2, 3)}


def trajectory(frames, ratio, curved=True, points='CENTER'):
    indices = PATH_POINTS[points]
    if len(frames) < 2:
        return [[] for _ in indices]
    motion = motion_for_key(motion_key(frames, ratio, curved))
    return [[p if index is None else corners[index] for p, corners in motion] for index in indices]


def guide_layers(settings, *, axis, horizon):
    """Bottom-to-top (name, colour, line width, polylines, outside FRAME) layers."""
    check_frame_count(settings.frames)
    ratio = settings.ratio_x / settings.ratio_y
    result = []
    for f in settings.frames:
        if f.export:
            pts = corners(f, ratio)
            result.append((f.name, tuple(f.color), settings.line_width, [pts + pts[:1]], True))
    if settings.export_path and len(settings.frames) > 1:
        paths = trajectory(settings.frames, ratio, settings.path_type == 'BEZIER', settings.path_points)
        result.append(('軌道', tuple(settings.path_color), settings.line_width, paths, False))
    if settings.export_axis and axis is not None and 0 <= axis[0] <= settings.width and 0 <= axis[1] <= settings.height:
        result.append(('光軸', AXIS_COLOR, settings.line_width, axis_strokes(axis), False))
    if settings.export_horizon and horizon is not None:
        result.append(('アイレベル', HORIZON_COLOR, settings.line_width, [horizon], False))
    return result


def segment_distance(point, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    den = dx * dx + dy * dy
    t = max(0.0, min(1.0, ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / den)) if den else 0.0
    return hypot(point[0] - a[0] - t * dx, point[1] - a[1] - t * dy)


def clip_segment(a, b, width, height):
    """Liang-Barsky clipping, including segments entirely outside the paper."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    low, high = 0.0, 1.0
    for p, q in ((-dx, a[0]), (dx, width - a[0]), (-dy, a[1]), (dy, height - a[1])):
        if abs(p) < 1e-12:
            if q < 0:
                return None
        elif p < 0:
            low = max(low, q / p)
        else:
            high = min(high, q / p)
        if low > high:
            return None
    return ((a[0] + low * dx, a[1] + low * dy), (a[0] + high * dx, a[1] + high * dy))


def lens_from_spans(horizontal, vertical, diagonal, axis, reference):
    """Independent focal reference and centered FOV, not shifted edge rays."""
    span = {'HORIZONTAL': horizontal, 'VERTICAL': vertical, 'DIAGONAL': diagonal}[axis]
    size, focal_span = ((FULL_FRAME_LONG_EDGE, max(horizontal, vertical)) if reference == 'LONG_EDGE'
                        else (FULL_FRAME_DIAGONAL, diagonal))
    focal = size / focal_span if isfinite(focal_span) and focal_span > 0 else 0.0
    angle = degrees(2 * atan(span / 2)) if isfinite(span) and span > 0 else 0.0
    return focal, angle


def frame_lens(frame, ratio, bounds, width, height, axis='HORIZONTAL', reference='LONG_EDGE'):
    l, r, b, t = bounds
    dx, dy = (r - l) / width, (t - b) / height
    c, s = cos(frame.angle), sin(frame.angle)
    w, h = frame.width, frame.width / ratio
    horizontal = (w * c * dx, w * s * dy)
    vertical = (-h * s * dx, h * c * dy)
    # The diagonal runs from the FRAME's local bottom-left to top-right.
    diagonal = hypot(horizontal[0] - vertical[0], horizontal[1] - vertical[1])
    return lens_from_spans(hypot(*horizontal), hypot(*vertical), diagonal, axis, reference)


def output_lens(bounds, axis='HORIZONTAL', reference='LONG_EDGE'):
    """Use the full output gate; resolution percentage and render border do not crop it."""
    l, r, b, t = bounds
    return lens_from_spans(r - l, t - b, hypot(r - l, t - b), axis, reference)


def frame_coordinates(point, frame, ratio):
    """Normalize a paper point in the FRAME's rotated, top-left-based coordinates."""
    x, y = rotate((point[0] - frame.x, point[1] - frame.y), -frame.angle)
    return 0.5 + x / frame.width, 0.5 + y / (frame.width / ratio)
