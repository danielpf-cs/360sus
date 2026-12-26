-- Half-even ties, explicit zero, and invalid denominators.
with cases(n, d, expected) as (
    values (1::hugeint, 200000000000::hugeint, 0.00000000::decimal(28,8)),
           (3, 200000000000, 0.00000002), (0, 1000, 0.00000000),
           (5, 0, null), (null, 1000, null), (1, 3, 333.33333333)
)
select * from cases
where {{ rate_per_thousand('n','d') }} is distinct from expected
