# Agent contract -- see ~/Code/_std/AGENTS.base.md
# stitchlabos-config: Klipper macros, Moonraker components and Wi-Fi scripts
# for StitchLabOS. No uv project of its own: tests run in uv's throwaway
# environments (Python 3.13, like the meta repo's make test-wifi).
.PHONY: setup dev test test-sim lint check help
.DEFAULT_GOAL := help

PYTEST = PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.13 --with pytest \
	pytest -q -p no:cacheprovider

setup:   ## nothing to install; uv provides the test environments
	@echo "nothing to set up: uv provides the test environments"

dev:     ## no local server; the macros run in Klipper (make test-sim)
	@echo "no dev server: run make test-sim, or the meta repo's make sim"

test:    ## unit tests for the Moonraker components (no Moonraker needed)
	$(PYTEST) tests

test-sim:  ## embroidery macros in a private virtual Klipper printer (Docker, about 10 min)
	sim/run.sh

lint:    ## static checks of the test code
	uvx ruff check tests sim

check: lint test  ## gate before every commit (test-sim needs Docker, run it separately)

help:
	@grep -E '^[a-z][a-z-]*:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  make %-9s %s\n", $$1, $$2}'
