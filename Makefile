# Makefile for Basaltwater development tasks
.PHONY: suite-check check check-fast check-ci test test-verbose browser-test web-rehearsal panel-dev panel-build panel-typecheck panel-watch panel-check coverage help clean compile dev-check docs-check brand-check package-check artifact-check

SUITE ?=
TEST ?=
TEST_ARGS ?=
JOBS ?= 1
TIMINGS_JSON ?=
BROWSER_ARGS ?=
PANEL_ARGS ?=
PANEL_TSC = node panel-client/node_modules/typescript/bin/tsc --project panel-client
TEST_SELECTION = $(foreach suite,$(SUITE),--suite $(suite)) $(TEST)
RUN_ARGS = --jobs $(JOBS) $(TEST_ARGS)
FULL_CHECKS = suite-check compile docs-check brand-check package-check artifact-check

# Default target
help:
	@echo "Basaltwater development tasks:"
	@echo ""
	@echo "  make check-fast        Run local checks and smoke tests (or selected SUITE/TEST)"
	@echo "  make check             Run all checks and the default test suite"
	@echo "  make check-ci          Run all checks and the full suite once with coverage"
	@echo "  make test              Run all tests (concise output, shows failures only)"
	@echo "  make test-verbose      Run all tests with full verbose output"
	@echo "  make test TEST=name    Run specific test file (e.g., TEST=test_scrub_par2)"
	@echo "  make test SUITE=web    Run a named suite; space-separated suites may be combined"
	@echo "  make compile           Check all Python files compile"
	@echo "  make suite-check       Check that every test module belongs to a suite"
	@echo "  make dev-check         Check selected Python and development modules"
	@echo "  make docs-check        Check CLI documentation, Markdown links and skill navigation"
	@echo "  make brand-check       Check generated identity assets are current"
	@echo "  make package-check     Check package launcher metadata"
	@echo "  make artifact-check    Build, install, and smoke-test the wheel"
	@echo "  make browser-test      Local intensive Chromium/Firefox checks (never run by CI)"
	@echo "  make web-rehearsal     Check example releases and page measurements on loopback"
	@echo "  make panel-dev         Local panels with sample data, simulated actions and reload"
	@echo "  make panel-build       Compile the panel TypeScript with the local compiler"
	@echo "  make panel-watch       Recompile the panel client as you edit"
	@echo "  make panel-typecheck   Check panel TypeScript without emitting files"
	@echo "  make panel-check       Verify committed panel scripts against a clean build"
	@echo "  make clean             Remove Python cache files"
	@echo "  make help              Show this help message"
	@echo ""
	@echo "Examples:"
	@echo "  make check-fast              # Quick edit/test loop; no wheel build"
	@echo "  make check-ci                # Serial full check matching branch CI (default for VMs)"
	@echo "  make -j2 check-ci JOBS=auto  # Large host (>4 CPUs, >8 GiB free): overlap checks + safe workers"
	@echo "  make test                    # Concise output, shows summary only"
	@echo "  make test-verbose            # Full test names and all output"
	@echo "  make test TEST=test_scrub_par2"
	@echo "  make test TEST=service_tools/test_storage_ops"
	@echo '  make test SUITE="web network" TEST_ARGS="--durations 20"'
	@echo '  make panel-dev PANEL_ARGS="--surface pairing"'
	@echo "  make test TEST='test_publishing*' JOBS=auto"
	@echo "  make coverage          Run the default suite with branch coverage"

# Full verification with or without coverage. CI does not repeat the suite.
check: $(FULL_CHECKS) test

check-ci: $(FULL_CHECKS) coverage

# Use smoke tests by default; explicit selections replace that default.
check-fast: dev-check suite-check compile docs-check package-check
	@python3 run_tests.py $(if $(strip $(TEST_SELECTION)),$(TEST_SELECTION),--suite smoke) $(RUN_ARGS)

docs-check:
	@python3 scripts/check_cli_docs.py
	@python3 scripts/check_doc_links.py
	@python3 scripts/check_agent_skills.py

brand-check:
	@python3 scripts/export_brand.py --check

package-check:
	@python3 scripts/check_package_metadata.py

artifact-check:
	@python3 scripts/check_wheel_artifact.py

# Run all tests, or combine explicit modules and domain suites.
test: dev-check
	@python3 run_tests.py $(TEST_SELECTION) $(RUN_ARGS)

# Explicit developer-machine qualification. No payload downloads or package
# installation, and deliberately not a dependency of check/check-ci/coverage.
browser-test:
	@python3 scripts/run_browser_tests.py $(BROWSER_ARGS)

web-rehearsal:
	@python3 -m tests.browser.web_release

panel-dev:
	@python3 scripts/panel_dev.py $(PANEL_ARGS)

panel-build:
	@$(PANEL_TSC)

panel-typecheck:
	@$(PANEL_TSC) --noEmit

panel-watch:
	@$(PANEL_TSC) --watch

panel-check:
	@npm --prefix panel-client run check:ci

# Run the default suite with reproducible branch coverage reporting. The
# optional dev dependency is intentionally separate from the normal check.
coverage: dev-check suite-check
	python3 -m coverage erase
	python3 -m coverage run run_tests.py --jobs $(JOBS) --durations 10 $(if $(TIMINGS_JSON),--timings-json "$(TIMINGS_JSON)")
	python3 -m coverage combine --quiet
	python3 -m coverage report --show-missing

# Run all tests with verbose output
test-verbose: dev-check
	@python3 run_tests.py -v $(TEST_SELECTION) $(TEST_ARGS)

# Catch a new test module that no suite selects before a long run.
suite-check:
	@python3 scripts/test_inventory.py --suites

# Dependency discovery never installs packages or changes the runtime.
dev-check:
	@python3 scripts/check_development.py dependencies

# Check maintained Python only, preserving managed applications and dependencies.
compile:
	@python3 scripts/check_development.py compile

# Clean Python cache files
clean:
	@echo "Cleaning Python cache files..."
	@find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	@find . -type f -name "*.pyc" -delete
	@find . -type f -name "*.pyo" -delete
	@echo "Clean complete"
