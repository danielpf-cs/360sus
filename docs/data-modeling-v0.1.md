# 360SUS — Data Modeling v0.1

**Data:** 25/12/2026 • **Status:** proposta técnica para aprovação, não homologação de dados.
**Objetivo:** projeto de portfólio de Engenharia de Dados e IA, pequena audiência prevista, cobertura nacional como objetivo de dados (não como demanda de infraestrutura).
**Escopo:** IBGE, CNES estabelecimentos/leitos, SIOPS, SIH/SUS; histórico desejado 2022–2025, primeiro piloto 2024; 10 indicadores do PRD.
**Fundamento:** PRD v0.1, Data Discovery v0.1 e Relatório de Testes v0.1, todos de 25/12/2026, versões 0. A escolha de stack é proposta da discussão de System Design: Python, Polars, DuckDB, Parquet, dbt Core, Dagster, PostgreSQL/PostGIS e FastAPI; desenvolvimento local. Não altera as condições metodológicas pendentes.

## 1. Decisão central

Usar **fatos separados conforme a granularidade da fonte**, dimensões conformadas de território/tempo e um mart semântico de indicadores publicados. Não juntar todas as fontes numa tabela gigante nem materializar todos os possíveis cruzamentos.

- Bronze: originais elegíveis e metadados de aquisição, imutáveis por conteúdo.
- Silver: fatos normalizados por fonte, dimensões conformadas, controle de qualidade e quarentena.
- Gold: observações agregadas, definições versionadas, cobertura, evidências e releases.
- Serving: PostgreSQL/PostGIS somente com dimensão geográfica, catálogo, indicadores e metadados necessários ao produto. Arquivos brutos e quarentena não são expostos à API nem ao agente.

Justificativa: CNES descreve estoques mensais, SIOPS acumulados contábeis, SIH fluxos por competência de processamento e IBGE população de referência. Somar ou unir sem distinguir essa semântica gera erros. O custo da modelagem é maior disciplina nos contratos, mas ela evita fan-out, simplifica consultas e sustenta auditoria.

## 2. Modelo conceitual — ERD

```mermaid
erDiagram
    TERRITORY ||--o{ TERRITORY_XWALK : resolves
    TERRITORY ||--o{ GEO_BOUNDARY : represented_by
    TERRITORY ||--o{ POPULATION : contains
    TERRITORY ||--o{ ESTABLISHMENT_MONTH : locates
    ESTABLISHMENT ||--o{ ESTABLISHMENT_MONTH : identifies
    ESTABLISHMENT ||--o{ BED_MONTH : identifies
    TERRITORY ||--o{ BED_MONTH : locates
    TERRITORY ||--o{ EXPENDITURE : declares
    TERRITORY ||--o{ HOSPITAL_AGG : represents
    PERIOD ||--o{ POPULATION : references
    PERIOD ||--o{ ESTABLISHMENT_MONTH : references
    PERIOD ||--o{ BED_MONTH : references
    PERIOD ||--o{ EXPENDITURE : references
    PERIOD ||--o{ HOSPITAL_AGG : references
    SOURCE ||--o{ SOURCE_SNAPSHOT : provides
    SOURCE_SNAPSHOT ||--o{ POPULATION : versions
    SOURCE_SNAPSHOT ||--o{ ESTABLISHMENT_MONTH : versions
    SOURCE_SNAPSHOT ||--o{ BED_MONTH : versions
    SOURCE_SNAPSHOT ||--o{ EXPENDITURE : versions
    SOURCE_SNAPSHOT ||--o{ HOSPITAL_AGG : versions
    TERRITORY ||--o{ INDICATOR_OBSERVATION : scopes
    PERIOD ||--o{ INDICATOR_OBSERVATION : scopes
    INDICATOR_DEFINITION ||--o{ INDICATOR_OBSERVATION : defines
    RELEASE ||--o{ INDICATOR_OBSERVATION : freezes
    INDICATOR_OBSERVATION ||--o{ OBSERVATION_LINEAGE : explains
    SOURCE_SNAPSHOT ||--o{ OBSERVATION_LINEAGE : traces
    RELEASE ||--o{ RELEASE_COVERAGE : reports
```

