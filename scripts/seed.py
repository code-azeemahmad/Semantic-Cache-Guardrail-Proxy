"""Create a tenant with its default policy (idempotent). Usage: seed.py [--name demo]

Run from the repo root: uv run --project proxy python scripts/seed.py --help
Reads DATABASE_URL (and API_KEY_PEPPER) from the environment or ./.env.
"""

from gateway.provisioning import seed_main

if __name__ == "__main__":
    raise SystemExit(seed_main())
