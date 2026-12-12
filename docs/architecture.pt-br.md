# Arquitetura

[English](architecture.md)

## Visão geral

A Acessilia Toolbox generaliza o isolamento de dependências do antigo
Acessilia Structure Extractor. O projeto anterior isolava o Docling e expunha
um Processing Manifest canônico; a Toolbox amplia esse modelo para uma camada
genérica de capacidades determinísticas.

A fronteira é entre inteligência e ferramentas, não entre IA e ausência de IA.
Um planejador PDDL determinístico faz escolhas estratégicas e pertence ao Core
Agêntico. Um conversor ou extrator determinístico fica atrás da Toolbox.

## Responsabilidades

### Core Agêntico

É responsável pela intenção e pelos objetivos do usuário, estado semântico,
`problem.pddl`, conhecimento de domínio PDDL do agente, execução do planejador,
planejamento e execução, reflexão e decisões com intervenção humana,
construção de pipelines e memória, e seleção estratégica dos providers.

### Toolbox

É responsável pela descoberta de capacidades, contratos normalizados de
execução, interfaces REST e MCP, adapters, informações técnicas de saúde,
repetições e timeouts técnicos, transporte de artefatos por referência,
acesso ao cache, comandos opcionais de ciclo de vida explicitamente
solicitados e publicação da semântica PDDL das capacidades.

### Providers

Exemplos: docling-serve, MinerU, engines OCR, Pandoc, conversores e
renderizadores matemáticos, MinIO, serviços de cache, voz e validadores de
acessibilidade. Cada provider mantém suas dependências específicas.

## Algoritmos compartilhados com docstruct

