#!/usr/bin/env python3
"""Optimize photos in place, drop duplicates, build thumbnails, write photos.json.

Drop originals (JPEG / PNG / HEIC / WebP / TIFF / AVIF) into photos/ — or the
repo root, they get moved in. Every run:

  * auto-rotates, downsizes to MAX_EDGE and re-encodes as progressive JPEG,
    keeping all of the EXIF data (camera, exposure, date, location, maker's notes,
    serial numbers), the original's XMP, and a note of what re-encoding would
    lose: the original's size and its Content Credentials
  * keeps what an HDR photo and a live photo carry besides the picture: the gain
    map goes back behind the new picture, the video is saved into live/
  * removes duplicates: a photo that looks the same as one already in the
    gallery (re-upload, other name, other format, recompressed) is deleted,
    unless it has more of the photo than the gallery's copy: then it takes
    that one's place
  * writes a WebP thumbnail per photo into thumbs/
  * rewrites photos.json, which the page reads

Processed files carry a JPEG comment marker and are skipped next time, so the
script is safe to run on every push.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import math
import os
import re
import sys
import warnings
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageCms, ImageOps

import container
import credentials

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # HEIC support is optional locally
    pass

ROOT = Path(__file__).resolve().parent.parent
PHOTOS = ROOT / "photos"
THUMBS = ROOT / "thumbs"
LIVE = ROOT / "live"  # the videos of live photos, named after their photo
MANIFEST = ROOT / "photos.json"

MAX_EDGE = 2400
QUALITY = 82
GAIN_QUALITY = 90  # a gain map is small, and its flaws show as halos
THUMB_EDGE = 960
THUMB_QUALITY = 74
DUP_BITS = 12  # max differing bits (of 256) for two photos to count as the same
MARKER = b"kiseki-gallery"
EXIF_ROOM = 65_000  # bytes of EXIF one JPEG segment holds
# A photo downsized before the upload (the phone app does that) says in a JPEG comment what its
# original was: this, then JSON with w, h, bytes and format.
SENT = b"kiseki-origin "
SCHEMA = 3  # bump when manifest entries gain fields, to rebuild them

EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".tif", ".tiff", ".avif"}

TAG_WIDTH = 0x0100
TAG_HEIGHT = 0x0101
TAG_MAKE = 0x010F
TAG_MODEL = 0x0110
TAG_ORIENTATION = 0x0112
TAG_SOFTWARE = 0x0131
TAG_DATETIME = 0x0132
TAG_XMP = 0x02BC
EXIF_IFD = 0x8769
GPS_IFD = 0x8825
TAG_EXPOSURE = 0x829A
TAG_FNUMBER = 0x829D
TAG_PROGRAM = 0x8822
TAG_ISO = 0x8827
TAG_DATETIME_ORIGINAL = 0x9003
TAG_OFFSET = 0x9010
TAG_OFFSET_ORIGINAL = 0x9011
TAG_BIAS = 0x9204
TAG_METERING = 0x9207
TAG_FLASH = 0x9209
TAG_FOCAL = 0x920A
TAG_MAKERNOTE = 0x927C
TAG_PIXEL_X = 0xA002
TAG_PIXEL_Y = 0xA003
TAG_WHITE_BALANCE = 0xA403
TAG_DIGITAL_ZOOM = 0xA404
TAG_FOCAL_35 = 0xA405
TAG_BODY_SERIAL = 0xA431
TAG_LENS = 0xA434
TAG_LENS_SERIAL = 0xA435
# Xiaomi's camera app writes what it did into tags of its own.
TAG_MI_HDR = 0x8889
TAG_MI_STYLE = 0x889E
TAG_MI_SHOT = 0x9999

# How to turn pixels upright, by the EXIF orientation they were stored with.
TURNS = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}
PROGRAMS = {1: "manual", 2: "program", 3: "aperture", 4: "shutter", 5: "creative", 6: "action", 7: "portrait", 8: "landscape"}
# X of the red primary, as ICC profiles store it, of the colour spaces photos come in.
PRIMARIES = {"sRGB": 0.436, "Display P3": 0.515, "Adobe RGB": 0.610, "Rec. 2020": 0.673, "ProPhoto RGB": 0.797}
METERING = {1: "average", 2: "center", 3: "spot", 4: "multi-spot", 5: "pattern", 6: "partial"}

# The note optimize() leaves in a photo: what its original was, for describe() to read back.
NOTE_NS = "https://ki-seki.github.io/gallery/ns/1.0/"
AI_SOURCE = "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia"

Image.MAX_IMAGE_PIXELS = None  # our own photos, not untrusted uploads


def is_image(p: Path) -> bool:
    return p.is_file() and not p.name.startswith(".") and p.suffix.lower() in EXTS


def is_done(p: Path) -> bool:
    if p.suffix != ".jpg":
        return False
    try:
        with Image.open(p) as im:
            return im.info.get("comment") == MARKER
    except Exception:
        return False


def slug(stem: str) -> str:
    """A file name that can stand in a link as it is: all that is not plain ASCII, and what a URL treats specially, becomes a hyphen."""
    return re.sub(r"(?:[^!-~]|[#?%&+/\\])+", "-", stem).strip("-.") or "photo"


# --- EXIF -------------------------------------------------------------------


def text(v) -> str:
    if isinstance(v, bytes):
        v = v.decode(errors="ignore")
    return "" if v is None else str(v).replace("\x00", "").strip()


def number(v, digits: int = 2) -> float | None:
    try:
        f = float(v[0] if isinstance(v, tuple) else v)
    except (TypeError, ValueError, ZeroDivisionError, IndexError):
        return None
    if not math.isfinite(f) or f <= 0:
        return None
    return round(f, digits) if digits else round(f)


def degrees(dms, ref) -> float | None:
    try:
        d, m, s = (float(x) for x in dms)
    except Exception:
        return None
    v = d + m / 60 + s / 3600
    return -v if text(ref).upper() in ("S", "W") else v


def taken_at(exif: Image.Exif) -> str | None:
    raw = text(exif.get_ifd(EXIF_IFD).get(TAG_DATETIME_ORIGINAL) or exif.get(TAG_DATETIME))
    m = re.match(r"(\d{4})[:-](\d{2})[:-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})", raw)
    if not m or m.group(1) == "0000":
        return None
    y, mo, d, h, mi, s = m.groups()
    return f"{y}-{mo}-{d}T{h}:{mi}:{s}"


def zone(exif: Image.Exif) -> str | None:
    """The time zone the camera's clock was in: +08:00."""
    sub = exif.get_ifd(EXIF_IFD)
    raw = text(sub.get(TAG_OFFSET_ORIGINAL) or sub.get(TAG_OFFSET))
    return raw if re.fullmatch(r"[+-]\d\d:\d\d", raw) else None


