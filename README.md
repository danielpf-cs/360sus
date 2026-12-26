# 360SUS

Projeto independente de portfólio de inteligência sobre dados públicos do SUS. Primeira entrega: pipeline de candidatos experimentais do recorte IBGE + CNES 2024.

## Executar localmente

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e '.[test]'
python -m unittest discover -s tests -v
```

Para usar os arquivos minimizados do Data Discovery (não incluídos no repositório, por condições de reutilização ainda pendentes):

```bash
sus360 --population /caminho/pop_amostra.csv --beds /caminho/leitos_amostra_linhas.csv
```

O comando gera um JSON privado/content-addressed em `.local/candidates`. Consulte-o localmente. Ele não publica um release; os resultados são experimentais, não reconciliados contra fonte independente. Não commitar os dados nem os candidatos.

```bash
uvicorn sus360.api:app --host 127.0.0.1 --port 8000
```

`GET /v1/releases` informa que não há releases aprovados; `GET /health/ready` retorna 503 de propósito. Nenhum dado candidato é servido. Swagger local em /docs. O contrato projetado de 14 operações está em docs/openapi-v0.1.json; somente duas rotas de fundação implementadas neste marco.

## Documentação

- [System Design](docs/system-design-v0.1.md)
- [Modelo de dados](docs/data-modeling-v0.1.md)
- [API Design](docs/api-design-v0.1.md)
- [OpenAPI planejado](docs/openapi-v0.1.json)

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
pip install -e '.[test,gold,orchestration,serving]'
# Crie uma senha local e mantenha-a na sessão; não versione credenciais.
export SUS360_POSTGRES_PASSWORD="$(openssl rand -hex 24)"
docker compose up -d --wait postgres
export SUS360_DATABASE_URL="postgresql://postgres:${SUS360_POSTGRES_PASSWORD}@127.0.0.1:5433/sus360"
sus360-serving migrate --postgis
# Use o caminho exato emitido por sus360-gold ou sus360-batch:
sus360-serving load --gold-bundle .local/gold/ID_DO_BUNDLE
```

A carga é transacional e privada; PostgreSQL armazena observações provisórias, evidências e cobertura, sem publicar release. A Role de leitura da API só acessa views de releases aprovados, ainda vazias. PostGIS prepara um catálogo espacial versionado, inicialmente vazio. A senha usada na criação inicial do volume precisa ser reutilizada em execuções futuras; não gere uma senha nova para um volume existente. Mais detalhes: [M2.1 — Serving](docs/serving-pilot.md).
