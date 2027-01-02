"""The now-playing card, and telling it apart from people's own photos."""
import functools
import io
import os
import re
import struct

import av
from fontTools.ttLib import TTCollection, TTFont
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = os.path.join(ROOT, "fonts")
LOGO = os.path.join(ROOT, "assets", "Spotify_Full_Logo_RGB_White.png")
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


SIZE, Q = 800, 2  # cards are drawn at double size, then shrunk
GLASS = (14, 14, 18)
WHITE, SOFT = (255, 255, 255), (228, 228, 232)


def _shorten(text, font, width):
    if font.getlength(text) <= width:
        return text
    while text and font.getlength(text + "…") > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _lines(text, font, width):
    """The text on one line, or two if it needs them."""
    words, first = text.split(), ""
    while words and font.getlength(f"{first} {words[0]}".strip()) <= width:
        first = f"{first} {words.pop(0)}".strip()
    if not first:  # one very long word, or a script without spaces
        cut = next((n for n in range(len(text), 0, -1) if font.getlength(text[:n]) <= width), 1)
        first, words = text[:cut], [text[cut:]] if text[cut:] else []
    return [first] + ([_shorten(" ".join(words), font, width)] if words else [])


def _paste_rounded(img, picture, box, radius):
    x, y, x2, y2 = box
    mask = Image.new("L", (x2 - x, y2 - y))
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, x2 - x - 1, y2 - y - 1), radius, fill=255)
    img.paste(picture.resize(mask.size, Image.LANCZOS), (x, y), mask)


@functools.lru_cache(maxsize=None)
def _logo(width):
    """Spotify's logo, unchanged apart from its size. Its rules: at least 70 wide, and clear space around it."""
    logo = Image.open(LOGO).convert("RGBA")
    logo = logo.crop(logo.getchannel("A").getbbox())
    return logo.resize((width, round(logo.height * width / logo.width)), Image.LANCZOS)


def _colour(art):
    """A dark colour from the cover, for white text to sit on."""
    colour = art.resize((1, 1), Image.BOX).getpixel((0, 0))
    return tuple(round(c * 62 / max(*colour, 62)) for c in colour)


def _open(picture):
    return Image.open(io.BytesIO(picture)).convert("RGB")


