"""Font discovery and resolution shared by captions (libass) and overlays (Pillow).

Both renderers must use the SAME font file, so every FontFace carries the file path (for
Pillow and for copying into the job `fonts/` dir) and the name/bold flag libass needs to
select exactly that file."""
from __future__ import annotations

import json
import os
import struct
import sys
import threading
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .errors import ConfigError
from .models import stable_hash
from .paths import app_root, cache_dir

FONT_EXTS = {".ttf", ".otf", ".ttc", ".otc"}
RIBBI = ("regular", "bold", "italic", "bold italic")
BOLD_STYLES = ("black", "heavy", "extrabold", "extra bold", "ultrabold", "ultra bold", "ultra", "bold")
REGULAR_STYLES = ("regular", "normal", "book", "roman", "plain", "standard")
FALLBACK_FAMILIES = ("Arial", "Segoe UI", "Verdana")
_INDEX_VERSION = 4


@dataclass
class FontFace:
    family: str
    style: str
    path: str
    ass_name: str
    ass_bold: bool
    weight: int
    italic: bool = False
    full_name: str = ""
    postscript: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "FontFace":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})


# ---------------------------------------------------------------- sfnt table reading


@dataclass
class SfntInfo:
    names: dict  # name id -> str (Windows/English preferred)
    weight: int | None
    fs_selection: int | None
    mac_style: int | None
    symbol_only: bool
    has_latin: bool | None = None


def _decode_name(platform: int, encoding: int, raw: bytes) -> str | None:
    try:
        if platform in (0, 3):
            return raw.decode("utf-16-be", errors="replace")
        if platform == 1 and encoding == 0:
            return raw.decode("mac_roman", errors="replace")
    except Exception:
        return None
    return None


def read_sfnt_info(path: str | os.PathLike, index: int = 0) -> SfntInfo:
    """Minimal OpenType reader: name table (ids 1,2,4,6,16,17), OS/2 weight/fsSelection,
    head macStyle and whether the cmap is symbol-only. Raises ValueError on bad files."""
    with open(path, "rb") as f:
        head = f.read(12)
        if len(head) < 12:
            raise ValueError("arquivo de fonte curto demais")
        base = 0
        if head[:4] == b"ttcf":
            num = struct.unpack(">I", head[8:12])[0]
            if num < 1 or index >= num:
                raise ValueError("ttc sem fontes")
            f.seek(12 + 4 * index)
            base = struct.unpack(">I", f.read(4))[0]
            f.seek(base)
            head = f.read(12)
        if head[:4] not in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1"):
            raise ValueError("assinatura sfnt inválida")
        num_tables = struct.unpack(">H", head[4:6])[0]
        if not 0 < num_tables < 512:
            raise ValueError("tabela sfnt inválida")
        records = f.read(16 * num_tables)
        tables: dict[bytes, tuple[int, int]] = {}
        for i in range(num_tables):
            tag, _cs, off, length = struct.unpack(">4sIII", records[16 * i: 16 * i + 16])
            tables[tag] = (off, length)

        def read_table(tag: bytes, limit: int = 1 << 20) -> bytes | None:
            if tag not in tables:
                return None
            off, length = tables[tag]
            f.seek(off)
            return f.read(min(length, limit))

        names: dict[int, str] = {}
        name = read_table(b"name")
        if name and len(name) >= 6:
            _fmt, count, str_off = struct.unpack(">HHH", name[:6])
            best: dict[int, tuple[int, str]] = {}
            for i in range(count):
                rec = name[6 + 12 * i: 18 + 12 * i]
                if len(rec) < 12:
                    break
                pid, eid, lang, nid, length, off = struct.unpack(">HHHHHH", rec)
                if nid not in (1, 2, 4, 6, 16, 17):
                    continue
                raw = name[str_off + off: str_off + off + length]
                text = _decode_name(pid, eid, raw)
                if not text:
                    continue
                if pid == 3 and lang == 0x0409:
                    rank = 0
                elif pid == 3:
                    rank = 1
                elif pid == 1 and lang == 0:
                    rank = 2
                else:
                    rank = 3
                if nid not in best or rank < best[nid][0]:
                    best[nid] = (rank, text.strip("\x00").strip())
            names = {k: v for k, (_r, v) in best.items() if v}

        weight = fs_sel = None
        os2 = read_table(b"OS/2", 128)
        if os2 and len(os2) >= 64:
            weight = struct.unpack(">H", os2[4:6])[0]
            fs_sel = struct.unpack(">H", os2[62:64])[0]
        mac_style = None
        hd = read_table(b"head", 64)
        if hd and len(hd) >= 46:
            mac_style = struct.unpack(">H", hd[44:46])[0]

        symbol_only = False
        has_latin: bool | None = None
        cmap = read_table(b"cmap", 16 << 20)
        if cmap and len(cmap) >= 4:
            n = struct.unpack(">H", cmap[2:4])[0]
            subtables: dict[tuple[int, int], int] = {}
            for i in range(n):
                rec = cmap[4 + 8 * i: 12 + 8 * i]
                if len(rec) < 8:
                    break
                p, e, off = struct.unpack(">HHI", rec)
                subtables.setdefault((p, e), off)
            unicode_like = [k for k in subtables if k[0] == 0 or (k[0] == 3 and k[1] in (1, 10))]
            symbol_only = bool(subtables) and not unicode_like and (3, 0) in subtables
            for k in unicode_like:
                found = _cmap_has(cmap, subtables[k], 0x41)
                if found is not None:
                    has_latin = found or bool(has_latin)
                    if found:
                        break
    return SfntInfo(names, weight, fs_sel, mac_style, symbol_only, has_latin)


