# AutoClip Studio — como instalar

*Made by Daniel Falcão*

## Instalar

1. Baixe o arquivo **AutoClipStudio_Setup.exe**.
2. Dê dois cliques nele. Não precisa ser administrador: o AutoClip é instalado só para o seu usuário do Windows,
   em `%LOCALAPPDATA%\Programs\AutoClip Studio`.
   - Se o Windows mostrar "O Windows protegeu o computador" (SmartScreen), clique em **Mais informações → Executar
     assim mesmo**. Isso acontece com programas novos que ainda não têm assinatura digital.
3. Escolha se quer o atalho na Área de Trabalho e clique em **Instalar**. Se o seu Windows não tiver o componente
   Microsoft Edge WebView2 (alguns Windows 10), o instalador baixa e instala ele sozinho (precisa de internet).
4. Abra pelo atalho **AutoClip Studio** (Área de Trabalho ou Menu Iniciar). Para deixar na barra de tarefas: com o app
   aberto, clique com o botão direito no ícone dele na barra → **Fixar na barra de tarefas**.

## Primeiro uso

- Na primeira transcrição o AutoClip baixa o modelo do Whisper escolhido (base ≈ 145 MB, small ≈ 484 MB). Depois
  funciona sem internet.
- A transcrição é feita no seu computador. A transcrição na nuvem (AssemblyAI) é opcional e paga: só é usada se você
  colocar a SUA chave em Configurações › Transcrição e autorizar o envio do áudio.

## Onde ficam os seus arquivos

| O quê | Onde |
|---|---|
| Vídeos prontos | `Vídeos\AutoClip Studio` (pode trocar em "Pasta de saída") |
| Projetos, configurações, perfis, timeline, logs | `%LOCALAPPDATA%\AutoClip Studio` |
| Modelos do Whisper | `%LOCALAPPDATA%\AutoClip Studio\models\whisper` |

Cada usuário do Windows tem as suas próprias pastas: ninguém vê os projetos, as configurações ou as chaves do outro.

## Atualizar

Rode o instalador da versão nova por cima. Os seus vídeos, projetos e configurações continuam onde estão.

## Desinstalar

Configurações do Windows › Aplicativos › **AutoClip Studio** › Desinstalar. O programa é removido; os seus vídeos,
projetos, configurações e modelos **ficam** (apague as pastas da tabela acima só se quiser remover tudo).

## Requisitos

- Windows 10 ou 11, 64 bits.
- 8 GB de RAM (recomendado; 4 GB funciona com o modelo "tiny" ou "base").
- ~700 MB livres para o programa + o tamanho do modelo do Whisper + espaço para os vídeos.
- Processador: qualquer x64 recente. A exportação usa a placa de vídeo quando disponível (AMD, NVIDIA ou Intel) e cai
  para o processador quando não.
- Placa NVIDIA (opcional): o Whisper usa a placa se as bibliotecas CUDA 12 estiverem instaladas; se não estiverem, ele
  usa o processador sozinho (um pouco mais lento) e avisa no log.
- Internet: só para baixar os modelos na primeira vez (e para a transcrição na nuvem, se você escolher usá-la).

## O que vem no instalador

O programa (Python e bibliotecas já embutidos — não precisa instalar Python), o FFmpeg 9.0, o Node.js (para o
"Editar na timeline"), as fontes das legendas e as licenças de cada componente (pasta `licenses` e
`THIRD_PARTY_NOTICES.txt`).
