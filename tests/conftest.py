from unittest.mock import patch

import pytest

from pytest_homeassistant_custom_component.common import mock_component


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def oauth_components(hass):
    # auth, my und zeroconf stehen im Manifest; hier gelten sie als geladen, ohne Frontend und ohne Netzwerk
    mock_component(hass, "auth")
    mock_component(hass, "my")
    mock_component(hass, "zeroconf")


@pytest.fixture
def leser():
    """Der MQTT-Leser ist in Tests immer eine Attrappe, echte Sockets gibt es nicht."""
    from .common import FakeLeser

    FakeLeser.instances = []
    FakeLeser.error = None
    with patch("custom_components.spooly.drucker.Leser", FakeLeser):
        yield FakeLeser


@pytest.fixture(autouse=True)
def entdeckung_aus():
    """Die Suche nach Druckern im Heimnetz läuft nur in den Tests, die sie ausdrücklich wollen (test_entdeckung)."""
    with patch("custom_components.spooly.async_start_entdeckung", lambda hass, entry: lambda: None):
        yield
