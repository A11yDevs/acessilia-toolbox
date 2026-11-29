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

A migração é caracterizada por 72 entradas gravadas com o builder anterior
e hashes do reprocessamento de onze fixtures existentes. Cinco snapshots são
obrigatórios na suíte unitária: arquivos ausentes causam falha, e uma asserção
de inventário verifica que o snapshot 001 realmente agrupa elementos. Os seis
manifestos do dataset são opcionais, executados em
`tests/snapshot/test_callout_dataset_parity.py`, com skips explícitos quando o
dataset não foi inicializado. Após a inicialização, arquivos ausentes também
causam falha. Manter os casos opcionais fora da suíte unitária preserva o gate
de CI que rejeita testes unitários pulados. O reprocessamento
remove as anotações antigas das caixas antes do agrupamento, exercitando o
algoritmo sem provedor de extração ativo. As fixtures originais e suas saídas
de provedores permanecem inalteradas.

Os IDs dos grupos preservam o `reading_order` do primeiro membro, globalmente
único no builder. Reordenar elementos pode mudar esses IDs. A proteção de grupos
existentes vale para metadados já presentes no manifesto; esta migração não
amplia a entrada de metadados dos providers.

## Dependência antes do merge

Esta mudança precisa da API de agrupamento sem união adicionada no PR
complementar do docstruct para a issue #72. Antes do merge do PR do Toolbox,
publique essa versão do docstruct e atualize `pyproject.toml` e `uv.lock` com
a URL do wheel e seu SHA-256, seguindo o
[fluxo de dependências](dev-workflow.md#6-updating-docstruct).
Até lá, revise e teste com o código do docstruct complementar no `PYTHONPATH`;
a versão 0.5.8 atualmente fixada não fornece a nova API.
