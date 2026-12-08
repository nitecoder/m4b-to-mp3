PYTHON ?= python3

.PHONY: test clean

test:
	$(PYTHON) -m unittest discover -s tests -v

clean:
	find . \( -path './.git' -o -path './.venv' \) -prune -o -type d -name '__pycache__' -prune -exec rm -rf {} +
	find . \( -path './.git' -o -path './.venv' \) -prune -o -type f \( -name '*.pyc' -o -name '*.pyo' \) -exec rm -f {} +
