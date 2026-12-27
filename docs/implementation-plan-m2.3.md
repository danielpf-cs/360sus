# 360SUS — M2.3: Aprovação transacional e catálogo versionado

**Base Git:** `7c96bbe` (`fix(api): finalize M2.2 serving reliability and integration tests`)
**Branch:** `feat/m0-pilot-foundation`
**Estado desta entrega:** implementação revisada; validação PostgreSQL/PostGIS bloqueada pelo sandbox local; sem promoção de dados reais.

## O que foi herdado

O checkout continha mudanças não commitadas do OpenCode em `src/sus360/approval.py`, migration `004_approval_and_catalog.sql`, integração do comando `sus360-serving approve`, catálogo HTTP e testes em `tests/test_approval.py`. O plano já descrevia locks, aprovação explícita, catálogo externo e verificação adversarial. Também havia alterações nos arquivos existentes da API, serviços, repositório, schemas e serving. Nenhuma delas foi descartada. Os arquivos `360sus-code-review-M2.2*.md` e `docs-backup-1798242140/` são artefatos preexistentes preservados.

## Arquitetura e fluxo

`load` continua gravando somente candidato privado. A aprovação é uma ação separada e explícita:

```bash
sus360-serving approve \
  --candidate-id <sha256> \
  --approval-evidence 'Referência verificável da homologação' \
  --catalog-metadata catalog.json \
  --approver 'identificação'
```

O JSON de catálogo é fornecido pelo operador. A aplicação não cria nomes, licenças, definições homologadas ou snapshots. A validação exige territórios cobrindo as observações, definições aprovadas compatíveis, snapshots que correspondam integralmente à linhagem e cobertura conforme o gate do piloto. Valores provisórios elegíveis são materializados como `observed`; ausências permanecem nulas e não viram zero.

Um snapshot que possa ser associado à linhagem ou que apareça como `latest_approved_snapshot` só pode vir de fonte com `terms_status="approved"`. Fontes `pending`/`restricted` podem ficar no catálogo como metadado, mas sem snapshot publicado. Na transição provisional → observed, `EXTERNAL_RECONCILIATION_PENDING` é removido do dado público; a linha original e o estado ficam no candidato privado. Ausências mantêm `INPUT_MISSING` e valor nulo.

O aprovador obtém `pg_advisory_xact_lock` e executa validação, criação do release, observações, dimensões, cobertura, auditoria e troca do singleton `current_release` numa transação. O ponteiro é atualizado no final. Erros revertem essa transação; a rejeição pode ser registrada numa transação curta separada. Constraints e chaves únicas protegem identidade e uma aprovação por candidato. Repetição com hashes iguais retorna o release existente; conteúdo divergente é conflito. Releases e dimensões são escopados por `release_id`, preservando histórico.

A migration nova é aditiva e relacional: `004_approval_and_catalog.sql`. As migrations registradas `001`–`003` não foram editadas. O loader continua sem escrita no schema `serving`; API permanece read-only e recebe apenas grants de views públicas. A role `sus360_release_approver` não recebe `UPDATE`/`DELETE` de candidatos nem grants de owner. O CLI sanitiza erros SQL.

## Catálogo e HTTP

O catálogo armazenado por release contém territórios e vigências, definições e status de aprovação, fontes e licença opcional, snapshots, cobertura e observações com UUID determinístico. A identidade é derivada do release e do grão completo da observação. Não foi adicionada rota separada para snapshots ou cobertura porque não faz parte da lista de rotas solicitada.

Rotas adicionadas: `GET /v1/territories`, `GET /v1/territories/{territory_id}`, `GET /v1/indicators`, `GET /v1/indicators/{indicator_id}`, `GET /v1/sources` e detalhe `GET /v1/observations/{observation_id}`. Todas exigem `release_id`. Listagens usam limite e cursor assinado já existente. Consultas são parametrizadas e permanecem dentro do release pedido. Os contratos M2.2 foram preservados.

