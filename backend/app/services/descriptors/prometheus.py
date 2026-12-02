"""Share endpoint resolution with downloadable collectors."""
from app.core.shared_path import ensure_shared_path

ensure_shared_path()

from connectors.prometheus import (  # noqa: E402,F401
    find_prometheus_service,
    find_prometheus_url,
)
