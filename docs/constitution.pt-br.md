# Constituição do Projeto

[English (authoritative)](constitution.md)

- **Versões das emendas:** A01–A03@1; DN-04@1.
- **Ratificação:** A01–A03@1 em 2026-12-06 e DN-04@1 em 2026-12-26, explicitamente ratificadas pelo mantenedor.
- **Escopo da DN-04@1:** todos os perfis, na versão 0.3.0.
- **Escopo das A01–A03@1:** o perfil piloto explicitamente adotado, versionado e opt-in descrito na
  [ADR-0041 do Core (fonte ratificada)](https://github.com/A11yDevs/acessilia/blob/45e6992a79db3063c864f1c1e18e1fa9522cea67/docs/adr/0041-pilot-logical-commitment.pt-br.md)
  ([PR de integração #1096](https://github.com/A11yDevs/acessilia/pull/1096)).
  Statelessness quanto a workflow, planejamento, sessões de agente e decisões
  semânticas, soberania lógica e agêntica do Core e substituibilidade dos
  executores permanecem invariantes arquiteturais. A exceção concreta de
  persistência e topologia limita-se a esse piloto; não reescreve outros perfis.

As cláusulas originais permanecem abaixo. Os adendos datados A01–A03 esclarecem
sua aplicação no piloto e preservam seu histórico. A persistência operacional
exige contrato versionado explicitamente adotado, declarando escopo, autoridade,
retenção limitada, garantias de recuperação e domínio de falha. Os mecanismos de
persistência permanecem escolhas arquiteturais independentes de tecnologia;
SQLite é selecionado apenas para este piloto, não como requisito permanente.
A persistência da aplicação Core e a persistência operacional Toolbox têm bancos,
volumes e autoridades independentes. **Single-host é a fronteira de persistência
de cada componente separadamente**; não exige co-localização Core/Toolbox nem
compartilhamento de bancos, volumes ou autoridades. Não garante sobrevivência à
perda de host ou disco.

Réplicas stateless compatíveis e escalabilidade horizontal permanecem objetivos
arquiteturais. A [ADR-0006 v2 do Core (fonte ratificada)](https://github.com/A11yDevs/acessilia/blob/63d8d3e592f3c6a93e7a4e4aab3ae90db2327443/docs/adr/0006-availability-and-failover.pt-br.md)
é a decisão canônica de disponibilidade/failover; A04–A05 pertencem a ela,
separadamente de A01–A03 aqui, com a conciliação do piloto na ADR-0041. Estas
emendas não autorizam implementação, implantação ou ativação de gates e não
declaram garantia de disponibilidade implementada ou qualificada.

Navegação canônica (mutável): [branch de integração da ADR-0041](https://github.com/A11yDevs/acessilia/blob/marceloakira/adr-pilot-logical-commitment/docs/adr/0041-pilot-logical-commitment.pt-br.md)
e [ADR-0006](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0006-availability-and-failover.pt-br.md).
Os snapshots imutáveis de proveniência acima identificam as fontes ratificadas,
incluindo A04–A05 da ADR-0006 v2; não exigem acompanhar os HEADs mais recentes nem
repin recíproco.

## Identidade

**Nome:** Acessilia Toolbox  
**Propósito:** Exposição stateless e combinável de capacidades operacionais
versionadas para sistemas agênticos.  
**Interfaces principais:** REST e MCP.  
**Interoperabilidade de planejamento:** Semântica de capacidades em PDDL.

### A01 — Adendo à Identidade (A01–A03@1; ratificado em 2026-12-06)

> Exposição stateless significa que workflow, planejamento, estado de sessão de
> agente e decisões semânticas permanecem exclusivamente no Agentic Core.
> Executores são substituíveis. Um deployment pode reter registros operacionais
> autoritativos limitados independentemente de uma instância executora específica;
> esses registros não transferem do Core autoridade de consumo ou compromisso lógico.

Aplicabilidade: invariante arquitetural; persistência e topologia concretas
limitam-se ao perfil piloto explicitamente adotado e às fronteiras dos componentes
especificadas acima (ADR-0041, A01).

### DN-04 — Adendo sobre o transporte principal (DN-04@1; ratificado em 2026-12-26)

> REST é o transporte principal suportado na 0.3.0. Ele preserva autenticação,
> vínculo versionado de capacidades, referências de artefatos, identidade da
> operação, cancelamento e erros tipados. MCP continua disponível como interface
> derivada das mesmas capacidades. MCP sobre HTTP e a paridade completa entre os
> dois são uma evolução que não bloqueia a versão.

Aplicabilidade: esclarece "Interfaces principais" acima. Não remove interface nem
muda contrato. Fontes: determinação DN-04 da
[issue 1068 do Core](https://github.com/A11yDevs/acessilia/issues/1068) e a disposição da
[ADR-0027](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0027-mcp-core-toolbox-contract.pt-br.md)
do Core, que permanece Proposta até 2027-03-31.

## Objetivo

As interfaces operacionais são previsíveis e versionadas; suas saídas não precisam
ser determinísticas. Cada capacidade publica o determinismo de sua saída
separadamente da idempotência e da permissão para armazenar resultados bem-sucedidos
em cache.

Fornecer uma fronteira pequena e substituível entre inteligência agêntica e
infraestrutura determinística. Serviços pesados ou especializados devem poder ser
implantados, carregados, descarregados, substituídos e escalados independentemente,
sem criar dependências diretas no Toolbox Core ou no Agentic Core.

## Princípios

### 1. Soberania do agente

O Agentic Core é dono de objetivos, raciocínio, estratégia, composição de workflow,
planejamento, reflexão e decisões semânticas.

**Regra:** *A Toolbox executa ações; o Agentic Core escolhe ações.*

### 2. Toolbox Core stateless

A Toolbox não deve persistir estado de workflow, sessão, semântica, planejamento
ou decisão. Reiniciar uma instância Toolbox não deve destruir estado autoritativo
da aplicação.

Estado efêmero permitido inclui pools de conexão, caches de saúde de curta duração,
buffers de métricas e estado de circuit breaker.

#### A02 — Adendo ao princípio 2 (A01–A03@1; ratificado em 2026-12-06)

> “Estado de decisão” aqui significa estado de decisão semântica agêntica/lógica,
> não admissão operacional, ownership de execução, arbitragem de cancelamento ou
> resultado terminal. Estado da instância executora permanece efêmero. Persistência
> operacional autoritativa pertence à fronteira de persistência qualificada do
> deployment e deve sobreviver à substituição do executor dentro do domínio de falha
> declarado. Registros retidos não tornam Toolbox dona de workflow, planejamento
> ou efeitos lógicos.

Aplicabilidade: statelessness e substituibilidade permanecem invariantes; o piloto
qualifica substituição de processo na fronteira single-host própria da persistência
de cada componente, não sobrevivência à perda de host/disco (ADR-0041, A02).

### 3. Capacidade antes do provedor

Contratos públicos devem usar identificadores estáveis de capacidade, como:

- `document.ocr`
- `document.structure.extract`
- `document.convert`
- `math.recognize`
- `accessibility.mark`
- `artifact.store`

Nomes de provedores como Docling, MinerU, Pandoc ou MinIO são escolhas de
implementação.

### 4. Isolamento de provedores

O core não deve importar bibliotecas pesadas de provedores. Provedores normalmente
devem ser serviços remotos, adaptadores de subprocesso, plugins com fronteiras
estritas ou containers implantáveis independentemente.

### 5. Sem roteamento semântico oculto

A Toolbox pode realizar roteamento técnico entre réplicas equivalentes, retries,
failover baseado em saúde ou consulta a cache. Escolhas semânticas que afetem
qualidade, significado, workflow ou estratégia de acessibilidade permanecem sob
controle do agente.

### 6. Propriedade externa do estado

- Estado de agente/workflow → Agentic Core ou sua camada de persistência.
- Estado de artefatos → armazenamento de objetos como MinIO/S3/filesystem.
- Cache/locks operacionais → serviços externos como Valkey/Redis quando necessários.
- Toolbox → fachada stateless e fronteira de execução.

#### A03 — Adendo ao princípio 6 (A01–A03@1; ratificado em 2026-12-06)

> Estado de agente/workflow e decisões/efeitos/progresso lógicos pertencem ao Core
> ou à sua camada de persistência. Registros autoritativos de admissão operacional,
> vínculo de comando, execução, cancelamento e resultado/payload-referência-digest
> pertencem à persistência operacional do deployment Toolbox, com retenção limitada.
> Artefatos permanecem no store de seu dono; cache/locks não são resultados
> autoritativos. O piloto escolhe SQLite para Core e Toolbox em bancos e
> autoridades independentes. Nenhum executor pode adquirir autoridade semântica
> Core por meio desse store.

Aplicabilidade: separação de ownership é invariante; SQLite single-host é a
tecnologia/topologia limitada do piloto, não requisito arquitetural permanente.
Cada componente mantém sua própria fronteira de persistência; não se exige
co-localização nem compartilhamento de bancos, volumes ou autoridades (ADR-0041, A03).

### 7. Múltiplas interfaces, um contrato de capacidade

REST, MCP, documentação, schemas de validação e PDDL devem derivar dos mesmos
metadados normalizados de capacidade sempre que viável.

### 8. PDDL descreve; não controla

A Toolbox pode publicar fragmentos PDDL descrevendo precondições e efeitos de
capacidades. Não deve definir objetivos de agente nem construir `problem.pddl`.

### 9. Reprodutibilidade e proveniência

Resultados de execução devem carregar proveniência suficiente para identificar
fingerprints de entrada, versão da capacidade, provedor, versão do provedor,
parâmetros e artefatos gerados.

### 10. Acessibilidade desde a concepção

Documentação, APIs, mensagens de erro, artefatos e interfaces geradas devem seguir
boas práticas de acessibilidade. Diagramas complexos devem ter explicações textuais.

### 11. Tratamento seguro de artefatos não confiáveis

Uploads são entrada não confiável. Identificação de arquivos, limites, sandboxing,
verificação quando apropriada e execução de provedores com privilégio mínimo devem
ser suportados.

### 12. Evolução por contratos versionados

Schemas de capacidades e contratos de artefatos devem ser versionados. Mudanças
incompatíveis exigem transições explícitas de versão major.

## Princípios e decisões do ecossistema

A Toolbox é um de quatro componentes, junto com o core Acessilia, o SDK
(`acessilia-sdk`) e docstruct (`acessilia-docstruct`). Seus princípios compartilhados,
P1–P9, estão na [Constituição do core, seção 7](https://github.com/A11yDevs/acessilia/blob/develop/docs/constitution.md#7-ecosystem-architecture-principles),
e as decisões que atravessam fronteiras de componentes são registradas como ADRs em
[docs/adr do core](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/README.md),
sua fonte única de verdade. ADRs sobre os detalhes internos da Toolbox podem ficar
neste repositório e referenciá-las em vez de repeti-las.

Como os princípios do ecossistema se relacionam com os princípios acima:

| Princípio do ecossistema | Na Toolbox | Decisão |
|---|---|---|
| P1, P2 — um dono por funcionalidade, separação de responsabilidades | A Toolbox executa capacidades operacionais; o core planeja e decide (princípios 1 e 5). Algoritmos estruturais puros vêm de docstruct, não são copiados. | [ADR-0002](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0002-component-responsibilities.md) |
| P3 — dependências direcionais | A Toolbox depende apenas de docstruct; não importa `acessilia_sdk` nem o core. | [ADR-0002](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0002-component-responsibilities.md) |
| P4 — core leve, execução remota | Operações que precisam de dependências pesadas ou infraestrutura especializada executam aqui, atrás de capacidades; o core não mantém fallback local (princípio 4). | [ADR-0003](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0003-remote-only-operational-capabilities.md) |
| P5 — processamento orientado a referências | Artefatos ficam no armazenamento de objetos e trafegam como referências (princípio 6). A Toolbox é dona do contrato `ArtifactRef`. | [ADR-0015](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0015-artifact-reference-v1.md) (`artifact/reference@1`), que substitui a [ADR-0005](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0005-artifact-references.md) |
| P6 — confiabilidade sem duplicação operacional | A disponibilidade vem de réplicas stateless compartilhando armazenamento (princípios 2 e 5), e imagens de sidecars são construídas e publicadas pelo workflow `Sidecars`, nunca manualmente em um servidor. | [ADR-0006](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0006-availability-and-failover.md) |
| P7 — uma fonte de verdade por contrato | A Toolbox é dona dos contratos operacionais (capacidades, `ArtifactRef`, jobs) e os publica versionados (princípios 7 e 12). O modelo semântico do documento vem de docstruct; `artifact/structured-document@1` deriva dele. | [ADR-0004](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0004-single-source-of-truth-for-contracts.md), [ADR-0007](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0007-manifest-model-and-mathml-conversion.md) |
| P8 — evolução incremental | Mudanças pequenas e verificáveis; mudanças arquiteturais e comportamentais não são misturadas. | — |
| P9 — rastreabilidade e compatibilidade de contratos | Resultados carregam proveniência (princípio 9); contratos mudam apenas por novas versões (princípio 12). | — |

Decisões específicas de capacidades registradas lá incluem a
[ADR-0008](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0008-math-capabilities-on-mathjax-and-mathcat.md)
(`math.convert` e `math.verbalize` sobre MathJax e MathCAT).

## Convenções de idioma e contribuição

### Inglês como idioma principal, com português brasileiro como idioma secundário oficial

Inglês é o idioma obrigatório e autoritativo do projeto. Todo código-fonte —
identificadores, comentários, docstrings e mensagens de log — assim como
documentação Markdown, issues, pull requests e mensagens de commit devem ser
escritos em inglês.

Português brasileiro (pt-BR) é o idioma secundário oficial. Produzir documentação
pt-BR é desejável para toda documentação. Todo espelho `*.pt-br.md` deve ser
atualizado na mesma pull request sempre que sua fonte em inglês mudar, e a versão
em inglês é autoritativa em caso de divergência.

### Internacionalização

Tradução e suporte a outros idiomas são um objetivo secundário importante,
voltado a um público amplo e inclusivo. Conteúdo localizado em outros idiomas é
bem-vindo, mas nunca bloqueia um merge.

Conteúdo voltado ao usuário — mensagens Telegram, saída renderizada e prompts para
modelos de IA — deve ser localizado conforme o locale do usuário, abrangendo inglês
e português brasileiro e expandindo para outros idiomas conforme o esforço de
internacionalização crescer.

Materiais educacionais são um domínio prioritário para internacionalização: devem
ser produzidos no idioma do público sempre que possível, com inglês e português
brasileiro como idiomas principais suportados.

### Regras de contribuição

- Type hints obrigatórios no código Python onde Python for usado.
- Conventional Commits são recomendados.
- Testes e documentação acompanham mudanças de comportamento.
- Documentação publicada como espelho `*.pt-br.md` deve ter uma fonte irmã em
  inglês; o espelho nunca é a única cópia.

## Histórico das emendas

- **Base histórica:** a Constituição anteriormente sem versão em
  [2c5e2885](https://github.com/A11yDevs/acessilia-toolbox/blob/2c5e2885655b245556861dacc4ed4a93933b40d0/docs/constitution.md).
  Suas cláusulas originais estão preservadas acima.
- **A01–A03@1 — 2026-12-06:** o mantenedor ratificou explicitamente os adendos à
  Identidade e aos princípios 2/6 da ADR-0041 do Core, com single-host limitado à
  fronteira independente de persistência de cada componente. Adicionado o espelho
  pt-BR completo. A04–A05 pertencem à ADR-0006 canônica do Core; este registro não
  autoriza implementação ou rollout.
- **DN-04@1 — 2026-12-26:** o mantenedor ratificou explicitamente o adendo sobre o
  transporte principal ([#TBNUM](https://github.com/A11yDevs/acessilia-toolbox/pull/TBNUM)),
  que formaliza a determinação DN-04 da issue 1068 do Core. A cláusula original
  "Interfaces principais" está preservada. Nenhuma interface, contrato ou código
  muda.
