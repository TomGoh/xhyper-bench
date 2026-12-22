"""Small bounded reader for opaque RGB/RGBA Android screenshots, without an image dependency.

Frame metadata and external pixel verdicts are necessary but not sufficient.
Measure changes in the middle 75% of the screen. Reject damaged, unsupported,
black, narrow-overlay and static images rather than inferring Guest content.
"""
from collections import Counter
import struct
import zlib


def _decode(data):
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("invalid_png")
    pos = 8
    parts = []
    size = None
    while pos + 12 <= len(data):
        n, tag = struct.unpack_from(">I4s", data, pos)
        start = pos + 8
        pos = start + n + 4
        if pos > len(data) or zlib.crc32(data[start-4:pos-4]) != int.from_bytes(data[pos-4:pos], "big"):
            raise ValueError("png_crc")
        if tag == b"IHDR" and start == 16 and n == 13:
            width, height, depth, color, comp, filt, interlace = struct.unpack_from(">IIBBBBB", data, start)
            if (color not in (2,6) or depth != 8 or comp or filt or interlace
                    or not 8 <= width <= 8192 or not 8 <= height <= 8192 or width*height > 16_777_216):
                raise ValueError("unsupported_png")
            channels = 4 if color == 6 else 3
            size = (width*channels + 1)*height
        elif tag == b"IDAT" and size:
            parts.append(data[start:pos-4])
        elif tag == b"IEND" and n == 0 and pos == len(data) and parts:
            break
        elif tag[0] < 97 and tag != b"PLTE":
            raise ValueError("invalid_png_layout")
    else:
        raise ValueError("incomplete_png")
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(b"".join(parts), size + 1)
    except zlib.error as exc:
        raise ValueError("png_inflate") from exc
    if not decoder.eof or decoder.unused_data or len(raw) != size:
        raise ValueError("png_length")
    return width, height, channels, raw


def _unfilter(row, up, method):
    if not method or (not any(row) and not any(up)):
        return
    left = corner = 0
    for x, above in enumerate(up):
        if method == 4:
            # PNG Paeth chooses the closest of the three adjacent bytes.
            dl, da, dc = abs(above-corner), abs(left-corner), abs(left+above-2*corner)
            prediction = left if dl <= da and dl <= dc else above if da <= dc else corner
        elif method == 3:
            prediction = (left+above)//2
        else:
            prediction = left if method == 1 else above
        left = row[x] = (row[x]+prediction) & 255
        corner = above


def body(data):
    width, height, channels, raw = _decode(data)
    stride = width*channels+1
    step = max(1, width//96)
    above = [bytearray(width) for _ in range(channels)]
    rows = []
    lit = span = count = 0
    for y in range(height):
        offset = y*stride
        mode = raw[offset]
        if mode > 4:
            raise ValueError("png_filter")
        for k in range(channels):
            row = bytearray(raw[offset+1+k:offset+stride:channels])
            _unfilter(row, above[k], mode)
            above[k] = row
        if y < height//8 or y >= height-height//8:
            continue
        if channels == 4 and min(above[3]) != 255:
            raise ValueError("transparent_capture")
        samples = bytes((a+2*b+c)//4 for a,b,c in zip(*(v[::step] for v in above[:3])))
        light = sum(v >= 8 for v in samples)
        lit += light
        span += light > 0
        count += len(samples)
        rows.append(samples)
    if lit/count < 0.005:
        raise ValueError("black_body")
    if span*8 < len(rows):
        raise ValueError("narrow_overlay")
    return (width, height), rows


def transition(before, after):
    if before[0] != after[0]:
        raise ValueError("frame_geometry")
    a, b = before[1], after[1]
    changed = sum(abs(x-y) >= 4 for row, other in zip(a,b) for x,y in zip(row,other))
    ratio = changed / (len(a)*len(a[0]))
    if ratio < 0.01:
        raise ValueError("unchanged_body")
    # Count exact displaced lines with non-uniform pixels and unique row positions.
    # Flat backgrounds and repeated separators must not attest a list scroll.
    left, right = Counter(a), Counter(b)
    positions = {line:i for i,line in enumerate(a) if left[line] == 1 and max(line)-min(line) >= 16}
    shifts = Counter(i-positions[line] for i,line in enumerate(b)
                     if line in positions and right[line] == 1 and abs(i-positions[line]) >= 2)
    offset, matches = shifts.most_common(1)[0] if shifts else (None, 0)
    return dict(body_changed_ratio=ratio, matched_rows=matches, vertical_offset=offset)
