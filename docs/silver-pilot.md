# M1.3 — Silver piloto

## Objetivo

Converter snapshots Bronze selecionados em tabelas analíticas privadas e tipadas. A API pública continua sem releases aprovados. Não há consulta de rede durante a transformação.

## Escopo e contratos

| Tabela | Grão | Escopo e semântica |
| --- | --- | --- |
| dim_territory | ibge7 | Municípios do snapshot atual de GO/MG; códigos de 6 e 7 dígitos como strings. Não representa a malha histórica de 2024. |
| fact_population | ibge7, year | Goiânia e Uberlândia, anos selecionados; censo 2022 ou estimativas anuais; ausência conhecida em 2023 representada por NULL, status missing e reason_code SOURCE_EMPTY_2023. |
| fact_bed_month | ibge7, cnes, competence, bed_type, bed_specialty | Leitos cadastrados, dezembro de 2024, GO/MG. Contagens inteiras não negativas; SUS não pode exceder existentes. Competência representada pelo primeiro dia do mês. |

Os dados de população e leitos têm escopos distintos: não se pode calcular automaticamente uma taxa para todos os municípios GO/MG. Não inferir zero a partir de ausência de linha. Códigos CNES e IBGE mantêm zeros à esquerda. O crosswalk usa correspondência exata IBGE6 extraído da dimensão (muitos-para-um), sem adivinhar dígito verificador. Falhas de mapeamento interrompem a execução. Cada fato conserva o hash da fonte e cada linha de leito conserva também o hash da geografia usada. A data de referência da população de 2022 é 1º de agosto, das estimativas é 1º de julho, e fica nula quando o valor está ausente.

## Execução

```bash
pip install -e '.[test]'
sus360-ingest ibge --years 2022 2023 2024 2025
sus360-ingest cnes --years 2024
sus360-silver --latest
```

Alternativa reproduzível: `sus360-silver --ibge-run UUID --cnes-run UUID` (IDs disponíveis nos recibos de `.local/bronze/runs/`). Ambos os recibos devem ser bem-sucedidos e conter as partições mínimas. `--latest` seleciona por conclusão do recibo e não combina partições de diferentes recibos; não garante a revisão mais recente da fonte.

Os manifestos Bronze e o tamanho/hash dos payloads são verificados, e os validadores dos conectores são reexecutados. Polars cria DataFrames tipados, resolve a geografia e grava Parquet/Zstd. DuckDB lê o Parquet persistido e verifica oito invariantes de duplicidade, domínio e referência, além de contagens não vazias e paridade com os DataFrames. Tudo é gravado primeiro em diretório temporário e só então renomeado atomicamente. A identidade do bundle inclui partições, URLs, hashes, versão da transformação e versões dos motores. Um bundle existente é verificado, não sobrescrito; novos conteúdos ou versões geram nova identidade. Alterações na semântica da transformação exigem incrementar sua versão. O manifesto registra hashes, contagens, verificações e estado not_approved. Os IDs dos recibos selecionados são retornados pela CLI.

## Consultar localmente

Exemplo em Python (substitua o ID emitido):

```python
import duckdb
from pathlib import Path

path = Path(".local/silver") / "ID_DO_BUNDLE"
with duckdb.connect(":memory:") as con:
    beds = con.read_parquet(str(path / "fact_bed_month.parquet"))
    print(beds.aggregate("ibge7, sum(sus_count) AS sus_leitos").limit(5))
```

## Limites deliberados

- Bronze e Silver locais, sem arquivos de dados no Git.
- Nenhuma homologação territorial histórica, cobertura nacional ou reconciliação externa.
- O download anual CNES contém 12 meses; somente dezembro GO/MG entra nas tabelas.
- Os testes de integridade não substituem validação epidemiológica, autorização de reutilização ou critérios de aprovação de release.
- Sem serviço de agendamento, dbt, PostgreSQL ou API de indicadores nesta entrega.
- As dependências admitem versões compatíveis dentro do major; o manifesto registra versões efetivas, mas não equivale a um lockfile de ambiente.
