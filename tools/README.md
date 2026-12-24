# asset_extract

Standalone extractor for the Vaporesso SPI NOR asset set.

```sh
python3 asset_extract.py new_dump.bin extracted/
```

or with named arguments:

```sh
python3 asset_extract.py --input new_dump.bin --output extracted/
```

Only the Python standard library is used.  The tool needs two files:

| File | Purpose |
|---|---|
| `asset_extract.py` | the extractor |
| `asset_tables.json` | device metadata: sprite tables, atlas geometry, animation bases |
| `make_asset_tables.py` | regenerates `asset_tables.json` from the MCU firmware |
| `build_image.py` | builds an 8 MiB flash image from the extracted assets |

The metadata lives next to the script and is loaded automatically.  It is
needed because the 16-byte sprite records and the atlas bases are stored in
the 64 KiB MCU firmware, not in the NOR dump.  `asset_tables.json` captures
the stock firmware's tables exactly, so the extractor works with only the
dump.  Use `--tables OTHER.json` for a different firmware revision.

To regenerate the metadata after a firmware change:

```sh
python3 make_asset_tables.py /path/to/vapresso.bin
```

## Output

```
extracted/
  atlases/
    theme_basic.png ... theme_stars.png
    warnings.png
    ui_theme.png, ui_menu.png
  sprites/
    theme_basic/000.png ...          (RGBA)
    theme_race/...
    theme_disc/...
    theme_pink/...
    theme_balloon/...
    theme_stars/...
    warnings/000.png ... 008.png
    ui_theme/...
    ui_menu/...
  animations/
    charge/000.png ... 009.png
    disc_theme/000.png ... 042.png
    no_pod/000.png ... 006.png
    pod_in_out/000.png ... 025.png
    stars_theme/000.png ... 058.png
  manifest.csv
  manifest.json          (only with --json)
```

Every animation frame is 108x160 RGB (the pod-in/out frames are 106x160 and
are drawn at screen `(2,0)`).  Atlases are RGB.  Sprites are RGBA with a
transparent background.

## Manifest

`manifest.csv` has one row per destination file:

| Field | Meaning |
|---|---|
| `kind` | `atlas`, `sprite`, `animation_frame` |
| `name` | logical name, e.g. `theme_stars/065` |
| `file` | path relative to the output directory |
| `parent` | atlas or animation name |
| `table_addr` | firmware address of the record table |
| `table_index` | index in that table |
| `record_addr` | firmware address of the 16-byte record |
| `nor_offset` | source offset in the dump (atlas base or pixel offset) |
| `src_x`, `src_y` | source rectangle in the atlas |
| `width`, `height` | sprite / frame size |
| `atlas_width`, `atlas_height` | atlas stride and height |
| `screen_x`, `screen_y` | on-screen location when it could be recovered |
| `bg` | `black`, `background`, `none`, or `<atlas>#NNN` / `<animation>#NNN` |
| `bg_offset_x`, `bg_offset_y` | background registration offset |
| `bytes` | raw RGB565 byte count |
| `duplicate_of` | canonical sprite name when this index is an alias |
| `note` | human-readable extraction note |

## Background masking

The atlases store each sprite on top of its screen background.  Three themes
carry a clean 108x160 background sprite at record 58, and Disc uses its
animation:

| Atlas | Background | Default mask |
|---|---|---|
| `theme_pink` | atlas record 58, `(0,192)` 108x160 | `background` |
| `theme_balloon` | atlas record 58, `(0,150)` 108x160 | `background` |
| `theme_stars` | atlas record 58, `(0,135)` 108x160 | `combined` |
| `theme_disc` | `disc_theme` frames 0, 4, ..., 40 | `combined` |
| all others | black | `background` (exact black) |

The tool:

1. finds the background offset that maximises the number of matching pixels
   between the sprite and the background (`--tolerance`, default 6);
