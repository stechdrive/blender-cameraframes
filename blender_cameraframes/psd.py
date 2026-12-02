# SPDX-License-Identifier: GPL-3.0-or-later
"""Guide-only RGB/8 PSD writer. No render, external executable or pip package.

One alpha bitmap is rasterized at a time. Layers are spooled to temporary files;
the merged preview is composed in strips. ZIP layers and RLE merged channels
follow the Adobe PSD specification. Colour is unassociated in individual layers,
and white-matted in the merged preview as required by Photoshop.
"""
import math
import os
import shutil
import struct
import tempfile
import zlib
from contextlib import ExitStack
from pathlib import Path
import numpy as np
from .geometry import clip_segment, outward_edges, outset_corners

MAX_PIXELS = 64_000_000
STRIP = 64


def pack(fmt, *values):
    return struct.pack('>' + fmt, *values)


def packbits(row):
    """PackBits with vectorized run detection; rows must fit PSD's uint16 size."""
    data = row.tobytes()
    ends = np.r_[0, np.flatnonzero(row[1:] != row[:-1]) + 1, len(row)]
    out = bytearray()
    pending = 0
    def literal(start, end):
        for i in range(start, end, 128):
            chunk = data[i:min(end, i + 128)]
            out.append(len(chunk) - 1)
            out.extend(chunk)
    for start, end in zip(ends[:-1], ends[1:]):
        start, end = int(start), int(end)
        if end - start < 3:
            continue
        literal(pending, start)
        while end - start >= 3:
            count = min(128, end - start)
            out.extend((257 - count, data[start]))
            start += count
        pending = start
    literal(pending, len(data))
    return bytes(out)


def rasterize(width, height, strokes, line_width):
    margin = line_width / 2 + 1
    segments = []
    for stroke in strokes:
        for a, b in zip(stroke, stroke[1:]):
            clipped = clip_segment((a[0] + margin, a[1] + margin), (b[0] + margin, b[1] + margin),
                                   width + 2 * margin, height + 2 * margin)
            if clipped:
                segments.append(tuple((x - margin, y - margin) for x, y in clipped))
    if not segments:
        return (0, 0, 1, 1), np.zeros((1, 1), dtype=np.uint8)
    points = [point for segment in segments for point in segment]
    left = max(0, math.floor(min(p[0] for p in points) - margin))
    top = max(0, math.floor(min(p[1] for p in points) - margin))
    right = min(width, math.ceil(max(p[0] for p in points) + margin))
    bottom = min(height, math.ceil(max(p[1] for p in points) + margin))
    if right <= left or bottom <= top:
        return (0, 0, 1, 1), np.zeros((1, 1), dtype=np.uint8)
    alpha = np.zeros((bottom - top, right - left), dtype=np.uint8)
    for (ax, ay), (bx, by) in segments:
        x0, x1 = max(left, math.floor(min(ax, bx) - margin)), min(right, math.ceil(max(ax, bx) + margin))
        y0, y1 = max(top, math.floor(min(ay, by) - margin)), min(bottom, math.ceil(max(ay, by) + margin))
        if x1 <= x0 or y1 <= y0:
            continue
        dx, dy = bx - ax, by - ay
        den = dx * dx + dy * dy
        xx = np.arange(x0, x1, dtype=np.float32)[None, :] + 0.5 - ax
        for y in range(y0, y1, STRIP):
            yy = np.arange(y, min(y1, y + STRIP), dtype=np.float32)[:, None] + 0.5 - ay
            tt = np.clip((xx * dx + yy * dy) / den, 0, 1) if den else np.zeros((len(yy), len(xx[0])), dtype=np.float32)
            distance = np.hypot(xx - tt * dx, yy - tt * dy)
            coverage = np.rint(np.clip(line_width / 2 + 0.5 - distance, 0, 1) * 255).astype(np.uint8)
            dest = alpha[y - top:y - top + len(yy), x0 - left:x1 - left]
            np.maximum(dest, coverage, out=dest)
    return (left, top, right, bottom), alpha


