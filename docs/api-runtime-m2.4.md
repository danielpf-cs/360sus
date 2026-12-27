# M2.4 — API analítica do piloto

## Rotas

| Rota | Semântica |
| --- | --- |
| \`GET /v1/territories/{territory_id}/profile\` | Território e observações aprovadas anuais para o ano solicitado, com unidades, método, período, cobertura e evidência disponíveis. Indicadores definidos como não aprovados aparecem em \`unapproved_indicator_ids\`. |
| \`GET /v1/comparisons\` | 2–4 observações do mesmo release, indicador, ano, categoria e método; preserva a ordem solicitada. Diferenças usam o primeiro território como referência e só são calculadas para conjunto comparável. |
| \`GET /v1/rankings\` | Valores observados ordenados numericamente, competição \`1, 1, 3\`, desempate de exibição pelo ID territorial, cobertura e exclusões. O ranking não classifica a qualidade geral da saúde. |
| \`GET /v1/maps\` | Recebe também \`level\`; valida release, método, período, categoria e escopo; responde \`409 GEOMETRY_UNAVAILABLE\` enquanto não existir manifesto geográfico aprovado ligado ao release. |

Todos os endpoints exigem \`release_id\`. Os endpoints analíticos só aceitam anos integralmente cobertos pelo período do release, categoria \`all\` e nível municipal. Ano fora do release retorna \`422 PERIOD_NOT_SUPPORTED\`, categoria diferente retorna \`422 CATEGORY_NOT_SUPPORTED\` e nível ou território fora do escopo retorna \`409 SCOPE_NOT_APPROVED\`. Papel territorial explicitamente incompatível retorna \`409 INCOMPATIBLE_SCOPE\`; o serviço não consulta nem devolve observações de outro papel. Os endpoints usam períodos anuais, pois o schema aprovado persiste \`year\`.

## Consistência e cálculos

Perfil, comparação e ranking consultam views públicas \`serving.public_territories\`, \`public_indicators\`, \`public_observation_detail\` e \`public_release_coverage\`. Cada consulta inclui \`release_id\`; não há leitura de \`internal_metadata\`, candidatos ou tabelas-base pela API. O API reader já recebe SELECT nessas views. Consultas são parametrizadas, e cada operação usa número constante de consultas, sem N+1.

O perfil retorna somente observações realmente armazenadas no release. Um zero observado é \`"0"\`; uma ausência persistida conserva NULL, status e motivo. Se um território não tem linha para uma combinação, o perfil não fabrica uma observação. Na comparação, para manter a ordem e permitir o estado \`insufficient_data\`, a ausência de linha vira um item sem ID, com valor NULL e motivo técnico \`NO_APPROVED_OBSERVATION\`; isso não atribui causa à fonte nem cria um número.

Comparações usam uma única definição aprovada por indicador, exigem papel territorial compatível, categoria homologada e cobertura do scope do piloto. Só depois dessas validações a falta de uma observação pode resultar em item \`missing\` e comparabilidade \`insufficient_data\`; a quantidade de lacunas não pode exceder \`missing_count\` aprovado. Diferenças absolutas e percentuais são calculadas com \`Decimal\`; o primeiro território é a referência. Se a referência valer zero, a diferença absoluta continua disponível, o percentual é NULL e o status é \`division_by_zero\` com \`REFERENCE_VALUE_ZERO\`. Se houver falta ou incompatibilidade, \`differences\` fica vazio.

O ranking recebe \`scope_id\` igual ao campo \`scope\` registrado em \`release_coverage\` e \`level\` existente no catálogo. Portanto, o scope do piloto é \`two_municipality_pilot\`; não existe escopo Brasil. A cobertura precisa atingir ao menos 95% do denominador aprovado, os observados rankeáveis precisam corresponder ao \`valid_count\` armazenado e o resultado falha fechado se contagens divergirem. Zeros permanecem elegíveis. Posições são calculadas sobre todos os observados antes de cortar a lista em \`limit\` (máximo 100).

## Geometria e pendência

\`internal_metadata.territory_geometry\` é apenas um scaffold PostGIS privado com versão, hash e geometria. Não há aprovação nem relação dessa geometria com \`release_id\`; ela também não é concedida ao papel da API. O parâmetro obrigatório \`level\` faz parte do contrato runtime e do OpenAPI estático. O schema de sucesso planejado usa \`geo_version\`, \`format\`, \`url\`, \`sha256\`, \`join_key\` e \`level\`, conforme o contrato estático; esse schema não significa que exista resposta 200 atualmente. O endpoint não tenta ler a tabela privada, não retorna células sem manifesto e nunca usa geometria de outro release.

## Testes e limites

As regressões M2.4 cobrem perfil válido/ausente, ano fora do release, território/nível municipal, indicador/categoria não aprovados, ordem e duplicatas em comparação, papel incompatível sem retorno de valores substitutos, zero versus NULL, diferença Decimal, denominador zero, competição ranking, ordem estável, corte por limite, cobertura abaixo do gate, SQL parametrizado, paridade estrutural dos contratos de mapa e resposta sem geometria. O benchmark exige status e código de problema esperados, incluindo warmups. A integração usa fixtures sintéticas. O contrato M2.2/M2.3 permanece sem alteração nas rotas existentes.

O release atual só contém o piloto municipal de 2024 e I01, I06 e I07. Não há histórico mensal, geometria homologada, universo nacional ou agregação estadual/nacional. A API não calcula taxas agregadas. Uma observação ausente não revela por si só se uma combinação era esperada; somente ausências persistidas no release são reportadas como tal.