Cardinalidades são lógicas; chaves de referência compostas são definidas abaixo. Fatos Silver podem viver em Parquet, portanto integridade não depende apenas de FK no SQL: validar por anti-join antes de publicar. Não existe entidade paciente no produto.

## 3. Modelo lógico e dicionário de dados

Convenções: snake_case, UTC para timestamps de execução e datas civis para referência; códigos preservados como string, nunca números; PK = chave primária lógica, FK = referência; SK = chave substituta. As chaves abaixo são candidatas até validação de cardinalidade da fonte. Campos essenciais são NOT NULL, salvo ausência explicitamente permitida. Códigos de categoria têm dicionário versionado por origem. Os nomes abaixo são internos e não pretendem reproduzir esquemas físicos oficiais.

### 3.1 Dimensões e metadados

| Tabela | Campos principais e tipo lógico | Grão, chave e integridade |
|---|---|---|
| dim_territory | territory_id BIGINT, ibge_code VARCHAR(7) nullable para agregados, name TEXT, uf_code CHAR(2), level ENUM, valid_from DATE, valid_to DATE nullable, geo_version TEXT, parent_id BIGINT nullable | PK territory_id; identidade natural level+código oficial+valid_from+geo_version; cada versão tem intervalo [início,fim); sem sobreposição dentro da mesma geografia; hierarquia versionada |
| territory_xwalk | source_id TEXT, raw_code TEXT, valid_from DATE, valid_to DATE nullable, territory_id BIGINT nullable, resolution_status ENUM, mapping_version TEXT, evidence TEXT | PK source_id+raw_code+valid_from+mapping_version; máximo uma resolução válida por instante/versão; ambígua/desconhecida não vira território fictício |
| geo_boundary | territory_id BIGINT, geometry_version TEXT, geom MULTIPOLYGON, source_snapshot_id UUID | PK territory_id+geometry_version; SRID 4674 proposto para armazenamento; transformar para visualização quando necessário; validar tipo, validade e associação |
| dim_period | period_id BIGINT, period_kind ENUM(month,year,bimester), start_date DATE, end_exclusive DATE, year SMALLINT, month SMALLINT nullable, bimester SMALLINT nullable | PK period_id; UNIQUE period_kind+start_date; calendário coerente; fim exclusivo; papel temporal fica no fato/indicador |
| dim_establishment | cnes_code CHAR(7) | PK cnes_code; somente identidade, preserva zeros à esquerda; atributos mutáveis no fato mensal, não na dimensão estática |
| dim_category | domain TEXT, source_id TEXT, code TEXT, version TEXT, label TEXT, valid_from DATE, valid_to DATE nullable | PK domain+source_id+code+version; domínios: bed_type, bed_specialty, facility_type, subfunction, funding, nature, modality, element, etc. |
| dim_source | source_id TEXT, agency TEXT, dataset_name TEXT, canonical_url TEXT, terms_status ENUM, attribution TEXT | PK source_id; não disponibilizar derivados publicamente até condições de uso verificadas |
| ingestion_run | run_id UUID, source_id TEXT, requested_partition TEXT, started_at TIMESTAMPTZ, ended_at TIMESTAMPTZ nullable, http_status SMALLINT nullable, outcome ENUM, row_counts JSON, code_version TEXT, error_code TEXT nullable | PK run_id; registra tentativas, inclusive falhas e no-op; logs sem PII/segredos |
| source_snapshot | snapshot_id UUID, source_id TEXT, logical_partition TEXT, sha256 CHAR(64), source_url TEXT, params JSON, acquired_at TIMESTAMPTZ, published_at TIMESTAMPTZ nullable, bytes BIGINT, schema_fingerprint TEXT, location TEXT, origin_run_id UUID | PK snapshot_id; UNIQUE source_id+logical_partition+sha256; não sobrescrever revisões; objeto só se permitido; hash do conteúdo real |
| quality_result | result_id UUID, snapshot_id UUID nullable, run_id UUID, rule_id TEXT, scope TEXT, status ENUM, count_failed BIGINT, details JSON | PK result_id; violação crítica impede promoção; detalhes redigidos |
| indicator_definition | indicator_id TEXT, method_version TEXT, title TEXT, formula TEXT, unit TEXT, period_kind TEXT, temporal_basis TEXT, territorial_role TEXT, aggregation_rule TEXT, category_domain TEXT nullable, missing_rule TEXT, approval_status TEXT | PK indicator_id+method_version; mudança de fórmula/escopo cria nova versão |
| release | release_id UUID, created_at TIMESTAMPTZ, code_version TEXT, schema_version TEXT, geo_version TEXT, status ENUM, approved_at TIMESTAMPTZ nullable, manifest_hash CHAR(64) | PK release_id; candidato validado não é automaticamente aprovado; release aprovado imutável |
| release_pointer | channel TEXT, release_id UUID | PK channel, FK release; ponteiro único de publicação; troca transacional |
| release_coverage | release_id UUID, indicator_id TEXT, method_version TEXT, period_id BIGINT, territory_scope TEXT, category_code TEXT, expected BIGINT, eligible BIGINT, valid BIGINT, missing BIGINT, suppressed BIGINT | PK release+indicador+versão+período+escopo+categoria; categorias sem recorte usam 'all'; 0 ≤ valid ≤ eligible ≤ expected; informar política de elegibilidade |

