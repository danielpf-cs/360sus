with counts as (
    select lineage_key, count(*) as n, count(distinct input_role) as roles,
           count(*) filter (where input_role='geography') as geo,
           count(*) filter (where input_role='population') as pop,
           count(*) filter (where input_role='beds') as beds,
           count(*) filter (where not regexp_full_match(source_sha256, '[0-9a-f]{64}') or source_sha256 is null) as bad
    from {{ ref('observation_lineage') }}
    group by lineage_key
)
select o.lineage_key
from {{ ref('observations') }} o left join counts c using (lineage_key)
where n is null or n != roles or geo != 1 or bad != 0
   or pop != case when indicator_id in ('I01','I07') then 1 else 0 end
   or beds != case when indicator_id in ('I06','I07') then 1 else 0 end
