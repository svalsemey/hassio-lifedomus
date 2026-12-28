# Contributing

Thank you for your interest in improving Lifedomus for Home Assistant.

## Code style and quality

- Strong typing everywhere; do not introduce untyped code or “Any” without necessity.
- No bare `except` and no `except Exception`; catch explicit exceptions.
- Docstrings required for modules, classes, and public methods/functions.
- Keep comments and docs in English.
- Avoid home-grown abstractions where Home Assistant helpers exist (e.g., DataUpdateCoordinator).
- Keep platform code lean and delegate parsing/transport to shared modules.
- Keep `quality_scale.yaml` in sync: update the status of a rule in the same PR that implements it.

## Static checks and linters

- Ruff: `ruff check .` and `ruff format .`
- mypy: `.venv/bin/mypy` (strict options of Home Assistant, configured in `pyproject.toml`); every overriding method carries `@override`
- hassfest: `python3 -m script.hassfest` (from a HA devcontainer or CI)
- Optional: `pyright`/`pylance` locally in your IDE

## Tests

- Tests use [`pytest-homeassistant`](https://pypi.org/project/pytest-homeassistant/), released with Home Assistant, and run on its latest stable version. The validation workflow also runs them on the minimum supported version (`homeassistant` in `hacs.json`), without comparing the snapshots.
- The gateway is simulated at the HTTP level (`FakeGateway` in `tests/conftest.py`); responses live in `tests/fixtures`. Device fixtures follow real gateway responses with anonymized labels and identifiers: never commit real data.
- Entity states are checked with snapshots (`tests/snapshots`); after an intended change or a new Home Assistant release, regenerate them with `.venv/bin/pytest --snapshot-update` and review the diff.
- Run them in a dedicated virtual environment. The second installation brings every package to the version Home Assistant pins; repeat both for a new release:

  ```shell
  uv venv .venv --python 3.14
  VIRTUAL_ENV=.venv uv pip install -U -r requirements_test.txt
  VIRTUAL_ENV=.venv uv pip install -r requirements_test.txt \
    -c .venv/lib/python3.14/site-packages/homeassistant/package_constraints.txt
  .venv/bin/pytest --cov
  ```

- A test can replace device fixtures through the `gateway_overrides` fixture, and give an endpoint a list of responses served in order.
- The certificate presented by the gateway is simulated by the `tls` fixture (`FakeTLS`): changing its `certificate` makes the requests pinning the previous one fail, like a reset or impersonated gateway.
- The config flow must stay fully covered, and every module above 95%.

## Local development

- Use a Home Assistant devcontainer or a test HA instance.
- Install dev requirements if needed (linters, mypy).
- Run Home Assistant with this custom integration under `custom_components/lifedomus/`.

## Commit and PR guidelines

- Use descriptive commit messages.
- Reference issues in commits/PRs when applicable.
- One feature/fix per PR is preferred.
- Add or update tests with every change and update docs (README, translations) as relevant.

## Security

- Do not submit secrets, real credentials, or private keys in issues or PRs.
- Redact sensitive values in logs and examples.

## Reporting issues

- Use the issue templates provided.
- Include HA version, integration version, gateway firmware, steps to reproduce, and logs with `custom_components.lifedomus: debug` enabled.
