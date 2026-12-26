"""The now-playing card."""
import functools
import io
import math
import os
import re
import textwrap

from fontTools.ttLib import TTCollection, TTFont
from PIL import Image, ImageDraw, ImageFilter, ImageFont

FONTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fonts")
FONT_BOLD = os.path.join(FONTS, "Montserrat-Bold.ttf")
FONT_REGULAR = os.path.join(FONTS, "Montserrat-Regular.ttf")
# Montserrat has no Japanese, Korean, Arabic and so on. For those songs, use the first of
# these (installed by the Dockerfile) that can draw the whole text.
NOTO = "/usr/share/fonts"
FALLBACKS = [f"{NOTO}/opentype/noto/NotoSansCJK-{{w}}.ttc"] + [
    f"{NOTO}/truetype/noto/NotoSans{script}-{{w}}.ttf"
    for script in ("", "Arabic", "Hebrew", "Devanagari", "Bengali", "Tamil", "Telugu", "Gurmukhi", "Gujarati",
                   "Thai", "Georgian", "Armenian")]


@functools.lru_cache(maxsize=None)
def _characters(path):
    font = TTCollection(path, lazy=True).fonts[0] if path.endswith(".ttc") else TTFont(path, lazy=True)
    return frozenset(font.getBestCmap())


def pick_font(path, size, text=""):
    needed = {ord(c) for c in text if not c.isspace()}
    weight = "Bold" if path == FONT_BOLD else "Regular"
    options = [path] + [p for p in (f.format(w=weight) for f in FALLBACKS) if os.path.exists(p)]
    # Most characters covered wins; ties go to the earlier font
    best = path if needed <= _characters(path) else max(options, key=lambda p: len(needed & _characters(p)))
    return ImageFont.truetype(best, size)


def drawable(text, font):
    """Leave out what the font can't draw, like the Latin "by" in an Arabic font, instead of showing boxes."""
    kept = "".join(c for c in text if c.isspace() or ord(c) in _characters(font.path))
    return re.sub(r" {2,}", " ", kept).strip() or text


