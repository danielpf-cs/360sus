# API runtime M2.5

## Endpoints geográficos

`GET /v1/geographies` lista versões publicadas, atribuição, referência de licença, hash do manifesto e contagem. Só a tabela pública aprovada alimenta esta rota.

`GET /v1/geographies/{geo_version}/territories?level=country|state|municipality&parent_id=...` navega pela hierarquia. Para municípios, `parent_id` é o código IBGE de UF; para UFs, é `BR`. Os IDs são strings para preservar zeros à esquerda.

`GET /v1/geographies/{geo_version}/features?level=...&parent_id=...&simplification=original|low|medium|high` devolve uma FeatureCollection GeoJSON com `territory_id`, nível, pai e nome. `territory_ids` repetido permite pedir um subconjunto por identidade; a API rejeita IDs duplicados ou ausentes. A resposta tem ETag fraco calculado sobre o JSON canônico, `Cache-Control: public, max-age=31536000, immutable` e compressão gzip quando a resposta ultrapassa o limiar do middleware. Versionar a URL torna possível cache longo sem servir uma versão diferente.

O cliente deve buscar o índice de versões, depois UFs e municípios por UF. Para zoom nacional, use `level=state`; para detalhe, use municípios de uma UF e escolha o LOD conforme escala. A geometria deve ser carregada separadamente de `/v1/maps` e unida pelos IDs, nunca pela posição dos arrays.

## Integração com valores

`GET /v1/maps` continua exigindo release, indicador, período e scope analítico válidos. A resposta só inclui uma referência à malha se `release.geo_version` corresponder exatamente a uma versão geográfica aprovada. O mapa de municípios aponta para GeoJSON de fronteiras e entrega células de observação separadas, cada uma com `territory_id`, estado, valor publicável e `observation_id`.

A quantidade de geometrias pode ser nacional; as células continuam sujeitas ao piloto. Para o mapa municipal do piloto, a URL de geometria seleciona só Goiânia e Uberlândia. O mapa só é emitido quando as duas identidades existem na versão vinculada, e o hash anunciado é calculado sobre os bytes canônicos da resposta GeoJSON. Ausência de célula significa ausência de observação publicada, nunca zero. Se não há geometria aprovada compatível, a resposta continua 409 `GEOMETRY_UNAVAILABLE`; não há fallback para outra edição.

## Segurança e operação

As consultas usam parâmetros. O role `sus360_api_reader` tem leitura somente das views públicas e não possui privilégio nas tabelas de candidato. O loader grava apenas em estruturas privadas. `sus360_geo_approver` é separado e publica por transação explícita. A API não contém operação de aprovação.

## Benchmark reproduzível

Com uma versão e release sintéticos aprovados em uma API local ligada somente a um banco descartável, o script `scripts/benchmark_m25_geospatial.py` distribui pelo menos uma chamada a cada rota geográfica e a `/v1/maps`, com concorrência máxima 4. Mede p50/p95/p99, média, throughput, bytes e erros no agregado e por endpoint. Valida status, tipo de conteúdo, identidade/versão, fixture não vazia, escopo piloto e a união/hash entre manifesto de mapa e FeatureCollection. Um benchmark com qualquer erro retorna código de saída 1. Passe `--candidate` para incluir tamanhos/gzip/vértices/tempos de processamento registrados pelo candidato. Opcionalmente `--postgis-dsn` executa quatro consultas somente leitura; exige `--confirm-disposable` e considera erro uma contagem vazia ou inconsistente.

```bash
python scripts/benchmark_m25_geospatial.py \
  --api-url http://127.0.0.1:8000 \
  --geo-version ibge-mmd-2024-<hash16> \
  --release-id <uuid-do-release-sintetico> \
  --requests 120 --concurrency 4 \
  --candidate .local/geography/candidates/<candidate_id> \
  --postgis-dsn 'postgresql://.../db_descartavel' --confirm-disposable \
  --output ~/Downloads/360sus-M2.5-benchmark.json
```

Não execute benchmark contra banco principal nem trate medições de fixtures pequenas como capacidade de produção.

Instale a migration `005_geospatial.sql` somente com `sus360-serving migrate --postgis`, em banco descartável. Para servir GeoJSON, configure a aplicação normal usando o role de leitura da M2.2. O OpenAPI runtime fica em `/openapi.json` e o Swagger em `/docs`.