2. records that offset as the sprite's rendering location;
3. masks according to the per-atlas mode:
   - `background` — every pixel matching the registered background becomes
     transparent.  This is used for the smooth pink and balloon glows, which
     are a direct copy of the clean background.
   - `combined` — a pixel stays only if it differs from the background
     **and** looks like foreground (luma >= `--luma-threshold` or saturation
     >= `--sat-threshold`); isolated islands smaller than `--min-area` are
     dropped.  This rejects residual starfield/record noise whose exact
     pattern differs between the atlas and the background image.
4. writes everything else with alpha 0.

The three background sprites (`theme_pink/058`, `theme_balloon/058`,
`theme_stars/058`) are exported opaque.  The remaining atlases have a black
background, so exact-black pixels become transparent
(`--black-threshold` can widen this).

`--mask-mode background|combined` overrides the per-atlas choice for every
sprite.  `--no-mask` exports every sprite fully opaque.

The search is skipped when more than `--border-black` (default 0.9) of the
sprite border is black, because such sprites sit on the black background and
black masking is exact.

## Duplicate records

Every theme table reserves fixed 10-slot groups for three decimal digits:
the hundreds digit (`12..21`), the tens digit (`22..31`) and the ones digit
(`32..41`).  The firmware indexes them directly with a decimal digit, but the
displayed values never use every slot, so the asset compiler filled the
unused slots with copies of a neighbouring glyph.

Confirmed in the firmware: `0x080048F4` decodes a value into five decimal
digits, and the draw routine at `0x0800A05A`/`0x0800A06C`/`0x0800A07E`
indexes `0x0800D138 + digit*16`, `0x0800D1D8 + digit*16` and
`0x0800D278 + digit*16`.  The duplicated records are therefore intentional
aliases, not an extraction bug.  The pattern is identical in all six themes:

| Group | Pink example | Aliases |
|---|---|---|
| status bar | `000`, `001` | 1 duplicate |
| hundreds | `012`/`013`, `015..021` | 7 aliases |
| ones | `032..036`, `037..041` | 8 aliases |

The extractor detects identical `(nor, src_x, src_y, w, h)` records, writes
one canonical PNG per group, and records all other indices in `duplicate_of`.
Alias indices do **not** get their own PNG; their manifest rows point at the
canonical file.  This is always the behaviour, so 585 sprite rows map to
500 unique sprite files.

## Building a flash image

`build_image.py` reverses the extraction.  It reads `manifest.csv`, the
`sprites/` RGBA PNGs and the `animations/` RGB PNGs, and writes an 8 MiB
image:

```sh
python3 build_image.py extracted/ new_dump_rebuilt.bin
python3 build_image.py --source extracted/ --output new_dump_rebuilt.bin
```

For each sprite it:

1. loads the RGBA PNG;
2. reads `bg` from the manifest (`black`, `none`, `background`,
   `theme_pink#058`, `disc_theme#020`, ...);
3. loads the background image from `sprites/<theme>/NNN.png` or
   `animations/<name>/NNN.png`;
4. crops the background at the manifest's `screen_x`/`screen_y` rendering
   location;
5. alpha-composites the sprite over that crop;
6. converts the result to RGB565 big-endian and writes it at `nor_offset`
   using the atlas stride.

Animation frames are written directly.  Rows with `duplicate_of` set are
skipped because the canonical row already covers the same atlas rectangle.

| Option | Meaning |
|---|---|
| `--source DIR` | extraction output directory (also positional) |
| `--output FILE` | 8 MiB image to write (also positional) |
| `--base IMAGE` | start from an existing 8 MiB image; preserves the boot splash, the charge hold slot and atlas gaps |
| `--with-atlases` | also write `atlases/*.png`, filling every atlas gap |
| `--fill {ff,00}` | fill byte for a blank image (default `ff` = erased) |
| `--keep-duplicates` | also process alias rows (they cover the same rectangle) |

