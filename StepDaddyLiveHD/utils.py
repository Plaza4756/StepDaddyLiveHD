import os
import re
import base64
import json
import struct
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import zlib
import gzip

key_bytes = os.urandom(64)


def encrypt(input_string: str):
    input_bytes = input_string.encode()
    result = xor(input_bytes)
    return base64.urlsafe_b64encode(result).decode().rstrip('=')


def decrypt(input_string: str):
    padding_needed = 4 - (len(input_string) % 4)
    if padding_needed:
        input_string += '=' * padding_needed
    input_bytes = base64.urlsafe_b64decode(input_string)
    result = xor(input_bytes)
    return result.decode()


def xor(input_bytes):
    return bytes([input_bytes[i] ^ key_bytes[i % len(key_bytes)] for i in range(len(input_bytes))])


def urlsafe_base64(input_string: str) -> str:
    input_bytes = input_string.encode("utf-8")
    base64_bytes = base64.urlsafe_b64encode(input_bytes)
    base64_string = base64_bytes.decode("utf-8")
    return base64_string


def urlsafe_base64_decode(base64_string: str) -> str:
    padding = '=' * (-len(base64_string) % 4)
    base64_string_padded = base64_string + padding
    base64_bytes = base64_string_padded.encode("utf-8")
    decoded_bytes = base64.urlsafe_b64decode(base64_bytes)
    return decoded_bytes.decode("utf-8")


def extract_and_decode_var(var_name: str, response: str) -> str:
    pattern = rf'var\s+{re.escape(var_name)}\s*=\s*atob\("([^"]+)"\);'
    matches = re.findall(pattern, response)
    if not matches:
        raise ValueError(f"Variable '{var_name}' not found in response")
    b64 = matches[-1]
    return base64.b64decode(b64).decode("utf-8")


def decode_bundle(response_text: str) -> dict:
    candidates = set()
    candidates.update(re.findall(r'JSON\.parse\s*\(\s*atob\s*\(\s*["\']([^"\']{40,})["\']\s*\)\s*\)', response_text))
    candidates.update(re.findall(r'atob\s*\(\s*["\'](eyJ[A-Za-z0-9+/=]{40,})["\']\s*\)', response_text))
    candidates.update(re.findall(r'(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*=\s*["\'](eyJ[A-Za-z0-9+/=]{40,})["\']', response_text))
    candidates.update(re.findall(r'["\'](eyJ[A-Za-z0-9+/=]{40,})["\']', response_text))
    candidates.update(re.findall(r'["\']([A-Za-z0-9+/=]{80,})["\']', response_text))

    for candidate in candidates:
        try:
            decoded_candidate = base64.b64decode(candidate).decode("utf-8")
            data = json.loads(decoded_candidate)
            if not all(key in data for key in ['b_ts', 'b_sig', 'b_rnd', 'b_host']):
                continue
            decoded = {}
            for k, v in data.items():
                if isinstance(v, str):
                    try:
                        pad = '=' * (-len(v) % 4)
                        decoded[k] = base64.b64decode(v + pad).decode("utf-8")
                    except Exception:
                        decoded[k] = v
                else:
                    decoded[k] = v
            return decoded
        except Exception:
            continue
    return {}

def b64url_bytes(s: str) -> bytes:
    s = s.replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s)

def custom_aes_decrypt(line: str, b64key: str, seq: int) -> str:
    key = b64url_bytes(b64key)
    sealed = b64url_bytes(line)
    playlist_iv = struct.pack(">QQ", 0, seq & 0xFFFFFFFFFFFFFFFF)
    decryptor = Cipher(algorithms.AES(key), modes.CTR(playlist_iv)).decryptor()
    plaintext = decryptor.update(sealed) + decryptor.finalize()
    return plaintext.decode("utf-8")

