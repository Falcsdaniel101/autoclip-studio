"""Teste real do INSTALADOR com dois usuarios independentes (Fase 5 da distribuicao).

    python packaging\\test_two_users.py "<pasta de teste vazia>" [--setup build\\installer\\AutoClipStudio_Setup.exe]

Instala com o AutoClipStudio_Setup.exe numa pasta de teste, simula dois usuarios do Windows (cada um com as PROPRIAS
pastas LocalAppData, AppData, Videos e TEMP — o que o AutoClip usa para separar usuarios), roda os dois AO MESMO TEMPO com
um PATH so do Windows (sem Python, FFmpeg nem Node do computador) e confere: transcricao Whisper de verdade (modelo baixado
no primeiro uso para a pasta de CADA usuario), videos na pasta certa, um nao enxerga projetos/configuracoes/token do
outro, a timeline exporta, nenhum caminho do computador de desenvolvimento, reinstalar (atualizar) nao apaga dados e
desinstalar remove so o programa. Sai com codigo != 0 se algo falhar.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "Videos"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    detail = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)[:300]
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'OK ' if ok else 'FALHOU'}] {name}{(' — ' + detail) if detail else ''}", flush=True)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class User:
    def __init__(self, base: Path, name: str, exe: Path):
        self.name = name
        self.profile = base / "users" / name
        self.local = self.profile / "AppData" / "Local"
        self.roaming = self.profile / "AppData" / "Roaming"
        self.temp = self.local / "Temp"
        for d in (self.local, self.roaming, self.temp, self.profile / "Videos", self.profile / "Desktop"):
            d.mkdir(parents=True, exist_ok=True)
        self.home = self.local / "AutoClip Studio"
        self.videos = self.profile / "Videos" / "AutoClip Studio"
        self.takes = self.profile / "Desktop" / f"Video do {name}"
        self.takes.mkdir(parents=True, exist_ok=True)
        for f in ("01.mp4", "02.mp4"):
            shutil.copy2(FIXTURES / f, self.takes / f)
        self.exe = exe
        self.proc: subprocess.Popen | None = None
        self.info: dict = {}

    def env(self) -> dict:
        windir = os.environ.get("SystemRoot", r"C:\Windows")
        return {
            "SystemRoot": windir, "WINDIR": windir, "SystemDrive": os.environ.get("SystemDrive", "C:"),
            "PATH": f"{windir}\\System32;{windir};{windir}\\System32\\Wbem",
            "PATHEXT": ".COM;.EXE;.BAT;.CMD", "COMSPEC": f"{windir}\\System32\\cmd.exe",
            "USERPROFILE": str(self.profile), "HOMEDRIVE": str(self.profile)[:2], "HOMEPATH": str(self.profile)[2:],
            "LOCALAPPDATA": str(self.local), "APPDATA": str(self.roaming), "TEMP": str(self.temp), "TMP": str(self.temp),
            "USERNAME": f"teste_{self.name}", "NUMBER_OF_PROCESSORS": os.environ.get("NUMBER_OF_PROCESSORS", "4"),
            "PROCESSOR_ARCHITECTURE": "AMD64", "AUTOCLIP_CAPCUT_DISABLE": "1",
        }

    def start(self) -> None:
        self.proc = subprocess.Popen([str(self.exe), "--headless", "--idle-minutes", "15"], env=self.env(),
                                     cwd=str(self.exe.parent), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        disc = self.home / "config" / "backend.json"
        end = time.monotonic() + 90
        while time.monotonic() < end:
            if disc.is_file():
                try:
                    self.info = json.loads(disc.read_text(encoding="utf-8-sig"))
                    self.call("get_state")
                    return
                except Exception:
                    pass
            time.sleep(0.5)
        raise RuntimeError(f"o AutoClip do usuario {self.name} nao subiu")

    def call(self, method: str, *args, token: str | None = None, port: int | None = None):
        p = port or self.info["port"]
        body = json.dumps({"args": list(args)}).encode("utf-8")
        req = urllib.request.Request(f"http://127.0.0.1:{p}/api/{method}", data=body, headers={
            "Content-Type": "application/json", "X-TakeCut-Token": token or self.info["token"]})
        with urllib.request.urlopen(req, timeout=300) as r:
            env = json.load(r)
        if not env.get("ok"):
            raise RuntimeError(f"{method}: {env.get('error')}")
        return env.get("data")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("base")
    ap.add_argument("--setup", default=str(ROOT / "build" / "installer" / "AutoClipStudio_Setup.exe"))
    args = ap.parse_args()
    base = Path(args.base).resolve()
    if base.exists() and any(base.iterdir()):
        sys.exit(f"use uma pasta vazia: {base}")
    base.mkdir(parents=True, exist_ok=True)
    setup = Path(args.setup).resolve()
    install = base / "Programs" / "AutoClip Studio"

    # ---- instalar (o instalador de verdade, silencioso, numa pasta de teste)
    t0 = time.monotonic()
    rc = subprocess.run([str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", f"/DIR={install}",
                         "/MERGETASKS=!desktopicon", f"/LOG={base / 'install.log'}"]).returncode
    exe = install / "AutoClip Studio.exe"
    check("instalador termina sem erro", rc == 0 and exe.is_file(), f"código {rc}, {time.monotonic() - t0:.0f} s")
    for rel in ("_internal/bin/ffmpeg.exe", "_internal/bin/ffprobe.exe", "_internal/bin/node.exe",
                "_internal/frontend/timeline.html", "_internal/timeline/engine.cjs", "licenses/FFmpeg-LICENSE.txt",
                "THIRD_PARTY_NOTICES.txt", "unins000.exe"):
        check(f"instalado: {rel}", (install / rel).is_file())

    users = [User(base, "Ana", exe), User(base, "Bruno", exe)]
    try:
        for u in users:
            u.start()
        a, b = users
        check("os dois iniciam ao mesmo tempo", a.info["port"] != b.info["port"],
              f"portas {a.info['port']} e {b.info['port']}")
        for u in users:
            st = u.call("get_system_info")
            check(f"{u.name}: FFmpeg do instalador", str(st["ffmpeg"].get("path", "")).startswith(str(install)),
                  st["ffmpeg"].get("path", ""))
            check(f"{u.name}: dados na pasta dele", Path(st["home_dir"]) == u.home, st["home_dir"])
            u.call("update_app_config", {"whisper_model": "tiny"})
            u.call("add_folders", [str(u.takes)])
        # configuracao de um nao muda a do outro
        a.call("update_app_config", {"whisper_model": "tiny", "network_timeout_s": 41})
        cfg_b = b.call("get_state")["app_config"]
        check("configuração do Ana não aparece no Bruno", cfg_b.get("network_timeout_s") != 41)

        # ---- processar os dois em paralelo (Whisper de verdade, modelo baixado no primeiro uso)
        jobs = {}
        for u in users:
            started = u.call("start_processing")
            jobs[u.name] = started[0]["id"]
        end = time.monotonic() + 1500
        done: dict[str, dict] = {}
        while time.monotonic() < end and len(done) < 2:
            for u in users:
                if u.name in done:
                    continue
                job = u.call("get_job", jobs[u.name])
                if job["state"] in ("done", "failed", "cancelled"):
                    done[u.name] = job
            time.sleep(2)
        for u in users:
            job = done.get(u.name) or {}
            out = Path(job.get("output") or "")
            check(f"{u.name}: vídeo processado com transcrição Whisper", job.get("state") == "done", job.get("error") or "")
            check(f"{u.name}: vídeo na pasta Vídeos dele", out.is_file() and out.parent == u.videos, str(out))
            model = u.home / "models" / "whisper" / "models--Systran--faster-whisper-tiny"
            check(f"{u.name}: modelo Whisper baixado na pasta dele", model.is_dir())
            check(f"{u.name}: log próprio", (u.home / "logs" / "backend.log").is_file())
            words = (job.get("stats") or {}).get("caption_events") or 0
            check(f"{u.name}: legendas geradas pela transcrição", words > 0, f"{words} eventos")

        # ---- um nao enxerga o outro
        try:
            a.call("get_state", token=a.info["token"], port=b.info["port"])
            check("token do Ana recusado no AutoClip do Bruno", False)
        except urllib.error.HTTPError as exc:
            check("token do Ana recusado no AutoClip do Bruno", exc.code == 403, f"HTTP {exc.code}")
        outs_a = [o["path"] for o in a.call("list_outputs")]
        tl_a = [v["path"] for v in a.call("timeline_videos")["videos"]]
        check("Ana não vê os vídeos do Bruno", all(str(b.profile) not in p for p in outs_a + tl_a), f"{len(outs_a)} vídeo(s)")
        check("Bruno não vê os vídeos da Ana", all(str(a.profile) not in o["path"] for o in b.call("list_outputs")))
        check("pastas de dados separadas", a.home != b.home and not str(a.home).startswith(str(b.profile)))

        # ---- timeline (Node do instalador) exporta na pasta do original
        video = done["Ana"]["output"]
        opened = a.call("timeline_open", video)
        check("Ana: timeline reconstrói a montagem do AutoClip", opened["project"]["origin"]["kind"] == "AUTOCLIP_REPORT")
        exp = a.call("timeline_export", opened["key"])
        end = time.monotonic() + 600
        st = {}
        while time.monotonic() < end:
            st = a.call("timeline_export_status", opened["key"])
            if st["status"] in ("COMPLETED", "FAILED", "CANCELLED"):
                break
            time.sleep(1)
        copied = Path(st.get("copiedTo") or "")
        check("Ana: timeline exporta na mesma pasta", st.get("status") == "COMPLETED" and copied.parent == a.videos,
              st.get("error") or str(copied))

        # ---- nenhum caminho do computador de desenvolvimento
        dev = [str(ROOT).lower(), "faceless ai meta", "falcs-content-os", "nvm4w"]
        hits = []
        for u in users:
            for f in u.home.rglob("*.json"):
                text = f.read_text(encoding="utf-8", errors="replace").lower()
                hits += [f"{f.name}: {d}" for d in dev if d in text]
        check("nenhum caminho do PC de desenvolvimento nos dados", not hits, "; ".join(hits[:3]))
    finally:
        for u in users:
            u.stop()

    # ---- atualizar (reinstalar por cima) nao apaga dados
    keep = {p: sha(p) for u in users for p in [*u.videos.glob("*.mp4"), u.home / "config" / "app_config.json"] if p.is_file()}
    marker = install / "_internal" / "arquivo-da-versao-anterior.txt"
    marker.write_text("x", encoding="utf-8")
    rc = subprocess.run([str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", f"/DIR={install}",
                         "/MERGETASKS=!desktopicon"]).returncode
    check("atualização instala por cima", rc == 0 and exe.is_file(), f"código {rc}")
    check("atualização troca os arquivos do programa", not marker.exists())
    check("atualização não apaga vídeos nem configurações",
          all(p.is_file() and sha(p) == h for p, h in keep.items()), f"{len(keep)} arquivo(s) conferido(s)")
    users[0].start()
    try:
        check("depois da atualização o app abre com os dados", len(users[0].call("list_outputs")) >= 2)
    finally:
        users[0].stop()

    # ---- desinstalar remove so o programa
    rc = subprocess.run([str(install / "unins000.exe"), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]).returncode
    for _ in range(40):
        if not exe.exists():
            break
        time.sleep(0.5)
    check("desinstalação remove o programa", rc == 0 and not exe.exists(), f"código {rc}")
    check("desinstalação mantém projetos, configurações e vídeos",
          all(p.is_file() and sha(p) == h for p, h in keep.items()) and all((u.home / "timeline").is_dir() or u.name == "Bruno" for u in users))

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} de {len(RESULTS)} verificações passaram")
    (base / "resultado.json").write_text(json.dumps([{"teste": n, "ok": o, "detalhe": d} for n, o, d in RESULTS],
                                                    ensure_ascii=False, indent=1), encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
