# M1.1 — Conector IBGE e Bronze local

**Status:** implementação piloto, sem publicação. Escopo: população 2022–2025 das duas cidades já estudadas (default 2024), lista atual de municípios de GO e MG. Geografia histórica, condições de reutilização e homologação ainda pendentes.

## Fluxo

```mermaid
flowchart LR
    D[IBGEConnector.discover] --> F[fetch]
    F --> H[HttpClient GET]
    H --> V[Validação de contrato]
    V --> S[BronzeStore]
    S --> M[Payload + manifesto por SHA-256]
    S --> R[Recibo de execução]
```

Interface BaseConnector usa métodos abstratos discover (planejamento sem I/O) e fetch (download validado). Recursos descrevem origem, partição e URL. Um adaptador CNES futuro pode implementar a mesma interface sem alterar o orquestrador local. O Download carrega bytes e metadados; não interpreta aquisição como publicação.

HttpClient encapsula HTTPS, lista de hosts, sem redirects, resposta JSON, limite de 8 MiB, timeout de socket, até 3 tentativas em erros transitórios, backoff e Retry-After numérico até 30s (se maior, encerra). Não repete erros permanentes. Timeout de socket não é prazo global de todo o lote; um orquestrador futuro deve adicionar limite de execução. Não há cache HTTP condicional nesta versão: cada execução baixa a partição e compara hash; ETag e Last-Modified são registrados se disponíveis. Cada recibo indica resultado final por recurso, não uma trilha completa de tentativas HTTP.

IBGEConnector configura endpoints SIDRA para Censo 2022 (tabela 4714, variável 93) e estimativas 2023–25 (6579, 9324), em partições anuais, mais Localidades GO/MG. Verifica chave, unidade, ano, variável, contagem positiva e duplicatas; Localidades valida formato de código e prefixo por estado, presença dos municípios piloto e ambiguidade IBGE6. Não assume que a lista atual representa a malha histórica. 2023 com somente cabeçalho é uma resposta adquirida, mas vazia (record_count=0, data_status=empty), não população zero; lacuna permanece. Ausência inesperada em outro recorte bloqueia o snapshot. Cobertura estadual/nacional ainda não demonstrada.

BronzeStore salva bytes em:
```text
.local/bronze/
├── snapshots/ibge/<partição>/<sha256>/
│   ├── payload.json
│   └── manifest.json
└── runs/<uuid>.json
```
Escrita em arquivo temporário + hard link sem sobrescrita; conteúdo idêntico é no-op. Manifesto criado só após payload íntegro. Se ocorrer falha entre os dois, um payload órfão não é snapshot completo; tentativa seguinte pode finalizar. Recibos registram timestamps, URL, hash, tamanho, estado de aquisição, contagem e status dos dados, resposta e headers selecionados. Caso fonte volte a hash conhecido, recibo é known_content (não inventar terceira cópia). Não há ponteiro público, seleção temporal automática de latest nem exposição via API. A Bronze permanece local e ignorada pelo Git; política de retenção, segurança de armazenamento e licença antes de disponibilização pública. Não coletamos microdados de pacientes.

## Executar

```bash
pip install -e '.[test]'
python -m unittest discover -s tests -v
sus360-ingest ibge --years 2024
```

O processo retorna 0 quando todas as partições configuradas foram adquiridas (incluindo lacuna conhecida), 1 em falhas. Saída JSON e recibo persistido permitem auditoria local. Nenhuma alteração acontece nos releases públicos.

## Etapas seguintes

1. Conector CNES com download ZIP limitado, validação conservadora e mesma interface. Não forçar HttpClient JSON-only sobre ZIP; separar política de mídia.
2. Transformação Silver com Parquet e crosswalk temporal; usar registros de ausência explícitos; testes de reconciliação.
3. Mart Gold e release transacional; Dagster para agendamento diário e reprocessamento de revisões. A versão atual usa CLI manual; não se anuncia automação agendada ou cobertura do país.