def _cmap_has(cmap: bytes, off: int, code: int) -> bool | None:
    try:
        fmt = struct.unpack(">H", cmap[off: off + 2])[0]
        if fmt == 4:
            seg2 = struct.unpack(">H", cmap[off + 6: off + 8])[0]
            segs = seg2 // 2
            ends = off + 14
            starts = ends + seg2 + 2
            deltas = starts + seg2
            ranges = deltas + seg2
            for i in range(segs):
                end = struct.unpack(">H", cmap[ends + 2 * i: ends + 2 * i + 2])[0]
                if end < code:
                    continue
                start = struct.unpack(">H", cmap[starts + 2 * i: starts + 2 * i + 2])[0]
                if start > code:
                    return False
                delta = struct.unpack(">h", cmap[deltas + 2 * i: deltas + 2 * i + 2])[0]
                ro_pos = ranges + 2 * i
                ro = struct.unpack(">H", cmap[ro_pos: ro_pos + 2])[0]
                if ro == 0:
                    return (code + delta) & 0xFFFF != 0
                gpos = ro_pos + ro + 2 * (code - start)
                g = struct.unpack(">H", cmap[gpos: gpos + 2])[0]
                return g != 0 and (g + delta) & 0xFFFF != 0
            return False
        if fmt == 12:
            ngroups = struct.unpack(">I", cmap[off + 12: off + 16])[0]
            for i in range(ngroups):
                s, e, g = struct.unpack(">III", cmap[off + 16 + 12 * i: off + 28 + 12 * i])
                if s <= code <= e:
                    return g + (code - s) != 0
            return False
    except struct.error:
        return None
    return None


def _norm_weight(w: int | None, style: str) -> int:
    if w and 1 <= w <= 9:
        w *= 100
    if w and 1 <= w <= 1000:
        return int(w)
    s = style.lower()
    if any(k in s for k in ("black", "heavy")):
        return 900
    if any(k in s for k in ("extrabold", "extra bold", "ultrabold", "ultra bold")):
        return 800
    if "semibold" in s or "semi bold" in s or "demibold" in s:
        return 600
    if "bold" in s:
        return 700
    if "medium" in s:
        return 500
    if "light" in s:
        return 300
    return 400


def heuristic_ass_name(family: str, style: str) -> str:
    return family if style.strip().lower() in RIBBI else f"{family} {style}".strip()


