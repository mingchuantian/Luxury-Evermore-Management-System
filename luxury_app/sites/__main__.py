"""python -m luxury_app.sites  → prints the feature map (sites/registry.py) as a quick overview."""

from .registry import CORE, TOOLS, features

for site in (CORE, TOOLS):
    print(f"\n== {site} ({'bagradar.com' if site == CORE else 'tools.bagradar.com'})")
    for f in features(site):
        menu = ", ".join(link.title for link in f.links) or "-"
        print(f"  {f.key:<20} roles={'/'.join(f.roles):<24} menu: {menu}")
        print(f"  {'':<20} {f.about}")
