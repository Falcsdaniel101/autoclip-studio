# -*- mode: python ; coding: utf-8 -*-
# PyInstaller: AutoClip Studio como programa Windows (pasta "onedir", sem console). Use packaging\build.py, que
# tambem copia o FFmpeg e o Node para _internal\bin e gera o instalador.
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

ROOT = Path(SPECPATH).resolve().parent  # noqa: F821 (SPECPATH vem do PyInstaller)

datas = [
    (str(ROOT / "frontend"), "frontend"),
    (str(ROOT / "fonts"), "fonts"),
    (str(ROOT / "assets"), "assets"),
    (str(ROOT / "timeline"), "timeline"),
]
datas += collect_data_files("faster_whisper")  # o modelo do VAD (silero) que o faster-whisper carrega
binaries = collect_dynamic_libs("ctranslate2")

a = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=["takecut.transcribe.local_whisper", "takecut.transcribe.assemblyai", "clr"],
    excludes=["pytest", "_pytest", "mcp", "tkinter", "matplotlib", "IPython", "torch", "tensorflow"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AutoClip Studio",
    icon=str(ROOT / "assets" / "autoclip.ico"),
    console=False,
    version=str(ROOT / "build" / "version_info.txt"),
)
coll = COLLECT(exe, a.binaries, a.datas, name="AutoClip Studio")
