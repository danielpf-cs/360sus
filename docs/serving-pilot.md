# M2.1 — Serving PostgreSQL/PostGIS

## Objetivo

Gold Parquet continua sendo a fonte de cálculo semântico. PostgreSQL recebe o candidato consolidado para consultas relacionais e futuras releases; não recalcula indicadores. PostGIS prepara armazenamento e índice espacial para geometrias que serão homologadas depois. Não existem polígonos municipais neste marco.

## Armazenamento e isolamento

- internal_metadata.candidates: manifesto e hash da Gold, ID content-addressed, data de carga.
- candidate_observations: grão completo, Decimal NUMERIC(28,8), estados provisional/missing.
- candidate_lineage: chaves e hashes por papel de insumo, FK para observação.
- candidate_coverage: esperado, elegível, provisório, ausente e aprovado (zero).
- serving.releases e approved_observations: estrutura distinta para um fluxo futuro de aprovação, sem registros criados nesta etapa. current_release é ponteiro singleton, ainda vazio.
- serving.public_releases e current_observations: views restritas à leitura pública futura.
- Migration 002a adds nullable `reference_date date`, omitted from the original approved-observation table but required by the API view. Migration 003 adds the remaining release/observation API fields and `serving.public_observations`, an approved-only view for the read-only API role. It does not promote data or grant the API access to candidate tables. Migration 003's SQL and checksum are unchanged.
- internal_metadata.territory_geometry: opcional com PostGIS, versão + IBGE7, MultiPolygon SRID 4674 (SIRGAS 2000), índice GiST e checks de validade. Nenhuma concessão pública.

As migrations SQL têm checksum e registro de aplicação; o lock transacional evita corrida durante a migração. O loader assume a role NOLOGIN sus360_loader_writer somente dentro da transação, com SELECT/INSERT nas quatro tabelas privadas, sem UPDATE/DELETE ou acesso ao schema serving. sus360_api_reader tem acesso exclusivamente às duas views públicas, sem leitura de candidatos ou dos metadados internos. Use um DB dedicado, execute migrations com proprietário e, no futuro, crie logins separados com a membresia mínima. Não utilize DSN do proprietário na API em produção. O ambiente local é de desenvolvimento, não um provisionamento de segurança de produção.

## Execução local

A imagem PostGIS 16/3.7 fornece PostgreSQL e extensão espacial. O Compose publica apenas 127.0.0.1:5433 e persiste dados em volume nomeado.

```bash
pip install -e '.[test,gold,orchestration]'
export SUS360_POSTGRES_PASSWORD="$(openssl rand -hex 24)"
docker compose up -d --wait postgres
export SUS360_DATABASE_URL="postgresql://postgres:${SUS360_POSTGRES_PASSWORD}@127.0.0.1:5433/sus360"
sus360-serving migrate --postgis
sus360-serving load --gold-bundle .local/gold/ID_DO_BUNDLE
```

Gere a senha somente na primeira criação; guarde-a de forma segura para conexões futuras. Se já existir um volume, reutilize a senha original. Nunca versionar DSN/senha. Alternativa: use uma instância PostgreSQL dedicada existente e configure SUS360_DATABASE_URL; sem extensão, `migrate` sem --postgis aplica apenas o schema relacional. A carga recebe caminho explícito, valida identidade, hash dos arquivos, schema, contagens, grão, cobertura e linhagem. Em seguida, insere tudo em uma única transação e compara os dados tipados persistidos com os Parquet. Repetições idênticas resultam known_candidate; conflitos bloqueiam sem sobrescrever. Erros de restrição revertem toda a carga; o último candidato permanece.

## Testes

A CI usa serviço PostGIS descartável, extras instalados juntos, fixtures sintéticas e testes de permissões, rollback, idempotência e geometria. Para testar em outro ambiente, SUS360_TEST_DSN deve apontar para um banco dedicado vazio; os testes recusam schemas pré-existentes e não apagam tabelas. SUS360_TEST_POSTGIS=1 habilita o teste espacial. O banco de teste não deve ser o banco de desenvolvimento.

## Limites

A API continua exatamente com o comportamento M0: sem release aprovado ou indicadores públicos. Não há procedimento de aprovação/promoção nem integração automática Dagster → PostgreSQL (carga manual explícita), processamento espacial, mapa, reconciliação externa ou geometrias oficiais. O Compose não é um deploy AWS, e as credenciais/roles reais de produção serão provisionadas separadamente. O teste local relacional usa PostgreSQL 16; PostGIS/Compose precisam ser verificados no ambiente com Docker ou pela CI.

M2.2 implementa o runtime read-only de releases aprovados e observações anuais. Consulte [API runtime M2.2](api-runtime-m2.2.md) para limites de contrato, setup, testes e benchmark. Nenhuma rota pode consultar os candidatos privados.
