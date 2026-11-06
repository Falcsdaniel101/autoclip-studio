"""Gera o AutoClip Studio para distribuir: o programa (PyInstaller) e o instalador AutoClipStudio_Setup.exe (Inno Setup).

    .venv\\Scripts\\python.exe packaging\\build.py            # programa + instalador
    .venv\\Scripts\\python.exe packaging\\build.py --no-installer

Precisa (uma vez): PyInstaller no .venv, Inno Setup 6 (ISCC.exe), e em build\\vendor:
  ffmpeg\\<ffmpeg-n9.0-...-win64-gpl-shared-9.0>\\bin (BtbN/FFmpeg-Builds, conferido pelo SHA-256 publicado)
  webview2\\MicrosoftEdgeWebview2Setup.exe (Microsoft)
O Node.js vem do PATH (node.exe + LICENSE). Saida: dist\\AutoClip Studio\\ e build\\installer\\AutoClipStudio_Setup.exe.
Nenhum dado de usuario entra no pacote: so o codigo, a interface, as fontes, os icones e os programas acima.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist" / "AutoClip Studio"
INTERNAL = DIST / "_internal"
VENDOR = ROOT / "build" / "vendor"


def version() -> str:
    ns: dict = {}
    exec((ROOT / "takecut" / "__init__.py").read_text(encoding="utf-8"), ns)
    return str(ns["__version__"])


def write_version_info(ver: str) -> Path:
    parts = [int(p) for p in (ver.split(".") + ["0", "0", "0"])[:4]]
    text = f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={tuple(parts)}, prodvers={tuple(parts)}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1,
                    subtype=0x0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('041604B0', [
      StringStruct('CompanyName', 'Daniel Falcão'),
      StringStruct('FileDescription', 'AutoClip Studio'),
      StringStruct('FileVersion', '{ver}'),
      StringStruct('InternalName', 'AutoClip Studio'),
      StringStruct('LegalCopyright', 'Made by Daniel Falcão'),
      StringStruct('OriginalFilename', 'AutoClip Studio.exe'),
      StringStruct('ProductName', 'AutoClip Studio'),
      StringStruct('ProductVersion', '{ver}')])]),
    VarFileInfo([VarStruct('Translation', [1046, 1200])])]
)
"""
    out = ROOT / "build" / "version_info.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return out


def ffmpeg_bin() -> Path:
    found = sorted((VENDOR / "ffmpeg").glob("ffmpeg-*-win64-gpl-shared-*/bin/ffmpeg.exe"))
    if not found:
        sys.exit("FFmpeg nao encontrado em build\\vendor\\ffmpeg (ffmpeg-*-win64-gpl-shared-*\\bin).")
    return found[-1].parent


def node_exe() -> Path:
    exe = shutil.which("node")
    if not exe:
        sys.exit("node.exe nao encontrado no PATH (a timeline precisa dele).")
    return Path(exe).resolve()


def iscc() -> Path:
    for base in (os.environ.get("LOCALAPPDATA", ""), os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", "")):
        for cand in (Path(base) / "Programs" / "Inno Setup 6" / "ISCC.exe", Path(base) / "Inno Setup 6" / "ISCC.exe"):
            if base and cand.is_file():
                return cand
    sys.exit("ISCC.exe (Inno Setup 6) nao encontrado.")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-installer", action="store_true")
    args = ap.parse_args()
    ver = version()
    for needed in (ROOT / "frontend" / "timeline" / "editor.js", ROOT / "timeline" / "engine.cjs"):
        if not needed.is_file():
            sys.exit(f"falta {needed.relative_to(ROOT)} (no Content Factory: npm run autoclip:timeline)")
    write_version_info(ver)

    print(f"== PyInstaller ({ver})")
    subprocess.run([sys.executable, "-m", "PyInstaller", str(ROOT / "packaging" / "autoclip.spec"), "--noconfirm", "--clean",
                    "--distpath", str(ROOT / "dist"), "--workpath", str(ROOT / "build" / "pyinstaller")], check=True, cwd=ROOT)

    print("== FFmpeg e Node em _internal\\bin")
    bin_dir = INTERNAL / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    src = ffmpeg_bin()
    for f in src.iterdir():
        if f.name.lower() in ("ffmpeg.exe", "ffprobe.exe") or f.suffix.lower() == ".dll":
            shutil.copy2(f, bin_dir / f.name)
    node = node_exe()
    shutil.copy2(node, bin_dir / "node.exe")

    print("== licencas")
    lic = DIST / "licenses"
    lic.mkdir(exist_ok=True)
    shutil.copy2(src.parent / "LICENSE.txt", lic / "FFmpeg-LICENSE.txt")
    if (node.parent / "LICENSE").is_file():
        shutil.copy2(node.parent / "LICENSE", lic / "Node-LICENSE.txt")
    if (ROOT / "fonts" / "licenses").is_dir():
        shutil.copytree(ROOT / "fonts" / "licenses", lic / "fonts", dirs_exist_ok=True)
    shutil.copy2(ROOT / "packaging" / "THIRD_PARTY_NOTICES.txt", DIST / "THIRD_PARTY_NOTICES.txt")

    size = sum(p.stat().st_size for p in DIST.rglob("*") if p.is_file())
    print(f"   programa: {DIST} ({size / 1024 / 1024:.0f} MB)")
    if args.no_installer:
        return 0

    print("== Inno Setup")
    subprocess.run([str(iscc()), f"/DAppVersion={ver}", "/Qp", str(ROOT / "packaging" / "AutoClipStudio.iss")], check=True, cwd=ROOT / "packaging")
    setup = ROOT / "build" / "installer" / "AutoClipStudio_Setup.exe"
    print(f"   instalador: {setup} ({setup.stat().st_size / 1024 / 1024:.0f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
