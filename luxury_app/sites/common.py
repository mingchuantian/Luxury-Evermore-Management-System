"""Pieces both sites share: settings, host dispatch, cross-site links, the menu.

Settings (server .env):
  TOOLS_URL         e.g. https://tools.bagradar.com — setting it turns the split on.
                    Not set = single-site mode: the core site serves every feature (as before).
  CORE_URL          e.g. https://bagradar.com (default: TOOLS_URL without the "tools." prefix)
  TOOLS_LOGIN_DAYS  how long one tools-site login lasts on a device (default 3)

How a request finds its site: nginx passes the visited domain in the Host header
(`proxy_set_header Host $host;`); HostDispatcher sends tools.* to the tools app, the rest to core.

Cross-site links: each site also knows the other site's URLs as "foreign" endpoints, so
url_for('item_detail', ...) still works on a tools page and a visit to a path that belongs to the
other site is redirected there (308 keeps POST bodies, so old bookmarks and open pages keep working).
"""

import hashlib
import hmac
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlsplit

from flask import redirect, request, session

from . import registry


@dataclass(frozen=True)
class SiteConfig:
    core_url: str = ""
    tools_url: str = ""
    login_days: int = 3

    @property
    def split(self) -> bool:
        return bool(self.tools_url)

    @property
    def core_host(self) -> str:
        return _host_of(self.core_url)

    @property
    def tools_host(self) -> str:
        return _host_of(self.tools_url)

    def base(self, site: str) -> str:
        return (self.tools_url if site == registry.TOOLS else self.core_url).rstrip("/")

    @classmethod
    def from_env(cls) -> "SiteConfig":
        tools_url = (os.getenv("TOOLS_URL") or "").strip().rstrip("/")
        core_url = (os.getenv("CORE_URL") or "").strip().rstrip("/")
        if tools_url and not core_url:
            parts = urlsplit(tools_url)
            host = parts.netloc[len("tools."):] if parts.netloc.startswith("tools.") else parts.netloc
            core_url = f"{parts.scheme}://{host}"
        try:
            days = max(1, int((os.getenv("TOOLS_LOGIN_DAYS") or "3").strip()))
        except ValueError:
            days = 3
        return cls(core_url=core_url, tools_url=tools_url, login_days=days)


def _host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower() if url else ""


def request_host(environ) -> str:
    raw = (environ.get("HTTP_X_FORWARDED_HOST") or environ.get("HTTP_HOST") or "").split(",")[0].strip()
    return raw.rsplit(":", 1)[0].lower() if raw and not raw.startswith("[") else raw.lower()


class HostDispatcher:
    """WSGI: requests for the tools domain go to the tools app, everything else to core."""

    def __init__(self, core_wsgi, tools_app, cfg: SiteConfig):
        self.core_wsgi, self.tools_app, self.cfg = core_wsgi, tools_app, cfg

    def __call__(self, environ, start_response):
        if self.cfg.tools_host and request_host(environ) == self.cfg.tools_host:
            return self.tools_app(environ, start_response)
        return self.core_wsgi(environ, start_response)


def derive_secret(secret: str, site: str) -> str:
    """A separate signing key per site, so a cookie from one site is worthless on the other."""
    if site == registry.CORE:
        return secret
    return hmac.new(secret.encode(), f"bagradar-site:{site}".encode(), hashlib.sha256).hexdigest()


