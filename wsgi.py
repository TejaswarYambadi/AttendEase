"""WSGI entry point for production servers, e.g. `waitress-serve wsgi:app`.

Also lets the `flask` CLI find the app automatically (`flask init-db`,
`flask create-admin ...`). Configuration comes from the environment / .env.
"""
from dotenv import load_dotenv

from app import create_app

load_dotenv()
app = create_app()
