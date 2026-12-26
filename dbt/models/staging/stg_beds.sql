select ibge7, cnes, competence, bed_type, bed_specialty, existing_count, sus_count, source_sha256
from {{ silver_table('fact_bed_month') }}
