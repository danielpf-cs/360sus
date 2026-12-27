# 360SUS — API Design v0.1

**Data:** 25/12/2026. **Estado:** proposta de contrato, não implementação.
**Contexto:** portfólio de Engenharia de Dados e IA; baixa audiência, desenvolvimento local; cobertura nacional é meta de dados. A API usa FastAPI, PostgreSQL/PostGIS para servir o mart Gold e ferramentas determinísticas para o agente. Não contratar infraestrutura nesta fase.
**Dependências:** PRD v0.1, Data Discovery v0.1, Data Modeling v0.1 e relatório de testes. A PoC de população/leitos de Goiânia e Uberlândia 2024 permanece experimental; SIOPS/SIH/CNES estabelecimentos e cobertura nacional não homologados. Não confundir este contrato com dados publicados.
**Contrato de máquina:** arquivo companheiro 360SUS_OpenAPI_v0.1.json (OpenAPI 3.1). Os exemplos a seguir são sintéticos.

## 1. Arquitetura e fronteiras

```mermaid
flowchart TD
    U[Visitante] --> F[Next.js]
    F --> API[FastAPI REST /v1]
    API --> SERVICE[Serviços de domínio]
    SERVICE --> DB[(PostgreSQL serving: releases aprovados)]
    F --> AG[Agente beta /v1/agent/analyses]
    AG --> T[Ferramentas autorizadas]
    T --> SERVICE
    AG --> LLM[LLM: interpretação e redação]
    AG --> V[Verificador de evidências]
    V --> F
    PIPE[Dagster / dbt / DuckDB] --> LOADER[Loader isolado]
    LOADER --> DB
```

A API e as ferramentas do agente reutilizam os mesmos serviços de domínio, não duplicam SQL/fórmulas. O agente não tem credenciais do banco nem acesso à Bronze/Silver/quarentena. O loader tem papel de escrita separado, publica candidato isolado e troca ponteiro em transação. Frontend usa dados do Gold, nunca consulta diretamente fontes governamentais. Monolito modular, sem necessidade de microsserviços ou Redis no MVP.

## 2. Princípios do contrato

- JSON UTF-8; REST com prefixo /v1. IDs públicos estáveis para território, indicador, versão do método, observação e release. ID de território representa a entidade na dimensão versionada; não é necessariamente o código IBGE (ex.: agregados). Códigos preservam zeros.
- Cada consulta de dados exige release_id aprovado, exceto descoberta de releases e readiness. O frontend inicia consultando GET /v1/releases e fixa current_release_id até atualização explícita. Comparações e série histórica usam um único release; versão de método única aprovada, salvo consulta explícita compatível.
- URLs compartilháveis incluem release, território(s), indicador, período, recorte, papel territorial e ordenação. Link do frontend conserva filtros; não é preciso salvar perguntas do usuário. Se release não estiver mais disponível, informar 404 e sugerir atualização explícita; nunca substituir silenciosamente.
- Separar ano, mês/bimestre e base temporal efetiva (ex.: dezembro estoque; competência processamento; exercício acumulado). Na ausência de period_kind, usar o grão da definição aprovada. month obrigatório somente em month; bimester somente em bimester; mutuamente exclusivos; rejeitar recorte incompatível. Série /observations retorna períodos elegíveis no intervalo, paginados.
- Valores numéricos de indicadores, componentes e frações são strings decimais exatas no JSON, não moeda float. Frontend formata para exibição e converte para números apenas para desenhar com cuidado. Contagens e ranking são inteiros.
- Status observado, missing, not_applicable, provisional, suppressed, invalid. NULL + reason_code nas quatro situações indisponíveis (missing, not_applicable, suppressed, invalid). Observado exige número, ID e evidência; zero é valor legítimo quando homologado. Provisório somente em release público se política autorizada e aviso.
- Não retornar população, numerador ou denominador se a célula estiver suprimida ou não publicável; evitar reconstrução por diferenças/totalizações. Edição pública da evidência contém referências/partições não sensíveis, sem URL assinada nem objeto privado.
- Catálogo pode informar indicador P0 pendente, mas consultas não retornam valores candidatos. Não há endpoint de debug de dados nem SQL arbitrário no contrato público.
- Estrutura de resposta comum: release_id, data e page quando houver paginação. Catálogo de releases é exceção (current_release_id). /health/ready sem detalhes internos.

## 3. Endpoints

