#!/usr/bin/env python3
"""
Extract atlases, background-masked sprites and animations from an 8 MiB
SPI NOR dump.

Usage
-----
    python3 asset_extract.py new_dump.bin extracted/
    python3 asset_extract.py --input new_dump.bin --output extracted/

The sprite tables and atlas geometry live in the MCU firmware, not in the
NOR dump.  They are bundled in ``asset_tables.json`` next to this script, so
the tool needs only the dump.  Use ``--tables`` to point at another metadata
file.

Background masking
------------------
The atlases store sprites on top of their screen background.  For each sprite
the tool registers the background screen (or the clean background sprite) at
the best matching offset, then removes pixels that come from that background.
The offset is also the sprite's on-screen rendering location when the
background is a full-screen image.

The metadata chooses a per-atlas mask mode.  Pink and balloon use the literal
``background`` mode because their smooth glow is a direct copy of the clean
background sprite.  Stars and Disc use ``combined``: a pixel stays only when
it differs from the registered background AND is bright or saturated, which
removes residual starfield/record noise whose exact pattern differs between
the atlas and the background image; small isolated islands are dropped.
``--mask-mode`` overrides the per-atlas choice.

* ``theme_pink`` / ``theme_balloon`` / ``theme_stars`` use the clean
  108x160 background sprite at record 58.
* ``theme_disc`` uses frames of the ``disc_theme`` animation.
* All other atlases have a black background; black pixels are masked.

Duplicate records
-----------------
Every theme table uses fixed 10-slot digit groups.  The firmware fills the
unused slots with copies of a neighbouring glyph (for example pink
records 015..021 all point at the same "3" sprite).  These are intentional
aliases, not extraction errors.  The extractor detects identical
``(nor, src_x, src_y, w, h)`` records, writes the canonical PNG once, and
points alias manifest rows at that canonical file.  The alias index is
recorded in ``duplicate_of``.
"""

import argparse
import csv
import json
import os
import struct
import sys
import zlib


# --------------------------------------------------------------------------
# metadata
# --------------------------------------------------------------------------

