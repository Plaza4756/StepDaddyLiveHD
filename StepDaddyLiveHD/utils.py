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


class NotStreamable(UnwrapError):
    """Not a GIF. Raised before any output is produced"""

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


# ---------- GIF (incremental) ----------
_ESCAPE = re.compile(rb"\xff(.)", re.S)
_UNESCAPE = {b"\x01": b"\xff", b"\x02": b"\x31"}


class GifTSDecoder:
    def __init__(self):
        self.done = False               # True once the whole payload is out
        self._in = bytearray()          # unparsed GIF bytes
        self._state = self._header
        self._gct = None
        self._carry = b""               # unpaired 0xFF escape byte
        self._head = bytearray()        # unescaped bytes before the payload
        self._left = None               # gzip bytes still expected
        self._gz = zlib.decompressobj(wbits=31)
        self._started = False
        self._hold = None               # pixels of an interlaced frame

    def feed(self, chunk: bytes) -> bytes:
        self._in += chunk
        out = []
        while not self.done and self._state(out):
            pass
        return b"".join(out)

    def finish(self):
        if not self.done:
            raise UnwrapError("segment ended before the TS payload was complete")

    # ---- GIF structure; each step returns False if it needs more bytes ----
    def _take(self, n):
        data = bytes(self._in[:n])
        del self._in[:n]
        return data

    def _header(self, out):
        b = self._in
        if len(b) < 13:
            return False
        if bytes(b[:6]) not in (b"GIF87a", b"GIF89a"):
            raise NotStreamable("not a GIF")
        n = 3 << ((b[10] & 7) + 1) if b[10] & 0x80 else 0
        if len(b) < 13 + n:
            return False
        self._gct = bytes(b[13:13 + n])
        self._take(13 + n)
        self._state = self._block
        return True

    def _block(self, out):
        b = self._in
        if not b:
            return False
        if b[0] == 0x21:                              # extension
            if len(b) < 2:
                return False
            self._take(2)
            self._state = self._skip
            return True
        if b[0] != 0x2C:
            raise UnwrapError("no image in GIF")
        if len(b) < 10:
            return False
        w, h, flags = struct.unpack_from("<HHB", b, 5)
        n = 3 << ((flags & 7) + 1) if flags & 0x80 else 0
        if len(b) < 11 + n:
            return False
        palette = bytes(b[10:10 + n]) if n else self._gct
        if not palette:
            raise UnwrapError("GIF has no palette")
        self._red = palette[::3].ljust(256, b"\0")    # pixel index -> byte
        self._pixels, self._w, self._h = w * h, w, h
        if flags & 0x40:                              # interlaced
            self._hold = bytearray()
        self._init_lzw(b[10 + n])
        self._take(11 + n)
        self._state = self._data
        return True

    def _skip(self, out):
        b = self._in
        if not b or len(b) < 1 + b[0]:
            return False
        if not self._take(1 + b[0])[0]:
            self._state = self._block
        return True

    def _data(self, out):
        b, pos, parts = self._in, 0, []
        ended = False
        while pos < len(b):
            n = b[pos]
            if not n:
                ended = True
                break
            if pos + 1 + n > len(b):
                break
            parts.append(bytes(b[pos + 1:pos + 1 + n]))
            pos += 1 + n
        del b[:pos]
        if parts:
            self._pixels_out(self._lzw(b"".join(parts)), out)
        if ended and not self.done:
            raise UnwrapError("image data ended before the TS payload")
        return False

    def _pixels_out(self, idx, out):
        if self._hold is not None:
            # Interlaced rows arrive out of order, so wait for the whole frame
            self._hold += idx
            if self._pixels:
                return
            idx, self._hold = self._deinterlace(self._hold), None
        self._payload(idx.translate(self._red), out)

    def _deinterlace(self, idx):
        w, fixed, src = self._w, bytearray(len(idx)), 0
        for start, step in ((0, 8), (4, 8), (2, 4), (1, 2)):
            for y in range(start, self._h, step):
                fixed[y * w:(y + 1) * w] = idx[src:src + w]
                src += w
        return bytes(fixed)

    # ---- LZW ----
    def _init_lzw(self, min_size):
        self._min, self._clear = min_size, 1 << min_size
        self._base = [bytes([i & 0xFF]) for i in range(self._clear)] + [None, None]
        self._table, self._width, self._prev = self._base[:], min_size + 1, None
        self._bits = self._nbits = 0

    def _lzw(self, data):
        out = bytearray()
        clear, table, width, prev = self._clear, self._table, self._width, self._prev
        bits, nbits = self._bits, self._nbits
        for byte in data:
            bits |= byte << nbits
            nbits += 8
            while nbits >= width:
                code = bits & ((1 << width) - 1)
                bits >>= width
                nbits -= width
                if code == clear:
                    table, width, prev = self._base[:], self._min + 1, None
                    continue
                if code == clear + 1:                 # end of information
                    nbits = -1 << 30                  # ignore what follows
                    break
                size = len(table)
                if code < size:
                    entry = table[code]
                elif code == size and prev is not None:
                    entry = prev + prev[:1]
                else:
                    raise UnwrapError("corrupt LZW data")
                out += entry
                if prev is not None:
                    table.append(prev + entry[:1])
                    if size + 1 == 1 << width and width < 12:
                        width += 1
                prev = entry
        self._table, self._width, self._prev = table, width, prev
        self._bits, self._nbits = bits, nbits
        take = min(len(out), self._pixels)
        self._pixels -= take
        return bytes(out[:take])

    # ---- unescape -> find marker -> gunzip ----
    def _payload(self, px, out):
        data = self._carry + px
        run = len(data) - len(data.rstrip(b"\xff"))
        self._carry = b""
        if run % 2 and self._pixels:                  # pair split across chunks
            data, self._carry = data[:-1], b"\xff"
        data = _ESCAPE.sub(lambda m: _UNESCAPE.get(m[1], m[1]), data)

        if self._left is None:
            self._head += data
            pos = self._head.find(TGIF)
            if pos < 0 or len(self._head) < pos + 12:
                return
            self._left = struct.unpack_from(">I", self._head, pos + 8)[0]
            data = bytes(self._head[pos + 12:])
            self._head = None

        data = data[:self._left]
        self._left -= len(data)
        ts = self._gz.decompress(data)
        if ts:
            if not self._started and ts[0] != 0x47:
                raise UnwrapError("payload is not MPEG-TS")
            self._started = True
            out.append(ts)
        if not self._left:
            if not self._gz.eof or not self._started:
                raise UnwrapError("incomplete gzip payload")
            self.done = True


def _gif_ts(b):
    decoder = GifTSDecoder()
    ts = decoder.feed(b)
    decoder.finish()
    return ts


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
def unwrap(b: bytes) -> bytes:
    if len(b) >= 6 and b[:4] == b"GIF8":
        return _gif_ts(b)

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
