select *
from {{ ref('observations') }}
where ibge7 not in ('5208707','3170206') or year != 2024
   or indicator_id not in ('I01','I06','I07')
   or ibge7 is null or indicator_id is null or year is null
   or (value_status = 'missing' and (value is not null or numerator is not null or denominator is not null))
   or (value_status = 'provisional' and (value is null or value < 0 or reason_code is distinct from 'EXTERNAL_RECONCILIATION_PENDING'))
   or (value_status = 'missing' and reason_code is distinct from 'INPUT_MISSING')
   or (indicator_id = 'I01' and value_status = 'provisional' and value <= 0)
   or (indicator_id = 'I07' and value_status = 'provisional' and
       (numerator is null or numerator < 0 or denominator is null or denominator <= 0
        or value is distinct from {{ rate_per_thousand('numerator', 'denominator') }}))
