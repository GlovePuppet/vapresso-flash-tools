#!/usr/bin/env python3
"""
Regenerate asset_tables.json from the stock MCU firmware.

The NOR dump contains the pixels but not the sprite tables.  This script
extracts the 16-byte records, atlas geometry and animation bases from
/home/mint/vapresso/vapresso.bin and writes the metadata consumed by
asset_extract.py.

    python3 make_asset_tables.py [firmware.bin] [-o asset_tables.json]
"""

import argparse
import json
import os
import struct

BASE = 0x08000000
DEFAULT_FW = "/home/mint/vapresso/vapresso.bin"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(HERE, "asset_tables.json")

# name, table address, count, atlas address, width, height
THEMES = [
    ("theme_basic", 0x0800C3F8, 66, 0x15CDE4, 140, 478),
    ("theme_race", 0x0800C818, 74, 0x17D8B4, 125, 336),
    ("theme_disc", 0x0800CCB8, 60, 0x1920D4, 130, 337),
    ("theme_pink", 0x0800D078, 70, 0x1A7718, 204, 352),
    ("theme_balloon", 0x0800D4D8, 70, 0x1CA818, 195, 310),
    ("theme_stars", 0x0800D938, 70, 0x1E805C, 202, 295),
]

# Atlas backgrounds.  Pink, balloon and stars each carry a clean 108x160
# background sprite at record 58; Disc uses its animation.  Pink/balloon use
# a literal background-pixel mask because their glow is bright; stars uses
# the combined mask to reject starfield noise.
BACKGROUNDS = {
    "theme_pink": dict(type="sprite", sprite_index=58,
                       src_x=0, src_y=192, w=108, h=160,
                       mask_mode="background"),
    "theme_balloon": dict(type="sprite", sprite_index=58,
                          src_x=0, src_y=150, w=108, h=160,
                          mask_mode="background"),
    "theme_stars": dict(type="sprite", sprite_index=58,
                        src_x=0, src_y=135, w=108, h=160,
                        mask_mode="combined"),
    "theme_disc": dict(type="animation", animation="disc_theme",
                       frames=[0, 4, 8, 12, 16, 20, 24, 28, 32, 36, 40],
                       mask_mode="combined"),
}

ANIMATIONS = [
    dict(name="charge", base=0x3285E8, frames=10, w=108, h=160,
         stride=0x8700, screen_x=0, screen_y=0,
         note="10 unique frames; firmware ping-pongs them"),
    dict(name="disc_theme", base=0x3852E8, frames=43, w=108, h=160,
         stride=0x8700, screen_x=0, screen_y=0,
         note="Disc theme record-player animation"),
    dict(name="no_pod", base=0x121CE4, frames=7, w=108, h=160,
         stride=0x8700, screen_x=0, screen_y=0,
         note="NO POD prompt"),
    dict(name="pod_in_out", base=0x2510E8, frames=26, w=106, h=160,
         stride=0x8480, screen_x=2, screen_y=0,
         note="pod in/out animation"),
    dict(name="stars_theme", base=0x4EFFE8, frames=59, w=108, h=160,
         stride=0x8700, screen_x=0, screen_y=0,
         note="Stars theme starfield animation"),
]


def record(fw, addr, index):
    off = addr - BASE
    x, y, nor, w, h, aw, ah = struct.unpack_from("<HHIHHHH", fw, off)
    return dict(table_index=index, record_addr=addr, src_x=x, src_y=y,
                nor=nor, w=w, h=h, atlas_w=aw, atlas_h=ah)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("firmware", nargs="?", default=DEFAULT_FW)
    ap.add_argument("-o", "--output", default=DEFAULT_OUT)
    args = ap.parse_args()

    fw = open(args.firmware, "rb").read()

    atlases = []
    for name, addr, count, atlas, aw, ah in THEMES:
        atlases.append(dict(
            name=name, kind="theme", table_addr=addr, count=count,
            atlas_addr=atlas, atlas_w=aw, atlas_h=ah,
            records=[record(fw, addr + k * 16, k) for k in range(count)]))

    # One contiguous 175-record table at 0x0800B908: 9 warning screens then
    # 166 pre-splash UI records (89 ui_theme + 77 ui_menu).
    mixed = 0x0800B908
    warn = [record(fw, mixed + k * 16, k) for k in range(9)]
    rest = [record(fw, mixed + k * 16, k - 9) for k in range(9, 175)]
    ui_theme = [r for r in rest if r["nor"] == 0x000000]
    ui_menu = [r for r in rest if r["nor"] == 0x068178]
    atlases.append(dict(name="warnings", kind="warnings", table_addr=mixed,
                        count=9, atlas_addr=0x2051E8, atlas_w=324,
                        atlas_h=480, records=warn))
    atlases.append(dict(name="ui_theme", kind="ui", table_addr=0x0800B998,
                        count=len(ui_theme), atlas_addr=0x000000,
                        atlas_w=510, atlas_h=418, records=ui_theme))
    atlases.append(dict(name="ui_menu", kind="ui", table_addr=0x0800B998,
                        count=len(ui_menu), atlas_addr=0x068178,
                        atlas_w=606, atlas_h=512, records=ui_menu))

    for atlas in atlases:
        atlas["background"] = BACKGROUNDS.get(
            atlas["name"],
            dict(type="black", mask_mode="background"))

    meta = dict(version=2, dump_size=0x800000, atlases=atlases,
                animations=ANIMATIONS)
    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1)
    print("wrote %s (%d bytes)" % (args.output, os.path.getsize(args.output)))
    for atlas in atlases:
        print("  %-14s %3d records  bg=%s/%s" %
              (atlas["name"], len(atlas["records"]),
               atlas["background"]["type"],
               atlas["background"].get("mask_mode", "")))


if __name__ == "__main__":
    main()