Para I01, I06 e I07 em `pilot-gold-v1`, unidade, fórmula, período, base temporal, papel territorial e agregação precisam corresponder ao contrato Gold do piloto. O aprovador compara o mapa completo de 18 hashes de `gold.project_hashes`, incluindo configuração, staging, intermediários, marts, macros e testes. O candidate ID e o manifesto content-addressed vinculam esse mapa ao bundle. Nenhum arquivo do projeto dbt fica fora do pin. A política é deliberadamente estrita: qualquer mudança no projeto dbt, mesmo não semântica, não pode continuar sendo chamada `pilot-gold-v1`; ela exige revisão e uma nova identidade metodológica suportada. Alterar título, descrição ou limitações no catálogo externo não muda o método. Fórmula/escopo diferente precisa de versão e candidato produzidos por esse método; não se rotula valor já calculado com uma definição incompatível.

Em `GET /v1/observations`, versão explicitamente não aprovada retorna 409; versão desconhecida num release com catálogo retorna 404 `INDICATOR_METHOD_VERSION_NOT_FOUND`. Sem filtro, há dados quando existe definição aprovada para o indicador. Releases M2.2 sem catálogo mantêm a resolução anterior por observações aprovadas.

A hierarquia territorial rejeita ciclos, exige que a validade do pai cubra a do filho e valida a relação município → estado suportada pelo piloto. A migration não presume hierarquias de DF/distritos que não estejam homologadas.

Na revisão foi corrigido um defeito de contrato: a consulta de fontes retornava `license`, mas o schema estrito `Source` não declarava esse campo; agora licença é nullable no response model. Foi incluído teste unitário discriminante para essa resposta.

## Concorrência, permissões e limites

Os testes adicionados pelo OpenCode cobrem aprovação concorrente, idempotência/conflito, rollback em pontos injetados, ponteiro anterior visível antes do commit, isolamento entre releases, grants por papel, HTTP, migração e checksums. Eles foram inspecionados; os testes de integração ainda precisam ser executados num PostgreSQL descartável. Os testes pulados não contam como aprovados.

O lock global serializa aprovações entre candidatos. Isso favorece uma implementação pequena e torna explícita a troca do ponteiro único; reduz throughput de aprovações concorrentes, mas não afeta consultas da API. A role aprovadora tem INSERT nas tabelas de serving e UPDATE no ponteiro, portanto o executável e a credencial do aprovador continuam uma fronteira de confiança operacional. A migration não cria logins: a implantação deve provisionar logins separados e conceder memberships mínimas.

## Validação executada e bloqueada

Antes das correções, a nova suíte de regressão falhou nos caminhos de CR23-01, CR23-02, CR23-03, CR23-04, CR23-05 e CR23-08. O CLI foi reproduzido diretamente: `migrate` com DSN inválido levantou `UnboundLocalError` e mostrou traceback. CR23-06 e CR23-07 dependem de PostgreSQL; seus testes discriminantes foram adicionados, mas não podem ser executados sem banco descartável.

Depois das correções: 13 testes da nova suíte de regressões passaram; os 5 testes unitários de catálogo passaram; compilação Python e `pip check` passaram; OpenAPI estrutural lista os seis paths M2.3. A execução ampla local, excluindo explicitamente o teste TestClient que fica bloqueado neste ambiente, terminou com 163 testes selecionados, 136 executados com sucesso, 27 pulados por guardas de integração, 0 falhas. O teste TestClient isolado não terminou; portanto não é contado como aprovado. Testes pulados não são evidência positiva.

A integração PostgreSQL, upgrade legado, migração PostGIS e PostgreSQL puro, permissões SQL e concorrência/rollback não foram executados. O Podman já falhou nesta sessão ao configurar `/run/user/1000/libpod` como somente leitura; não tentei Docker nem repeti chamadas ao daemon. O benchmark M2.3 depende do gate integrado e permanece sem medições.

### Comandos para Fedora (Podman rootless)

Estes comandos iniciam instâncias novas, identificadas e sem volume persistente. Não usam Compose, o container `postgres` do projeto, a porta 5433 nem `sus360_pgdata`. Pare cada instância após sua execução. Execute tudo apenas quando os nomes/portas abaixo estiverem livres.

