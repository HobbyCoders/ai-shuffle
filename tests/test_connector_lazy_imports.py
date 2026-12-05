"""Fresh-process ratchets for SDK-free connector discovery and empty startup."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_installed_package_precedes_bundled_and_disabled_never_falls_back(monkeypatch):
    import pytest
    from app.core import connector_packages
    from app.core.connectors import registry
    from app.core.connectors.base import BaseConnector

    monkeypatch.setattr(registry, '_CONNECTOR_CLASSES', {})
    def no_import(name):
        raise AssertionError(f'Bundled implementation unexpectedly loaded: {name}')
    monkeypatch.setattr(registry, 'import_module', no_import)
    monkeypatch.setattr(connector_packages, 'runtime_class', lambda kind: BaseConnector)
    assert registry.get_connector_class('telegram') is BaseConnector
    assert not registry._CONNECTOR_CLASSES

    def disabled(kind):
        raise ValueError('Connector plugin is disabled')
    monkeypatch.setattr(connector_packages, 'runtime_class', disabled)
    with pytest.raises(ValueError, match='Connector plugin is disabled'):
        registry.get_connector_class('telegram')
