# 360SUS

## Interface web M3.1

O frontend interativo fica em [`frontend/`](frontend/README.md) e usa Next.js, TypeScript, MapLibre GL JS, Tailwind CSS e TanStack Query. Para desenvolvimento local, inicie a API conforme [runbook](docs/runbooks/development.md), depois execute `cd frontend && npm install && npm run dev`; abra `http://127.0.0.1:3000`. O Next encaminha `/api/backend/*` à API local (`SUS360_BACKEND_URL`, padrão `http://127.0.0.1:8000`).

Na entrada, a interface pede apenas as geometrias de estados. Municípios são buscados ao abrir um estado. Navegação geográfica usa `geo_version`; dados temáticos usam release aprovado e exigem correspondência exata entre release e versão geométrica. O indicador publicado pelo piloto cobre apenas Goiânia e Uberlândia; não há agregação estadual/nacional e células sem observação não são zero. Consulte [arquitetura M3.1](docs/frontend-m3.1-architecture.md) e [validação M3.1](docs/frontend-m3.1-validation.md).


Verificações do frontend:

```bash
cd frontend
npm test
npm run lint
npm run build
```

Não foi possível medir FPS, tamanho transferido ou latência de interação sem uma sessão de navegador com release e geografia aprovados. Os comandos de medição manual e condições de registro estão em [validação M3.1](docs/frontend-m3.1-validation.md).

Projeto independente de portfólio de inteligência sobre dados públicos do SUS. Primeira entrega: pipeline de candidatos experimentais do recorte IBGE + CNES 2024.

## Executar localmente

```bash
make setup
make test
make dev
```

M2.6 padroniza a operação com Make. `make setup` instala os extras de teste, Gold, Dagster e geoespacial e cria `.env` local com valores aleatórios quando ele ainda não existe. `make dev` inicia PostgreSQL/PostGIS persistente e API local; `make dev-down` para os containers e preserva o volume de desenvolvimento. Veja os runbooks de [testes](docs/runbooks/testing.md), [desenvolvimento](docs/runbooks/development.md) e [solução de problemas](docs/runbooks/troubleshooting.md).

Os testes de integração usam containers independentes, portas loopback temporárias e DSNs criados pelo runner. Variáveis `SUS360_*` herdadas do shell são removidas dos processos de teste. Os recursos são identificados por uma etiqueta exclusiva e a limpeza só para containers com a etiqueta correspondente àquela execução. O benchmark geoespacial usa apenas fixtures sintéticas e grava resultados em `.local/benchmarks/`.

Comandos principais: `make help`, `make check`, `make test-unit`, `make test-integration`, `make test-geospatial`, `make test` e `make benchmark-geo`.

Para usar os arquivos minimizados do Data Discovery (não incluídos no repositório, por condições de reutilização ainda pendentes):

```bash
sus360 --population /caminho/pop_amostra.csv --beds /caminho/leitos_amostra_linhas.csv
```

O comando gera um JSON privado/content-addressed em `.local/candidates`. Consulte-o localmente. Ele não publica um release; os resultados são experimentais, não reconciliados contra fonte independente. Não commitar os dados nem os candidatos.

```bash
uvicorn sus360.api:app --host 127.0.0.1 --port 8000
```

### M2.2–M2.4 — API REST

Configure a API com uma conta de login que seja membro apenas da role `sus360_api_reader`. A conta precisa acessar o banco indicado; não use o proprietário nem a role do loader:

```bash
export SUS360_DATABASE_URL='postgresql://sus360_api_login:SENHA@127.0.0.1:5433/sus360'
export SUS360_API_CURSOR_SECRET="$(openssl rand -hex 32)"
uvicorn sus360.api:app --host 127.0.0.1 --port 8000
```

O pool aceita no máximo quatro conexões, força `SET ROLE sus360_api_reader`, abre transações somente leitura e aplica timeout padrão de 2 s para comandos, até 3 s esperando uma conexão livre e até 3 s na abertura de uma conexão nova. A espera por vaga e a abertura têm orçamentos separados. Ajustes: `SUS360_API_POOL_MAX`, `SUS360_API_CONNECT_TIMEOUT`, `SUS360_API_STATEMENT_TIMEOUT_MS` e `SUS360_API_POOL_ACQUIRE_TIMEOUT`. Configure o mesmo `SUS360_API_CURSOR_SECRET` em todos os processos para reutilizar cursores entre instâncias.

