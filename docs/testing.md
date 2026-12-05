# Test Environment Contract

The pytest suite is hermetic and must not depend on a developer's `.env`.

`tests/conftest.py` replaces the settings singleton with a test-only settings
class before importing the application. That class accepts direct init values
only, so neither dotenv nor exported shell variables are configuration sources:

- `.env` and exported shell settings are ignored;
- the provider is the deterministic Stub provider;
- database access is replaced by an in-memory fake session;
- Redis access is replaced by an in-memory no-op fake;
- Notion MCP, Notion read/write, and controlled web read are disabled;
- uvloop is used consistently with the production Uvicorn installation.

Production behavior is unchanged. When `APP_SETTINGS_ENV_FILE` is not set, the
application continues to load `.env`. A non-empty value may select another
settings file for composition-level use.

Pytest has a global 60-second timeout per test. A future deadlock therefore
fails with diagnostic output instead of blocking the suite indefinitely.

## Local and CI parity

Install both runtime and development dependencies, then run:

```bash
python -m pip install -r app/requirements.txt -r app/requirements-dev.txt
python -m pytest
```

The same command must pass with a real `.env` present in the repository root.
Tests must never contact Bedrock, OpenAI, Notion, Redis, or an external
PostgreSQL instance unless a dedicated integration test explicitly opts in.

## Dependency lock

`app/requirements.txt` pins every direct dependency with `==` and applies
`app/requirements.lock` as a constraints file, so the image and CI install the
locked versions. The lock targets Python 3.13 on linux/amd64 and is generated
with `uv` (verified with 0.13.10).

To change a dependency, edit `app/requirements.txt` and run `make lock`. Versions
already in the lock are kept unless a requirement forces another one; review the
lock diff before committing. `make lock-check` regenerates a copy and fails on any
difference (it needs network access). `tests/core/test_dependency_pins.py` checks
offline that every direct pin matches the lock.

The versions are those of the deployed image as of 2026-12-05, plus the packages
the agent runtime adds. The `Dockerfile` references its base image by the digest
of that build, checked by the same test file; change the digest only together
with the lock, as a reviewed step. This pins package versions and the base image,
not artifact hashes or operating-system packages installed by `apt-get`, so two
builds are not guaranteed to be byte-identical. Test-only tools in
`app/requirements-dev.txt` that are not runtime packages are not in the lock.

## Migration path note

The application image stores Alembic configuration at `app/alembic.ini`.
Deployment work in ORQ-20 must define the migration command explicitly, for
example `alembic -c app/alembic.ini upgrade head`, instead of assuming an
`alembic.ini` file at the image working-directory root.
