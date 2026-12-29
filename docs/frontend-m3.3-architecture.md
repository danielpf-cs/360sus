# M3.3 — perfis territoriais orientados pelo catálogo

## Escopo

A M3.3 acrescenta perfis de Brasil, estado e município ao explorador existente. O mapa continua montado em todas as visualizações; alternar entre `map` e `profile` troca apenas o conteúdo do painel lateral. Seleção, indicador, cache do TanStack Query e instância MapLibre permanecem vivos.

## URL e navegação

A raiz usa parâmetros compartilháveis:

- `/?view=profile` — Brasil;
- `/?state=31&view=profile` — estado;
- `/?state=52&municipality=5208707&view=profile` — município.

Sem `view=profile`, a URL abre o mapa. A navegação territorial e a alternância mapa/perfil usam `router.push` com `scroll: false`; voltar/avançar do navegador restaura os parâmetros e, portanto, seleção e visualização. URLs são validadas contra a lista geográfica carregada: estado desconhecido volta ao Brasil e município desconhecido volta à UF informada. Um município sem UF é descartado ao interpretar a URL.

O componente `Explorer` permanece montado na rota `/`. `StableMapView` não está condicionado à visualização e não recebe `key` de navegação, então a mudança de perfil não recria o mapa nem reinicializa fontes/camadas. A navegação usa o App Router instalado; `useSearchParams` está dentro de um limite `Suspense` no `page.tsx`.

## Fontes e contratos

Os contratos TypeScript foram alinhados ao OpenAPI gerado pelo FastAPI (`sus360.api.app.openapi()`), não somente ao arquivo OpenAPI planejado. O teste de contrato `tests/test_frontend_contract.py` verifica as rotas e propriedades consumidas.

- `/v1/releases` fixa a versão do release;
- `/v1/indicators` retorna unidades, categorias, períodos, aprovação, fórmula, regra de agregação e limitações;
- `/v1/territories/{territory_id}/profile` fornece observações de um ano para o perfil municipal;
- `/v1/observations` fornece série anual por território, definição e categoria, com intervalo limitado a dez anos;
- `/v1/sources` fornece atribuições no escopo do release.

O frontend não contém IDs de indicadores para selecionar ou criar cartões. Somente definições aprovadas do catálogo são renderizadas. Categoria, unidade, método, período e textos metodológicos vêm da resposta da API. O seletor de categoria usa os códigos publicados; quando não existem categorias, a consulta usa o código `all` definido pelo contrato.

## Perfil e visualizações

`TerritoryProfile` apresenta identificação, breadcrumbs, release, disponibilidade, indicadores e fontes do release. `IndicatorGrid` e `IndicatorCard` renderizam uma definição do catálogo, o último registro devolvido pelo endpoint do perfil, unidade, status e metodologia. A consulta anual detalhada só acontece quando uma série é aberta; a categoria escolhida e os parâmetros versionados compõem a chave de cache.

`HistoricalSeries` usa SVG local sem dependências novas e fornece tabela HTML equivalente. Um segmento é desenhado somente entre dois registros observados de anos consecutivos. Anos ausentes e estados não observados não são interpolados nem conectados. Valores são formatados respeitando as casas decimais retornadas; zero permanece `0`, enquanto `null`, status e motivo continuam indisponibilidade. O gráfico tem nome acessível, títulos nos pontos e a tabela contém período, valor e status.

Carregamento, catálogo vazio, sem observações, erro HTTP e escopo sem agregação têm componentes separados. Fontes são apresentadas como pertencentes ao release porque a API atual não retorna relacionamento fonte-indicador.

## Limites do backend observados

- O endpoint de perfil anual rejeita países e estados com `SCOPE_NOT_APPROVED`; seu escopo atual inclui somente municípios do piloto. Para Brasil e estados, a tela mostra catálogo/metodologia e declara que não há agregação publicada. Não soma valores municipais.
- A consulta de observações pode retornar `TERRITORY_NOT_FOUND` quando não há nenhuma observação publicada para aquele território, ainda que a feição geográfica exista. A tela preserva esse resultado como indisponibilidade sem inferir valor.
- A API não relaciona cada indicador às suas fontes. A atribuição permanece no nível de release.
- Séries são anuais. Períodos sem observação não são preenchidos; o frontend não fabrica releases, valores nem tendências.

Esses limites não foram contornados no frontend e não motivaram alteração de backend, banco, migrations ou fontes externas.

## Correções da rodada CR33