Rotas implementadas incluem readiness, releases, observações e catálogo versionado (M2.3), perfil territorial, comparações, rankings e mapas (M2.4), e navegação/GeoJSON geográfico versionado (M2.5). A API consulta somente views públicas de `serving`; não tem acesso ao schema `internal_metadata`. Readiness responde 503 quando o banco está indisponível ou não há release aprovado.

As consultas analíticas usam um `release_id` aprovado fixo e respeitam o recorte municipal de 2024. Comparações exigem a mesma metodologia; ranking só usa scopes presentes em `release_coverage` e não afirma cobertura nacional. A navegação geográfica é separada da cobertura dos indicadores. `/v1/maps` só associa uma edição de fronteiras quando a `geo_version` do release coincide com uma versão geográfica aprovada; sem correspondência, retorna 409 `GEOMETRY_UNAVAILABLE` sem fallback. Veja [API M2.4](docs/api-runtime-m2.4.md), [API runtime M2.5](docs/api-runtime-m2.5.md), [arquitetura geoespacial](docs/geospatial-architecture.md) e [plano M2.5](docs/implementation-plan-m2.5.md). Swagger em `/docs`; o contrato planejado está em `docs/openapi-v0.1.json`.

Para executar somente testes unitários sem subir bancos:

```bash
make test-unit
```

Os testes PostgreSQL/PostGIS completos são iniciados por `make test-integration` e `make test-geospatial`. Esses targets ignoram DSNs existentes e não usam o banco principal.

Para benchmark geoespacial reproduzível, use o target que prepara API e PostGIS descartáveis:

```bash
make benchmark-geo
```

O benchmark mede 200 requisições por endpoint, concorrência 4, valida SHA-256 e joins e grava JSON e log em `.local/`. O benchmark analítico M2.2 continua disponível como `scripts/benchmark_api.py` quando for necessário consultar uma API iniciada separadamente.

## Documentação

- [System Design](docs/system-design-v0.1.md)
- [Modelo de dados](docs/data-modeling-v0.1.md)
- [API Design](docs/api-design-v0.1.md)
- [OpenAPI planejado](docs/openapi-v0.1.json)
- [Plano M2.5](docs/implementation-plan-m2.5.md)
- [API runtime M2.5](docs/api-runtime-m2.5.md)
- [Arquitetura geoespacial](docs/geospatial-architecture.md)

A stack alvo (Polars, DuckDB, dbt, Dagster, PostgreSQL/PostGIS, Next.js) será incorporada por marcos. A primeira etapa utiliza Python stdlib para validar dados e FastAPI para o contrato inicial; nenhum serviço pago contratado.

## M1.1 — Ingestão IBGE (Bronze)

```bash
# Após atualizar a branch, reinstale o pacote editável.
pip install -e '.[test]'
# Primeiro recorte: população de 2024 de Goiânia/Uberlândia, localidades GO/MG
sus360-ingest ibge --years 2024
# Histórico experimental (2023 pode retornar cabeçalho sem observações)
sus360-ingest ibge --years 2022 2023 2024 2025
```

A CLI consulta SIDRA e Localidades, valida formato e grão do piloto e mantém os bytes originais e manifestos em `.local/bronze/snapshots/`, com recibos independentes em `.local/bronze/runs/`. Repetir a coleta de bytes idênticos registra `known_content` sem criar snapshot duplicado. Mudanças geram novo hash. Uma falha preserva os snapshots existentes; sucesso HTTP e aquisição não significam cobertura, homologação ou publicação. A pasta privada está no gitignore.

Mais detalhes: [M1.1 — Conector IBGE](docs/ingestion-ibge.md). A Silver piloto está descrita abaixo; Gold e automação Dagster ainda são futuras.

## M1.2 — Ingestão CNES (leitos)

```bash
pip install -e '.[test]'
sus360-ingest cnes --years 2024
```

