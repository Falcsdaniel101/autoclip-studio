"""Optional "Editar no CapCut": rebuild a FINISHED job as an editable CapCut project (complementary to the export).

    report.json of a done job -> plan (clips per kept segment, caption chunks, headline, arrow windows)
    -> clone a blank CapCut draft (fresh ids, registered, backups; capcut_store) with the job's canvas + empty tracks
    -> CapCut MCP over stdio (capcut_add_clip / capcut_add_text / capcut_update_clip / capcut_save)
    -> mirror the 4 content copies + registry meta -> re-read the saved project and check the counts.

Isolation rules: the export never waits for this and nothing here touches the exported video, the job's report
state or the original takes (they are only referenced by the CapCut project). One project per job (a manifest in
config_dir() remembers it); a "ready" project is never rebuilt or overwritten. Everything is local: the CapCut MCP is
a local process and nothing is sent to external services.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

from . import capcut_store as store
from .models import CAPCUT_MCP_DEFAULT as DEFAULT_MCP_PATH
from .models import AppConfig, Segment, Settings, TransitionSettings, Word, canvas_size, default_capcut_mcp_path
DISABLE_ENV = "AUTOCLIP_CAPCUT_DISABLE"  # set by the test suite: the integration is unavailable unless a test opts in
STATES = ("unavailable", "waiting_capcut_closed", "preparing", "ready", "failed")
MANIFEST_FILE = "capcut_projects.json"
US = 1_000_000
FRAME_US = 33_334  # shortest caption segment (one frame at 30 fps)
MIN_SHOW_US = 250_000
BRIDGE_US = 200_000
CALL_TIMEOUT_S = 180.0

MSG = {
    "preparing": "Preparando projeto do CapCut…",
    "waiting": "Feche o CapCut para preparar o projeto. Tentaremos de novo automaticamente a cada 30 s por 10 min.",
    "waiting_stopped": "Feche o CapCut e clique em Tentar de novo para preparar o projeto.",
    "ready": "Projeto pronto: abra \"{name}\" na lista de projetos do CapCut.",
}

EDITABLE = {
    "editable": ["cortes (um clipe por trecho mantido de cada take, com velocidade)", "legendas como textos editáveis",
                 "fonte do estilo, cor de destaque e palavras em destaque (fonte/cor por palavra)",
                 "transições entre os takes (as que já existem no seu CapCut)",
                 "título como texto editável", "seta como imagem em trilha própria", "formato da tela (canvas)"],
    "not_editable": ["animações palavra a palavra (surgimento, pop) e caixas atrás das legendas/palavras",
                     "transições que você nunca usou no CapCut (viram cortes secos)",
                     "áudio com redução de ruído/normalização (o CapCut usa o áudio original dos takes)"],
}

# AutoClip transition -> CapCut transition names to look for in the user's REAL catalog (capcut_catalog_search), in
# order of preference. Matching is case-insensitive: an exact name first (any candidate), then a candidate as whole
# words inside a name ("Flash" -> "Hot Flash"). AppConfig.capcut_transition_map overrides a kind with an exact name.
TRANSITION_CANDIDATES: dict[str, list[str]] = {
    "dissolve": ["Mix", "Dissolve", "Cross Dissolve", "Fade", "Blend"],
    "flash": ["Flash", "White Flash", "Hot Flash", "Flash Light"],
    "slideleft": ["Slide Left", "Swipe Left", "Push Left", "Left"],
    "slideright": ["Slide Right", "Swipe Right", "Push Right", "Right"],
    "slideup": ["Slide Up", "Swipe Up", "Push Up", "Up"],
    "zoomin": ["Zoom In", "Pull In", "Zoom"],
    "zoomout": ["Zoom Out", "Pull Out"],
    "hblur": ["Blur", "Film Blur", "Motion Blur", "Horizontal Blur"],
}
TRANSITION_LABELS = {"dissolve": "Dissolver", "flash": "Flash", "slideleft": "Deslizar para a esquerda",
                     "slideright": "Deslizar para a direita", "slideup": "Deslizar para cima",
                     "zoomin": "Zoom (aproximar)", "zoomout": "Zoom (afastar)", "hblur": "Desfoque horizontal"}
MIN_TRANSITION_US = 100_000
TRANSITION_FRACTION = 0.4  # of the shorter adjacent clip (timeline.MAX_TRANSITION_FRACTION)


def _short(msg: str, n: int = 300) -> str:
    """User-facing error (the full text goes to the log)."""
    msg = " ".join(str(msg).split())
    return msg if len(msg) <= n else msg[:n - 1] + "…"


class CapCutBusy(RuntimeError):
    """CapCut is running: the draft store cannot be written now."""


# ------------------------------------------------------------------ configuration / availability

def resolve_mcp_path(cfg: AppConfig) -> str:
    return (getattr(cfg, "capcut_mcp_path", "") or "").strip() or default_capcut_mcp_path()


def availability(cfg: AppConfig) -> dict:
    """{available, reason, mcp_path, draft_root}. Cheap: no process is started."""
    out = {"available": False, "reason": "", "mcp_path": resolve_mcp_path(cfg), "draft_root": None}
    if os.name != "nt":
        out["reason"] = "A integração com o CapCut só funciona no Windows."
        return out
    if (os.environ.get(DISABLE_ENV) or "").strip():
        out["reason"] = "Integração com o CapCut desativada neste ambiente."
        return out
    if not out["mcp_path"] or not os.path.isfile(out["mcp_path"]):
        out["reason"] = "O servidor MCP do CapCut (capcut-mcp.exe) não foi encontrado; informe o caminho nas Configurações."
        return out
    try:
        out["draft_root"] = str(store.draft_root())
    except store.StoreError:
        out["reason"] = "A pasta de projetos do CapCut não foi encontrada (o CapCut está instalado e já foi aberto?)."
        return out
    out["available"] = True
    return out


def pick_template(root: Path, wanted: str = "") -> str:
    wanted = (wanted or "").strip()
    if wanted:
        store.project_folder(root, wanted)  # raises StoreError when missing
        return wanted
    blanks = store.blank_templates(root)
    if not blanks:
        raise store.StoreError("Nenhum projeto vazio do CapCut foi encontrado para usar como modelo. Crie um projeto em "
                               "branco no CapCut (sem nada na linha do tempo), feche o CapCut e tente de novo.")
    return blanks[0]["name"]


_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def project_name(folder_name: str, job_id: str) -> str:
    base = " ".join(_BAD_NAME.sub(" ", str(folder_name or "")).split()).strip(" .") or "Video"
    return f"AutoClip - {base[:40].rstrip(' .')} - {str(job_id)[:6]}"  # short: drafts nest deep


# ------------------------------------------------------------------ captions as CapCut text segments

def caption_chunks(words: list[Word], cap: Any, canvas: tuple[int, int],
                   emphasis_words: list[str] | None = None) -> list[list[tuple[str, Word, int, bool]]]:
    """Group the final words like the job's caption style does: 1 word per chunk for "word" (and cap.one_word), the
    style's max_words / clause / balanced split for the "lines" styles, max_words + max_chars (measured like
    build_ass) for the others. Returns chunks of (display text, word, index of the word among all caption words -- the
    index build_ass highlights with "every3" --, emphasized in the style's emphasis font)."""
    from . import captions as C

    preset = C.get_style(cap.style)
    max_words = cap.max_words if cap.max_words > 0 else preset.max_words
    if preset.layout == "lines":
        case = preset.natural_case if (preset.natural_case and cap.case == C.DEFAULT_CASE) else cap.case
    else:
        case = cap.case
    items: list[tuple[str, Word]] = []
    for w in sorted(words, key=lambda w: (float(w.start), float(w.end))):
        raw = " ".join(str(w.text).split())
        t = C._strip_punct(raw) if preset.strip_punct else raw
        t = C.apply_case(t, case)
        if t:
            items.append((t, Word(raw, float(w.start), max(float(w.start), float(w.end)), w.prob)))
    if not items:
        return []
    one_word = bool(getattr(cap, "one_word", False))
    if preset.layout == "lines":
        clauses: list[list[int]] = []
        cur: list[int] = []
        for i, (_t, w) in enumerate(items):
            if cur:
                prev = items[cur[-1]][1]
                if ((w.start - prev.end) > preset.max_gap or C._ends_sentence(prev.text)
                        or (preset.clause_break and C._ends_clause(prev.text))):
                    clauses.append(cur)
                    cur = []
            cur.append(i)
        if cur:
            clauses.append(cur)
        groups: list[list[int]] = []
        for cl in clauses:
            for a, b in C.split_balanced([len(items[i][0]) for i in cl], max_words, preset.max_chars):
                groups.append(cl[a:b])
        emph = emphasis_flags(items, groups, cap, preset, emphasis_words)
        if one_word:  # build_ass: same words and emphasis, every word its own event
            groups = [[i] for g in groups for i in g]
        return [[(items[i][0], items[i][1], i, i in emph) for i in g] for g in groups]
    max_chars = _block_max_chars(cap, preset, canvas)
    raw_words = [w for _t, w in items]  # build_ass groups the raw words too (sentence ends keep their punctuation)
    rpos = {id(w): i for i, w in enumerate(raw_words)}
    groups_w = C.group_words(raw_words, max_words=1 if one_word else max_words, max_chars=max_chars)
    return [[(items[rpos[id(w)]][0], w, rpos[id(w)], False) for w in g] for g in groups_w]


def emphasis_flags(items: list[tuple[str, Word]], groups: list[list[int]], cap: Any, preset: Any,
                   extra_words: list[str] | None = None) -> set[int]:
    """Indexes of the words the "lines" styles with emphasis="auto" (editorial) put in the italic serif: the same
    selection as captions._build_lines before its layout pass (user words always; with emphasis_auto, the most
    salient words, <= 1 per short chunk and <= ~35 % of the words). The layout may still demote one when a line
    would carry two; that refinement is not repeated here."""
    from . import captions as C

    if preset.emphasis != "auto":
        return set()
    out: set[int] = set()
    manual: set[int] = set()
    score: dict[int, float] = {}
    phrases = C._manual_phrases(list(cap.emphasis_words or []) + list(extra_words or []))
    if phrases:
        keys = [C._match_key(w.text) for _t, w in items]
        for ph in phrases:
            for a in range(len(items) - len(ph) + 1):
                if tuple(keys[a:a + len(ph)]) == ph:
                    manual.update(range(a, a + len(ph)))
    out |= manual
    max_lines = max(1, preset.max_lines)
    emph_total = words_total = 0
    for g in groups:
        words_total += len(g)
        n_manual = sum(1 for i in g if i in manual)
        emph_total += n_manual
        if not cap.emphasis_auto:
            continue
        allow = min(C._emph_allow(len(g), max_lines) - n_manual, int(0.35 * words_total + 1) - emph_total)
        if allow <= 0:
            continue
        scored = []
        for i in g:
            if i in manual:
                continue
            raw = items[i][1].text
            prev_raw = items[i - 1][1].text if i > 0 else ""
            proper = (i > 0 and not C._ends_sentence(prev_raw) and raw[:1].isupper() and C._emph_core(raw) != "i")
            sc = C.emphasis_score(raw, proper=proper)
            if sc >= C.EMPH_MIN_SCORE:
                scored.append((-sc, i))
        for neg, i in sorted(scored)[:allow]:
            out.add(i)
            score[i] = -neg
            emph_total += 1
    # the layout keeps one automatic emphasis per text line (a user word owns its line); lines are estimated by the
    # style's words per line (the export measures them with the font)
    wpl = preset.words_per_line if preset.words_per_line > 0 else (cap.max_words or preset.max_words)
    for g in groups:
        n_lines = max(1, -(-len(g) // max(1, wpl)))
        size = -(-len(g) // n_lines)
        for k in range(0, len(g), size):
            ln = g[k:k + size]
            auto = [i for i in ln if i in out and i not in manual]
            if auto and any(i in manual for i in ln):
                out.difference_update(auto)
            elif len(auto) > 1:
                keep = max(auto, key=lambda i: (score.get(i, 0.0), -i))
                out.difference_update(i for i in auto if i != keep)
    return out


def _block_max_chars(cap: Any, preset: Any, canvas: tuple[int, int]) -> int:
    """Same estimate build_ass uses (max_lines x available width / average glyph width); 32 if fonts fail."""
    try:
        from . import captions as C
        from . import fonts

        W, H = int(canvas[0]), int(canvas[1])
        k = min(W, H) / 1080.0
        face = C.resolve_caption_face(cap, fonts.get_font_index())
        meas = C.TextMeasurer(face.path)
        fs = max(6.0, preset.base_size * cap.size * cap.position.scale * k)
        border = max(0.0, cap.stroke * k)
        shadow = max(0.0, preset.shadow * k)
        box_pad = max(2.0, fs * 0.16) if preset.box else 0.0
        avail = max(fs * 0.5, (cap.position.w * W - 2 * max(border, box_pad) - shadow) * 0.985)
        sample = C.apply_case("Texto de exemplo para medir", cap.case)
        avg = max(1.0, meas.width(sample, fs) / len(sample))
        return max(1, int(max(1, preset.max_lines) * avail / avg))
    except Exception:
        return 32


def caption_segments(chunks: list[list[tuple]], total_us: int, hold_s: float = 0.0) -> list[dict]:
    """Chunk -> {text, start_us, end_us, words}: from the first word's onset to the last word's end (+ the style's
    hold), at least MIN_SHOW, bridged to the next chunk across short gaps, NEVER past the next chunk's start (no
    overlap). Chunk items are (text, word[, index, emphasized]); `words` keeps them in text order (text = their
    texts joined by single spaces), so per-word styling can find each word in the text."""
    starts = [int(round(ch[0][1].start * US)) for ch in chunks]
    segs: list[dict] = []
    for n, ch in enumerate(chunks):
        s = max(0, starts[n])
        nxt = starts[n + 1] if n + 1 < len(starts) else total_us
        e = int(round(ch[-1][1].end * US + hold_s * US))
        e = max(e, s + MIN_SHOW_US)
        if nxt - e < BRIDGE_US:
            e = nxt
        e = min(e, nxt, total_us)
        words = [{"text": it[0], "start_us": int(round(it[1].start * US)),
                  "idx": int(it[2]) if len(it) > 2 else k, "emph": bool(it[3]) if len(it) > 3 else False}
                 for k, it in enumerate(ch) if str(it[0]).strip()]
        text = " ".join(w["text"] for w in words)
        if segs and s < segs[-1]["end_us"]:
            s = segs[-1]["end_us"]
        if e - s < FRAME_US:
            if segs and s - segs[-1]["end_us"] < FRAME_US:  # too short to show alone: join the previous chunk
                segs[-1]["text"] = (segs[-1]["text"] + " " + text).strip()
                segs[-1]["words"] += words
                segs[-1]["end_us"] = max(segs[-1]["end_us"], min(max(e, s), total_us))
                continue
            if total_us - s < FRAME_US:
                continue
            e = min(s + FRAME_US, total_us)
        segs.append({"text": text, "start_us": s, "end_us": e, "words": words})
    for a, b in zip(segs, segs[1:]):  # belt and braces
        if a["end_us"] > b["start_us"]:
            a["end_us"] = b["start_us"]
    return [s for s in segs if s["end_us"] - s["start_us"] > 0]


def _word_spans(seg: dict) -> list[tuple[int, int]]:
    """[start, end) character offsets of each of seg["words"] inside seg["text"]."""
    out, pos = [], 0
    for w in seg.get("words") or []:
        a = seg["text"].find(w["text"], pos)
        if a < 0:
            return []
        out.append((a, a + len(w["text"])))
        pos = a + len(w["text"])
    return out


def style_runs(segs: list[dict], highlight: str) -> list[dict]:
    """Per-word styling of each caption, as CapCut text ranges: runs [{start, end, highlight, emphasis}] (character
    offsets in the text). highlight "every3": the words build_ass colours (index % 3 == 0); "active": the caption is
    split at each word onset into consecutive texts with the current word coloured (the karaoke look of the export);
    emphasized words (editorial) get the emphasis font. Timing and text never change; segments stay non-overlapping."""
    out: list[dict] = []
    for seg in segs:
        spans = _word_spans(seg)
        words = seg.get("words") or []
        if not spans:
            out.append({**seg, "runs": []})
            continue

        def runs_for(hl: set[int]) -> list[dict]:
            r = []
            for j, ((a, b), w) in enumerate(zip(spans, words)):
                if j in hl or w.get("emph"):
                    r.append({"start": a, "end": b, "highlight": j in hl, "emphasis": bool(w.get("emph"))})
            return r

        if highlight == "every3":
            out.append({**seg, "runs": runs_for({j for j, w in enumerate(words) if int(w["idx"]) % 3 == 0})})
            continue
        if highlight != "active" or len(words) < 1:
            out.append({**seg, "runs": runs_for(set())})
            continue
        bounds = [seg["start_us"]] + [w["start_us"] for w in words[1:]] + [seg["end_us"]]
        for j in range(1, len(bounds)):
            bounds[j] = min(max(bounds[j], bounds[j - 1]), seg["end_us"])
        parts: list[list] = []  # [start, end, word index]
        carry = None
        for j in range(len(words)):
            a, b = bounds[j] if carry is None else carry, bounds[j + 1]
            carry = None
            if b - a < FRAME_US:
                if parts:
                    parts[-1][1] = b  # too short to show: the previous word stays coloured
                else:
                    carry = a  # the first word is too short: the next one starts at the caption start
                continue
            parts.append([a, b, j])
        if not parts:
            parts = [[seg["start_us"], seg["end_us"], 0]]
        parts[-1][1] = seg["end_us"]
        for a, b, j in parts:
            out.append({**seg, "start_us": a, "end_us": b, "runs": runs_for({j}), "active_word": j})
    return out


def _is_system_font(path: str) -> bool:
    win = os.path.normcase(os.path.join(os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows",
                                        "Fonts"))
    return os.path.normcase(os.path.dirname(os.path.abspath(path))) == win


def stable_font(path: str | None, fonts_dir: Path | None) -> str | None:
    """A font file CapCut can keep reading: Windows' own Fonts folder stays as is; any other file (bundled with
    AutoClip, user-installed) is copied once into fonts_dir (AutoClip's home, never a temp folder). Returns the posix
    path CapCut stores, or None when there is no usable single-face file (.ttc collections are not supported)."""
    if not path or not os.path.isfile(path) or Path(path).suffix.lower() not in (".ttf", ".otf"):
        return None
    if fonts_dir is None or _is_system_font(path):
        return Path(path).as_posix()
    import hashlib

    src = Path(path)
    data = src.read_bytes()
    dst = Path(fonts_dir) / src.name
    if dst.is_file() and dst.read_bytes() != data:
        dst = Path(fonts_dir) / f"{src.stem}-{hashlib.sha1(data).hexdigest()[:8]}{src.suffix}"
    if not dst.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, dst)
    return dst.as_posix()


def _caption_fonts(cap: Any, preset: Any) -> tuple[str | None, str | None]:
    """(base font file, emphasis font file) the export uses for this caption style."""
    from . import captions as C
    from . import fonts

    index = fonts.get_font_index()
    if preset.layout == "lines":
        base, emph = C._v3_faces(cap, preset, index)
        return base.path, (emph.path if emph is not None and preset.emphasis != "none" else None)
    return C.resolve_caption_face(cap, index).path, None


def _headline_font(h: Any) -> str | None:
    from . import fonts, overlays

    face = fonts.get_font_index().resolve_first(([h.font] if h.font else []) + list(overlays.HEADLINE_FONTS), bold=True)
    return face.path if face is not None else None


# ------------------------------------------------------------------ transitions (mapped to the user's CapCut catalog)

def _norm(s: Any) -> str:
    return " ".join(str(s or "").lower().split())


def choose_transition(kind: str, entries: list[dict], override: str = "") -> tuple[dict | None, str]:
    """The CapCut transition (catalog entry {name, resource_id, seen_in}) for an AutoClip transition kind, and how
    it was chosen ("override" / "exact" / "partial"; "" = none). An override names an exact CapCut name or resource
    id; candidate names are tried exact-first, then as whole words inside a name; ties prefer the most used."""
    ranked = sorted((e for e in entries if e.get("name") and e.get("resource_id")),
                    key=lambda e: (-len(e.get("seen_in") or []), len(str(e["name"])), str(e["name"])))
    if override and override.strip():
        o = _norm(override)
        for e in ranked:
            if str(e["resource_id"]) == override.strip() or _norm(e["name"]) == o:
                return e, "override"
    cands = TRANSITION_CANDIDATES.get(kind, [])
    for c in cands:
        for e in ranked:
            if _norm(e["name"]) == _norm(c):
                return e, "exact"
    for c in cands:
        pat = re.compile(r"(?<![a-z0-9])" + re.escape(_norm(c)) + r"(?![a-z0-9])")
        for e in ranked:
            if pat.search(_norm(e["name"])):
                return e, "partial"
    return None, ""


def map_transitions(kinds: list[str], entries: list[dict], overrides: dict | None = None) -> tuple[dict, list[str]]:
    """{kind: entry or None} for every kind + the pt-BR notes for the project's differences."""
    overrides = overrides or {}
    mapping: dict[str, dict | None] = {}
    notes: list[str] = []
    for kind in dict.fromkeys(kinds):
        label = TRANSITION_LABELS.get(kind, kind)
        ov = str(overrides.get(kind) or "").strip()
        entry, how = choose_transition(kind, entries, ov)
        if ov and how != "override":
            notes.append(f"A transição \"{ov}\" escolhida para {label} ({kind}) não está no catálogo do seu CapCut.")
        mapping[kind] = entry
        if entry is None:
            want = ov or (TRANSITION_CANDIDATES.get(kind) or [kind])[0]
            notes.append(f"A transição {label} ({kind}) virou corte seco: não há nenhuma parecida no seu CapCut. "
                         f"Aplique a transição {want} uma vez à mão em qualquer projeto do CapCut e ela passará a "
                         "ser usada.")
        elif how == "partial" or (how == "exact" and _norm(entry["name"]) != _norm((TRANSITION_CANDIDATES.get(kind)
                                                                                  or [""])[0])):
            notes.append(f"A transição {label} ({kind}) usa a \"{entry['name']}\" do seu CapCut (a mais parecida "
                         "disponível).")
    return mapping, notes


def plan_transitions(report: dict, s: Settings, take_clips: list[tuple[int, int]], clips: list[dict]) -> list[dict]:
    """One entry per non-cut join between consecutive takes, in the job's rotation order (report["joins"]: kind and
    the duration the export really used): attached to the last clip of the first take. The duration is limited to
    TRANSITION_FRACTION of the shorter adjacent clip; CapCut plays it over the cut point, so clip times (and the
    captions on them) do not move."""
    from . import timeline

    n = len(take_clips)
    joins: dict[int, tuple[str, float]] = {}
    rep = [j for j in report.get("joins") or [] if isinstance(j, dict)]
    if rep:
        for k, j in enumerate(rep):
            dur = j.get("duration")
            joins[int(j.get("index", k))] = (str(j.get("kind") or "cut"),
                                             float(s.transitions.duration if dur is None else dur or 0.0))
    else:  # older reports: the configured rotation
        for k, kind in enumerate(timeline.plan_transitions(n, list(s.transitions.order))):
            joins[k] = (kind, float(s.transitions.duration))
    out = []
    for i in range(n - 1):
        kind, dur = joins.get(i, ("cut", 0.0))
        if kind == "cut" or dur <= 0:
            continue
        a, b = take_clips[i][1], take_clips[i + 1][0]
        limit = TRANSITION_FRACTION * min(clips[a]["duration_us"], clips[b]["duration_us"])
        d_us = int(round(min(dur * US, limit)))
        out.append({"join": i, "kind": kind, "clip_index": a, "duration_us": d_us,
                    "too_short": d_us < MIN_TRANSITION_US})
    return out


# ------------------------------------------------------------------ plan

def _hex_rgb(hex_color: str, default=(1.0, 1.0, 1.0)) -> list[float]:
    h = str(hex_color or "").lstrip("#")
    if len(h) != 6:
        return list(default)
    try:
        return [round(int(h[i:i + 2], 16) / 255, 4) for i in (0, 2, 4)]
    except ValueError:
        return list(default)


def _pos(box: Any) -> list[float]:
    return [round(float(box.x) * 2 - 1, 4), round(1 - float(box.y) * 2, 4)]


def _s(us: int) -> float:
    return round(us / US, 6)


def build_plan(report: dict, assets_dir: Path | None = None, fonts_dir: Path | None = None) -> dict:
    """Everything the CapCut project will contain, from a done job's report.json. Pure except for rendering the arrow
    PNG into assets_dir (skipped when assets_dir is None) and copying non-system font files into fonts_dir (a
    stable folder; None = reference the font files where they are)."""
    from . import captions as C
    from . import overlays, timeline

    s = Settings.from_dict(report.get("settings") or {})
    W, H = canvas_size(s.format)
    speed = float(s.export.speed) if s.export.speed and s.export.speed > 0 else 1.0
    differences: list[str] = []

    # ---- clips: one per kept segment, cut joins, all in integer microseconds (no rounding overlap)
    clips: list[dict] = []
    keeps: list[list[Segment]] = []
    words_src: list[list[Word]] = []
    durs: list[float] = []
    t_us = 0
    rotated = []
    take_clips: list[tuple[int, int]] = []  # (first, last) clip index of each used take
    for t in report.get("takes") or []:
        keep = [Segment(float(k["start"]), float(k["end"])) for k in (t.get("keep") or [])
                if float(k["end"]) > float(k["start"])]
        if t.get("skipped") or not keep:
            continue
        path = t.get("path") or ""
        sw, sh = int(t.get("width") or 0), int(t.get("height") or 0)
        if t.get("rotation") in (90, 270, -90):
            rotated.append(t.get("file"))
        fit = None
        if sw and sh and abs(sw * H - sh * W) > 0.01 * sh * W:
            if s.format.fit_mode == "crop":
                c = max(W / sw, H / sh) / min(W / sw, H / sh)
                fit = {"mode": "crop", "scale": round(c, 4)}
            elif s.format.fit_mode == "pad":
                fit = {"mode": "color", "color": s.format.pad_color}
            else:
                fit = {"mode": "blur"}
        clip_len = 0.0
        first_clip = len(clips)
        for seg in keep:
            src_start_us = int(round(seg.start * US))
            src_dur_us = int(round(seg.duration * US))
            tgt_us = int(round(float(src_dur_us / US / speed) * US))  # same expression as the MCP's add_clip
            clips.append({"path": path, "take": t.get("file"), "start_us": t_us, "duration_us": tgt_us,
                          "source_start_us": src_start_us, "source_duration_us": src_dur_us, "speed": speed,
                          "fit": fit})
            t_us += tgt_us
            clip_len += src_dur_us / US
        take_clips.append((first_clip, len(clips) - 1))
        keeps.append(keep)
        words_src.append([Word.from_dict(w) for w in t.get("words") or []])
        durs.append(clip_len)
    total_us = t_us

    # ---- captions at the job's final aligned word times, on CapCut's cut-only timeline
    tl = timeline.build_timeline(durs, TransitionSettings(order=["cut"]), speed)
    final_words = timeline.map_words(words_src, keeps, tl) if clips else []
    cap = s.captions
    preset = C.get_style(cap.style)
    texts: list[dict] = []
    mode = cap.highlight_mode or preset.highlight_mode
    # the moving/static word colour of the export; box styles colour a box behind the word instead (not reproduced)
    highlight = mode if mode in ("every3", "active") and not preset.box_word else "none"
    if cap.enabled and final_words:
        chunks = caption_chunks(final_words, cap, (W, H))
        hold = preset.hold_after if preset.layout == "lines" else 0.0
        texts = style_runs(caption_segments(chunks, total_us, hold), highlight)
    font_size = round(max(4.0, min(60.0, 12.0 * preset.base_size / 100.0 * cap.size * cap.position.scale)), 2)
    text_style = {
        "color": _hex_rgb(cap.text_color),
        "position": _pos(cap.position),
        "stroke_width": round(min(0.2, 0.08 * cap.stroke / 5.0), 4) if cap.stroke > 0 else 0.0,
        "font_size": font_size,
        "highlight": highlight,
        "highlight_color": _hex_rgb(cap.highlight_color, (1.0, 0.898, 0.0)),
        "stroke_color": _hex_rgb(cap.stroke_color, (0.0, 0.0, 0.0)),
        "font_path": None,
        "emphasis_font_path": None,
        "emphasis_size": round(max(4.0, min(90.0, font_size * float(preset.emphasis_scale or 1.0))), 2),
    }
    font_note = None
    if cap.enabled and texts:
        try:
            base_font, emph_font = _caption_fonts(cap, preset)
            text_style["font_path"] = stable_font(base_font, fonts_dir)
            if emph_font and any(r["emphasis"] for t in texts for r in t["runs"]):
                text_style["emphasis_font_path"] = stable_font(emph_font, fonts_dir)
            if not text_style["font_path"]:
                font_note = (f"A fonte do estilo \"{preset.label_pt}\" ({Path(base_font or '?').name}) não pode ser "
                             "usada pelo CapCut (arquivo de coleção .ttc ou ausente): o CapCut usa a fonte padrão.")
        except Exception as exc:  # fonts are a nicety: the project is still built
            font_note = f"A fonte do estilo \"{preset.label_pt}\" não foi aplicada ({_short(str(exc), 120)})."

    # ---- headline as a text segment with its time range
    headline = None
    hl_text = (report.get("job") or {}).get("headline_text")
    hl_text = hl_text if isinstance(hl_text, str) and hl_text.strip() else s.headline.text
    if s.headline.enabled and str(hl_text or "").strip() and total_us > 0:
        a, b = overlays.headline_time_range(s.headline, total_us / US)
        a_us, b_us = int(round(a * US)), min(total_us, int(round(b * US)))
        if b_us - a_us >= FRAME_US:
            text = overlays._normalize_text(str(hl_text))
            headline = {"text": text, "start_us": a_us, "end_us": b_us, "color": _hex_rgb(s.headline.text_color, (0, 0, 0)),
                        "position": _pos(s.headline.position),
                        "font_size": round(max(4.0, min(60.0, 10.0 * s.headline.size * s.headline.position.scale)), 2),
                        "stroke_width": 0.0 if s.headline.bg_color else 0.06, "font_path": None}
            try:
                headline["font_path"] = stable_font(_headline_font(s.headline), fonts_dir)
            except Exception:
                headline["font_path"] = None
            if s.headline.bg_color:
                differences.append("O fundo do título (caixa colorida) não é reproduzido: o título é um texto simples "
                                   "editável.")

    # ---- arrow: the PNG on its own track, one image clip per visibility window
    arrows: list[dict] = []
    if s.arrow.enabled and total_us > 0:
        png = None
        spec = None
        if assets_dir is not None:
            Path(assets_dir).mkdir(parents=True, exist_ok=True)
            spec = overlays.render_arrow(s.arrow, (W, H), Path(assets_dir) / "arrow.png", total_us / US)
            png = str(Path(assets_dir) / "arrow.png") if spec is not None else None
            windows = spec.windows if spec is not None else []
            iw, ih = (int(spec.w), int(spec.h)) if spec is not None else (0, 0)
            x0, y0 = (float(spec.x), float(spec.y)) if spec is not None else (0.0, 0.0)
        else:
            windows = overlays.arrow_windows(s.arrow, total_us / US)
            iw = ih = 100
            x0 = y0 = 0.0
        if windows is None:
            windows = [(0.0, total_us / US)]
        if not windows:
            differences.append("A seta não foi adicionada: nenhum intervalo dela cabe na duração do projeto.")
        for a, b in windows:
            a_us, b_us = int(round(a * US)), min(total_us, int(round(b * US)))
            if b_us - a_us < FRAME_US:
                continue
            fit = min(W / max(1, iw), H / max(1, ih))
            arrows.append({"path": png, "start_us": a_us, "duration_us": b_us - a_us,
                           "scale": round(1.0 / fit, 5),
                           "position": [round((x0 + iw / 2) / W * 2 - 1, 4), round(1 - (y0 + ih / 2) / H * 2, 4)]})

    # ---- transitions between takes (mapped to the user's CapCut catalog when the project is built)
    transitions = plan_transitions(report, s, take_clips, clips) if clips else []
    short = [t for t in transitions if t["too_short"]]
    if short:
        differences.append(f"{len(short)} transição(ões) viraram cortes secos: os clipes ao redor são curtos demais "
                           "para uma transição no CapCut.")

    # ---- what the CapCut project cannot reproduce (recorded on the job)
    auto_total = float((report.get("timeline") or {}).get("final_duration") or 0.0)
    if auto_total and abs(auto_total - total_us / US) > 0.05:
        differences.append(f"Duração no CapCut: {total_us / US:.2f} s (vídeo exportado: {auto_total:.2f} s): no "
                           "CapCut a transição acontece sobre o ponto de corte, sem encavalar os takes (as legendas "
                           "seguem sincronizadas com os clipes).")
    if cap.enabled and texts:
        if font_note:
            differences.append(font_note)
        if preset.reveal != "none" or preset.pop:
            differences.append("As animações palavra a palavra das legendas (surgimento/pop) não são reproduzidas.")
        if preset.box:
            differences.append("A caixa atrás das legendas não é reproduzida.")
        if preset.box_word and mode in ("active", "every3"):
            differences.append("A caixa colorida atrás da palavra destacada não é reproduzida.")
        if preset.layout == "lines" and (preset.shadow_x or preset.shadow_y or preset.blur):
            differences.append("A sombra e o desfoque do contorno do estilo não são reproduzidos.")
        if preset.layout == "lines" and preset.faux_bold:
            differences.append("O negrito sintético do estilo não é reproduzido (o CapCut usa a fonte como é).")
    if s.audio.noise_reduction or s.audio.normalize_loudness:
        differences.append("O áudio é o original dos takes, sem a redução de ruído/normalização do AutoClip.")
    if rotated:
        differences.append(f"Take(s) com rotação nos metadados ({', '.join(map(str, rotated))}): confira o "
                           "enquadramento no CapCut.")

    plan = {
        "canvas": {"width": W, "height": H, "ratio": "original"},
        "orientation": s.format.orientation,
        "clips": clips,
        "texts": texts,
        "text_style": text_style,
        "headline": headline,
        "arrows": arrows,
        "transitions": transitions,
        "total_us": total_us,
        "auto_total": round(auto_total, 3),
        "differences": differences,
    }
    plan["tracks"] = plan_tracks(plan)
    plan["counts"] = plan_counts(plan)
    return plan


def plan_tracks(plan: dict) -> list[dict]:
    tracks = [{"role": "main", "type": "video"}]
    if plan["arrows"]:
        tracks.append({"role": "arrow", "type": "video"})
    if plan["texts"]:
        tracks.append({"role": "captions", "type": "text"})
    if plan["headline"]:
        tracks.append({"role": "headline", "type": "text"})
    return tracks


def plan_counts(plan: dict) -> dict:
    return {"clips": len(plan["clips"]), "captions": len(plan["texts"]), "headline": 1 if plan["headline"] else 0,
            "arrows": len(plan["arrows"]),
            "transitions_requested": sum(1 for t in plan.get("transitions") or [] if not t.get("too_short")),
            "duration_s": round(plan["total_us"] / US, 3)}


# ------------------------------------------------------------------ text styling (post-process of the saved draft)
#
# capcut_add_text only writes text/colour/size/stroke/position. The fields below are the ones CapCut itself keeps in
# real drafts (FALCS_CAPCUT_TEST_001 after CapCut 9.5 opened and saved it): material "font_path" + "font_name" (file
# stem) for a local font file, and in the content JSON one style per character range, each with its own "fill"
# colour, "font" {"path", "id": ""}, "size", "strokes" and "range" [start, end). Ranges are only written for plain
# ASCII captions: no real draft shows how CapCut counts accented letters/emoji in a range.

def _style_block(base: dict, a: int, b: int, *, color: list | None = None, font: str | None = None,
                 size: float | None = None, stroke_color: list | None = None) -> dict:
    st = json.loads(json.dumps(base))
    st["range"] = [int(a), int(b)]
    if color is not None:
        st["fill"] = {"content": {"render_type": "solid", "solid": {"color": [float(c) for c in color]}}}
    if font:
        st["font"] = {"path": font, "id": ""}
    if size:
        st["size"] = float(size)
    if stroke_color is not None:
        for sk in st.get("strokes") or []:
            sk.setdefault("content", {})["render_type"] = "solid"
            sk["content"]["solid"] = {"color": [float(c) for c in stroke_color]}
    return st


def styled_text_content(text: str, base: dict, runs: list[dict], ts: dict) -> list[dict]:
    """The content "styles" of one caption: the base style (with the style's font and stroke colour) over the whole
    text, split where runs colour a word (highlight colour) or set it in the emphasis font/size."""
    font = ts.get("font_path")
    stroke = ts.get("stroke_color")
    plain = dict(color=None, font=font, size=None, stroke_color=stroke)
    n = len(text)
    out: list[dict] = []
    pos = 0
    for r in sorted(runs or [], key=lambda r: r["start"]):
        a, b = max(pos, int(r["start"])), min(n, int(r["end"]))
        if b <= a:
            continue
        if a > pos:
            out.append(_style_block(base, pos, a, **plain))
        emph = bool(r.get("emphasis")) and bool(ts.get("emphasis_font_path"))
        out.append(_style_block(base, a, b, color=ts.get("highlight_color") if r.get("highlight") else None,
                                font=ts.get("emphasis_font_path") if emph else font,
                                size=ts.get("emphasis_size") if emph else None, stroke_color=stroke))
        pos = b
    if pos < n or not out:
        out.append(_style_block(base, pos, n, **plain))
    return out


def style_text_materials(content: dict, plan: dict) -> dict:
    """Apply the plan's fonts and per-word styling to the text materials the MCP saved (in place). Captions are
    matched to the plan by track order + identical text. Returns what was done."""
    idx = {t["role"]: i for i, t in enumerate(plan["tracks"])}
    tracks = content.get("tracks") or []
    mats = {m.get("id"): m for m in (content.get("materials") or {}).get("texts") or []}
    rep = {"styled": 0, "fonts": 0, "multi_range": 0, "runs": 0, "skipped_non_ascii": 0, "mismatch": 0,
           "headline_font": False}
    ts = plan["text_style"]

    def apply(mat: dict, text: str, runs: list[dict], style: dict) -> bool:
        try:
            c = json.loads(mat.get("content") or "{}")
        except ValueError:
            return False
        if c.get("text") != text or not c.get("styles"):
            return False
        if runs and not text.isascii():
            rep["skipped_non_ascii"] += 1
            runs = []
        base = dict(c["styles"][0])
        c["styles"] = styled_text_content(text, base, runs, style)
        mat["content"] = json.dumps(c, ensure_ascii=False)
        if style.get("font_path"):
            mat["font_path"] = style["font_path"]
            mat["font_name"] = Path(style["font_path"]).stem
            rep["fonts"] += 1
        rep["styled"] += 1
        rep["runs"] += len(runs)
        rep["multi_range"] += 1 if len(c["styles"]) > 1 else 0
        return True

    if "captions" in idx and idx["captions"] < len(tracks):
        segs = sorted(tracks[idx["captions"]].get("segments") or [], key=lambda s: s["target_timerange"]["start"])
        for seg, item in zip(segs, plan["texts"]):
            mat = mats.get(seg.get("material_id"))
            if mat is None or not apply(mat, item["text"], item.get("runs") or [], ts):
                rep["mismatch"] += 1
        rep["mismatch"] += abs(len(segs) - len(plan["texts"]))
    hl = plan.get("headline")
    if hl and hl.get("font_path") and "headline" in idx and idx["headline"] < len(tracks):
        segs = tracks[idx["headline"]].get("segments") or []
        mat = mats.get(segs[0].get("material_id")) if segs else None
        if mat is not None:
            rep["headline_font"] = apply(mat, hl["text"], [], {"font_path": hl["font_path"]})
            if rep["headline_font"]:
                rep["styled"] -= 1  # counted apart
                rep["fonts"] -= 1
    return rep


def check_text_styling(content: dict, plan: dict) -> dict:
    """Re-read check: how many caption materials carry the planned font and per-word ranges."""
    ts = plan["text_style"]
    idx = {t["role"]: i for i, t in enumerate(plan["tracks"])}
    tracks = content.get("tracks") or []
    mats = {m.get("id"): m for m in (content.get("materials") or {}).get("texts") or []}
    fonts = multi = 0
    if "captions" in idx and idx["captions"] < len(tracks):
        for seg in tracks[idx["captions"]].get("segments") or []:
            m = mats.get(seg.get("material_id")) or {}
            try:
                styles = json.loads(m.get("content") or "{}").get("styles") or []
            except ValueError:
                styles = []
            if ts.get("font_path") and m.get("font_path") == ts["font_path"] and \
                    all((s.get("font") or {}).get("path") in (ts["font_path"], ts.get("emphasis_font_path"))
                        for s in styles):
                fonts += 1
            multi += 1 if len(styles) > 1 else 0
    return {"fonts": fonts, "multi_range": multi}


def customize_content(plan: dict) -> Callable[[dict], None]:
    """Canvas of the job + one empty track per role (so the arrow and the headline get their own tracks)."""
    def apply(content: dict) -> None:
        cc = content.get("canvas_config") if isinstance(content.get("canvas_config"), dict) else {}
        cc.update(plan["canvas"])
        content["canvas_config"] = cc
        content["tracks"] = [{"attribute": 0, "flag": 0, "id": store.guid(), "is_default_name": True, "name": "",
                              "segments": [], "type": t["type"]} for t in plan["tracks"]]
    return apply


# ------------------------------------------------------------------ MCP client (stdlib, JSON-RPC over stdio)

class McpError(RuntimeError):
    pass


class McpClient:
    """Minimal MCP stdio client: newline-delimited JSON-RPC 2.0. One process per build."""

    def __init__(self, exe: str, env: dict | None = None, timeout: float = CALL_TIMEOUT_S):
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
        full_env = dict(os.environ)
        full_env.update(env or {})
        full_env["PYTHONUTF8"] = "1"
        full_env["PYTHONIOENCODING"] = "utf-8"
        self.timeout = timeout
        self._id = 0
        self._q: queue.Queue = queue.Queue()
        self.stderr_tail: list[str] = []
        self.proc = subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=full_env, creationflags=flags)
        threading.Thread(target=self._read_out, daemon=True, name="capcut-mcp-out").start()
        threading.Thread(target=self._read_err, daemon=True, name="capcut-mcp-err").start()

    def _read_out(self) -> None:
        for line in iter(self.proc.stdout.readline, b""):
            line = line.strip()
            if not line:
                continue
            try:
                self._q.put(json.loads(line.decode("utf-8", errors="replace")))
            except ValueError:
                continue
        self._q.put(None)

    def _read_err(self) -> None:
        for line in iter(self.proc.stderr.readline, b""):
            self.stderr_tail.append(line.decode("utf-8", errors="replace").rstrip())
            del self.stderr_tail[:-40]

    def _send(self, msg: dict) -> None:
        try:
            self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except OSError as exc:
            raise McpError(f"O servidor MCP do CapCut encerrou: {exc}. {' '.join(self.stderr_tail[-3:])}") from exc

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        rid = self._id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        end = time.monotonic() + self.timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise McpError(f"O servidor MCP do CapCut não respondeu a {method} em {self.timeout:.0f} s.")
            try:
                msg = self._q.get(timeout=min(left, 1.0))
            except queue.Empty:
                continue
            if msg is None:
                raise McpError("O servidor MCP do CapCut encerrou inesperadamente. " + " ".join(self.stderr_tail[-3:]))
            if msg.get("id") != rid:
                continue  # notifications / logs
            if "error" in msg:
                raise McpError(f"{method}: {(msg['error'] or {}).get('message')}")
            return msg.get("result") or {}

    def initialize(self) -> dict:
        res = self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "autoclip-studio", "version": "1"}})
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return res

    def call(self, name: str, args: dict | None = None) -> Any:
        res = self.request("tools/call", {"name": name, "arguments": args or {}})
        content = res.get("content") or []
        body = content[0].get("text", "") if content and isinstance(content[0], dict) else ""
        if res.get("isError"):
            raise McpError(f"{name} falhou: {body[:600]}")
        if isinstance(res.get("structuredContent"), dict) and not body:
            return res["structuredContent"]
        try:
            return json.loads(body) if body[:1] in "{[" else body
        except ValueError:
            return body

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def __enter__(self) -> "McpClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


