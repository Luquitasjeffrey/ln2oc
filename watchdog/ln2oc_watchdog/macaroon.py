"""Strict check that an LND macaroon only grants "read" permissions.

The watchdog must never be able to move funds, so it refuses to start unless every
permission (entity, action) in the macaroon's identifier has action "read". Anything
this parser does not fully understand is rejected too.

Binary macaroon v2 (libmacaroons / go-macaroon): version byte 0x02, then fields
<type varint><length varint><data>, with EOS (type 0) closing each section:
    [location (1)] identifier (2) EOS
    caveats: ([location (1)] identifier (2) [vid (4)] EOS)*  EOS
    signature (6)
LND's identifier: 1 version byte (3) + protobuf MacaroonId{nonce=1, storageId=2,
ops=3 repeated Op{entity=1, actions=2 repeated string}}.
"""

_EOS, _LOCATION, _IDENTIFIER, _VID, _SIGNATURE = 0, 1, 2, 4, 6


class MacaroonError(Exception):
    pass


def _varint(data: bytes, i: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if i >= len(data) or shift > 63:
            raise MacaroonError("truncated varint")
        b = data[i]
        i += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, i
        shift += 7


def _field(data: bytes, i: int) -> tuple[int, bytes, int]:
    ftype, i = _varint(data, i)
    if ftype == _EOS:
        return ftype, b"", i
    length, i = _varint(data, i)
    if i + length > len(data):
        raise MacaroonError("truncated field")
    return ftype, data[i:i + length], i + length


def _identifier(data: bytes) -> bytes:
    if not data or data[0] != 2:
        raise MacaroonError("not a binary v2 macaroon")
    i = 1
    ftype, value, i = _field(data, i)
    if ftype == _LOCATION:
        ftype, value, i = _field(data, i)
    if ftype != _IDENTIFIER:
        raise MacaroonError("missing identifier")
    identifier = value
    ftype, _, i = _field(data, i)
    if ftype != _EOS:
        raise MacaroonError("unexpected field after the identifier")
    while True:  # caveats (they can only restrict further; parsed to reach the signature)
        ftype, _, i = _field(data, i)
        if ftype == _EOS:
            break
        if ftype == _LOCATION:
            ftype, _, i = _field(data, i)
        if ftype != _IDENTIFIER:
            raise MacaroonError("malformed caveat")
        ftype, _, i = _field(data, i)
        if ftype == _VID:
            ftype, _, i = _field(data, i)
        if ftype != _EOS:
            raise MacaroonError("malformed caveat")
    ftype, sig, i = _field(data, i)
    if ftype != _SIGNATURE or len(sig) != 32 or i != len(data):
        raise MacaroonError("bad signature or trailing bytes")
    return identifier


def _proto_fields(data: bytes) -> list[tuple[int, bytes]]:
    """Length-delimited fields only (all MacaroonId/Op fields are bytes/strings/messages)."""
    out, i = [], 0
    while i < len(data):
        key, i = _varint(data, i)
        if key & 7 != 2:
            raise MacaroonError(f"unexpected protobuf wire type {key & 7}")
        length, i = _varint(data, i)
        if i + length > len(data):
            raise MacaroonError("truncated protobuf field")
        out.append((key >> 3, data[i:i + length]))
        i += length
    return out


def permissions(raw: bytes) -> list[tuple[str, str]]:
    identifier = _identifier(raw)
    if not identifier or identifier[0] != 3:
        raise MacaroonError("unknown LND macaroon identifier version")
    perms = []
    for num, value in _proto_fields(identifier[1:]):
        if num in (1, 2):  # nonce, storageId
            continue
        if num != 3:
            raise MacaroonError(f"unknown MacaroonId field {num}")
        entity, actions = None, []
        for onum, ovalue in _proto_fields(value):
            if onum == 1 and entity is None:
                entity = ovalue.decode()
            elif onum == 2:
                actions.append(ovalue.decode())
            else:
                raise MacaroonError(f"unexpected Op field {onum}")
        if entity is None or not actions:
            raise MacaroonError("permission without entity or actions")
        perms += [(entity, a) for a in actions]
    if not perms:
        raise MacaroonError("macaroon without permissions")
    return perms


def require_read_only(raw: bytes) -> list[tuple[str, str]]:
    perms = permissions(raw)
    writes = sorted({f"{e}:{a}" for e, a in perms if a != "read"})
    if writes:
        raise MacaroonError(f"macaroon grants more than read: {', '.join(writes)}")
    return perms
