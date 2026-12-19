"""Explicitly fake Hermes only in setup unit tests; CI has no installation."""
import pytest
from herald_relay import onboard


@pytest.fixture
def offline_setup_hermes(monkeypatch):
    monkeypatch.setattr(onboard, 'find_hermes',
                        lambda **_: onboard.Hermes('/fake/hermes', (1, 0, 0)))
    monkeypatch.setattr(onboard, 'support_policy',
                        lambda *_: {'minimum_supported': '0.22.7'})
    monkeypatch.setattr(onboard, 'read_state', lambda *_: {})
    monkeypatch.setattr(onboard, 'gateway_state', lambda *_: 'ok')
