"""Shared data model. Settings are plain dataclasses that round-trip through JSON
(`to_dict` / `from_dict`). `from_dict` merges onto defaults, ignores unknown keys and
clamps values, so old profiles and partial UI patches are always safe to load."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------- enumerations

ORIENTATIONS = ("vertical", "horizontal")
FIT_MODES = ("blur", "pad", "crop")
RESOLUTIONS = ("1080p", "720p")
NOISE_STRENGTHS = ("light", "medium", "strong")
CASES = ("upper", "lower", "title", "none")
HIGHLIGHT_MODES = ("", "active", "every3", "none")
SAFE_ZONE_PLATFORMS = ("tiktok", "instagram", "facebook", "off")
DURATION_MODES = ("entire", "first", "custom")
ARROW_MODES = ("entire", "first", "last", "custom")
# the CTA balloon look: pill (like the GIF), box (square card + triangle), bubble (speech bubble), outline
ARROW_STYLES = ("pill", "box", "bubble", "outline")
LANGUAGE_RE = re.compile(r"auto|[a-z]{2,3}(-[A-Za-z]{2})?")
MAX_ARROW_RANGES = 20
CUT_PRESETS = ("aggressive", "medium", "conservative", "custom", "off")
TRANSITIONS = ("cut", "dissolve", "flash", "slideleft", "slideright", "slideup", "zoomin", "zoomout", "hblur")
ENCODERS = ("auto", "libx264", "h264_amf", "h264_nvenc", "h264_qsv", "h264_mf")
QUALITIES = ("standard", "high", "max")
ENGINES = ("whisper", "assemblyai")
WHISPER_MODELS = ("auto", "tiny", "base", "small", "medium", "large-v3-turbo")

_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")
# where the author's own capcut-mcp lives (source checkouts on that PC only: an installed AutoClip never looks here)
CAPCUT_MCP_DEFAULT = r"C:\FALCS-CONTENT-OS\video-editor\tools\capcut-mcp\.venv\Scripts\capcut-mcp.exe"
CAPCUT_MCP_ENV = "AUTOCLIP_CAPCUT_MCP"


def is_installed_build() -> bool:
    """True in the packaged app (PyInstaller): the copy other people install."""
    return bool(getattr(sys, "frozen", False))


def default_capcut_mcp_path() -> str:
    """capcut-mcp.exe from AUTOCLIP_CAPCUT_MCP; in a source checkout also its usual place on the author's PC.
    "" otherwise (the integration then says it is unavailable)."""
    env = (os.environ.get(CAPCUT_MCP_ENV) or "").strip()
    candidates = [env] if env else []
    if not is_installed_build():
        candidates.append(CAPCUT_MCP_DEFAULT)
    for cand in candidates:
        try:
            if cand and Path(cand).is_file():
                return cand
        except OSError:
            continue
    return ""


def default_capcut_auto() -> bool:
    """"Prepare a CapCut project after each video" writes into the person's CapCut: on by default only where it was
    set up (a source checkout); an installed copy starts with it off (the person turns it on in Settings)."""
    return not is_installed_build()


def _color(v: Any, default: str, allow_empty: bool = False) -> str:
    # A missing key (None) keeps the default; only an explicit "" / "none" means "no colour".
    if allow_empty and (v == "" or v == "none"):
        return ""
    if isinstance(v, str) and _HEX.match(v):
        return v.upper()
    return default


def _choice(v: Any, options: tuple, default: str) -> str:
    return v if v in options else default


def _num(v: Any, lo: float, hi: float, default: float) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x:  # NaN
        return default
    return max(lo, min(hi, x))


def _int(v: Any, lo: int, hi: int, default: int) -> int:
    return int(round(_num(v, lo, hi, default)))


def _bool(v: Any, default: bool) -> bool:
    return v if isinstance(v, bool) else default


def _str(v: Any, default: str = "", max_len: int = 4000) -> str:
    return v[:max_len] if isinstance(v, str) else default


# ---------------------------------------------------------------- geometry


@dataclass
class Box:
    """Normalized placement on the output canvas: (x, y) is the box CENTER in 0..1 of
    canvas width/height, w is the box width as a fraction of canvas width (used for line
    wrapping), scale multiplies the element's base size."""

    x: float = 0.5
    y: float = 0.5
    w: float = 0.8
    scale: float = 1.0

    @classmethod
    def from_dict(cls, d: Any, default: "Box") -> "Box":
        d = d if isinstance(d, dict) else {}
        return cls(
            x=_num(d.get("x"), 0.0, 1.0, default.x),
            y=_num(d.get("y"), 0.0, 1.0, default.y),
            w=_num(d.get("w"), 0.1, 1.0, default.w),
            scale=_num(d.get("scale"), 0.3, 3.0, default.scale),
        )


