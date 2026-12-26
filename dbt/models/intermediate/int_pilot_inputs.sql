-- Stocks are not summed across months; Silver has December only.
with beds as (
    select ibge7, sum(sus_count)::hugeint as sus_beds, count(*) as bed_rows
    from {{ ref('stg_beds') }}
    where competence = date '2024-12-01'
    group by ibge7
)
select t.ibge7, t.uf, t.name, t.geo_sha256,
       p.population, p.status as population_status, p.reference_date as population_reference,
       b.sus_beds, coalesce(b.bed_rows, 0) as bed_rows
from {{ ref('stg_territory') }} t
left join {{ ref('stg_population') }} p
  on t.ibge7 = p.ibge7 and p.year = 2024
left join beds b on t.ibge7 = b.ibge7
where t.ibge7 in ('5208707', '3170206')
