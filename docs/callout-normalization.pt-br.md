# Normalização de caixas de destaque

O builder de normalização delega o agrupamento de caixas de destaque a
`docstruct.regions.grouping.find_callout_groups`. A biblioteca devolve os IDs
dos membros sem unir ou modificar elementos. O Toolbox aplica os IDs e
metadados existentes do manifesto, incluindo a conversão de um cabeçalho usado
como título de caixa em parágrafo. Extrações PyMuPDF continuam sem essa etapa.

O perfil preserva os limites existentes: três elementos por grupo automático,
recuo mínimo de 8 unidades ou 1,5% da faixa principal de texto, distância
vertical máxima de 28 unidades e sobreposição horizontal mínima de 55%.
Os limites são passados explicitamente como `CALLOUT_OPTIONS`, sem depender
dos padrões futuros da biblioteca. Títulos conhecidos precisam de apenas dois elementos. Listas só entram em
grupos abertos por cabeçalhos, títulos conhecidos ou títulos majoritariamente
em letras maiúsculas.

Os títulos conhecidos padrão são dados no arquivo distribuído
[`callout-titles.json`](../src/acessilia_toolbox/core/normalization/callout-titles.json).
Eles preservam o vocabulário multilíngue anterior. Chamadores Python podem
passar `known_titles=frozenset({...})` para `build_processing_manifest` para
substituí-lo, ou `known_titles=frozenset()` para desabilitar o reconhecimento
pelo vocabulário. `None` carrega os padrões distribuídos uma vez por processo, em um conjunto imutável. A biblioteca
normaliza espaços e letras maiúsculas/minúsculas. Essa configuração é do
builder, sem novo parâmetro ou contrato REST/MCP.

A migração neutra é caracterizada por 72 entradas gravadas com o builder
anterior e pelos onze hashes históricos em `callout-fixture-hashes.json`,
preservados como evidência. A correção de coordenadas é uma mudança comportamental
separada, acompanhada pela [#191](https://github.com/A11yDevs/acessilia-toolbox/issues/191).
Dez saídas permanecem idênticas; o manifesto 003 do dataset muda intencionalmente
45 elementos nas páginas 4, 5, 6, 9, 15, 17, 20, 23, 35 e 38. Apenas seu hash
corrigido e os IDs afetados são adicionados em `callout-coordinate-corrections.json`;
o hash original e todas as fixtures dos providers ficam intactos.

Cinco snapshots são obrigatórios na suíte unitária: arquivos ausentes causam
falha, e uma asserção verifica que o snapshot 001 realmente agrupa elementos.
Testes geométricos obrigatórios exercitam títulos conhecidos e grupos automáticos
nas duas origens, incluindo um recorte independente da página 35 do dataset 003.
Nessa página, o antigo grupo de 13 membros `callout-auto-000474` é substituído
pelo anúncio de quatro membros `callout-auto-000476`; os exercícios independentes
saem do grupo. Essas regressões dispensam o dataset e provedores ativos.

Os seis manifestos completos do dataset são opcionais, executados em
`tests/snapshot/test_callout_dataset_parity.py`, com skips explícitos quando o
dataset não foi inicializado. Após a inicialização, arquivos ausentes causam
falha. Esses casos ficam fora da suíte unitária para preservar o gate de CI que
rejeita testes unitários pulados. O reprocessamento remove anotações antigas de
caixas antes da inferência e verifica hashes da saída completa dos elementos.

## Coordenadas e geometria incompleta

O adaptador seleciona a primeira caixa na página do elemento e chama
`docstruct.geometry.OrientedBox.top_left`. Dimensões e coordenadas precisam usar
as mesmas unidades do provider; o limite de distância não é reescalado. Para
uma página de altura `H`, BOTTOMLEFT vira `(left, H - top, right, H - bottom)`.
Todas as comparações usam assim uma referência comum, inclusive com origens
misturadas. Coordenadas e origem originais permanecem na proveniência.

- Caixas TOPLEFT válidas dispensam a altura da página.
- BOTTOMLEFT exige altura finita e positiva da página correspondente. Sem ela,
  não há inferência geométrica para esse elemento.
- Origem UNKNOWN, página/proveniência ausente e caixas inválidas, não finitas
  ou sem área não fornecem geometria de agrupamento. A origem não é adivinhada.
- Conteúdo e proveniência permanecem disponíveis mesmo sem grupo inferido.

Conversão e validação numérica puras pertencem ao docstruct. A validação de
valores finitos é acompanhada pela
[acessilia#985](https://github.com/A11yDevs/acessilia/issues/985).

## Cache e proveniência

A correção geométrica pode mudar a saída sem mudar o provider. Para capacidades
que declaram `artifact/structured-document@1`, o mapa existente `model_versions`
passa a registrar `toolbox.normalization`, `toolbox.normalization.config` e
`toolbox.docstruct`. Ele entra na chave antes da consulta ao cache: revisão da
política, limites explícitos, vocabulário distribuído e versão da biblioteca
identificam a saída. Entradas estruturais antigas deixam de ser reutilizadas;
resultados novos equivalentes continuam reutilizáveis. Outros schemas de saída
preservam as chaves anteriores, sem limpeza global do cache.

Os IDs dos grupos preservam o `reading_order` do primeiro membro, globalmente
único no builder. Reordenar elementos pode mudar esses IDs. A proteção de grupos
existentes vale para metadados já presentes no manifesto; esta migração não
amplia a entrada de metadados dos providers, acompanhada separadamente pela
[#192](https://github.com/A11yDevs/acessilia-toolbox/issues/192).

## Dependência antes do merge

Esta mudança precisa da API de agrupamento sem união adicionada no PR
[complementar do docstruct #983](https://github.com/A11yDevs/acessilia/pull/983)
para a issue #72, incluindo as adições revisadas de geometria e valores finitos. Antes do merge do PR do Toolbox,
publique essa versão do docstruct e atualize `pyproject.toml` e `uv.lock` com
a URL do wheel e seu SHA-256, seguindo o
[fluxo de dependências](dev-workflow.md#6-updating-docstruct).
Até lá, revise e teste com o código do docstruct complementar no `PYTHONPATH`;
a versão 0.5.8 atualmente fixada não fornece a nova API.
