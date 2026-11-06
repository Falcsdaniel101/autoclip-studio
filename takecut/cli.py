"""Command line: python -m takecut.cli FOLDER [FOLDER...] [options] — processes folders synchronously."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import APP_NAME, __version__
from .events import EventBus
from .models import (
    ENGINES,
    LANGUAGE_RE,
    ORIENTATIONS,
    SECTIONS,
    WHISPER_MODELS,
    AppConfig,
    FolderItem,
    Settings,
    deep_merge,
)
from .paths import config_dir, profiles_dir

APP_PREFIXES = ("app", "config")


class CliError(Exception):
    pass


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise CliError(f"Não foi possível ler {path}: {exc}") from exc


def load_app_config() -> AppConfig:
    data = _load_json(config_dir() / "app_config.json")
    return AppConfig.from_dict(data if isinstance(data, dict) else {})


def _settings_payload(data: Any) -> dict:
    if isinstance(data, dict) and isinstance(data.get("settings"), dict):
        return data["settings"]
    return data if isinstance(data, dict) else {}


def load_settings(profile: str | None) -> Settings:
    if profile:
        name = profile.strip()
        if not name or any(c in name for c in "/\\:") or name in (".", ".."):
            raise CliError(f"Nome de perfil inválido: {profile!r}")
        path = profiles_dir() / f"{name}.json"
        data = _load_json(path)
        if data is None:
            available = sorted(p.stem for p in profiles_dir().glob("*.json"))
            hint = f" Perfis disponíveis: {', '.join(available)}." if available else ""
            raise CliError(f"Perfil \"{name}\" não encontrado.{hint}")
        return Settings().merged(_settings_payload(data))
    data = _load_json(config_dir() / "settings.json")
    return Settings().merged(_settings_payload(data))


def _split_list(text: str) -> list[str]:
    return [x.strip().strip("'\"").strip() for x in text.split(",") if x.strip().strip("'\"").strip()]


def parse_value(raw: str, current: Any = None) -> Any:
    """JSON when possible; lists also as "a,b" or "[a,b]" (shells often strip the inner quotes)."""
    try:
        value = json.loads(raw)
    except ValueError:
        value = raw
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            value = _split_list(s[1:-1])
    if isinstance(current, list) and isinstance(value, str):
        value = _split_list(value)
    elif isinstance(current, str) and isinstance(value, (int, float, bool)):
        value = raw
    return value


def _nested(path: list[str], value: Any) -> dict:
    out: Any = value
    for key in reversed(path):
        out = {key: out}
    return out


def _check_path(base: dict, path: list[str], full: str) -> Any:
    node: Any = base
    for key in path:
        if not isinstance(node, dict) or key not in node:
            raise CliError(f"Chave desconhecida em --set: {full}")
        node = node[key]
    return node


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) < 1e-6
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()
    return a == b


def apply_sets(settings: Settings, cfg: AppConfig, items: list[str],
               warn: Callable[[str], None] | None = None) -> tuple[Settings, AppConfig]:
    s_patch: dict = {}
    c_patch: dict = {}
    s_base, c_base = settings.to_dict(), cfg.to_dict()
    requested: dict[str, tuple[bool, list[str], str, Any]] = {}
    for item in items:
        if "=" not in item:
            raise CliError(f"Use --set chave.caminho=valor (recebido: {item!r})")
        key, raw = item.split("=", 1)
        key = key.strip()
        parts = [p for p in key.split(".") if p]
        if not parts:
            raise CliError(f"Chave vazia em --set: {item!r}")
        if parts[0] in APP_PREFIXES:
            parts = parts[1:]
            if not parts:
                raise CliError(f"Chave vazia em --set: {item!r}")
            value = parse_value(raw, _check_path(c_base, parts, key))
            c_patch = deep_merge(c_patch, _nested(parts, value))
            requested[key] = (True, parts, raw, value)
        elif parts[0] in SECTIONS:
            value = parse_value(raw, _check_path(s_base, parts, key))
            s_patch = deep_merge(s_patch, _nested(parts, value))
            requested[key] = (False, parts, raw, value)
        else:
            raise CliError(f"Chave desconhecida em --set: {key} (use uma seção: {', '.join(SECTIONS)} ou app.<opção>)")
    settings, cfg = settings.merged(s_patch), cfg.merged(c_patch)
    if warn is not None:
        s_now, c_now = settings.to_dict(), cfg.to_dict()
        for key, (is_app, parts, raw, value) in requested.items():
            final = _check_path(c_now if is_app else s_now, parts, key)
            if not isinstance(final, dict) and not _same(final, value):
                warn(f"{key}: o valor {raw!r} não é válido ou está fora do limite; usando {json.dumps(final, ensure_ascii=False)}.")
    return settings, cfg


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m takecut.cli",
        description=f"{APP_NAME} {__version__} — transforma pastas de takes em vídeos finais (1 pasta = 1 vídeo).",
    )
    p.add_argument("folders", nargs="+", metavar="PASTA", help="pastas com os takes (em ordem natural)")
    p.add_argument("--profile", metavar="NOME", help="perfil salvo a usar (padrão: configurações atuais)")
    p.add_argument("--language", metavar="IDIOMA",
                   help="idioma da fala destas pastas (ex.: pt, en, es, auto); tem prioridade sobre o perfil")
    p.add_argument("--orientation", choices=ORIENTATIONS, help="formato do vídeo final")
    p.add_argument("--engine", choices=ENGINES, help="motor de transcrição")
    p.add_argument("--model", choices=WHISPER_MODELS, help="modelo do Whisper local")
    p.add_argument("--out", metavar="PASTA", help="pasta de saída")
    p.add_argument("--headline", metavar="TEXTO", help="texto do título para estes vídeos")
    p.add_argument("--set", dest="sets", action="append", default=[], metavar="CHAVE=VALOR",
                   help="altera uma configuração, ex.: --set export.speed=1.25 --set captions.style=karaoke "
                        "--set app.fallback_to_local=false")
    p.add_argument("--debug", action="store_true", help="mostra mensagens de depuração")
    return p


def _fmt_event(ev: dict) -> str:
    stamp = time.strftime("%H:%M:%S", time.localtime(ev.get("ts", time.time())))
    level = str(ev.get("level", "info")).upper()
    job = f" [{ev['job_name']}]" if ev.get("job_name") else ""
    return f"{stamp} {level:<7}{job} {ev.get('message', '')}"


def _drain(bus: EventBus, since: int, debug: bool, stages: dict[str, str]) -> int:
    while True:
        res = bus.poll(since)
        events = res["events"]
        if not events:
            return since
        for ev in events:
            if ev["type"] == "log":
                if ev.get("level") == "debug" and not debug:
                    continue
                print(_fmt_event(ev), flush=True)
            elif ev["type"] == "job":
                job = ev.get("job") or {}
                key = f"{job.get('state')}/{job.get('stage')}"
                if stages.get(job.get("id", "")) != key and job.get("state") == "running":
                    stages[job.get("id", "")] = key
                    print(f"          [{job.get('name')}] {job.get('message', '')} · {job.get('progress', 0) * 100:.0f}%",
                          flush=True)
        since = res["last_seq"]


def _summary(job: dict) -> str:
    state = job.get("state")
    if state == "done":
        dur = (job.get("stats") or {}).get("output_duration") or (job.get("stats") or {}).get("final_duration")
        extra = f" ({dur:.1f} s)" if isinstance(dur, (int, float)) else ""
        return f"[OK]        {job.get('name')} -> {job.get('output')}{extra}"
    if state == "cancelled":
        return f"[CANCELADO] {job.get('name')}"
    err = job.get("error") or {}
    return f"[FALHOU]    {job.get('name')}: ({err.get('kind', '?')}) {err.get('message', job.get('message', ''))}"


def run(args: argparse.Namespace) -> int:
    from .pipeline import JobRunner

    language = (args.language or "").strip()
    if language and not LANGUAGE_RE.fullmatch(language):
        raise CliError(f"Idioma inválido: {args.language!r}. Use um código como pt, en, es, pt-BR ou auto.")
    cfg = load_app_config()
    settings = load_settings(args.profile)
    if args.orientation:
        settings = settings.merged({"format": {"orientation": args.orientation}})
    patch: dict = {}
    if args.engine:
        patch["engine"] = args.engine
    if args.model:
        patch["whisper_model"] = args.model
    if args.out:
        patch["output_dir"] = os.path.abspath(args.out)
    cfg = cfg.merged(patch)
    settings, cfg = apply_sets(settings, cfg, args.sets, warn=lambda m: print(f"Aviso: {m}", file=sys.stderr, flush=True))

    bus = EventBus()
    runner = JobRunner(bus, lambda: cfg)
    jobs = []
    seen = set()
    for folder in args.folders:
        item = FolderItem(path=os.path.abspath(folder), profile=(args.profile or "").strip(),
                          headline_text=args.headline, language=language)
        job = runner.submit(item, settings)
        if job.id not in seen:
            seen.add(job.id)
            jobs.append(job)
    print(f"{APP_NAME} {__version__}: {len(jobs)} vídeo(s) na fila.", flush=True)
    since = 0
    stages: dict[str, str] = {}
    try:
        while not runner.wait(timeout=0.3):
            since = _drain(bus, since, args.debug, stages)
    except KeyboardInterrupt:
        print("Cancelando…", flush=True)
        runner.cancel_all()
        runner.wait(timeout=120)
        _drain(bus, since, args.debug, stages)
        runner.shutdown()
        return 130
    since = _drain(bus, since, args.debug, stages)
    runner.shutdown()
    print("", flush=True)
    ok = True
    for job in jobs:
        d = job.to_dict()
        print(_summary(d), flush=True)
        ok = ok and d.get("state") == "done"
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run(args)
    except CliError as exc:
        print(f"Erro: {exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())
