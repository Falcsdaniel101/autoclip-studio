# AutoClip Studio no Claude Code (servidor MCP)

## O que é

O AutoClip Studio traz um servidor **MCP** (Model Context Protocol) que deixa o Claude Code operar o editor por
você, em linguagem natural: adicionar pastas de vídeos, criar perfis por avatar, trocar idioma, ajustar legendas,
título e seta, ver uma prévia, processar, acompanhar o progresso e listar os vídeos finais.

O MCP **não tem lógica de edição própria**. Ele conversa com o mesmo serviço local usado pela janela do aplicativo
e pela interface no navegador:

```
Claude Code ──stdio──> mcp_server.py ──HTTP local (127.0.0.1 + token)──> serviço do AutoClip Studio
                                                                          (o mesmo da janela do app)
```

- Se o aplicativo já estiver aberto, o MCP usa o serviço dele, e as mudanças aparecem **ao vivo** na janela.
- Se não estiver, a primeira ferramenta chamada inicia o serviço **em segundo plano** (sem janela). Ele se encerra
  sozinho depois de 30 minutos sem uso e sem tarefas (`backend_idle_minutes` no `app_config.json`).
- **Importante:** o Claude Code isola os servidores MCP de cada sessão e encerra tudo o que eles iniciaram quando a
  sessão termina. Um serviço iniciado pelo MCP, portanto, **para ao fechar a conversa**, junto com as tarefas em
  andamento. Para lotes longos que devem continuar sem a conversa aberta, deixe o serviço rodando por conta própria
  antes: abra o aplicativo (`Iniciar AutoClip Studio.bat`) ou só o serviço (`Iniciar servico AutoClip Studio.bat`).
  O MCP se conecta a ele automaticamente.
- Abrir o aplicativo depois disso conecta a janela ao mesmo serviço; nada é processado em dobro.

Regra central: **cada pasta da lista vira 1 vídeo final**; os arquivos de vídeo da pasta são os takes, em ordem
natural (take2 antes de take10).

## Requisitos

- Windows 10 ou 11.
- AutoClip Studio em `C:\Faceless AI Meta\Editor de Video` com o ambiente `.venv` (Python 3.10). O SDK oficial `mcp` 2.3.0 já vem
  instalado nesse ambiente; não é preciso instalar nada.
- FFmpeg no PATH (o mesmo exigido pelo aplicativo).
- Claude Code instalado e no PATH. Confira com:

```powershell
claude --version
```

## Registrar no Claude Code

### Opção 1: script (recomendado)

```powershell
powershell -ExecutionPolicy Bypass -File "C:\Faceless AI Meta\Editor de Video\tools\register_mcp.ps1"
```

O script:

1. verifica a instalação (`mcp_server.py --check`; não altera nada);
2. remove um registro anterior com o mesmo nome, se existir;
3. registra com `claude mcp add`;
4. mostra o resultado com `claude mcp get autoclip-studio`.

Parâmetros opcionais:

| Parâmetro | Padrão | Uso |
|---|---|---|
| `-Scope user\|local\|project` | `user` | `user`: em todos os projetos; `local`: só nesta pasta, só para você; `project`: grava `.mcp.json` na pasta do AutoClip Studio |
| `-Name <nome>` | `autoclip-studio` | nome do servidor no Claude Code |
| `-SkipCheck` | — | pula a verificação da instalação |
| `-ClaudeExe <caminho>` | `claude` do PATH | executável do Claude Code a usar |

### Opção 2: comando manual

```powershell
claude mcp add --scope user autoclip-studio -e PYTHONUTF8=1 -- "C:\Faceless AI Meta\Editor de Video\.venv\Scripts\python.exe" "C:\Faceless AI Meta\Editor de Video\mcp_server.py"
```

- `--scope` (ou `-s`) aceita `local`, `user` ou `project`. Sem ele o Claude Code usa `local` (só este projeto);
  `user` deixa o AutoClip Studio disponível em todos os projetos.
- O `--` é obrigatório: a opção `-e` aceita vários valores e, sem o separador, engoliria o caminho do Python.
- No PowerShell, se o Claude Code foi instalado pelo npm (comando `claude.ps1`), escreva o separador entre aspas:
  `'--'`. Caso contrário o PowerShell o remove antes de chamar o Claude Code.