def vendor(exif: Image.Exif, tag: int) -> dict:
    """A tag the camera app filled with JSON; Xiaomi writes some into either directory."""
    try:
        data = json.loads(text(exif.get_ifd(EXIF_IFD).get(tag) or exif.get(tag)))
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def summarize(exif: Image.Exif) -> dict:
    """The bits of EXIF the page shows in its info panel."""
    sub = exif.get_ifd(EXIF_IFD)
    gps = exif.get_ifd(GPS_IFD)
    shot, style = vendor(exif, TAG_MI_SHOT), vendor(exif, TAG_MI_STYLE)
    make, model = text(exif.get(TAG_MAKE)), text(exif.get(TAG_MODEL))
    out = {
        "camera": (model if model.lower().startswith(make.lower()) else f"{make} {model}".strip()) or None,
        "lens": text(sub.get(TAG_LENS)) or None,
        "focal": number(sub.get(TAG_FOCAL), 1),
        "focal35": number(sub.get(TAG_FOCAL_35), 0),
        "fnumber": number(sub.get(TAG_FNUMBER)),
        "exposure": number(sub.get(TAG_EXPOSURE), 6),
        "iso": number(sub.get(TAG_ISO), 0),
    }
    try:
        bias = round(float(sub.get(TAG_BIAS)), 2)
        if bias and math.isfinite(bias):
            out["bias"] = bias
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    lat, lon = degrees(gps.get(2), gps.get(1)), degrees(gps.get(4), gps.get(3))
    if lat is not None and lon is not None and (lat or lon):
        out["gps"] = [round(lat, 6), round(lon, 6)]
        alt = number(gps.get(6), 0)  # phones write 0 when they do not know
        if alt:
            out["alt"] = -alt if gps.get(5) in (1, b"\x01") else alt
    out["program"] = PROGRAMS.get(sub.get(TAG_PROGRAM))
    out["metering"] = METERING.get(sub.get(TAG_METERING))
    if isinstance(sub.get(TAG_FLASH), int):
        out["flash"] = bool(sub[TAG_FLASH] & 1)
    if TAG_WHITE_BALANCE in sub:
        out["wb"] = "manual" if sub[TAG_WHITE_BALANCE] == 1 else "auto"
    zoom = number(shot.get("zoomMultiple"), 1) or number(sub.get(TAG_DIGITAL_ZOOM), 1)
    if zoom and zoom != 1:
        out["zoom"] = zoom
    if text(sub.get(TAG_MI_HDR)).upper() == "HDR":
        out["hdr"] = True
    if style.get("livephotoInfo"):
        out["live"] = True
    if shot.get("sensorType") == "front":
        out["front"] = True
    out["style"] = text(style.get("filterName")) or None
    out["software"] = text(exif.get(TAG_SOFTWARE)) or None
    out["serial"] = text(sub.get(TAG_BODY_SERIAL)) or None
    out["lens_serial"] = text(sub.get(TAG_LENS_SERIAL)) or None
    return {k: v for k, v in out.items() if v is not None}


