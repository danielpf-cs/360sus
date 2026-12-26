with obs as (select * from {{ ref('observations') }})
select o.lineage_key, 'geography' as input_role,
       'municipalities-uf-' || left(o.ibge7, 2) as source_partition, t.geo_sha256 as source_sha256
from obs o join {{ ref('stg_territory') }} t using (ibge7)
union all
select lineage_key, 'population', 'population-2024-pilot', '{{ var("population_sha") }}'
from obs where indicator_id in ('I01', 'I07')
union all
select lineage_key, 'beds', 'beds-2024', '{{ var("beds_sha") }}'
from obs where indicator_id in ('I06', 'I07')