- `PYTHONUTF8=1` garante acentos e emojis corretos em nomes de pastas e títulos.
- Se você usa uma pasta de dados diferente da padrão (variável `AUTOCLIP_HOME`), passe a mesma no registro, por
  exemplo `-e AUTOCLIP_HOME="D:\AutoClip"`, para que o MCP e o aplicativo usem o mesmo serviço.

## Verificar

1. Teste a instalação, sem o Claude Code:

   ```powershell
   & "C:\Faceless AI Meta\Editor de Video\.venv\Scripts\python.exe" "C:\Faceless AI Meta\Editor de Video\mcp_server.py" --check
   ```

   Saída esperada: `AutoClip Studio MCP 2.0.0: 22 ferramentas OK` e o estado do serviço.

2. Veja o registro e o status da conexão (o Claude Code inicia o servidor só para conferir; o serviço do
   AutoClip Studio não é iniciado):

   ```powershell
   claude mcp list
   claude mcp get autoclip-studio
   ```

   O `autoclip-studio` deve aparecer como conectado (`✓ Connected`). O `claude mcp get` também mostra o escopo
   (`Scope`), o comando, os argumentos e as variáveis (`PYTHONUTF8=1`).

3. Dentro do Claude Code:

   - Abra uma sessão **nova** (os servidores MCP são carregados no início da sessão).
   - Digite `/mcp`. A lista mostra o `autoclip-studio` com o status (conectado ou com falha). Selecione-o para ver as
     22 ferramentas e, se ele estiver com falha, para reconectar.
   - Peça algo simples, por exemplo "Qual o status do AutoClip Studio?". O Claude Code chama `get_app_status`.

### Aprovações

- **Uso das ferramentas.** Na primeira vez que o Claude Code quiser usar uma ferramenta do AutoClip Studio, ele
  pede sua permissão. Você pode permitir só aquela vez ou sempre. As permissões salvas podem ser revistas com
  `/permissions` dentro do Claude Code.
- **Registro com `--scope project`.** O servidor fica no `.mcp.json` da pasta do projeto. Na primeira sessão nessa
  pasta, o Claude Code pergunta se você aprova o servidor. Até lá, `claude mcp list` e `claude mcp get` o mostram
  como `⏸ Pending approval` e ele não é iniciado. Se você recusou por engano, rode `claude mcp reset-project-choices`
  na pasta do projeto e abra uma sessão nova para responder de novo. Os escopos `user` e `local` não precisam dessa
  aprovação.

## Reiniciar

- **Claude Code.** Depois de registrar, remover, mudar o registro ou atualizar o AutoClip Studio, feche a sessão
  do Claude Code e abra outra. Para um servidor que já estava registrado e caiu, `/mcp` → `autoclip-studio` →
  reconectar basta.
- **Serviço do AutoClip Studio.** O serviço sem janela encerra sozinho depois de `backend_idle_minutes` (padrão:
  30) sem uso e sem tarefas. Para forçar um reinício, feche o aplicativo; se ele estava rodando sem janela, encerre
  o processo `python.exe` cujo `pid` aparece em `%LOCALAPPDATA%\AutoClip Studio\config\backend.json`:

  ```powershell
  Get-Content "$env:LOCALAPPDATA\AutoClip Studio\config\backend.json"
  Stop-Process -Id <pid>
  ```

  A próxima chamada do MCP inicia outro serviço e reconecta sozinha. A lista de pastas, os perfis e as
  configurações ficam salvos.

## Remover

```powershell
claude mcp remove autoclip-studio --scope user
```

Use o mesmo `--scope` do registro (sem `--scope`, o Claude Code remove de onde encontrar). Depois, abra uma
sessão nova do Claude Code.

## Exemplos de pedidos

- "Qual o status do AutoClip Studio? Tem alguma tarefa rodando?"
- "Adicione a pasta C:\Users\ana\Videos\Gravações\Aula 3 e processe com o perfil Avatar Ana."
- "Adicione todas as subpastas com vídeos de C:\Users\ana\Videos\Curso (recursivo) e me mostre a lista."
- "Crie um perfil 'Avatar Bia' a partir do padrão de fábrica com legendas estilo karaokê amarelas, idioma inglês e
  velocidade 1,15×."
