-- Internal reconciliation only; not validation against external official totals.
with expected as (
    select t.ibge7, p.population, b.sus_beds
    from {{ ref('stg_territory') }} t
    left join {{ ref('stg_population') }} p on t.ibge7=p.ibge7 and p.year=2024 and p.status='observed'
    left join (
        select ibge7, sum(sus_count) as sus_beds
        from {{ ref('stg_beds') }} where competence=date '2024-12-01'
        group by ibge7
    ) b on t.ibge7=b.ibge7
    where t.ibge7 in ('5208707','3170206')
)
select o.*
from {{ ref('observations') }} o join expected e using (ibge7)
where (indicator_id='I01' and value is distinct from e.population)
   or (indicator_id='I06' and value is distinct from e.sus_beds)
   or (indicator_id='I07' and (value is distinct from {{ rate_per_thousand('e.sus_beds','e.population') }}
       or numerator is distinct from case when e.population>0 then e.sus_beds end
       or denominator is distinct from case when e.sus_beds is not null and e.population>0 then e.population end))
