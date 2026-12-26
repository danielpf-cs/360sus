with expected as (
    select * from (values ('5208707'),('3170206')) t(ibge7)
    cross join (values ('I01'),('I06'),('I07')) i(indicator_id)
), actual as (
    select ibge7, indicator_id, count(*) as n
    from {{ ref('observations') }}
    group by all
)
select * from expected full join actual using (ibge7, indicator_id)
where n is distinct from 1 or expected.ibge7 is null