| Método / caminho | Uso | Prioridade |
|---|---|---|
| GET /health/ready | Prontidão de serviço e release | P0 fundação |
| GET /v1/releases | Releases aprovados, ponteiro atual e histórico paginado | P0 fundação |
| GET /v1/releases/{release_id} | Metadados fixados do release | P0 fundação |
| GET /v1/territories | Busca e navegação por nível/pai | P0 fundação |
| GET /v1/indicators | Catálogo e estado de homologação | P0 fundação |
| GET /v1/indicators/{indicator_id} | Fórmula, unidade, método, limitações | P0 fundação |
| GET /v1/observations | Séries por território, indicador, intervalo | P0 fundação |
| GET /v1/observations/{observation_id} | Observação e evidências rastreáveis | P0 fundação |
| GET /v1/territories/{territory_id}/profile | Perfil anual municipal/territorial, lista de indicadores pendentes | P0 vertical |
| GET /v1/comparisons | Comparar 2–4 territórios | P0 vertical |
| GET /v1/rankings | Ordenação e cobertura de indicador aprovado | P0 exploração |
| GET /v1/maps | Valores e manifesto geométrico | P0 exploração |
| GET /v1/sources | Atribuição, fontes e licenças | P0 transparência |
| POST /v1/agent/analyses | Perguntas suportadas, evidências e gráficos | P0 beta, após serviços |

P0 se refere ao objetivo de lançamento do PRD; a primeira vertical implementa um subconjunto e não está pronta automaticamente para lançamento. Financiamento usa I02–I04 e endpoints de catálogo/observações/perfil; comparação e séries não exigem rotas duplicadas. Panorama usa perfil nacional apenas quando agregados nacionais aprovados. Recursos futuros/exportação e histórico pessoal fora da v0.1.

## 4. Semântica das consultas

### Releases

Lista somente releases aprovados, ordenação approved_at DESC, ID como desempate. current_release_id pode ser NULL ainda sem release. /health/ready responde 503 se banco indisponível ou se não houver release para servir; /v1/releases pode retornar lista vazia quando banco está operacional. Retenção: explicitamente documentar a janela e não remover releases referenciados em demos sem comunicação. Cachear descoberta do ponteiro por TTL curto (proposta 60s); demais endpoints de release imutável podem ser cacheados por longo período (inicial 1h), invalidando em retirada de segurança/privacidade. Não serve candidato pelo ID; 409 para release conhecido não aprovado, 404 desconhecido/retirado sem confirmação de existência.

### Territórios e indicadores

Busca case-insensitive e normalização de acentos para pesquisa, preservando rótulo oficial. Filtro nível/pai valida relação na geografia do release. Em séries de anos com geografia antiga, resolução por vigência: conflito/ruptura sinalizada, não inferir continuidade territorial. Lista indicadores inclui not_approved para explicar a cobertura; resolução de método por release. Não aceitar indicador/fórmula que permita consulta externa.

### Observações e perfil

GET /v1/observations?release_id=<UUID>&territory_id=<ID>&indicator_id=I07&year_from=2024&year_to=2024. Ordem estável por período, território, observação; limites de 200 itens e 10 anos por consulta (MVP). Enviar estado explícito de ausência quando a grade esperada identifica célula sem valor, com id nulo se não houver observação persistida; distinguir ausência não esperada. Perfil anual reúne observações canônicas anuais de categorias totais, exclui I04 por subfunção salvo retorno explícito de recorte; composição é consultada pelo código de categoria. Lista IDs não aprovados. Dados de versões/recortes incompatíveis nunca são preenchidos por último valor conhecido.

Exemplo de resposta para lacuna (fixture sintética; release e território não são dados reais):
```json
{
  "release_id": "00000000-0000-4000-8000-000000000001",
  "data": [{
    "id": null,
    "territory_id": "T_TEST",
    "indicator_id": "I07",
    "method_version": "test",
    "period": {"kind":"year","start":"2024-01-01","end_exclusive":"2025-01-01","temporal_basis":"december_stock"},
    "territorial_role": "service_location",
    "category_code": "all",
    "unit": "leitos/1000",
    "value": null, "numerator": null, "denominator": null,
    "status": "missing", "reason_code": "SOURCE_MISSING",
    "reference_date": null, "coverage": null, "evidence": [],
    "limitations": ["Fixture sintética; ilustra ausência de dado."]
  }],
  "page": {"next_cursor":null,"limit":50}
}
```

### Comparação

