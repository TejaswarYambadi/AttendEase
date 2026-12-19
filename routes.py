"""Route registration entry point used by the app factory.

The views live in feature blueprints (see blueprints/): `main` (index and the
app-wide error handlers), `auth`, `student`, `teacher`, `admin`, `account` and
`notifications`. Shared helpers are in utils/ (`utils.http`, `utils.decorators`);
the attendance policy, settings and notifications live in services/.
"""
from blueprints import register_blueprints


def register_routes(app):
    """Attach every AttendEase blueprint (routes and error handlers) to `app`."""
    register_blueprints(app)
