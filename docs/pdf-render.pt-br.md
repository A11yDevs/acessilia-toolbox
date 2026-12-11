# Renderização de páginas (`pdf.render`)

> Esta é a tradução para português brasileiro de
> [pdf-render.md](pdf-render.md). A versão em inglês é a fonte
> autoritativa em caso de divergência.

`pdf.render` transforma uma página de um documento em uma imagem PNG. O
provider é o `pymupdf-pdf` (PyMuPDF, no próprio processo). Três versões do
contrato são publicadas lado a lado.

| | Versão 1 | Versão 2 | Versão 3 (mais recente) |
|---|---|---|---|
| Entradas | PDF | PDF, PNG, JPEG | PDF, PNG, JPEG |
| Parâmetros | `page_number`, `dpi` | `page_number`, `dpi`, `max_side`, `clip` | esses, mais `shrink_to`, ou `raw_clip` com `clip_min_side` e `clip_policy`, e o estado da renderização |
| Resultado | `artifact/image@1`, PNG inline em base64 | `artifact/image@2`, PNG guardado como artefato (`by_reference`) | `artifact/image@3`: os mesmos campos de imagem mais `applied`, `no_op_reason`, `clip_used` e `binding`; PNG guardado como artefato (`by_reference`) |
| Seleção | só com `version=1` explícito | só com `version=2` explícito | padrão quando nenhuma versão é informada |

