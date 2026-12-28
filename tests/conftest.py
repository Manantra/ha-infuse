"""Import the dependency-free API modules without requiring Home Assistant."""

from importlib import import_module
from pathlib import Path
import sys
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "infuse"
PACKAGE_NAME = "_infuse_api_tests"
package = ModuleType(PACKAGE_NAME)
package.__path__ = [str(ROOT)]
sys.modules.setdefault(PACKAGE_NAME, package)

model = import_module(f"{PACKAGE_NAME}.model")
links = import_module(f"{PACKAGE_NAME}.links")
api = import_module(f"{PACKAGE_NAME}.api")
metadata = import_module(f"{PACKAGE_NAME}.metadata")
discovery = import_module(f"{PACKAGE_NAME}.discovery")


def patch_resolver(monkeypatch, module, resolver):
    """Serve plain endpoints as services that reveal no host name."""
    async def service(hass, name, host=None):
        endpoint = await resolver(hass, name, host, fresh=False)
        return discovery.ResolvedService(endpoint, None) if endpoint else None

    monkeypatch.setattr(module, "async_resolve_service", service)