def init_base(app, secret: str, site: str, cfg: SiteConfig) -> None:
    app.secret_key = derive_secret(secret, site)
    app.url_map.strict_slashes = False
    app.config["LE_SITE"] = site
    app.config["LE_SITE_CONFIG"] = cfg
    app.config["LE_FOREIGN_ENDPOINTS"] = {}

    @app.template_filter("dt8")
    def dt8(value):
        """Show a datetime as UTC+8 (Singapore). Naive values are UTC; ISO strings are parsed."""
        if value is None or value == "":
            return ""
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, str):
            try:
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except Exception:  # noqa: BLE001
                return value
        else:
            return value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")

    # Must run before CSRF and login checks: a request for the other site is simply sent there.
    @app.before_request
    def _send_to_other_site():
        foreign = app.config.get("LE_FOREIGN_ENDPOINTS") or {}
        other = foreign.get(request.endpoint or "")
        if not other:
            return None
        if request_host(request.environ) not in (cfg.core_host, cfg.tools_host):
            # nginx is not passing the visited domain: redirecting could loop forever.
            return ("这个页面在另一个站点，但服务器没有收到访问的域名。"
                    "请在 nginx 里加上 proxy_set_header Host $host; 然后重载 nginx。"), 421
        target = cfg.base(other) + request.full_path
        return redirect(target[:-1] if target.endswith("?") else target, code=308)


def link_sites(app, other_app, other_site: str) -> None:
    """Teach `app` the URLs of `other_app`: same paths and endpoint names, answered by a redirect."""
    own_rules = {r.rule for r in app.url_map.iter_rules()}
    foreign = app.config["LE_FOREIGN_ENDPOINTS"]

    def _unused(**_kwargs):  # never reached: _send_to_other_site redirects first
        return redirect("/")

    elsewhere = set()       # the other site's pages whose path is taken here (e.g. "/"): full links only
    for rule in other_app.url_map.iter_rules():
        if rule.endpoint == "static" or rule.endpoint in app.view_functions:
            continue
        if rule.rule in own_rules:
            elsewhere.add(rule.endpoint)
            continue
        methods = sorted((rule.methods or set()) - {"HEAD", "OPTIONS"})
        app.add_url_rule(rule.rule, endpoint=rule.endpoint, view_func=_unused, methods=methods)
        foreign[rule.endpoint] = other_site
    app.config["LE_ELSEWHERE_ENDPOINTS"] = elsewhere

    cfg = app.config["LE_SITE_CONFIG"]
    base = urlsplit(cfg.base(other_site))

    def _full_link_to_other_site(error, endpoint, values):
        if endpoint not in elsewhere:
            raise error
        adapter = other_app.url_map.bind(base.netloc, url_scheme=base.scheme or "https")
        values = {k: v for k, v in (values or {}).items() if not k.startswith("_")}   # Flask's own flags
        return adapter.build(endpoint, values, force_external=True)

    app.url_build_error_handlers.append(_full_link_to_other_site)


def install_nav(app, site: str, cfg: SiteConfig, extra_links=()) -> None:
    """The top menu (layout.html), built from registry.FEATURES for the logged-in role."""

    @app.context_processor
    def _nav():
        ctx = {"site_title": registry.SITE_TITLES[site] if cfg.split else registry.SITE_TITLES[registry.CORE],
               "site_key": site}
        if not session.get("user_id"):
            ctx["nav"] = None
            return ctx
        role = session.get("role", "")
        english = role == registry.MANAGEMENT
        links = registry.nav_links(site, role, split=cfg.split)
        links += [dict(link) for link in extra_links]
        switch = None
        if cfg.split:
            other = registry.TOOLS if site == registry.CORE else registry.CORE
            if role in registry.site_roles(other):
                title, title_en = registry.SWITCH_LINKS[other]
                switch = {"title": (title_en if english else title) + " ↗", "href": cfg.base(other) + "/"}
        name = session.get("username", "")
        ctx["nav"] = {
            "links": links, "switch": switch,
            "user": f"User: {name} ({role})" if english else f"当前：{name}（{role}）",
            "logout": "/logout", "logout_title": "Logout" if english else "登出",
        }
        return ctx


def wants_json() -> bool:
    best = request.accept_mimetypes.best or ""
    return "json" in best or request.path.startswith("/inbox/w/api/")


def remote_ip() -> str:
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()


def first_link_for(site: str, role: str, cfg: SiteConfig) -> Optional[str]:
    links = registry.nav_links(site, role, split=cfg.split)
    return links[0]["href"] if links else None
