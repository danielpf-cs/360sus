# Runbook de solução de problemas

## Docker ou Podman indisponível

Confira `docker info` ou `podman info`. No Linux, confirme que o daemon Docker está ativo ou que o armazenamento rootless Podman é gravável. O runner retorna antes de criar DSNs ou conectar ao banco quando nenhum engine está utilizável. Escolha um engine com `SUS360_CONTAINER_ENGINE=docker` ou `podman`.

## Conflito de porta

Testes e benchmark selecionam uma porta loopback livre e tentam novamente até oito vezes quando o engine denuncia colisão. Se todas as tentativas falharem, execute novamente após liberar portas locais e confira logs em `.local/logs/`. Para desenvolvimento persistente, altere `SUS360_POSTGRES_PORT` ou `SUS360_API_PORT` em `.env` e rode `make dev` novamente. O runner não encerra containers que não tenham a etiqueta/token da sua execução.

## Banco não fica pronto

O runner espera `pg_isready` por até 90 segundos. No timeout, captura `docker logs`/`podman logs` do container criado, para somente esse container e retorna código 124. Verifique espaço em disco, memória e acesso à imagem. Para Compose de desenvolvimento, examine `compose ps` e os logs do Postgres; o volume persistente fica preservado para diagnóstico.

## Dependência Python ausente

`make setup` instala os extras do projeto. Targets de teste conferem módulos necessários e retornam 2 com a dependência ausente e a instrução para executar setup. Se `pip` falhar, confira proxy, DNS e certificados do host; depois execute `make setup` novamente. Não é necessário apagar `.venv` antes de repetir.

## Teste falha

O runner propaga o exit code do `unittest`. Leia o log mais recente em `.local/logs/`. Containers de teste são limpos em `finally`, inclusive em falha do teste e interrupção com Ctrl-C; confira a etiqueta `org.360sus.devx-run` antes de qualquer limpeza manual. Não remova containers apenas pelo nome se a etiqueta não pertencer à execução atual.

## `make dev` falha na migration ou API

O banco de desenvolvimento e seu volume continuam disponíveis. Veja o log de `make dev` e execute `docker compose logs postgres` e `docker compose logs api`. Corrija `.env`/portas e repita `make dev`; migrations verificam checksum e uma divergência exige investigação, não edição manual do registro. Se apenas o login de API estiver incorreto, o target atualiza a role local `sus360_api` a partir de `.env`.

## Benchmark não inicia ou falha validação

`make benchmark-geo` registra log e JSON diagnóstico em `.local/`. Um serviço que falha ao iniciar não produz métricas. Se o API benchmark retornar exit code diferente de zero, consulte erros por endpoint, SHA-256, municípios, joins e o log local da API. O runner remove o API subprocess e o PostGIS temporário no `finally`. Nenhum resultado de um run falho deve ser usado como performance válida.

## Recuperação do volume de desenvolvimento

`make dev-down` preserva `360sus-dev-pgdata`. Para manter dados, corrija a causa e execute `make dev`. Só remova o volume se aceitar apagar o banco de desenvolvimento: `docker compose down -v` ou `podman compose down -v`. Testes não usam nem removem esse volume.