def load_meta(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def find_meta(script_path, explicit):
    if explicit:
        return explicit
    here = os.path.dirname(os.path.abspath(script_path))
    default = os.path.join(here, "asset_tables.json")
    if os.path.exists(default):
        return default
    raise SystemExit("missing asset_tables.json next to %s" % script_path)


def find_animation(meta, name):
    for anim in meta["animations"]:
        if anim["name"] == name:
            return anim
    raise KeyError(name)


# --------------------------------------------------------------------------
# PNG writer (8-bit RGB or RGBA, no external dependencies)
# --------------------------------------------------------------------------

def write_png(path, w, h, pixels, channels):
    if channels not in (3, 4):
        raise ValueError("channels must be 3 or 4")
    color_type = 2 if channels == 3 else 6
    stride = w * channels
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        raw += pixels[y * stride:(y + 1) * stride]

    def chunk(tag, data):
        body = tag + data
        return (struct.pack(">I", len(data)) + body +
                struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", w, h, 8, color_type, 0, 0, 0)
    with open(path, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n" +
                 chunk(b"IHDR", header) +
                 chunk(b"IDAT", zlib.compress(bytes(raw), 9)) +
                 chunk(b"IEND", b""))


# --------------------------------------------------------------------------
# RGB565 helpers
# --------------------------------------------------------------------------

def rgb565(dump, off):
    return (dump[off] << 8) | dump[off + 1]


def to_rgb(v):
    return (((v >> 11) & 0x1F) * 255 // 31,
            ((v >> 5) & 0x3F) * 255 // 63,
            (v & 0x1F) * 255 // 31)


def dist565(a, b):
    return (abs(((a >> 11) & 0x1F) - ((b >> 11) & 0x1F)) +
            abs(((a >> 5) & 0x3F) - ((b >> 5) & 0x3F)) +
            abs((a & 0x1F) - (b & 0x1F)))


def crop565(dump, base, atlas_w, x, y, w, h):
    out = [0] * (w * h)
    for row in range(h):
        src = base + ((y + row) * atlas_w + x) * 2
        dst = row * w
        for col in range(w):
            out[dst + col] = rgb565(dump, src + col * 2)
    return out


def render_rgb(dump, base, atlas_w, x, y, w, h):
    rgb = bytearray(w * h * 3)
    for row in range(h):
        src = base + ((y + row) * atlas_w + x) * 2
        for col in range(w):
            r, g, b = to_rgb(rgb565(dump, src + col * 2))
            i = (row * w + col) * 3
            rgb[i] = r
            rgb[i + 1] = g
            rgb[i + 2] = b
    return rgb


def render_rgba(pixels, alpha):
    rgba = bytearray(len(pixels) * 4)
    for i, v in enumerate(pixels):
        if alpha[i]:
            r, g, b = to_rgb(v)
            o = i * 4
            rgba[o] = r
            rgba[o + 1] = g
            rgba[o + 2] = b
            rgba[o + 3] = 255
    return rgba


# --------------------------------------------------------------------------
# background masking
# --------------------------------------------------------------------------

def black_fraction(pixels, w, h):
    """Fraction of the one-pixel border that is exactly black."""
    if not w or not h:
        return 0.0
    pts = set()
    for x in range(w):
        pts.add((x, 0))
        pts.add((x, h - 1))
    for y in range(h):
        pts.add((0, y))
        pts.add((w - 1, y))
    black = sum(1 for x, y in pts if pixels[y * w + x] == 0)
    return black / len(pts)


def black_alpha(pixels, threshold):
    if threshold <= 0:
        return [0 if v == 0 else 255 for v in pixels]
    alpha = [255] * len(pixels)
    for i, v in enumerate(pixels):
        r, g, b = to_rgb(v)
        if max(r, g, b) <= threshold:
            alpha[i] = 0
    return alpha


def match_count(sprite, w, h, bg, bw, dx, dy, tol, sx=2, sy=2):
    hits = total = 0
    for y in range(0, h, sy):
        srow = y * w
        brow = (dy + y) * bw + dx
        for x in range(0, w, sx):
            total += 1
            if dist565(sprite[srow + x], bg[brow + x]) <= tol:
                hits += 1
    return hits, total


def best_match(sprite, w, h, bg, bw, bh, tol):
    """Return (ratio, dx, dy) for the best background registration."""
    if w > bw or h > bh:
        return 0.0, 0, 0
    max_dx, max_dy = bw - w, bh - h
    best = (-1.0, 0, 0)

    for dy in range(0, max_dy + 1, 3):
        for dx in range(0, max_dx + 1, 3):
            hits, total = match_count(sprite, w, h, bg, bw, dx, dy, tol, 2, 2)
            ratio = hits / total if total else 0.0
            if ratio > best[0]:
                best = (ratio, dx, dy)

    bx, by = best[1], best[2]
    for dy in range(max(0, by - 3), min(max_dy, by + 3) + 1):
        for dx in range(max(0, bx - 3), min(max_dx, bx + 3) + 1):
            hits, total = match_count(sprite, w, h, bg, bw, dx, dy, tol, 1, 1)
            ratio = hits / total if total else 0.0
            if ratio > best[0]:
                best = (ratio, dx, dy)
    return best


def luma565(v):
    r, g, b = to_rgb(v)
    return (r * 299 + g * 587 + b * 114) // 1000


def sat565(v):
    r, g, b = to_rgb(v)
    mx, mn = max(r, g, b), min(r, g, b)
    return 0 if mx == 0 else (mx - mn) * 255 // mx


def filter_components(keep, w, h, min_area):
    """Keep connected foreground components of at least min_area pixels."""
    n = w * h
    alpha = [0] * n
    seen = bytearray(n)
    for start in range(n):
        if not keep[start] or seen[start]:
            continue
        stack = [start]
        seen[start] = 1
        comp = []
        while stack:
            j = stack.pop()
            comp.append(j)
            y, x = divmod(j, w)
            for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if 0 <= nx < w and 0 <= ny < h:
                    k = ny * w + nx
                    if keep[k] and not seen[k]:
                        seen[k] = 1
                        stack.append(k)
        if len(comp) >= min_area:
            for j in comp:
                alpha[j] = 255
    return alpha


def image_alpha(sprite, w, h, bg, bw, dx, dy, tol, mode,
                luma_thr, sat_thr, min_area):
    if mode == "background":
        return [0 if dist565(sprite[y * w + x],
                             bg[(dy + y) * bw + dx + x]) <= tol
                else 255
                for y in range(h) for x in range(w)]

    # Combined mode: a pixel stays if it differs from the registered
    # background AND looks like foreground (bright or saturated).  Small
    # isolated islands (starfield specks, compression noise) are dropped.
    keep = bytearray(w * h)
    for y in range(h):
        srow = y * w
        brow = (dy + y) * bw + dx
        for x in range(w):
            v = sprite[srow + x]
            if (dist565(v, bg[brow + x]) > tol and
                    (luma565(v) >= luma_thr or sat565(v) >= sat_thr)):
                keep[srow + x] = 1
    return filter_components(keep, w, h, min_area)


def prepare_background(dump, atlas, meta):
    cfg = atlas["background"]
    kind = cfg["type"]
    if kind == "black":
        return kind, []
    if kind == "sprite":
        rec = atlas["records"][cfg["sprite_index"]]
        pixels = crop565(dump, atlas["atlas_addr"], atlas["atlas_w"],
                        cfg["src_x"], cfg["src_y"], cfg["w"], cfg["h"])
        label = "%s#%03d" % (atlas["name"], cfg["sprite_index"])
        return kind, [(label, pixels, cfg["w"], cfg["h"], None)]
    if kind == "animation":
        anim = find_animation(meta, cfg["animation"])
        candidates = []
        for frame in cfg["frames"]:
            off = anim["base"] + frame * anim["stride"]
            pixels = crop565(dump, off, anim["w"], 0, 0, anim["w"], anim["h"])
            candidates.append(("%s#%03d" % (anim["name"], frame), pixels,
                               anim["w"], anim["h"], frame))
        return kind, candidates
    raise ValueError("unknown background type %r" % kind)


# --------------------------------------------------------------------------
# extraction
# --------------------------------------------------------------------------

def extract_atlas(dump, meta, atlas, out_dir, manifest):
    name = atlas["name"]
    aw, ah = atlas["atlas_w"], atlas["atlas_h"]
    base = atlas["atlas_addr"]
    if base + aw * ah * 2 > len(dump):
        raise SystemExit("%s: atlas 0x%06X outside dump" % (name, base))

    os.makedirs(os.path.join(out_dir, "atlases"), exist_ok=True)
    rel = os.path.join("atlases", name + ".png")
    write_png(os.path.join(out_dir, rel), aw, ah,
              render_rgb(dump, base, aw, 0, 0, aw, ah), 3)
    manifest.append(dict(
        kind="atlas", name=name, file=rel, parent=name,
        table_addr="0x%08X" % atlas["table_addr"], table_index="",
        record_addr="", nor_offset="0x%06X" % base,
        src_x="", src_y="", width=aw, height=ah,
        atlas_width=aw, atlas_height=ah,
        screen_x="", screen_y="", bg="", bg_offset_x="", bg_offset_y="",
        bytes=aw * ah * 2, duplicate_of="",
        note="%d records, %dx%d RGB565 big-endian" % (atlas["count"], aw, ah)))
    print("  atlas %-14s %dx%d -> %s" % (name, aw, ah, rel))
    return rel


def extract_sprites(dump, meta, atlas, out_dir, manifest, args):
    name = atlas["name"]
    aw, ah, base = atlas["atlas_w"], atlas["atlas_h"], atlas["atlas_addr"]
    bg_kind, candidates = prepare_background(dump, atlas, meta)
    bg_cfg = atlas["background"]
    mask_mode = args.mask_mode or bg_cfg.get("mask_mode", "combined")
    sprite_dir = os.path.join(out_dir, "sprites", name)
    os.makedirs(sprite_dir, exist_ok=True)

    seen = {}          # record key -> canonical manifest row
    duplicate_rows = []

    for seq, rec in enumerate(atlas["records"]):
        w, h = rec["w"], rec["h"]
        if w <= 0 or h <= 0:
            continue
        if rec["src_x"] + w > aw or rec["src_y"] + h > ah:
            print("  %s/%03d: rect outside atlas, skipped" % (name, seq))
            continue

        key = (rec["nor"], rec["src_x"], rec["src_y"], w, h)
        if key in seen:
            # The firmware uses fixed 10-slot digit groups; several slots are
            # deliberate aliases of one glyph.  Reuse the canonical output
            # instead of masking and writing byte-identical files again.
            canon = seen[key]
            dup_of = canon["name"]
            rel = canon["file"]

            row = dict(
                kind="sprite", name="%s/%03d" % (name, seq), file=rel,
                parent=name,
                table_addr="0x%08X" % atlas["table_addr"],
                table_index=rec.get("table_index", seq),
                record_addr="0x%08X" % rec["record_addr"],
                nor_offset="0x%06X" % (base + (rec["src_y"] * aw +
                                               rec["src_x"]) * 2),
                src_x=rec["src_x"], src_y=rec["src_y"], width=w, height=h,
                atlas_width=aw, atlas_height=ah,
                screen_x=canon["screen_x"], screen_y=canon["screen_y"],
                bg=canon["bg"],
                bg_offset_x=canon["bg_offset_x"],
                bg_offset_y=canon["bg_offset_y"],
                bytes=w * h * 2,
                duplicate_of=dup_of,
                note="duplicate of %s" % dup_of)
            manifest.append(row)
            duplicate_rows.append((seq, dup_of))
            continue

        pixels = crop565(dump, base, aw, rec["src_x"], rec["src_y"], w, h)
        is_bg_sprite = (bg_kind == "sprite" and
                        seq == bg_cfg["sprite_index"])
        screen_x = screen_y = ""
        bg_label = "black"
        bg_dx = bg_dy = ""
        ratio = ""

        if args.no_mask:
            alpha = [255] * len(pixels)
            bg_label = "none"
        elif is_bg_sprite:
            alpha = [255] * len(pixels)
            bg_label = "background"
            screen_x, screen_y = 0, 0
        else:
            border_black = black_fraction(pixels, w, h)
            use_image = (bg_kind != "black" and
                         border_black < args.border_black)
            if use_image:
                best = (-1.0, 0, 0, "", None)
                for label, bg_pixels, bw, bh, frame in candidates:
                    r, dx, dy = best_match(pixels, w, h, bg_pixels,
                                           bw, bh, args.tolerance)
                    if r > best[0]:
                        best = (r, dx, dy, label, frame)
                if best[0] < args.min_match:
                    use_image = False
                else:
                    ratio, dx, dy, bg_label, frame = best
                    bg_pixels = next(c[1] for c in candidates
                                     if c[0] == bg_label)
                    bw, bh = next((c[2], c[3]) for c in candidates
                                  if c[0] == bg_label)
                    alpha = image_alpha(pixels, w, h, bg_pixels,
                                        bw, dx, dy, args.tolerance,
                                        mask_mode, args.luma_threshold,
                                        args.sat_threshold, args.min_area)
                    bg_dx, bg_dy = dx, dy
                    screen_x, screen_y = dx, dy
            if not use_image:
                alpha = black_alpha(pixels, args.black_threshold)
                bg_label = "black"

        rel = os.path.join("sprites", name, "%03d.png" % seq)
        write_png(os.path.join(out_dir, rel), w, h,
                  render_rgba(pixels, alpha), 4)
        row = dict(
            kind="sprite", name="%s/%03d" % (name, seq), file=rel,
            parent=name,
            table_addr="0x%08X" % atlas["table_addr"],
            table_index=rec.get("table_index", seq),
            record_addr="0x%08X" % rec["record_addr"],
            nor_offset="0x%06X" % (base + (rec["src_y"] * aw +
                                           rec["src_x"]) * 2),
            src_x=rec["src_x"], src_y=rec["src_y"], width=w, height=h,
            atlas_width=aw, atlas_height=ah,
            screen_x=screen_x, screen_y=screen_y,
            bg=bg_label, bg_offset_x=bg_dx, bg_offset_y=bg_dy,
            bytes=w * h * 2, duplicate_of="",
            note=("background sprite; not masked" if is_bg_sprite else
                  ("masked against %s at (%s,%s)" % (bg_label, bg_dx, bg_dy)
                   if bg_label not in ("black", "none") else
                   ("masked black" if not args.no_mask else "unmasked"))))
        manifest.append(row)
        seen[key] = row
    if duplicate_rows:
        groups = {}
        for seq, canon in duplicate_rows:
            groups.setdefault(canon, []).append("%03d" % seq)
        print("  duplicates %-9s %d aliases" % (name, len(duplicate_rows)))
        for canon, aliases in groups.items():
            print("    %s -> %s" % (canon, ", ".join(aliases)))
    print("  sprites %-12s %3d -> sprites/%s/" %
          (name, len(atlas["records"]), name))


def extract_animations(dump, meta, out_dir, manifest):
    for anim in meta["animations"]:
        name = anim["name"]
        base, count = anim["base"], anim["frames"]
        w, h, stride = anim["w"], anim["h"], anim["stride"]
        if base + count * stride > len(dump):
            raise SystemExit("%s: animation 0x%06X outside dump" % (name, base))
        d = os.path.join(out_dir, "animations", name)
        os.makedirs(d, exist_ok=True)
        for frame in range(count):
            off = base + frame * stride
            rel = os.path.join("animations", name, "%03d.png" % frame)
            write_png(os.path.join(out_dir, rel), w, h,
                      render_rgb(dump, off, w, 0, 0, w, h), 3)
            manifest.append(dict(
                kind="animation_frame", name="%s/%03d" % (name, frame),
                file=rel, parent=name,
                table_addr="", table_index=frame, record_addr="",
                nor_offset="0x%06X" % off,
                src_x="", src_y="", width=w, height=h,
                atlas_width=w, atlas_height=h,
                screen_x=anim["screen_x"], screen_y=anim["screen_y"],
                bg="", bg_offset_x="", bg_offset_y="",
                bytes=w * h * 2, duplicate_of="", note=anim["note"]))
        print("  anim  %-14s %3d -> animations/%s/" % (name, count, name))


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

FIELDS = ["kind", "name", "file", "parent", "table_addr", "table_index",
          "record_addr", "nor_offset", "src_x", "src_y", "width", "height",
          "atlas_width", "atlas_height", "screen_x", "screen_y", "bg",
          "bg_offset_x", "bg_offset_y", "bytes", "duplicate_of", "note"]


def main(argv=None):
    here = os.path.abspath(sys.argv[0])
    ap = argparse.ArgumentParser(
        description="Extract atlases, masked sprites and animations from an "
                    "8 MiB SPI NOR dump.")
    ap.add_argument("input", nargs="?", help="8 MiB flash dump")
    ap.add_argument("output", nargs="?", help="destination directory")
    ap.add_argument("--input", dest="input_opt", help="8 MiB flash dump")
    ap.add_argument("--output", dest="output_opt", help="destination directory")
    ap.add_argument("--tables", default=None,
                    help="metadata JSON (default: asset_tables.json next to "
                         "this script)")
    ap.add_argument("--no-mask", action="store_true",
                    help="extract opaque sprites (no background masking)")
    ap.add_argument("--tolerance", type=int, default=6,
                    help="RGB565 colour distance for background matching "
                         "(default 6)")
    ap.add_argument("--black-threshold", type=int, default=0,
                    help="0-255 max channel treated as black background "
                         "(default 0 = exact black)")
    ap.add_argument("--border-black", type=float, default=0.9,
                    help="skip background search when this fraction of the "
                         "sprite border is black (default 0.9)")
    ap.add_argument("--min-match", type=float, default=0.05,
                    help="minimum background match ratio before falling back "
                         "to black masking (default 0.05)")
    ap.add_argument("--mask-mode", choices=("combined", "background"),
                    default=None,
                    help="override every atlas's mask mode; by default each "
                         "atlas uses its metadata setting (combined or "
                         "background)")
    ap.add_argument("--luma-threshold", type=int, default=140,
                    help="combined mode: minimum luma for foreground "
                         "(default 140)")
    ap.add_argument("--sat-threshold", type=int, default=90,
                    help="combined mode: minimum saturation for foreground "
                         "(default 90)")
    ap.add_argument("--min-area", type=int, default=4,
                    help="combined mode: drop foreground islands smaller "
                         "than this many pixels (default 4)")
    ap.add_argument("--json", action="store_true",
                    help="also write manifest.json")
    args = ap.parse_args(argv)

    src = args.input_opt or args.input
    dst = args.output_opt or args.output
    if not src or not dst:
        ap.error("input dump and output directory are required")

    meta_path = find_meta(here, args.tables)
    meta = load_meta(meta_path)
    dump = open(src, "rb").read()
    if len(dump) != meta["dump_size"]:
        raise SystemExit("%s: expected %d bytes, got %d" %
                         (src, meta["dump_size"], len(dump)))

    os.makedirs(dst, exist_ok=True)
    print("input  %s (%d bytes)" % (src, len(dump)))
    print("output %s" % os.path.abspath(dst))
    print("tables %s" % meta_path)

    manifest = []
    print("atlases:")
    for atlas in meta["atlases"]:
        extract_atlas(dump, meta, atlas, dst, manifest)

    print("sprites:")
    for atlas in meta["atlases"]:
        extract_sprites(dump, meta, atlas, dst, manifest, args)

    print("animations:")
    extract_animations(dump, meta, dst, manifest)

    csv_path = os.path.join(dst, "manifest.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(manifest)
    if args.json:
        with open(os.path.join(dst, "manifest.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=1)
    print("manifest %s (%d rows)" % (csv_path, len(manifest)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
