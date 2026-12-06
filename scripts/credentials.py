"""Read what a file's Content Credentials (C2PA) say: what made it, what edited it, whose it is.

Cameras, editors and image generators sign such a record into the files they write. It is
bound to the exact bytes of the file, so it cannot travel with a re-encoded copy:
process.py reads it off the original and keeps the facts in the optimized photo.

Only JPEG and PNG are read. Only the claims are read; nothing here checks a signature.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

# IPTC digital source types that mean the picture came out of a model.
AI_SOURCES = {"trainedAlgorithmicMedia", "compositeWithTrainedAlgorithmicMedia"}
# Actions that say a file was handled, not that the picture was changed.
NOT_EDITS = {"created", "opened", "converted", "published", "repackaged", "transcoded", "unknown"}

OID_ORGANIZATION = b"\x55\x04\x0a"
OID_COMMON_NAME = b"\x55\x04\x03"


def read(path: Path) -> dict | None:
    """The claims in the file's credentials, or None when it has none that can be read."""
    try:
        store = container(Path(path).read_bytes())
        return claims(store) if store else None
    except Exception:  # a record we cannot read must never keep a photo out of the gallery
        return None


# --- where the record sits ---------------------------------------------------


def container(data: bytes) -> bytes:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        i = 8
        while i + 8 <= len(data):
            n, kind = struct.unpack(">I4s", data[i : i + 8])
            if kind == b"caBX":
                return data[i + 8 : i + 8 + n]
            i += 12 + n
        return b""
    if data[:2] != b"\xff\xd8":
        return b""
    # JPEG: the record is cut into APP11 segments; each repeats the box header it continues.
    parts: dict[int, dict[int, bytes]] = {}
    i = 2
    while i + 4 <= len(data) and data[i] == 0xFF and data[i + 1] != 0xDA:
        n = struct.unpack(">H", data[i + 2 : i + 4])[0]
        body = data[i + 4 : i + 2 + n]
        if data[i + 1] == 0xEB and body[:2] == b"JP":
            box, seq = struct.unpack(">HI", body[2:8])
            parts.setdefault(box, {})[seq] = body[8:]
        i += 2 + n
    out = b""
    for box in sorted(parts):
        pieces = [parts[box][seq] for seq in sorted(parts[box])]
        out += pieces[0] + b"".join(p[8:] for p in pieces[1:])
    return out


def boxes(data: bytes):
    i = 0
    while i + 8 <= len(data):
        n, kind = struct.unpack(">I4s", data[i : i + 8])
        head = 8
        if n == 1:
            n, head = struct.unpack(">Q", data[i + 8 : i + 16])[0], 16
        elif n == 0:
            n = len(data) - i
        if n < head:
            return
        yield kind, data[i + head : i + n]
        i += n


def labelled(data: bytes):
    """The boxes in data that carry a label, as (label, what is inside)."""
    for kind, body in boxes(data):
        if kind != b"jumb":
            continue
        inner = list(boxes(body))
        if inner and inner[0][0] == b"jumd":
            label = inner[0][1][17:].split(b"\0")[0].decode("utf-8", "replace")
            yield label, body[8 + len(inner[0][1]) :]


def content(data: bytes):
    """What a labelled box holds, decoded: CBOR or JSON."""
    for kind, body in boxes(data):
        if kind == b"cbor":
            return cbor(body)[0]
        if kind == b"json":
            return json.loads(body)
    return None


# --- what it says -------------------------------------------------------------


