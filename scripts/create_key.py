"""Issue an API key; prints it once on stdout. Usage: create_key.py --tenant demo [--name cli]

Run from the repo root: uv run --project proxy python scripts/create_key.py --help
Reads DATABASE_URL (and API_KEY_PEPPER) from the environment or ./.env.
"""

from gateway.provisioning import create_key_main

if __name__ == "__main__":
    raise SystemExit(create_key_main())
