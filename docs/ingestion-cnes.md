# M1.2 — CNES, leitos 2024 e Bronze binária

**Status:** piloto implementado; não homologado. Reutiliza BaseConnector, HttpClient, BronzeStore e CLI. URL fixa previamente inventariada no Data Discovery: https://s3.sa-east-1.amazonaws.com/ckan.saude.gov.br/saes/drac/CNES_Leito/csv/cnes_leitos_cadastrados_2024_csv.zip

## Decisão

IBGE trabalha com JSON; CNES disponibiliza ZIP com CSV por competência. O cliente HTTP aceita uma política de mídia configurada por conector (IBGE continua JSON-only; CNES aceita ZIP ou octet-stream após checks de conteúdo), sem duplicar retries, timeout, allowlist de hosts e verificação de tamanho. Não descompactar o ZIP no disco. O Download identifica o formato; o BronzeStore escreve payload.zip em vez de payload.json. Manifestos JSON existentes mantêm o mesmo contrato e a mesma identidade. Revisitar o mesmo hash é known_content.

```mermaid
flowchart LR
    C[CNESConnector] --> H[HttpClient binário]
    H --> Z[ZIP: membros, tamanho, CRC]
    Z --> V[CSV: schema e registros do piloto]
    V --> B[BronzeStore payload.zip]
    B --> M[Manifesto e recibo]
```

## Política do piloto

- Download limitado a 10 MiB. Apenas 2024. Arquivo anual de estabelecimentos não entra no piloto (muito maior).
- Exatamente 12 membros CSV mensais com nomes permitidos, sem caminhos, diretórios, duplicatas, symlinks ou criptografia; compressão stored/deflate. Máximo 12 MiB por membro, 128 MiB totais e razão de expansão 100x; conferir tamanhos reais e CRC de todos os membros; leitura sequencial em memória, sem extractall. Limites são proposta operacional revisável com benchmark.
- Cabeçalhos allowlist exata dos 12 campos verificados no Discovery, todos os membros, inclusive fora de dezembro; drift bloqueia. Os conteúdos de janeiro a novembro não recebem validação de registros neste recorte.
- Dezembro: contar linhas nacionais, validar estrutura de cada linha CSV; em GO/MG verificar competência, códigos IBGE6/CNES7 como strings, prefixos de UF, classe, chave candidata, contagens não negativas, SUS <= existente. Bloquear duplicatas e ausência do recorte. Zero explícito é permitido. Não resolver IBGE6 para IBGE7 aqui: crosswalk temporal é Silver.
- O campo record_count indica linhas de dezembro (não o total anual). validation_details distingue linhas nacionais lidas e registros GO/MG com checks completos, bytes expandidos e escopo. Não inferir cobertura pela presença de registros. Não calcular disponibilidade em tempo real, desempenho do SUS ou indicadores finais nesta fase.
- CRC não comprova autenticidade; HTTPS e SHA-256 garantem transporte e identificação dos bytes observados nos limites do cliente; hash não substitui validação metodológica nem licença.
- Fonte só é persistida localmente em Bronze; sem pacientes individuais, não redistribuir payload ou registros enquanto condições de uso não foram homologadas. Falha de download, schema, tamanho ou integridade não promove snapshot. Sem ponteiro público.

## Teste real e execução

```bash
python -m unittest discover -s tests -v
sus360-ingest cnes --years 2024
sus360-ingest cnes --years 2024
```

Execução real: HTTP 200, 5.049.128 bytes originais (cerca de 5,05 MB decimal); 12 membros, 96.659.677 bytes descompactados acumulados, 51.427 linhas de dezembro, 8.207 registros GO/MG passaram checks. Não significa validação de todos os registros nacionais ou conciliação com TabNet. A mesma versão coincide com o hash do Data Discovery. Fixtures sintéticas cobrem corrupção, truncamento, duplicata, caminho inválido, limite de tamanho, expansão, schema, zeros, códigos, tipos de mídia e idempotência.

## Próximo passo

Silver: elaborar um contrato de tabelas Parquet de população e leitos, resolver crosswalk IBGE6→IBGE7, preservar competência e método, construir métricas/controle de dados faltantes. Depois unir insumos ao Gold candidato com Decimal e linhagem; promoção pública continua bloqueada até homologação independente. Dagster, dbt, Polars/DuckDB e integração PostgreSQL ainda não implementados.
