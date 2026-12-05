# Contributing to web-ai-local-mcp

Contributions, bug reports, and feature ideas are welcome!

## Development Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

## Guidelines

- Keep the server lightweight with minimal external dependencies.
- Never hardcode personal paths, usernames, volume names, or secrets.
- Verify syntax before opening a PR:
  ```bash
  .venv/bin/python -m py_compile server.py safety.py skills_scanner.py activity_monitor.py
  bash -n start.sh
  ```
- Any new route that exposes local logs or sensitive diagnostics must enforce `is_local_only_request(request)`.