def profile(icc: bytes | None) -> str | None:
    """The colour space the pixels are in, when it is one with a name people know."""
    if not icc:
        return None
    try:
        made = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        name = ImageCms.getProfileDescription(made).strip()
        red = made.profile.red_colorant[0][0]
    except Exception:
        return None
    if "P3" in name:
        return "Display P3"
    for known in ("sRGB", "Adobe RGB", "ProPhoto RGB", "Rec. 2020"):
        if known.lower() in name.lower():
            return known
    # Profiles written by software are named after nothing; how red their red is tells them apart.
    return next((known for known, x in PRIMARIES.items() if abs(red - x) < 0.01), None)


def slim_exif(exif: Image.Exif) -> Image.Exif:
    out = Image.Exif()
    for tag in (TAG_MAKE, TAG_MODEL, TAG_DATETIME):
        if tag in exif:
            out[tag] = exif[tag]
    original = exif.get_ifd(EXIF_IFD).get(TAG_DATETIME_ORIGINAL)
    if original:
        out.get_ifd(EXIF_IFD)[TAG_DATETIME_ORIGINAL] = original
    return out


def exif_bytes(exif: Image.Exif, size: tuple[int, int], xmp: bytes) -> bytes:
    """The camera's record, whole, for a picture that is now upright and this size."""
    exif.pop(TAG_ORIENTATION, None)  # pixels are upright now
    if xmp and TAG_XMP not in exif:
        # The original's own XMP, kept as a record. The photo gets a new one: this one lists parts
        # of the file that are gone, which a program reading it as the photo's own would look for.
        exif[TAG_XMP] = xmp
    sub = exif.get_ifd(EXIF_IFD)
    if sub:
        sub[TAG_PIXEL_X], sub[TAG_PIXEL_Y] = size
    if TAG_WIDTH in exif and TAG_HEIGHT in exif:
        exif[TAG_WIDTH], exif[TAG_HEIGHT] = size
    # Nothing is left out while it fits the one JPEG segment EXIF gets; the bulkiest parts go first.
    for holder, tag in ((None, None), (sub, TAG_MAKERNOTE), (exif, TAG_XMP)):
        if holder is not None:
            holder.pop(tag, None)
        try:
            data = exif.tobytes()
            if len(data) < EXIF_ROOM:
                return data
        except Exception:
            pass
    return slim_exif(exif).tobytes()


