"""Public-safe defaults for the manual acceptance tooling."""

import os
from urllib.parse import urlsplit


def https_url(name: str, example: str) -> str:
    value = os.getenv(name, example).rstrip("/")
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment):
        raise ValueError(f"{name} must be an HTTPS URL without credentials")
    return value


GATEWAY = https_url("ORCH_ACCEPTANCE_GATEWAY_URL", "https://gateway.example")
QDRANT = https_url("ORCH_ACCEPTANCE_QDRANT_URL", "https://qdrant.example:6333")
CA = os.getenv("ORCH_ACCEPTANCE_CA_FILE", "/etc/ia-orch-docs/ca.pem")
GATEWAY_RESOLVE = os.getenv("ORCH_ACCEPTANCE_GATEWAY_RESOLVE")
QDRANT_RESOLVE = os.getenv("ORCH_ACCEPTANCE_QDRANT_RESOLVE")
