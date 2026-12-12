"""The core site (bagradar.com): inventory, sales, money, analytics, accounts, settings.

Login: the classic username/password session, logged out after 20 minutes without activity
(auth.require_login). In single-site mode (no TOOLS_URL) it also serves every tools feature.
"""

from datetime import timedelta
from pathlib import Path

from flask import Flask

from ..auth import require_login
from ..security import init_csrf
from . import registry
from .common import SiteConfig, init_base, install_nav

TEMPLATES = Path(__file__).absolute().parents[2] / "templates"
IDLE_MINUTES = 20


def create_core_app(deps, secret: str, cfg: SiteConfig) -> Flask:
    app = Flask("luxury_app", template_folder=str(TEMPLATES))
    init_base(app, secret, registry.CORE, cfg)
    app.permanent_session_lifetime = timedelta(minutes=IDLE_MINUTES)
    init_csrf(app)

    from ..routes.auth import register as register_auth
    register_auth(app, deps.users)                          # /login, /logout, /setup (first Admin)
    for feature in registry.features(registry.CORE, split=cfg.split):
        if feature.register:
            feature.register(app, deps)

    install_nav(app, registry.CORE, cfg)
    require_login(app, deps.users, idle_minutes=IDLE_MINUTES)
    return app
