# Runbook de desenvolvimento

## Dependências e configuração

Instale Python 3.11+, `make` e Docker Compose v2 ou Podman Compose. Execute:

```bash
make setup
```

O target instala `.[test,gold,orchestration,geospatial]`. Também gera `.env` com senhas aleatórias de uso local e portas padrão PostgreSQL `5433` e API `8000`. `.env.example` contém somente placeholders. Não coloque credenciais reais nele.

## Iniciar e parar

```bash
make dev
```

O target inicia PostgreSQL/PostGIS persistente, espera o healthcheck, aplica migrations de modo idempotente ao banco **deste Compose**, cria/atualiza o login `sus360_api` com a role mínima `sus360_api_reader` e inicia a API com reload em `http://127.0.0.1:8000`. Swagger fica em `/docs`. A API usa o hostname interno `postgres`; a porta do host serve para ferramentas locais.

```bash
make dev-down
```

Isso para/remove os containers e a rede do projeto Compose. O volume `360sus-dev-pgdata` permanece para o próximo `make dev`. Os containers temporários de teste não usam esse volume nem esses nomes.

## Portas, variáveis e persistência

Altere `SUS360_POSTGRES_PORT` ou `SUS360_API_PORT` em `.env` se houver conflito. As duas portas são publicadas apenas em `127.0.0.1`. A senha do Postgres precisa permanecer a mesma enquanto o volume existir; `make setup` preserva `.env` existente. Não rode `make dev` com DSN para uma instalação externa: o target constrói a URL do próprio Compose usando a senha local.

O usuário da API é separado do proprietário que aplica migrations. Migrations executam no host contra o DSN montado pelo target; o processo HTTP recebe somente o DSN do login `sus360_api`. O healthcheck da API usa `/health/live`, pois o banco local pode não conter release aprovado e readiness pode retornar 503 nesse estado.

## Atualizar e inspecionar

Depois de alterações locais, o bind mount read-only e o `uvicorn --reload` atualizam a API sem permitir que o processo grave no checkout. `make dev` reconstrói a imagem. Consulte `docker compose ps`, `docker compose logs -f api` e `docker compose logs -f postgres` ou os equivalentes `podman compose` para diagnóstico.

O volume não é removido automaticamente. Para apagar deliberadamente todos os dados **do ambiente local de desenvolvimento**, primeiro pare os serviços e então use `docker compose down -v` (ou `podman compose down -v`). Esse comando é destrutivo para o banco local; nunca use contra outro projeto Compose.
