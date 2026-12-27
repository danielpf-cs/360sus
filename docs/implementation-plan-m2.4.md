# 360SUS — plano de implementação M2.4: API analítica

## Estado recuperado

- HEAD inicial: `08345d42e46ed6b3f370ccd39332a17bc8981441` (`feat(serving): implement transactional release approval and versioned catalog`), branch `feat/m0-pilot-foundation`.
- Antes desta mudança, o worktree tinha somente os artefatos não rastreados `360sus-code-review-M2.2*.md`, `360sus-code-review-M2.3*.md` e `docs-backup-1798242140/`. Eles são preexistentes e devem ser preservados.
- Não há `AGENTS.md` no repositório. Os arquivos de PRD e system design dentro do backup são vazios; as fontes ativas são README, `docs/api-design-v0.1.md`, `docs/openapi-v0.1.json`, `docs/data-modeling-v0.1.md`, `docs/system-design-v0.1.md`, `docs/api-runtime-m2.2.md` e `docs/implementation-plan-m2.3.md`.
- A API M2.3 usa `ServingService` → `ServingRepository` → `ReadPool`, e possui views públicas por release para catálogo, observações, detalhes e cobertura. O piloto persistido é anual; os indicadores Gold suportados são I01, I06 e I07.
- A tabela `internal_metadata.territory_geometry` é somente scaffold privado. Não existe aprovação nem associação de geometria ao release. A role `sus360_api_reader` não tem acesso a ela.

## Decisões de escopo

1. Implementar perfil, comparação e ranking sobre o release fixado e as views públicas existentes. Cada endpoint faz consultas limitadas por `release_id`; SQL usa parâmetros e o service monta respostas a partir de dados aprovados.
2. Perfil lista as definições e observações do território/ano que existem no release, incluindo estados ausentes persistidos e os IDs de método/evidência existentes. Indicadores sem aprovação aparecem em `unapproved_indicator_ids`. Ausência de linha não vira valor nem afirmação sobre a fonte.
3. Comparação valida 2–4 IDs distintos, preserva a ordem de entrada e exige a mesma chave metodológica, papel, categoria e período. Se falta observação, retorna `insufficient_data`; incompatibilidade retorna `not_comparable`. Quando comparável, calcula diferença absoluta e variação percentual em `Decimal`, tomando o primeiro território da solicitação como referência. Se a referência for zero, a diferença absoluta existe e a variação percentual é nula com motivo explícito.
4. Ranking usa o `scope_id` exatamente como `release_coverage.scope`; não infere escopos geográficos ausentes. Para o piloto, isso limita os resultados ao escopo `two_municipality_pilot`, sem alegação nacional. Ordena valores numéricos com `Decimal`, atribui competition ranking e desempata a apresentação pelo identificador territorial. Calcula posições sobre todos os elegíveis antes de aplicar `limit`; observa o gate de pelo menos 95% da cobertura esperada.
5. Mapa valida que o release/recorte existe e então responde 409 `GEOMETRY_UNAVAILABLE`: não há metadado público que comprove geometria homologada, hash e compatibilidade com o release. Não consulta geometria privada nem usa fallback de outra versão.
6. Nenhuma migration é necessária. Não adicionar tabelas, privilégios ou alterações no serving. Extender apenas contratos HTTP de M2.4, schemas, service, repository, testes e documentação.
7. O contrato OpenAPI planejado não contém campos de diferenças de comparação; o contrato será estendido com resultado explícito de diferenças, status de divisão por zero e motivo, sem alterar rotas M2.2/M2.3.

## Critérios de aceite

- [x] OpenAPI/runtime expõe exatamente `GET /v1/territories/{territory_id}/profile`, `/v1/comparisons`, `/v1/rankings` e `/v1/maps` com modelos estritos e parâmetros documentados.
- [x] Perfil mantém release fixo, distingue zero de ausências, reporta metodologia/observação/evidência disponível e indicadores não aprovados.
- [x] Comparação rejeita duplicatas e recortes temporais não anuais ainda não suportados, conserva ordem, sinaliza falta/incompatibilidade e não calcula diferenças nessas condições.
- [x] Diferenças e percentuais usam `Decimal`; divisão por zero é explícita e não gera infinito/NaN.
- [x] Ranking usa somente observações publicáveis, preserva zero, calcula competition rank antes do limite, estabiliza empates e recusa cobertura abaixo do gate.
- [x] Ranking expõe a cobertura original do release e exclusões sem alegar cobertura além do escopo homologado.
- [x] Mapa retorna erro padronizado 409 quando não há geometria aprovada associada ao release.
- [x] API reader continua limitado a views públicas; não lê candidato, schema privado nem geometria.
- [x] Testes unitários/HTTP e regressões cobrem os casos listados pelo milestone; integração usa fixtures sintéticas e banco descartável.
- [x] Suíte, `compileall`, `pip check`, estrutura OpenAPI e `git diff --check` são executados; qualquer teste pulado permanece explicitamente não aprovado.
- [x] Benchmark M2.4 usa banco descartável e somente dados sintéticos. Métricas só entram no relatório se realmente medidas.

