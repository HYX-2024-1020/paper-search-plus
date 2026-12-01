"""Remember Zotero's durable grant in the operating system credential store."""

from functools import lru_cache

import keyring
from keyring.errors import KeyringError

SERVICE = "Paper Search Plus · Zotero Local API"
SECURE_BACKENDS = {"keyring.backends.Windows", "keyring.backends.macOS",
                   "keyring.backends.SecretService", "keyring.backends.kwallet",
                   "keyring.backends.libsecret"}


@lru_cache(maxsize=1)
def backend():
    try:
        selected = keyring.get_keyring()
        candidates = [selected, *getattr(selected, "backends", ())]
        return next((item for item in candidates if type(item).__module__ in SECURE_BACKENDS), None)
    except (KeyringError, OSError, RuntimeError):
        return None


def cached_key(server_id):
    if store := backend():
        try:
            return store.get_password(SERVICE, server_id)
        except (KeyringError, OSError, RuntimeError):
            pass
    return None


def remember_key(server_id, key):
    if store := backend():
        try:
            store.set_password(SERVICE, server_id, key)
            return True
        except (KeyringError, OSError, RuntimeError):
            pass
    return False


def forget_key(server_id):
    if store := backend():
        try:
            store.delete_password(SERVICE, server_id)
        except (KeyringError, OSError, RuntimeError):
            pass