# ------------------------------------------------------------------ build one project

def _count_tracks(doc: dict, plan: dict) -> dict:
    by_role: dict[str, list] = {}
    for t, info in zip(doc.get("tracks") or [], plan["tracks"]):
        by_role[info["role"]] = t.get("clips") or []
    main = by_role.get("main", [])
    caps = by_role.get("captions", [])
    overlaps = sum(1 for a, b in zip(caps, caps[1:]) if b["start"] < a["end"] - 1e-6)
    return {"clips": sum(1 for c in main if c.get("kind") == "video"), "captions": len(caps),
            "headline": len(by_role.get("headline", [])), "arrows": len(by_role.get("arrow", [])),
            "transitions": sum(1 for c in main if c.get("transition")),
            "tracks": len(doc.get("tracks") or []), "caption_overlaps": overlaps,
            "duration_s": round(float(doc.get("duration") or 0.0), 3)}


def build_project(plan: dict, *, root: Path, template: str, name: str, mcp_path: str, sandbox: bool = False,
                  log: Callable[[str, str], None] = lambda m, lvl="info": None,
                  on_created: Callable[[dict], None] | None = None, transition_map: dict | None = None) -> dict:
    """Clone -> MCP edits (clips, transitions, texts) -> save -> text styling -> mirror -> verify. Raises CapCutBusy
    when CapCut is running (nothing written). On any failure after the clone, the new project is removed again (it
    is ours and was never opened)."""
    root = Path(root)
    with _store_lock(root):
        return _build_locked(plan, root=root, template=template, name=name, mcp_path=mcp_path, sandbox=sandbox,
                             log=log, on_created=on_created, transition_map=transition_map)


