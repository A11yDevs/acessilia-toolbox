# Guarda de repetição limitada (`document.text.guard_repetition@1`)

Inglês: [versão em inglês](text-repetition-guard.md).

O provider `docstruct-repetition` executa **uma passada** do `guard_page`
(`docstruct.fusion.repetition`) da Docstruct fixada, no processo atual da
Toolbox. O guarda corta um laço degenerado de geração até restar uma cópia: um
n-grama de até 12 tokens normalizados repetido 5 ou mais vezes seguidas. Os
tokens normalizados são comparados sem tags, pontuação ou caixa. O
espaçamento entre os tokens mantidos é preservado. Um bloco (separado por
linhas em branco) cujo texto sem espaços iniciais começa com `<table`, `$$` ou
`<` fica intocado.

A versão 1 fixa os parâmetros do método `rep-guard` do Core do Acessilia:
`reps=5`, `max_n=12`, sem fontes de referência e sem detecção de página em
branco. Não há parâmetros de execução.

Este é o lado do provider da
[Acessilia #981](https://github.com/A11yDevs/acessilia/issues/981), a próxima
fatia da [#804](https://github.com/A11yDevs/acessilia/issues/804) depois do
[`document.text.normalize@1`](text-normalization.pt-br.md). O Core mantém a
descoberta de alvos, o estado das obrigações, a atualização de metadados e o
aceite.

## Por que um provider separado

O `docstruct-repetition` não é uma segunda capacidade do `docstruct-text`.
Cada provider tem sua própria versão, e um consumidor fixa a versão do
provider exatamente: acrescentar uma capacidade ao `docstruct-text` exigiria
uma nova versão de um provider que o Core já fixa em `1.0.0`. Os dois
providers compartilham um adaptador em processo (`providers/docstruct_text.py`)
e os DTOs operacionais de lote de texto, então o formato da requisição, os
limites, a validação e os códigos de erro são os mesmos.

A fixação exata é verificada pelo consumidor (o SDK do Acessilia valida a
versão do provider na proveniência). A Toolbox ainda não aplica a restrição
`1.0.0+` do manifesto ao resolver um provider, e o adaptador informa sua
própria versão constante
([#190](https://github.com/A11yDevs/acessilia-toolbox/issues/190)).

## Requisição e resposta

Envie um arquivo JSON UTF-8 para
`POST /v1/capabilities/document.text.guard_repetition:execute`, com multipart
`provider=docstruct-repetition`, `version=1` e a autenticação Bearer atual.
Schema de entrada:
[`artifact/repetition-guard-request@1`](../schemas/repetition-guard-request@1.json).
A requisição é o mesmo lote `{"targets": [{"id", "text"}]}` do
`document.text.normalize@1`.

O `CapabilityResult.document` contém `results`, `processed_count`,
`changed_count` e `tokens_cut`. Cada resultado traz o `id` correspondente, o
`text` guardado, `input_fingerprint`, `processed` e `tokens_cut`. Schema de
saída:
[`artifact/repetition-guard-result@1`](../schemas/repetition-guard-result@1.json).

- Há exatamente um resultado por alvo, na ordem da requisição. Ids duplicados
  são rejeitados antes de qualquer transformação.
- `null` e `""` são preservados, não processados e sem token cortado. Um alvo
  com `tokens_cut=0` devolve o texto sem mudança.
- `changed_count` conta os alvos que perderam tokens, e `tokens_cut` os soma.
  Um validador do modelo mantém os dois coerentes com as observações, e um
  alvo não processado não pode perder tokens.
- O `input_fingerprint` é calculado como na
  [normalização](text-normalization.pt-br.md).
- Para manter o comportamento do antigo handler do Core, aplique o texto do
  alvo e `metadata.repetition_guard = {"tokens_cut": n}` só quando
  `tokens_cut > 0`. O método só tem sucesso quando algum alvo perdeu um token.

## Não idempotente

Sem fontes de referência, uma segunda passada pode colapsar um laço que a
primeira criou. Por exemplo, `a a a a a a b` repetido cinco vezes vira
`a b a b a b a b a b`, que uma segunda passada corta para `a b`. Por isso a
capacidade declara `idempotent: false`.

- Quem chama aplica um resultado uma vez.
- Depois de uma resposta perdida, quem chama repete a requisição original,
  nunca o texto devolvido.
- Um checkpoint nunca guarda de novo um resultado já aceito.

Repetir a mesma entrada continua determinístico e cacheável.

## Limites e ciclo de vida

Os limites, o orçamento de 5 segundos do adaptador, a identidade das
operações, o cancelamento, a proveniência, o cache e os códigos de erro são os
do [`document.text.normalize@1`](text-normalization.pt-br.md). A taxonomia e os
códigos de erro são compartilhados; as mensagens legíveis nomeiam o guarda de
repetição (por exemplo, `invalid repetition-guard request`), então clientes
devem comparar códigos, não mensagens. A proveniência
registra `docstruct` e `guard_page` na versão fixada da Docstruct, que também
entram na chave de cache. Os schemas são gerados por
`scripts/export_text_normalization_schemas.py`, que publica os dois contratos
de lote de texto.

## Ordem de migração

Faça o merge e publique este provider antes de o Core trocar o `rep-guard`. A
integração do Core fixa esta capacidade e a versão do provider, rejeita
respostas obsoletas ou malformadas, aplica cada resultado uma vez, mantém a
falha remota explícita sem alternativa local e só então tira o `rep-guard` dos
seus métodos transitórios. Os resultados gravados do handler do Core estão em
`tests/fixtures/repetition-guard-legacy.json`.
