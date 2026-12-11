# Contributing to Patchloop

Use Python 3.12 or later and run the tests from the checkout.

```sh
python -m pip install '.[dev]'
python -m pytest -q
```

Use temporary Git repositories and simulated agent CLIs in automated tests. Test resume or retry behavior when a change affects persisted runs. Use an authenticated agent only for manual smoke tests against disposable repositories with synthetic data.

Keep project-specific commands in project configuration or test fixtures. Patchloop should run with the same workflow regardless of repository name or technology stack.