# ---------------------------------------------------------------- settings sections


@dataclass
class FormatSettings:
    orientation: str = "vertical"
    fit_mode: str = "blur"
    pad_color: str = "#000000"
    resolution: str = "1080p"
    fps: int = 30

    @classmethod
    def from_dict(cls, d: dict) -> "FormatSettings":
        x = cls()
        return cls(
            orientation=_choice(d.get("orientation"), ORIENTATIONS, x.orientation),
            fit_mode=_choice(d.get("fit_mode"), FIT_MODES, x.fit_mode),
            pad_color=_color(d.get("pad_color"), x.pad_color),
            resolution=_choice(d.get("resolution"), RESOLUTIONS, x.resolution),
            fps=_int(d.get("fps"), 24, 60, x.fps),
        )


@dataclass
class AudioSettings:
    language: str = "pt"
    noise_reduction: bool = True
    noise_strength: str = "medium"
    normalize_loudness: bool = True

    @classmethod
    def from_dict(cls, d: dict) -> "AudioSettings":
        x = cls()
        lang = d.get("language")
        lang = lang if isinstance(lang, str) and re.fullmatch(r"auto|[a-z]{2,3}(-[A-Za-z]{2})?", lang) else x.language
        return cls(
            language=lang,
            noise_reduction=_bool(d.get("noise_reduction"), x.noise_reduction),
            noise_strength=_choice(d.get("noise_strength"), NOISE_STRENGTHS, x.noise_strength),
            normalize_loudness=_bool(d.get("normalize_loudness"), x.normalize_loudness),
        )


@dataclass
class CaptionSettings:
    enabled: bool = True
    style: str = "tiktok"
    font: str = ""  # family name; "" = style default
    text_color: str = "#FFFFFF"
    highlight_color: str = "#FFE500"
    highlight_mode: str = ""  # "" = style default
    stroke: int = 5  # outline px at 1080-px reference width, 0..15
    stroke_color: str = "#000000"
    size: float = 1.0  # multiplier of the style's base size
    case: str = "upper"
    max_words: int = 0  # 0 = style default
    # y .62 keeps the default caption clear of the default TikTok-Shop arrow (y .735) and w .72 keeps it out of
    # the TikTok right button column (x >= .865): default settings give no overlap and no safe-zone warning
    position: Box = field(default_factory=lambda: Box(0.5, 0.62, 0.72, 1.0))
    safe_zone: str = "tiktok"
    # ---- styles with emphasis (editorial) / word reveal ("lines" styles). The defaults keep each style's own look.
    emphasis_font: str = ""  # family of the emphasized words (its italic face); "" = style default
    emphasis_words: list = field(default_factory=list)  # words always shown in the emphasis font (case/punct-insensitive)
    emphasis_auto: bool = True  # automatic choice of salient words; False = only emphasis_words
    reveal_ms: int = 0  # fade-in of every word in ms; 0 = style default (30..600 otherwise)
    one_word: bool = False  # only the current word on screen (replaced word by word)

    @classmethod
    def from_dict(cls, d: dict) -> "CaptionSettings":
        x = cls()
        style = d.get("style")
        style = style if isinstance(style, str) and re.fullmatch(r"[a-z0-9_]{1,32}", style) else x.style
        return cls(
            enabled=_bool(d.get("enabled"), x.enabled),
            style=style,
            font=_str(d.get("font"), x.font, 120),
            text_color=_color(d.get("text_color"), x.text_color),
            highlight_color=_color(d.get("highlight_color"), x.highlight_color),
            highlight_mode=_choice(d.get("highlight_mode"), HIGHLIGHT_MODES, x.highlight_mode),
            stroke=_int(d.get("stroke"), 0, 15, x.stroke),
            stroke_color=_color(d.get("stroke_color"), x.stroke_color),
            size=_num(d.get("size"), 0.4, 2.0, x.size),
            case=_choice(d.get("case"), CASES, x.case),
            max_words=_int(d.get("max_words"), 0, 12, x.max_words),
            position=Box.from_dict(d.get("position"), x.position),
            safe_zone=_choice(d.get("safe_zone"), SAFE_ZONE_PLATFORMS, x.safe_zone),
            emphasis_font=_str(d.get("emphasis_font"), x.emphasis_font, 120).strip(),
            emphasis_words=_word_list(d.get("emphasis_words"), x.emphasis_words),
            emphasis_auto=_bool(d.get("emphasis_auto"), x.emphasis_auto),
            reveal_ms=_reveal_ms(d.get("reveal_ms"), x.reveal_ms),
            one_word=_bool(d.get("one_word"), x.one_word),
        )