# --- the note about the original ----------------------------------------------


def xmp_bytes(im: Image.Image, exif: Image.Exif) -> bytes:
    """The XMP packet in the file, wherever its format keeps it."""
    raw = im.info.get("xmp") or im.info.get("XML:com.adobe.xmp") or exif.get(TAG_XMP) or b""
    return raw if isinstance(raw, bytes) else str(raw).encode()


def xmp_of(im: Image.Image, exif: Image.Exif) -> str:
    return xmp_bytes(im, exif).decode("utf-8", "replace")


def told(im: Image.Image) -> dict:
    """What a photo downsized before the upload says its original was."""
    raw = im.info.get("comment") or b""
    raw = raw if isinstance(raw, bytes) else str(raw).encode()
    if not raw.startswith(SENT):
        return {}
    try:
        data = json.loads(raw[len(SENT) :])
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {k: data[k] for k in ("w", "h", "bytes") if type(data.get(k)) is int and data[k] > 0}
    if isinstance(data.get("format"), str) and re.fullmatch(r"[A-Z0-9]{1,8}", data["format"]):
        out["format"] = data["format"]
    return out


def origin(im: Image.Image, exif: Image.Exif, size: int, made: dict | None) -> dict:
    """What re-encoding is about to lose: how large the original was, what it was, what it carried."""
    note: dict = {"w": im.width, "h": im.height}
    # Its weight and format are worth keeping only when this step is what changes them. A JPEG that
    # already fits may be a copy something else downsized, and then they say nothing of the original.
    if im.format not in ("JPEG", "MPO") or max(im.size) > MAX_EDGE:
        note |= {"bytes": size, "format": {"MPO": "JPEG", "HEIF": "HEIC"}.get(im.format, im.format)}
    # A photo downsized before the upload still says how large the camera's picture was, and what
    # downsized it may have left word of the file itself.
    sub = exif.get_ifd(EXIF_IFD)
    sent = told(im)
    for w, h in ((exif.get(TAG_WIDTH), exif.get(TAG_HEIGHT)), (sub.get(TAG_PIXEL_X), sub.get(TAG_PIXEL_Y)), (sent.get("w"), sent.get("h"))):
        if isinstance(w, int) and isinstance(h, int) and w * h > note["w"] * note["h"]:
            note = {"w": w, "h": h}
    note |= {k: sent[k] for k in ("bytes", "format") if k in sent}
    xmp = xmp_of(im, exif)
    if "hdrgm:Version" in xmp:  # carried a gain map: an HDR photo
        note["hdr"] = True
    if re.search(r'(MotionPhoto|MicroVideo)="1"', xmp):  # carried a short video
        note["live"] = True
    if made:
        note["made"] = made
    return note


