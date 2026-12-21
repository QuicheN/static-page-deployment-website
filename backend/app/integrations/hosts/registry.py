"""The hosts the tool knows about. Adding a host means adding one entry here."""

import httpx

from app.integrations.hosts.base import HostAdapter
from app.integrations.hosts.netlify import NetlifyAdapter

HOSTS: dict[str, type[HostAdapter]] = {"netlify": NetlifyAdapter}


def is_known_host(name: str) -> bool:
    return name in HOSTS


def make_adapter(name: str, token: str, http: httpx.AsyncClient | None = None) -> HostAdapter:
    return HOSTS[name](token, http)


def display_name(name: str) -> str:
    return HOSTS[name].display_name