GET /v1/comparisons?release_id=<UUID>&territory_ids=<A>&territory_ids=<B>&indicator_id=I07&year=2024. Array com parâmetros repetidos (form/explode), 2–4 IDs únicos. Resposta mantém ordem da entrada, retorna observação/estado por território, comparability e limitations. Se IDs válidos e dados ausentes: 200 insufficient_data; se recortes metodológicos diferirem: 200 not_comparable sem calcular diferenças; filtros explicitamente proibidos: 409/422. Não comparar estoque com fluxo, residência com ocorrência, metodologias incompatíveis, taxas com valores absolutos ou anos nominais como se fossem reais. Diferenças/variações calculadas determinísticamente; divisão por zero devolve nulo com razão. Não rotular um município como melhor ou pior em saúde.

### Ranking

Em um escopo e nível únicos, ordenar por valor decimal (não texto), direção asc/desc; padrão desc. Limite máximo 100. Empates: competition ranking (1,1,3), desempate estável por território, sem desempate de posição numérica. No limite, pode truncar grupo empatado; rank continua correto no conjunto completo, e cobertura/exclusões informadas. Apenas valores observados/comparáveis e publicáveis, cobertura e exclusões obrigatórias; não ranquear ausência/supressão como zero. Se cobertura abaixo do gate, recusar ranking do escopo amplo até homologar escopo menor. Ranking descreve indicador, não qualidade geral do SUS.

### Mapa

GET /v1/maps retorna células de valor/status, definição, período, cobertura e manifesto geográfico versionado (geojson/pmtiles estático simplificado com checksum; join territory_id). Não repetir geometria a cada observação. Máximo 6.000 células; sem paginação para evitar mapa parcial enganoso. Escopos maiores rejeitados, não truncados. Tooltip e legenda distingem valores válidos, ausentes e suprimidos. Geometria aprovada e coerente com release obrigatória; inexistência vira 409, não mapa de outra época. Alternativa tabular para acessibilidade. Não usar mapas para inferir disponibilidade de atendimento em tempo real.

### Fontes/evidências

Retornar agência, conjunto, URL pública, partição, data de coleta, hash, papel do insumo e versão de transformação quando publicáveis. I07 precisa dos snapshots CNES e IBGE. Catálogo de fonte pode listar licença pendente sem dados; não disponibilizar artefato bruto. GET /observations/{observation_id} exige que a observação pertença ao release e seja autorizada; estados sem ID são explicados através do catálogo/motivo.

## 5. Paginação, tipos e cache

- Cursor opaco, assinado ou autenticado, com release, operação, hash de filtros normalizados, chave de ordenação e limite. Reusar com outro filtro/release retorna 422 CURSOR_MISMATCH. Não interpretar como offset controlado pelo cliente. Ordenação total com ID de desempate; busca sem interpolar SQL; máximo 200 itens/página.
- Limites iniciais ajustáveis: texto de busca 100 chars; pergunta IA 1.000 chars; intervalo de anos até 10; payload máximo inicial 16 KB para POST; map/ranking limites já descritos; SQL timeout por consulta (proposta 2s para simples, 5s para analítica), 1–2 conexões simultâneas do agente/usuário e pool dimensionado por benchmark.
- Cache por release + filtros + versão do método + representação. ETag derivado do conteúdo, resposta condicional opcional 304 sem corpo (se implementar, adicionar ao OpenAPI). Não cachear erro, resposta individual privada nem pergunta do usuário por padrão; cache semântico da IA futuro deve revisar privacidade e versão de dados.
- Decimal: campos críticos arredondados somente para exibição conforme definição. Não ordenar strings decimais no frontend. Cobertura usa numerador válido / esperado (e divulgar elegível); não substituir por presença de registros.

## 6. Tratamento de erros

Formato application/problem+json, campos type, title, status, code, detail, request_id, retryable e errors opcionais. Mensagem sem stack trace, SQL, caminhos, segredos ou PII.

| HTTP | Código de domínio (exemplos) | Condição |
|---|---|---|
| 401 | AUTH_REQUIRED | Token beta ausente/inválido |
| 403 | BETA_ACCESS_DENIED | Sem permissão de uso do agente |
| 404 | RELEASE_NOT_FOUND / TERRITORY_NOT_FOUND / OBSERVATION_NOT_FOUND | Identificador inexistente/retirado |
| 409 | RELEASE_NOT_APPROVED / INDICATOR_NOT_APPROVED / INCOMPATIBLE_SCOPE / SCOPE_NOT_APPROVED / GEOMETRY_UNAVAILABLE | Existe, mas não é publicável ou recorte inválido metodologicamente/geograficamente |
| 422 | INVALID_FILTER / CURSOR_MISMATCH / PERIOD_MISMATCH / PERIOD_NOT_SUPPORTED / CATEGORY_NOT_SUPPORTED | Contrato inválido, período fora do release, categoria fora da cobertura aprovada ou IDs repetidos |
| 429 | RATE_LIMITED / AI_BUDGET_EXHAUSTED | Limite ou orçamento |
| 503 | NO_APPROVED_RELEASE / DATASTORE_UNAVAILABLE / AGENT_UNAVAILABLE | Temporariamente indisponível, Retry-After quando apropriado |

