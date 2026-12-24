#!/usr/bin/env python3
"""
Build an 8 MiB SPI NOR image from an ``asset_extract.py`` output directory.

Inputs
------
    <source>/manifest.csv
    <source>/sprites/...        RGBA sprites
    <source>/animations/...     RGB animation frames
    <source>/atlases/...        optional; only with --with-atlases

For every sprite the builder takes the RGBA pixels, crops the sprite's theme
background at the recorded ``screen_x``/``screen_y`` rendering location, and
composites the two into opaque RGB565.  The result is written back at the
sprite's ``nor_offset`` using the atlas stride.  Animation frames and (when
requested) atlas PNGs are written directly.

Usage
-----
    python3 build_image.py extracted/ new_dump_rebuilt.bin
    python3 build_image.py --source extracted/ --output new_dump_rebuilt.bin

Options
-------
    --base IMAGE       start from an existing 8 MiB image instead of 0xFF fill
    --with-atlases     also write <source>/atlases/*.png (fills atlas gaps)
    --fill {ff,00}     blank-image fill byte (default ff)
    --keep-duplicates  also process alias rows (default: they are skipped
                       because they cover the same rectangle as the canonical)
"""

import argparse
import csv
import os
import struct
import sys
import zlib

IMAGE_SIZE = 0x800000


# --------------------------------------------------------------------------
# PNG reader (8-bit, non-interlaced; handles RGB, RGBA, gray, palette)
# --------------------------------------------------------------------------

