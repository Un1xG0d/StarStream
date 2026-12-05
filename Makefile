# StarStream commands. Run `make` on its own to see this list.
#
# On the Raspberry Pi:   make install   (first time, and to repair)
# On a Mac or PC:        make dev       (runs the dashboard without a receiver)

SERVICES := starstream starstream-tunnel starstream-notify
PYTHON := .venv/bin/python

.DEFAULT_GOAL := help
.PHONY: help install configure start stop restart status logs update doctor test lint dev

help:
	@echo "StarStream"
	@echo ""
	@echo "  make install     Install or repair everything on the Raspberry Pi (safe to repeat)"
	@echo "  make configure   Set the dashboard password and station name"
	@echo "  make start       Start the services"
	@echo "  make stop        Stop the services"
	@echo "  make restart     Restart the services (after editing .env)"
	@echo "  make status      Show whether the services are running"
	@echo "  make logs        Follow the service logs (Ctrl+C to leave)"
	@echo "  make update      Get the latest version and apply it"
	@echo "  make doctor      Check the receiver, GPS, programs and configuration"
	@echo ""
	@echo "  make dev         Run the dashboard on this computer (development)"
	@echo "  make test        Run the automated tests (development)"
	@echo "  make lint        Check Python style with Ruff (development)"

install:
	@bash scripts/install.sh

configure: $(PYTHON)
	@$(PYTHON) scripts/configure.py

start:
	sudo systemctl start $(SERVICES)

stop:
	sudo systemctl stop $(SERVICES)

restart:
	sudo systemctl restart $(SERVICES)

status:
	@systemctl --no-pager --lines=0 status $(SERVICES) || true

logs:
	journalctl -f -n 50 -u starstream -u starstream-tunnel -u starstream-notify

# --ff-only refuses to continue if local changes would need a merge, so nothing is overwritten.
update:
	git pull --ff-only
	@bash scripts/install.sh

doctor: $(PYTHON)
	@$(PYTHON) scripts/doctor.py

# Development: creates the environment when needed, then runs the app in the foreground.
# Port 8000 avoids needing root for privileged port 80 on a laptop.
dev: $(PYTHON)
	@$(PYTHON) -c "import flask" 2>/dev/null || $(PYTHON) -m pip install -r requirements-dev.txt
	STARSTREAM_PORT=$${STARSTREAM_PORT:-8000} $(PYTHON) web.py

test: $(PYTHON)
	@$(PYTHON) -c "import pytest" 2>/dev/null || $(PYTHON) -m pip install -r requirements-dev.txt
	$(PYTHON) -m pytest tests

lint: $(PYTHON)
	@$(PYTHON) -m ruff --version >/dev/null 2>&1 || $(PYTHON) -m pip install -r requirements-dev.txt
	$(PYTHON) -m ruff check .

$(PYTHON):
	python3 -m venv .venv
	$(PYTHON) -m pip install --quiet --upgrade pip
	$(PYTHON) -m pip install --quiet -r requirements.txt