def packet(note: dict, gain: int = 0) -> bytes:
    """The note as XMP, with what other programs know to look for in its usual place.

    `gain` is the size of the gain map that will follow the picture: a program showing the photo
    learns from here that it is an HDR one, and where the gain map is.
    """
    made = note.get("made") or {}
    attrs = {"kg:origin": json.dumps(note, ensure_ascii=False, separators=(",", ":"))}
    if made.get("tools"):
        attrs["xmp:CreatorTool"] = made["tools"][0]
    if made.get("ai"):
        attrs["Iptc4xmpExt:DigitalSourceType"] = AI_SOURCE
    inner = ""
    if made.get("author"):
        inner += f"<dc:creator><rdf:Seq><rdf:li>{html.escape(made['author'])}</rdf:li></rdf:Seq></dc:creator>"
    if made.get("copyright"):
        inner += f'<dc:rights><rdf:Alt><rdf:li xml:lang="x-default">{html.escape(made["copyright"])}</rdf:li></rdf:Alt></dc:rights>'
    spaces = ""
    if gain:
        spaces = (
            ' xmlns:hdrgm="http://ns.adobe.com/hdr-gain-map/1.0/" xmlns:Container="http://ns.google.com/photos/1.0/container/"'
            ' xmlns:Item="http://ns.google.com/photos/1.0/container/item/"'
        )
        attrs["hdrgm:Version"] = "1.0"
        inner += (
            "<Container:Directory><rdf:Seq>"
            '<rdf:li rdf:parseType="Resource"><Container:Item Item:Semantic="Primary" Item:Mime="image/jpeg"/></rdf:li>'
            '<rdf:li rdf:parseType="Resource">'
            f'<Container:Item Item:Semantic="GainMap" Item:Mime="image/jpeg" Item:Length="{gain}"/></rdf:li>'
            "</rdf:Seq></Container:Directory>"
        )
    body = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:xmp="http://ns.adobe.com/xap/1.0/"'
        f' xmlns:Iptc4xmpExt="http://iptc.org/std/Iptc4xmpExt/2008-02-29/" xmlns:kg="{NOTE_NS}"{spaces}'
        + "".join(f' {k}="{html.escape(v)}"' for k, v in attrs.items())
        + f">{inner}</rdf:Description></rdf:RDF></x:xmpmeta>"
    )
    return ('<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>' + body + '<?xpacket end="r"?>').encode()


def note_of(xmp: str) -> dict:
    m = re.search(r'kg:origin="([^"]*)"', xmp)
    try:
        note = json.loads(html.unescape(m.group(1))) if m else {}
        return note if isinstance(note, dict) else {}
    except ValueError:
        return {}


def original(note: dict, exif: Image.Exif, w: int, h: int) -> dict | None:
    """What the photo was before it was optimized, as far as it differs from what is served."""
    out = {}
    # Photos optimized before the note existed still carry the camera's own record of its picture size.
    ow, oh = note.get("w") or exif.get(TAG_WIDTH), note.get("h") or exif.get(TAG_HEIGHT)
    if isinstance(ow, int) and isinstance(oh, int) and ow * oh > w * h:
        # recorded as the sensor read it; shown the way the photo is turned
        out["w"], out["h"] = (oh, ow) if (ow > oh) != (w > h) else (ow, oh)
    for key in ("bytes", "format"):
        if note.get(key):
            out[key] = note[key]
    return out or None


# --- images -----------------------------------------------------------------


def to_rgb(im: Image.Image) -> tuple[Image.Image, bool]:
    """Flatten transparency onto white. Returns (image, icc_still_valid)."""
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.getchannel("A"))
        return bg, True
    if im.mode == "CMYK":
        return im.convert("RGB"), False
    if im.mode != "RGB":
        return im.convert("RGB"), im.mode in ("L", "P")
    return im, True