# Custom media segment decode logic
SYNC, PACKET = 0x47, 188
TGIF, TPIX = b"TIKTIKGF", b"TIKTIKPX"
TRAW, TSGZ = b"TIKTIKRAW", b"TIKTIKTSGZ"


class UnwrapError(ValueError):
    pass


def _looks_like_ts(d):
    return len(d) > PACKET and d[0] == SYNC and d[PACKET] == SYNC


def _length_prefixed_gzip(buf, marker):
    pos = buf.find(marker)
    if pos < 0 or pos + 12 > len(buf):
        return None
    size = struct.unpack_from(">I", buf, pos + 8)[0]
    blob = buf[pos + 12:pos + 12 + size]
    if not size or len(blob) != size or blob[:2] != b"\x1f\x8b":
        return None
    out = gzip.decompress(blob)
    return out if out[:1] == b"G" else None


# ---------- GIF ----------
def _gif_lzw(min_size, data, limit):
    clear, end = 1 << min_size, (1 << min_size) + 1
    base = [bytes([i & 0xFF]) for i in range(clear)] + [None, None]
    table, width, prev = base[:], min_size + 1, None
    out, bits, nbits, pos = bytearray(), 0, 0, 0
    while len(out) < limit:
        while nbits < width and pos < len(data):
            bits |= data[pos] << nbits
            nbits += 8
            pos += 1
        if nbits < width:
            break
        code = bits & ((1 << width) - 1)
        bits >>= width
        nbits -= width
        if code == end:
            break
        if code == clear:
            table, width, prev = base[:], min_size + 1, None
            continue
        if prev is None:
            if code >= len(table) or table[code] is None:
                break
            prev = table[code]
            out += prev
            continue
        if code < len(table) and table[code] is not None:
            entry = table[code]
        elif code == len(table):
            entry = prev + prev[:1]
        else:
            break
        out += entry
        table.append(prev + entry[:1])
        if len(table) == 1 << width and width < 12:
            width += 1
        prev = entry
    return bytes(out[:limit])


