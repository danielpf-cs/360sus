# Mapa nacional no ambiente local

## Reiniciar os serviços

No checkout do projeto, inicie PostgreSQL de desenvolvimento e API:

```bash
cd /home/danielpf/Projetos/360sus
make dev
```

Em outro terminal, inicie o frontend Next.js:

```bash
cd /home/danielpf/Projetos/360sus/frontend
npm run dev
```

Abra <http://localhost:3000>. O PostgreSQL persiste no volume `360sus-dev-pgdata`; `make dev-down` para os serviços Compose sem remover o volume. Não use `docker compose down -v`.

## Verificar API e versão geográfica

```bash
curl -fsS http://127.0.0.1:8000/health/live
curl -fsS http://127.0.0.1:8000/v1/geographies
```

`/health/ready` pode retornar 503 enquanto não houver release analítico aprovado. A navegação geográfica nacional não depende de um release de indicadores.

## Dados locais

O mapa usa a geografia nacional aprovada no banco PostgreSQL de desenvolvimento. O candidato existente é `96f02e7f936d586813e59fd1ab114e027671cb28add5bff351ab810930c99b34`, versão `ibge-mmd-2024-96f02e7f936d5868`, com 5.601 territórios. A carga é idempotente; aprovação é uma operação separada e não deve ser repetida sem revisar o estado em `serving.geography_versions`.