MAX_EMPHASIS_WORDS = 100
MAX_EMPHASIS_WORD_LEN = 40
REVEAL_MS_MIN, REVEAL_MS_MAX = 30, 600


def _word_list(v: Any, default: list) -> list:
    """A list of words/short phrases, or one comma/semicolon/newline separated string. Entries are trimmed (inner
    whitespace collapsed), case-insensitive duplicates dropped, each at most 40 characters, at most 100 entries."""
    if isinstance(v, str):
        items: list = re.split(r"[,;\n\r]+", v)
    elif isinstance(v, (list, tuple)):
        items = [x for x in v if isinstance(x, str)]
    else:
        return list(default)
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        w = " ".join(it.split())[:MAX_EMPHASIS_WORD_LEN].strip()
        if not w or w.casefold() in seen:
            continue
        seen.add(w.casefold())
        out.append(w)
        if len(out) >= MAX_EMPHASIS_WORDS:
            break
    return out


def _reveal_ms(v: Any, default: int) -> int:
    """0 = the style's own fade; anything else is clamped to 30..600 ms."""
    if isinstance(v, bool):
        return default
    x = _int(v, 0, REVEAL_MS_MAX, default)
    return 0 if x <= 0 else max(REVEAL_MS_MIN, x)


@dataclass
class HeadlineSettings:
    enabled: bool = False
    text: str = ""
    text_color: str = "#000000"
    bg_color: str = "#FFFFFF"  # "" = no background (text gets an outline instead)
    font: str = ""
    size: float = 1.0
    position: Box = field(default_factory=lambda: Box(0.5, 0.16, 0.86, 1.0))
    duration_mode: str = "entire"
    first_seconds: float = 3.0
    custom_start: float = 0.0
    custom_end: float = 5.0

    @classmethod
    def from_dict(cls, d: dict) -> "HeadlineSettings":
        x = cls()
        return cls(
            enabled=_bool(d.get("enabled"), x.enabled),
            text=_str(d.get("text"), x.text, 500),
            text_color=_color(d.get("text_color"), x.text_color),
            bg_color=_color(d.get("bg_color"), x.bg_color, allow_empty=True),
            font=_str(d.get("font"), x.font, 120),
            size=_num(d.get("size"), 0.4, 2.5, x.size),
            position=Box.from_dict(d.get("position"), x.position),
            duration_mode=_choice(d.get("duration_mode"), DURATION_MODES, x.duration_mode),
            first_seconds=_num(d.get("first_seconds"), 0.5, 600, x.first_seconds),
            custom_start=_num(d.get("custom_start"), 0, 36000, x.custom_start),
            custom_end=_num(d.get("custom_end"), 0, 36000, x.custom_end),
        )