- O KPI da visão mapa usa consulta independente, chaveada por release, município e ano selecionado. O extrator só aceita observação com release, território, indicador, método e limites anuais exatos; resposta incompatível é ocultada.
- O perfil só dispara consultas analíticas depois que estado e município foram resolvidos no catálogo e a relação `municipality.parent_id === state.id` foi confirmada. Catálogo pendente/erro não é tratado como estado válido nem canonicaliza a URL.
- A resolução do release separa carregamento, erro, lista vazia e release pronto. O aviso de escopo só classifica HTTP 409 com código `SCOPE_NOT_APPROVED`.
- A série histórica mantém a tabela de período, status e motivo mesmo quando nenhum ponto é observado; o gráfico continua sem pontos nesse caso.
- O texto secundário pequeno usa token `#4f6055` sobre superfícies brancas, com teste de contraste calculado acima de 4.5:1.
- O cabeçalho mostra datas ISO de início e fim exclusivo, sem presumir ano civil completo.

Cada item possui regressão em `frontend/src/lib/m3_3_review_regressions.test.ts`. Os testes são discriminantes para ano/identidade de resposta, validação territorial assíncrona, estados de release, estados não observados, contraste CSS e intervalos parciais.

## Ajustes pontuais da segunda revisão

- A disponibilidade da versão geográfica agora distingue carregamento, erro, lista vazia e versão pronta. Retry após falha de `/geographies` repete a consulta raiz; catálogos dependentes somente são repetidos quando há `geo_version` válido. Estado e URL permanecem intactos durante erro transitório.
- O seletor do mapa usa todos os anos civis completos do release; a janela de histórico continua limitada pelo helper de consultas anuais. O KPI do mapa exibe o ano junto ao valor.
- Metadados de indicador e fontes são exibidos sempre que release e identidade territorial estão validados, mesmo se o perfil municipal responder fora de escopo ou falhar. Observações recebidas são removidas dos cartões, e consultas históricas permanecem desabilitadas nesses estados. A mensagem distingue município fora do escopo de ausência de agregação nacional/estadual.
- O cabeçalho do perfil reflete loading, erro, vazio e release pronto; um release cacheado com erro de atualização é identificado como disponível com falha de atualização.

As regressões desses quatro pontos estão no mesmo arquivo de testes. A execução renderiza o perfil com 409 e resposta territorial incompatível via `QueryClientProvider`, verificando preservação de catálogo/fontes e ocultação de valores.

## Resíduos da terceira revisão

- A apresentação de histórico usa somente dados e erros de `useQuery` quando o território está autorizado. Cache válido continua guardado na chave original, mas não alimenta resumo, tabela, gráfico ou retry enquanto há erro de perfil, carregamento ou mismatch. Quando a identidade se recupera, dados do release imutável voltam a ser reutilizáveis.
- O estado geográfico vazio oferece retry explícito no perfil e no banner do mapa. O botão desabilita durante `isFetching` e reconsulta `/geographies`; consultas dependentes continuam condicionadas a uma versão válida. Seleção e URL permanecem preservadas.

As regressões v4 semeiam o `QueryClient` com a chave histórica real e verificam valores ocultos, gráfico/tabela suprimidos e reexibição após recuperação. A regressão geográfica cobre o estado vazio, os controles de perfil/mapa e a transição do retry raiz para consultas territoriais após receber uma versão válida.

## Performance e acessibilidade

Catálogo e geografia continuam versionados e cacheados. Perfil e fontes só são consultados ao abrir perfil. A chamada de perfil é por território/release/ano e séries são buscadas por demanda, com `AbortSignal` fornecido pelo TanStack Query e `staleTime: Infinity` para conteúdo imutável do release. URLs diferentes usam chaves diferentes; resultados antigos ficam vinculados à chave antiga. A instância MapLibre continua fora do ramo condicional do painel.

Não foi adicionada dependência. Sem sessão de navegador autorizada/acessível e sem backend dev acessível neste ambiente, não há medição ou captura visual reportada. Nenhum número de latência, FPS, LCP ou memória foi estimado.

Os controles usam semântica de navegação e botões nativos, focos visíveis, estados textuais além de cor, anúncio `aria-live` do território, tabela alternativa ao gráfico e estados de carregamento/erro. A animação de skeleton e transições respeitam `prefers-reduced-motion`.

## Validação

Na revisão v4, `npm run lint` passou sem erros e com um aviso no `postcss.config.mjs`; Vitest passou com 37 testes; `npx tsc --noEmit` passou; o contrato OpenAPI passou com 4 testes; `npm run build -- --webpack` passou incluindo a preparação do worker. A validação visual em navegador não foi executada.