- "A pasta 'Aula 3' está em espanhol: mude só o idioma dela."
- "Na pasta 'Aula 3', coloque o título 'COMO EDITAR EM 1 MINUTO 🎬' e mostre uma prévia antes de processar."
- "Mostre a seta do TikTok Shop só nos últimos 8 segundos e verifique se ela conflita com a zona segura do TikTok."
- "Processe todas as pastas e me avise quando terminar, com o caminho e a duração de cada vídeo final."
- "A tarefa da pasta 'Aula 2' falhou. Leia o log, explique o motivo e tente de novo."
- "Abra a pasta de saída."

## Ferramentas

Todas devolvem JSON estruturado; erros vêm com `kind`, `code` e uma mensagem em português. As anotações
(`readOnlyHint`, `destructiveHint`, `idempotentHint`) permitem que o Claude Code peça confirmação antes das
ações sensíveis.

### Consulta (somente leitura)

| Ferramenta | O que faz |
|---|---|
| `get_app_status` | Versão, modo (desktop/headless/browser), tarefas ativas e na fila, FFmpeg, transcrição, pasta de saída e pastas permitidas ao MCP. Inicia o serviço em segundo plano se preciso. |
| `get_app_settings` | Configurações de edição globais, preferências do app (sem segredos), perfis e resumo das pastas. |
| `list_profiles` | Perfis com um resumo das principais configurações e as pastas que usam cada um. |
| `list_video_folders` | Pastas da lista: caminho, nome, nº de takes, perfil, idioma (efetivo, ajuste da pasta e origem), título próprio, ajustes da pasta, tarefa ativa e última tarefa. |
| `list_jobs(state?, limit)` | Tarefas, mais novas primeiro (inclui histórico). `state`: queued, running, done, failed, cancelled ou active. |
| `get_job_status(job_id, wait_seconds 0–30)` | Estado, etapa, progresso, erro, avisos e vídeo final. Com `wait_seconds`, espera a tarefa mudar de estado/etapa (consulta longa). |
| `get_job_logs(job_id, tail)` | Últimas linhas do log da tarefa. |
| `list_outputs(limit)` | Vídeos finais (.mp4) da pasta de saída: caminho, tamanho, duração, tarefa e pasta de origem. |
| `preview_video_settings(folder?, settings_patch?)` | Renderiza um quadro PNG idêntico ao vídeo final (legendas, título, seta) e informa conflitos com a zona segura. Nada é salvo. |

### Configuração

| Ferramenta | O que faz |
|---|---|
| `update_app_settings(settings_patch?, app_patch?)` | Altera as configurações globais de edição e/ou as preferências `engine`, `whisper_model`, `fallback_to_local`, `output_dir`, `ui_language`, `keep_cache`, `max_parallel_jobs`, `network_timeout_s`, `network_max_retries`. |
| `create_or_update_profile(name, settings_patch?, base?)` | Cria ou altera um perfil. `base`: `global`, `defaults` ou outro perfil. Nomes iguais ignorando maiúsculas são o mesmo perfil. |
| `assign_profile(folder, profile)` | Define o perfil de uma pasta (`""` ou `Global` = configurações globais). |
| `set_folder_language(folder, language)` | Idioma da fala só daquela pasta (`pt`, `pt-BR`, `en`, `es`, `auto`…; `""` = herdar). Tem prioridade sobre o perfil. |
| `set_folder_settings(folder, overrides_patch?, replace?, headline_text?)` | Ajustes só daquela pasta, por cima do perfil/global, e o título próprio do vídeo. |

### Vídeos

| Ferramenta | O que faz |
|---|---|
| `add_video_folder(path, recursive?)` | Adiciona uma pasta (ou a pasta de um vídeo) à lista; `recursive` adiciona as subpastas com vídeos. |
| `remove_video_folder(folder)` | Tira a pasta da lista. **Nunca apaga arquivos.** |
| `process_video_folder(folder, force?)` | Gera o vídeo final de uma pasta. Se a pasta já tem tarefa ativa, devolve essa tarefa (`force=true` enfileira outra). |
| `process_all_videos(folders?, force?)` | Processa as pastas informadas ou todas as que têm vídeos (as demais aparecem em `skipped`). |
| `cancel_job(job_id)` | Cancela uma tarefa na fila ou em andamento. |
| `cancel_all_jobs(confirm)` | Cancela todas as tarefas ativas; exige `confirm=true`. |
| `retry_job(job_id)` | Refaz uma tarefa que falhou ou foi cancelada, com as configurações **atuais** da pasta (aproveita o cache). |
| `open_output_folder()` | Abre a pasta de saída no Explorador quando há uma sessão de área de trabalho; sempre devolve o caminho. |
| `prepare_capcut_project(job_id)` | Opcional: prepara em segundo plano UM projeto editável do CapCut para uma tarefa concluída (clipes por trecho mantido, legendas/título como texto, seta como imagem). O vídeo exportado e os takes nunca mudam; idempotente; o CapCut precisa estar fechado. O estado aparece em `get_job_status` (campo `capcut`). |

