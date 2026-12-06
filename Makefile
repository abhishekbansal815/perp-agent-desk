# Common commands. Inside WSL/Linux/macOS. `make help` lists them.
DC = docker compose
API = $(DC) exec api

.PHONY: help up down logs test eval eval-offline backfill feed kill rearm status setup-testnet account reconcile

help:            ## show commands
	@grep -E '^[a-z-]+:.*##' Makefile | sed 's/:.*## /\t/'

up:              ## start db + api + web (paper venue). Add LOCAL=1 to also start Ollama for free_local
	$(DC) $(if $(LOCAL),--profile local,) up -d --build

down:            ## stop everything
	$(DC) down

logs:            ## follow API logs
	$(DC) logs -f api

test:            ## unit + integration tests (needs the db container)
	$(API) sh -c "DATABASE_URL=postgresql://desk:desk@db:5432/desk_test pytest -q"

eval:            ## chat eval suite on the free AND paid tiers (paid is skipped without a key)
	$(API) sh -c "EVAL_DATABASE_URL=postgresql://desk:desk@db:5432/desk_eval python -m evals.run --profiles free,paid"

eval-offline:    ## eval suite with the deterministic scripted model (no network)
	$(API) sh -c "EVAL_DATABASE_URL=postgresql://desk:desk@db:5432/desk_eval python -m evals.run --profiles scripted"

backfill:        ## 30 days of candles + funding (idempotent, resumable)
	$(API) desk backfill --days 30

kill:            ## kill switch from the command line (add FLATTEN=1 to close positions)
	$(API) desk kill $(if $(FLATTEN),--flatten,)

rearm:           ## re-arm after a kill
	$(API) desk rearm

status:          ## desk + feed status
	$(API) desk status

account:         ## read the venue account of the active network
	$(API) desk account

reconcile:       ## compare local book with the venue
	$(API) desk reconcile

alert-test:      ## send a test alert (Telegram if TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are set, else logs only)
	$(DC) exec api desk alert-test

setup-testnet:   ## create a FREE Lighter testnet account + API key (writes .env.testnet.local). Re-run to resume.
	$(DC) run --rm --user "$$(id -u):$$(id -g)" -e HOME=/tmp -v "$(PWD)":/repo -w /repo api python backend/scripts/setup_testnet_account.py $(ARGS)