@dataclass
class CutSettings:
    preset: str = "medium"
    # Only used when preset == "custom"; presets resolve through vad.resolve_cut_params().
    vad_threshold: float = 0.5
    min_silence_ms: int = 500
    speech_pad_ms: int = 200
    min_segment_ms: int = 150
    keep_unmatched_speech: bool = False  # keep VAD speech that has no transcribed words
    # a pause that shows a card with text or a still image is not removed (takecut.scenes); manual protection
    # (FolderItem.preserve) works with this off too
    preserve_visual: bool = True

    @classmethod
    def from_dict(cls, d: dict) -> "CutSettings":
        x = cls()
        return cls(
            preset=_choice(d.get("preset"), CUT_PRESETS, x.preset),
            vad_threshold=_num(d.get("vad_threshold"), 0.1, 0.95, x.vad_threshold),
            min_silence_ms=_int(d.get("min_silence_ms"), 100, 5000, x.min_silence_ms),
            speech_pad_ms=_int(d.get("speech_pad_ms"), 0, 1000, x.speech_pad_ms),
            min_segment_ms=_int(d.get("min_segment_ms"), 0, 2000, x.min_segment_ms),
            keep_unmatched_speech=_bool(d.get("keep_unmatched_speech"), x.keep_unmatched_speech),
            preserve_visual=_bool(d.get("preserve_visual"), x.preserve_visual),
        )


@dataclass
class TransitionSettings:
    order: list = field(default_factory=lambda: ["dissolve"])  # rotation order across joins
    duration: float = 0.35

    @classmethod
    def from_dict(cls, d: dict) -> "TransitionSettings":
        x = cls()
        order = d.get("order")
        if isinstance(order, list):
            order = [t for t in order if t in TRANSITIONS][:len(TRANSITIONS)]
        else:
            order = list(x.order)
        return cls(order=order or ["cut"], duration=_num(d.get("duration"), 0.1, 1.5, x.duration))


@dataclass
class ArrowSettings:
    """Timing: entire video, first N s, last N s (default, CTA at the end) or custom [start, end] ranges.
    position.w is a fraction of the canvas SHORT side so the arrow has the same size in 9:16 and 16:9."""

    enabled: bool = False
    mode: str = "last"
    first_seconds: float = 4.0
    last_seconds: float = 10.0
    custom_ranges: list = field(default_factory=list)  # [[start, end], ...] seconds of the final video
    color: str = "#E2241B"
    # the pulsing CTA badge's text ("COMMENT YES"); empty = only the arrow
    label: str = "COMMENT YES"
    style: str = "pill"
    pulse_speed: float = 1.5  # pulses per second
    # centred (x .5, y .75), where the user placed it; the arrow's visible ink ends just above the TikTok description zone (y .80) it points at
    position: Box = field(default_factory=lambda: Box(0.5, 0.75, 0.16, 1.0))

    @classmethod
    def from_dict(cls, d: dict) -> "ArrowSettings":
        x = cls()
        raw = d.get("custom_ranges")
        try:
            ranges = parse_time_ranges(raw) if raw is not None else []
        except ValueError:
            ranges = []
        return cls(
            enabled=_bool(d.get("enabled"), x.enabled),
            mode=_choice(d.get("mode"), ARROW_MODES, x.mode),
            first_seconds=_num(d.get("first_seconds"), 0.5, 600, x.first_seconds),
            last_seconds=_num(d.get("last_seconds"), 0.5, 600, x.last_seconds),
            custom_ranges=ranges,
            color=_color(d.get("color"), x.color),
            label=_str(d.get("label"), x.label, 40).strip(),
            style=_choice(d.get("style"), ARROW_STYLES, x.style),
            pulse_speed=_num(d.get("pulse_speed"), 0.3, 4.0, x.pulse_speed),
            position=Box.from_dict(d.get("position"), x.position),
        )


