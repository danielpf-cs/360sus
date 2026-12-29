# Runbook de testes

## Dependências

- Python 3.11 ou mais recente.
- Docker Engine com Compose v2 ou Podman com suporte a `run`, `exec`, `inspect`, `stop` e `rm`.
- Acesso para baixar `postgres:16` e `postgis/postgis:16-3.7` na primeira execução.
- Para `make test-geospatial`: extras `geopandas`, `pyogrio`, `pyproj` e `shapely`, instalados por `make setup`.

`make setup` cria `.venv`, instala `.[test,gold,orchestration,geospatial]` e cria `.env` local com segredos aleatórios se o arquivo não existir. Não substitui valores existentes. O `.env` é ignorado pelo Git e criado com permissão de leitura/escrita do usuário.

## Comandos

- `make test-unit`: roda `unittest discover` sem DSNs. Testes que precisam de banco ficam pulados.
- `make test-integration`: sobe um PostgreSQL 16 descartável e roda `ApprovalIntegrationTests` e `ServingIntegrationTests`.
- `make test-geospatial`: sobe PostGIS 16/3.7 descartável e roda testes de geometria mais `GeographyPostGISIntegrationTests`.
- `make test`: executa os três targets em sequência; o Make para no primeiro exit code diferente de zero.
- `make check`: compileall, `pip check`, testes unitários da automação M2.6 e `git diff --check`.
- `make benchmark-geo`: cria fixture geográfica sintética, aprova um release I07/2024, sobe API isolada e mede 200 requisições por endpoint com concorrência 4.

O runner detecta Docker ou Podman. Para escolher explicitamente:

```bash
SUS360_CONTAINER_ENGINE=podman make test-integration
```

Sem engine acessível, o runner termina antes de conectar a qualquer banco. Remova a restrição do serviço Docker/Podman ou execute os comandos no host Fedora; o runner não aceita DSN externo como destino. Ele remove do ambiente filho todas as variáveis `SUS360_*` herdadas e injeta apenas DSNs efêmeros criados na execução.

## Containers, portas e limpeza

Cada execução gera token, senha e porta loopback efêmeros. A porta é selecionada pelo sistema operacional; se houver uma corrida de alocação e o engine reportar conflito, o runner tenta outra porta até oito vezes. O container recebe a etiqueta `org.360sus.devx-run` com o token da execução. A limpeza inspeciona essa etiqueta e para apenas containers que ainda pertencem ao mesmo token. `--rm` remove o container ao parar. Um timeout de readiness registra os logs do banco e também limpa o recurso próprio.

Logs vão para `.local/logs/`, que é ignorado pelo Git. JSONs do benchmark ficam em `.local/benchmarks/`. Esses diretórios são preservados entre execuções.

## Execução manual de um teste

Para chamar um caso isolado com a mesma proteção, use o target correspondente com o filtro do `unittest` definido pelo módulo. Para depuração, o comando completo e o DSN efêmero aparecem no arquivo de log; não reutilize esse DSN depois que o target terminar.

Não configure `SUS360_TEST_DSN` manualmente com o banco principal. O runner descarta qualquer valor preexistente antes de criar o processo de teste. Os testes de serving também recusam schemas pré-existentes no DSN descartável.