def _gif_pixels(b):
    if len(b) < 14 or b[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    pos, gct = 13, None
    if b[10] & 0x80:
        n = 3 << ((b[10] & 7) + 1)
        gct, pos = b[pos:pos + n], pos + n

    def sub_blocks(p):
        parts = []
        while p < len(b):
            n = b[p]
            p += 1
            if not n:
                break
            parts.append(b[p:p + n])
            p += n
        return b"".join(parts), p

    while pos < len(b):
        tag = b[pos]
        pos += 1
        if tag == 0x21:                      # extension block: skip
            _, pos = sub_blocks(pos + 1)
            continue
        if tag != 0x2C:                      # trailer or unknown
            return None
        w, h = struct.unpack_from("<HH", b, pos + 4)
        flags = b[pos + 8]
        pos += 9
        palette = gct
        if flags & 0x80:
            n = 3 << ((flags & 7) + 1)
            palette, pos = b[pos:pos + n], pos + n
        if not palette:
            return None
        min_size = b[pos]
        data, _ = sub_blocks(pos + 1)
        idx = _gif_lzw(min_size, data, w * h)
        if len(idx) < w * h:
            return None
        if flags & 0x40:                     # de-interlace
            fixed, src = bytearray(w * h), 0
            for start, step in ((0, 8), (4, 8), (2, 4), (1, 2)):
                for y in range(start, h, step):
                    fixed[y * w:(y + 1) * w] = idx[src:src + w]
                    src += w
            idx = fixed
        return bytes(palette[i * 3] if i * 3 < len(palette) else 0 for i in idx)
    return None


def _gif_ts(b):
    px = _gif_pixels(b)
    if not px:
        return None
    # Undo escaping: FF 01 -> FF, FF 02 -> 31, FF xx -> xx
    out, i = bytearray(), 0
    while i < len(px):
        v = px[i]
        if v == 0xFF and i + 1 < len(px):
            i += 1
            v = {1: 0xFF, 2: 0x31}.get(px[i], px[i])
        out.append(v)
        i += 1
    return _length_prefixed_gzip(bytes(out), TGIF)


# ---------- WebP ----------
def _webp_exif_ts(b):
    if len(b) < 16 or b[:4] != b"RIFF" or b[8:12] != b"WEBP":
        return None
    pos = 12
    while pos + 8 <= len(b):
        kind, size = struct.unpack_from("<4sI", b, pos)
        pos += 8
        if pos + size > len(b):
            return None
        if kind == b"EXIF":
            d = b[pos:pos + size]
            return d if _looks_like_ts(d) else None
        pos += size + (size & 1)
    return None


# ---------- PNG ----------
def _png_chunks(b):
    pos = 8
    while pos + 8 <= len(b):
        size, kind = struct.unpack_from(">I4s", b, pos)
        if size > len(b) - pos - 12:
            raise UnwrapError("truncated PNG chunk")
        yield kind, b[pos + 8:pos + 8 + size], pos + 12 + size
        pos += 12 + size


def _png_iend_ts(b):
    for kind, _, end in _png_chunks(b):
        if kind == b"IEND":
            tail = b[end:]
            return tail if _looks_like_ts(tail) else None
    return None


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def _png_rgb(b):
    header, idat = None, bytearray()
    for kind, data, _ in _png_chunks(b):
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", data)
        elif kind == b"IDAT":
            idat += data
        elif kind == b"IEND":
            break
    if not header:
        return None
    w, h, depth, color, _, _, interlace = header
    if not w or not h or depth != 8 or interlace or color not in (2, 6):
        return None
    bpp = 4 if color == 6 else 3
    stride = w * bpp
    raw = zlib.decompress(bytes(idat))
    prev, out, pos = bytearray(stride), bytearray(), 0
    for _ in range(h):
        if pos + 1 + stride > len(raw):
            return None
        ftype = raw[pos]
        row = bytearray(raw[pos + 1:pos + 1 + stride])
        pos += 1 + stride
        if ftype > 4:
            return None
        if ftype:
            for x in range(stride):
                left = row[x - bpp] if x >= bpp else 0
                up = prev[x]
                corner = prev[x - bpp] if x >= bpp else 0
                pred = (left if ftype == 1 else up if ftype == 2 else
                        (left + up) >> 1 if ftype == 3 else _paeth(left, up, corner))
                row[x] = (row[x] + pred) & 0xFF
        if bpp == 3:
            out += row
        else:                                # drop alpha
            rgb = bytearray(w * 3)
            for c in range(3):
                rgb[c::3] = row[c::4]
            out += rgb
        prev = row
    return bytes(out)


# ---------- dispatcher ----------
def unwrap_now(b: bytes) -> bytes:
    if len(b) >= 6 and b[:4] == b"GIF8":
        ts = _gif_ts(b)
        if ts:
            return ts
        raise UnwrapError("TS payload not found")

    ts = _webp_exif_ts(b)
    if ts:
        return ts

    if len(b) >= 8 and b[:2] == b"\x89P":
        ts = _png_iend_ts(b)
        if ts:
            return ts
        rgb = _png_rgb(b)
        ts = _length_prefixed_gzip(rgb, TPIX) if rgb else None
        if ts:
            return ts
        raise UnwrapError("TS payload not found")

    pos = b.find(TRAW)
    while pos >= 0:
        tail = b[pos + len(TRAW):]
        if tail[:1] == b"G":
            return tail
        pos = b.find(TRAW, pos + 1)

    pos = b.find(TSGZ)
    if pos >= 0 and pos + len(TSGZ) < len(b):
        return gzip.decompress(b[pos + len(TSGZ):])

    for i in range(len(b) - PACKET):         # last resort: find TS sync bytes
        if b[i] == SYNC and b[i + PACKET] == SYNC:
            return b[i:]
    raise UnwrapError("TS payload not found")
