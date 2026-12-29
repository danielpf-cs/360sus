SHELL := /bin/bash
.DEFAULT_GOAL := help

PYTHON ?= python3
VENV_PY := .venv/bin/python

.PHONY: help setup test-unit test-integration test-geospatial validate-m252-postgis test benchmark-geo check dev dev-down

help: ## Lista os comandos de desenvolvimento
	@awk 'BEGIN {FS = ":.*##"} /^[a-zA-Z_-]+:.*##/ {printf "%-20s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

setup: ## Cria .venv, instala extras do projeto e gera .env local se ausente
	@$(PYTHON) scripts/devx.py setup

test-unit: ## Executa a suíte local sem DSNs de banco herdados
	@$(VENV_PY) scripts/devx.py test-unit

test-integration: ## Executa testes PostgreSQL em container efêmero
	@$(VENV_PY) scripts/devx.py test-integration

test-geospatial: ## Executa regressões geoespaciais em PostGIS efêmero
	@$(VENV_PY) scripts/devx.py test-geospatial

validate-m252-postgis: ## Carrega, aprova e consulta candidato nacional somente em PostGIS descartável
	@test -n "$(CANDIDATE)" || (echo 'Use: make validate-m252-postgis CANDIDATE=/caminho/para/candidato'; exit 2)
	@$(VENV_PY) scripts/devx.py validate-m252-postgis --candidate "$(CANDIDATE)"

test: test-unit test-integration test-geospatial ## Executa unitários, PostgreSQL e PostGIS

benchmark-geo: ## Executa 800 requisições geoespaciais contra fixture efêmera sintética
	@$(VENV_PY) scripts/devx.py benchmark-geo

check: ## Verifica compilação, dependências e testes da automação DX
	@$(VENV_PY) scripts/devx.py check

dev: ## Inicia PostgreSQL persistente e API local
	@$(VENV_PY) scripts/devx.py dev-up

dev-down: ## Para os serviços locais e preserva o volume PostgreSQL
	@$(VENV_PY) scripts/devx.py dev-down
