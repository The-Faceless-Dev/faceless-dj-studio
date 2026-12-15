"""OS-backed storage for Faceless DJ directory publish credentials."""

SERVICE_NAME = "The Faceless Dancer Faceless DJ Studio"


def store_directory_token(station_id: str, token: str) -> None:
    import keyring

    _require_os_keyring(keyring)
    keyring.set_password(SERVICE_NAME, station_id, token)


def load_directory_token(station_id: str) -> str | None:
    import keyring

    _require_os_keyring(keyring)
    return keyring.get_password(SERVICE_NAME, station_id)


def _require_os_keyring(keyring_module) -> None:
    backend = keyring_module.get_keyring()
    backend_name = type(backend).__module__
    if backend_name.startswith("keyrings.alt") or backend_name.endswith(".fail"):
        raise RuntimeError("No OS credential-store backend is configured.")
