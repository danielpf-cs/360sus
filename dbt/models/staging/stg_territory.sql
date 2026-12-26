select ibge7, uf, name, geo_basis, geo_sha256
from {{ silver_table('dim_territory') }}
