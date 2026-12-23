# CorridorKey dev stack — thin wrappers around scripts/*.sh.
# Run from the develop/ directory. `make help` lists the targets.

.PHONY: help up up-build auth node gpu down reset logs test lint keys admin \
        migrate bootstrap web-install shell-api shell-db

.DEFAULT_GOAL := help

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

up: ## Start the dev stack (API + web)
	./scripts/up.sh

up-build: ## Rebuild images and start the dev stack
	./scripts/up.sh --build

auth: ## Start the stack with the Supabase auth profile
	./scripts/up.sh --auth

node: ## Start the stack with the node agent
	./scripts/up.sh --node

gpu: ## Start the stack with GPU access for the API
	./scripts/up.sh --gpu

down: ## Stop the stack (volumes kept)
	./scripts/down.sh

reset: ## Stop the stack and DELETE all volume data
	./scripts/reset.sh

logs: ## Follow logs (extra args = services, e.g. make logs api)
	./scripts/logs.sh -f $(filter-out $@,$(MAKECMDGOALS))

test: ## Run the repo test suite (NO_GPU=1 skips GPU tests)
ifeq ($(NO_GPU),1)
	./scripts/test.sh --no-gpu
else
	./scripts/test.sh
endif

lint: ## Run ruff check + format check
	./scripts/lint.sh

keys: ## Generate secrets into .env
	./scripts/keys.sh --update-env

admin: ## Create a platform admin (EMAIL=you@example.com [PASSWORD=secret])
	@test -n "$(EMAIL)" || { echo "Usage: make admin EMAIL=you@example.com [PASSWORD=secret]" >&2; exit 1; }
	./scripts/admin.sh "$(EMAIL)" "$(PASSWORD)"

migrate: ## Run database migrations manually
	./scripts/migrate.sh

bootstrap: ## First-time setup: .env + secrets + build + start
	./scripts/bootstrap.sh

web-install: ## Re-run npm install in the web container's node_modules volume
	docker compose exec web npm install

shell-api: ## Open a shell in the API container
	docker compose exec api bash

shell-db: ## Open psql on the database
	docker compose exec db sh -c 'psql -U supabase_admin -d "$${POSTGRES_DB:-corridorkey}"'