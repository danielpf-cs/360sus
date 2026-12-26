select * from {{ ref('coverage') }}
where expected_count != 2 or eligible_count != expected_count
   or provisional_count + missing_count != eligible_count or approved_count != 0
