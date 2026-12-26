{% macro silver_table(name) %}
read_parquet('{{ env_var("SUS360_SILVER_DIR") | replace("'", "''") }}/{{ name }}.parquet')
{% endmacro %}