def parse_time_ranges(value: Any) -> list:
    """Accept "5-10, 25-30" or [[5, 10], [25, 30]] / [{"start":5,"end":10}]. Returns sorted, merged
    [[start, end], ...] rounded to ms. Raises ValueError (pt-BR message) on malformed input."""
    pairs: list[tuple[float, float]] = []
    if value is None or value == "":
        return []
    if isinstance(value, str):
        for part in re.split(r"[;,]", value):
            part = part.strip()
            if not part:
                continue
            m = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*(?:-|–|—|a|até)\s*(\d+(?:[.,]\d+)?)", part)
            if not m:
                raise ValueError(f'Intervalo inválido: "{part}". Use início-fim em segundos, ex.: 5-10, 25-30.')
            pairs.append((float(m.group(1).replace(",", ".")), float(m.group(2).replace(",", "."))))
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, dict):
                s, e = item.get("start"), item.get("end")
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                s, e = item
            else:
                raise ValueError("Cada intervalo precisa ter início e fim.")
            if isinstance(s, bool) or isinstance(e, bool):
                raise ValueError("Início e fim precisam ser números.")
            try:
                pairs.append((float(s), float(e)))
            except (TypeError, ValueError):
                raise ValueError("Início e fim precisam ser números.") from None
    else:
        raise ValueError("Formato de intervalos não reconhecido.")
    out: list[list[float]] = []
    for s, e in sorted(pairs):
        if not (s == s and e == e) or s < 0 or e > 36000:
            raise ValueError("Os intervalos precisam estar entre 0 e 36000 s.")
        if e <= s:
            raise ValueError(f"O fim precisa ser maior que o início ({s:g}-{e:g}).")
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], round(e, 3))
        else:
            out.append([round(s, 3), round(e, 3)])
    if len(out) > MAX_ARROW_RANGES:
        raise ValueError(f"No máximo {MAX_ARROW_RANGES} intervalos.")
    return out


@dataclass
class ExportSettings:
    speed: float = 1.0
    encoder: str = "auto"
    quality: str = "high"

    @classmethod
    def from_dict(cls, d: dict) -> "ExportSettings":
        x = cls()
        return cls(
            speed=round(_num(d.get("speed"), 1.0, 2.0, x.speed), 3),
            encoder=_choice(d.get("encoder"), ENCODERS, x.encoder),
            quality=_choice(d.get("quality"), QUALITIES, x.quality),
        )


SECTIONS = {
    "format": FormatSettings,
    "audio": AudioSettings,
    "captions": CaptionSettings,
    "headline": HeadlineSettings,
    "cut": CutSettings,
    "transitions": TransitionSettings,
    "arrow": ArrowSettings,
    "export": ExportSettings,
}


@dataclass
class Settings:
    """Render settings. This is what a profile ("per avatar") stores."""

    schema_version: int = 1
    format: FormatSettings = field(default_factory=FormatSettings)
    audio: AudioSettings = field(default_factory=AudioSettings)
    captions: CaptionSettings = field(default_factory=CaptionSettings)
    headline: HeadlineSettings = field(default_factory=HeadlineSettings)
    cut: CutSettings = field(default_factory=CutSettings)
    transitions: TransitionSettings = field(default_factory=TransitionSettings)
    arrow: ArrowSettings = field(default_factory=ArrowSettings)
    export: ExportSettings = field(default_factory=ExportSettings)

    @classmethod
    def from_dict(cls, d: Any) -> "Settings":
        d = d if isinstance(d, dict) else {}
        kw = {}
        for name, klass in SECTIONS.items():
            sec = d.get(name)
            kw[name] = klass.from_dict(sec if isinstance(sec, dict) else {})
        return cls(**kw)

    def to_dict(self) -> dict:
        return asdict(self)

    def merged(self, patch: dict) -> "Settings":
        return Settings.from_dict(deep_merge(self.to_dict(), patch or {}))

    def copy(self) -> "Settings":
        return copy.deepcopy(self)


