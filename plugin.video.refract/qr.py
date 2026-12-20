# -*- coding: utf-8 -*-
"""Minimaler QR-Code-Generator (Byte-Modus, Fehlerkorrektur M, Version 1-6) ohne Fremdbibliotheken.

Reicht fuer kurze URLs (bis ca. 100 Zeichen). make_png() schreibt ein PNG ohne PIL.
"""
import struct
import zlib

_ECC_PER_BLOCK = {1: 10, 2: 16, 3: 26, 4: 18, 5: 24, 6: 16}
_NUM_BLOCKS = {1: 1, 2: 1, 3: 1, 4: 2, 5: 2, 6: 4}


def _raw_codewords(ver):
    r = (16 * ver + 128) * ver + 64
    if ver >= 2:
        n = ver // 7 + 2
        r -= (25 * n - 10) * n - 55
    return r // 8


def _gf_mul(x, y):
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_remainder(data, n):
    div = [0] * (n - 1) + [1]
    root = 1
    for _ in range(n):
        for j in range(n):
            div[j] = _gf_mul(div[j], root)
            if j + 1 < n:
                div[j] ^= div[j + 1]
        root = _gf_mul(root, 2)
    res = [0] * n
    for b in data:
        f = b ^ res.pop(0)
        res.append(0)
        for i, c in enumerate(div):
            res[i] ^= _gf_mul(c, f)
    return res


def _align_positions(ver):
    if ver == 1:
        return []
    n = ver // 7 + 2
    size = ver * 4 + 17
    step = (ver * 4 + n * 2 + 1) // (n * 2 - 2) * 2
    res = [6]
    pos = size - 7
    while len(res) < n:
        res.insert(1, pos)
        pos -= step
    return res


def _bit(x, i):
    return (x >> i) & 1 == 1


def encode(text):
    """Gibt die Modul-Matrix (Liste von Listen mit True/False) zurueck."""
    data = text.encode("utf-8")
    ver = None
    for v in range(1, 7):
        cap = _raw_codewords(v) - _ECC_PER_BLOCK[v] * _NUM_BLOCKS[v]
        if len(data) + 2 <= cap:      # 4 Bit Modus + 8 Bit Laenge + Daten + Terminator < +2 Byte
            ver = v
            break
    if ver is None:
        raise ValueError("Text zu lang fuer den QR-Code")
    size = ver * 4 + 17

    bits = [0, 1, 0, 0] + [(len(data) >> i) & 1 for i in range(7, -1, -1)]
    for b in data:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    cap_bits = (_raw_codewords(ver) - _ECC_PER_BLOCK[ver] * _NUM_BLOCKS[ver]) * 8
    bits += [0] * min(4, cap_bits - len(bits))
    bits += [0] * (-len(bits) % 8)
    cw = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(cw) < cap_bits // 8:
        cw.append(pad)
        pad ^= 0xEC ^ 0x11

    nb, eccl = _NUM_BLOCKS[ver], _ECC_PER_BLOCK[ver]
    raw = _raw_codewords(ver)
    short_len = raw // nb - eccl
    n_short = nb - raw % nb
    blocks, k = [], 0
    for i in range(nb):
        ln = short_len + (0 if i < n_short else 1)
        d = cw[k:k + ln]
        k += ln
        blocks.append((d, _rs_remainder(d, eccl)))
    final = []
    for i in range(short_len + 1):
        for j, (d, _) in enumerate(blocks):
            if i < len(d):
                final.append(d[i])
    for i in range(eccl):
        for d, e in blocks:
            final.append(e[i])

    mod = [[False] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def setf(x, y, dark):
        mod[y][x] = dark
        func[y][x] = True

    for i in range(size):
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    setf(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    ap = _align_positions(ver)
    for i, cy in enumerate(ap):
        for j, cx in enumerate(ap):
            if (i == 0 and j == 0) or (i == 0 and j == len(ap) - 1) or (i == len(ap) - 1 and j == 0):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(mask):
        d = mask          # Fehlerkorrektur M = Formatbits 00
        rem = d
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        b = ((d << 10) | rem) ^ 0x5412
        for i in range(0, 6):
            setf(8, i, _bit(b, i))
        setf(8, 7, _bit(b, 6))
        setf(8, 8, _bit(b, 7))
        setf(7, 8, _bit(b, 8))
        for i in range(9, 15):
            setf(14 - i, 8, _bit(b, i))
        for i in range(0, 8):
            setf(size - 1 - i, 8, _bit(b, i))
        for i in range(8, 15):
            setf(8, size - 15 + i, _bit(b, i))
        setf(8, size - 8, True)

    draw_format(0)
    i = 0
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = ((right + 1) & 2) == 0
                y = size - 1 - vert if upward else vert
                if not func[y][x] and i < len(final) * 8:
                    mod[y][x] = _bit(final[i >> 3], 7 - (i & 7))
                    i += 1
        right -= 2

    masks = [lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0,
             lambda x, y: (x + y) % 3 == 0, lambda x, y: (x // 3 + y // 2) % 2 == 0,
             lambda x, y: x * y % 2 + x * y % 3 == 0, lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
             lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0]

    def penalty(m):
        p = 0
        for lines in (m, [list(c) for c in zip(*m)]):
            for row in lines:
                run, prev = 1, row[0]
                for v in row[1:]:
                    if v == prev:
                        run += 1
                    else:
                        if run >= 5:
                            p += run - 2
                        run, prev = 1, v
                if run >= 5:
                    p += run - 2
        for y in range(size - 1):
            for x in range(size - 1):
                if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    p += 3
        dark = sum(sum(r) for r in m)
        p += (abs(dark * 20 - size * size * 10) // (size * size)) * 10
        return p

    best, best_mask, best_pen = None, 0, None
    for mk in range(8):
        cand = [row[:] for row in mod]
        for y in range(size):
            for x in range(size):
                if not func[y][x] and masks[mk](x, y):
                    cand[y][x] = not cand[y][x]
        pen = penalty(cand)
        if best_pen is None or pen < best_pen:
            best, best_mask, best_pen = cand, mk, pen
    # Formatbits fuer die gewaehlte Maske eintragen
    mod = best
    draw_format(best_mask)
    return mod


def make_png(text, path, scale=10, border=4):
    m = encode(text)
    n = len(m)
    full = (n + border * 2) * scale
    rows = []
    for y in range(full):
        my = y // scale - border
        row = bytearray([0])
        for x in range(full):
            mx = x // scale - border
            dark = 0 <= mx < n and 0 <= my < n and m[my][mx]
            row.append(0 if dark else 255)
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag, body):
        c = struct.pack(">I", len(body)) + tag + body
        return c + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", full, full, 8, 0, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)
    return full


def make_solid_png(path, gray=16, size=16):
    """Einfarbiges Graustufen-PNG (als dunkler Fensterhintergrund)."""
    raw = b"".join(b"\x00" + bytes([gray]) * size for _ in range(size))

    def chunk(tag, body):
        c = struct.pack(">I", len(body)) + tag + body
        return c + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
