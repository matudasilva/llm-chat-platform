check-guardrails:
	python -m app.scripts.guardrails_scan

# Dependency lock (docs/testing.md). Pins already in the lock are kept unless
# app/requirements.txt requires another version.
LOCK_COMPILE = grep -v '^-c ' app/requirements.txt | uv pip compile - \
	--python-version 3.13 --python-platform x86_64-unknown-linux-gnu \
	--no-header --no-annotate --quiet

lock:
	$(LOCK_COMPILE) -o app/requirements.lock

# Leaves its temporary copy behind for inspection.
lock-check:
	tmp=$$(mktemp) && cp app/requirements.lock "$$tmp" && \
	$(LOCK_COMPILE) -o "$$tmp" >/dev/null && \
	diff -u app/requirements.lock "$$tmp"