```bash
set -euo pipefail
cd ~/Projetos/360sus
. .venv/bin/activate
export SUS360_M23_PG_PASSWORD="$(openssl rand -hex 24)"
podman run --detach --rm --name sus360-m23-postgis \
  -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD="$SUS360_M23_PG_PASSWORD" \
  -e POSTGRES_DB=postgres -p 127.0.0.1:5435:5432 \
  docker.io/postgis/postgis:16-3.7
cleanup() { podman stop sus360-m23-postgis >/dev/null 2>&1 || true; }
trap cleanup EXIT
ready=0
for attempt in $(seq 1 30); do
  if podman exec sus360-m23-postgis pg_isready -U postgres -d postgres >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
if [ "$ready" -ne 1 ]; then podman logs sus360-m23-postgis; exit 1; fi
export SUS360_TEST_DSN="postgresql://postgres:${SUS360_M23_PG_PASSWORD}@127.0.0.1:5435/postgres"
export SUS360_TEST_APPROVAL_DSN="$SUS360_TEST_DSN"
export SUS360_TEST_POSTGIS=1
python -m unittest discover -s tests -b -v
export SUS360_DATABASE_URL="$SUS360_TEST_DSN"
sus360-serving migrate --postgis
```

Para PostgreSQL sem PostGIS, use outra instância efêmera em outra porta. Não rode simultaneamente com o primeiro bloco:

```bash
set -euo pipefail
cd ~/Projetos/360sus
. .venv/bin/activate
export SUS360_M23_PG_PASSWORD="$(openssl rand -hex 24)"
podman run --detach --rm --name sus360-m23-postgres \
  -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD="$SUS360_M23_PG_PASSWORD" \
  -e POSTGRES_DB=postgres -p 127.0.0.1:5436:5432 \
  docker.io/library/postgres:16-alpine
cleanup() { podman stop sus360-m23-postgres >/dev/null 2>&1 || true; }
trap cleanup EXIT
ready=0
for attempt in $(seq 1 30); do
  if podman exec sus360-m23-postgres pg_isready -U postgres -d postgres >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
if [ "$ready" -ne 1 ]; then podman logs sus360-m23-postgres; exit 1; fi
export SUS360_TEST_DSN="postgresql://postgres:${SUS360_M23_PG_PASSWORD}@127.0.0.1:5436/postgres"
export SUS360_TEST_APPROVAL_DSN="$SUS360_TEST_DSN"
unset SUS360_TEST_POSTGIS
python -m unittest discover -s tests -b -v
export SUS360_DATABASE_URL="$SUS360_TEST_DSN"
sus360-serving migrate
```

Em cada bloco, `SUS360_TEST_APPROVAL_DSN` é explicitamente apontado para o mesmo servidor efêmero; uma variável herdada não redireciona os testes. `set -euo pipefail`, prontidão limitada a 30 segundos e `trap` interrompem e limpam a execução se o container falhar. Os testes de integração criam e removem bancos com nomes próprios no servidor apontado por `SUS360_TEST_DSN`. O teste de upgrade aplica `001`–`003`, grava releases sintéticos completos e incompletos e só então aplica a migration 004. O release legado incompleto continua armazenado com os campos ausentes e a API continua fail-closed. A constraint de completude se aplica aos novos releases que carregam hash de evidência de aprovação. Os comandos `migrate` usam exclusivamente os mesmos servidores efêmeros acima. Não aponte essas variáveis para qualquer instância persistente. O teste de checksums verifica as migrations registradas; `001`–`003` permanecem byte a byte inalteradas. A migration 004 era nova e não rastreada ao iniciar a revisão v2; sua definição foi corrigida antes da primeira execução de migração nesta sessão.

### Benchmark HTTP M2.3

O harness reproduzível está em `scripts/benchmark_m23_api.py`. Ele aceita somente um DSN administrativo apontado ao banco `postgres` de uma instância descartável, cria um banco com nome exclusivo, aplica as migrations sem PostGIS, cria uma fixture sintética usando os mesmos construtores da suíte de aprovação, aprova somente essa fixture e sobe a API em Uvicorn local. Ao terminar, encerra o servidor e remove o banco e os logins efêmeros. Os seis caminhos são medidos por HTTP real em loopback. A taxa de transferência é calculada por endpoint como requisições concluídas divididas pelo tempo de parede daquela rodada; erros de transporte e HTTP 4xx/5xx entram no numerador.

