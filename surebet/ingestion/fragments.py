"""UTF-8 encoding for projected wire objects. No retained markets or reader state."""
from __future__ import annotations

import json
from io import BytesIO

try:
    import orjson
except ImportError:
    orjson = None

_encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode
MARKETS_PER_BLOCK = 64


def _checked(obj, depth=0, owned=True):
    """The projection owns the rows, but extra may still alias mutable data."""
    if depth > 16:
        raise TypeError
    if type(obj) is dict:
        result = obj if owned else obj.copy()
        items = result.items()
    else:
        result = obj if owned else list(obj)
        items = enumerate(result)
    for key, value in items:
        kind = type(value)
        if kind is str or value is None or kind is int or kind is bool:
            continue
        if kind is float:
            # orjson converts non-finite values to null and uses different
            # exponent notation outside the common fixed-point interval.
            if value != 0 and not 1e-4 <= abs(value) < 1e16:
                raise TypeError
        elif kind is tuple and len(value) == 4:
            # The common vector reference is already immutable.
            pos, obs, conf, transport = value
            if (type(pos) is int and type(obs) is float and 1e-4 <= obs < 1e16
                    and (conf is None or type(conf) is float and 1e-4 <= conf < 1e16)
                    and type(transport) is str):
                continue
            result[key] = _checked(value, depth + 1, False)
        elif kind is dict or kind is list or kind is tuple:
            # Only these containers are freshly built by the wire projection.
            # Never mutate a source container or trust its field names.
            if owned and ((kind is dict and (type(key) is int or key in ("semantics", "squad")))
                          or (kind is list and key in ("markets", "selections", "parts"))):
                _checked(value, depth + 1)
            else:
                result[key] = _checked(value, depth + 1, False)
        else:
            raise TypeError
    return result


def json_bytes(obj):
    if orjson is not None:
        try:
            return orjson.dumps(_checked(obj))
        except TypeError:
            # Includes non-string keys, integers beyond 64 bits and surrogates.
            pass
    return _encode(obj).encode()


def wide_line(head, blocks, prefix=b"", suffix=b"\n"):
    """Build one complete fixture line, keeping only one projected block live."""
    line = BytesIO()
    line.write(prefix)
    line.write(json_bytes(head)[:-1])
    line.write(b',"markets":[')
    for i, block in enumerate(blocks):
        if i:
            line.write(b",")
        line.write(block[1:-1])
    line.write(b"]}")
    line.write(suffix)
    return line.getvalue()