### Expected output

Verified against `new_dump.bin`:

- **All animations** (`no_pod`, `pod_in_out`, `charge`, `disc_theme`,
  `stars_theme`) rebuild **byte-exactly**.
- **Black-background atlases** (`theme_basic`, `theme_race`, `warnings`,
  `ui_theme`, `ui_menu`) rebuild **byte-exactly**.
- `theme_disc`, `theme_pink`, `theme_balloon` and `theme_stars` are
  re-composited over their clean background sprite/frame.  The transparent
  areas therefore carry the clean theme background rather than the original
  baked background, so 5–18% of those atlas bytes differ by design.
- A blank build leaves the boot splash and the charge hold slot at the fill
  byte because they are not in the extraction manifest.  Use
  `--base new_dump.bin` to keep them, or `--with-atlases` to keep the atlas
  gaps.

Full round-trip check: feeding the older `analysis/` output (opaque RGB
sprites plus atlas PNGs) back through

```sh
python3 build_image.py analysis rebuilt.bin --base new_dump.bin --with-atlases
```

reproduces `new_dump.bin` **byte-for-byte**.  That validates the placement,
stride, RGB565 conversion and duplicate handling.  The newer RGBA extraction
adds background re-compositing, which intentionally changes the transparent
areas of the image-background themes.

## Options

```
--tables FILE          metadata JSON (default: asset_tables.json)
--no-mask              export opaque sprites
--mask-mode MODE       override the per-atlas mode (combined|background)
--tolerance N          RGB565 distance for background matching (6)
--black-threshold N    max channel treated as black (0 = exact black)
--border-black F       skip search if this border fraction is black (0.9)
--min-match F          fallback to black below this match ratio (0.05)
--luma-threshold N     combined mask minimum luma (140)
--sat-threshold N      combined mask minimum saturation (90)
--min-area N           drop foreground islands smaller than N pixels (4)
--json                 also write manifest.json
```

## Verified

The tool was run against both the stock dump and the banana-Stars image:

| Input | Rows | Atlases | Sprite rows | Frames |
|---|---:|---:|---:|---:|
| `new_dump.bin` | 739 | 9 | 585 | 145 |
| `new_dump_banana.bin` | 739 | 9 | 585 | 145 |

The `stars_theme` extraction follows the input: the stock image yields the
starfield frames, the banana image yields the banana frames.

The run also detects **85 duplicate sprite records** across the theme/UI
tables (16 each in Race/Pink/Balloon/Stars, 9 each in Basic/Disc, and 3 in
ui_menu).  Alias rows are not written as separate files: the output contains
**500 unique sprite PNGs** while `manifest.csv` still has 585 sprite rows.
Every alias row points at its canonical file and names it in `duplicate_of`.

## Notes and limits

- The stock metadata covers nine atlases: six colour themes, the warning
  sheet, and the two pre-splash UI atlases (`ui_theme`, `ui_menu`).
- The `theme_stars` sprites were authored with several different starfield
  crops, so registration is best-effort.  The combined mask removes the
  bulk of the field; a few dark fragments may remain on detailed icons.
  Lower `--luma-threshold`/`--sat-threshold` to keep more, raise them to
  remove more.
- Pink and balloon sprites use the literal `background` mask.  Their clean
  full-screen glow/balloon sprite is matched per sprite, so the lower-half
  glow is removed even when the sprite is a large digit or text block.
  Light-pink areas that remain inside a digit are the digit strokes; the
  black or glow pixels around and inside the glyph become transparent.
- On black-background atlases the exact-black mask can remove black details
  that belong to the artwork (for example a black icon outline).  Raise
  `--black-threshold` only if a dark fringe is present.
- `screen_x`/`screen_y` are filled for image-registered sprites and for
  animations.  Black-background sprites have no encoded screen position, so
  those fields are blank; their source location is still in `src_x`,
  `src_y` and `nor_offset`.