def fitted(gain: bytes, turn: Image.Transpose | None, size: tuple[int, int]) -> bytes:
    """The gain map for a picture turned upright and scaled to `size`: turned the same way, half as large."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # some carry a picture index of their own that lists nothing
        original = Image.open(io.BytesIO(gain))
    with original:
        original.load()
        g = original if turn is None else original.transpose(turn)
        half = max(1, round(size[0] / 2)), max(1, round(size[1] / 2))
        if g.width > half[0] or g.height > half[1]:  # cameras write it at half the picture's size too
            g = g.resize(half, Image.LANCZOS)
        if g is original:
            return gain  # as the camera wrote it
        if g.mode not in ("L", "RGB"):
            g = g.convert("RGB")
        out = io.BytesIO()
        g.save(out, "JPEG", quality=GAIN_QUALITY, optimize=True)
    return container.described(out.getvalue(), gain)


def optimize(job: tuple[str, str]) -> tuple[str, int, int, int]:
    src, dst = Path(job[0]), Path(job[1])
    data = src.read_bytes()
    before = len(data)
    made = credentials.read(src)
    gain, clip = container.split(data)
    with Image.open(src) as im:
        exif = im.getexif()
        icc = im.info.get("icc_profile")
        pixels = im.width * im.height
        note = origin(im, exif, before, made)
        xmp = xmp_bytes(im, exif)
        turn = TURNS.get(exif.get(TAG_ORIENTATION))
        if im.format == "JPEG":
            im.draft("RGB", (MAX_EDGE, MAX_EDGE))  # fast DCT downscale for huge JPEGs
        im = ImageOps.exif_transpose(im)
        im, icc_ok = to_rgb(im)
        im.thumbnail((MAX_EDGE, MAX_EDGE), Image.LANCZOS)
        if gain:
            gain = fitted(gain, turn, im.size)
            note["hdr"] = True
        if clip:
            note["live"] = True
        out = io.BytesIO()
        im.save(
            out,
            "JPEG",
            quality=QUALITY,
            optimize=True,
            progressive=True,
            subsampling="4:2:0",
            icc_profile=icc if icc_ok else None,
            exif=exif_bytes(exif, im.size, xmp),
            xmp=packet(note, len(gain or b"")),
            comment=MARKER,
        )
    tmp = dst.with_name(f".{dst.name}.tmp")
    tmp.write_bytes(container.join(out.getvalue(), gain) if gain else out.getvalue())
    if clip:
        LIVE.mkdir(exist_ok=True)
        (LIVE / f"{dst.stem}.mp4").write_bytes(clip)
    src.unlink()
    tmp.replace(dst)
    return dst.name, before, dst.stat().st_size, pixels


def dhash(im: Image.Image) -> str:
    """256-bit difference hash: survives resizing, recompression and format changes."""
    g = im.convert("L").resize((17, 16), Image.BOX)
    px = g.load()
    bits = 0
    for y in range(16):
        for x in range(16):
            bits = (bits << 1) | (px[x + 1, y] > px[x, y])
    return f"{bits:064x}"


def same_photo(a: dict, b: dict) -> bool:
    ra, rb = a["w"] / a["h"], b["w"] / b["h"]
    if abs(ra - rb) > 0.02 * rb:
        return False
    return (int(a["dhash"], 16) ^ int(b["dhash"], 16)).bit_count() <= DUP_BITS


def worth(e: dict) -> tuple:
    """How much of a photo a copy has: the size it was taken at first, then what came along with it."""
    o = e.get("orig") or {}
    pixels = max(o.get("w", 0) * o.get("h", 0), e["w"] * e["h"])
    return pixels, bool(e.get("hdr")) + bool(e.get("live")), bool(e.get("made")), len(o), len(e["exif"])


def take_over(new: dict, old: dict) -> dict:
    """The fuller copy of a photo in the place of the one the gallery had: its files, under that name."""
    stem = old["id"]
    (PHOTOS / Path(new["src"]).name).replace(PHOTOS / f"{stem}.jpg")
    (THUMBS / f"{new['id']}.webp").replace(THUMBS / f"{stem}.webp")
    (LIVE / f"{stem}.mp4").unlink(missing_ok=True)
    out = {**new, "id": stem, "src": old["src"], "thumb": old["thumb"]}
    if new.get("live"):
        (LIVE / f"{new['id']}.mp4").replace(LIVE / f"{stem}.mp4")
        out["live"] = {**new["live"], "src": f"live/{stem}.mp4"}
    return out


def describe(name: str) -> dict:
    """Write the thumbnail and return the photo's manifest entry."""
    photo = PHOTOS / name
    clip = LIVE / f"{photo.stem}.mp4"
    with Image.open(photo) as im:
        exif = im.getexif()
        icc = im.info.get("icc_profile")
        xmp = xmp_of(im, exif)
        w, h = im.size
        t = im.convert("RGB")
        t.thumbnail((THUMB_EDGE, THUMB_EDGE), Image.LANCZOS)
    THUMBS.mkdir(exist_ok=True)
    t.save(THUMBS / f"{photo.stem}.webp", "WEBP", quality=THUMB_QUALITY, method=6, icc_profile=icc)
    r, g, b = t.resize((1, 1), Image.BOX).getpixel((0, 0))
    note = note_of(xmp)
    made = note.get("made")
    info = summarize(exif)
    # Photos optimized before the note existed kept a copy of the original's XMP instead.
    if note.get("hdr") or "hdrgm:Version" in xmp:
        info["hdr"] = True
    if note.get("live"):
        info["live"] = True
    taken, tz = taken_at(exif), zone(exif)
    if not taken and made and made.get("when"):
        # a generated picture has no camera clock; its credentials say when it was made, in UTC
        taken, tz = made["when"][:19], "+00:00"
    extra = {"tz": tz, "profile": profile(icc), "orig": original(note, exif, w, h), "made": made}
    # what the photo is served with besides its picture: a gain map inside the file, a video beside it
    extra["hdr"] = container.split(photo.read_bytes()).gain is not None
    if clip.exists():
        info["live"] = True
        secs = container.seconds(clip.read_bytes())
        extra["live"] = {"src": f"live/{clip.name}", "bytes": clip.stat().st_size} | ({"secs": round(secs, 1)} if secs else {})
    return {
        "id": photo.stem,
        "src": f"photos/{name}",
        "thumb": f"thumbs/{photo.stem}.webp",
        "w": w,
        "h": h,
        "tw": t.width,
        "th": t.height,
        "bytes": photo.stat().st_size,
        "color": f"#{r:02x}{g:02x}{b:02x}",
        "taken": taken,
        "exif": info,
        **{k: v for k, v in extra.items() if v},
        "dhash": dhash(t),
        "v": file_hash(photo),
        "schema": SCHEMA,
    }


