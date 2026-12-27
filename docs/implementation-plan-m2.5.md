# M2.5 — Geospatial Foundation

## Objetivo e aceite

Preparar dados geográficos versionados e um contrato de leitura para o futuro cliente MapLibre, mantendo os valores analíticos restritos ao release aprovado. Aceite: ingestão Bronze repetível e verificável; Silver com hierarquia, CRS e qualidade explícitos; candidato privado no PostGIS; publicação somente por comando explícito; API de navegação e geometrias aprovada; `GET /v1/maps` sem fallback entre versões; testes sintéticos e regressão M2.2–M2.4.

## Plano executado

1. Descoberta da Malha Municipal Digital 2024 do IBGE e registro de licença, formato e limitações em `geospatial-architecture.md`.
2. Aquisição HTTPS dos três arquivos oficiais (país, UF e município) com preservação Bronze endereçada pelo SHA-256.
3. Conversão Silver: códigos string de largura fixa, relações Brasil–UF–município, validação de geometria, conversão EPSG:4674 para EPSG:4326 e quarentena explícita.
4. Criação aditiva de `005_geospatial.sql`, apenas no caminho PostGIS. Candidatos ficam em `internal_metadata`; dados publicados são imutáveis e acessíveis pela API em views públicas.
5. Artefatos GeoJSON original e três tolerâncias para desenho, endpoints versionados e associação estrita ao `geo_version` do release.
6. Testes sintéticos de integridade, hierarquia, checksums, idempotência, cache HTTP e isolamento SQL. Integrações reais e benchmark dependem de ambiente descartável com PostGIS e dos arquivos oficiais.

## Limites de aceite

- Cobertura de fronteiras não equivale à cobertura de indicadores. O piloto analítico permanece Goiânia e Uberlândia, com os indicadores e períodos homologados.
- Uma malha 2024 não é uma reconstrução histórica. Releases com versão territorial ausente ou incompatível recebem 409 `GEOMETRY_UNAVAILABLE`.
- Geometrias inválidas não são reparadas automaticamente nem removidas. O padrão rejeita o lote; a opção de quarentena preserva evidência e bloqueia aprovação.
- A aprovação não é disparada pelo loader nem pelo processo de ingestão. É uma operação humana explícita com evidência.
- Não foi criado servidor de tiles. Os arquivos GeoJSON por UF e LOD são o ponto inicial simples; medições reais devem justificar qualquer evolução.

## Execução operacional

```bash
python -m pip install -e '.[geospatial]'
sus360-serving migrate --postgis
sus360-geospatial ingest --bronze-root .local/bronze/geography
sus360-geospatial process --bronze-root .local/bronze/geography --output-root .local/geography/candidates
SUS360_GEO_LOADER_DSN='postgresql://.../db_descartavel' sus360-geospatial load --candidate .local/geography/candidates/<candidate_id>
SUS360_GEO_APPROVER_DSN='postgresql://.../db_descartavel' sus360-geospatial approve --candidate-id <64-hex> --evidence 'referência de homologação e verificações realizadas' --approver 'nome ou identificador'
```

Use somente banco novo e descartável. A migração não modifica migrations anteriores. Não execute aprovação em ambiente com dados reais sem homologação formal.

## Validação pendente no ambiente de desenvolvimento

O ambiente desta execução não tinha arquivos oficiais locais nem dependências geoespaciais e o container rootless/PostGIS não estava disponível. Por isso não há resultado local de conversão de malha, migração PostGIS, benchmark de fronteiras nem latência de consulta PostGIS. Os testes sintéticos disponíveis são reportados no relatório e no log de resultados.