A Toolbox depende de uma biblioteca do repositório do Core:
[`acessilia-docstruct`](https://github.com/A11yDevs/acessilia/tree/develop/libs/docstruct).
Ela contém algoritmos estruturais puros, como AST de tabelas, fusão e ordem
de leitura, sem dependências próprias. O builder usa seus ASTs de tabelas.

| Camada | Pacote | Pode depender de |
|---|---|---|
| 0 | `acessilia-docstruct` | Nada |
| 1 | Toolbox | docstruct |
| 2 | `acessilia-sdk` no repositório do Core | Contratos publicados da Toolbox: ids, versões e schemas; nunca este pacote |
| 3 | Core Agêntico | SDK e docstruct |

- **Dependências apontam para baixo.** A Toolbox não importa `acessilia_core`,
  os antigos `backend`/`frontend` ou `acessilia_sdk`.
  `tests/unit/test_architecture.py` verifica imports estáticos e chamadas
  literais reconhecidas de `__import__`/`import_module`, incluindo aliases,
  `name=` e `getattr` literal. Destinos calculados e indireção arbitrária ficam
  fora dessa verificação AST, que não é um sandbox de execução. Clientes usam
  REST/MCP.
- **Algoritmos compartilhados ficam no docstruct.** Cópias divergem: a antiga
  normalização de tabelas da Toolbox descartava células vazias, deslocando
  colunas, e não lia a grade do Docling. Ambos já estavam corrigidos no docstruct.
- **Runtime operacional limitado.** `acessilia_toolbox.operations` compõe
  algoritmos locais sob contratos versionados, conforme a
  [ADR-0032](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0032-toolbox-runtime-library-placement.md).
  As partes são [normalização de texto](text-normalization.md) e
  [proteção contra repetição](text-repetition-guard.md). Objetivos, obrigações e
  decisões semânticas do Core não entram nesse pacote.
- **Sem política de planejamento.** Nem docstruct nem Toolbox a implementam.
  Documentos estruturados carregam observações, não obrigações, métodos ou
  custos. `obligations` permanece vazio e sem marca `deprecated`, pois o schema
  1.1.0 foi publicado com esse campo.
- **Invariantes documentais vêm do docstruct.** Páginas, elementos, proveniência
  e caixas são verificados pelo validador do modelo contra `docstruct.manifest`.
  O teste `test_structured_document_contract.py` compara o schema publicado com
  `docstruct.manifest.field_specs`. Desde docstruct 0.5.4, isso também rejeita
  ids duplicados na mesma página, referências a páginas ausentes quando há
  descritores de páginas e divergências entre pai e referência de origem.
  Fragmentos só com elementos, elementos não listados e pais sem referência de
  origem mantêm sua aceitação. Nenhuma regra é copiada; os campos publicados
  permanecem iguais.
- **Casos compartilhados do contrato.** Desde docstruct 0.5.5, Core, SDK e
  Toolbox usam `docstruct.manifest_cases` em seus modelos (acessilia#470,
  critério 4). Cada caso se aplica aos snapshots compatíveis e ao exemplo do
  docstruct. O modelo deve rejeitá-lo pelo motivo esperado: problema de campo
  no mesmo local, campo desconhecido no local inserido ou mensagem da
  invariante. Os casos requerem dois elementos, o primeiro listado em uma
  página com proveniência.
- **Versões verdadeiras.** A restrição do manifest, como `"1.0.0+"`, precisa
  valer para o descriptor. Adapters com versão fixa só aceitam essa identidade
  (`acessilia_toolbox/catalogue.py`, #190). `create_app` e a exportação do
  contrato rejeitam catálogos inconsistentes.
- **Pin por hash.** docstruct vem do wheel de uma GitHub Release
  `docstruct-vX.Y.Z`, fixado por URL e `#sha256=`. Veja
  [como atualizar docstruct](dev-workflow.md#6-updating-docstruct).

## Ausência de estado persistente no processo

Cada requisição contém ou referencia tudo de que precisa. O estado
persistente fica fora da Toolbox.

``` text
Estado do agente       -> Persistência do Core Agêntico
Estado dos artefatos   -> MinIO / S3 / filesystem
Estado operacional     -> Valkey / Redis / fila opcional
Processo da Toolbox    -> Apenas estado efêmero
```

Isso permite escalar horizontalmente e substituir instâncias.

## Topologia de execução

**Comportamento implementado.** A API completa e o modo gateway usam a mesma
imagem com factories diferentes. Cada deployment Compose versionado declara
uma instância da API. A topologia de réplicas abaixo é a referência de
infraestrutura da
[ADR-0006](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0006-availability-and-failover.md),
não um deployment de réplicas fornecido por esses arquivos Compose.

``` mermaid
flowchart LR
    Core[Core Agêntico ou SDK]
    subgraph Environment[Ambiente de produção ou homologação]
      subgraph API[Processo da API completa]
        Executor[Executor de capacidades e adapters]
        Relay[Relay de chat VLM]
      end
      Sidecars[Processos independentes de providers]
      Store[(Storage de artefatos)]
      Cache[(Cache Valkey opcional)]
      Executor --> Sidecars
      Executor --> Store
      Executor --> Cache
    end
    External[Serviços externos: Edge TTS, GitHub, Hugging Face]
    Executor -->|Edge TTS / datasets| External
    subgraph ModelHost[Host do modelo]
      Gateway[Processo gateway com limitador VLM]
      Llama[Processo llama-server]
      Gateway --> Llama
    end
    Core -->|Requisição de capacidade| Executor
    Core -->|Requisição de chat| Relay
    Executor -->|Capacidade VLM| Gateway
    Relay --> Gateway
```

**Alternativa textual:** Uma requisição de capacidade entra na API completa.
O executor chama um adapter e um processo de provider ou uma implementação
local, acessando o storage e o cache opcional. Adapters locais ainda podem
chamar serviços externos: `edge-tts` acessa o serviço de nuvem da Microsoft, e
adapters de datasets acessam GitHub ou Hugging Face. Chats usam o relay VLM
assíncrono. Na configuração com gateway central, capacidades VLM e chats
alcançam um gateway separado no host do modelo, que chama o llama-server.
Produção e homologação têm APIs e limites locais independentes. Compartilhar
um gateway reúne apenas o tráfego que atravessa o limitador daquele provider
naquele processo.

### Processos e caminhos

- [Factory da API completa](../src/acessilia_toolbox/api/app.py): catálogo,
  executor, storage, cache opcional, rotas REST e VLM.
- [Factory do gateway](../src/acessilia_toolbox/api/gateway_app.py): liveness
  e rotas de chat e saúde VLM. As rotas VLM são autenticadas por padrão;
  `TOOLBOX_ALLOW_UNAUTHENTICATED=1` é a opção explícita de desenvolvimento local,
  e `/v1/health` é público. Não possui executor de capacidades, storage, cache
  de execução ou fila de jobs; não expõe `/v1/ready`.
- **Caminho de capacidade:** REST → executor → adapter → provider. O trabalho
  síncrono roda no threadpool da requisição, usando
  [run_blocking](../src/acessilia_toolbox/api/blocking.py) quando a posse de
  streams e slots precisa sobreviver ao cancelamento da corrotina.
- **Caminho de chat:** requisição → relay assíncrono → endpoint VLM configurado.
  O exemplo de gateway central acrescenta gateway → llama-server.

Não existem workers de fila. Threads, processos de workers do Uvicorn e
processos de sidecars são recursos diferentes. O [comando da imagem](../Dockerfile)
inicia um processo Uvicorn sem `--workers`; processos adicionais teriam limites
e identidades de operação independentes.

### Limites e responsabilidades

| Recurso | Escopo e comportamento | Fonte |
|---|---|---|
| `TOOLBOX_MAX_CONCURRENT_EXECUTIONS` | Padrão 4, mínimo 1, por processo da API completa. Admite requisições donas em `POST /v1/capabilities/{id}:execute`, `POST /v1/artifacts` e em cada requisição dedicada `/v1/datasets/*`; responde 503 sem espera quando esgotado. Rotas de datasets ficam fora do registro de operações nomeadas. Chat VLM, CLI e MCP ficam fora deste limite de admissão. Repetições nomeadas idênticas aguardam assincronamente, sem outro slot, após verificar o conteúdo fornecido. | [app.py](../src/acessilia_toolbox/api/app.py), [rest.py](../src/acessilia_toolbox/api/rest.py) |
| Threadpool | Executa trabalho síncrono de providers e storage, incluindo esperas HTTP. O semáforo de admissão não define seu tamanho. Parsing/spooling multipart e preparação de entradas repetidas não constituem um orçamento de memória do host. | [blocking.py](../src/acessilia_toolbox/api/blocking.py), [rest.py](../src/acessilia_toolbox/api/rest.py) |
| VLM `max_concurrency` | Um semáforo por id de provider no processo, compartilhado por adapters e chats. Providers, processos e réplicas distintos têm semáforos independentes. Chat usa `slot_wait_seconds`; capacidades síncronas aguardam o semáforo sem esse prazo de aquisição. | [openai_vlm.py](../src/acessilia_toolbox/providers/openai_vlm.py), [vlm_gateway.py](../src/acessilia_toolbox/api/vlm_gateway.py) |
| Gateway central | Coordena ambientes somente quando todo o tráfego de modelo usa o mesmo processo e id de provider. Outro gateway cria outro limitador local. | [Runbook do gateway](../deploy/vlm-gateway/README.md) |
| Registro de operações | Estado local de execução, repetição e cancelamento nomeados. Não é fila durável nem idempotência distribuída. Repetições e cancelamentos precisam chegar ao processo dono da operação. Rotas dedicadas `/v1/datasets/*` são controladas por admissão, mas não passam por esse registro por decisão de contrato. Retenção, aguardantes e orçamentos de preparação continuam em #182. | [operations.py](../src/acessilia_toolbox/core/operations.py) |
| Recursos do host | Os semáforos não impõem orçamento agregado de RAM/VRAM. Limites de contêiner são outra camada; réplicas aumentam a concorrência agregada. | [Compose de produção](../docker-compose.production.yml), [Deployment de produção](production-deployment.md) |

### Ids de provider e processos reais

O cadastro em [providers-config.yaml](../providers-config.yaml) descreve
bindings; não comprova disponibilidade do serviço nem instalação de pacotes.
Deployments podem substituir endpoints. Agrupe ids pelo endpoint configurado:

| Processo ou serviço | Adapters ou papel |
|---|---|
| docling-serve | `docling`, `docling-layout`, `docling-ocr`, `docling-math` e `docling-chem` compartilham o endpoint Docling. |
| MinerU | `mineru`, `mineru-layout` e `mineru-ocr` compartilham o endpoint MinerU. |
| Sidecar de renderização PDF/UA | `pandoc-pdf-ua` e `pandoc-docx` compartilham o endpoint. |
| Gateway VLM central e llama-server | Capacidades `qwen3-vl-8b` e chats usam o gateway configurado; o gateway mantém a conexão com o servidor do modelo. |
| Sidecars independentes | PP-FormulaNet, RapidLaTeXOCR, orientação RapidOCR, math-speech, veraPDF, Piper, Audiveris/Nougat opcionais e TeleOCR quando configurado têm endpoints/processos próprios. |
| Adapters locais | `pymupdf-pdf`, `pure-media-inspect`, adapters de texto/normalização (`docstruct-repetition`, `docstruct-text`, `pure-text`, `pure-code`, `pure-chem`, `pure-accessibility`), `homr` opcional e adapters de datasets (`dataset-github`, `dataset-huggingface`) rodam no processo da API. `edge-tts` também é local, mas chama o serviço de nuvem da Microsoft; seu executor condicional de quatro workers é um pool de threads separado quando já existe um event loop em execução. `math-speech` também faz conversão reversa localmente, embora seu descriptor declare transporte HTTP. |
| Infraestrutura | MinIO/S3 guarda artefatos; Valkey/Redis opcional guarda caches de execução/providers. Nenhum é worker de fila. |

**Exemplos de dispositivos configurados:** homologação seleciona a imagem
CPU do Docling e o build CPU do MinerU; produção usa `cpu` como padrão de
`MINERU_DEVICE_MODE` ([Compose de homologação](../docker-compose.staging.yml),
[Compose de produção](../docker-compose.production.yml)). PP-FormulaNet está
[fixado em CPU](../docker/pp-formulanet/server.py). A imagem opcional do Nougat
instala PyTorch somente CPU; o ramo `torch.cuda.is_available()` é legado e
inativo nessa imagem
([Dockerfile](../docker/nougat-cpu.Dockerfile)). Contrato uniforme de dispositivo,
overrides GPU e proveniência são #148; o diagrama não os implementa.

### Liveness e readiness

| Verificação | Cobertura | Fonte |
|---|---|---|
| `GET /v1/health` | Apenas liveness do processo, nas duas factories. | [rest.py](../src/acessilia_toolbox/api/rest.py) |
| `GET /v1/ready` | Catálogo estrutural, provider selecionado por `TOOLBOX_READY_PROVIDER` (padrão `docling`) e disponibilidade efetiva de escrita. Não verifica todos os sidecars, VLM ou Valkey. | [rest.py](../src/acessilia_toolbox/api/rest.py) |
| `GET /v1/vlm/health` | Providers VLM configurados; outros não contam. Existe nas duas factories. | [vlm_gateway.py](../src/acessilia_toolbox/api/vlm_gateway.py) |
| Healthcheck Compose | Usa `/v1/health`. A API de produção depende do inicializador MinIO concluído, não de todos os sidecars. | [Compose de produção](../docker-compose.production.yml) |

O defeito de readiness de #149 foi corrigido: primário indisponível com
`fallback_mode=disabled` não fica pronto para escrita só porque o secundário
aceita leituras. A verificação considera a política efetiva de escrita e
guarda a resposta por cinco segundos
([storage.py](../src/acessilia_toolbox/providers/storage.py)). Uma resposta
positiva é uma observação recente, não uma garantia sobre o próximo upload.

### Timeouts configurados e cancelamento

Estes exemplos vêm da configuração versionada; variáveis de ambiente podem
alterá-los independentemente:

| Configuração | Slots VLM | Espera de slot no chat | Timeout HTTP | Fonte |
|---|---|---|---|---|
| Gateway central | 2 | 1800 s | 600 s | [Configuração do gateway](../deploy/vlm-gateway/providers-config.yaml) |
| API de produção | 4 locais | 120 s | 2700 s | [runtime.env.example](../deploy/production/runtime.env.example), [Compose de produção](../docker-compose.production.yml) |

O timeout de leitura do HTTPX limita a espera pelo próximo bloco, não a
geração inteira: um stream que progride pode durar mais. O relay fecha sua
conexão upstream e libera o slot quando há desconexão ou cancelamento
([vlm_gateway.py](../src/acessilia_toolbox/api/vlm_gateway.py)).

Operações REST nomeadas têm cancelamento cooperativo nos checkpoints do
executor e da publicação. Não conseguem interromper à força uma chamada
síncrona de provider já em andamento. Rotas dedicadas `/v1/datasets/*` são
controladas por admissão, mas não são operações nomeadas e não participam de
retries nem do cancelamento por esse registro. A limpeza espera o trabalho
bloqueante liberar streams e slots; o
cancelamento não apaga artefatos ou caches compartilhados. Uma thread de
capacidade aguardando vaga VLM mantém seu slot de admissão até a chamada
bloqueante retornar, mesmo após a desconexão do chamador; sem prazo de
aquisição, um VLM saturado pode atrasar capacidades não relacionadas (#244).
Isso difere da limpeza imediata da conexão upstream do chat e de cancelamento
durável de jobs. Veja a [API](api.md) e
[operations.py](../src/acessilia_toolbox/core/operations.py).

### Réplicas e infraestrutura compartilhada

**Topologia de referência:** réplicas compatíveis atrás de um balanceador,
com storage e cache compartilhados, conforme ADR-0006. Os arquivos Compose
versionados fornecem uma API, não esse deployment com réplicas e balanceador.

O compartilhamento precisa ser configurado. Volumes de filesystem com o mesmo
nome não são compartilhados entre hosts por causa do nome. Sem S3 configurável,
a [factory](../src/acessilia_toolbox/api/app.py) pode escolher filesystem como
primário; réplicas precisam de um mount realmente compartilhado.

`TOOLBOX_ARTIFACT_FALLBACK_MODE` controla escritas durante indisponibilidade:
`disabled` proíbe escritas no backup; `local` permite backup sem prometer acesso
por outras réplicas; `shared` declara que a infraestrutura disponibiliza o
backup a todas. A opção não cria nem verifica o mount. A busca/leitura existente
é separada da política de escrita
([storage.py](../src/acessilia_toolbox/providers/storage.py)).

Valkey compartilha resultados somente quando réplicas usam o mesmo serviço,
banco e prefixo de chaves ([cache.py](../src/acessilia_toolbox/providers/cache.py)).
Sem configuração de cache utilizável, o executor usa `NullCache`.
Cache compartilhado e réplicas não distribuem semáforos, identidades de operação
ou deduplicação de execuções em andamento. Um id de artefato não implica
disponibilidade em deployment independente
([ADR-0013 do Core](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0013-source-files-for-independent-toolboxes.md));
o [runbook de produção](production-deployment.md) cobre a operação do storage.

Veja também [API](api.md), [diagramas](uml/architecture.md),
[runbook de produção](production-deployment.md) e
[runbook do gateway](../deploy/vlm-gateway/README.md). Ciclo de vida/status
(#108/#137), dispositivos explícitos (#148) e orçamentos de memória (#182)
atualizam essa topologia quando entregues; são trabalhos separados.

## Modelo de capacidades

``` text
Capacidade
  -> Contrato semântico
  -> Um ou mais providers
  -> Bindings REST/MCP
  -> Semântica PDDL opcional
```

A capacidade descreve o que pode ser feito; o provider, como fazê-lo.

``` yaml
id: document.structure.extract
version: 1
input:
  type: artifact/document
output:
  type: artifact/structured-document
semantics:
  requires: [text_available]
  produces: [structured, has_ast]
providers:
  - docling
  - mineru
```

## Fronteira de seleção de providers

A Toolbox pode escolher automaticamente entre réplicas tecnicamente
equivalentes. Não deve escolher silenciosamente entre alternativas
semanticamente diferentes. O chamador pode especificar:

``` json
{"capability": "document.structure.extract", "provider": "docling"}
```

Ou delegar explicitamente:

``` json
{"capability": "document.structure.extract", "provider": "auto"}
```

`auto` precisa de uma política documentada.

## Fronteira PDDL

O planejamento combina três entradas: fragmentos de capacidades da Toolbox,
domínio do agente com ações e regras específicas, e problema com objetos,
estado observado, restrições e objetivo. O Core compõe as duas primeiras no
`domain.pddl`, gera `problem.pddl` e controla o planejador.

``` text
Fragmentos da Toolbox + Domínio do agente -> Compositor -> domain.pddl
Estado observado + Objetivo              -> Problema   -> problem.pddl
domain.pddl + problem.pddl -> Planejador -> Plano -> Executor do agente -> Toolbox
```

## Fluxo de artefatos

Payloads grandes devem viajar por referência quando possível:

``` text
Upload -> object.store -> artifact_id
Agente -> capability.execute(artifact_id)
Provider -> saída
Toolbox -> object.store(saída) -> output_artifact_id
```

Um fingerprint como SHA-256 pode apoiar deduplicação, proveniência e cache
determinístico.

## Relação com o antigo Structure Extractor

Permanecem o isolamento de dependências pesadas, escalabilidade independente
dos serviços, abstração de backend, intenção REST/MCP, contratos canônicos
versionados, testes de snapshot/integração e Docling como serviço externo.

A Toolbox passou a ser genérica. Objetos do Docling não são contratos do Core;
Processing Manifest é um dos artefatos/schemas possíveis, não o único contrato.
Providers são capacidades, em vez de classes fixas de extratores. O estado
persistente de workflows fica fora da Toolbox. A semântica PDDL pode ser
publicada para composição, enquanto o planejamento continua externo.