def newest_first(entries: list[dict]) -> list[dict]:
    """The photos by the moment each was taken, newest first; those that do not say when come last.

    `taken` is what the camera's clock showed, so the zone that clock was in comes off first: noon
    in Tokyo is before half past eleven in Beijing. A photo that does not say its zone is taken to
    be in the one most photos are in.
    """
    zones = Counter(e["tz"] for e in entries if e.get("tz"))
    usual = zones.most_common(1)[0][0] if zones else "+00:00"

    def moment(e: dict) -> str:
        if not e.get("taken"):
            return ""
        sign, hours, minutes = re.fullmatch(r"([+-])(\d\d):(\d\d)", e.get("tz") or usual).groups()
        ahead = timedelta(hours=int(hours), minutes=int(minutes)) * (1 if sign == "+" else -1)
        return (datetime.fromisoformat(e["taken"]) - ahead).isoformat()

    return sorted(entries, key=lambda e: (moment(e), e["id"]), reverse=True)


def file_hash(p: Path) -> str:
    return hashlib.sha1(p.read_bytes()).hexdigest()[:10]


def mb(n: int) -> str:
    return f"{n / 1e6:.1f} MB"


# --- main -------------------------------------------------------------------


def main() -> int:
    PHOTOS.mkdir(exist_ok=True)

    # Photos uploaded to the repo root by mistake go into photos/.
    for p in sorted(ROOT.iterdir()):
        if is_image(p):
            target = PHOTOS / p.name
            if not target.exists():
                p.rename(target)
                print(f"moved {p.name} -> photos/")

    files = sorted(p for p in PHOTOS.iterdir() if is_image(p))
    todo = [p for p in files if not is_done(p)]

    # Pick destination names up front so parallel workers never collide.
    names = Counter(p.name.lower() for p in files)
    jobs = []
    for src in todo:
        base, n = slug(src.stem), 1
        cand = f"{base}.jpg"
        while cand.lower() in names and not (
            cand.lower() == src.name.lower() and names[cand.lower()] == 1
        ):
            n += 1
            cand = f"{base}-{n}.jpg"
        names[cand.lower()] += cand.lower() != src.name.lower()
        jobs.append((str(src), str(PHOTOS / cand)))

    failed = 0
    fresh: dict[str, int] = {}  # newly optimized photo -> original pixel count
    if jobs:
        with ProcessPoolExecutor(max_workers=os.cpu_count()) as pool:
            futures = {pool.submit(optimize, j): j for j in jobs}
            for fut, job in futures.items():
                try:
                    name, before, after, pixels = fut.result()
                    fresh[name] = pixels
                    print(f"optimized {Path(job[0]).name} -> {name}  {mb(before)} -> {mb(after)}")
                except Exception as e:  # keep going; one bad file shouldn't block the site
                    failed += 1
                    print(f"::warning file=photos/{Path(job[0]).name}::could not process: {e}")

    old = {}
    if MANIFEST.exists():
        try:
            old = {e["src"]: e for e in json.loads(MANIFEST.read_text())}
        except Exception:
            pass

    entries: dict[str, dict] = {}
    stale = []
    for p in sorted(p for p in PHOTOS.iterdir() if p.is_file() and is_done(p)):
        prev = old.get(f"photos/{p.name}")
        if (
            prev
            and prev.get("schema") == SCHEMA
            and prev.get("v") == file_hash(p)
            and (THUMBS / f"{p.stem}.webp").exists()
        ):
            entries[p.name] = prev
        else:
            stale.append(p.name)

    if stale:
        with ProcessPoolExecutor(max_workers=os.cpu_count()) as pool:
            for name, entry in zip(stale, pool.map(describe, stale)):
                entries[name] = entry
        print(f"thumbnails: {len(stale)} written")

    # Duplicates: a photo already in the gallery keeps its place, then the biggest original wins.
    # But when the copy just uploaded has more of the photo than the gallery's (the original where
    # that was a smaller copy, its gain map, its video, its credentials), it takes that one's place.
    kept: list[dict] = []
    order = sorted(entries, key=lambda n: (f"photos/{n}" not in old, -fresh.get(n, 0), n))
    for name in order:
        e = entries[name]
        twin = next((k for k in kept if same_photo(e, k)), None)
        if twin is None:
            kept.append(e)
            continue
        del entries[name]
        if name in fresh and twin["src"] in old and worth(e) > worth(twin):
            fuller = take_over(e, twin)
            kept[kept.index(twin)] = entries[Path(twin["src"]).name] = fuller
            print(f"::notice file={twin['src']}::replaced by a fuller copy of the same photo, uploaded as {name}")
        else:
            (PHOTOS / name).unlink()
            print(f"::notice file=photos/{name}::duplicate of {twin['src']}, removed")

    stems = {Path(n).stem for n in entries}
    for folder, suffix in ((THUMBS, ".webp"), (LIVE, ".mp4")):
        if folder.exists():
            for f in folder.iterdir():
                if f.suffix == suffix and f.stem not in stems:
                    f.unlink()
                    print(f"removed {folder.name}/{f.name}")

    manifest = newest_first(list(entries.values()))
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=1) + "\n")

    total = sum(e["bytes"] for e in manifest)
    print(f"{len(manifest)} photos, {mb(total)} total" + (f", {failed} failed" if failed else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
