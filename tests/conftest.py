from unittest.mock import patch

import pytest

from pytest_homeassistant_custom_component.common import mock_component


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def oauth_components(hass):
    # auth und my stehen im Manifest; hier gilt "my" als geladen, ohne das Frontend zu starten
    mock_component(hass, "auth")
    mock_component(hass, "my")


@pytest.fixture
def leser():
    """Der MQTT-Leser ist in Tests immer eine Attrappe, echte Sockets gibt es nicht."""
    from .common import FakeLeser

    FakeLeser.instances = []
    FakeLeser.error = None
    with patch("custom_components.spooly.drucker.Leser", FakeLeser):
        yield FakeLeser