def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def read_png(path):
    """Return (width, height, RGBA bytes)."""
    data = open(path, "rb").read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("%s: not a PNG" % path)
    pos = 8
    w = h = bitdepth = colortype = interlace = None
    idat = bytearray()
    palette = None
    trns = None
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        tag = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if tag == b"IHDR":
            w, h, bitdepth, colortype, _, _, interlace = struct.unpack(
                ">IIBBBBB", body)
        elif tag == b"PLTE":
            palette = body
        elif tag == b"tRNS":
            trns = body
        elif tag == b"IDAT":
            idat += body
        elif tag == b"IEND":
            break
    if bitdepth != 8 or interlace:
        raise ValueError("%s: only 8-bit non-interlaced PNGs supported" % path)
    if colortype not in (0, 2, 3, 4, 6):
        raise ValueError("%s: unsupported colour type %d" % (path, colortype))

    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[colortype]
    raw = zlib.decompress(bytes(idat))
    stride = w * channels
    rows = []
    prev = bytearray(stride)
    p = 0
    for _ in range(h):
        f = raw[p]
        p += 1
        cur = bytearray(raw[p:p + stride])
        p += stride
        if f == 1:      # Sub
            for i in range(channels, stride):
                cur[i] = (cur[i] + cur[i - channels]) & 0xFF
        elif f == 2:    # Up
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 0xFF
        elif f == 3:    # Average
            for i in range(stride):
                a = cur[i - channels] if i >= channels else 0
                cur[i] = (cur[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif f == 4:    # Paeth
            for i in range(stride):
                a = cur[i - channels] if i >= channels else 0
                c = prev[i - channels] if i >= channels else 0
                cur[i] = (cur[i] + _paeth(a, prev[i], c)) & 0xFF
        elif f != 0:
            raise ValueError("%s: bad PNG filter %d" % (path, f))
        rows.append(cur)
        prev = cur

    rgba = bytearray(w * h * 4)
    for y, row in enumerate(rows):
        for x in range(w):
            if colortype == 6:
                r, g, b, a = row[x * 4:x * 4 + 4]
            elif colortype == 2:
                r, g, b = row[x * 3:x * 3 + 3]
                a = 255
            elif colortype == 0:
                r = g = b = row[x]
                a = 255
            elif colortype == 4:
                r = g = b = row[x * 2]
                a = row[x * 2 + 1]
            else:  # palette
                idx = row[x]
                r, g, b = palette[idx * 3:idx * 3 + 3]
                a = trns[idx] if trns and idx < len(trns) else 255
            o = (y * w + x) * 4
            rgba[o] = r
            rgba[o + 1] = g
            rgba[o + 2] = b
            rgba[o + 3] = a
    return w, h, rgba


def read_rgb(path):
    """Return (width, height, RGB bytes), compositing alpha over black."""
    w, h, rgba = read_png(path)
    if all(rgba[i] == 255 for i in range(3, len(rgba), 4)):
        rgb = bytearray(w * h * 3)
        for i in range(w * h):
            rgb[i * 3:i * 3 + 3] = rgba[i * 4:i * 4 + 3]
        return w, h, bytes(rgb)
    rgb = bytearray(w * h * 3)
    for i in range(w * h):
        a = rgba[i * 4 + 3]
        for c in range(3):
            rgb[i * 3 + c] = rgba[i * 4 + c] * a // 255
    return w, h, bytes(rgb)


# --------------------------------------------------------------------------
# RGB565 / compositing
# --------------------------------------------------------------------------

def rgb565_be(r, g, b):
    v = (((r * 31 + 127) // 255) << 11) | \
        (((g * 63 + 127) // 255) << 5) | \
        ((b * 31 + 127) // 255)
    return bytes((v >> 8, v & 0xFF))


def row_file(row):
    """Manifest destination path; derive it for older manifests."""
    path = row.get("file")
    if path:
        return path
    kind = row.get("kind", "")
    name = row.get("name", "")
    if kind == "atlas":
        return "atlases/%s.png" % name
    if kind == "sprite":
        return "sprites/%s.png" % name
    if kind in ("animation_frame", "frame"):
        return "animations/%s.png" % name
    return name


def load_background(source, row):
    """Return (width, height, RGB) or None for black."""
    bg = (row.get("bg") or "").strip()
    if not bg or bg == "black" or bg in ("none", "background"):
        return None
    if "#" not in bg:
        print("  warning: unknown background %r, using black" % bg)
        return None
    name, idx = bg.rsplit("#", 1)
    try:
        idx = int(idx)
    except ValueError:
        print("  warning: bad background label %r, using black" % bg)
        return None
    candidates = [
        os.path.join(source, "sprites", name, "%03d.png" % idx),
        os.path.join(source, "animations", name, "%03d.png" % idx),
    ]
    for path in candidates:
        if os.path.exists(path):
            return read_rgb(path)
    print("  warning: background %s not found, using black" % bg)
    return None


def composite_sprite(source, row, bg):
    """Composite an RGBA sprite over its background; return RGB bytes."""
    path = os.path.join(source, row_file(row).replace("/", os.sep))
    w, h, rgba = read_png(path)
    rw, rh = int(row["width"]), int(row["height"])
    if (w, h) != (rw, rh):
        raise SystemExit("%s: PNG is %dx%d, manifest says %dx%d" %
                         (path, w, h, rw, rh))

    sx = int(row.get("screen_x") or 0)
    sy = int(row.get("screen_y") or 0)
    bw = bh = 0
    brgb = None
    if bg is not None:
        bw, bh, brgb = bg
        sx = max(0, min(sx, max(0, bw - w)))
        sy = max(0, min(sy, max(0, bh - h)))

    out = bytearray(w * h * 3)
    for y in range(h):
        for x in range(w):
            i = y * w + x
            a = rgba[i * 4 + 3]
            if a == 255:
                out[i * 3] = rgba[i * 4]
                out[i * 3 + 1] = rgba[i * 4 + 1]
                out[i * 3 + 2] = rgba[i * 4 + 2]
                continue
            if bg is None:
                br = bgc = bb = 0
            else:
                bxo, byo = sx + x, sy + y
                if 0 <= bxo < bw and 0 <= byo < bh:
                    o = (byo * bw + bxo) * 3
                    br, bgc, bb = brgb[o], brgb[o + 1], brgb[o + 2]
                else:
                    br = bgc = bb = 0
            if a == 0:
                out[i * 3] = br
                out[i * 3 + 1] = bgc
                out[i * 3 + 2] = bb
            else:
                sr, sg, sb = rgba[i * 4], rgba[i * 4 + 1], rgba[i * 4 + 2]
                out[i * 3] = (sr * a + br * (255 - a)) // 255
                out[i * 3 + 1] = (sg * a + bgc * (255 - a)) // 255
                out[i * 3 + 2] = (sb * a + bb * (255 - a)) // 255
    return out


def write_rgb565(image, offset, stride_px, w, h, rgb):
    end = offset + (h - 1) * stride_px * 2 + w * 2
    if offset < 0 or end > len(image):
        raise SystemExit("write outside image: 0x%06X..0x%06X" % (offset, end))
    for y in range(h):
        row = offset + y * stride_px * 2
        for x in range(w):
            i = (y * w + x) * 3
            v = rgb565_be(rgb[i], rgb[i + 1], rgb[i + 2])
            o = row + x * 2
            image[o] = v[0]
            image[o + 1] = v[1]


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Build an 8 MiB SPI NOR image from an asset_extract "
                    "output directory.")
    ap.add_argument("source", nargs="?", help="extraction output directory")
    ap.add_argument("output", nargs="?", help="8 MiB image to write")
    ap.add_argument("--source", dest="source_opt",
                    help="extraction output directory")
    ap.add_argument("--output", dest="output_opt", help="8 MiB image to write")
    ap.add_argument("--base", default=None,
                    help="start from an existing 8 MiB image instead of fill")
    ap.add_argument("--fill", choices=("ff", "00"), default="ff",
                    help="blank-image fill byte (default ff)")
    ap.add_argument("--with-atlases", action="store_true",
                    help="also write <source>/atlases/*.png")
    ap.add_argument("--keep-duplicates", action="store_true",
                    help="also process rows with duplicate_of set (default: "
                         "skip them because they cover the same rectangle)")
    args = ap.parse_args(argv)

    source = args.source_opt or args.source
    output = args.output_opt or args.output
    if not source or not output:
        ap.error("source directory and output filename are required")
    if not os.path.isdir(source):
        raise SystemExit("source directory not found: %s" % source)

    manifest_path = os.path.join(source, "manifest.csv")
    if not os.path.exists(manifest_path):
        raise SystemExit("missing %s" % manifest_path)
    with open(manifest_path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        raise SystemExit("empty manifest")

    if args.base:
        image = bytearray(open(args.base, "rb").read())
        if len(image) != IMAGE_SIZE:
            raise SystemExit("%s: expected 8 MiB, got %d bytes" %
                             (args.base, len(image)))
        print("base   %s (%d bytes)" % (args.base, len(image)))
    else:
        fill = 0xFF if args.fill == "ff" else 0x00
        image = bytearray([fill]) * IMAGE_SIZE
        print("blank  fill=0x%02X" % fill)

    counts = {"atlas": 0, "sprite": 0, "duplicate": 0,
              "animation_frame": 0, "missing": 0}

    for row in rows:
        kind = row.get("kind", "")
        if kind == "atlas":
            if not args.with_atlases:
                continue
            path = os.path.join(source, row_file(row).replace("/", os.sep))
            if not os.path.exists(path):
                counts["missing"] += 1
                continue
            w, h, rgb = read_rgb(path)
            write_rgb565(image, int(row["nor_offset"], 16), w, w, h, rgb)
            counts["atlas"] += 1
            continue

        if kind == "sprite":
            if row.get("duplicate_of") and not args.keep_duplicates:
                counts["duplicate"] += 1
                continue
            path = os.path.join(source, row_file(row).replace("/", os.sep))
            if not os.path.exists(path):
                print("  missing sprite %s" % path)
                counts["missing"] += 1
                continue
            bg = load_background(source, row)
            rgb = composite_sprite(source, row, bg)
            write_rgb565(image,
                         int(row["nor_offset"], 16),
                         int(row["atlas_width"]),
                         int(row["width"]), int(row["height"]),
                         rgb)
            counts["sprite"] += 1
            continue

        if kind in ("animation_frame", "frame"):
            path = os.path.join(source, row_file(row).replace("/", os.sep))
            if not os.path.exists(path):
                print("  missing frame %s" % path)
                counts["missing"] += 1
                continue
            w, h, rgb = read_rgb(path)
            write_rgb565(image, int(row["nor_offset"], 16), w, w, h, rgb)
            counts["animation_frame"] += 1
            continue

    with open(output, "wb") as fh:
        fh.write(image)

    print("built  %s (%d bytes)" % (output, len(image)))
    print("  atlases        %d" % counts["atlas"])
    print("  sprites        %d" % counts["sprite"])
    print("  duplicate rows %d skipped" % counts["duplicate"])
    print("  frames         %d" % counts["animation_frame"])
    if counts["missing"]:
        print("  missing inputs %d" % counts["missing"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
