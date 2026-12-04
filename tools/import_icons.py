#!/usr/bin/env python3
"""Turn a folder of WoW icon files into the PNGs the armory serves itself.

The portal shows item icons from Wowhead's CDN unless a local copy exists in
portal/static/icons/<name>.png. This makes those copies from a folder of
Interface\\Icons files extracted from a 3.3.5a client (BLP, or already PNG/JPG
if your extractor converted them):

    python3 tools/import_icons.py /path/to/Interface/Icons

Needs Pillow for BLP decoding (it is installed on this host). File names are
lower-cased, which is how ItemDisplayInfo refers to them. Re-running only
converts files that are missing.
"""

import sys
from pathlib import Path

try:
    from PIL import Image
except ImportError:
    sys.exit("Pillow is required: it decodes the BLP files")

OUT = Path(__file__).resolve().parent.parent / "portal" / "static" / "icons"
SIZE = 56


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    src = Path(sys.argv[1])
    if not src.is_dir():
        sys.exit(f"{src} is not a directory")
    OUT.mkdir(parents=True, exist_ok=True)
    done = skipped = failed = 0
    for path in sorted(src.iterdir()):
        if path.suffix.lower() not in (".blp", ".png", ".jpg", ".jpeg", ".tga"):
            continue
        target = OUT / (path.stem.lower() + ".png")
        if target.exists():
            skipped += 1
            continue
        try:
            with Image.open(path) as im:
                im = im.convert("RGBA")
                if im.size != (SIZE, SIZE):
                    im = im.resize((SIZE, SIZE), Image.LANCZOS)
                im.save(target, optimize=True)
            done += 1
        except Exception as exc:  # noqa: BLE001 - report and carry on
            failed += 1
            print(f"skip {path.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
    print(f"converted {done}, already present {skipped}, failed {failed} -> {OUT}")


if __name__ == "__main__":
    main()