Território: município/UF/Brasil/DF/distrito com classificação explícita e códigos próprios para agregados. Não presumir que a malha de 2025 se aplica a 2024. Para o prefixo IBGE6, usar crosswalk oficial versionado com validade, nunca inventar dígito. Não somar DF duas vezes nem assumir equivalência fiscal do DF com municípios. Geometrias opcionais no piloto, mas obrigatórias para mapa público de um recorte.

### 3.2 Fatos Silver — mapeamento e granularidade

| Tabela | Grão/chave candidata (todas incluem snapshot_id) | Medidas e atributos essenciais |
|---|---|---|
| fact_population | territory_id + ano de referência + method + snapshot_id | population BIGINT, reference_date DATE, method (census/estimate/adjusted_census), source_status; positivo ou NULL motivado |
| fact_establishment_month | period_id + cnes_code + snapshot_id, território no registro | territory_id, registry_status, facility_type, management_type, legal_nature; ativo somente quando status homologado |
| fact_bed_month | period_id + territory_id + cnes_code + bed_type + bed_specialty + snapshot_id | existing_count INTEGER, sus_count INTEGER; ambos ≥0 e SUS ≤ existentes; conferir chave e categorias no país |
| fact_expenditure | territory_id + exercício/bimestre + função + subfunção + fonte + natureza + modalidade + elemento + fase + nível hierárquico + snapshot_id (provisório) | amount NUMERIC(24,2), accounting_stage, statement_status, is_subtotal, accumulation_basis, classification_version; separar folhas/total/RAP; esquema físico a homologar |
| fact_hospital_aggregate | territory_id + period_id + territorial_role + metric_code + snapshot_id | count_value BIGINT ou amount NUMERIC(24,2), status, temporal_basis=processing; métrica determina qual tipo válido; TabNet RD municipal agregado |
 
CNES estabelecimentos e leitos podem ter revisões, diferentes snapshots e mudanças territoriais. Não usar join apenas por CNES; competência e resolução temporal são obrigatórias e cardinalidade 1:1 (ou regra explicitamente validada). Não filtrar leitos por ativo sem homologação do cruzamento. A produção SIH por procedimento permanece em staging separado se usada; não substituir Internações por somatório de QUANTIDADE sem conciliação. Não ingerir microdados individuais de paciente. SIOPS: dinheiro em Decimal; valores negativos apenas sob regra contábil homologada, nunca convertidos automaticamente em zero.