class _store_lock:
    """Cross-process lock per draft store (a file in the temp folder, never inside CapCut's store): two AutoClip
    processes never write the registry at the same time."""

    def __init__(self, root: Path, timeout: float = 900.0):
        import hashlib
        import tempfile

        key = hashlib.sha1(os.path.normcase(str(Path(root).resolve())).encode("utf-8")).hexdigest()[:16]
        self.path = Path(tempfile.gettempdir()) / f"autoclip-capcut-{key}.lock"
        self.timeout = timeout
        self.fh = None

    def __enter__(self) -> "_store_lock":
        end = time.monotonic() + self.timeout
        self.fh = open(self.path, "a+b")
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() > end:
                    self.fh.close()
                    raise RuntimeError("Outro processo do AutoClip está gravando na pasta de projetos do CapCut.")
                time.sleep(0.5)

    def __exit__(self, *exc: Any) -> None:
        try:
            if os.name == "nt":
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self.fh.close()


def _build_locked(plan: dict, *, root: Path, template: str, name: str, mcp_path: str, sandbox: bool,
                  log: Callable[[str, str], None], on_created: Callable[[dict], None] | None,
                  transition_map: dict | None = None) -> dict:
    if not sandbox and store.capcut_pids():
        raise CapCutBusy("CapCut está aberto.")
    if store.name_taken(root, name):
        raise store.StoreError(f"Já existe um projeto do CapCut chamado {name!r}.")
    clone = store.clone_template(root, template, name, empty=True, sandbox=sandbox, customize=customize_content(plan))
    log(f"Projeto do CapCut criado a partir do modelo \"{template}\": {clone['folder']}", "info")
    if on_created:
        on_created(clone)
    folder = Path(clone["folder"])
    try:
        result = _fill(plan, root=root, folder=folder, mcp_path=mcp_path, sandbox=sandbox, log=log,
                       transition_map=transition_map)
    except BaseException as exc:
        try:
            if sandbox or not store.capcut_pids():
                store.remove_project(root, name, draft_id=clone["draft_id"], sandbox=True)
                log("O projeto incompleto do CapCut foi removido.", "info")
                clone["removed"] = True
        except Exception as rm_exc:  # never hide the original error
            log(f"Não foi possível remover o projeto incompleto: {rm_exc}", "warn")
        if isinstance(exc, store.CapCutRunning):
            raise CapCutBusy(str(exc)) from exc
        raise
    result.update({"project": name, "folder": clone["folder"], "draft_id": clone["draft_id"], "template": template})
    result["differences"] = list(plan.get("differences") or []) + list(result.get("build_differences") or [])
    return result


