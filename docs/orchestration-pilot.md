# M1.5 — Orquestração local Dagster

## Escopo

Um job de assets, sem novos serviços remotos, orquestra o piloto existente:

```mermaid
flowchart TD
  I[bronze_ibge] --> S[silver_bundle]
  C[bronze_cnes] --> S
  S --> G[gold_bundle]
```

O job pilot_batch usa executor in-process e IO manager em memória exclusivamente para os pequenos identificadores e envelopes de execução. Os artefatos reais continuam nos diretórios content-addressed Bronze, Silver e Gold. O estado e eventos do Dagster são persistidos em DAGSTER_HOME (por padrão .local/dagster na CLI); a UI e o daemon são iniciados separadamente. Não há publicação, serving ou deploy.

## Configuração

Instalar tudo junto com `pip install -e '.[test,gold,orchestration]'` e verificar `python -m pip check`. A faixa protobuf 6.x evita conflito com o dbt; o resolver seleciona versão compatível de grpcio-health-checking. Python 3.12 é o ambiente da CI.

- Refresh: `sus360-batch --refresh`, consulta IBGE 2022–2025 e CNES 2024. O conector HTTP já aplica até três tentativas limitadas e backoff para falhas transitórias; não repetimos automaticamente erros de dados.
- Replay: `sus360-batch --replay UUID_IBGE UUID_CNES`, usa recibos explícitos bem-sucedidos, sem nova coleta. A Silver valida hashes e formatos, não apenas os IDs. O mesmo conteúdo origina o mesmo bundle para ambiente e regras iguais.
- Os quatro assets sempre executam no mesmo job. Cada saída do Bronze inclui ID de recibo e ID de execução Dagster; a Silver recebe exatamente esses dois recibos, nunca busca --latest silenciosamente. Gold recebe o ID do bundle Silver daquela execução. Reexecução parcial usando saídas antigas é bloqueada; execute o job completo novamente.
- Erro de aquisição impede materialização Bronze da fonte; a outra fonte pode concluir. Silver e Gold dependem do sucesso dos pais. Erro Silver bloqueia Gold; erro dbt bloqueia o candidato Gold. Snapshots de aquisições parciais e candidatos anteriores são preservados. Os logs expõem IDs, partições falhas, contagens, resultado new_bundle/known_bundle, e testes, sem payloads.

## UI e schedule

Da raiz do projeto:

```bash
mkdir -p .local/dagster
export DAGSTER_HOME="$PWD/.local/dagster"
dagster dev -m sus360.orchestration -h 127.0.0.1 -p 3000
```

Abra http://127.0.0.1:3000; inspecione Assets e Runs. Use o job pilot_batch completo. A configuração de execução manual na UI tem a estrutura:

```yaml
resources:
  batch:
    config:
      mode: refresh
      local_root: .local
      project_dir: dbt
```

O schedule weekly_pilot_refresh tem cron 0 3 * * 1, timezone America/Sao_Paulo e estado inicial STOPPED. Ative-o deliberadamente no painel se quiser recolher o piloto semanalmente; o daemon local deve permanecer em execução para disparar. O computador desligado não executa o batch. São consultas de revisão de um recorte histórico fixo, não descoberta automática de competências publicadas nem expansão nacional. A frequência escolhida é provisória e deve ser revisada quando novas fontes entrarem.

## Limites

- Sem retry do job completo indiscriminado, sem fila distribuída, sem notificações externas, sem backfill de novos anos e sem lock global de concorrência. Evite disparos simultâneos; os bundles preservam a imutabilidade e os IDs transitam em memória por execução.
- Sem aprovação pública: Gold continua not_approved; qualidade interna não substitui reconciliação oficial.
- CI usa fixtures sintéticas e não acessa as fontes. O replay de amostras coletadas verifica a orquestração real sem repetir downloads.
- DAGSTER_HOME e dados locais não entram no Git. Painel local sem autenticação: não exponha à internet.
