# Capacidade de Síntese de Áudio (`audio.synthesize`)

A capacidade `audio.synthesize` converte conteúdo em texto puro ou markdown em
artefatos de áudio falado (`audio/mpeg` ou `audio/wav`), provendo representações
faladas acessíveis de documentos.

## Visão Geral

Seguindo os princípios arquiteturais do ecossistema Acessilia:
- **Princípio 4 da Constituição (Isolamento de Provedores):** Bibliotecas leves ou
  baseadas em nuvem rodam in-process, enquanto motores neurais e runtimes pesados de
  aprendizado de máquina rodam fora do processo em sidecars dedicados.
- **Princípio 5 (Trânsito por Referência de Artefatos):** O áudio binário sintetizado
  é armazenado diretamente no repositório de artefatos configurado (MinIO ou fallback
  no sistema de arquivos local). A resposta da capacidade retorna uma referência
  imutável (`audio-export@1`), nunca embutindo bytes de áudio nas cargas da API ou MCP.
- **ADR-0003 & Issue #73:** Elimina o desvio operacional de síntese de áudio in-process
  no core agentic, centralizando a execução na Toolbox.

---

## Provedores

| Provedor | Transporte | Formato de Saída | Offline / Local | Motor |
|---|---|---|---|---|
| `piper-tts` (principal) | `http` (sidecar) | `audio/mpeg` (MP3, padrão) ou `audio/wav` | Sim (100% Offline) | Piper ONNX Runtime |
| `edge-tts` (desligado por padrão) | `in_process` | `audio/mpeg` (MP3) | Não (API Nuvem) | Microsoft Edge Speech Service |

O `piper-tts` fala o documento no próprio servidor. O `edge-tts` envia o texto à
Microsoft; por isso, uma implantação só o serve com `TOOLBOX_EDGE_TTS_ENABLED=true` no
`.env`. A Toolbox nunca troca um pelo outro: o pedido nomeia o provedor, uma falha do
Piper é informada como falha, e um pedido ao `edge-tts` desligado falha com
`provider_not_found`.

### 1. `edge-tts` (In-Process)

O `edge-tts` comunica-se com o serviço de voz da Microsoft via WebSockets, sem demandar
pesos de modelos neurais locais (pacote Python de ~70KB).

Antes de ligá-lo, decida se seus documentos podem sair do servidor, avise os usuários e
libere o acesso do servidor a `speech.platform.bing.com`. Depois defina
`TOOLBOX_EDGE_TTS_ENABLED=true`, recrie o contêiner e instale o extra opcional `audio` na
imagem (argumento de build `TOOLBOX_EXTRAS`) ou no ambiente:

```bash
pip install "acessilia-toolbox[audio]"
```

**Recursos:**
- Particionamento em nível de parágrafo (padrão de 1500 caracteres) com divisão em
  fronteiras de sentenças para parágrafos excessivamente longos.
- Síntese assíncrona de blocos com concorrência limitada (`concurrency=5`).
- Concatenação das partes em um fluxo contínuo MP3.

**Parâmetros:**
| Parâmetro | Tipo | Padrão | Descrição |
|---|---|---|---|
| `voice` | `str` | `pt-BR-FranciscaNeural` | Identificador da voz (ex.: `pt-BR-AntonioNeural`, `en-US-AriaNeural`) |
| `language` | `str` | `pt-BR` | Código do idioma (ex.: `pt-BR`, `en-US`) |
| `rate` | `str \| float` | `null` | Ajuste de velocidade (ex.: `"+20%"`, `1.2`, `"-10%"`) |
| `volume` | `str \| float` | `null` | Ajuste de volume (ex.: `"+10%"`, `0.8`) |
| `pitch` | `str \| int` | `null` | Ajuste de tom (ex.: `"+50Hz"`, `"-20Hz"`) |
| `chunk_size` | `int` | `1500` | Tamanho máximo em caracteres por bloco de texto |
| `concurrency` | `int` | `5` | Máximo de requisições concorrentes de síntese de blocos |

---

### 2. `piper-tts` (Sidecar Docker HTTP)

O `piper-tts` oferece síntese neural de texto para fala local, de baixa latência e offline
usando ONNX Runtime (< 0.1 Real-Time Factor em CPUs modernas).

Pelo Princípio 4, roda como um serviço sidecar HTTP isolado:
- **Dockerfile:** `docker/piper-tts.Dockerfile`
- **Porta Padrão:** `5012`
- **Modelo Padrão:** `pt_BR-faber-medium` (parte da imagem, em `/models`; o build confere o digest)
- **Imagem Publicada:** `ghcr.io/a11ydevs/acessilia-toolbox-piper-tts`

**Configuração (`.env`):**

```bash
PIPER_TTS_URL=http://piper-tts:5012
PIPER_TTS_PORT=5012
# PIPER_TTS_IMAGE=ghcr.io/a11ydevs/acessilia-toolbox-piper-tts:develop
#PIPER_DOWNLOAD_VOICES=false
#PIPER_SENTENCE_SILENCE=0.35
#PIPER_MAX_AUDIO_SECONDS=14400
#PIPER_MAX_AUDIO_BYTES=268435456
```