def draw_text_with_shadow(draw, position, text, font, fill, shadow_color=(0, 0, 0, 180), shadow_offset=2, shadow_blur=6, **kwargs):
    """Draw text with a soft shadow for readability on varying backgrounds."""
    x, y = position
    # Draw shadow layers for a soft glow effect
    for offset in range(shadow_blur, 0, -2):
        shadow_alpha = int(shadow_color[3] * (1 - offset / shadow_blur))
        draw.multiline_text((x + shadow_offset, y + shadow_offset + offset // 2),
                            text, font=font, fill=(*shadow_color[:3], shadow_alpha), **kwargs)
    # Draw main text
    draw.multiline_text(position, text, font=font, fill=fill, **kwargs)


# Title cleanup: Spotify titles carry extras in brackets or after " - ". Each extra is one of:
#   credits    "(feat. X, Y)" / "(with X)"         -> moved to the details line, max 2 names
#   recording  "(Live)" / "- Jamie Jones Remix"     -> moved to the details line (a different recording)
#   release    "[From GTAVI]" / "- 2011 Remaster"   -> dropped (same recording, release noise)
#   anything else                                   -> left in the title untouched
# A bracket at the very start is part of the name ("(I Can't Get No) Satisfaction") and is never touched.
_FEAT = re.compile(r"^(?:feat\.?|ft\.?|featuring|with)\s+(.+)$", re.I)
_ALWAYS_RECORDING = re.compile(r"\blive\b|taylor's version", re.I)
_RELEASE = re.compile(r"\b(?:from|remaster(?:ed)?|radio edit|single version|album version|radio version|"
                      r"original mix|mono|stereo|deluxe|bonus|explicit|clean)\b", re.I)
_RECORDING = re.compile(r"\b(?:acoustic|unplugged|demo|remix|mix|version|sped up|slowed|instrumental|"
                        r"session|recorded)\b", re.I)


def _credit_names(text, artists):
    """Split a credits string into names, using Spotify's artist names so
    "King Gizzard & the Lizard Wizard" stays whole and "sza" becomes "SZA"."""
    found, rest = [], text
    for a in artists:
        m = re.search(re.escape(a), rest, re.I)
        if m:
            found.append((m.start(), a))
            rest = rest[:m.start()] + " " * len(a) + rest[m.end():]
    leftover = [x.strip() for x in re.split(r",|&|\band\b", rest) if x.strip()]
    return [a for _, a in sorted(found)] + leftover


def split_title(name, artists):
    """Returns (title, recording_tags, featured_names). Credits come from the title text,
    not Spotify's artist list, which also holds co-leads and oddities like "Grand Theft Auto VI"."""
    title, extras = name, []
    for m in re.finditer(r"(?<!^)\s*[\(\[]([^\)\]]+)[\)\]]", name):
        extras.append((m.group(0), m.group(1).strip()))
    dash = re.search(r"\s-\s([^\(\)\[\]]+)$", name)
    if dash:
        extras.append((dash.group(0), dash.group(1).strip()))

    tags, feats = [], []
    for raw, inner in extras:
        f = _FEAT.match(inner)
        if f:
            feats += _credit_names(f.group(1), artists[1:])
        elif _ALWAYS_RECORDING.search(inner):
            tags.append(inner)
        elif _RELEASE.search(inner):
            pass
        elif _RECORDING.search(inner):
            tags.append(inner)
        else:
            continue  # unknown: leave it in the title
        title = title.replace(raw, "", 1)
    title = re.sub(r"\s{2,}", " ", title).strip()
    return (title or name), tags, feats


def details_line(tags, feats, names):
    parts = list(tags)
    if feats:
        parts.append("with " + ", ".join(feats[:names]) + (" and more" if len(feats) > names else ""))
    return " · ".join(parts)


def create_now_playing_image(picture, song_name, artist_name, tags=(), feats=(), own=False):
    """Song name, artist and a quiet details line over the album art, or over someone's own photo."""
    img = Image.open(io.BytesIO(picture)).convert("RGBA")
    # Resize to a square suitable for Telegram profile pics
    img = img.resize((800, 800), Image.LANCZOS)
    if own:
        # Keep them recognisable: sharp, with the text and most of the shade below their eyes
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 255))
        shade = Image.new("L", (1, 800))
        shade.putdata([round(60 + 125 / (1 + math.exp((430 - y) / 45))) for y in range(800)])
        overlay.putalpha(shade.resize(img.size))
    else:
        # Apply blur — enough to soften but keep colors recognizable
        img = img.filter(ImageFilter.GaussianBlur(radius=8))
        # Dark overlay for consistent text readability
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 115))
    img = Image.alpha_composite(img, overlay).convert("RGBA")

    draw = ImageDraw.Draw(img)

    font_label = pick_font(FONT_BOLD, 28)
    font_song = pick_font(FONT_BOLD, 64, song_name)
    font_artist = pick_font(FONT_REGULAR, 44, artist_name)
    font_details = pick_font(FONT_REGULAR, 30, " ".join([*tags, *feats]))

    def width(text, font):
        box = draw.multiline_textbbox((0, 0), text, font=font)
        return box[2] - box[0]

    # Details line: up to two featured names; drop to one if it won't fit on a single line
    details = drawable(details_line(tags, feats, 2), font_details)
    if feats and width(details, font_details) > 720:
        details = drawable(details_line(tags, feats, 1), font_details)
    if width(details, font_details) > 720:
        details = textwrap.fill(details, width=40)

    # (text, font, colour, gap below) top to bottom
    rows = [("CURRENTLY LISTENING TO", font_label, (200, 200, 200, 220), 16),
            (textwrap.fill(drawable(song_name, font_song), width=18), font_song, (255, 255, 255, 255), 24),
            (drawable(f"by {artist_name}", font_artist), font_artist, (255, 255, 255, 217), 18)]
    if details:
        rows.append((details, font_details, (255, 255, 255, 150), 0))

    boxes = [draw.multiline_textbbox((0, 0), text, font=font) for text, font, _, _ in rows]
    heights = [b[3] - b[1] for b in boxes]
    total_h = sum(heights) + sum(gap for *_, gap in rows[:-1])

    # Center the text block vertically (slightly below center for circular crop)
    y = (800 - total_h) // 2 + 40
    if own:
        y = min(520, 710 - total_h)  # lower, but still inside the circle
    for (text, font, fill, gap), box, h in zip(rows, boxes, heights):
        draw_text_with_shadow(draw, ((800 - (box[2] - box[0])) / 2, y), text,
                              font=font, fill=fill, align="center")
        y += h + gap

    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=95)
    return out.getvalue()


def render(track, picture, own=False):
    """The now-playing card for a Spotify track, as JPEG bytes. The picture is its album art or their own photo."""
    title, tags, feats = split_title(track.title, track.artists)
    return create_now_playing_image(picture, title, track.artists[0] if track.artists else "Unknown Artist",
                                    tags, feats, own)


def fingerprint(image):
    """A tiny copy of a picture, enough to recognise it after Telegram has resized and recompressed it."""
    return Image.open(io.BytesIO(image)).convert("RGB").resize((32, 32), Image.BOX).tobytes()


SAME = 6  # pictures closer than this count as the same one


def _difference(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def same_picture(image, print_):
    other = fingerprint(image)
    return len(other) == len(print_) and _difference(other, print_) < SAME


def render_over(track, photo):
    """The card over someone's own photo, or None if the two look too alike, as with a very dark photo.
    The wide margin means a slightly different copy of their photo can't pass for the card either."""
    image = render(track, photo, own=True)
    return image if _difference(fingerprint(photo), fingerprint(image)) >= 3 * SAME else None
