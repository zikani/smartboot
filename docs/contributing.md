# Contributing to SmartBoot

Thank you for contributing to SmartBoot!

## Development Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Coding Standards

- Keep core logic in `core/` strictly decoupled from PyQt6 widgets in `gui/`.
- Never invoke `subprocess.run(..., shell=True)` — always pass explicit argument lists and validate device paths.
- Never return simulated or hardcoded dummy devices from `USBManager`.
- Use typed dataclasses from `core/models.py`.

## Running Tests & Syntax Checks

```bash
python3 -m unittest discover -s tests -v
npm run lint
```

All new parsers, formatters, and boot sector helpers should include unit tests using temporary binary images or deterministic subprocess mocks where hardware access is required.
