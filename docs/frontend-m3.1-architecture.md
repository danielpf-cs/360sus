# M3.1 — arquitetura do frontend

## Fronteira de execução

`frontend/` é um app Next.js/React/TypeScript separado do runtime FastAPI. O rewrite Next em `/api/backend/*` encaminha para `SUS360_BACKEND_URL` (padrão `http://127.0.0.1:8000`). O browser faz chamadas same-origin. Não há acesso direto ao Postgres, chave de API, autenticação ou serviço externo de tiles.

## Fluxo de seleção

1. `GET /v1/geographies` lista versões geográficas aprovadas. A versão compatível do release é selecionada para camadas temáticas; sem release, a navegação usa a versão geográfica aprovada mais recente retornada pela API.
2. `GET /v1/geographies/{geo_version}/territories?level=state` e `/features?level=state` carregam somente estados na entrada.
3. Ao selecionar um estado, `territories` e `features` de municípios são consultados com `parent_id` daquele estado. Uma busca nacional de municípios faz debounce de 180 ms e pede até 10 correspondências de nomes/códigos, sem pedir geometrias. Ao escolher um município da busca nacional, seu `parent_id` seleciona a UF; somente então a camada municipal daquela UF é baixada.
4. O catálogo `GET /v1/releases` escolhe `current_release_id` se presente, e `GET /v1/indicators?release_id=...` preenche as opções aprovadas. Perfil usa `/v1/territories/{id}/profile` com release fixo e ano do release.
5. `/v1/maps` é requisitado para o indicador/ano e escopo municipal piloto. O cliente confere `release_id`, `geometry.geo_version` e `join_key`; busca a URL do manifesto usando `/v1/geographies/.../features`, verifica SHA-256 dos bytes e faz o join exclusivamente por `territory_id`.

## Limites e estados

Geografia aprovada e indicador aprovado são recursos independentes. Os estados, municípios e a navegação podem existir sem release. Indicador no nível estadual/nacional não é calculado a partir dos dois municípios. Células ausentes ficam neutras; o painel preserva `status`, `reason_code` e `value` nulos da API. Erro `GEOMETRY_UNAVAILABLE`, release ausente, lista vazia, carregamento e falha HTTP são informados sem dataset de fallback.

## Performance

MapLibre cria uma instância WebGL estável, sem trocar estilo, ao alterar indicador. A camada nacional carrega somente 27 estados. Município é lazy e cacheado por geografia/estado/LOD com `staleTime: Infinity`, coerente com rotas imutáveis e versionadas. `low` serve zoom abaixo de 5, `medium` zoom de 5 a 8 e `high` acima de 8; enquanto outro LOD carrega para a mesma UF, a camada anterior fica visível. Trocar indicador atualiza apenas os atributos temáticos e não reenvia a malha municipal. TanStack Query separa caches por parâmetros e encaminha `AbortSignal`.

A busca de município lê no máximo 10 registros de metadados por consulta; ela nunca retorna geometria. Busca do mesmo nome é cacheada pela chave versionada. Clique num município da busca nacional define estado pai e município em uma transição, e a câmera usa `fitBounds` animado quando chega a geometria selecionada.

As rotas de GeoJSON de feições já emitem `Cache-Control: public, max-age=31536000, immutable`; a versão aprovada é parte do caminho. A camada territorial e a camada temática permanecem separadas. A busca e os metadados continuam no cache do TanStack Query por versão e parâmetros.

Não são carregados tiles de basemap nem serviços de terceiros. O fundo é branco-neutro e as fronteiras vêm exclusivamente do endpoint versionado. A paleta do tema marca apenas valores observados; não cria classes, quantis ou agregações que a API não publicou.

## Observabilidade local

Não há números de frontend neste relatório. O painel de desenvolvimento pode ser aberto com `?mapPerf=1` e mostra eventos de render por segundo durante interação, payload transferido/decodificado das respostas geográficas de features, latência da última requisição e heap JS quando o browser expõe `performance.memory`. Esta contagem é uma amostra de render do MapLibre durante interação, não um benchmark universal de FPS. Para resultados reproduzíveis, iniciar `make dev` com a geografia nacional aprovada no banco de desenvolvimento, iniciar `SUS360_BACKEND_URL=http://127.0.0.1:8000 npm run dev`, usar o mesmo browser/viewport e medir Brasil, UF maior e UF pequena com cache frio e aquecido. Registrar versão da geografia, browser, viewport e estado do cache. Não inferir LCP ou memória de processo a partir do overlay.

### Vector tiles

MVT/MapLibre vector tiles não estão implementados. A abordagem atual entrega polígonos GeoJSON por UF e LOD, o que limita o volume inicial e mantém os endpoints, hashes e identificadores já usados pelo frontend. Vector tiles podem reduzir bytes e trabalho de desenho quando municípios de várias UFs precisam estar visíveis ao mesmo tempo, mas exigem endpoint MVT, teste de estilo/atributos, cache por z/x/y/LOD e regressões de seleção/hit-testing. Não há métricas reais suficientes para justificar esse novo caminho agora. Medir payload decodificado, transferido, latência e render FPS por UF; reavaliar MVT se o pior payload municipal exceder o orçamento do dispositivo-alvo ou se a navegação mostrar demora perceptível. Não reduzir LOD/precisão para mascarar esse custo.