## Validação adversarial planejada

Verificar isolamento de releases em toda consulta; nenhuma interpolação de valores; ranks empatados e corte no meio de empate; paginação/limite nunca truncar antes do cálculo de posição; zeros não excluídos; gates de cobertura e observações missing/suppressed; comparações com precisão de alta escala e denominador zero; respostas sem geometrias privadas. Testar a suíte existente de M2.2/M2.3 para confirmar compatibilidade.

## Limitações deliberadas

O piloto não contém séries mensais/bimestrais, geometrias aprovadas, nem população/cobertura nacional. O ranking só pode representar o `scope` registrado no catálogo de cobertura do release. O mapa permanecerá indisponível até existir fluxo separado de homologação e vínculo de geometria ao release; isso não será criado nesta milestone.

## Implementação e validação

Nenhuma migration foi alterada ou criada. Os novos métodos usam somente views públicas M2.3 com parâmetros SQL, e as rotas M2.2/M2.3 mantêm seus schemas. A execução inicial do benchmark detectou duas regressões: a validação `pattern` estava sendo aplicada à lista inteira de territórios, causando 500 em comparações; o contrato de `scope_id` só aceitava IDs maiúsculos, embora o scope aprovado existente seja `two_municipality_pilot`. A restrição foi movida para cada item da lista e `scope_id` agora aceita o alfabeto do campo de cobertura. O teste HTTP sintético e o benchmark final confirmaram as correções.

### Suíte e verificações

- PostgreSQL 16 sem PostGIS, container sem volume e dados sintéticos: `Ran 177 tests`, `OK (skipped=1)`. O único skip é `test_postgis_geometry_scaffold`, esperado sem a extensão.
- PostgreSQL/PostGIS 16: os testes de `test_serving`, incluindo `test_postgis_geometry_scaffold`, passaram. Depois o servidor encerrou a conexão antes de `ApprovalIntegrationTests.setUpClass`; a tentativa isolada dessa classe também recebeu `server closed the connection unexpectedly`. O perfil PostGIS completo não é contado como aprovado. A integração HTTP M2.4 passou no perfil PostgreSQL puro.
- Unitários da API, excluindo o teste HTTP individual que bloqueou em uma execução preliminar: 30 passaram. A suíte integral PostgreSQL executou o TestClient M2.4 e passou.
- `.venv/bin/python -m compileall -q src tests scripts`: passou.
- `.venv/bin/python -m pip check`: `No broken requirements found`.
- `app.openapi()` contém os quatro caminhos M2.4; comparação aponta a `ComparisonDifference`; o JSON OpenAPI planejado é válido.
- `git diff --check`: passou.

### Benchmark medido

Podman rootless, PostgreSQL 16.16 descartável sem volume, Python 3.14.10, Linux Fedora x86_64, Uvicorn em loopback, concorrência 4, timeout 5 s, 20 aquecimentos e 200 medidas por endpoint. A fixture aprovada continha 4 territórios, 3 indicadores, 2 fontes e 6 observações sintéticas. Total: 800 requisições medidas.

| Endpoint | Status observado | P50 ms | P95 ms | P99 ms | Média ms | Throughput req/s | Erros inesperados |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Perfil territorial | 200 × 200 | 4.566 | 6.273 | 6.618 | 4.654 | 841.282 | 0/200 |
| Comparações | 200 × 200 | 4.766 | 5.812 | 6.427 | 4.804 | 822.659 | 0/200 |
| Rankings | 200 × 200 | 4.769 | 5.962 | 6.329 | 4.844 | 818.721 | 0/200 |
| Mapas | 409 `GEOMETRY_UNAVAILABLE` × 200 | 3.097 | 4.115 | 4.498 | 3.188 | 1235.474 | 0/200 respostas divergentes do 409 esperado |

