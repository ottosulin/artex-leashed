.PHONY: build run stop policy test check review clean distclean public-export

SHELL := /bin/bash
PUBLIC_DIR ?= dist/public

build:
	./scripts/build.sh

run:
	./scripts/run.sh

stop:
	./scripts/stop.sh

policy:
	./scripts/render-policy.sh

test:
	python3 -m unittest discover -s scripts/tests -t . -p 'test_*.py' -v

check:
	./scripts/check-host.sh

review:
	bash ./scripts/review-run.sh

clean: stop
	rm -rf .runtime policy/generated.cedar

distclean: clean
	docker volume rm -f artex-leashed-pgdata
	rm -rf data keys

public-export:
	./scripts/export-public.sh "$(PUBLIC_DIR)"
