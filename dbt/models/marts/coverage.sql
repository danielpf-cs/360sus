-- Coverage is availability inside the TWO-city pilot, not source completeness.
select indicator_id, year, 'two_municipality_pilot' as scope,
       2::integer as expected_count, count(*)::integer as eligible_count,
       count(*) filter (where value_status = 'provisional')::integer as provisional_count,
       count(*) filter (where value_status = 'missing')::integer as missing_count,
       0::integer as approved_count
from {{ ref('observations') }}
group by indicator_id, year
