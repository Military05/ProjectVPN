"""Opt-in catalog for order workflows. Other tests use the shipped storefront."""

import pytest

import shop_views


@pytest.fixture
def full_catalog(monkeypatch):
    """Exercise multi-service purchases even when two storefronts are previews."""
    monkeypatch.setattr(shop_views, "PREVIEWS", {})