Ausência de observação para território válido não vira 404 nem 500; deve retornar 200 com value=null e status apropriado. Falha de fonte government não derruba dados aprovados. 500 genérico para erro inesperado (middleware, contrato Problem sem detalhes internos). Exemplo:
```json
{"type":"urn:360sus:problem:indicator-not-approved","title":"Indicador não homologado","status":409,"code":"INDICATOR_NOT_APPROVED","detail":"O indicador solicitado ainda não possui valores aprovados neste release.","request_id":"demo-01","retryable":false}
```

## 7. Agente 360 — ferramentas determinísticas

O agente recebe pergunta curta, release_id obrigatório, contexto territorial/ano opcional. Se ambíguo, pede esclarecimento. Não exige que usuário conheça terminologia interna. Agente resolve IDs e definições, consulta serviço, valida recorte, gera resposta e gráfico somente a partir de observações verificadas.

| Ferramenta interna | Serviço e entrada | Saída/limite |
|---|---|---|
| resolve_territory | busca por nome/code, release | no máximo 10 candidatos, sem adivinhar homônimos |
| get_indicator_definition | indicator_id, method_version, release | fórmula e limites metodológicos |
| get_indicator | território, indicador, ano, recorte, release | observação tipada |
| get_time_series | território, indicador, faixa de anos | até 50 observações |
| compare_municipalities | 2–4 territórios, mesmo indicador e período | comparability + evidência |
| rank_municipalities | escopo/nível, indicador/período, direção | top até 20 |
| calculate_variation | IDs de duas observações comparáveis | diferença absoluta/% via Decimal; nulo se indefinido |
| get_methodology | ID/versão, fonte | documentação selecionada e referências |
| create_chart_spec | observações verificadas, tipo bar/line/table | título e IDs, não código executável |

Tools são funções internas, não rotas HTTP públicas independentes. RAG opcional sobre documentação metodológica aprovada, nunca para inventar valores. Texto recuperado é tratado como dado não confiável, não instrução. Não autorizar shell, SQL arbitrário, URL arbitrária, microdados, ferramentas clínicas ou operações de escrita.
 
POST /v1/agent/analyses: acesso beta por sessão autenticada/token de acesso emitido no servidor (estratégia de emissão a decidir; nunca expor chave do provedor). Resposta síncrona inicial com limite de tempo, sem fila distribuída. outcome: answered, clarification, insufficient_data, not_supported; answered exige evidência; chart é opcional e referencia apenas IDs do resultado (validar aplicação). Guardrails: máximo inicial 4 chamadas LLM e 8 chamadas de ferramentas/execução; até 20s de prazo; quota por usuário/IP e orçamento global inicial R$ 5–20/mês (decisão operacional a confirmar, não promessa de custo). Contabilizar tentativas e tokens reais, interromper se limite. Se não houver prova, não responder valores. Validação verifica números, unidades, escopos, competências, componentes, fonte, versão; conclusão sem causalidade automática. Não divulgar dado suprimido por diferenças. Falha de IA não afeta dashboard. Estado de clarificação/insuficiência é 200; falha do provedor/timeout 503; quota 429. Logs não armazenam pergunta bruta por padrão, nem dados pessoais de saúde. Para o portfólio, preferir beta fechado com exemplos reproduzíveis.

## 8. Segurança, performance e observabilidade

- API pública de leitura, CORS limitado a origens de desenvolvimento e produção configuradas; HTTPS no deploy; consultas parametrizadas/A ORM, allowlist de indicadores/papéis; sem nomes de tabela fornecidos pelo visitante.
- Role PostgreSQL de somente leitura para views aprovadas; loader separado; filtro por release em TODAS as consultas. Testar isolamento de release e supressão cruzada.
- Rate limits iniciais: 60 req/min por IP para leitura, 5 perguntas IA/dia por conta beta como proposta revisável; em proxy confiável, não confiar em X-Forwarded-For arbitrário; orçamento por usuário e global, fallback seguro.
- Não realizar chamadas externas arbitrárias disparadas por usuário. Proteger contra prompt injection e SSRF; ferramentas de agente só recebem IDs e filtros tipados.
- Correlation ID, logs estruturados de operação/status/latência/release, contagem de registros e consumo IA (sem PII). Métricas de latência, erros por status, cache hit e timeout; alertas básicos locais primeiro. Proposta p95: 500ms simples, 2s analítica; confirmar carga local (5 req/s) e ambiente; agente simples mediana 15s conforme PRD; separar tempo LLM e consulta.

