with inputs as (
    select *, {{ rate_per_thousand('sus_beds', 'population') }} as rate
    from {{ ref('int_pilot_inputs') }}
), observations as (
    select ibge7, 'I01' as indicator_id, 'resident' as territorial_role,
           case when population_status = 'observed' then population end::decimal(28,8) as value,
           null::decimal(28,8) as numerator, null::decimal(28,8) as denominator,
           population_reference as reference_date
    from inputs
    union all
    select ibge7, 'I06', 'service_location', sus_beds::decimal(28,8),
           null::decimal(28,8), null::decimal(28,8), null::date
    from inputs
    union all
    select ibge7, 'I07', 'service_location',
           case when population_status = 'observed' then rate end,
           case when rate is not null and population_status = 'observed' then sus_beds end::decimal(28,8),
           case when rate is not null and population_status = 'observed' then population end::decimal(28,8),
           null::date
    from inputs
)
select ibge7, 2024::smallint as year, indicator_id, territorial_role,
       'all' as category_code, 'pilot-gold-v1' as method_version,
       value, numerator, denominator, reference_date,
       case when value is null then 'missing' else 'provisional' end as value_status,
       case when value is null then 'INPUT_MISSING' else 'EXTERNAL_RECONCILIATION_PENDING' end as reason_code,
       '{{ var("silver_bundle") }}' as silver_bundle_id,
       sha256('{{ var("silver_bundle") }}' || ':' || ibge7 || ':2024:' || indicator_id || ':pilot-gold-v1') as lineage_key
from observations