def render(track, art, photo=None):
    """The card for a Spotify track, over someone's own photo or else a plain colour. Also where its text is, without
    the logo, which is the same on every card. The cover and titles stay as Spotify gives them, as its rules ask."""
    art, artists = _open(art), ", ".join(track.artists) or "Unknown Artist"
    if photo:
        img, text = _glass(_open(photo), art, track.title, artists)
    else:
        img, text = _cover(art, track.title, artists)
    out = io.BytesIO()
    img.resize((SIZE, SIZE), Image.LANCZOS).save(out, "JPEG", quality=95)
    return out.getvalue(), tuple(v // Q for v in text)


def _glass(photo, art, title, artists):
    """Their photo, with a frosted panel near the bottom."""
    img = photo.resize((SIZE * Q, SIZE * Q), Image.LANCZOS)
    bold, regular = pick_font(FONT_BOLD, 33 * Q, title), pick_font(FONT_REGULAR, 26 * Q, artists)
    width = 432 * Q
    lines = _lines(drawable(title, bold), bold, width)
    left, right, bottom = 110 * Q, 690 * Q, 682 * Q
    top = bottom - (120 + 40 * (len(lines) - 1)) * Q
    panel = img.filter(ImageFilter.GaussianBlur(28 * Q)).crop((left, top, right, bottom))
    panel = Image.blend(panel, Image.new("RGB", panel.size, GLASS), .62)
    _paste_rounded(img, panel, (left, top, right, bottom), 30 * Q)
    ImageDraw.Draw(img, "RGBA").rounded_rectangle((left, top, right, bottom), 30 * Q, outline=(255, 255, 255, 60), width=Q)
    middle, x = (top + bottom) // 2, left + 124 * Q
    _paste_rounded(img, art, (left + 14 * Q, middle - 46 * Q, left + 106 * Q, middle + 46 * Q), 8 * Q)
    draw, y = ImageDraw.Draw(img), top + 42 * Q
    for line in lines:
        draw.text((x, y), line, font=bold, fill=WHITE, anchor="lm")
        y += 40 * Q
    logo = _logo(100 * Q)
    draw.text((x, y - 2 * Q), _shorten(drawable(artists, regular), regular, width - logo.width - 18 * Q), font=regular,
              fill=SOFT, anchor="lm")
    img.paste(logo, (x + width - logo.width, y - 2 * Q - logo.height // 2), logo)
    return img, (x, top + 12 * Q, x + width - logo.width - 6 * Q, bottom - 12 * Q)


def _cover(art, title, artists):
    """The whole cover on a colour taken from it."""
    img = Image.new("RGB", (SIZE * Q, SIZE * Q), _colour(art))
    bold, regular = pick_font(FONT_BOLD, 44 * Q, title), pick_font(FONT_REGULAR, 32 * Q, artists)
    lines = _lines(drawable(title, bold), bold, 540 * Q)
    _paste_rounded(img, art, (200 * Q, 90 * Q, 600 * Q, 490 * Q), 8 * Q)
    draw, y = ImageDraw.Draw(img), 540 * Q
    for line in lines:
        draw.text((SIZE * Q // 2, y), line, font=bold, fill=WHITE, anchor="mm")
        y += 52 * Q
    draw.text((SIZE * Q // 2, y), _shorten(drawable(artists, regular), regular, 460 * Q), font=regular, fill=SOFT, anchor="mm")
    logo = _logo(120 * Q)
    img.paste(logo, ((SIZE * Q - logo.width) // 2, y + 36 * Q), logo)
    return img, (120 * Q, 505 * Q, 680 * Q, y + 25 * Q)


def rain(image, text, clip):
    """A My photo card as a short looping video, with rain running down it. The clip is rain on black. It stays off the
    panel, so the song is easy to read and the card is recognised by its text like any other."""
    still, size = _open(image), (SIZE, SIZE)
    box = (110, text[1] - 12, 690, text[3] + 12)  # the panel, as _glass draws it
    panel, mask = still.crop(box), Image.new("L", (box[2] - box[0], box[3] - box[1]))
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, mask.width - 1, mask.height - 1), 30, fill=255)
    out = io.BytesIO()
    with av.open(clip) as drops, av.open(out, "w", format="mp4") as video:
        source = drops.streams.video[0]
        stream = video.add_stream("libx264", rate=source.average_rate, options={"crf": "20", "preset": "veryfast"})
        stream.width, stream.height, stream.pix_fmt = *size, "yuv420p"
        for drop in drops.decode(source):
            frame = ImageChops.screen(still, drop.to_image().resize(size))
            frame.paste(panel, box, mask)
            video.mux(stream.encode(av.VideoFrame.from_image(frame)))
        video.mux(stream.encode())
    return out.getvalue()


# Telling our card from someone's own photo, after Telegram has resized and recompressed it. The whole picture has
# to match roughly, and the text area closely: white where our letters are AND dark right where they aren't. A photo
# of theirs can match one of those by chance, however dark or bright it is, but not both.

CLOSE = 40  # how far off, out of 255, the letters or the space around them may be. Real cards stay under 20.


def fingerprint(image, text):
    """What's needed to recognise a card later."""
    img, out = _open(image), io.BytesIO()
    img.crop(text).convert("L").save(out, "PNG")
    return struct.pack("4H", *text) + img.resize((32, 32), Image.BOX).tobytes() + out.getvalue()


def _off(seen, card, wanted):
    differences = [abs(a - b) for a, b in zip(seen, card) if wanted(b)]
    return sum(differences) / len(differences) if len(differences) >= 50 else 255


def difference(image, print_):
    """How far a picture is from a card: overall, and in its text area."""
    text, rough, area = struct.unpack("4H", print_[:8]), print_[8:3080], Image.open(io.BytesIO(print_[3080:]))
    img = _open(image)
    overall = sum(abs(a - b) for a, b in zip(img.resize((32, 32), Image.BOX).tobytes(), rough)) / len(rough)
    seen, card = img.resize((SIZE, SIZE), Image.LANCZOS).crop(text).convert("L").tobytes(), area.tobytes()
    return overall, max(_off(seen, card, lambda v: v >= 200), _off(seen, card, lambda v: v <= 130))


def is_card(image, print_):
    if len(print_) <= 3080:  # from before cards had a text area
        return False
    overall, text = difference(image, print_)
    return overall < 6 and text < CLOSE
