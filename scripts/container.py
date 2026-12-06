"""Take a camera's JPEG file apart, and put an HDR photo together.

A phone writes more than a picture into a .jpg. An HDR photo carries a second, small
picture, its gain map, which says how much brighter each part may be shown on a screen
that can (Ultra HDR, ISO 21496-1). A live photo carries a few seconds of video after
everything else. Re-encoding the picture would lose both: process.py takes them out
first, puts the gain map back behind the new picture, and saves the video beside it.

The parts are found by what they are, not by where the file says they are: cameras,
editors and signing tools all leave those figures stale.
"""

from __future__ import annotations

import struct
from typing import NamedTuple

SOI, EOI, SOS = 0xD8, 0xD9, 0xDA
APP0, APP1, APP2, APP15 = 0xE0, 0xE1, 0xE2, 0xEF
XMP = b"http://ns.adobe.com/xap/1.0/\x00"
ISO = b"urn:iso:std:iso:ts:21496:-1\x00"  # ISO 21496-1: how to apply a gain map
MPF = b"MPF\x00"  # CIPA Multi-Picture Format: the pictures in this file, and where


class Parts(NamedTuple):
    gain: bytes | None  # the gain map, a JPEG of its own
    clip: bytes | None  # the video, an MP4


class Segment(NamedTuple):
    marker: int
    at: int  # where its 0xFF is
    size: int  # all of it, marker and length included

    def body(self, data: bytes) -> bytes:
        return data[self.at + 4 : self.at + self.size]


def walk(data: bytes, start: int = 0) -> tuple[list[Segment], int]:
    """The JPEG that starts at `start`: the segments before its picture, and where it ends."""
    if data[start : start + 2] != b"\xff\xd8":
        raise ValueError("not a JPEG")
    head: list[Segment] = []
    scanning = False
    i = start + 2
    while True:
        i = data.find(b"\xff", i)
        if i < 0 or i + 1 >= len(data):
            raise ValueError("JPEG without an end")
        marker = data[i + 1]
        if marker == 0x00 or 0xD0 <= marker <= 0xD7:  # a 0xFF of the picture's own, or a restart
            i += 2
        elif marker == 0xFF:  # padding
            i += 1
        elif marker == EOI:
            return head, i + 2
        else:
            if i + 4 > len(data):
                raise ValueError("JPEG cut short")
            size = 2 + struct.unpack(">H", data[i + 2 : i + 4])[0]
            if not scanning:
                head.append(Segment(marker, i, size))
            scanning = scanning or marker == SOS
            i += size


def describes_gain(segment: Segment, data: bytes) -> bool:
    """Whether this segment says how a gain map is to be applied."""
    body = segment.body(data)
    if segment.marker == APP1 and body.startswith(XMP):
        return b"hdrgm:GainMapMax" in body
    return segment.marker == APP2 and body.startswith(ISO) and len(body) > len(ISO) + 4


def split(data: bytes) -> Parts:
    """What the file holds besides its picture."""
    try:
        _, end = walk(data)
    except ValueError:
        return Parts(None, None)
    gain = None
    try:
        head, stop = walk(data, end)
        if any(describes_gain(s, data) for s in head):
            gain, end = data[end:stop], stop
    except ValueError:
        pass
    return Parts(gain, video(data, end))


# --- the video ----------------------------------------------------------------


def boxes(data: bytes, start: int, end: int):
    """The MP4 boxes from start to end, as (type, where its content starts, where it ends)."""
    i = start
    while i + 8 <= end:
        size, kind = struct.unpack(">I4s", data[i : i + 8])
        head = 8
        if size == 1 and i + 16 <= end:
            size, head = struct.unpack(">Q", data[i + 8 : i + 16])[0], 16
        elif size == 0:
            size = end - i
        if size < head or i + size > end:
            raise ValueError("not MP4")
        yield kind, i + head, i + size
        i += size
    if i != end:
        raise ValueError("not MP4")


def video(data: bytes, after: int = 0) -> bytes | None:
    """The MP4 the file ends with: the last run of boxes that opens with ftyp and reaches the end."""
    stop = len(data)
    while True:
        i = data.rfind(b"ftyp", after + 4, stop)
        if i < 0:
            return None
        try:
            if any(kind == b"moov" for kind, _, _ in boxes(data, i - 4, len(data))):
                return data[i - 4 :]
        except ValueError:
            pass
        stop = i + 3


def seconds(clip: bytes) -> float | None:
    """How long the video runs."""
    try:
        for kind, a, b in boxes(clip, 0, len(clip)):
            if kind != b"moov":
                continue
            for inner, c, _ in boxes(clip, a, b):
                if inner == b"mvhd":
                    if clip[c] == 1:
                        scale, length = struct.unpack(">IQ", clip[c + 20 : c + 32])
                    else:
                        scale, length = struct.unpack(">II", clip[c + 12 : c + 20])
                    return length / scale if scale else None
    except (ValueError, struct.error, IndexError):
        pass
    return None


# --- putting an HDR photo together ----------------------------------------------


def described(gain: bytes, like: bytes) -> bytes:
    """`gain`, a gain map just encoded, saying how it is to be applied the way `like` does."""
    said = b"".join(like[s.at : s.at + s.size] for s in walk(like)[0] if describes_gain(s, like))
    head, _ = walk(gain)
    at = head[0].at + head[0].size if head and head[0].marker == APP0 else 2
    return gain[:at] + said + gain[at:]


def join(picture: bytes, gain: bytes) -> bytes:
    """An HDR photo: the picture, told where its gain map is, then the gain map."""
    head, _ = walk(picture)
    # With the other application segments, and before anything else: a comment in between is
    # enough for Apple's decoder to stop looking.
    at = next(s.at for s in head if not APP0 <= s.marker <= APP15)
    version = b""
    if any(s.marker == APP2 and s.body(gain).startswith(ISO) for s in walk(gain)[0]):
        body = ISO + bytes(4)  # the oldest version of the standard that reads it, and the one that wrote it
        version = b"\xff\xe2" + struct.pack(">H", len(body) + 2) + body
    size = len(picture) + len(version) + 90  # an index of two pictures is 90 bytes
    base = at + len(version) + 8  # offsets count from the index's own byte-order mark
    index = (
        b"MM\x00\x2a"
        + struct.pack(">IH", 8, 3)
        + struct.pack(">HHI4s", 0xB000, 7, 4, b"0100")  # the format's version
        + struct.pack(">HHII", 0xB001, 4, 1, 2)  # two pictures
        + struct.pack(">HHII", 0xB002, 7, 32, 50)  # their entries, 50 bytes in
        + struct.pack(">I", 0)
        + struct.pack(">IIIHH", 0x00030000, size, 0, 0, 0)  # the primary picture, from the start
        + struct.pack(">IIIHH", 0, len(gain), size - base, 0, 0)
    )
    mpf = b"\xff\xe2" + struct.pack(">H", len(MPF) + len(index) + 2) + MPF + index
    return picture[:at] + version + mpf + picture[at:] + gain


if __name__ == "__main__":
    import sys
    from pathlib import Path

    for name in sys.argv[1:]:
        raw = Path(name).read_bytes()
        found = split(raw)
        print(
            name,
            f"gain map {len(found.gain)} bytes" if found.gain else "no gain map",
            f"video {len(found.clip)} bytes, {seconds(found.clip):.2f} s" if found.clip else "no video",
        )