O conector baixa o ZIP anual para a Bronze local. Valida a estrutura do arquivo, os limites de tamanho, CRC e cabeçalhos dos 12 membros. Valida chaves e contagens dos registros de dezembro de GO/MG, sem extrair caminhos do ZIP. O resultado é um candidato de aquisição, não indicador homologado. A pasta privada .local/bronze continua ignorada pelo Git. O arquivo de estabelecimentos e os demais anos não fazem parte deste piloto.

Veja [M1.2 — Conector CNES](docs/ingestion-cnes.md).

## M1.3 — Silver piloto (Parquet)

Após coletar IBGE e CNES, execute:

```bash
pip install -e '.[test]'
sus360-silver --latest
```

O comando seleciona explicitamente os últimos recibos bem-sucedidos com as partições mínimas exigidas (IBGE 2024 + localidades GO/MG; CNES 2024), verifica a integridade dos snapshots e materializa três tabelas Parquet privadas em `.local/silver/<bundle_id>/`. Polars tipa e junta os dados; DuckDB valida os arquivos persistidos. Para reproduzir uma seleção específica, use `--ibge-run UUID --cnes-run UUID` no lugar de `--latest`.

A seleção não faz merge de anos entre recibos. Para incluir 2022–2025, colete esses quatro anos juntos. Ausência em 2023 é representada por NULL, não zero. Nenhum release público é criado. Veja [M1.3 — Silver piloto](docs/silver-pilot.md).

## M1.4 — Gold piloto (dbt + DuckDB)

```bash
pip install -e '.[test,gold]'
# Use o caminho emitido por sus360-silver --latest:
sus360-gold --silver-bundle .local/silver/ID_DO_BUNDLE
```

O dbt materializa I01, I06 e I07 para Goiânia e Uberlândia em 2024. Os candidatos privados em `.local/gold/<bundle_id>/` incluem observações, linhagem e cobertura, sem promover release público. O comando executa os testes dbt antes da promoção atômica do diretório local; repetições verificam o bundle existente. Veja [M1.4 — Gold piloto](docs/gold-pilot.md).

## M1.5 — Orquestração Dagster

Instale **os extras juntos** (a resolução conjunta mantém dbt e Dagster compatíveis):

```bash
pip install -e '.[test,gold,orchestration]'
python -m pip check
python -m unittest discover -s tests -v
sus360-batch --refresh
```

O refresh coleta o recorte fixo (IBGE 2022–2025, CNES 2024), passa os recibos da execução para Silver e depois o bundle exato para Gold. Para reprocessar sem rede use `sus360-batch --replay IBGE_RECEIPT CNES_RECEIPT`. Nenhuma etapa publica dados.

Para abrir o painel local e inspecionar o histórico:

```bash
mkdir -p .local/dagster
export DAGSTER_HOME="$PWD/.local/dagster"
dagster dev -m sus360.orchestration -h 127.0.0.1 -p 3000
```

O job `pilot_batch` contém quatro assets. O schedule semanal, segunda às 03:00 (America/Sao_Paulo), vem **desativado** e só dispara enquanto o daemon está em funcionamento. Veja [M1.5 — Orquestração](docs/orchestration-pilot.md).

## M2.1 — PostgreSQL/PostGIS (serving privado)

A partir da raiz do repositório, com Docker e Docker Compose disponíveis:

```bash
pip install -e '.[test,gold,orchestration]'
# Crie uma senha local e mantenha-a na sessão; não versione credenciais.
export SUS360_POSTGRES_PASSWORD="$(openssl rand -hex 24)"
docker compose up -d --wait postgres
export SUS360_DATABASE_URL="postgresql://postgres:${SUS360_POSTGRES_PASSWORD}@127.0.0.1:5433/sus360"
sus360-serving migrate --postgis
# Use o caminho exato emitido por sus360-gold ou sus360-batch:
sus360-serving load --gold-bundle .local/gold/ID_DO_BUNDLE
```

A carga é transacional e privada; PostgreSQL armazena observações provisórias, evidências e cobertura, sem publicar release. A Role de leitura da API só acessa views de releases aprovados, ainda vazias. PostGIS prepara um catálogo espacial versionado, inicialmente vazio. A senha usada na criação inicial do volume precisa ser reutilizada em execuções futuras; não gere uma senha nova para um volume existente. Mais detalhes: [M2.1 — Serving](docs/serving-pilot.md).
