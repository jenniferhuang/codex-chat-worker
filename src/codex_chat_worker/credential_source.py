"""Resolve operator-owned credential sources without storing or exposing values."""

from dataclasses import dataclass
import json
import os

from .models import WorkerError


@dataclass(frozen=True, repr=False)
class Credentials:
    client_id: str
    client_secret: str
    jwt: str
    source: str


def load_credentials(config):
    names = (config.client_id_env, config.client_secret_env, config.jwt_env)
    values = [os.environ.get(name, "") for name in names]
    source = "environment"
    if not all(values) and config.credentials_file is not None:
        try:
            with config.credentials_file.open("rb") as handle:
                raw = handle.read(1_000_001)
            if len(raw) > 1_000_000:
                raise ValueError()
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError()
            if data.get("server") != config.server:
                raise WorkerError("credential_source_server_mismatch")
            assertions = data.get("jwt")
            if not isinstance(assertions, dict):
                raise ValueError()
            fallback = [data.get("clientId"), data.get("clientSecret"),
                        assertions.get(config.credentials_jwt_label)]
            values = [existing or candidate for existing, candidate in zip(values, fallback)]
            if any(not isinstance(value, str) or not value for value in values):
                raise ValueError()
            source = "private_file_with_environment_overrides"
        except WorkerError:
            raise
        except (OSError, ValueError, TypeError, RecursionError):
            raise WorkerError("credential_source_unreadable_or_invalid") from None
    if not all(values):
        raise WorkerError("missing_ringcentral_environment")
    return Credentials(*values, source)
