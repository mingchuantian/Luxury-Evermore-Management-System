"""Route modules: one per feature (or a closely related group).

Each module exposes `register(app, ...)` that adds its URLs to a Flask app. Which site a module
goes on, who may use it and its menu entries are NOT decided here — see luxury_app/sites/registry.py.
"""
