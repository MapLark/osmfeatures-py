SHELL := /bin/bash

VENV_DIR := $(CURDIR)/.venv
VENV_PY := $(VENV_DIR)/bin/python3
VENV_PIP := $(VENV_DIR)/bin/pip
PREVIEW_DIR := $(CURDIR)/src/osmfeatures/mcp/preview

.PHONY: preview setup test clean

preview:
	@test -d "$(PREVIEW_DIR)/node_modules" || npm --prefix "$(PREVIEW_DIR)" ci
	npm --prefix "$(PREVIEW_DIR)" run build

setup: preview
	python3 -m venv $(VENV_DIR)
	source $(VENV_DIR)/bin/activate
	$(VENV_PIP) install -e ".[all,test]"

test: setup
	$(VENV_PY) -m pytest tests/ -v

clean:
	rm -rf $(VENV_DIR)