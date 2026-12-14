# AutoClip Studio

*English | [Português](#português)*

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**AutoClip Studio** is a local, offline-first short-form video editor for Windows with a built-in **MCP server for AI coding agents (Claude Code, Codex and other MCP clients)**. Drop folders of raw takes and turn each folder into a finished MP4: automatic pause removal, local Whisper transcription, word-aligned dynamic captions, emoji headlines, CTA overlays, rotating transitions, pitch-preserving speed adjustment, and hardware-accelerated export (AMD AMF / NVIDIA NVENC / Intel QSV / `libx264`).

---

## Screenshots

| Batch workspace, per-avatar profiles & format controls | Live 9:16 preview with draggable headline, captions & safe zones |
| :---: | :---: |
| ![AutoClip Studio main workspace](docs/screenshots/workspace.png) | ![Live preview with headline, Blue Box captions, and TikTok safe zones](docs/screenshots/live-preview-captions.png) |

![Transcription settings showing local Whisper models, word-level aligner, and optional cloud fallback](docs/screenshots/settings-transcription.png)

---

## Key Features

- **Folder-per-video batch pipeline**: each folder becomes one final MP4, takes are ordered naturally (`take2` before `take10`), job failures are isolated per folder, and unchanged stages are reused from a local artifact cache.
- **Automatic pause removal + silent-scene preservation**: cuts silence with Silero VAD while protecting non-speech visual scenes (title cards, CTAs, logos, static slides) automatically or via manual per-take rules.
- **Offline transcription & precise word sync**: local transcription with `faster-whisper` (plus optional user-supplied AssemblyAI key with local fallback) and English word-level CTC forced alignment (`wav2vec2` ONNX, Apache-2.0).
- **9 dynamic caption styles & overlays**: TikTok, Karaoke, Box, Single Word, Classic, Clean Serif, Bold Reveal, Blue Box, and Editorial Mix rendered via FFmpeg/libass with bundled SIL OFL 1.1 fonts, plus draggable live preview, platform safe zones (TikTok, Instagram, Facebook), emoji headlines, and timed CTA arrows.
- **Multi-track timeline editor**: post-processing timeline UI (`Edit on the timeline`) powered by a local Node.js engine for fine-grained edits.
- **Hardware-accelerated export**: auto-detects AMD AMF, NVIDIA NVENC, Intel QSV, or Windows Media Foundation with reliable fallback to `libx264`, and validates every output with `ffprobe` before finalizing.

## AI Coding Agents Integration (MCP Server)

AutoClip Studio includes a native **Model Context Protocol (MCP)** server (`mcp_server.py`, built on the official Python `mcp` SDK over `stdio`) for AI coding agents (Claude Code, Codex, and other MCP clients), exposing **23 structured tools** to operate the editor in natural language:

- Inspect app status, settings, profiles, queued folders, active/past jobs, job logs, and rendered outputs.
- Create or update per-avatar profiles, assign folder languages/overrides, and render live PNG previews with safe-zone conflict detection.
- Queue, monitor, cancel, or retry batch processing jobs.

The MCP server talks to the same token-authenticated local HTTP backend (`127.0.0.1`) used by the desktop and browser UIs, so changes made by an MCP client appear live in the window. Security guardrails enforce a strict directory allowlist (`mcp_allowed_roots`, resolved with `realpath`), never modify source takes or overwrite exported videos, never execute arbitrary shell commands, and never expose API keys to the model.

Register in Claude Code (Windows PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File "C:\path\to\autoclip-studio\tools\register_mcp.ps1"
```

Verify installation and connection:

```powershell
.venv\Scripts\python.exe mcp_server.py --check
claude mcp get autoclip-studio
```

Full tool reference, security model, and troubleshooting (in Portuguese): [docs/MCP.md](docs/MCP.md).

## Quick Start (Running from Source)

**Requirements:** Windows 10/11 (Edge WebView2 is pre-installed on Windows 11), Python 3.10 (64-bit), FFmpeg 6+ "full" on `PATH` (`winget install Gyan.FFmpeg`), and optionally Node.js for the multi-track timeline editor.

```powershell
git clone https://github.com/Falcsdaniel101/autoclip-studio.git "C:\path\to\autoclip-studio"
cd "C:\path\to\autoclip-studio"
py -3.10 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
```

*(If any pinned wheel fails to install on your machine, install `requirements.txt` and then `pip install mcp onnxruntime`.)*

Launch modes:

```powershell
# Desktop window (pywebview / Edge WebView2)
.venv\Scripts\python.exe app.py

# Browser UI
.venv\Scripts\python.exe app.py --browser

# Headless local service (for long MCP batches)
.venv\Scripts\python.exe app.py --headless

# Batch CLI
.venv\Scripts\python.exe -m takecut.cli "C:\Videos\Folder 1" "C:\Videos\Folder 2" --profile "Avatar 1"
```

On the first transcription, the selected Whisper model (e.g. `base` ≈ 145 MB, `small` ≈ 484 MB) and optional English word-alignment model (`wav2vec2` ≈ 90 MB) are downloaded locally to `%LOCALAPPDATA%\AutoClip Studio\models\`.

## Running Tests

The repository includes a `pytest` suite with synthetic video fixtures (`tests/fixtures/`) and golden subtitle tests (`tests/golden/`):

```powershell
.venv\Scripts\python.exe -m pytest tests -q
```

## License

MIT License — Copyright (c) 2026 Daniel Victor Carloto Falcão. See [LICENSE](LICENSE) for the full text and [NOTICE](NOTICE) for third-party attributions (including SIL OFL 1.1 fonts in `fonts/licenses/` and permissively licensed libraries bundled in the timeline editor).

---

## Português

Editor de vídeos automático e local: cada **pasta de takes vira um vídeo final** com pausas removidas, legendas
dinâmicas sincronizadas, título (headline) com emoji, seta TikTok Shop, transições entre takes, aceleração com o tom
de voz preservado e exportação MP4 com codificação por hardware (AMD AMF / NVIDIA NVENC / Intel QSV) ou libx264.
Funciona sem internet (transcrição local com Whisper) e pode ser controlado pelo Claude via **MCP**.

### Requisitos

- Windows 10/11 com Microsoft Edge WebView2 (já vem no Windows 11).
- FFmpeg 6+ "full" no PATH (`winget install Gyan.FFmpeg`) ou caminho informado em Configurações › Desempenho.
- Python 3.10 com o ambiente `.venv` desta pasta (`.venv\Scripts\python.exe -m pip install -r requirements.txt`).
- Na primeira transcrição, o modelo Whisper escolhido é baixado (base ≈ 145 MB, small ≈ 484 MB).

### Iniciar

| Como | Comando |
|---|---|
| Janela do aplicativo | duplo clique em `Iniciar AutoClip Studio.bat` ou `.venv\Scripts\python.exe app.py` |
| No navegador | `.venv\Scripts\python.exe app.py --browser` |
| Só o serviço (sem interface) | duplo clique em `Iniciar servico AutoClip Studio.bat` ou `.venv\Scripts\python.exe app.py --headless` |
| Linha de comando (lote) | `.venv\Scripts\python.exe -m takecut.cli "C:\Videos\Pasta 1" "C:\Videos\Pasta 2" --profile "Avatar 1"` |

Um único serviço local (127.0.0.1, protegido por token) atende a janela, o navegador e o MCP. Se o Claude iniciou
o serviço, abrir a janela conecta nele; ao fechar a janela com vídeos em processamento, o serviço continua até terminar.
Um serviço iniciado pelo próprio Claude (MCP) encerra junto com a conversa; para lotes longos, abra antes o
aplicativo ou o serviço em segundo plano.

### Uso rápido

1. **Adicionar pasta** (ou arraste pastas para a janela). Os vídeos da pasta são os takes, em ordem natural
   (take2 antes de take10).
2. Ajuste à direita: formato 9:16/16:9, idioma, redução de ruído, estilo/cor/contorno/posição das legendas (arraste
   na prévia), título, corte de pausas (agressivo/médio/conservador), transições (o número = ordem de rotação),
   velocidade, seta TikTok Shop (vídeo inteiro / primeiros N s / últimos N s / intervalos "5-10, 25-30").
3. **Perfis por avatar**: salve as configurações como perfil e escolha o perfil e o idioma de cada pasta na lista
   ("Global" = herda o idioma/configuração globais).
4. **Processar tudo**. Os vídeos vão para `Vídeos\AutoClip Studio` (nunca sobrescrevem arquivos existentes).

### Cenas sem fala que ficam no vídeo ("Preservar cena")

O corte de pausas remove o que não tem fala. Uma tela preta com uma frase, um CTA, um logo ou uma imagem parada
também não têm fala, mas são de propósito; elas ficam no vídeo de dois jeitos:

- **Automático** (Corte › *Preservar cenas sem fala com texto ou imagem*, ligado por padrão): antes de cortar uma
  pausa, o app olha os quadros dela (5 por segundo, no próprio PC, sem modelo baixado). Tela com fundo liso e texto/logo
  ou imagem parada por 1,2 s ou mais é mantida; tela vazia (preta, cor lisa) continua sendo cortada, e a pausa de
  quem está falando também. Texto escrito *por cima* de um vídeo de câmera não é detectado: marque à mão.
- **Manual**: o botão **Preservar cenas** de cada pasta abre a revisão dos vídeos dela. "Preservar cena (não remover)"
  protege um vídeo inteiro; "Proteger trecho de … até …" protege um intervalo (segundos ou m:ss); "Detectar cenas
  com texto" mostra o que a detecção vai manter e "Fixar" transforma uma cena detectada em proteção manual. A
  proteção manual vale mesmo com a detecção automática desligada e vence qualquer regra de silêncio.

Uma cena protegida entra inteira, na posição original, e nenhuma transição a cobre (a emenda vira corte seco). As
legendas não mudam: a proteção só devolve ao vídeo trechos que a transcrição não ouviu. O relatório (`report.json`)
lista cada cena mantida (`takes[].preserved`: início, fim, `manual`/`auto`, segundos que seriam cortados) e a linha
da pasta mostra "N cenas preservadas". A velocidade do vídeo (Exportação) vale para o vídeo inteiro, cenas incluídas.

### Legendas: sincronia e estilos (v3)

- **Sincronia precisa (inglês):** cada palavra é realinhada ao áudio (modelo local wav2vec2, 90 MB, Apache-2.0, baixado uma vez para `%LOCALAPPDATA%\AutoClip Studio\models\aligner`). Liga/desliga em Configurações › Transcrição. Medição: `python tools\sync_bench.py --style word` (precisa de `python tools\make_sync_fixtures.py` uma vez).
- **Estilos novos:** Serifa limpa, Revelação negrito, Caixa azul, Editorial misto — escolha no carrossel de estilos. Fontes livres (OFL) em `fonts\` com licenças em `fonts\licenses`.

### Claude (MCP)

Registro (escopo do usuário):

```powershell
powershell -ExecutionPolicy Bypass -File "C:\path\to\autoclip-studio\tools\register_mcp.ps1"
```

Verificar: `claude mcp get autoclip-studio` (deve mostrar "Connected") ou `/mcp` dentro do Claude Code.
Guia completo, lista das ferramentas, segurança e solução de problemas: [docs/MCP.md](docs/MCP.md).

### Dados e diagnóstico

- Configurações, perfis, histórico: `%LOCALAPPDATA%\AutoClip Studio\` (`config\`, `profiles\`, `logs\backend.log`).
- Cache de reprocessamento: `%LOCALAPPDATA%\AutoClip Studio\cache\` (Configurações › Geral › Limpar cache).
- Modelos do Whisper: `%LOCALAPPDATA%\AutoClip Studio\models\whisper` (baixados no primeiro uso; um modelo que já estava no
  cache comum do HuggingFace é reaproveitado, sem baixar de novo — `AUTOCLIP_WHISPER_SHARED_CACHE=0` desliga isso).
- GPU: com placa NVIDIA e as bibliotecas CUDA, o Whisper usa a placa; sem elas, cai sozinho para o processador (o log avisa).
- Transcrição na nuvem (AssemblyAI) só com a chave da própria pessoa e a autorização dela gravada no servidor.
- "Copiar diagnóstico" no painel de log gera um relatório sem segredos.

### Testes

```powershell
.venv\Scripts\python.exe -m pytest tests -q
```

Validação real ponta a ponta via MCP (5 avatares, pasta e home descartáveis em `tests\output_e2e\`):
`.venv\Scripts\python.exe tools\mcp_e2e.py` (gera o material com `tools\make_avatar_fixtures.ps1`).

Equivalência com o app de referência (EVA) e limitações conhecidas: [docs/CORRESPONDENCIA.md](docs/CORRESPONDENCIA.md).

### Tecnologias

- **Python 3.10** (pacote `takecut`): faster-whisper (transcrição local), Silero VAD (corte de pausas), onnxruntime +
  wav2vec2 (alinhamento palavra a palavra das legendas, só inglês), Pillow, numpy, httpx.
- **Interface**: HTML/CSS/JS sem framework em `frontend/`, exibida pelo **pywebview** (Edge WebView2) ou no navegador.
- **Serviço local** HTTP em 127.0.0.1 com token, que atende a janela, o navegador e o **servidor MCP** (SDK oficial `mcp`, stdio).
- **FFmpeg** (libass para legendas, xfade para transições, AMF/NVENC/QSV/libx264 para exportar).
- **Node.js** para o editor de timeline (`timeline/engine.cjs` + `frontend/timeline/`, compilados a partir do projeto
  Content Factory; ver `timeline/BUILD.json`).
- **Instalador**: PyInstaller + Inno Setup (`packaging/`).

### Estrutura do projeto

| Caminho | Conteúdo |
|---|---|
| `app.py` | ponto de entrada (janela, `--browser`, `--headless`) |
| `mcp_server.py` | ponto de entrada do servidor MCP (stdio) |
| `takecut/` | código do app: pipeline, legendas, corte, transcrição, alinhamento, render, API, servidor, MCP, CapCut |
| `frontend/` | interface (HTML/CSS/JS, traduções em `js/locales/`, editor de timeline em `timeline/`) |
| `timeline/` | motor da timeline (Node.js) usado por "Editar na timeline" |
| `fonts/` | fontes OFL usadas nas legendas, com as licenças em `fonts/licenses/` |
| `assets/` | ícone do app |
| `tools/` | scripts de apoio: gerar vídeos de teste, benchmark de sincronia, registrar o MCP, ícone, atalho |
| `tests/` | testes (pytest); `tests/fixtures/` = vídeos de teste sintéticos (voz do Windows), `tests/golden/` = saídas de referência |
| `packaging/` | geração do instalador (ver `packaging/README.md`) |
| `docs/` | `MCP.md` (guia do servidor MCP), `CORRESPONDENCIA.md` e capturas de tela em `screenshots/` |
| `requirements.txt` / `requirements-lock.txt` | dependências mínimas / versões exatas do ambiente que funciona |

### Variáveis de ambiente

Nenhuma é obrigatória e o app não lê arquivo `.env`. As opcionais estão listadas, sem valores, em
[`.env.example`](.env.example) (pasta de dados, pasta do modelo de alinhamento, integração com o CapCut, modo offline).
A chave da AssemblyAI (opcional) é digitada no app e guardada com DPAPI do Windows; nunca fica no projeto.

### Recuperar em um computador novo

1. Instale: Python 3.10 (64 bits), Git, FFmpeg 6+ "full" (`winget install Gyan.FFmpeg`), Node.js (para a timeline) e,
   no Windows 10, o Edge WebView2.
2. Baixe o código e crie o ambiente:

   ```powershell
   git clone https://github.com/Falcsdaniel101/autoclip-studio.git "C:\path\to\autoclip-studio"
   cd "C:\path\to\autoclip-studio"
   py -3.10 -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements-lock.txt
   ```

   (Se alguma versão exata não instalar, use `requirements.txt` e depois `pip install mcp onnxruntime`.)
3. Rode `.venv\Scripts\python.exe app.py`. Os modelos (Whisper e alinhamento) são baixados no primeiro uso, com
   verificação SHA-256.
4. Opcional: registre o MCP no Claude Code com `tools\register_mcp.ps1` e recrie o atalho com `tools\make_shortcut.ps1`.
5. Seus dados (perfis, configurações, histórico) **não estão no Git**: restaure a pasta `%LOCALAPPDATA%\AutoClip Studio\`
   (`config\` e `profiles\`) a partir do seu backup separado. `secrets.json` só funciona no mesmo usuário do Windows;
   em outro computador digite a chave da AssemblyAI de novo.
6. Confira com `.venv\Scripts\python.exe -m pytest tests -q`.

### Gerar o instalador

Ver [packaging/README.md](packaging/README.md): `.venv\Scripts\python.exe packaging\build.py` gera
`dist\AutoClip Studio\` e `build\installer\AutoClipStudio_Setup.exe` (precisa de PyInstaller, Inno Setup, Node.js e do
FFmpeg/WebView2 em `build\vendor\`, que não vão para o Git).

### Integrações externas

- **Hugging Face**: download único dos modelos Whisper e wav2vec2 (sem conta).
- **AssemblyAI** (opcional): transcrição na nuvem com a chave da própria pessoa.
- **CapCut** (opcional): "Editar no CapCut" cria um projeto local por meio do `capcut-mcp.exe` (instalado à parte).
- **Claude Code**: servidor MCP `autoclip-studio` (ver `docs/MCP.md`).

---

## Licença

Este projeto é distribuído sob a **Licença MIT** — Copyright (c) 2026 Daniel Victor Carloto Falcão. Consulte o arquivo [LICENSE](LICENSE) na raiz do repositório.

Os créditos e licenças de componentes de terceiros estão detalhados em [NOTICE](NOTICE), incluindo:

- **Fontes em `fonts/`**: Cormorant Garamond, Instrument Serif, Inter, Montserrat e Plus Jakarta Sans permanecem sob a **SIL Open Font License 1.1** (textos completos em `fonts/licenses/`).
- **Editor de timeline (`timeline/`, `frontend/timeline/`)**: adaptado do projeto Content Factory (do mesmo autor) com bibliotecas permissivas compatíveis com MIT (React, Tailwind CSS, Zod, dotenv e Lucide).
- **Dependências externas de runtime**: FFmpeg (chamado como executável externo; não versionado no Git — veja `packaging/THIRD_PARTY_NOTICES.txt` ao empacotar o instalador Windows), Node.js, bibliotecas Python e modelos baixados sob demanda (Whisper / wav2vec2).