Campos de `settings_patch` (todos opcionais; só o que for enviado muda): `format` (orientation, fit_mode,
pad_color, resolution, fps), `audio` (language, noise_reduction, noise_strength, normalize_loudness), `captions`
(enabled, style, font, cores, highlight_mode, stroke, size, case, max_words, position, safe_zone), `headline`
(enabled, text, cores, font, size, position, duration_mode, first_seconds, custom_start, custom_end), `cut`
(preset e parâmetros do modo custom), `transitions` (order, duration), `arrow` (enabled, mode
entire/first/last/custom, first_seconds, last_seconds, custom_ranges como `"5-10, 25-30"`, color, position) e
`export` (speed, encoder, quality). Campos desconhecidos ou valores fora da faixa são recusados antes de chegar ao
aplicativo.

## Modelo de segurança

- **Somente local.** O Claude Code fala com o `mcp_server.py` por stdio; o MCP fala com o serviço por HTTP em
  `127.0.0.1`, com um token aleatório gravado em `backend.json` na pasta de dados do usuário. O token e a chave da
  interface nunca são devolvidos pelas ferramentas.
- **Pastas permitidas.** Todo caminho recebido precisa ficar dentro das pastas permitidas: `mcp_allowed_roots` no
  `app_config.json` (padrão: a pasta do usuário, `C:\Users\<você>`). O caminho é resolvido de verdade
  (`realpath`: atalhos, links simbólicos e junções que apontam para fora são recusados), precisa existir e ser
  absoluto. Caminhos de rede (`\\servidor\...`), de dispositivo (`\\?\`, `\\.\`), com `..`, fluxos alternativos
  (`pasta:fluxo`) e nomes reservados (`CON`, `NUL`, `COM1`…) são recusados. A pasta de saída definida pelo MCP
  também precisa ficar dentro das pastas permitidas.
- **Pastas identificadas com segurança.** As ferramentas aceitam o caminho completo ou o nome da pasta (quando não
  há outra com o mesmo nome); só pastas que já estão na lista podem ser processadas. `cancel_job` e `retry_job`
  também só agem em tarefas de pastas dentro das pastas permitidas (uma pasta adicionada pelo aplicativo fora delas
  continua sendo controlada só pelo aplicativo).
- **Nada é apagado nem sobrescrito.** Os vídeos originais nunca são alterados; cada vídeo final ganha um nome
  único (ex.: `Aula 3 (2).mp4`) em vez de substituir um existente; `remove_video_folder` só tira a pasta da
  lista; cancelar descarta apenas o trabalho parcial da tarefa.
- **Nenhum comando arbitrário.** Nenhuma ferramenta executa programas ou comandos informados pelo modelo.
  `ffmpeg_path`, `deepfilter_path` e `mcp_allowed_roots` não podem ser alterados pelo MCP. Mesmo pelo aplicativo,
  `ffmpeg_path` só aceita o `ffmpeg.exe` (ou a pasta dele) com o `ffprobe.exe` ao lado, e `deepfilter_path` só o
  `deep-filter.exe`; outros programas, scripts ou pastas são recusados.
- **Segredos.** A chave da AssemblyAI só pode ser salva pelo aplicativo (Configurações › Transcrição); o MCP mostra
  apenas se ela está configurada e a versão mascarada.
- **Confirmação.** `cancel_all_jobs` exige `confirm=true`; ferramentas que mudam algo são anotadas como não
  somente-leitura, e as que removem/cancelam, como destrutivas.

Para liberar outras pastas (ex.: um HD externo `D:\Gravações`), feche o aplicativo e edite
`%LOCALAPPDATA%\AutoClip Studio\config\app_config.json`:

```json
{
  "mcp_allowed_roots": ["C:\\Users\\ana", "D:\\Gravações"]
}
```

(mantenha as demais chaves do arquivo; use `\\` nas barras). Uma lista vazia volta ao padrão (pasta do usuário).

## Solução de problemas

### Onde ficam os arquivos do serviço

Todos ficam na pasta de dados, `%LOCALAPPDATA%\AutoClip Studio` (ou a pasta de `AUTOCLIP_HOME`, se definida):

| Arquivo | Para que serve |
|---|---|
| `logs\backend.log` | Log do serviço (início, porta, encerramento por inatividade, erros de processamento). |
| `logs\mcp.log` | Log do servidor MCP (cada ferramenta chamada, com tempo e erro). |
| `config\backend.json` | Arquivo de descoberta do serviço em execução: `pid`, `port`, `mode`, `home`. Contém o token de acesso; não compartilhe. |
| `config\backend.lock` | Trava que garante um único serviço. Ela é liberada pelo Windows quando o processo termina. |
| `config\app_config.json` | Preferências, incluindo `mcp_allowed_roots` e `backend_idle_minutes`. |

### Problemas comuns

| Sintoma | O que fazer |
|---|---|
| `claude mcp list` mostra "Failed to connect" | Rode o `--check` acima. Confira se os dois caminhos do registro estão entre aspas e existem (`claude mcp get autoclip-studio`). Registre de novo com o script. |
| `claude mcp list` mostra `⏸ Pending approval` | Registro com `--scope project` ainda não aprovado: abra uma sessão do Claude Code na pasta do projeto e aprove (ou `claude mcp reset-project-choices` para perguntar de novo). |
| O Claude Code não mostra as ferramentas | Abra uma sessão nova do Claude Code depois de registrar; confira com `/mcp`. |
| Erro `backend_unavailable` ou `backend_start_failed` | O serviço não iniciou ou parou. Veja as últimas linhas de `logs\backend.log`; abra o aplicativo uma vez para conferir o FFmpeg; tente de novo. |
| Erro `backend_timeout` ou o serviço "não responde" | Há um processo segurando o serviço sem responder. Veja o `pid` em `config\backend.json`, encerre-o (`Stop-Process -Id <pid>`) e tente de novo. Um `backend.json` ou `backend.lock` que sobrou de um processo que já terminou é ignorado sozinho; não é preciso apagar nada. |
| Porta ocupada | O serviço tenta as portas 47821, 47822 e 47823 e, se todas estiverem ocupadas, usa uma porta livre qualquer; a porta atual fica em `config\backend.json` e em `get_app_status`. Só é preciso liberar a porta se você iniciou o app com `--port` fixo. |
| O serviço some depois de um tempo | É o encerramento por inatividade (`backend_idle_minutes`, padrão 30, registrado como "Encerrando o serviço por inatividade" no `backend.log`). A próxima chamada do MCP inicia o serviço de novo. Para mudar o tempo, edite `backend_idle_minutes` no `app_config.json` com o app fechado. |
| `get_app_status` traz `ffmpeg_warning` | O FFmpeg configurado no aplicativo não existe mais ou está incompleto; o AutoClip Studio está usando o FFmpeg detectado automaticamente. Corrija em Configurações › Desempenho. |
| Erro `path_not_allowed` | A pasta está fora de `mcp_allowed_roots` (veja acima como liberar). |
| Erros `path_unc`, `path_traversal`, `path_not_absolute`, `invalid_path` | Informe o caminho absoluto local da pasta, ex.: `C:\Users\ana\Videos\Aula 3`. |
| Erro `folder_not_listed` / `folder_ambiguous` | Adicione a pasta com `add_video_folder` ou use o caminho completo quando houver duas pastas com o mesmo nome. |
| Erro `confirm_required` | `cancel_all_jobs` precisa de `confirm=true` (confirme com o usuário). |
| Erro `assemblyai_key_missing` | Salve a chave da AssemblyAI no aplicativo antes de trocar o motor de transcrição. |
| Tarefa demorada | Normal na primeira vez (transcrição local). Use `get_job_status` com `wait_seconds=30` repetidamente até `final=true`. |
| Acentos ou emojis quebrados | Garanta `-e PYTHONUTF8=1` no registro. |
| O MCP e o aplicativo parecem não compartilhar as mesmas pastas | Os dois precisam usar a mesma pasta de dados; se você definiu `AUTOCLIP_HOME` para o app, passe o mesmo valor no registro (`-e AUTOCLIP_HOME=...`). |

Logs: `%LOCALAPPDATA%\AutoClip Studio\logs\mcp.log` (servidor MCP) e `backend.log` (serviço). O canal stdout do
`mcp_server.py` é exclusivo do protocolo; mensagens de diagnóstico vão para o log e para o stderr.
