select ibge7, year, population, method, reference_date, status, source_sha256
from {{ silver_table('fact_population') }}