def _catalog_transitions(mcp: "McpClient", plan: dict, overrides: dict,
                         log: Callable[[str, str], None]) -> list[dict]:
    """The transitions of the user's REAL CapCut catalog that could serve this plan (refreshed first, so one applied
    by hand since the last build is found). capcut_catalog_search returns at most 40 hits, so every candidate name
    is searched too."""
    try:
        mcp.call("capcut_catalog_refresh")
    except McpError as exc:
        log(f"Catálogo de efeitos do CapCut não foi atualizado: {exc}", "warn")
    kinds = list(dict.fromkeys(t["kind"] for t in plan.get("transitions") or [] if not t.get("too_short")))
    queries = [""] + [c for k in kinds for c in TRANSITION_CANDIDATES.get(k, [])] + \
        [str(overrides.get(k)) for k in kinds if overrides.get(k)]
    found: dict[str, dict] = {}
    for q in dict.fromkeys(queries):
        res = mcp.call("capcut_catalog_search", {"query": q, "kind": "transition"})
        for e in (res.get("results") if isinstance(res, dict) else None) or []:
            if isinstance(e, dict) and e.get("resource_id") and e.get("name"):
                found.setdefault(str(e["resource_id"]), e)
    return list(found.values())


def _fill(plan: dict, *, root: Path, folder: Path, mcp_path: str, sandbox: bool,
          log: Callable[[str, str], None], transition_map: dict | None = None) -> dict:
    project = str(folder)
    idx = {t["role"]: i for i, t in enumerate(plan["tracks"])}
    build_diffs: list[str] = []
    applied: list[dict] = []
    with McpClient(mcp_path, env={store.ENV_ROOT: str(root)}) as mcp:
        mcp.initialize()
        probe = mcp.call("capcut_probe") or {}
        if not isinstance(probe, dict):
            probe = {}
        if probe.get("draft_root") and os.path.normcase(os.path.normpath(probe["draft_root"])) != \
                os.path.normcase(os.path.normpath(str(root))):
            raise RuntimeError(f"O MCP do CapCut apontou para outra pasta de projetos ({probe['draft_root']}).")
        if probe.get("running_pids") and not sandbox:
            raise CapCutBusy("CapCut está aberto.")
        clip_ids: list[str | None] = []
        for c in plan["clips"]:
            r = mcp.call("capcut_add_clip", {"project": project, "path": c["path"], "start": _s(c["start_us"]),
                                             "duration": _s(c["source_duration_us"]),
                                             "source_start": _s(c["source_start_us"]), "track_index": idx["main"],
                                             "speed": c["speed"]})
            clip_ids.append(r.get("clip_id") if isinstance(r, dict) else None)
            fit = c.get("fit")
            if fit and isinstance(r, dict) and r.get("clip_id"):
                if fit["mode"] == "crop":
                    mcp.call("capcut_update_clip", {"project": project, "clip_id": r["clip_id"], "scale": fit["scale"]})
                else:
                    mcp.call("capcut_set_background", {"project": project, "clip_id": r["clip_id"], "mode": fit["mode"],
                                                       "color": fit.get("color", "")})
        wanted = [t for t in plan.get("transitions") or [] if not t.get("too_short")]
        if wanted:
            overrides = dict(transition_map or {})
            entries = _catalog_transitions(mcp, plan, overrides, log)
            mapping, notes = map_transitions([t["kind"] for t in wanted], entries, overrides)
            build_diffs += notes
            log("Transições no catálogo do CapCut: " + (", ".join(sorted(e["name"] for e in entries)) or "nenhuma")
                + " | escolhidas: " + ", ".join(f"{k}->{(v or {}).get('name', 'corte')}" for k, v in mapping.items()),
                "info")
            for t in wanted:
                entry = mapping.get(t["kind"])
                cid = clip_ids[t["clip_index"]] if t["clip_index"] < len(clip_ids) else None
                if entry is None or not cid:
                    continue
                r = mcp.call("capcut_add_transition", {"project": project, "clip_id": cid,
                                                       "name": str(entry["resource_id"]),
                                                       "duration": _s(t["duration_us"])})
                applied.append({"join": t["join"], "kind": t["kind"], "name": entry["name"],
                                "resource_id": str(entry["resource_id"]),
                                "duration_s": (r or {}).get("duration") if isinstance(r, dict) else _s(t["duration_us"])})
        for a in plan["arrows"]:
            r = mcp.call("capcut_add_clip", {"project": project, "path": a["path"], "start": _s(a["start_us"]),
                                             "duration": _s(a["duration_us"]), "track_index": idx["arrow"]})
            if isinstance(r, dict) and r.get("clip_id"):
                mcp.call("capcut_update_clip", {"project": project, "clip_id": r["clip_id"], "scale": a["scale"],
                                                "position": a["position"]})
        st = plan["text_style"]
        for t in plan["texts"]:
            mcp.call("capcut_add_text", {"project": project, "text": t["text"], "start": _s(t["start_us"]),
                                         "duration": _s(t["end_us"] - t["start_us"]), "font_size": st["font_size"],
                                         "color": st["color"], "position": st["position"],
                                         "stroke_width": st["stroke_width"], "track_index": idx["captions"]})
        hl = plan["headline"]
        if hl:
            mcp.call("capcut_add_text", {"project": project, "text": hl["text"], "start": _s(hl["start_us"]),
                                         "duration": _s(hl["end_us"] - hl["start_us"]), "font_size": hl["font_size"],
                                         "color": hl["color"], "position": hl["position"],
                                         "stroke_width": hl["stroke_width"], "track_index": idx["headline"]})
        before = _count_tracks(mcp.call("capcut_timeline", {"project": project}) or {}, plan)
        saved = mcp.call("capcut_save", {"project": project})
        log(f"Projeto do CapCut salvo ({len(plan['clips'])} clipes, {len(plan['texts'])} legendas, "
            f"{len(applied)} transições).", "info")
        # fonts + per-word styling written into the saved text materials (backup + all 4 copies, CapCut closed)
        content = store.load_content(folder)
        styling = style_text_materials(content, plan)
        if styling["styled"] or styling["headline_font"]:
            mirrored = store.write_content(folder, content, sandbox=sandbox)
        else:
            mirrored = store.mirror_copies(folder, sandbox=sandbox)
        log(f"Estilo das legendas aplicado: {styling}", "info")
        if styling["skipped_non_ascii"]:
            build_diffs.append(f"O destaque/ênfase por palavra não foi aplicado em {styling['skipped_non_ascii']} "
                               "legenda(s) com acentos ou símbolos: ainda não foi confirmado como o CapCut conta "
                               "esses caracteres; a legenda fica com a fonte do estilo em uma cor só.")
        if styling["mismatch"]:
            build_diffs.append(f"{styling['mismatch']} legenda(s) ficaram sem o estilo (texto diferente do esperado).")
        content = store.load_content(folder)
        store.touch_meta(root, folder, int(content.get("duration") or 0), sandbox=sandbox)
        reread = mcp.call("capcut_discard", {"project": project}) or {}  # drops the session copy, reloads from disk
        after = _count_tracks((reread.get("reloaded") if isinstance(reread, dict) else None) or {}, plan)
    want = {**plan["counts"], "transitions": len(applied)}
    mismatch = [k for k in ("clips", "captions", "headline", "arrows", "transitions") if after.get(k) != want.get(k)]
    styled_check = check_text_styling(store.load_content(folder), plan)
    if plan["text_style"].get("font_path") and styled_check["fonts"] != styling["styled"]:
        mismatch.append("text_fonts")
    if after.get("caption_overlaps"):
        mismatch.append("caption_overlaps")
    if after.get("tracks") != len(plan["tracks"]):
        mismatch.append("tracks")
    copies = store.copies_identical(folder)
    if not copies["identical"]:
        mismatch.append("copies")
    if mismatch:
        raise RuntimeError(f"A verificação do projeto salvo falhou ({', '.join(mismatch)}): esperado {want}, "
                           f"relido {after}.")
    return {"counts": {**want, "duration_s": after.get("duration_s", want["duration_s"])}, "verified": after,
            "before_save": before, "saved": saved, "mirrored": mirrored.get("written"),
            "copies_identical": copies["identical"], "fingerprint": store.fingerprint(folder),
            "transitions": applied, "styling": {**styling, "reread": styled_check}, "build_differences": build_diffs}