As versões 1 e 2 continuam executáveis pela REST (`version=1|2`) e pelo CLI
(`--capability-version 1|2`) enquanto os clientes migram, e nenhuma delas é
alterada pela versão 3. As ferramentas MCP, que não recebem versão, e as ações
PDDL expõem só a versão 3. O catálogo marca a versão 3 com `latest: true`
(veja [api.md](api.md#capability-versions)).

## Versão 3

A versão 3 é uma revisão aditiva: mantém a superfície de requisição da versão 2
e acrescenta um grupo de transformação por vez, além do estado de execução do
resultado. Clientes que dependem do documento estrito `artifact/image@2`
continuam pedindo `version=2`.

### Parâmetros

| Nome | Tipo | Padrão | Significado |
|---|---|---|---|
| `page_number` | inteiro ≥ 1 | `1` | Página, a partir de 1. Uma entrada PNG ou JPEG tem exatamente uma página. |
| `dpi` | inteiro 1–600 | `150` | Resolução: a escala é `dpi / 72` pixels por unidade de página. |
| `max_side` | inteiro 16–10000 | nenhum | Limite, em pixels, do maior lado da saída. Junto com `dpi`, vale a menor escala. |
| `clip` | objeto | página inteira | Região a renderizar, como na versão 2. |
| `shrink_to` | número, 0 < `shrink_to` < 1 | nenhum | Escala alvo, em pixels por unidade de página. A renderização a usa quando ela reduz a escala de `dpi`. |
| `raw_clip` | objeto | nenhum | Região a recortar: `left`, `top`, `right`, `bottom` e um `coord_origin` explícito (`TOPLEFT` ou `BOTTOMLEFT`). |
| `clip_min_side` | número ≥ 1 | `4` | Menor lado, em unidades de página, que o recorte `raw_clip` de melhor esforço mantém. |
| `clip_policy` | `"best_effort"` | `"best_effort"` | Como um `raw_clip` inutilizável é tratado: `best_effort` ajusta a região, nunca o resto da página. |

A combinação publicada `max_side` + `clip` continua válida e nenhum grupo de
transformação é obrigatório. O resto é exclusivo: `shrink_to` recusa
`raw_clip`, `max_side` e `clip`; `raw_clip` recusa `max_side` e `clip`. Nomes de
parâmetro desconhecidos são recusados. Toda recusa é um `400 invalid_input`.

`page_number`, `dpi`, `max_side`, `clip`, as unidades de página, a regra de
página rotacionada, a semântica do recorte e o limite de 20.000.000 de pixels
são exatamente os da versão 2 (abaixo).

### `shrink_to`

`shrink_to` é uma escala em pixels por unidade de página, e a escala de
renderização é `min(dpi / 72, shrink_to)`. Quando `dpi / 72` já está dentro de
`shrink_to`, nada seria reduzido, então **nada é renderizado**: o resultado é o
ramo de no-op e nenhum artefato de imagem é criado. Um `shrink_to` de `0.5`
renderiza a página com metade do tamanho natural (72 dpi); o no-op é alcançável
pedindo um `dpi` cuja escala seja igual ou menor que o limite (para
`shrink_to: 0.5`, qualquer `dpi` de 36 ou menos).

### `raw_clip` e `clip_policy: "best_effort"`

`raw_clip` recorta sem a normalização do `clip` da versão 2. A política é
aplicada nesta ordem: os cantos são normalizados, a caixa é convertida para a
origem canônica superior esquerda, intersectada com a página e, quando um lado é
menor que `clip_min_side`, crescida em torno do centro até esse mínimo e
deslocada (nunca ampliada além da página) para permanecer na página. Uma página
menor que `clip_min_side` é o próprio recorte de melhor esforço.

A caixa é expressa em **unidades de página da página efetiva**: a origem é o
canto do `CropBox` da página, então uma página cujo `CropBox` está inserido no
`MediaBox` é descrita, recortada e reportada nesse referencial, e coordenadas
fora dele são limitadas a ele em vez de resolvidas no `MediaBox`.

`clip_used` reporta a caixa aceita de volta na origem em que foi enviada. As
coordenadas são unidades de página que passam pelos retângulos de precisão
simples do PyMuPDF, então a ida e volta `BOTTOMLEFT` → `TOPLEFT` →
`BOTTOMLEFT` é exata nessa precisão e não em `float64`; caixas iguais são
comparadas com tolerância relativa de `1e-6`. A tela em pixels cobre todos os
pixels que a caixa aceita toca: na escala 1 a borda inicial é truncada e a final
arredondada para cima, de modo que uma região fracionária nunca perde uma linha
ou coluna.

Uma caixa que nenhum ajuste torna renderizável é recusada com um único erro,
`400 invalid_input` com `details.reason = "unusable_clip"` e nenhum artefato:
coordenada ausente ou não finita, campo ou `coord_origin` desconhecido, caixa de
área zero, ou caixa que não intersecta a página. A página inteira nunca é
renderizada em seu lugar, e esse caso nunca é um no-op.

### Resultado (`artifact/image@3`)

O resultado tem uma de duas formas.

**Aplicado** — um PNG foi guardado. Traz todos os campos de `artifact/image@2`
com o significado publicado, mais:

| Campo | Significado |
|---|---|
| `applied` | `true` |
| `clip_used` | A região `raw_clip` efetivamente aceita, no sistema de coordenadas e `coord_origin` em que foi enviada. Presente só quando `raw_clip` foi enviado. |
| `binding` | `request_fingerprint` (os parâmetros e as versões que responderam), `input_digest` (os bytes renderizados) e `versions` (composição, provider e runtime) |

**No-op** — nada foi renderizado, então não há imagem para baixar. Traz apenas
`applied: false`, `no_op_reason` e `binding`:

| Campo | Significado |
|---|---|
| `applied` | `false` |
| `no_op_reason` | `"already_within_scale"`, o único motivo de no-op bem-sucedido: a escala de `dpi` já está dentro do limite de `shrink_to` |
| `binding` | Como acima |

Não baixe artefato do ramo de no-op: `artifact_id` e os metadados de imagem
estão ausentes por contrato. `unusable_clip` é um motivo de erro, nunca um
`no_op_reason`.

**Limite de entrada:** a versão 3 aceita um payload binário efetivo de no
máximo 32 MiB (33.554.432 bytes). O limite é inclusivo e é verificado **antes**
do cache de execução e do provider, então uma entrada quente não pode responder
a uma requisição que o contrato recusaria. Qualquer valor acima dele é `413`
com o código estável `payload_too_large` e `details.max_bytes`, em qualquer
tamanho: o teto da própria capacidade é o que governa uma requisição da versão
3, não o orçamento de memória do deployment. A barreira de upload do deployment
continua sendo `413 upload_too_large` e não é substituída por ele: um upload
acima do limite do deployment é recusado antes de qualquer capacidade vê-lo.

A leitura do payload antes do cache vale **somente para a versão 3**. O provider
serve várias publicações, e `pdf.split`, `pdf.render@1`, `pdf.render@2` e
`document.text.spans` continuam transmitindo a entrada por streaming até o
limite de upload do deployment; nada no transporte nem no tamanho aceito delas
muda. A versão 2 mantém `artifact/image@2` e nunca retorna `payload_too_large`.

A renderização continua determinística e cacheável, e a chave de cache cobre a
versão da capacidade, a impressão digital da entrada e os parâmetros, como na
versão 2.

## Versão 2

### Parâmetros

| Nome | Tipo | Padrão | Significado |
|---|---|---|---|
| `page_number` | inteiro ≥ 1 | `1` | Página, a partir de 1. Uma entrada PNG ou JPEG tem exatamente uma página. |
| `dpi` | inteiro 1–600 | `150` | Resolução: a escala é `dpi / 72` pixels por unidade de página. |
| `max_side` | inteiro 16–10000 | nenhum | Limite, em pixels, do maior lado da saída. Junto com `dpi`, vale a menor escala. |
| `clip` | objeto | página inteira | Região a renderizar: `left`, `top`, `right`, `bottom` em unidades de página, mais `origin` (`TOPLEFT`, o padrão, ou `BOTTOMLEFT`). |

**Unidades de página** são pontos de PDF. Em entradas raster, são os pontos que
o PyMuPDF deriva da resolução da imagem: pixels a 72 dpi quando a imagem não
declara nenhuma. A resposta informa o tamanho da página nas mesmas unidades.

**Páginas rotacionadas:** em um PDF com `/Rotate`, as unidades de página são as
da página **já rotacionada**, como ela é exibida. O `clip` (incluindo a
conversão de `BOTTOMLEFT`), o `page_width`/`page_height` informados e o PNG
seguem esse espaço: uma página de 200 × 100 com `/Rotate 90` tem 100 × 200.
Coordenadas tiradas do espaço não rotacionado (o `MediaBox`) recortam a região
errada.

**Semântica do recorte:**
- Uma caixa `BOTTOMLEFT` é convertida para origem no topo com a altura da
  página.
- Cantos invertidos são normalizados.
- A caixa é intersectada com a página.
- Uma caixa que não toca a página, ou que deixa menos de uma unidade em alguma
  direção, é recusada.
- Campos desconhecidos, coordenadas não numéricas (inclusive strings numéricas
  e booleanos) ou não finitas e outras origens são recusados.

**Limite:** uma renderização acima de 20.000.000 de pixels (largura × altura)
é recusada; reduza o `dpi` ou defina `max_side`.

### Resultado (`artifact/image@2`)

O PNG fica no armazenamento de artefatos e é baixado com
`GET /v1/artifacts/{artifact_id}`. A lista `artifacts` da resposta traz a
referência dele ao lado do documento JSON. O documento informa o que foi de
fato aplicado:

| Campo | Significado |
|---|---|
| `artifact_id`, `media_type`, `size_bytes` | O PNG guardado (`image/png`) |
| `page_number`, `page_count` | Página renderizada e total de páginas da fonte |
| `page_width`, `page_height` | Tamanho da página em unidades de página |
| `clip` | Região renderizada, origem no topo, já intersectada com a página (a página inteira sem recorte) |
| `scale`, `dpi` | Pixels por unidade de página, e `scale × 72` |
| `width_px`, `height_px` | Tamanho do PNG em pixels |
| `source_media_type`, `source_filename` | A entrada |

A renderização é determinística, idempotente e cacheável: a chave de cache
cobre a versão da capacidade, a impressão digital da entrada e os parâmetros.

## Versão 1

Mantida sem mudanças por compatibilidade: só entrada PDF, `page_number` e
`dpi`, e o PNG inline em `image_bytes_base64` (`artifact/image@1`). Peça-a com
`version=1`.
