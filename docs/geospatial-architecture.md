# Arquitetura geoespacial M2.5

## Fonte oficial e limites

Fonte escolhida: Instituto Brasileiro de Geografia e Estatística (IBGE), **Malha Municipal Digital 2024** (MMD 2024), produto nacional com arquivos separados para país, unidades da federação e municípios. A edição 2024 representa a Divisão Político-Administrativa informada pelo IBGE para a referência de 30 de abril de 2024; alterações posteriores entram em edição posterior. Isso descreve a referência da malha, não certifica limites jurídicos nem permite inferir a geometria de 2023 ou de outro período.

Arquivos de origem fixados no código:

- País: `https://geoftp.ibge.gov.br/organizacao_do_territorio/malhas_territoriais/malhas_municipais/municipio_2024/Brasil/BR_Pais_2024.zip`
- UFs: `https://geoftp.ibge.gov.br/organizacao_do_territorio/malhas_territoriais/malhas_municipais/municipio_2024/Brasil/BR_UF_2024.zip`
- Municípios: `https://geoftp.ibge.gov.br/organizacao_do_territorio/malhas_territoriais/malhas_municipais/municipio_2024/Brasil/BR_Municipios_2024.zip`

O produto é entregue como shapefile compactado; a documentação oficial informa CRS geográfico SIRGAS 2000 (EPSG:4674), escala de origem 1:250.000 e texto UTF-8. O código confere CRS e nomes de atributos encontrados antes de converter. O produto municipal lista 5.573 códigos/feições, incluindo entes e áreas especiais da estrutura usada pelo IBGE; não se deve chamar todos esses códigos de municípios autônomos sem verificar seus atributos.

Licença: a publicação técnica do IBGE para a MMD 2024 aponta licença compatível com CC BY 4.0; atribuição obrigatória. A aplicação preserva atribuição e referência da licença no manifesto de cada candidato e no registro aprovado. Fonte de descoberta e licença:

- [Página oficial de Malhas Territoriais, edição 2024](https://www.ibge.gov.br/geociencias/organizacao-do-territorio/malhas-territoriais/15774-malhas.html?edicao=43129)
- [Diretório oficial dos arquivos Brasil 2024](https://geoftp.ibge.gov.br/organizacao_do_territorio/malhas_territoriais/malhas_municipais/municipio_2024/Brasil/)
- [Publicação técnica MMD 2024 e licença](https://biblioteca.ibge.gov.br/index.php/biblioteca-catalogo?view=detalhes&id=2102169)

Nenhum arquivo foi baixado nesta execução. Portanto, os links identificam os recursos consultados; não há SHA-256 local, contagem conferida localmente, tamanho medido nem confirmação de que os arquivos foram preservados em Bronze.

## Bronze

`sus360-geospatial ingest` baixa somente URLs HTTPS do host oficial `geoftp.ibge.gov.br`, rejeita redirecionamento para outro host e limita bytes. O ZIP passa por CRC, limite de membros/tamanho, validação de caminhos e presença de `.shp`, `.shx`, `.dbf` e `.prj`. O payload original é escrito em `snapshots/ibge-mmd-2024/<tipo>/<sha256>/payload.zip`, sem recompactar ou alterar o conteúdo. O manifesto registra URL, edição, licença, horário UTC, cabeçalhos relevantes, bytes e SHA-256. Repetir conteúdo preserva a primeira cópia e o manifesto; hashes diferentes criam outro snapshot.

## Silver e qualidade

O processador lê UTF-8, exige EPSG:4674, transforma por `pyproj` para EPSG:4326 e grava GeoJSON canônico. `CD_UF` e `CD_MUN` viram strings com 2 e 7 dígitos. A hierarquia é `BR` → UF → município/código municipal. Duplicidades, códigos desconhecidos, pais incompatíveis e contagens inesperadas bloqueiam o candidato.

Geometrias vazias, inválidas ou de tipo inesperado são evidenciadas em `quarantine/invalid.geojson`. O padrão `reject` interrompe o lote. `quarantine` permite preservar e inspecionar os rejeitados, mas o loader e o approver recusam candidato com qualquer item em quarentena. Não há `make_valid`, descarte silencioso nem substituição por fronteira vizinha.

O identificador do candidato depende dos hashes dos três ZIPs, dos hashes das feições normalizadas, versão de processamento e política de inválidos. A identidade inclui o inventário completo de saídas (caminhos e SHA-256), contagens, quarentena e hash dos registros territoriais com os quatro fingerprints de geometria. `verify_candidate` recompõe a lista esperada de artefatos, recalcula cada hash e valida as feições LOD contra os originais; editar só `manifest.files` não pode esconder nem remover uma saída.

## LOD e trade-offs

São preservadas feições originais e geradas simplificações topológicas locais com tolerâncias de 750 m (`low`), 250 m (`medium`) e 75 m (`high`) após projeção em Web Mercator (EPSG:3857), retornando a EPSG:4326. São faixas candidatas para tela, não precisão cartográfica oficial. Web Mercator distorce escala/área, especialmente longe do equador; portanto, a transformação serve à simplificação visual. A distorção de área é calculada geodesicamente em GRS80 e cada artefato mede bytes JSON, bytes gzip, vértices antes/depois, tempo, validade e deslocamento de limites compartilhados.

O algoritmo simplifica polígonos de forma independente. `preserve_topology` evita colapsos topológicos individuais, mas não promete que a borda simplificada de dois municípios adjacentes permaneça idêntica. O relatório registra máximo deslocamento Hausdorff e pares cuja borda comum desapareceu. A geografia original permanece intacta. Se a comparação de um LOD mostrar bordas incompatíveis para choropleth, escolha outro LOD ou faça processamento futuro coordenado por arcos; não declare essa propriedade sem resultado medido.

Entregas planejadas pelo processador: uma coleção estadual do Brasil e coleções municipais por UF, cada uma com original/low/medium/high. O estado e o país usam as três referências simplificadas existentes de seus respectivos artefatos; o país é mantido sem simplificação para não degradar a fronteira nacional. GeoJSON por UF evita baixar todos os municípios em cada navegação. Tamanho/tempo local só serão conhecidos depois do primeiro processamento real.

Não foi introduzido tile server. Alternativas: GeoJSON estático versionado é simples e cacheável para piloto; vector tiles/PMTiles reduzem transferência e desenho em catálogo maior; PostGIS continua útil para staging, integridade e consultas espaciais. Só adotar tiles após benchmark reproduzível provar necessidade.

## PostGIS e publicação

`005_geospatial.sql` é aditiva e é executada apenas no plano `postgis=True`. `internal_metadata.geo_candidates` e `geo_candidate_geometries` são privadas; cada linha contém versão, hierarquia, hashes e quatro geometrias 4326 MultiPolygon válidas/não vazias. Há um B-tree para navegação por versão/nível/pai/ID e um GiST para consultas espaciais na geometria original, que preserva o dado fonte. As rotas atuais não filtram por envelope; o GiST atende a consulta espacial do benchmark e operações futuras sem indexar cópias de LOD sem uso demonstrado.

As constraints exigem explicitamente os pais não nulos de UF e município. Em PostgreSQL, um `CHECK` só falha quando é falso; expressão `NULL` passa, então uma igualdade com `parent_id NULL` não basta para provar hierarquia. Loader e approver comparam cada ID, metadado e fingerprint das quatro geometrias com o inventário validado; conflito de `ON CONFLICT` não é aceito como idempotência sem essa comparação. A aprovação também confere que nenhuma versão pública existente muda de conteúdo.

`sus360_geo_loader` só escreve candidato privado. `sus360_geo_approver` lê candidato e insere registros aprovados; API reader consulta apenas views públicas. Aprovação verifica evidência com mínimo de 20 caracteres, ausência de quarentena, contagem, SRID e validade; usa lock de linha e transação para copiar o pacote e marcar status. O loader não publica. A versão publicada é imutável e releases antigos permanecem válidos.

## Consumo MapLibre e valores

O frontend futuro pode iniciar em `/v1/geographies`, listar UFs por pai `BR`, e carregar `/features` para uma edição explícita. Use `territory_id` como join key. Cache ETag/immutable e gzip comprimem FeatureCollections. Trocar edição significa navegar para outra URL e não sobrescrever a versão antiga em cache.

`/v1/maps` liga um release à geografia por igualdade exata de `geo_version`. Sem registro publicado correspondente, responde 409. Antes de formar o manifesto, a API confirma a presença das duas geometrias municipais do piloto; a URL de GeoJSON é filtrada por esses IDs e seu hash se refere aos bytes canônicos dessa resposta. Um leitor sem as views PostGIS recebe 409 no endpoint de mapas para preservar o contrato M2.4; nas rotas de catálogo/territórios/features, recebe 503 `GEOGRAPHY_CAPABILITY_UNAVAILABLE`. Erros de conexão e permissões não são convertidos em ausência de capacidade. A fronteira nacional pode existir sem qualquer indicador nacional. No piloto, as geometrias municipais não implicam cobertura de dados; cells só vêm de observações aprovadas e a ausência não é convertida em zero. Indicadores continuam sem agregação estadual/nacional.

Para reduzir latência ao alternar indicador, o serviço reutiliza em cache limitado a 8 versões a representação imutável de baixa resolução dos dois municípios do piloto. As demais consultas ainda usam filtros parametrizados na consulta PostGIS e não serializam o catálogo municipal nacional para cada mapa.

## Atualização

Uma edição futura exige mudar explicitamente a versão de fonte, URLs, esquema/contagens esperadas, validações e testes; então criar candidato separado. Nunca substitua snapshots nem reinterprete versão 2024 como histórico. Inspecione diffs de limites e atributos, atualize metadados e documente qualquer mudança. Aprovação e associação com release são decisões explícitas e auditáveis.