### 3.3 Gold — um registro observável, versionado e rastreável

| Campo | Tipo físico sugerido | Regra |
|---|---|---|
| observation_id | BIGINT identity | PK, identificador interno |
| release_id | UUID | FK release |
| territory_id | BIGINT | FK dimensão versionada |
| period_id | BIGINT | FK período |
| indicator_id, method_version | TEXT, TEXT | FK composta para definição |
| territorial_role | TEXT | resident, service_location, declaring_entity, neutral; coerente com definição |
| category_code | TEXT | 'all' quando total; código homologado para composição I04 |
| value | NUMERIC(28,8) NULL | valor publicado; nulo para indisponível/suprimido/inválido; precisão de exibição separada |
| numerator, denominator | NUMERIC(28,8) NULL | componentes permitidos; taxas só se denominador positivo; não expor componentes suprimidos |
| value_status | TEXT | observed, missing, not_applicable, provisional, suppressed, invalid |
| reason_code | TEXT NULL | obrigatório se ausente, inválido, suprimido ou provisório |
| reference_date | DATE NULL | data efetiva quando aplicável, não substituir competência |
| coverage_scope_id | BIGINT NULL | referência à cobertura (ou chave composta de release_coverage) |
| calculated_at | TIMESTAMPTZ | execução da transformação |
| lineage_hash | CHAR(64) | hash de manifesto de evidência e regras |

UNIQUE(release_id,territory_id,period_id,indicator_id,method_version,territorial_role,category_code). Todos os campos dessa chave são NOT NULL. Uma única versão metodológica aprovada por indicador/escopo em cada release, salvo comparação explicitamente rotulada. Valores ausentes não são zero. Provisórios não são publicados no canal aprovado sem política expressa e rótulo. Em caso de supressão, value, numerator e denominator públicos devem ser NULL; ocultar totais/recortes complementares quando necessários. A tabela pública contém apenas observações autorizadas e estados de disponibilidade, não detalhes de quarentena.

**Linhagem N:N:** observation_lineage(observation_id, snapshot_id, input_role, source_partition, query_hash, transform_version, parameters_hash), PK composta por observação+snapshot+papel+partição. Um indicador derivado possui referências a todos os insumos; por exemplo I07 associa snapshot CNES (numerador) e IBGE (denominador), com grão e fórmula. Manter manifesto de release, hash de transformação/consulta versionada, parâmetros reproduzíveis, commits e versões de ambiente. Não armazenar hashes de dados sensíveis no frontend.

## 4. Catálogo de indicadores do MVP

As fórmulas preservam as propostas do Data Discovery; nenhuma pendência de homologação foi resolvida por decisão de arquitetura.

| ID | Nome | Grão Gold proposto | Definição e unidade | Estado |
|---|---|---|---|---|
| I01 | População residente | território/ano | P, pessoas; censo 2022 ou estimativa anual comparável | PoC parcial |
| I02 | Despesa municipal em saúde | ente/exercício | D, R$ nominal, liquidada função 10 todas as fontes, acumulado do 6º bimestre | Pendente |
| I03 | Despesa por habitante | ente/ano | D/P, R$/residente | Pendente |
| I04 | Composição do gasto | ente/ano/subfunção | 100 × D_sub/D, % | Pendente |
| I05 | Estabelecimentos ativos | local/ano | COUNT DISTINCT CNES ativo em dezembro; total, não necessariamente SUS | Pendente |
| I06 | Leitos SUS cadastrados | local/ano | L = soma de QTDE_SUS nas classes homologadas em dezembro | PoC experimental |
| I07 | Leitos SUS por mil moradores | local/ano | 1000 × L/P; oferta localizada dividida por população residente | PoC experimental |
| I08 | Internações SUS | residência/ano | I = soma da medida Internações RD por competência de processamento; não pessoas únicas | Pendente |
| I09 | Taxa de internações | residência/ano | 1000 × I/P | Pendente |
| I10 | Valor aprovado produção hospitalar | ocorrência/ano | soma Valor total RD aprovado, R$ nominal; não custo assistencial | Pendente |