def make_face(path: str, family: str, style: str, info: SfntInfo | None) -> FontFace:
    names = info.names if info else {}
    style_l = style.lower()
    italic = "italic" in style_l or "oblique" in style_l
    if info and info.mac_style is not None:
        italic = italic or bool(info.mac_style & 2)
    weight = _norm_weight(info.weight if info else None, style)
    legacy_family = names.get(1, "")
    legacy_sub = names.get(2, "")
    if legacy_family:
        ass_name = legacy_family
        sub = legacy_sub.lower()
        if sub:
            ass_bold = "bold" in sub
        elif info and info.fs_selection is not None:
            ass_bold = bool(info.fs_selection & 0x20)
        else:
            ass_bold = style_l in ("bold", "bold italic")
    else:
        ass_name = heuristic_ass_name(family, style)
        ass_bold = style_l in ("bold", "bold italic")
    full = names.get(4, "") or f"{family} {style}".strip()
    return FontFace(
        family=family, style=style, path=path, ass_name=ass_name, ass_bold=ass_bold, weight=weight,
        italic=italic, full_name=full, postscript=names.get(6, ""),
    )


def scan_font_file(path: str) -> FontFace | None:
    from PIL import ImageFont

    try:
        family, style = ImageFont.truetype(path, 12).getname()
    except Exception:
        return None
    if not family:
        return None
    style = style or "Regular"
    try:
        info = read_sfnt_info(path)
    except (OSError, ValueError, struct.error):
        info = None
    if info and (info.symbol_only or info.has_latin is False) and "emoji" not in family.lower():
        return None
    return make_face(path, family, style, info)


# ---------------------------------------------------------------- index


def default_font_dirs() -> list[Path]:
    dirs: list[Path] = []
    if os.name == "nt":
        win = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
        dirs.append(Path(win) / "Fonts")
        local = os.environ.get("LOCALAPPDATA")
        if local:
            dirs.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
    elif sys.platform == "darwin":
        dirs += [Path("/System/Library/Fonts"), Path("/Library/Fonts"), Path.home() / "Library" / "Fonts"]
    else:
        dirs += [Path("/usr/share/fonts"), Path("/usr/local/share/fonts"), Path.home() / ".fonts",
                 Path.home() / ".local" / "share" / "fonts"]
    dirs.append(app_root() / "fonts")
    return dirs


def _list_font_files(dirs: list[Path]) -> tuple[list[str], list]:
    files: list[str] = []
    key_parts: list = []
    for d in dirs:
        if not d.is_dir():
            continue
        for root, subdirs, names in os.walk(d):
            subdirs.sort()
            try:
                key_parts.append([root, os.stat(root).st_mtime_ns])
            except OSError:
                continue
            for n in sorted(names):
                if Path(n).suffix.lower() in FONT_EXTS:
                    p = os.path.join(root, n)
                    files.append(p)
                    try:
                        key_parts.append([n, os.stat(p).st_size])
                    except OSError:
                        pass
    return files, key_parts


def _norm(s: str) -> str:
    return " ".join(s.lower().replace("-", " ").split())


