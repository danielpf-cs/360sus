# 360SUS — System Design v0.1

Status: baseline proposta para implementação local, não homologação. Data: 2026-12-25.

## Escopo e decisões
Projeto de portfólio de Engenharia de Dados e IA, poucos usuários, cobertura nacional desejada dos dados e histórico 2022–2025. Primeiro recorte: Goiânia/Uberlândia, 2024, IBGE + CNES (I01/I06/I07). SIOPS, SIH e demais indicadores entram após homologação. Não publicar dados provisórios como aprovados; 2023 permanece lacuna se a estimativa anual não existir.

- Batch incremental por partição, revisões por hash, no-op idempotente, retentativas com backoff; preservar último release aprovado em falha.
- Bronze: originais elegíveis, checksum, licença, manifesto; Silver: fatos separados por fonte, território/tempo versionados, validação e quarentena; Gold: observações e linhagem imutáveis.
- Stack alvo: Python + Polars, DuckDB + dbt Core, Parquet, Dagster, PostgreSQL/PostGIS, FastAPI, Next.js/TypeScript, MapLibre, Docker Compose, GitHub Actions. AWS/S3 só quando deploy justificar. Sem Spark, Kubernetes, microsserviços ou Redis antes de evidência.
- API /v1 somente sobre release aprovado; valores decimais, zeros e ausências distintos. Agente beta limitado a ferramentas determinísticas e RAG metodológico, sem SQL livre ou microdados.
- Orçamento de desenvolvimento local: R$ 0 de hospedagem. Deploy futuro enxuto, meta operacional R$ 5–120/mês (não cotação); IA R$ 5–20/mês com limite real. Medir carga inicial 5 req/s, latência p95 simples <=500ms e analítica <=2s; sem prometer SLA.
- Cobertura >=95% por indicador/território elegível, rastreabilidade 100%, conciliação independente, privacidade e licença aprovadas antes de publicação.

## Primeira entrega (M0)
Amostras minimizadas do Data Discovery entram como arquivos locais, não são redistribuídas no Git. CLI valida esquema e grão, agrega leitos por município, calcula taxa Decimal e grava candidato imutável com hashes dos arquivos de entrada. Usa Python stdlib enquanto as dependências analíticas não estão disponíveis; formato JSON é artefato intermediário de M0, não substituto do Parquet/dbt. API mínima expõe ausência de release aprovado; candidata não está exposta. CI executa testes sintéticos. Não há novo download de dados, banco, frontend ou agente.

## Próximos marcos
M1: conectores IBGE/CNES, crosswalk temporal nacional, revisão de licenças, Parquet/Polars/DuckDB e conciliação. M2: dbt + PostgreSQL, release transacional, API e testes de integração. M3: Next.js e comparação. M4: SIOPS/SIH homologados e cobertura nacional. M5: agente, avaliação congelada e demo.
Referências internas: PRD v0.1, Data Discovery v0.1, Data Modeling v0.1, API Design v0.1, OpenAPI v0.1.
