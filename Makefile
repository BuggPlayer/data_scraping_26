.PHONY: install test lint run docker
install:
	pip install -r requirements.txt -r requirements-dev.txt
test:
	pytest -q --cov=core --cov=app
lint:
	ruff check .
run:
	python3 app.py
docker:
	docker compose up --build