# ------------------------------------------------------------------ manager (one background worker, low priority)

class CapCutManager:
    RETRY_INTERVAL_S = 30.0
    RETRY_WINDOW_S = 600.0

    def __init__(self, *, get_config: Callable[[], AppConfig], get_record: Callable[[str], dict | None],
                 set_capcut: Callable[[str, dict], None], log: Callable[..., None], manifest_path: Path,
                 assets_root: Path):
        self._get_config = get_config
        self._get_record = get_record
        self._set_capcut = set_capcut
        self._log = log
        self._manifest_path = Path(manifest_path)
        self._assets_root = Path(assets_root)
        self._lock = threading.RLock()
        self._q: queue.Queue = queue.Queue()
        self._pending: set[str] = set()
        self._wait_since: dict[str, float] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._thread: threading.Thread | None = None
        self._closed = False

    # ---- public
    def availability(self) -> dict:
        return availability(self._get_config())

    def on_job_done(self, job_id: str) -> None:
        """Called when a job becomes "done". Never raises, never blocks the caller."""
        try:
            cfg = self._get_config()
            if not getattr(cfg, "capcut_auto", False):
                return
            av = availability(cfg)
            if not av["available"]:
                self._update(job_id, {"state": "unavailable", "reason": av["reason"]})
                return
            self.request(job_id)
        except Exception as exc:
            self._log(f"CapCut: não foi possível agendar o projeto: {exc}", "warn", job_id)

    def request(self, job_id: str, *, manual: bool = False) -> dict:
        """Start (or keep) the preparation of this job's project. Idempotent: a queued/running build or a ready
        project is returned as is."""
        rec = self._get_record(job_id)
        if not rec:
            raise ValueError("Tarefa não encontrada.")
        cur = rec.get("capcut") if isinstance(rec.get("capcut"), dict) else None
        with self._lock:
            if job_id in self._pending:
                return cur or {"state": "preparing"}
            if cur and cur.get("state") == "ready" and cur.get("folder") and Path(cur["folder"]).is_dir():
                return cur
            av = availability(self._get_config())
            if not av["available"]:
                cc = {"state": "unavailable", "reason": av["reason"]}
                self._update(job_id, cc)
                return cc
            if manual or not cur or cur.get("state") != "waiting_capcut_closed":
                self._wait_since.pop(job_id, None)
            if manual:
                t = self._timers.pop(job_id, None)
                if t:
                    t.cancel()
            assets = self._assets_root / job_id
            snap = assets / "report.json"
            if not snap.is_file():
                self._snapshot_report(rec, snap)
            self._pending.add(job_id)
            cc = {"state": "preparing", "message": MSG["preparing"], "project": (cur or {}).get("project"),
                  "differences": (cur or {}).get("differences") or [], "counts": (cur or {}).get("counts")}
            self._update(job_id, cc)
            self._q.put(job_id)
            self._ensure_thread()
        return cc

    def resume_interrupted(self, records: list[dict]) -> None:
        """At start-up: builds that were preparing / waiting when the app closed are queued again."""
        for rec in records:
            cc = rec.get("capcut") if isinstance(rec.get("capcut"), dict) else None
            if rec.get("state") == "done" and cc and cc.get("state") in ("preparing", "waiting_capcut_closed"):
                try:
                    self.request(rec["id"])
                except Exception as exc:
                    self._log(f"CapCut: não foi possível retomar o projeto: {exc}", "warn", rec.get("id"))

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            for t in self._timers.values():
                t.cancel()
            self._timers.clear()
        self._q.put(None)

    def wait_idle(self, timeout: float = 600.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self._lock:
                if not self._pending:
                    return True
            time.sleep(0.2)
        return False

    # ---- internals
    def _snapshot_report(self, rec: dict, snap: Path) -> None:
        src = rec.get("report")
        if not src or not os.path.isfile(src):
            return
        try:
            data = json.loads(Path(src).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if (data.get("job") or {}).get("id") != rec.get("id"):
            return  # the folder was processed again: this report belongs to a newer job
        snap.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, snap)

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._worker, daemon=True, name="autoclip-capcut")
            self._thread.start()

    def _worker(self) -> None:
        while True:
            job_id = self._q.get()
            if job_id is None:
                return
            try:
                self._process(job_id)
            except Exception as exc:  # last resort: the job itself is never affected
                self._log(f"CapCut: erro inesperado: {exc}", "error", job_id)
                self._log(traceback.format_exc(), "debug", job_id)
                self._update(job_id, {"state": "failed", "error": _short(f"Erro inesperado: {exc}")})
            finally:
                with self._lock:
                    self._pending.discard(job_id)

    def _manifest(self) -> dict:
        try:
            d = json.loads(self._manifest_path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_manifest(self, job_id: str, entry: dict | None) -> None:
        with self._lock:
            m = self._manifest()
            if entry is None:
                m.pop(job_id, None)
            else:
                m[job_id] = entry
            self._manifest_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._manifest_path.with_name(self._manifest_path.name + ".tmp")
            tmp.write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self._manifest_path)

    def _update(self, job_id: str, cc: dict) -> None:
        cc = {k: v for k, v in cc.items() if v is not None}
        cc["updated"] = time.time()
        try:
            self._set_capcut(job_id, cc)
        except Exception as exc:
            self._log(f"CapCut: não foi possível atualizar o estado: {exc}", "debug", job_id)
        rec = self._get_record(job_id) or {}
        rp = rec.get("report")
        if rp and os.path.isfile(rp):  # mirror the state into report.json (only this job's report)
            try:
                data = json.loads(Path(rp).read_text(encoding="utf-8"))
                if (data.get("job") or {}).get("id") == job_id:
                    data["capcut"] = cc
                    tmp = Path(rp).with_name(Path(rp).name + ".capcut-tmp")
                    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                    os.replace(tmp, rp)
            except (OSError, ValueError):
                pass

    def _file_log(self, job_id: str) -> Callable[[str, str], None]:
        path = self._assets_root / job_id / "capcut.log"

        def log(message: str, level: str = "info") -> None:
            self._log(f"CapCut: {message}", level, job_id)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{level.upper()}] {message}\n")
            except OSError:
                pass
        return log

    def _schedule_retry(self, job_id: str) -> bool:
        with self._lock:
            if self._closed:
                return False
            first = self._wait_since.setdefault(job_id, time.monotonic())
            if time.monotonic() - first + self.RETRY_INTERVAL_S > self.RETRY_WINDOW_S:
                return False

            def fire() -> None:
                with self._lock:
                    self._timers.pop(job_id, None)
                    if self._closed:
                        return
                rec = self._get_record(job_id) or {}
                cc = rec.get("capcut") or {}
                if cc.get("state") == "waiting_capcut_closed":
                    try:
                        self.request(job_id)
                    except Exception as exc:
                        self._log(f"CapCut: nova tentativa falhou: {exc}", "warn", job_id)

            t = threading.Timer(self.RETRY_INTERVAL_S, fire)
            t.daemon = True
            self._timers[job_id] = t
            t.start()
            return True

    def _process(self, job_id: str) -> None:
        log = self._file_log(job_id)
        rec = self._get_record(job_id)
        if not rec or rec.get("state") != "done":
            self._update(job_id, {"state": "failed", "error": "A tarefa não está concluída."})
            return
        cfg = self._get_config()
        av = availability(cfg)
        if not av["available"]:
            self._update(job_id, {"state": "unavailable", "reason": av["reason"]})
            return
        root = Path(av["draft_root"])
        assets = self._assets_root / job_id
        snap = assets / "report.json"
        if not snap.is_file():
            self._snapshot_report(rec, snap)
        if not snap.is_file():
            self._update(job_id, {"state": "failed", "error": "O relatório desta tarefa não está mais disponível "
                                                               "(a pasta foi processada de novo ou o cache foi limpo)."})
            return
        report = json.loads(snap.read_text(encoding="utf-8"))
        name_base = project_name(rec.get("name") or Path(rec.get("folder") or "").name, job_id)

        # one project per job: a finished one is kept, a half-made one of ours is cleaned before rebuilding
        prev = self._manifest().get(job_id) or {}
        if prev.get("state") == "ready" and prev.get("folder") and Path(prev["folder"]).is_dir():
            self._update(job_id, {"state": "ready", "project": prev.get("name"), "folder": prev.get("folder"),
                                  "differences": prev.get("differences") or [], "counts": prev.get("counts"),
                                  "message": MSG["ready"].format(name=prev.get("name"))})
            return
        if store.capcut_pids():
            self._waiting(job_id, log)
            return
        if prev.get("state") == "building" and prev.get("folder") and Path(prev["folder"]).is_dir():
            try:
                store.remove_project(Path(prev.get("root") or root), prev["name"], draft_id=prev.get("draft_id"))
                log(f"Projeto incompleto anterior removido: {prev['name']}", "info")
            except Exception as exc:
                self._update(job_id, {"state": "failed", "error": f"Há um projeto incompleto desta tarefa que não pôde "
                                                                   f"ser removido: {exc}"})
                return
            self._save_manifest(job_id, None)

        try:
            template = pick_template(root, getattr(cfg, "capcut_template", ""))
            plan = build_plan(report, assets, fonts_dir=self._assets_root / "fonts")
        except Exception as exc:
            log(f"Falha ao planejar o projeto: {exc}", "error")
            self._update(job_id, {"state": "failed", "error": _short(str(exc))})
            return
        name = name_base
        n = 2
        while store.name_taken(root, name):
            name = f"{name_base} ({n})"
            n += 1
        try:
            (assets / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass
        log(f"Preparando \"{name}\": {plan['counts']}", "info")

        def created(clone: dict) -> None:
            self._save_manifest(job_id, {"state": "building", "name": name, "folder": clone["folder"],
                                         "draft_id": clone["draft_id"], "root": str(root), "created": time.time()})

        # recorded BEFORE the copy: if the app dies mid-clone, the next attempt removes the half-made folder
        self._save_manifest(job_id, {"state": "building", "name": name, "folder": store.posix(root / name),
                                     "draft_id": None, "root": str(root), "created": time.time()})
        try:
            res = build_project(plan, root=root, template=template, name=name, mcp_path=av["mcp_path"], log=log,
                                on_created=created,
                                transition_map=dict(getattr(cfg, "capcut_transition_map", None) or {}))
        except CapCutBusy:
            entry = self._manifest().get(job_id) or {}
            if entry and not Path(entry.get("folder") or "").is_dir():
                self._save_manifest(job_id, None)  # rolled back: nothing of ours is left in the store
            self._waiting(job_id, log)
            return
        except Exception as exc:
            entry = self._manifest().get(job_id) or {}
            if entry and not Path(entry.get("folder") or "").is_dir():
                self._save_manifest(job_id, None)
            log(f"Falha ao preparar o projeto: {exc}", "error")
            self._update(job_id, {"state": "failed", "error": _short(str(exc)), "project": None,
                                  "differences": plan.get("differences")})
            return
        diffs = res.get("differences") or plan["differences"]
        self._save_manifest(job_id, {"state": "ready", "name": name, "folder": res["folder"], "draft_id": res["draft_id"],
                                     "root": str(root), "created": time.time(), "fingerprint": res.get("fingerprint"),
                                     "differences": diffs, "counts": res["counts"],
                                     "transitions": res.get("transitions") or []})
        self._wait_since.pop(job_id, None)
        log(f"Projeto pronto: \"{name}\" ({res['counts']})", "success")
        self._update(job_id, {"state": "ready", "project": name, "folder": res["folder"],
                              "differences": diffs, "counts": res["counts"],
                              "message": MSG["ready"].format(name=name)})

    def _waiting(self, job_id: str, log: Callable[[str, str], None]) -> None:
        auto = self._schedule_retry(job_id)
        log("CapCut está aberto; o projeto será preparado quando ele for fechado." if auto else
            "CapCut continua aberto; feche-o e clique em Tentar de novo.", "warn")
        self._update(job_id, {"state": "waiting_capcut_closed", "reason": MSG["waiting"] if auto else MSG["waiting_stopped"],
                              "auto_retry": auto})


def open_capcut() -> str | None:
    """Launch CapCut (no deep link exists: the user picks the project in CapCut's list). Returns the exe or None."""
    exe = store.find_capcut_exe()
    if not exe:
        return None
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen([exe], cwd=str(Path(exe).parent), creationflags=flags, close_fds=True)
    return exe


__all__ = ["DEFAULT_MCP_PATH", "STATES", "EDITABLE", "availability", "resolve_mcp_path",
           "pick_template", "project_name", "caption_chunks", "caption_segments", "build_plan", "build_project",
           "McpClient", "McpError", "CapCutBusy", "CapCutManager", "open_capcut"]
