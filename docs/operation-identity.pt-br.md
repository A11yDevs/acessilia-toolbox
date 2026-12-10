# Identidade da requisição de operação

Inglês: [English version](operation-identity.md).

Um `operation_id` identifica uma execução lógica dentro de uma tarefa. Reutilizá-lo
retorna a resposta ou erro de execução original apenas quando a requisição
completa corresponde. Contra uma identidade selada e retida, requisição validada
conflitante recebe o erro existente `400 invalid_input`;
requisições malformadas ou não suportadas mantêm seus erros
normais de validação. Outra tarefa recebe `404 operation_not_found`; a autenticação
é verificada primeiro. `attempt_id` muda a cada tentativa HTTP e não participa da
identidade. Chamadas sem os headers de operação mantêm a execução independente.

Isso aplica a invariante de retry da
[ADR-0019 aceita](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0019-operation-identifiers-and-cancellation.pt-br.md)
com a alteração da [ADR-0035](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0035-cancellation-publication-boundary.pt-br.md)
e corrige [#173](https://github.com/A11yDevs/acessilia-toolbox/issues/173).
Não acrescenta versão de capacidade, campo público, código de erro, armazenamento
ou estado de workflow. O registro local ao processo mantém apenas um digest
privado junto ao resultado existente; não expõe o digest nem seu material de origem.

## O que precisa corresponder

| Campo | Regra de correspondência |
|---|---|
| Rota | Upload de artefato e execução de capacidade são distintos, inclusive para `artifact.store`. |
| Capacidade | Id/versão resolvidos e dados de vinculação do manifesto, exceto `execution.pre_cache_validation`, que não altera o que a requisição pede. |
| Provider | Descritor resolvido, incluindo versão e configuração. |
| Entrada enviada | Bytes exatos, nome efetivo do arquivo e tipo de mídia. |
| Entrada referenciada | Id canônico `sha256:`; o digest equivalente sem prefixo corresponde. |
| Parâmetros | Objeto JSON interpretado, chaves ordenadas e codificação UTF-8 compacta; ordem de chaves e espaços não importam. |
| Idioma/cache | Idioma e `no_cache` efetivos, incluindo valores padrão. |

O id do provider e a versão da capacidade resolvidos são passados à execução,
selecionando o padrão antes da vinculação. Retry que resolve padrões ou
configuração diferentes é recusado. Tipos JSON dos parâmetros e ordem dos arrays
permanecem distintos; números não finitos e strings UTF-8 inválidas são recusados.
Arquivo JSON enviado continua sendo comparado por bytes: reformatá-lo altera a
requisição. Nome e tipo de mídia importam porque os providers podem observá-los.

Registries são carregados na criação da aplicação e permanecem estáveis durante
requisições. Não há hot reload concorrente suportado. Fixar o id do provider e a
versão da capacidade não transforma configuração mutável em snapshot; alterações exigem
nova aplicação/implantação. Testes que mudam configuração entre requisições
verificam detecção de divergência, não mutação suportada durante a execução.

Retries de artefatos comparam a referência imutável do chamador sem novo download.
Nome/tipo de mídia resolvidos do storage pertencem à execução e ao resultado
originais. Indisponibilidade ou alteração posterior de metadados não impedem
recuperar esse resultado; outro id de artefato impede. Upload e referência são
requisições diferentes mesmo quando os bytes coincidem.

O campo REST `parameters` segue a [política JSON da API](api.md#rest-parameter-json-policy):
chaves únicas por objeto, números finitos, strings/chaves decodificadas
representáveis em UTF-8 e no máximo 64 níveis de objetos/arrays, incluindo a
raiz. A regra vale com e sem
identificadores. Pares de surrogates escapados válidos são aceitos; Unicode não
é normalizado. Parâmetros recusados liberam apenas a entrada de preparação do
dono, permitindo retry corrigido; uma tentativa inválida de junção não remove
a entrada de outra requisição. A validação precede hash e recuperação da entrada,
após autenticação, escopo e admissão. A camada multipart decodifica os bytes
antes do parser; sua recuperação de charset não é validação estrita dos bytes
UTF-8 originais ([#216](https://github.com/A11yDevs/acessilia-toolbox/issues/216)).
A harmonização MCP/CLI é separada ([#217](https://github.com/A11yDevs/acessilia-toolbox/issues/217)).

## Admissão, concorrência e falhas

O dono reserva o id antes de preparar a entrada, preservando cancelamento nessa
etapa. O digest validado é selado antes da execução. Um retry prepara sua própria
identidade, aguarda o selo se necessário, compara e só então aguarda o resultado.
Divergências não alteram nem cancelam o dono.

Apenas o dono adquire uma vaga de execução. A espera pela identidade ou resultado
usa notificações assíncronas, deixando o pool de workers disponível para hash,
execução e cancelamento. Finalizar ou liberar acorda ambos os tipos de espera,
inclusive quando a preparação falha antes de existir um digest.

Recusa anterior à entrega ao executor ou armazenamento libera id e vaga: por
exemplo parâmetros inválidos, storage de entrada indisponível ou capacidade
esgotada. Retries associados antes de selar a identidade podem receber a recusa
de preparação independentemente da entrada. Após liberar o id, uma requisição
posterior pode se tornar dona e precisa de nova vaga. Após a entrega, sucesso ou
falha são retidos porque pode ter ocorrido trabalho. Retry idêntico recebe esse
resultado; retry alterado é
recusado. Cancelamento mantém a semântica cooperativa e o id terminal existentes;
enquanto a entrada for retida, retry não transforma operação cancelada em novo
trabalho. Expulsão, expiração ou reinício encerra essa garantia.

A transição terminal sob o lock determina a resposta do dono e dos retries:
cancelamento que vence retorna `409 operation_cancelled` e não retém resultado;
sucesso consolidado sobrevive a cancelamento posterior. Isso não desfaz
publicações em storage/cache já iniciadas antes do cancelamento.

Interrupção da coroutine HTTP é distinta de cancelamento lógico explícito.
Chamadas bloqueantes do request terminam antes de o dono fechar seus streams ou
liberar a vaga, inclusive sob chamadas repetidas de `asyncio.Task.cancel()`.
A exceção de controle original continua chegando ao runtime do dono; retries
recebem um erro tipado existente, sem herdar essa exceção. Preparação interrompida
libera o id com `503 provider_unavailable`; após entrega ao executor/storage, o
resultado incerto é retido como `502 provider_execution_failed`. Cancelamento
lógico explícito prevalece. Encerramento de todo o processo continua encerrando
a garantia local ao processo.

<a id="artifact-publication-and-cancellation"></a>

## Publicação de artefatos e cancelamento

A fronteira de conclusão da operação é sua transição terminal sob o lock do
registro, não a primeira gravação de artefato. Se o cancelamento vencer, dono e
retries equivalentes recebem `409 operation_cancelled`; o registro não retém
resultado de sucesso e, enquanto a entrada for retida, não executa o provider novamente. Se o sucesso for
consolidado primeiro, um cancelamento posterior preserva esse resultado final.

Gravações de artefatos, cache e transição terminal são operações separadas, não
uma transação. A capacidade publica o JSON primeiro, depois os artefatos binários
e então o valor no cache de execução. O cancelamento é verificado antes da
publicação, entre gravações de artefatos e após chamadas de publicação/cache.
Essas verificações são cooperativas: o pedido pode chegar entre uma verificação
e a próxima gravação; uma escrita em execução não é desfeita ao marcar a flag.

Cada chamada ao store/cache é uma fronteira de cancelamento. Uma chamada de
failover em andamento pode tentar o primário e depois o fallback permitido, e o
S3 pode fazer retries condicionais dentro dela, mesmo após chegar um pedido de
cancelamento. Verificações entre chamadas não interrompem essas tentativas
internas. Falhas esperadas normalizadas como `provider_unavailable` ou
`provider_timeout` verificam novamente a flag antes de propagar; sem cancelamento,
o erro original permanece. Erros inesperados de programação e exceções de
controle mantêm o comportamento existente no executor direto; a REST continua
arbitrando o resultado terminal sob o lock do registro.

| Janela de cancelamento | Garantia de publicação |
|---|---|
| Observado antes do início da publicação | Nenhuma gravação de artefato de saída/cache é iniciada. |
| Durante armazenamento do JSON | Essa gravação pode terminar; as escritas seguintes de binários/cache são suprimidas ao observar o cancelamento. |
| Durante/entre saídas binárias | Objetos concluídos/em gravação permanecem; as escritas seguintes param na próxima verificação. Nenhuma resposta de sucesso parcial é devolvida. |
| Durante escrita no cache | Seu valor pode permanecer; a operação cancelada continua sem devolver resultado. |
| Após consolidar sucesso terminal | Dono e retries já associados recebem o resultado concluído; retries equivalentes posteriores podem recuperá-lo enquanto a entrada for retida. |

Nenhum handler de cancelamento apaga objetos de saída, metadados ou entradas de
cache para simular rollback. Conteúdo e chaves podem ser compartilhados por
outras operações, inclusive artefatos que existiam antes desta requisição.
Falha de armazenamento também pode deixar conteúdo publicado; metadados do
filesystem podem falhar depois da substituição atômica do payload. Leituras
existentes e reutilização normal do cache continuam válidas. Nenhuma lista
parcial de artefatos é retida como resultado cancelado.

São garantias de publicação, não prazo de interrupção ou cancelamento durável
entre réplicas. Interrupções HTTP continuam aguardando chamadas bloqueantes antes
de fechar streams ou liberar vagas. O cache não comprova que uma operação nomeada
consolidou sucesso, e o registro não é uma transação de armazenamento.

## Limites e responsabilidades do consumidor

Toda tentativa de upload com id é verificada por hash, inclusive retries, para
confirmar os bytes realmente fornecidos. A **passagem de hash** lê blocos positivos
de até 1 MiB, para após o limite REST existente mais um byte e reposiciona o stream.
Acrescenta uma passagem sequencial sem nova cópia integral em memória nem download
de artefato. Se `UploadFile.size` for desconhecido, a verificação inicial de tamanho
também lê o stream separadamente e pode ultrapassar o limite em até um bloco de
1 MiB. O hashing não consulta cancelamento lógico entre blocos: ele é observado
após essa etapa delimitada. Limites HTTP/spooling existentes continuam aplicáveis.
A vinculação é separada das chaves de cache/proveniência e não muda seus formatos.

### Política de recursos por processo

Cada processo da API lê estas configurações inteiras positivas na inicialização.
Valores inválidos ou não positivos impedem a inicialização. São orçamentos locais
conservadores, baseados nas [medições reproduzíveis](operation-budget-measurements.md),
não estimativas de vazão em produção.

| Variável de ambiente | Padrão | Orçamento |
|---|---|---|
| `TOOLBOX_OPERATION_MAX_TERMINAL_ENTRIES` | `64` | Entradas terminais retidas. |
| `TOOLBOX_OPERATION_MAX_TERMINAL_BYTES` | `33554432` (32 MiB) | Soma dos bytes serializados de resultados/erros retidos. |
| `TOOLBOX_OPERATION_TTL_SECONDS` | `900` (15 minutos) | Idade máxima desde a conclusão; retries não renovam o prazo. |
| `TOOLBOX_OPERATION_MAX_JOINERS` | `16` | Retries concorrentes por operação e waiters assíncronos por operação. |
| `TOOLBOX_OPERATION_MAX_TOTAL_JOINERS` | `128` | Retries concorrentes por processo e waiters assíncronos por processo. |
| `TOOLBOX_OPERATION_MAX_PREPARATIONS` | `8` | Passagens concorrentes de preparação da identidade por processo. |

Entradas terminais são expulsas pela conclusão mais antiga quando qualquer
orçamento de retenção é excedido. A expiração é preguiçosa: acessos/conclusões no
registro removem entradas expiradas; não há timer em processo ocioso. Donos em
execução nunca são expulsos. Se um sucesso não puder ser serializado/restaurado ou exceder
todo o orçamento de bytes, dono e retries que já possuem a operação recebem o
resultado, mas seu id é esquecido imediatamente. Expulsão/expiração não invalida
o resultado de retry já associado. Cancelamento posterior de id esquecido retorna
404, e execução posterior com esse id pode se tornar novo dono. **Não há janela
mínima de replay garantida**, inclusive para cancelamentos sob pressão de retenção.

Sucessos retidos são snapshots JSON, restaurados em objetos independentes para
cada retry. Snapshots de modelos usam aliases e verificam a ida e volta;
modelos com campos obrigatórios excluídos ou aliases incompatíveis de validação/
serialização são entregues temporariamente, sem retenção. Falha inesperada em
restauração posterior retorna o existente `502 provider_execution_failed`, sem
repetir a execução. Falhas retêm snapshots sanitizados de até 4 KiB, nunca instâncias de
exceções, tracebacks, causas ou atributos arbitrários. Payloads comuns dos
`ToolboxError` centrais preservam código/status/mensagem/detalhes; detalhes grandes
ou não JSON são omitidos, preservando mensagem que caiba no orçamento. Se a
mensagem ou a própria captura não puder ser retida, usa-se erro tipado genérico
pequeno. Exceções inesperadas reproduzem falha 500 genérica. O dono ainda recebe
sua falha original.

A captura opcional ocorre antes da publicação terminal e fora do lock do
registro. Falhas de captura, inclusive de alocação, usam sucesso temporário ou erro
tipado de fallback. Exceção de controle publica resultado interrompido limitado e
continua chegando ao runtime do dono. A publicação final sob lock verifica
novamente o cancelamento, atualiza a contabilidade e acorda os dois tipos de
waiter. A captura de sucesso usa o wrapper de worker que aguarda conclusão, com
o dono mantendo a vaga de execução até publicar. Assim, sua concorrência é
limitada por `TOOLBOX_MAX_CONCURRENT_EXECUTIONS`; desconexão não libera a vaga
enquanto a captura executa. Captura de erros e restauração de replay continuam
síncronas no event loop REST. Contenção do GIL e serialização HTTP final também
permanecem; esses limites não garantem latência.

Um retry ocupa vaga de junção **antes** da preparação da identidade e a libera
após replay, recusa ou desconexão. A preparação ocupa vaga própria sem espera,
liberada antes de aguardar o dono. Isso permite retries equivalentes com os slots
do provedor saturados e evita starvation com um worker. Workers de hash/tamanho
interrompidos por cancelamento HTTP terminam antes de liberar vaga e stream.
Esses controles não interrompem hash ou provedor em andamento. Esgotar orçamento
de junção/waiter/preparação retorna `503 provider_unavailable`; recusar retry
preserva o dono, e recusar dono antes da execução libera o id para recuperação.
O cancelamento mantém precedência na fronteira terminal.

O orçamento de bytes limita **payloads serializados retidos**, não RSS total,
alocações transitórias de serialização/restauração, respostas ativas, buffers de
socket ou parsing/spooling multipart anterior à admissão da rota. Retries já
associados podem manter resultados expulsos temporariamente. Conexões HTTP e
corpos em spool ainda precisam de limites no servidor/proxy; retenção de artefatos
é separada. Ajuste esses orçamentos com `TOOLBOX_MAX_CONCURRENT_EXECUTIONS`, tamanhos
reais de resposta, workers e memória do processo. Cada worker/réplica tem
orçamentos independentes; aumentá-los multiplica seu envelope de recursos.

A correspondência só existe enquanto a réplica dona retém o registro. Expulsão,
reinício e réplicas independentes continuam fora dessa garantia; não há
idempotência distribuída durável. Chamadores devem repetir a requisição original
imutável, usar novo id para trabalho alterado e validar contrato, proveniência e
aplicabilidade da resposta antes de aplicar resultados. Consumidores de
[normalização de texto](text-normalization.pt-br.md) ainda verificam fingerprints
por alvo e a revisão atual do documento.