@dataclass
class AppConfig:
    """Machine/user-level preferences that are NOT part of a profile."""

    schema_version: int = 1
    ui_language: str = "pt-BR"
    engine: str = "whisper"
    whisper_model: str = "auto"
    fallback_to_local: bool = True
    network_timeout_s: int = 60
    network_max_retries: int = 4
    output_dir: str = ""  # "" = paths.default_output_dir()
    ffmpeg_path: str = ""  # "" = auto-detect
    deepfilter_path: str = ""  # optional external DeepFilterNet CLI
    max_parallel_jobs: int = 0  # 0 = auto
    max_ffmpeg_workers: int = 0  # 0 = auto
    keep_cache: bool = True
    play_done_sound: bool = True
    last_profile: str = ""
    word_alignment: bool = True  # re-time Whisper words with the acoustic aligner (align.py)
    backend_idle_minutes: int = 30  # headless backend exits after this long without requests or jobs
    mcp_allowed_roots: list = field(default_factory=list)  # folders MCP may touch; [] = the user's home
    capcut_auto: bool = field(default_factory=default_capcut_auto)  # editable CapCut project after each job (optional)
    capcut_mcp_path: str = field(default_factory=default_capcut_mcp_path)  # capcut-mcp.exe; "" = the default path
    capcut_template: str = ""  # name of a BLANK CapCut draft to clone; "" = newest draft with duration 0
    # AutoClip transition id -> exact CapCut transition name (or resource id) to use in the CapCut project; ids left
    # out use the built-in candidate names (takecut.capcut.TRANSITION_CANDIDATES)
    capcut_transition_map: dict = field(default_factory=dict)

    @staticmethod
    def _transition_map(v: Any) -> dict:
        """{transition id: CapCut name}: known non-cut ids only, names trimmed (<= 120 chars), empty names dropped."""
        if not isinstance(v, dict):
            return {}
        out = {}
        for k, name in v.items():
            if k in TRANSITIONS and k != "cut" and isinstance(name, str) and name.strip():
                out[k] = " ".join(name.split())[:120]
        return out

    @classmethod
    def from_dict(cls, d: Any) -> "AppConfig":
        d = d if isinstance(d, dict) else {}
        x = cls()
        return cls(
            ui_language=_choice(d.get("ui_language"), ("pt-BR", "en"), x.ui_language),
            engine=_choice(d.get("engine"), ENGINES, x.engine),
            whisper_model=_choice(d.get("whisper_model"), WHISPER_MODELS, x.whisper_model),
            fallback_to_local=_bool(d.get("fallback_to_local"), x.fallback_to_local),
            network_timeout_s=_int(d.get("network_timeout_s"), 5, 600, x.network_timeout_s),
            network_max_retries=_int(d.get("network_max_retries"), 0, 10, x.network_max_retries),
            output_dir=_str(d.get("output_dir"), x.output_dir, 1000),
            ffmpeg_path=_str(d.get("ffmpeg_path"), x.ffmpeg_path, 1000),
            deepfilter_path=_str(d.get("deepfilter_path"), x.deepfilter_path, 1000),
            max_parallel_jobs=_int(d.get("max_parallel_jobs"), 0, 8, x.max_parallel_jobs),
            max_ffmpeg_workers=_int(d.get("max_ffmpeg_workers"), 0, 16, x.max_ffmpeg_workers),
            keep_cache=_bool(d.get("keep_cache"), x.keep_cache),
            play_done_sound=_bool(d.get("play_done_sound"), x.play_done_sound),
            last_profile=_str(d.get("last_profile"), x.last_profile, 120),
            word_alignment=_bool(d.get("word_alignment"), x.word_alignment),
            backend_idle_minutes=_int(d.get("backend_idle_minutes"), 1, 1440, x.backend_idle_minutes),
            mcp_allowed_roots=[r[:1000] for r in d.get("mcp_allowed_roots", []) if isinstance(r, str) and r.strip()][:50]
            if isinstance(d.get("mcp_allowed_roots"), list) else list(x.mcp_allowed_roots),
            capcut_auto=_bool(d.get("capcut_auto"), x.capcut_auto),
            capcut_mcp_path=_str(d.get("capcut_mcp_path"), x.capcut_mcp_path, 1000).strip(),
            capcut_template=_str(d.get("capcut_template"), x.capcut_template, 200).strip(),
            capcut_transition_map=cls._transition_map(d.get("capcut_transition_map")),
        )

    def to_dict(self) -> dict:
        return asdict(self)

    def merged(self, patch: dict) -> "AppConfig":
        return AppConfig.from_dict(deep_merge(self.to_dict(), patch or {}))


# ---------------------------------------------------------------- media / timeline primitives


@dataclass
class Word:
    text: str
    start: float
    end: float
    prob: float = 1.0

    def to_dict(self) -> dict:
        return {"text": self.text, "start": round(self.start, 3), "end": round(self.end, 3), "prob": round(self.prob, 3)}

    @classmethod
    def from_dict(cls, d: dict) -> "Word":
        return cls(str(d["text"]), float(d["start"]), float(d["end"]), float(d.get("prob", 1.0)))


@dataclass
class Segment:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict:
        return {"start": round(self.start, 4), "end": round(self.end, 4)}

    @classmethod
    def from_dict(cls, d: dict) -> "Segment":
        return cls(float(d["start"]), float(d["end"]))


