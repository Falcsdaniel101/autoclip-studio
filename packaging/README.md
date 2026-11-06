# Distribuir o AutoClip Studio (gerar o instalador)

Para quem gera a versão: o resultado é `build\installer\AutoClipStudio_Setup.exe` (instruções para quem instala:
[INSTALACAO.md](INSTALACAO.md)).

## Uma vez por computador

- PyInstaller no `.venv`: `.venv\Scripts\python.exe -m pip install "pyinstaller>=6.10"`
- Inno Setup 6, instalado para o seu usuário (`ISCC.exe` em `%LOCALAPPDATA%\Programs\Inno Setup 6`).
- Em `build\vendor\` (fora do instalador, só para montar):
  - `ffmpeg\ffmpeg-n9.0-latest-win64-gpl-shared-9.0\` — de https://github.com/BtbN/FFmpeg-Builds/releases (confira o
    SHA-256 com o `checksums.sha256` da mesma página). Versão GPL: tem o x264, que o AutoClip e a timeline usam.
  - `webview2\MicrosoftEdgeWebview2Setup.exe` — https://go.microsoft.com/fwlink/p/?LinkId=2124703
- Node.js no PATH (o `node.exe` e o `LICENSE` dele vão para o pacote).

## A cada versão

1. Se o editor da timeline mudou no Content Factory: `npm run autoclip:timeline` (lá).
2. Suba o número em `takecut/__init__.py` (`__version__`).
3. `.venv\Scripts\python.exe packaging\build.py` → `dist\AutoClip Studio\` e `build\installer\AutoClipStudio_Setup.exe`.
4. Teste real com dois usuários (instala, transcreve, isola, atualiza, desinstala):
   `python packaging\test_two_users.py "<pasta vazia>"`

O instalador usa sempre o mesmo `AppId` (em `AutoClipStudio.iss`): a versão nova atualiza a instalada no lugar e nunca
mexe nos dados da pessoa (`%LOCALAPPDATA%\AutoClip Studio` e `Vídeos\AutoClip Studio`).

## Como o pacote é montado

- `autoclip.spec` (PyInstaller, pasta única, sem console): `app.py` + `takecut`, com `frontend`, `fonts`, `assets` e
  `timeline` dentro de `_internal`. O FFmpeg e o Node vão para `_internal\bin`, que é onde o AutoClip procura primeiro.
- Numa cópia instalada (`sys.frozen`), o AutoClip nunca usa caminhos do computador de desenvolvimento: o "CapCut
  automático" começa desligado e o caminho do capcut-mcp só vem de `AUTOCLIP_CAPCUT_MCP` ou das Configurações.
- O que NÃO vai no instalador: o `.venv`, os testes, o MCP do Claude, modelos do Whisper (baixados no primeiro uso).
