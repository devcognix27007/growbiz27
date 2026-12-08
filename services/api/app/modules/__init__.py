"""Module registry. Each module is a package exposing `router` (and optionally
`setup_module(app)` for startup hooks and event subscriptions). Add a module by adding
its dotted path here; nothing else in the core changes.

Phase 1 modules to add: discovery, enrichment, outreach, agents, billing.
"""
import importlib

ENABLED = [
    "app.modules.system.routes",
    "app.modules.identity.routes",
    "app.modules.workspaces.routes",
    "app.modules.crm.routes",
    "app.modules.inbox.routes",
]


def load(app) -> None:
    for path in ENABLED:
        mod = importlib.import_module(path)
        app.include_router(mod.router)
        if hasattr(mod, "setup_module"):
            mod.setup_module(app)
