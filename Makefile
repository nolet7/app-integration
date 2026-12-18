.PHONY: install crm sync test eval fixtures sample-data smoke docker-up docker-down

install:
	python -m pip install -r requirements.txt

crm:            ## Forcefield CRM on :8001
	uvicorn salesforce_clone.main:app --port 8001 --reload

sync:           ## sync service + dashboard on :8000
	python -m app.cli init-db && uvicorn app.main:app --port 8000 --reload

test:
	pytest -q

eval:           ## replay harness with quality gates
	python -m evals.replay

fixtures:       ## re-record contract-test responses from the CRM clone
	python scripts/record_fixtures.py

sample-data:
	python scripts/make_sample_data.py

smoke:          ## post-deploy smoke test against running services
	python -m app.cli smoke --url http://localhost:8000

docker-up:
	docker compose up --build -d

docker-down:
	docker compose down
