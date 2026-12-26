# M1.4 — Gold piloto (dbt + DuckDB)

## Por que dbt?

Silver resolve schema, chaves e integridade de arquivos; Gold transforma os fatos em observações semânticas. dbt organiza SQL em modelos interdependentes, aplica testes e evita fórmulas duplicadas no frontend ou na API. DuckDB executa localmente, sem serviço pago. Nesta etapa, o projeto dbt está em dbt/ e a CLI Python controla seleção de inputs, integridade e materialização privada. Nenhum release público é aprovado.

## Modelos

- staging: views dos três Parquet da Silver escolhida por caminho explícito;
- intermediate: população 2024 e soma do estoque CNES de dezembro, com left joins nos dois municípios do piloto;
- marts: observations, observation_lineage e coverage.

| ID | Definição experimental | Unidade |
| --- | --- | --- |
| I01 | população residente de 2024 | pessoas |
| I06 | soma de QTDE_SUS nas linhas de dezembro de 2024 presentes na Silver | leitos |
| I07 | 1000 × I06 / I01 | leitos por mil residentes |

As classes de leitos e a geografia ainda não foram homologadas; a taxa expressa oferta cadastrada localizada por população residente, não ocupação, disponibilidade, utilização ou qualidade assistencial. O grão é município (código IBGE7), ano, indicador, papel territorial, categoria e versão metodológica. Não somar estoques ao longo do tempo. A taxa usa aritmética inteira escalada e arredondamento half-even a oito casas, evitando divisão em ponto flutuante. Para ausência de dados a saída é NULL; um zero explícito permanece zero. As taxas nulas não expõem componentes parciais.

## Qualidade, cobertura e linhagem

A CLI valida a identidade, manifesto e hashes da Silver, copia os arquivos SQL/YAML para staging e invoca dbt build. Testes incluem chave, valores permitidos, integridade de referência, escala, arredondamento, grão, reconciliação interna com os fatos Silver, cobertura e componentes. A camada Gold **não** substitui a reconciliação externa requerida para aprovação. As seis observações esperadas são preservadas mesmo em caso de ausência de linhas de leitos; se houver valores, o estado é provisional, não observed/aprovado. O manifesto registra hashes dos arquivos dbt, versões efetivas de dbt-core/dbt-duckdb/DuckDB e o manifesto Silver. Cada observação tem chave de linhagem e relações com os hashes/partições de geografia, população e/ou leitos. Cobertura separa esperado, elegível, provisório, ausente e aprovado (sempre zero); é relativa aos dois municípios, não à completude da fonte nacional.

O build exporta três Parquet Zstd e um manifesto, em diretório identificado pela identidade do candidato. Só após os testes e a checagem dos inputs e das contagens o diretório é renomeado para o destino final. Falhas removem apenas o staging; não alteram os candidatos anteriores. A reexecução conhecida verifica os hashes persistidos. A base DuckDB temporária e os artefatos de trabalho do dbt não são armazenados. Os dados não são commitados.

## Execução

```bash
pip install -e '.[test,gold]'
python -m unittest discover -s tests -v
# Inspecione o resultado e escolha o caminho da Silver:
sus360-silver --latest
sus360-gold --silver-bundle .local/silver/ID_DO_BUNDLE
```

Use Python 3.12 para reproduzir a CI. As versões instaladas ficam no manifesto, não há lockfile. A CLI assume execução na raiz do repositório; para outro diretório, passe --project-dir. Sem rede no dbt build; a instalação de dependências é separada. Não há publicação, agendamento, carregamento PostgreSQL ou API de indicadores. A Gold cobre apenas 2024, duas cidades e três indicadores; os demais anos e indicadores permanecem futuros. O pipeline experimental M0 de CSV permanece independente e não é a via de publicação definitiva.
