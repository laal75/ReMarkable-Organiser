"""Minimal reader for reMarkable v6 .rm page files: pulls out pen strokes and
typed text so a page can be drawn as an image. Read-only; never writes .rm files.

Format notes (v6): a 43-byte header, then blocks of
  u32 length, u8 unknown, u8 min_version, u8 current_version, u8 block_type, data.
Inside a block, values are tagged: varuint (index << 4 | kind), where kind is
  1 = u8, 4 = u32/f32, 8 = f64/u64, 0xC = length-prefixed sub-block, 0xF = CrdtId.
"""
import struct

HEADER = b"reMarkable .lines file, version=6"
HEADER_LEN = 43

BLOCK_LINE = 0x05
BLOCK_ROOT_TEXT = 0x07


class Reader:
    def __init__(self, data, pos=0, end=None):
        self.d = data
        self.p = pos
        self.end = len(data) if end is None else end

    def left(self):
        return self.end - self.p

    def u8(self):
        v = self.d[self.p]
        self.p += 1
        return v

    def u16(self):
        v = struct.unpack_from("<H", self.d, self.p)[0]
        self.p += 2
        return v

    def u32(self):
        v = struct.unpack_from("<I", self.d, self.p)[0]
        self.p += 4
        return v

    def f32(self):
        v = struct.unpack_from("<f", self.d, self.p)[0]
        self.p += 4
        return v

    def f64(self):
        v = struct.unpack_from("<d", self.d, self.p)[0]
        self.p += 8
        return v

    def varuint(self):
        shift = 0
        out = 0
        while True:
            b = self.u8()
            out |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                return out

    def crdt_id(self):
        return (self.u8(), self.varuint())

    def peek_tag(self):
        if self.left() <= 0:
            return None
        save = self.p
        try:
            t = self.varuint()
        except IndexError:
            t = None
        self.p = save
        return None if t is None else (t >> 4, t & 0xF)

    def tag(self, index, kind):
        t = self.varuint()
        if (t >> 4, t & 0xF) != (index, kind):
            raise ValueError(f"expected tag {index}/{kind:x}, got {t >> 4}/{t & 0xF:x}")

    def has(self, index, kind):
        return self.peek_tag() == (index, kind)

    def skip_value(self, kind):
        if kind == 0x1:
            self.p += 1
        elif kind == 0x4:
            self.p += 4
        elif kind == 0x8:
            self.p += 8
        elif kind == 0xC:
            n = self.u32()
            self.p += n
        elif kind == 0xF:
            self.crdt_id()
        else:
            raise ValueError(f"unknown tag kind {kind:x}")


def _read_line(r, version):
    """Line item body (inside sub-block 6, after the item-type byte)."""
    r.tag(1, 0x4)
    tool = r.u32()
    r.tag(2, 0x4)
    color = r.u32()
    r.tag(3, 0x8)
    thickness = r.f64()
    r.tag(4, 0x4)
    r.f32()  # starting length
    r.tag(5, 0xC)
    n = r.u32()
    pts_end = r.p + n
    size = 14 if version >= 2 else 24
    points = []
    while r.p + size <= pts_end:
        if size == 14:
            x, y = struct.unpack_from("<ff", r.d, r.p)
            w = struct.unpack_from("<H", r.d, r.p + 10)[0] / 4.0
        else:
            x, y, _speed, _dir, w, _pres = struct.unpack_from("<ffffff", r.d, r.p)
        points.append((x, y, w))
        r.p += size
    r.p = pts_end
    return {"tool": tool, "color": color, "thickness": thickness, "points": points}


def _parse_line_block(data, start, end, version):
    r = Reader(data, start, end)
    r.tag(1, 0xF); r.crdt_id()  # parent
    r.tag(2, 0xF); r.crdt_id()  # item id
    r.tag(3, 0xF); r.crdt_id()  # left
    r.tag(4, 0xF); r.crdt_id()  # right
    r.tag(5, 0x4); deleted = r.u32()
    if deleted or not r.has(6, 0xC):
        return None
    r.tag(6, 0xC)
    sub_len = r.u32()
    sub_end = r.p + sub_len
    item_type = r.u8()
    if item_type != 3:  # 3 = line
        return None
    r.end = sub_end
    return _read_line(r, version)


