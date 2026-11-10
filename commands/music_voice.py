"""Checks for the supported native voice stack; never handles encryption keys."""
from importlib import metadata
import re

from utils.common import UserError


def _stable_version(value):
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", value or "")
    return tuple(map(int, match.groups())) if match else None


def voice_dependency_state():
    """Report installed distributions without connecting to Discord or spawning FFmpeg."""
    versions = {}
    for name in ("discord.py", "davey", "PyNaCl"):
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None

    discord_version = _stable_version(versions["discord.py"])
    dave_version = _stable_version(versions["davey"])
    nacl_version = _stable_version(versions["PyNaCl"])
    compatible = (discord_version == (2, 7, 1)
                  and dave_version is not None and (0, 1, 0) <= dave_version < (0, 2, 0)
                  and nacl_version is not None and (1, 5, 0) <= nacl_version < (1, 6, 0))
    error = None
    if not compatible:
        installed = ", ".join(f"{name}={version or 'brak'}" for name, version in versions.items())
        error = ("Niezgodne biblioteki głosowe: " + installed + ". "
                 "Zainstaluj ponownie aktualny requirements.txt i uruchom bota ponownie. "
                 "Wymagany zestaw: discord.py[voice]==2.7.1, davey==0.1.7, PyNaCl==1.5.0. "
                 "davey 0.2 zmienił obsługę kluczy DAVE i nie współpracuje z discord.py 2.7.1; "
                 "bot może łączyć się z kanałem i pokazywać mówienie bez słyszalnego dźwięku.")
    return {"versions": versions, "compatible": compatible, "error": error}


def require_voice_dependencies():
    """Fail before downloads/voice connection when a known incompatible stack is installed."""
    state = voice_dependency_state()
    if not state["compatible"]:
        raise UserError(state["error"])
    return state


def voice_runtime_state(voice):
    """Expose only connection flags and negotiated names; never IDs, keys or tokens."""
    connection = getattr(voice, "_connection", None)
    session = getattr(connection, "dave_session", None)
    connected = bool(voice is not None and voice.is_connected())
    protocol = getattr(connection, "dave_protocol_version", None)
    ready = bool(session.ready) if session is not None else None
    encrypt = getattr(session, "can_encrypt", None) if session is not None else None
    if encrypt is None and session is not None:
        encrypt = getattr(connection, "can_encrypt", False)
    return {"connected": connected,
            "dave_protocol": protocol if isinstance(protocol, int) else None,
            "dave_ready": ready,
            "dave_can_encrypt": bool(encrypt) if encrypt is not None else None,
            "transport_mode": getattr(voice, "mode", None) if voice is not None else None}