**Parâmetros:**
| Parâmetro | Tipo | Padrão | Descrição |
|---|---|---|---|
| `voice` | `str` | `pt_BR-faber-medium` | Nome do modelo de voz em `/models` (ex.: `pt_BR-edresson-low`) |
| `language` | `str` | `pt-BR` | Tag de idioma |
| `format` | `str` | `mp3` | `mp3` (64 kbit/s, mono) ou `wav` |
| `speaker_id` | `int` | `null` | ID do locutor em modelos multi-speaker |
| `length_scale` | `float` | `null` | Escala de velocidade/duração (ex.: `1.1` para mais lento, `0.9` mais rápido) |
| `noise_scale` | `float` | `null` | Escala de ruído de fonemas (padrão `0.667`) |
| `noise_w` | `float` | `null` | Escala de largura de ruído de fonemas (padrão `0.8`) |
| `sentence_silence` | `float` | `0.35` | Segundos de silêncio entre frases, de `0` a `10` |

O padrão de `sentence_silence` é `PIPER_SENTENCE_SILENCE`, lido pela Toolbox; recrie o
contêiner dela depois de mudá-lo. O valor faz parte da chave do cache, então um novo vale
também para documentos já falados. Em `text/plain`, cada linha é uma frase própria: um título
ou uma linha de código sem ponto final não emenda na linha seguinte. Em `text/markdown`, só
uma linha em branco separa.

Com `0` não há silêncio adicional, mas as linhas de `text/plain` continuam a encerrar frases.

A Toolbox e o sidecar devem ser atualizados juntos. O sidecar repete em
`X-Sentence-Silence-Seconds` o silêncio que aplicou, e a chamada falha, sem guardar nada,
quando ele não é o pedido. Um sidecar antigo não envia o cabeçalho: uma chamada com silêncio
falha, e uma com `sentence_silence` `0` é aceita, pois esse sidecar não acrescenta nenhum.

Cada resposta tem um orçamento, com fala e silêncio somados: `PIPER_MAX_AUDIO_SECONDS`
(4 horas, cerca de 200.000 caracteres) e `PIPER_MAX_AUDIO_BYTES` (256 MiB, cerca de 1 h 40 min
de WAV a 22.050 Hz; 4 horas de MP3 ocupam 115 MB). O sidecar lê os dois, para assim que o áudio
passa de um deles e responde 413; a Toolbox informa entrada inválida. A produção usa os
padrões, pois roda o sidecar sem variáveis de ambiente.

`/health` só responde 200 depois que a voz padrão foi carregada e uma palavra virou um MP3
válido naquele processo; caso contrário, responde 503 com o motivo. `/version` informa o
SHA-256 do modelo dessa voz e o da sua configuração, que vão para o `toolchain` de cada
resultado.

Os arquivos do Compose não montam volume em `/models`: um volume nomeado é preenchido pela
imagem uma única vez e manteria aquela voz depois de uma atualização da imagem.

Outra voz precisa estar em `/models`. Com `PIPER_DOWNLOAD_VOICES=true`, o sidecar baixa as
conhecidas (`pt_BR-edresson-low`, `en_US-lessac-medium`) quando um pedido as nomeia; elas se
perdem quando o contêiner é recriado. Isso vem
desligado, e a produção não usa: o digest da imagem não cobre esse arquivo.

O sidecar codifica o MP3 frase por frase em um único fluxo; assim, um documento longo não
mantém o áudio sem compressão na memória. Ele fala um documento por vez: um pedido espera
o anterior, e a espera conta no limite de 300 segundos. Em uma máquina de 4 núcleos, um
texto de 10.265 caracteres (12 minutos de áudio) levou 25 segundos.

---

## Esquema de Saída (`schemas/audio-export@1.json`)

Os metadados de saída cumprem com `schemas/audio-export@1.json`:

```json
{
  "artifact_id": "sha256:d8a2...3f",
  "media_type": "audio/mpeg",
  "size_bytes": 105432,
  "duration_seconds": 12.45,
  "voice": "pt-BR-FranciscaNeural",
  "language": "pt-BR",
  "chunk_count": 3,
  "toolchain": {
    "provider": "edge-tts",
    "edge_tts": "6.1.12"
  }
}
```

---

## Exemplo de Execução via API

Execução via REST:

```bash
curl -X POST http://localhost:8000/v1/capabilities/audio.synthesize:execute \
  -F "file=@capitulo1.txt;type=text/plain" \
  -F 'parameters={"voice":"pt_BR-faber-medium"}' \
  -F "provider=piper-tts"
```

A resposta contém os metadados de execução e o ID do artefato binário. O arquivo
de áudio pode ser baixado em `/v1/artifacts/{artifact_id}`.