def _parse_root_text(data, start, end):
    """Typed text on the page. Returns the text pieces in stored order (good
    enough for reading; exact CRDT ordering is not rebuilt)."""
    r = Reader(data, start, end)
    pieces = []
    try:
        r.tag(1, 0xF); r.crdt_id()
        r.tag(2, 0xC); r.u32()           # text block
        r.tag(1, 0xC); r.u32()           # text items
        r.tag(1, 0xC); r.u32()
        count = r.varuint()
        for _ in range(count):
            r.tag(0, 0xC)
            n = r.u32()
            item_end = r.p + n
            r.tag(2, 0xF); r.crdt_id()
            r.tag(3, 0xF); r.crdt_id()
            r.tag(4, 0xF); r.crdt_id()
            r.tag(5, 0x4); deleted = r.u32()
            if r.has(6, 0xC):
                r.tag(6, 0xC)
                r.u32()
                slen = r.varuint()
                is_ascii = r.u8()
                s = bytes(r.d[r.p:r.p + slen]).decode("utf-8", "replace")
                r.p += slen
                if not deleted and s:
                    pieces.append(s)
            r.p = item_end
    except (ValueError, IndexError, struct.error):
        pass
    return "".join(pieces)


HEADER_V5 = b"reMarkable .lines file, version=5"


def _read_v5(data):
    """Older pages: layers -> lines -> points of six f32 each."""
    strokes = []
    r = Reader(data, HEADER_LEN)
    try:
        for _ in range(r.u32()):  # layers
            for _ in range(r.u32()):  # lines
                tool = r.u32()
                color = r.u32()
                r.u32()
                thickness = r.f32()
                r.u32()  # v5-only field
                n = r.u32()
                pts = []
                for _ in range(n):
                    x, y, _s, _d, w, _p = struct.unpack_from("<ffffff", data, r.p)
                    r.p += 24
                    pts.append((x, y, w))
                if pts:
                    strokes.append({"tool": tool, "color": color, "thickness": thickness, "points": pts})
    except (IndexError, struct.error):
        pass
    return {"strokes": strokes, "text": ""}


def read_page(path):
    """Returns {"strokes": [...], "text": str}. Reads v5 and v6 pages."""
    data = open(path, "rb").read()
    if data.startswith(HEADER_V5):
        return _read_v5(data)
    if not data.startswith(HEADER):
        raise ValueError("not a v5/v6 .rm file")
    strokes = []
    texts = []
    p = HEADER_LEN
    while p + 8 <= len(data):
        length, _unk, _minv, curv, btype = struct.unpack_from("<IBBBB", data, p)
        start = p + 8
        end = start + length
        if end > len(data):
            break
        try:
            if btype == BLOCK_LINE:
                s = _parse_line_block(data, start, end, curv)
                if s and s["points"]:
                    strokes.append(s)
            elif btype == BLOCK_ROOT_TEXT:
                t = _parse_root_text(data, start, end)
                if t.strip():
                    texts.append(t)
        except (ValueError, IndexError, struct.error):
            pass  # skip a block we can't read rather than lose the page
        p = end
    return {"strokes": strokes, "text": "\n".join(texts)}


# Tools that should not be drawn as ink when reading the page.
ERASER_TOOLS = {6, 8, 0x0C}
HIGHLIGHTER_TOOLS = {5, 18}


def render(page, max_width=1000, band_height=None, max_bands=None):
    """Draw strokes to one or more greyscale PIL images, cropped to the ink.
    Tall pages (scroll mode) are cut into bands of `band_height` page units."""
    from PIL import Image, ImageDraw

    strokes = [s for s in page["strokes"] if s["tool"] not in ERASER_TOOLS]
    if not strokes:
        return []
    xs = [p[0] for s in strokes for p in s["points"]]
    ys = [p[1] for s in strokes for p in s["points"]]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    pad = 20
    x0 -= pad; y0 -= pad; x1 += pad; y1 += pad
    width_units = max(x1 - x0, 400)
    scale = min(1.0, max_width / width_units)
    band = band_height or (y1 - y0 + 1)
    images = []
    top = y0
    while top < y1 and (max_bands is None or len(images) < max_bands):
        bottom = min(top + band, y1)
        W = int(width_units * scale) + 1
        H = int((bottom - top) * scale) + 1
        img = Image.new("L", (W, H), 255)
        dr = ImageDraw.Draw(img)
        drawn = 0
        for s in strokes:
            pts = s["points"]
            if pts[-1][1] < top - 50 and pts[0][1] < top - 50:
                continue
            if pts[0][1] > bottom + 50 and pts[-1][1] > bottom + 50:
                continue
            shade = 170 if s["tool"] in HIGHLIGHTER_TOOLS else 0
            w = max(1, int(max(p[2] for p in pts[:8]) * scale * 0.8)) if shade == 0 else max(2, int(20 * scale))
            xy = [((p[0] - x0) * scale, (p[1] - top) * scale) for p in pts]
            if len(xy) == 1:
                xy = xy * 2
            dr.line(xy, fill=shade, width=min(w, 12))
            drawn += 1
        if drawn:
            images.append(img)
        top = bottom
    return images