class FontIndex:
    def __init__(self, dirs: list[Path] | None = None, *, use_cache: bool = True):
        self.dirs = [Path(d) for d in (dirs if dirs is not None else default_font_dirs())]
        self.faces: list[FontFace] = []
        self._load(use_cache)
        self._finalize()

    def _load(self, use_cache: bool) -> None:
        files, key_parts = _list_font_files(self.dirs)
        key = stable_hash({"v": _INDEX_VERSION, "dirs": [str(d) for d in self.dirs], "parts": key_parts}, 24)
        cache_file = cache_dir() / "fonts.json" if use_cache else None
        if cache_file is not None:
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
                if data.get("key") == key:
                    self.faces = [FontFace.from_dict(d) for d in data.get("faces", [])]
                    return
            except (OSError, ValueError, TypeError, KeyError):
                pass
        faces = []
        for p in files:
            face = scan_font_file(p)
            if face:
                faces.append(face)
        self.faces = faces
        if cache_file is not None:
            try:
                tmp = cache_file.with_suffix(".tmp")
                tmp.write_text(json.dumps({"key": key, "faces": [f.to_dict() for f in faces]}, ensure_ascii=False),
                               encoding="utf-8")
                os.replace(tmp, cache_file)
            except OSError:
                pass

    def _finalize(self) -> None:
        seen: set[str] = set()
        uniq = []
        for f in self.faces:
            k = f.path.lower()
            if k not in seen:
                seen.add(k)
                uniq.append(f)
        self.faces = uniq
        # When several faces share a legacy family with the same bold/italic class but different
        # weights, libass would pick by weight; select those by full name (exact match) instead.
        groups: dict[tuple, list[FontFace]] = {}
        for f in self.faces:
            groups.setdefault((_norm(f.ass_name), f.ass_bold, f.italic), []).append(f)
        for members in groups.values():
            if len({m.weight for m in members}) > 1:
                for m in members:
                    if m.full_name and _norm(m.full_name) != _norm(m.ass_name):
                        m.ass_name = m.full_name
        self._by_family: dict[str, list[FontFace]] = {}
        self._by_legacy: dict[str, list[FontFace]] = {}
        self._by_full: dict[str, FontFace] = {}
        for f in self.faces:
            self._by_family.setdefault(_norm(f.family), []).append(f)
            self._by_legacy.setdefault(_norm(f.ass_name), []).append(f)
            for n in (f.full_name, f"{f.family} {f.style}", f.postscript):
                if n:
                    self._by_full.setdefault(_norm(n), f)

    def families(self) -> list[str]:
        return sorted({f.family for f in self.faces}, key=lambda s: s.casefold())

    @staticmethod
    def _pick(faces: list[FontFace], bold: bool) -> FontFace:
        upright = [f for f in faces if not f.italic] or faces
        if bold:
            heavy = [f for f in upright if f.weight >= 700 or f.style.lower() in BOLD_STYLES]
            if heavy:
                return max(heavy, key=lambda f: (f.weight, f.style.lower() != "bold"))
        regular = [f for f in upright if f.style.lower() in REGULAR_STYLES]
        if regular:
            return min(regular, key=lambda f: abs(f.weight - 400))
        return min(upright, key=lambda f: (abs(f.weight - 400), f.weight))

    def resolve(self, family: str, bold: bool = True) -> FontFace | None:
        if not family or not family.strip():
            return None
        key = _norm(family)
        if key in self._by_family:
            return self._pick(self._by_family[key], bold)
        if key in self._by_legacy:
            return self._pick(self._by_legacy[key], bold)
        return self._by_full.get(key)

    def resolve_first(self, candidates: list[str], bold: bool = True) -> FontFace:
        for name in list(candidates or []) + list(FALLBACK_FAMILIES):
            face = self.resolve(name, bold)
            if face:
                return face
        if not self.faces:
            raise ConfigError("Nenhuma fonte foi encontrada no sistema.", code="no_fonts")
        return self._pick(self.faces, bold)

    def resolve_italic(self, family: str, bold: bool = False) -> FontFace | None:
        """The real italic/oblique face of a family (None when the family has no italic file: callers then fall
        back to another family, or let libass slant the upright face)."""
        if not family or not family.strip():
            return None
        key = _norm(family)
        faces = [f for f in self._by_family.get(key, []) + self._by_legacy.get(key, []) if f.italic]
        if not faces:
            full = self._by_full.get(key)
            if full is None:
                return None
            if full.italic:
                return full
            faces = [f for f in self._by_legacy.get(_norm(full.ass_name), []) if f.italic]
            if not faces:
                return None
        target = 700 if bold else 400
        return min(faces, key=lambda f: (abs(f.weight - target), f.weight, f.path.lower()))

    def resolve_first_italic(self, candidates: list[str], bold: bool = False) -> FontFace | None:
        for name in candidates or []:
            face = self.resolve_italic(name, bold)
            if face:
                return face
        return None

    def emoji_font(self) -> str | None:
        for f in self.faces:
            if Path(f.path).name.lower() == "seguiemj.ttf":
                return f.path
        for f in self.faces:
            if "emoji" in f.family.lower():
                return f.path
        return None


_index: FontIndex | None = None
_index_lock = threading.Lock()


def get_font_index() -> FontIndex:
    global _index
    if _index is None:
        with _index_lock:
            if _index is None:
                _index = FontIndex()
    return _index


def reset_font_index() -> None:
    global _index
    with _index_lock:
        _index = None