def rasterize_frame(width, height, points, line_width):
    """An outside border; no sample inside the specified FRAME receives ink."""
    normals = outward_edges(points)
    # Cover the one-pixel AA fringe, including rotated mitered corners.
    outer = outset_corners(points, line_width + 1)
    left = max(0, math.floor(min(p[0] for p in outer)))
    top = max(0, math.floor(min(p[1] for p in outer)))
    right = min(width, math.ceil(max(p[0] for p in outer)))
    bottom = min(height, math.ceil(max(p[1] for p in outer)))
    if right <= left or bottom <= top:
        return (0, 0, 1, 1), np.zeros((1, 1), dtype=np.uint8)
    alpha = np.zeros((bottom - top, right - left), dtype=np.uint8)
    # Visit just the four border bands, not every pixel in the FRAME interior.
    for i in range(4):
        j = (i + 1) % 4
        band = (points[i], points[j], outer[i], outer[j])
        x0, x1 = max(left, math.floor(min(p[0] for p in band))), min(right, math.ceil(max(p[0] for p in band)))
        y0, y1 = max(top, math.floor(min(p[1] for p in band))), min(bottom, math.ceil(max(p[1] for p in band)))
        if x1 <= x0 or y1 <= y0:
            continue
        xx = np.arange(x0, x1, dtype=np.float64)[None, :] + 0.5
        for y in range(y0, y1, STRIP):
            yy = np.arange(y, min(y1, y + STRIP), dtype=np.float64)[:, None] + 0.5
            distance = np.full((len(yy), x1 - x0), -np.inf)
            for (ax, ay), (nx, ny) in zip(points, normals):
                np.maximum(distance, (xx - ax) * nx + (yy - ay) * ny, out=distance)
            coverage = np.clip(distance + 0.5, 0, 1) - np.clip(distance - line_width + 0.5, 0, 1)
            coverage[distance <= 0] = 0
            coverage = np.rint(coverage * 255).astype(np.uint8)
            dest = alpha[y - top:y - top + len(yy), x0 - left:x1 - left]
            np.maximum(dest, coverage, out=dest)
    return (left, top, right, bottom), alpha


def zip_channel(stream, chunks):
    start = stream.tell()
    stream.write(pack('H', 2))
    compressor = zlib.compressobj(6)
    for chunk in chunks:
        stream.write(compressor.compress(chunk))
    stream.write(compressor.flush())
    return stream.tell() - start


def constant_chunks(value, size):
    block = bytes([value]) * min(size, 1024 * 1024)
    while size:
        count = min(size, len(block))
        yield block[:count]
        size -= count


