# Evidências do ciclo assíncrono interno da #255

[English — fonte normativa](255-async-evidence.md)

Data: 2026-12-07. Release 0.3.0 / G07, **somente evidência operacional local**.
Base: `db44fae7b1faff23b40a19a9b14a7bbd9d7a80e2` (`develop`, após #257/#258/#259).
O relatório ACP implementation-report registra HEAD, base e execução de CI
observados na entrega. Não há declaração de aceitação integral de G07/G08.

## Fronteira implementada

`api.durable_dispatcher.DurableDispatcher` fornece submissão e execução
assíncronas por uma API Python interna, construída explicitamente, para a
interface `math.recognize@1`. Importar o módulo ou criar a aplicação REST não
inicia workers. Não há rota pública `:submit`, inicialização automática, broker
ou dependência de Core/SDK. OpenAPI, schemas legados e `artifact/latex@1` permanecem
inalterados; `observe` continua como padrão. O provedor determinístico de teste
não seleciona um provedor/modelo de produção nem comprova inferência remota real.

> Alvo substituído: esta evidência cobre a fatia `@1` como entregue. O despachante
> foi depois redirecionado para `math.recognize@2` (#322, passo 1); veja
> [o armazenamento durável de operações](durable-operations-store.md#73-execution-recovery-and-compatibility).

A submissão verifica a entrada imutável com limite de tamanho antes da admissão
durável e sela os bindings efetivos de capacidade/provedor do executor. Repetições
retidas observam o mesmo registro sem reabrir a entrada. Workers adquirem linhas
elegíveis diretamente, deixando outras capacidades/versões e uploads vinculados
à requisição para seus executores compatíveis. Chamadas síncronas identificadas
e o fluxo assíncrono interno compartilham store e execução/arbitragem terminal.
Os testes cobrem replay entre modos nas duas direções com entrada por artefato.

O hospedeiro controla explicitamente `await dispatcher.run(stop)` ou `await
dispatcher.run_once()`. Fornece store, executor e teto de concorrência física;
deve passar `execution_slots` da aplicação REST quando compartilhar o processo.
Cada dispatcher executa um comando por vez. O orçamento físico durável é
compartilhado entre conexões/dispatchers, incluindo tentativas `POSSIBLY_ACTIVE`.
Os padrões são polling de 100 ms, lease de 30 s e renovação de 5 s. Parar drena
trabalho adquirido e renovação, sem cancelar a operação. Essas configurações de
teste não aprovam limites de produção ou política contratual de retenção.

O binding selado recuperado deve corresponder à configuração do executor antes
de entrar no provedor. Divergência é retida como falha de configuração. Falha de
entrega, saída inválida, cancelamento ou mudança de binding não autorizam nova
execução. Recuperação usa as verificações existentes de repetibilidade, tentativas
e término físico. Expirar lease/deadline não libera capacidade física. Commit
terminal com lease expirado é recusado mesmo antes da reconciliação. A renovação
cobre recuperação da entrada, inferência, publicação e commit terminal.

O sucesso assíncrono retém o **mesmo envelope de execução** como artefato JSON,
verifica identidade/leitura e artefatos de saída, depois confirma referência e
proteções das saídas atomicamente com a decisão terminal. Não há fallback inline
transitório. A entrada é limitada a 200 MiB; envelope retido e verificação agregada
das saídas a 64 MiB; o resultado síncrono fica inline até 64 KiB e, acima disso, por referência. Coletores
devem consultar `protected_artifact_ids()` e preservar a posse da entrada durante
verificação/admissão e da saída durante publicação/commit. Exclusão externa
concorrente que ignore essa posse não é suportada. Verificação de referência não
cria transação com um coletor de artefatos administrado independentemente.

Os endpoints REST autenticados existentes de status, resultado e cancelamento
recuperam o desfecho. Replay verifica digest, tamanho e binding sem chamar o
provedor ou resolver padrões atuais. Armazenamento ausente/corrompido não autoriza
reexecução. Escritas iniciadas podem permanecer após cancelamento, enquanto a
arbitragem terminal retém o cancelamento lógico, conforme ADR-0035. Exceções não
comprovam término remoto. Um retorno bem-sucedido do provedor comprova término
físico mesmo se depois falhar um ponto de cancelamento, a validação da saída, a
conferência de versão ou o armazenamento; demais tentativas incertas exigem
evidência independente/reconciliação. Falha comprovada *antes* da entrada
no provedor (preparação da entrada, divergência do binding selado ou ponto de
cancelamento pré-entrada) é distinta: o executor a registra na tentativa e o
dispatcher confirma `provider_not_entered`, liberando a vaga física em vez de parar a aquisição
permanentemente. Isso comprova que nenhuma chamada de execução foi iniciada, não
que nenhuma requisição chegou ao provedor: hooks do adaptador anteriores à entrada
(validação da requisição, sondagem de versão reportada) podem contatar um endpoint
ativo. Cancelamento, timeout ou erro levantado dentro da chamada ao
provedor nunca é marcado e mantém a reserva.

## Sete cenários obrigatórios da #735

**Executado** significa comportamento local observado da Toolbox. **Preparado**
significa estímulo operacional reutilizável. **Bloqueado** identifica decisão,
componente ou qualificação externa ausente; não equivale a integração aprovada.

| Cenário #735 | Evidência Toolbox executada | Evidência integrada preparada / bloqueada |
| --- | --- | --- |
| Publicar, perder resposta e recuperar/reentregar | Processos separados submetem, executam e descartam a resposta; aplicação nova recupera conteúdo retido idêntico pelo REST. Testemunha em arquivo registra exatamente uma entrada no provedor. | Preparada correlação operação/resultado. Bloqueados entrega Core/SDK e provedor remoto real selecionado. |
| Reinícios independentes e perda de worker | Três processos filhos novos; aquisição seguida de `os._exit(137)`; store reaberto preserva autoridade, comando e reserva possivelmente ativa. Substituto só prossegue após evidência explícita de saída sem chamada upstream; geração 2 conclui. Outro teste mantém o provedor antigo ativo e recusa capacidade ao substituto. | Preparado procedimento operacional. Bloqueados reinício Core, SQLite nativo suportado e qualificação de persistência/host. A morte injetada ocorre antes da entrada no provedor; trabalho remoto sobrevivente exige evidência independente de término. |
| Antes/durante/depois da aplicação lógica | Arbitragem/recuperação operacional permanecem separadas dos efeitos lógicos. | Preparados correlação estável e resultado para injeção de falhas. Bloqueados persistência lógica e testes de decisão/efeito/progresso atômicos do Core #640; nenhum substituto local de commit lógico. |
| Observações duplicadas, tardias e obsoletas | Submissões duplicadas concorrentes, replay entre modos nas duas direções, consulta por escopo e commits de geração obsoleta/lease expirado não reexecutam nem sobrescrevem resultado retido. Resultado expirado retorna 410; conclusão tardia após excluir marcador retorna 404. | Preparados desfechos operacionais duplicados/obsoletos. Bloqueadas aceitação de revisão de alvo/contexto e deduplicação do efeito no Core. Nova submissão de ID opaco esquecido não pode ser reconhecida. |
| Cancelamento versus publicação | Barreiras após a escrita cobrem cancelamento-primeiro e sucesso-primeiro. Cancelamento retém sucesso lógico enquanto o artefato físico permanece; reconhecimento não libera slot ativo. Cancelamento em fila sobrevive à recriação. | Preparado desfecho existente. Bloqueados interrupção do consumidor Core/SDK e publicação remota real integrada. |
| Saturação de admissão/concorrência | Teto de pendências 2 e físico 1; admissão excedente recusada, consulta funciona com inferência bloqueada e a fila drena depois. Indisponibilidade da persistência suspende dispatch; recuperação não duplica entrada no provedor. | Preparado estímulo local limitado. Bloqueados limites de implantação acordados, indisponibilidade/saturação reais e medições integradas. |
| Observação/falha muda a próxima ação válida | `fixture_no_recognition` interno tipado é retido/reentregue separadamente de LaTeX inválido, cancelamento e indisponibilidade, sem retry implícito. | Preparado somente estímulo interno sem reconhecimento. Bloqueados mapeamento público final, capacidade/provedor/versão e replanejamento válido limitado ou ausência explícita de alternativa do Core #640. Nenhum replanejamento é alegado. |

As asserções estão em `tests/unit/test_durable_async_lifecycle.py`. A fixture usa
a interface matemática publicada e o validador estrito. A exceção sem
reconhecimento é **tipo/código interno exclusivo do teste**, não um contrato wire
novo. LaTeX vazio nunca é apresentado como sucesso conforme.

## Retenção e decisões pendentes

Preserva-se a [ratificação single-host, decisão 4](https://github.com/A11yDevs/acessilia/blob/c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298/docs/adr/candidate/HUMAN-RATIFICATION.md):
deduplicação limitada à janela, IDs opacos e proibição de replay automático após
expirar. UUIDv7/watermarks e rejeição server-side após excluir marcadores continuam
adiados. Expirar resultado não altera o desfecho terminal histórico. Enquanto há
marcador, replay não ressuscita payload. Após exclusão, consulta/conclusão tardia
retorna 404 e o dispatcher não encontra linha elegível; **nova submissão daquele
ID opaco esquecido não pode ser diferenciada de trabalho novo**. Consumidores
devem proibir tal submissão sob o mesmo ID ou um novo. Os testes não alegam
rejeição perpétua pelo servidor nem aceitação lógica pelo Core.

Os padrões existentes seguem configuráveis (resultado 86.400 s, marcador
604.800 s, margem do artefato 300 s). Testes usam 60/300/15 s e fronteiras explícitas
do relógio; isso não define janela de recuperação entre componentes. Core #639,
#640 e mantenedor devem aprovar separadamente dependências e horizontes de restore.

A [superfície REST candidata de submissão](https://github.com/A11yDevs/acessilia/blob/c5f75142383c1b9c0ce7a62aa76cb4a7fa34d298/docs/adr/candidate/package/rest-operational-contract.md)
permanece **pendente**, sob os donos de contratos Toolbox/mantenedor, com revisão
de interoperabilidade Core #632/#639. O pin na Draft Core #1083 é proveniência
candidata, não adoção pública. Uma rota posteriormente autorizada pode delegar
ao fluxo interno já separado. Provedor/no-recognition reais, persistência e
replanejamento Core integrados, rollout/rollback e aceitação de release seguem
bloqueados/pendentes em #255/#735. Não inclui merge, implantação, fechamento de
issue, durabilidade por padrão nem ativação de `enforce`.

## Validação local

Reutilizados Python 3.12.13 e dependências Toolbox existentes via `PYTHONPATH`;
nenhum pacote instalado. Um worker pytest; sem Docker/Compose, suíte completa ou
qualificação pesada. O [documento EN](255-async-evidence.md#local-validation)
registra o comando portátil equivalente completo, omitindo caminhos locais.

Observados **242 aprovados, 24,00 s**, sem skips, antes do último caso adicional
com provedor antigo ativo. Essa extensão exclusiva de teste não altera código de
produção. A reexecução final do ciclo de vida observou **20 aprovados, 7,15 s**,
sem skips. Verificações estáticas, SHA da entrega e estado de CI constam no ACP.
Ruff e mypy cobrem seis módulos de produção;
`git diff --check` verifica espaços. Contratos publicados e arquitetura estão no
conjunto acima. Avisos de depreciação existentes não equivalem a skips.

Rodada de correção (revisão RV-01/RV-02, em HEAD posterior aos números acima):
falha comprovada antes da entrada no provedor agora libera a reserva física, com
testes de regressão de que um comando enfileirado ainda executa depois e de que
falha dentro da chamada ao provedor mantém a reserva. O ciclo de vida observou
**22 aprovados**, e uma seleção focada mais ampla (os mesmos módulos mais
executor, operações, autoridade de cancelamento e guarda) **297 aprovados** com
duas falhas que também falham no HEAD anterior sem alteração neste ambiente
(`test_committed_openapi_document_matches_the_app` e
`test_provenance_and_cache_bind_input_versions_and_repeat_the_same_observations`).
A versão de SQLite abaixo é por ambiente de interpretador (RV-02).

**Qualificação nativa bloqueada:** o SQLite carregado pelo ambiente CPython
3.12.13 usado nesta execução local é **3.50.4** (outro interpretador instalado no
mesmo host traz versão mais nova, então é uma observação do ambiente, não um fato
do host inteiro). Fixtures unitárias existentes e a preparação explícita dos
processos independentes simulam somente a observação de versão suportada nesse
ambiente. Transações reais em arquivos e saídas de processo são exercitadas;
isso **não** comprova SQLite nativo >=3.51.3, durabilidade do armazenamento-alvo,
provedor real, instalação limpa isolada ou integração entre serviços. A guarda
de produção segue inalterada e recusa a biblioteca nativa. Evidências de
containers #258/#259 são históricas, não reexecuções nesta entrega. Reinício do
host, falta de energia, perda de armazenamento e HA multi-host permanecem
**NÃO DEMONSTRADOS**.

Sensibilidade: contagem de entradas no provedor e sentinela que recusa registry
volátil detectam reexecução/fallback ocultos. Barreiras distinguem objetos físicos
do resultado terminal. A asserção na fronteira exata do lease falharia sem a
nova guarda de expiração (contrafactual estático; nenhum experimento de mutação
executado). Unicidade do efeito Core depende de evidência Core e não é inferida
das contagens operacionais.