def claims(store: bytes) -> dict | None:
    manifests = [body for label, body in labelled(store) if label == "c2pa"]
    if not manifests:
        return None
    tools: list[str] = []
    edits: list[str] = []
    out: dict = {}
    # One manifest per program that wrote the file, oldest first.
    for _, manifest in labelled(manifests[0]):
        parts = dict(labelled(manifest))
        claim = next((content(v) for k, v in parts.items() if k.startswith("c2pa.claim")), None) or {}
        generator = claim.get("claim_generator_info") or {}
        if isinstance(generator, list):
            generator = generator[0] if generator else {}
        agent = None
        for label, body in labelled(parts.get("c2pa.assertions", b"")):
            data = content(body)
            if not isinstance(data, dict):
                continue
            if label.startswith("c2pa.actions"):
                for action in data.get("actions") or []:
                    name = str(action.get("action", "")).removeprefix("c2pa.")
                    if name == "created":
                        agent = agent or action.get("softwareAgent")
                        if action.get("when"):
                            out["when"] = str(action["when"])[:19] + "Z"
                    if str(action.get("digitalSourceType", "")).rsplit("/", 1)[-1] in AI_SOURCES:
                        out["ai"] = True
                    name = name.replace("_", " ")
                    if name and name not in NOT_EDITS and not name.startswith("watermarked") and name not in edits:
                        edits.append(name)
            elif label.startswith("stds.schema-org.CreativeWork"):
                author = next((a.get("name") for a in data.get("author") or [] if isinstance(a, dict)), None)
                if author:
                    out["author"] = str(author)
                if data.get("copyrightNotice"):
                    out["copyright"] = str(data["copyrightNotice"])
        if isinstance(agent, dict):
            agent = " ".join(str(agent[k]) for k in ("name", "version") if agent.get(k))
        tool = str(agent or generator.get("name") or "").strip()
        if tool and tool not in tools:
            # the store keeps no order to rely on: what made the picture goes first
            tools.insert(0, tool) if agent else tools.append(tool)
        signer = signed_by(content(parts.get("c2pa.signature", b"")))
        if signer:
            out["signer"] = signer  # the last program to write the file signs for all of it
    if tools:
        out["tools"] = tools
    if edits:
        out["edits"] = edits
    return out or None


def signed_by(cose) -> str | None:
    """Who the signing certificate was issued to."""
    if not isinstance(cose, list) or len(cose) < 2:
        return None
    protected = cbor(cose[0])[0] if isinstance(cose[0], bytes) and cose[0] else {}
    for header in (protected, cose[1]):
        chain = header.get(33) if isinstance(header, dict) else None  # x5chain
        if isinstance(chain, list) and chain:
            chain = chain[0]
        if isinstance(chain, bytes):
            return subject(chain)
    return None


def der(data: bytes, i: int = 0) -> tuple[int, bytes, int]:
    tag, n = data[i], data[i + 1]
    i += 2
    if n & 0x80:
        k = n & 0x7F
        n, i = int.from_bytes(data[i : i + k], "big"), i + k
    return tag, data[i : i + n], i + n


def subject(certificate: bytes) -> str | None:
    tbs = der(der(certificate)[1])[1]
    fields, i = [], 0
    while i < len(tbs):
        tag, value, i = der(tbs, i)
        fields.append((tag, value))
    if fields and fields[0][0] == 0xA0:  # the version, when written
        fields = fields[1:]
    names, i = {}, 0  # serial, algorithm, issuer, validity, subject
    while i < len(fields[4][1]):
        _, rdn, i = der(fields[4][1], i)
        j = 0
        while j < len(rdn):
            _, pair, j = der(rdn, j)
            _, oid, k = der(pair)
            names[oid] = der(pair, k)[1].decode("utf-8", "replace")
    return names.get(OID_ORGANIZATION) or names.get(OID_COMMON_NAME)


def cbor(data: bytes, i: int = 0):
    """Decode one CBOR item: (value, where the next one starts). Tags are dropped, what they tag kept."""
    major, info = data[i] >> 5, data[i] & 31
    i += 1
    size = 0
    if info < 24:
        n = info
    elif info < 28:
        size = 1 << (info - 24)
        n, i = int.from_bytes(data[i : i + size], "big"), i + size
    elif info == 31:
        n = None  # runs until a break byte
    else:
        raise ValueError("bad CBOR")
    if major == 0:
        return n, i
    if major == 1:
        return -1 - n, i
    if major in (2, 3):
        if n is None:
            raw = b""
            while data[i] != 0xFF:
                piece, i = cbor(data, i)
                raw += piece if isinstance(piece, bytes) else piece.encode()
            i += 1
        else:
            raw, i = data[i : i + n], i + n
        return (raw if major == 2 else raw.decode("utf-8", "replace")), i
    if major in (4, 5):
        items = []
        count = n * (major - 3) if n is not None else None
        while count is None or len(items) < count:
            if count is None and data[i] == 0xFF:
                i += 1
                break
            item, i = cbor(data, i)
            items.append(item)
        if major == 4:
            return items, i
        return {k if isinstance(k, (str, int)) else str(k): v for k, v in zip(items[::2], items[1::2])}, i
    if major == 6:
        return cbor(data, i)
    if size:
        return struct.unpack({2: ">e", 4: ">f", 8: ">d"}[size], n.to_bytes(size, "big"))[0], i
    return {20: False, 21: True}.get(info), i


if __name__ == "__main__":
    import sys

    for name in sys.argv[1:]:
        print(name, json.dumps(read(Path(name)), ensure_ascii=False))