Meses podem ser disponibilizados separadamente quando houver definição versionada e homologação correspondente. Estoques não se somam no tempo; usar dezembro ou marcar ausência. SIOPS 6º bimestre acumulado não é soma dos 6 acumulados. SIH anual exige 12 competências válidas e regra de maturação. I04 deve fechar com total e residual explicitado; D=0 não produz percentuais. Rankings devem usar população, território, período e versão comparáveis; não inferir desempenho/qualidade do SUS. Agregados UF/Brasil iniciam como soma de municípios cobertos (e não total automaticamente completo), com DF/territórios especiais tratados por regra aprovada; taxas usam soma dos numeradores dividida pela soma dos respectivos denominadores sobre a MESMA interseção válida de territórios. Antes disso não publicar valores nacionais definitivos. Não inferir deflação, causalidade, ocupação ou disponibilidade de leitos em tempo real.

## 5. Modelo físico e contratos das camadas

### Bronze — armazenamento de objetos

Layout lógico local ou S3: bronze/source_id=.../partition=.../sha256=.../original.ext; manifesto ao lado. Arquivos permitidos são content-addressed, metadados incluem licença, competência, bytes, data de coleta e hash. Retenção e revisão privacidade/licença antes de persistir. Download limitado por tamanho, timeout e número de tentativas; ZIP com limite de expansão e caminho validado. Não baixar ZIPs nacionais grandes no piloto, conforme Data Discovery. Quando a origem é API, preservar parâmetros e resposta agregada elegível.

### Silver — Parquet + DuckDB

