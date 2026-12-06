"""Generate the first-party starter thumbnails.

The first-party starters (``backend/wireup/projects/first_party_examples.py``)
have no upstream example preview to reuse, so the catalog points their card at
``/starter-thumbnails/<id>.webp`` under ``frontend/public``. This script draws
those thumbnails: a board glyph, the starter title and the honest caption
"WireUp starter" on a dark background. They are generated placeholder art, not
screenshots — regenerate with::

    python3 scripts/build-starter-thumbnails.py

Any file the artist later replaces by hand keeps winning the moment it exists
at the same path (this script refuses to overwrite files it did not generate
unless --force is passed).
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / 'frontend/public/starter-thumbnails'

WIDTH, HEIGHT = 320, 240
GENERATED_BY = 'scripts/build-starter-thumbnails.py'

STARTERS = [
    {'id': 'uno-dino-oled', 'title': 'Uno Dino OLED', 'glyph': 'oled', 'accent': (94, 234, 212)},
    {'id': 'uno-servo-clock', 'title': 'Uno Servo Clock', 'glyph': 'servo', 'accent': (250, 204, 21)},
]


def _board_glyph(draw: ImageDraw.ImageDraw, glyph: str, accent: tuple[int, int, int]) -> None:
    """A small board drawing so the card reads as hardware, not a text tile."""
    box = (36, 78, 128, 170)
    draw.rounded_rectangle(box, radius=10, outline=(148, 163, 184), width=3)
    draw.ellipse((58, 108, 106, 156), outline=accent, width=3)
    for index, x in enumerate((52, 70, 88, 106)):
        draw.line((x, 78, x, 64), fill=(148, 163, 184), width=2)
        draw.ellipse((x - 3, 58, x + 3, 70), fill=accent if index % 2 else (148, 163, 184))
    if glyph == 'oled':
        draw.rectangle((70, 118, 94, 146), outline=accent, width=2)
    else:
        draw.line((106, 132, 148, 108), fill=accent, width=4)
        draw.ellipse((142, 98, 156, 112), outline=accent, width=3)


def build(force: bool = False) -> list[Path]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    written = []
    for starter in STARTERS:
        target = OUT_DIR / f"{starter['id']}.webp"
        if target.is_file() and not force:
            continue
        image = Image.new('RGB', (WIDTH, HEIGHT), (15, 23, 42))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((4, 4, WIDTH - 5, HEIGHT - 5), radius=12,
                               outline=starter['accent'], width=2)
        _board_glyph(draw, starter['glyph'], starter['accent'])
        draw.text((150, 96), starter['title'], fill=(226, 232, 240))
        draw.text((150, 120), 'WireUp starter', fill=(148, 163, 184))
        draw.text((150, 144), GENERATED_BY, fill=(100, 116, 139))
        image.save(target, 'WEBP', quality=90)
        written.append(target)
    return written


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--force', action='store_true',
                        help='regenerate even if the thumbnail already exists')
    args = parser.parse_args()
    for path in build(force=args.force):
        print(f'wrote {path.relative_to(ROOT)}')
