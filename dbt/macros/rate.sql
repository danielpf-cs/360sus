{% macro rate_per_thousand(numerator, denominator) %}
-- Integer arithmetic, eight decimal places, round-half-even (same as M0).
case when {{ numerator }} is not null and {{ denominator }} > 0 then
    cast(
        cast(
            (({{ numerator }}::hugeint * 100000000000) // nullif({{ denominator }}::hugeint, 0))
            + case
                when 2 * (({{ numerator }}::hugeint * 100000000000) % nullif({{ denominator }}::hugeint, 0)) > {{ denominator }}
                  or (2 * (({{ numerator }}::hugeint * 100000000000) % nullif({{ denominator }}::hugeint, 0)) = {{ denominator }}
                      and ((({{ numerator }}::hugeint * 100000000000) // nullif({{ denominator }}::hugeint, 0)) % 2) = 1)
                then 1 else 0
              end
            as decimal(28,0)) * 0.00000001::decimal(9,8)
        as decimal(28,8))
    else null
end
{% endmacro %}
