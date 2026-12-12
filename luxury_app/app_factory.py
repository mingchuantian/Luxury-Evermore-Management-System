"""Builds the web program: the core site, and — when TOOLS_URL is set — the tools site.

app.py calls create_app() and runs the result exactly as before (one process, one port).
Requests are split by domain (sites/common.HostDispatcher); see ARCHITECTURE.md.
"""

import os

from .sites.common import HostDispatcher, SiteConfig, link_sites
from .sites.core import create_core_app
from .sites.deps import build_deps, start_background_jobs
from .sites.registry import CORE, TOOLS


def create_app(start_jobs: bool = True, db=None, cfg: SiteConfig = None):
    secret_key = (os.getenv("FLASK_SECRET") or "").strip()
    if len(secret_key) < 32:
        raise RuntimeError(
            "FLASK_SECRET must be set to a random value of at least 32 characters."
        )
    if db is None:
        from db import get_db
        db = get_db()
    cfg = cfg or SiteConfig.from_env()
    deps = build_deps(db)

    app = create_core_app(deps, secret_key, cfg)
    app.le_tools_app = None
    if cfg.split:
        from .sites.tools import create_tools_app
        tools = create_tools_app(deps, secret_key, cfg)
        link_sites(app, tools, TOOLS)          # core knows the tools URLs (and redirects there)
        link_sites(tools, app, CORE)           # and the other way round
        app.wsgi_app = HostDispatcher(app.wsgi_app, tools, cfg)
        app.le_tools_app = tools

    if start_jobs:
        start_background_jobs(deps)
    return app