def layer_record(name, box, lengths, opacity=255):
    left, top, right, bottom = box
    # ASCII fallback plus the authoritative UTF-16 layer name (including non-BMP).
    fallback = name.encode('ascii', 'replace')[:255]
    pascal = bytes([len(fallback)]) + fallback
    pascal += b'\0' * (-len(pascal) % 4)
    unicode_name = name.encode('utf-16-be', 'replace')
    payload = pack('I', len(unicode_name) // 2) + unicode_name
    tagged = b'8BIMluni' + pack('I', len(payload)) + payload + b'\0' * (len(payload) % 2)
    extra = pack('II', 0, 0) + pascal + tagged
    record = pack('iiiiH', top, left, bottom, right, 4)
    record += b''.join(pack('hI', channel, length) for channel, length in zip((0, 1, 2, -1), lengths))
    return record + b'8BIMnorm' + bytes((opacity, 0, 8, 0)) + pack('I', len(extra)) + extra


def check_dimensions(width, height):
    if not (4 <= width <= 30000 and 4 <= height <= 30000 and width * height <= MAX_PIXELS):
        raise ValueError('PSD dimensions must be 4 to 30000 pixels per side, up to 64 million pixels total')


def layer_pixels(width, height, layer):
    """Upper bound on the clipped bitmap, before allocating or writing one."""
    _, _, weight, strokes = layer[:4]
    if weight is None:
        return width * height
    if len(layer) > 4 and layer[4]:
        strokes = (outset_corners(strokes[0][:4], weight + 1),)
        margin = 0
    else:
        margin = weight / 2 + 1
    left, right, top, bottom = width, 0, height, 0
    for stroke in strokes:
        for x, y in stroke:
            left, right = min(left, x), max(right, x)
            top, bottom = min(top, y), max(bottom, y)
    w = min(width, math.ceil(right + margin)) - max(0, math.floor(left - margin))
    h = min(height, math.ceil(bottom + margin)) - max(0, math.floor(top - margin))
    return max(1, max(0, w) * max(0, h))


def check_disk_space(path, folder, width, height, layers):
    # Allow for the alpha deflate stream, three constant-colour streams, merged
    # PackBits rows and metadata. The existing destination stays in place.
    channels = 0
    for layer in layers:
        pixels = layer_pixels(width, height, layer)
        channels += pixels + (pixels + 63) // 64 + 1024
    merged = 4 * height * (width + (width + 127) // 128 + 2)
    scratch = channels + merged
    output = scratch + 8 * height + sum(512 + len(layer[0]) * 5 for layer in layers)
    shared = os.stat(path.parent).st_dev == os.stat(folder).st_dev
    if (shutil.disk_usage(folder).free < scratch + (output if shared else 0)
            or shutil.disk_usage(path.parent).free < output):
        raise ValueError('Insufficient free space for the PSD and its temporary files')


def read_alpha(stream, decoder, count):
    """Inflate exactly the next strip from the layer's existing PSD alpha channel."""
    result = bytearray()
    while len(result) < count:
        block = decoder.unconsumed_tail or stream.read(32768)
        decoded = decoder.decompress(block, count - len(result))
        if not block and not decoded:
            raise OSError('Could not read the temporary PSD layer')
        result.extend(decoded)
    return result


def write_psd(path, width, height, ppi, layers, progress=None, *, mask_layer=None):
    """Atomically replace destination only after a complete file was written.

    `layers` are ordered bottom-to-top. Dimensions are the actual output pixels.
    """
    check_dimensions(width, height)
    if not math.isfinite(ppi) or not 1 <= ppi <= 10000:
        raise ValueError('PPI must be between 1 and 10000')
    layers = list(layers)
    if mask_layer is not None:
        if not math.isfinite(mask_layer[1]) or not 0 <= mask_layer[1] <= 1:
            raise ValueError('Mask opacity must be between 0 and 100%')
        layers.insert(0, ('通過範囲マスク', (0, 0, 0), None, mask_layer))
    if not layers or len(layers) > 132:
        raise ValueError('Export between 1 and 132 guide layers')
    path = Path(path)
    output_tmp = None
    try:
        with tempfile.TemporaryDirectory(prefix='camera-frames-') as folder:
            check_disk_space(path, folder, width, height, layers)
            records, images, channels = [], [], []
            for i, layer in enumerate(layers):
                name, color, line_width, strokes = layer[:4]
                opacity = 255
                if line_width is None:
                    from .mask import rasterize as rasterize_mask
                    box, alpha = rasterize_mask(width, height, strokes[0])
                    opacity = round(strokes[1] * 255)
                elif len(layer) > 4 and layer[4]:
                    box, alpha = rasterize_frame(width, height, strokes[0][:4], line_width)
                else:
                    box, alpha = rasterize(width, height, strokes, line_width)
                rgb = tuple(round(max(0, min(1, c)) * 255) for c in color)
                channel_path = Path(folder) / f'{i}.channels'
                with channel_path.open('wb') as out:
                    lengths = [zip_channel(out, constant_chunks(c, alpha.size)) for c in rgb]
                    alpha_offset = out.tell() + 2  # Skip the PSD compression method.
                    lengths.append(zip_channel(out, (alpha[y:y + STRIP].tobytes() for y in range(0, alpha.shape[0], STRIP))))
                records.append(layer_record(name, box, lengths, opacity))
                channels.append(channel_path)
                images.append((box, rgb, alpha_offset, opacity))
                del alpha
                if progress:
                    progress(0.6 * (i + 1) / len(layers))

            merged_paths = [Path(folder) / f'merged-{c}' for c in range(4)]
            counts = [bytearray() for _ in range(4)]
            with ExitStack() as stack:
                merged = [stack.enter_context(p.open('wb')) for p in merged_paths]
                sources = []
                for channel, (_, _, offset, _) in zip(channels, images):
                    source = stack.enter_context(channel.open('rb'))
                    source.seek(offset)
                    sources.append((source, zlib.decompressobj()))
                for y in range(0, height, STRIP):
                    rows = min(STRIP, height - y)
                    comp = np.zeros((rows, width, 4), dtype=np.float32)
                    for (box, rgb, _, opacity), (source, decoder) in zip(images, sources):
                        left, top, right, bottom = box
                        start, end = max(y, top), min(y + rows, bottom)
                        if start >= end:
                            continue
                        strip = read_alpha(source, decoder, (end - start) * (right - left))
                        aa = np.frombuffer(strip, dtype=np.uint8).reshape(end - start, right - left).astype(np.float32) / 255
                        if opacity != 255:
                            aa *= opacity / 255
                        dest = comp[start - y:end - y, left:right]
                        dest[:, :, :3] *= (1 - aa[:, :, None])
                        dest[:, :, :3] += np.asarray(rgb, dtype=np.float32)[None, None, :] * aa[:, :, None]
                        dest[:, :, 3] *= (1 - aa)
                        dest[:, :, 3] += aa
                    # Merged RGB carries a white matte; individual layers do not.
                    comp[:, :, :3] += (1 - comp[:, :, 3:4]) * 255
                    comp[:, :, 3] *= 255
                    pixels = np.rint(np.clip(comp, 0, 255)).astype(np.uint8)
                    for c in range(4):
                        for row in pixels[:, :, c]:
                            encoded = packbits(row)
                            counts[c].extend(pack('H', len(encoded)))
                            merged[c].write(encoded)
                    if progress:
                        progress(0.6 + 0.35 * (y + rows) / height)

            layer_size = 2 + sum(map(len, records)) + sum(p.stat().st_size for p in channels)
            layer_pad = layer_size % 2
            if layer_size + layer_pad + 8 > 0xffffffff:
                raise ValueError('The layer data exceeds the PSD format limit')
            resolution = pack('IHHIHH', round(ppi * 65536), 1, 1, round(ppi * 65536), 1, 1)
            resources = b'8BIM' + pack('H', 1005) + b'\0\0' + pack('I', len(resolution)) + resolution
            fd, output_tmp = tempfile.mkstemp(prefix='.' + path.name + '-', suffix='.tmp', dir=path.parent)
            with os.fdopen(fd, 'wb') as out:
                out.write(b'8BPS' + pack('H', 1) + b'\0' * 6 + pack('HIIHH', 4, height, width, 8, 3))
                out.write(pack('I', 0))
                out.write(pack('I', len(resources)) + resources)
                out.write(pack('IIh', 4 + layer_size + layer_pad + 4, layer_size + layer_pad, -len(layers)))
                for record in records:
                    out.write(record)
                for channel in channels:
                    with channel.open('rb') as source:
                        shutil.copyfileobj(source, out)
                out.write(b'\0' * layer_pad + pack('I', 0))
                out.write(pack('H', 1))
                for count in counts:
                    out.write(count)
                for merged in merged_paths:
                    with merged.open('rb') as source:
                        shutil.copyfileobj(source, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(output_tmp, path)
            output_tmp = None
            if progress:
                progress(1.0)
    finally:
        if output_tmp and os.path.exists(output_tmp):
            os.unlink(output_tmp)
