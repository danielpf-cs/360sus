# M3.1 — validação e performance

## Testes automatizados

`npm test` executa os testes Vitest em `frontend/src`. A camada de dados testa que mapa incompatível por release ou `geo_version` é rejeitado, o join usa ID territorial, células sem dados ficam nulas, a troca de estado limpa o município e a busca municipal nacional muda para a UF pai. A camada de consulta usa chaves separadas por versão geográfica, nível e pai; funções de rede recebem `AbortSignal` do TanStack Query. O cliente valida o contrato GeoJSON e SHA-256 do manifesto antes de apresentar o mapa. A busca API tem regressão para limite, escopo de versão e escape literal de `%` e `_`.

## Revisão manual

- Mapa nacional solicita estados; não solicita municípios.
- Clique em estado consulta somente municípios sob o respectivo pai.
- Breadcrumb Brasil limpa seleção e leva a câmera ao enquadramento nacional.
- Troca de indicador mantém instância WebGL e enquadramento, atualizando somente consulta/atributos.
- Busca encontra estados e municípios no Brasil; metadados municipais têm limite de 10 e a geometria só é baixada depois de selecionar a UF/município.
- Em viewport estreito, mapa antecede o painel; controles e painel reorganizam sem alterar filtros.
- Sem release/geografia aprovada, a interface mostra indisponibilidade em vez de fixtures.
- Troca entre releases/geografias deve ser validada em ambiente com essas edições antes de uso operacional; release ausente é estado de primeira classe.

## Métricas

Sem ambiente de navegador e banco de desenvolvimento acessível, não há métricas LCP, transição, FPS, bytes ou heap reportadas. `?mapPerf=1` exibe eventos de render por segundo, bytes transferidos/decodificados de features, duração da última requisição e `performance.memory.usedJSHeapSize` quando disponível no browser. Faça a transição de câmera durante a janela de amostragem; em repouso, zero eventos é esperado e não significa FPS zero do dispositivo. Capture em browser local com o banco dev aprovado, perfil limpo e cache aquecido separadamente. Registre release, `geo_version`, viewport, browser, latência e cache.

## Vector tiles e carregamento

O carregamento progressivo por UF/LOD GeoJSON mantém o volume inicial em 27 polígonos estaduais e busca uma UF de municípios por vez. O TanStack Query mantém as respostas versionadas em cache durante a vida útil da entrada; o endpoint de features permite cache HTTP imutável. Vector tiles ficam como experimento futuro se as medições de payload/latência ou interação indicarem custo real que a divisão por UF não atende. Nenhuma redução de precisão é proposta.

O bundle de produção pode ser inspecionado por `npm run build`; nesta sessão o build foi bloqueado pelo processo do Turbopack que não conseguiu abrir uma porta e, com `--webpack`, o Next não conseguiu interpretar a saída de `tsc --showConfig`. `npx tsc --noEmit` e os testes Vitest passaram. Esses resultados não substituem medição de navegador.

## Disponibilizar o candidato no banco dev

Depois de `make dev`, carregue o candidato existente no staging local e aprove-o explicitamente. O comando não roda automaticamente no alvo de testes. A evidência registrada vem da integração nacional M2.5.2 informada nesta rodada; a conexão usa somente o endpoint loopback `sus360` do compose de desenvolvimento.

```bash
cd /home/danielpf/Projetos/360sus
set -a
. ./.env
set +a
export SUS360_GEO_DEV_DSN="postgresql://postgres:${SUS360_POSTGRES_PASSWORD}@127.0.0.1:${SUS360_POSTGRES_PORT:-5433}/sus360"
export M252_CANDIDATE="$PWD/frontend/.local/m252-selviria-candidates/96f02e7f936d586813e59fd1ab114e027671cb28add5bff351ab810930c99b34"
export M252_CANDIDATE_ID="$(PYTHONPATH=src .venv/bin/python -m sus360.geospatial load \
  --candidate "$M252_CANDIDATE" --dsn "$SUS360_GEO_DEV_DSN" | \
  .venv/bin/python -c 'import json,sys; print(json.load(sys.stdin)["candidate_id"])')"
PYTHONPATH=src .venv/bin/python -m sus360.geospatial approve \
  --candidate-id "$M252_CANDIDATE_ID" \
  --evidence 'M2.5.2 national disposable integration: 5601 valid rows; 27 states and 5573 municipalities queried; CR252-01-R regression passed.' \
  --approver '<identificador-do-aprovador>' --dsn "$SUS360_GEO_DEV_DSN"
```

The `approve` invocation writes serving tables. It requires an explicit approver identity and evidence. This session did not run it because `make dev` could not start: Docker/Podman was unavailable.
