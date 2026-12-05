# Contributing to web-ai-local-mcp

Contributions, bug reports, and feature ideas are welcome!

## Development Setup

### macOS / Linux
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

## Guidelines

- Keep the server lightweight with minimal external dependencies.
- Never hardcode personal paths, usernames, volume names, or secrets.
- Keep changes cross-platform: guard OS-specific behaviour with `sys.platform` / `IS_WINDOWS` instead of assuming macOS.
- Verify syntax before opening a PR:
  ```bash
  # Windows
  .venv\Scripts\python.exe -m py_compile server.py safety.py skills_scanner.py activity_monitor.py
  powershell -NoProfile -Command "$e=$null;$t=$null;[System.Management.Automation.Language.Parser]::ParseFile((Resolve-Path .\start.ps1),[ref]$t,[ref]$e)|Out-Null;$e"

  # macOS
  .venv/bin/python -m py_compile server.py safety.py skills_scanner.py activity_monitor.py
  bash -n start.sh
  ```
- Any new route that exposes local logs or sensitive diagnostics must enforce `is_local_only_request(request)`.
