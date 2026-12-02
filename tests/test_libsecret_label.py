"""Unit tests for LibSecretAgent's label handling.

These stub out the gi (PyGObject) module, so they run on any platform
without a Secret Service.
"""
import importlib
import sys
import types
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def libsecret_and_secret():
    secret = MagicMock(name="Secret")
    repository = types.ModuleType("gi.repository")
    repository.Secret = secret
    gi = types.ModuleType("gi")
    gi.require_version = lambda *args, **kwargs: None
    gi.repository = repository
    with patch.dict(sys.modules, {"gi": gi, "gi.repository": repository}):
        sys.modules.pop("msal_extensions.libsecret", None)
        try:
            yield importlib.import_module("msal_extensions.libsecret"), secret
        finally:
            sys.modules.pop("msal_extensions.libsecret", None)


def _saved_label(secret):
    # Secret.password_store_sync(schema, attributes, collection, label, data, cancellable)
    return secret.password_store_sync.call_args[0][3]


def test_default_label_is_not_empty(libsecret_and_secret):
    libsecret, secret = libsecret_and_secret
    libsecret.LibSecretAgent("my.schema", {"attr": "value"}).save("data")
    assert _saved_label(secret) == "my.schema"


def test_empty_label_falls_back_to_schema_name(libsecret_and_secret):
    libsecret, secret = libsecret_and_secret
    libsecret.LibSecretAgent("my.schema", {"attr": "value"}, label="").save("data")
    assert _saved_label(secret) == "my.schema"


def test_explicit_label_is_kept(libsecret_and_secret):
    libsecret, secret = libsecret_and_secret
    libsecret.LibSecretAgent(
        "my.schema", {"attr": "value"}, label="My App token cache").save("data")
    assert _saved_label(secret) == "My App token cache"


def test_trial_run_stores_with_a_non_empty_label(libsecret_and_secret):
    libsecret, secret = libsecret_and_secret
    secret.password_lookup_sync.return_value = "Test Data"
    libsecret.trial_run()
    assert _saved_label(secret)