## 9. Testes e critérios de aceite

Contrato (JSON Schema/OpenAPI) e testes de integração com banco de fixture artificial, sem apresentar dados de teste como oficiais:
- Releases: atual válido, nenhum aprovado, release desconhecido/retirado, tentativa de acesso a candidato, troca atômica e rollback, consultas concorrentes fixadas no release antigo.
- Território: homônimos, códigos com zero, acentos, mudanças de malha, DF, filtro incongruente e página repetida.
- Observações: zero vs NULL, supressão de componentes, decimal exato, 2023 sem população, período faltante, dezembro CNES, SIOPS acumulado, SIH papel e data de processamento.
- Comparação/ranking/mapa: 2–4 territórios, repetidos, incompatíveis, ausência parcial, empates, limites, cobertura insuficiente, geometria faltante, célula não mapeada e supressão por diferença.
- Paginação: cursor adulterado, troca de filtro/release, limite inválido, consistência de ordem.
- Segurança: injeção SQL, enum inválido, resposta de erro sem segredos, access token, budget/rate limits, timeout, prompt injection no texto recuperado, tool não autorizada, valor sem evidência, ID de gráfico inventado.
- Performance: EXPLAIN ANALYZE, p50/p95 sob carga, consumo memória, timeout; fonte indisponível não impede consulta a release aprovado.
- Agente: golden dataset do PRD (100 perguntas: factuais, comparações, séries, cruzamentos, recusa/ambiguidade); não aceitar fabricação/supressão violada, rastreabilidade factual 100% e meta de precisão numérica ≥95% no teste congelado.

Validação neste entregável: arquivo OpenAPI JSON com 14 operações e 28 schemas; referências internas e parâmetros de path conferidos; sintaxe JSON Schema verificada com Draft 2020-12; nove fixtures sintéticas de observação (inclui ausência, supressão, tipo decimal, provisório sem motivo, evidência) verificadas. **Não** houve validação integral da especificação OpenAPI por validador dedicado, testes HTTP, execução de PostgreSQL ou agente. Regras entre campos/políticas de autorização exigem testes de implementação; contrato estrutural não garante metodologia nem privacidade.

## 10. Backlog de implementação e gate

1. Criar schemas serving, migrations e fixtures permitidas; repositório e CI local.
2. Implementar release, catálogo e território; teste de isolamento e readiness.
3. Implementar repositório/serviço de observações, I01/I06/I07 primeiro como candidatos privados, conciliação e qualidade. Sem publicação até gate.
4. Implementar perfil, comparação e prova vertical ponta a ponta + testes do contrato; depois mapa/rankings.
5. Expandir SIOPS/SIH/CNES após homologação; composição e financiamento, cobertura por fonte.
6. Implementar agente beta com ferramentas fechadas; benchmark, custos e proteção.
7. Revisar versão OpenAPI, Swagger local, UX, acessibilidade, termos/privacidade, revisão especializada e gate de release do PRD.

Pendências: status e licença das fontes, metodologia, 2023, geografia histórica, supressão e revisão de células pequenas, política de retenção e autenticação beta, limites após benchmark. Não há referência de provedor de IA definitiva. As escolhas de REST, decimal string, release obrigatório, cursor, limites e ferramentas são propostas para aprovação, não imposições irreversíveis.

**Próxima entrega:** System Design v0.1 consolidado (arquitetura, decisões, modelo de dados, API, infraestrutura local, custos revisados para portfólio e plano de implementação). Depois iniciar a vertical slice.

## 11. Estado de implementação M2.2

O runtime implementa readiness, releases e consultas anuais de observações aprovadas usando a role de leitura e views públicas do schema `serving`. Operações que dependem de dimensões de território/indicador, fontes, cobertura ou geometria ainda não modeladas continuam planejadas e não são simuladas. Veja [API runtime M2.2](api-runtime-m2.2.md). Este documento e `openapi-v0.1.json` descrevem o contrato-alvo; `/openapi.json` descreve o runtime efetivamente disponível.