No Fedora, inicie uma instância PostgreSQL sem volume persistente e execute o benchmark nela:

```bash
set -euo pipefail
cd ~/Projetos/360sus
source .venv/bin/activate
export SUS360_M23_BENCH_PASSWORD="$(openssl rand -hex 24)"
podman run --detach --rm --name sus360-m23-benchmark \
  -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD="$SUS360_M23_BENCH_PASSWORD" \
  -e POSTGRES_DB=postgres -p 127.0.0.1:5437:5432 \
  docker.io/library/postgres:16-alpine
cleanup() { podman stop sus360-m23-benchmark >/dev/null 2>&1 || true; }
trap cleanup EXIT
ready=0
for attempt in $(seq 1 30); do
  if podman exec sus360-m23-benchmark pg_isready -U postgres -d postgres >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
if [ "$ready" -ne 1 ]; then podman logs sus360-m23-benchmark; exit 1; fi
export SUS360_BENCH_ADMIN_DSN="postgresql://postgres:${SUS360_M23_BENCH_PASSWORD}@127.0.0.1:5437/postgres"
python scripts/benchmark_m23_api.py \
  --requests 200 --warmup 20 --concurrency 4 \
  --output "$HOME/Downloads/360sus-M2.3-benchmark-results.json"
unset SUS360_BENCH_ADMIN_DSN
```

Para a entrega v3, o log `360sus-M2.3-test-results-v3-local-20261226-190810.log` registra 165 testes concluídos em cada perfil PostgreSQL, com um teste PostGIS pulado no perfil sem extensão, além de `pip check`, compilação e higiene do diff sem falhas. Para o benchmark, foi iniciada uma instância PostgreSQL 16.16 sem volume, e o harness criou e removeu seu próprio banco `sus360_m23_bench_<sufixo>`. As condições medidas foram Python 3.14.10, 4 workers, 20 aquecimentos e 200 chamadas medidas por endpoint (1.200 chamadas no total), HTTP por loopback. A fixture continha 4 territórios, 3 indicadores aprovados, 2 fontes e 6 observações sintéticas. Não há comparação com M2.2, pois não foi repetido um experimento de referência equivalente.

| Endpoint | P50 ms | P95 ms | P99 ms | Média ms | Throughput req/s | Erros |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `GET /v1/territories` | 2.710 | 3.575 | 3.912 | 2.766 | 1422.918 | 0/200 (0%) |
| `GET /v1/territories/{territory_id}` | 2.490 | 3.302 | 3.591 | 2.521 | 1538.484 | 0/200 (0%) |
| `GET /v1/indicators` | 2.967 | 4.514 | 5.257 | 3.156 | 1245.943 | 0/200 (0%) |
| `GET /v1/indicators/{indicator_id}` | 2.767 | 3.835 | 4.799 | 2.900 | 1358.282 | 0/200 (0%) |
| `GET /v1/sources` | 2.697 | 3.568 | 4.214 | 2.785 | 1417.847 | 0/200 (0%) |
| `GET /v1/observations/{observation_id}` | 2.724 | 3.467 | 3.768 | 2.750 | 1435.778 | 0/200 (0%) |

Esses números descrevem somente esta fixture pequena, processo local e condições desta execução. Não estimam capacidade de produção nem eliminam variação do host. O JSON integral com tempos, contagens HTTP, ambiente e IDs da fixture está em `360sus-M2.3-benchmark-results.json` no diretório Downloads da execução.

## Veredito

**NO-GO para homologar ou promover release nesta entrega.** O código ainda precisa da validação integrada em PostgreSQL/PostGIS descartável e dos checks finais. Nenhum release real foi criado. As pendências são validação ambiental e benchmark pós-validação, não uma autorização para ignorar esses gates.
