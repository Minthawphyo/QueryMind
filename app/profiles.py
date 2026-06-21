"""Saved connection profiles.

Lets a technical person (admin/developer) set up a database connection ONCE
under a friendly name (e.g. "Sales DB"), so end users never see a password
or connection string at all — they just pick a name from a list.

NOTE: this is an in-memory MVP store. For real use, persist profiles in a
real datastore and encrypt the connection string at rest (e.g. with
`cryptography.fernet.Fernet`) instead of keeping it in plain memory.
"""
from typing import Dict, List

_PROFILES: Dict[str, str] = {}  # name -> connection_string


def save_profile(name: str, connection_string: str) -> None:
    _PROFILES[name] = connection_string


def list_profile_names() -> List[str]:
    return sorted(_PROFILES.keys())


def get_profile_connection_string(name: str) -> str:
    if name not in _PROFILES:
        raise KeyError(f"No saved profile named '{name}'.")
    return _PROFILES[name]