silver/table=.../year=YYYY/[month=MM]/snapshot_id=.../*.parquet. Tipos Arrow/Parquet estáveis com schema_version; particionar por período/snapshot, não criar um arquivo por cidade. Decimal para dinheiro, strings para códigos, nulos explícitos. Validação de PK/FK por SQL/dbt e checagens Python antes de promover. Quarentena separada sem acesso público. Processamento particionado; não carregar todo o histórico em RAM. Dataset completo só para benchmark depois da homologação.

### Gold — dbt + serving PostgreSQL

Modelos dbt staging/intermediate/marts em DuckDB produzem Parquet semântico; carregador explícito publica a mesma release em PostgreSQL. Uma única fonte de verdade para fórmula (modelo dbt versionado + catálogo); API não reimplementa fórmula. DB schemas proposed serving e internal_metadata; papéis separados loader_writer, api_reader, agent_reader. Agente só acessa views/funções autorizadas via API determinística. Publicação em staging isolado, checagem e troca de ponteiro transacional. Indices iniciais: UNIQUE do grão Gold; (release_id,territory_id,indicator_id,period_id) para perfil e séries; (release_id,indicator_id,period_id,territorial_role,category_code,territory_id) para mapa/comparações; GiST geom para operações espaciais quando necessárias. Não particionar PostgreSQL inicialmente; medir EXPLAIN ANALYZE, tamanho e latência antes de adicionar índices ou partições. Não assumir PostGIS necessário para servir simples tiles estáticos; manter geometria versionada.

## 6. Exemplo vertical — piloto 2024

O Data Discovery tem uma amostra experimental privada de dois municípios. Para evitar redistribuir resultados não homologados, este repositório não inclui seus valores. O pipeline deve associar a população e os leitos de dezembro, calcular a taxa com Decimal, guardar hashes e bloquear publicação até conciliação oficial.

## 7. Qualidade, casos extremos e política de release

| Regra | Critério | Ação |
|---|---|---|
| Q01 schema e chaves | colunas essenciais e tipos válidos; códigos resolvidos sem ambiguidade | bloquear partição; registrar erro |
| Q02 unicidade | 0 duplicatas no grão aprovado; colisão identificada antes de agregação | quarentena; nenhuma deduplicação cega |
| Q03 domínio | contagens inteiras não negativas, SUS ≤ existente, população >0, centavos válidos | bloquear; exceção contábil requer regra |
| Q04 tempo | competência correta, 12 meses para SIH anual, CNES dezembro, SIOPS acumulado correto | não publicar ano incompleto como completo |
| Q05 cobertura | ≥95% das combinações válidas esperadas por indicador/ano/escopo, universo temporal e elegibilidade explícitos | publicar escopo menor aprovado ou bloquear |
| Q06 reconciliação | contagem exata; moeda até R$0,01 se mesma definição/revisão, ou divergência explicada e aprovada | bloquear indicador |
| Q07 comparabilidade | método, papel, tempo e denominador compatíveis | rejeitar comparação |
| Q08 composição | folhas exclusivas + residual conciliam total; não unir subtotais com folhas | bloquear |
| Q09 privacidade | não expor PII; revisão de células pequenas e inferência por diferença | bloqueio crítico |
| Q10 linhagem | 100% de observações com fontes, versões, unidade e origem dos componentes | bloquear |
| Q11 resiliência | HTTP 503/timeout, download interrompido ou schema inválido não alteram último release | retry limitado, log, rollback |
| Q12 retificação | detectar hash alterado na mesma partição; reprocessar dependências sem duplicar | novo snapshot e release candidato |

Testes obrigatórios: município novo/emancipado ou código desconhecido; alteração de limites; zeros à esquerda; prefixo IBGE6 ambíguo; competência repetida; CNES transferido de cidade; leitos sem estabelecimento; município sem linhas (missing, não zero); soma de estoques proibida; duplicata com valores divergentes; população ausente 2023; denominador zero; valores monetários negativos/rótulos subtotais; bimestres incompletos; SIH residência versus ocorrência; revisão de competência antiga; supressão por diferenciação; cache com release antigo; processamento parcial e falha de promoção; execução repetida sem duplicatas; validação de FK e manifestos; rollback do ponteiro; recusa do agente diante de indicador não aprovado. Cobertura deve distinguir universo esperado, elegível, válido, ausente e suprimido; presença de linha CNES não comprova completude. Limite de 10 internações para células pequenas foi apenas sugerido no Data Discovery, não aprovado; definir política com revisão especializada e supressão complementar antes de publicar.

## 8. Atualização incremental e versionamento

- Agendador Dagster verifica fontes conforme periodicidade. ETag/Last-Modified são pistas; quando ausentes ou não confiáveis, comparar conteúdo/hash conforme estratégia e orçamento. Revisitar períodos antigos com janela por fonte e auditoria periódica, em vez de assumir imutabilidade.
- Se partição não mudou, no-op registrado. Se mudou, nova versão imutável. Chave de idempotência: origem+partição+hash; retry não cria novo snapshot idêntico.
- DAG: território → população e CNES/SIOPS/SIH → indicadores dependentes → qualidade/cobertura → candidato → publicação. Correção de população invalida taxas dependentes do território/ano. Revisão de geometria/crosswalk pode alterar todos os indicadores relacionados; não fazer join cruzado silencioso.
- Publicação: construir candidato isolado; validar manifestos e contagens; aprovação explícita no MVP; em uma transação PostgreSQL trocar current_release somente após todas as dependências válidas. A versão anterior permanece utilizável. API e cache recebem release_id para manter coerência em comparações e compartilhamentos. Se falhar, ponteiro permanece anterior. Retenção de snapshots compatível com condições de uso, privacidade e espaço local.

## 9. ADRs e decisões em aberto

| ADR | Decisão proposta | Alternativa e tradeoff |
|---|---|---|
| DM-01 | Fatos por fonte + dimensões conformadas + mart longo de indicadores | Tabela ampla única: simples no protótipo, porém mistura grãos, schemas e ausências; rejeitada |
| DM-02 | Identidade territorial versionada e crosswalk temporal | Código IBGE atual como PK: fácil, mas rompe séries históricas; rejeitada |
| DM-03 | Releases imutáveis com ponteiro atômico | UPSERT direto: menos armazenamento, porém perde histórico e pode publicar mistura de versões |
| DM-04 | DuckDB/Parquet para transformação, PostgreSQL para serving | Só PostgreSQL: reduz ferramentas, mas dificulta preservação dos arquivos originais e processamento de cargas maiores; reavaliar após piloto |
| DM-05 | Agente somente sobre mart autorizado | Text-to-SQL livre sobre fatos: flexível, porém aumenta risco metodológico, privacidade e custo |
| DM-06 | 2024 primeiro; preservar lacuna de 2023 | Censo ajustado TCU como estimativa anual automática: rejeitado por diferença conceitual |

Pendências bloqueantes: fontes e licença por produto; universo histórico; IBGE 2023 (não imputar); método CNES/ativo/SUS e conciliação; SIOPS estágio/liquidada/hierarquia/DF; SIH medidas/papel/maturação; política de supressão; cobertura nacional. Revisar escopo do PRD para portfólio (métricas de audiência não são objetivos centrais), sem relaxar qualidade e privacidade. Não trocar objetivos de marketing por evidência técnica.

## 10. Backlog e aceite antes de codificar/lançar

1. Confirmar grão e contratos de I01/I06/I07, território 2024, esquema/parsers e dados permitidos. Aceite: decisões registradas, fonte e recorte explícitos.
2. Implementar dimensão/crosswalk e período, fixtures/negativos, ingestão de duas fontes. Aceite: resolve GO/MG sem arbitrariedade, suporta mudança e no-op.
3. Implementar dbt Silver/Gold e testes de qualidade; conciliar CNES/IBGE com registros oficiais. Aceite: proveniência dos valores e métricas de cobertura por indicador, testes verdes, resultado independente reconciliado.
4. Implementar loader PostgreSQL, release/pointer, migrations, views e roles; testar falha/rollback e idempotência. Aceite: nenhum dado candidato visível antes da promoção.
5. Implementar API de perfil/indicador/comparação e teste de contrato; primeiro dashboard, depois agente com 100% de rastreabilidade factual no benchmark. Aceite: resposta e gráfico coerentes com release e metodologia.
6. Expandir nacional e SIOPS/SIH (sem fingir cobertura): só após homologação de cada grão; medir bytes, tempo, RAM, latência, cobertura, custo.
7. Consolidar System Design e API Design; abrir issues de implementação. Não contratar infra para concluir modelagem.

## 11. Referências internas e limites

- 360SUS_PRD_v0.1.md: requisitos, fórmulas provisórias e gate.
- Data_Discovery_360SUS_v0.1.md: inventário, campos, evidência, proposta lógica, 12 regras e decisões em aberto.
- Relatorio_Testes_360SUS_v0.1.md: 11/11 testes anteriores; CNES dezembro 2024 (51.427 linhas nacionais, 8.207 GO/MG válidas), sem reconciliação externa; SIOPS/SIH não homologados.
- Catálogos de origem: https://dadosabertos.saude.gov.br/ ; https://sidra.ibge.gov.br/ ; https://portalfns.saude.gov.br/siops/siops-downloads/

Não foram executadas novas consultas, benchmarks, migrations, SQL DDL ou testes de integração neste trabalho. O modelo físico é uma especificação de tipos, chaves, constraints e índices, não um schema implantado. Chaves de SIOPS e recortes SIH/CNES são hipóteses dependentes da homologação. O documento deve ser aprovado e revisado antes da implementação; a homologação das fontes continua tarefa separada.