@dataclass
class TakeInfo:
    path: str
    duration: float
    width: int  # display width (rotation applied)
    height: int  # display height (rotation applied)
    fps: float
    rotation: int
    has_audio: bool
    vcodec: str
    acodec: str
    size: int
    mtime: float

    def fingerprint(self) -> str:
        """Identity of the source file content for cache keys."""
        raw = f"{Path(self.path).resolve()}|{self.size}|{self.mtime:.3f}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "TakeInfo":
        return cls(**{f.name: d[f.name] for f in fields(cls)})


@dataclass
class FolderItem:
    """One folder = one final video. Effective settings = (profile or global) ⊕ overrides, then
    language (when set) replaces audio.language, then headline_text replaces the headline text."""

    path: str
    profile: str = ""  # "" = current global settings
    headline_text: str | None = None  # per-video headline override
    language: str = ""  # "" = inherit the language of the profile/global settings
    overrides: dict = field(default_factory=dict)  # partial Settings patch for this folder only
    # "Preservar cena (não remover)": takes or time ranges of a take that no silence rule may cut
    # [{"take": "<file name>", "start": s | None, "end": s | None}]; None/None = the whole take
    preserve: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "FolderItem":
        if not isinstance(d, dict) or not isinstance(d.get("path"), str) or not d["path"].strip():
            raise ValueError("Pasta inválida.")
        ht = d.get("headline_text")
        lang = d.get("language")
        return cls(
            path=d["path"],
            profile=_str(d.get("profile"), "", 120),
            headline_text=ht if isinstance(ht, str) else None,
            language=lang if isinstance(lang, str) and LANGUAGE_RE.fullmatch(lang) else "",
            overrides=sanitize_overrides(d.get("overrides")),
            preserve=clean_preserve_entries(d.get("preserve")),
        )

    def effective_settings(self, base: "Settings") -> "Settings":
        s = base.merged(self.overrides) if self.overrides else base.copy()
        if self.language:
            s.audio.language = self.language
        if self.headline_text is not None:
            s.headline.text = self.headline_text
        return s


def sanitize_overrides(value: Any) -> dict:
    """Keep only known settings sections; values are validated later by Settings.from_dict."""
    if not isinstance(value, dict):
        return {}
    out = {}
    for k, v in value.items():
        if k in SECTIONS and isinstance(v, dict) and v:
            out[k] = copy.deepcopy(v)
    return out


MAX_PRESERVE_ENTRIES = 100


def _preserve_time(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x != x or x < 0 or x > 24 * 3600:
        return None
    return round(x, 3)


def clean_preserve_entries(value: Any) -> list:
    """FolderItem.preserve, validated: a take is a bare file name of the folder; start/end in seconds of that take
    (None = from the start / to the end; both None = the whole take). Invalid entries are dropped, duplicates merged."""
    if not isinstance(value, list):
        return []
    out: list = []
    seen = set()
    for e in value:
        if not isinstance(e, dict):
            continue
        take = e.get("take")
        if not isinstance(take, str) or not take.strip() or "/" in take or "\\" in take or len(take) > 260:
            continue
        start, end = _preserve_time(e.get("start")), _preserve_time(e.get("end"))
        if start is not None and start <= 0:
            start = None
        if start is not None and end is not None and end - start < 0.05:
            continue
        key = (take.casefold(), start, end)
        if key in seen:
            continue
        seen.add(key)
        out.append({"take": take, "start": start, "end": end})
        if len(out) >= MAX_PRESERVE_ENTRIES:
            break
    return out


# ---------------------------------------------------------------- helpers


def deep_merge(base: dict, patch: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def stable_hash(obj: Any, n: int = 16) -> str:
    """Deterministic short hash of any JSON-able value (dataclasses allowed)."""
    if is_dataclass(obj):
        obj = asdict(obj)
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:n]


def canvas_size(fmt: FormatSettings) -> tuple[int, int]:
    """Output canvas (width, height)."""
    short, long_ = (1080, 1920) if fmt.resolution == "1080p" else (720, 1280)
    return (short, long_) if fmt.orientation == "vertical" else (long_, short)
