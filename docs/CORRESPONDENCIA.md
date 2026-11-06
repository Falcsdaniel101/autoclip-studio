# Correspondência EVA 7.8.1 → AutoClip Studio 2.0

Fontes de evidência: **P** = prints do EVA (6 imagens), **D** = diagnóstico/log do EVA, **R** = inspeção estática
legítima do app instalado (REA + leitura dos arquivos de interface `_internal/frontend`; o código Python do EVA é
protegido por PyArmor e não foi lido nem copiado). Nenhum arquivo, chave ou serviço do EVA é usado.

Estados: ✅ implementado e testado · ⚠️ implementado com limitação.

| Funcionalidade | Evidência | Comportamento esperado | Implementação | Validação (testes) | Estado / limitações |
|---|---|---|---|---|---|
| Pasta = 1 vídeo, takes em ordem natural | P1, P6 | take2 antes de take10 | `media.discover_takes`, `natural_key` | `test_media::test_natural_key_orders_numbers`; E2E Avatar5 (take1, take2, take10) | ✅ |
| Lote com falhas isoladas | P1, D | vários vídeos; uma falha não para os outros | `pipeline.JobRunner` (fila, workers por CPU/RAM) | `test_pipeline::test_failures_are_isolated_per_job`; E2E 5 vídeos | ✅ |
| Remoção de pausas (VAD) | D (Silero, thr 0.5, 500 ms, pad 200 ms) | cortar silêncios sem cortar palavras; agressividade | `vad.detect_speech` (Silero do faster-whisper) + `vad.refine` (palavras inteiras, alucinações, margens); presets agressivo/médio/conservador/personalizado/desligado | `test_vad` (23); E2E: 9,8–14,0 s removidos por vídeo | ✅ intervalos removidos registrados no `report.json` |
| Redução de ruído | P1, D (`_dn`) | só o áudio; imagem intacta e sincronizada | `denoise.prepare_audio` (afftdn / arnndn opcional / DeepFilterNet externo opcional), alinhamento A/V, lacunas de timestamp (F1) | `test_denoise` | ✅ DeepFilterNet/RNNoise só se o usuário fornecer o binário/modelo |
| Transcrição local / nuvem | P5, D | Whisper no PC; AssemblyAI opcional | `transcribe.local_whisper` (padrão, offline), `transcribe.assemblyai` (chave do usuário, DPAPI), retry com backoff, fallback local | `test_transcribe` (27); E2E WER 0,00 em 4 vídeos, 0,08 em 1 | ✅ uma transcrição por take, timestamps mapeados pelo pipeline (sem retranscrever o vídeo montado) |
| Idioma global e por pasta | P1/P6 (chip "Global"), R (`format.langInherit`) | pasta herda o global ou sobrescreve | `FolderItem.language` + `effective_settings` | `test_pipeline::test_e2e_folder_language_en_transcribes_english_while_global_is_pt`; E2E Avatar2/4 em inglês com global pt | ✅ |
| Legendas dinâmicas | P1–P4, D (TikTok, uppercase, escala 0.84) | estilos, destaque, contorno, caixa, posição | `captions.build_ass` (libass): tiktok, karaoke, box, word, classic; destaque palavra ativa / a cada 3 | `test_captions` (26+) com renders reais | ⚠️ emoji dentro das legendas sai monocromático (limitação do libass) |
| Sincronia precisa das legendas (v3) | relato do usuário (palavras adiantadas) | cada palavra aparece quando começa a ser falada | `align.py`: alinhamento forçado CTC (wav2vec2 inglês, ONNX, Apache-2.0, 90 MB) + início acústico; texto do Whisper intacto; cache por take; sem modelo/idioma → tempos do Whisper | `test_align` (5), `test_align_pipeline` (3), `tools/sync_bench.py` (verdade exata): adiantadas >80 ms 27→0, erro médio 225→13 ms | ✅ inglês; ⚠️ outros idiomas mantêm os tempos do Whisper |
| Novos estilos (v3) | RV03/RV02/S84/S75 + imagens 7–10 | serifa limpa, revelação negrito, caixa azul na palavra, editorial misto | `captions._build_lines` (eventos por linha, fade por palavra, caixa arredondada `\p1`, ênfase automática), fontes OFL em `fonts\` | `test_captions_v3` (45), `test_captions_golden` (21: os 5 estilos antigos idênticos byte a byte) | ✅ (fontes originais não confirmadas; ver relatório) |
| Posição por arraste + zonas seguras | P4 | coordenadas normalizadas; TikTok/Instagram/Facebook | `preview.js` + `api.render_preview` (quadro idêntico ao final), `safezones` | `test_frontend_ui` (Edge headless: arrastar, título não move a legenda), `test_safezones` | ✅ |
| Título (headline) com emoji | P2–P4 | cor do texto/fundo, quebra com Enter, duração | `overlays.render_headline` (Pillow, emoji colorido, caixas por linha) | `test_overlays`; E2E frames | ✅ |
| Seta TikTok Shop | P2/P3, R (`last_seconds`, intervalos) | vídeo inteiro / primeiros / últimos N s / intervalos | `overlays.arrow_windows` + `render_final` (várias janelas, tamanho pelo lado menor) | `test_render` (janelas, paridade 9:16×16:9); E2E frames | ✅ |
| Transições em rotação | P2/P3 (badge = ordem), D (dissolve, 5 junções) | ordem cíclica entre takes | `timeline.plan_transitions` (cíclica), xfade, flash centralizado, zoom out custom, limite às margens de silêncio | `test_timeline`, `test_render` | ✅ |
| Velocidade até 2x com tom preservado | P2/P3 | 1,0–2,0x | `setpts` + `atempo` antes das legendas | `test_render`; E2E Avatar2 1,2x | ✅ |
| 9:16 / 16:9 e encaixe | P1, D (vertical em 16:9 com preenchimento) | sem deformar | `render.normalize_graph` (desfocado/barras/cortar, SAR, HDR→BT.709) | `test_render` | ✅ HDR HLG/PQ convertido para SDR (F2) |
| Encoder por hardware com fallback | D (h264_amf) | detectar o disponível; fallback confiável | `encoders.detect_encoders` (teste real), fallback só para falha de encoder (F5) | `test_encoders`, `test_render::test_f5_*` | ✅ nesta máquina: AMF, MF, libx264 |
| Perfis por avatar | pedido do usuário | salvar/reutilizar por apresentador | `profiles/*.json`, por pasta | `test_api`; E2E 5 perfis | ✅ |
| Logs, diagnóstico, erros separados | P1, D | transcrição × processamento × exportação | `errors` (kinds), log por tarefa, "Copiar diagnóstico" sem segredos | `test_pipeline` (classificação), `test_api` | ✅ |
| Retomar sem refazer | D | cache de etapas válidas | `ArtifactCache` por take (impressão digital do arquivo + parâmetros) | `test_pipeline::test_changed_settings_only_redo_dependent_artifacts` | ✅ |
| Concluído só com saída válida | D (falha final do EVA) | nunca marcar concluído sem exportação válida | `.partial.mp4` → validação ffprobe → renomear | `test_pipeline::test_e2e_output_only_after_validation` | ✅ |
| Controle pelo Claude (MCP) | pedido do usuário | consultar/configurar/processar | `mcp_server.py` (SDK oficial `mcp` 2.3.0, stdio, 22 ferramentas) → mesmo serviço da interface | `test_mcp` (36, protocolo real) + `tools/mcp_e2e.py` (5 vídeos) + `claude mcp get` ✔ Connected + chamada real pelo Claude Code | ✅ |

## Diferenças intencionais em relação ao EVA

- **Sem licença/servidor obrigatório**: o EVA falhou com `SENTINEL_NOT_READY`/`entitlement_service_unavailable`; o
  AutoClip Studio não depende de nenhum serviço remoto para editar.
- **Transcrição local por padrão**: a falha de DNS da AssemblyAI no diagnóstico do EVA interrompeu o vídeo; aqui a
  nuvem é opcional e, se falhar, o take é transcrito localmente (configurável).

## Limitações conhecidas

- Alinhamento preciso só em inglês (modelo comercialmente livre). Português/espanhol usam os tempos do Whisper.
- Fontes dos estilos novos são aproximações legais (Instrument Serif, Montserrat, Plus Jakarta Sans — OFL); as fontes exatas das referências não foram confirmadas.

- Emoji colorido funciona no título; dentro das legendas (libass) aparece monocromático.
- Precisão da transcrição depende do modelo: o padrão automático nesta máquina (7 GB de RAM) é `base`; para
  português, `small` costuma acertar mais nomes e números (Configurações › Transcrição › Baixar).
- DeepFilterNet e RNNoise exigem que o usuário forneça o executável/modelo; sem eles, usa-se o `afftdn` do FFmpeg.
- Um serviço iniciado pelo MCP vive enquanto durar a sessão do Claude Code (o Claude Code encerra os processos dos
  servidores MCP ao fim da sessão, por segurança). Para lotes que devem continuar depois, abra antes o aplicativo ou
  `Iniciar servico AutoClip Studio.bat`; o MCP se conecta a esse serviço.
- NVENC e Quick Sync não puderam ser testados nesta máquina (sem GPU NVIDIA/Intel); a detecção os desativa.
- A janela desktop (pywebview/WebView2) foi verificada por inicialização e pelos testes de UI em Edge headless; os
  diálogos nativos de pasta não têm teste automatizado.