No mapa, erro zero significa que todas as chamadas retornaram o status de falha fechada previsto; não significa que células geográficas foram servidas. Throughput inclui as respostas 409. Os números não estimam produção. Não há comparação com M2.3 porque não foi executado baseline equivalente. O JSON integral está em `~/Downloads/360sus-M2.4-benchmark.json`.

### Comandos para Fedora

Os comandos usam containers efêmeros, sem volumes do projeto, e removem o container ao final. Rode um perfil por vez:

~~~bash
set -euo pipefail
cd ~/Projetos/360sus
source .venv/bin/activate
pg_password="$(openssl rand -hex 24)"
podman run --detach --rm --name sus360-m24-postgres \
  -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD="$pg_password" \
  -e POSTGRES_DB=postgres -p 127.0.0.1:5440:5432 \
  docker.io/library/postgres:16-alpine
cleanup() { podman stop sus360-m24-postgres >/dev/null 2>&1 || true; }
trap cleanup EXIT
until podman exec sus360-m24-postgres pg_isready -U postgres -d postgres >/dev/null 2>&1; do sleep 1; done
export SUS360_TEST_DSN="postgresql://postgres:${pg_password}@127.0.0.1:5440/postgres"
export SUS360_TEST_APPROVAL_DSN="$SUS360_TEST_DSN"
unset SUS360_TEST_POSTGIS
python -m unittest discover -s tests -b -v
python -m compileall -q src tests scripts
python -m pip check
git diff --check
~~~

Para o perfil espacial, use o mesmo bloco com container `sus360-m24-postgis`, porta `5441`, imagem `docker.io/postgis/postgis:16-3.7` e `export SUS360_TEST_POSTGIS=1`. Benchmark isolado:

~~~bash
export SUS360_BENCH_ADMIN_DSN="postgresql://postgres:${pg_password}@127.0.0.1:5440/postgres"
python scripts/benchmark_m24_api.py --requests 200 --warmup 20 --concurrency 4 \
  --output "$HOME/Downloads/360sus-M2.4-benchmark.json"
unset SUS360_BENCH_ADMIN_DSN
~~~

## Veredito técnico

**GO para revisão técnica da API analítica dentro do escopo M2.4.** PostgreSQL puro passou integralmente e os endpoints analíticos foram medidos por HTTP contra uma fixture sintética aprovada. A validação PostGIS completa fica pendente por encerramento inesperado do servidor durante o setup da classe de aprovação. Mapas permanecem deliberadamente indisponíveis até futura homologação de geometria; não há GO para servir células geográficas ou alegar cobertura nacional.

## Fechamento dos achados CR24-01 a CR24-03

- CR24-01: serviços analíticos agora limitam o ano ao período coberto pelo release, aceitam somente categoria `all`, restringem perfil/comparação/ranking/mapa ao nível municipal e retornam 409 para território/papel/grão fora do piloto. Comparações verificam a cobertura do scope do piloto antes de representar linha ausente como `NO_APPROVED_OBSERVATION`, e rejeitam lacunas acima do `missing_count` aprovado. Regressões unitárias e HTTP sintéticas cobrem ano 2023, categoria desconhecida, UF/nível estadual, papel incompatível com linhas válidas e ausência aprovada.
- CR24-02: `/v1/maps` runtime agora exige `level`; `GeometryManifest` tem os mesmos seis campos, enums e required fields do OpenAPI estático. O modelo 200 permanece apenas contrato planejado: sem geometria homologada, a requisição municipal válida segue retornando 409 `GEOMETRY_UNAVAILABLE`. Teste compara parâmetros, fields, required e tipos essenciais entre os dois contratos.
- CR24-03: benchmark agora exige código de problema esperado para mapas, registra erros nos warmups e falha com exit code diferente de zero se uma chamada medida ou de aquecimento divergir. Regressões exercitam código correto, divergente, ausente e falha de transporte.

Validação v2: 180 testes descobertos; 152 passaram e 28 integrações foram puladas por falta de DSN descartável. Um teste HTTP isolado já existente foi excluído do runner desta sessão após bloquear por mais de um minuto em TestClient; não foi contado como aprovado. Os testes direcionados às correções passaram. Podman local não iniciou porque `/run/user/1000/libpod` está em filesystem somente leitura; não houve tentativa com Docker. A validação integral PostgreSQL/PostGIS fica para execução Fedora com os comandos do relatório v2.
