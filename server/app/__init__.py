"""Starling orchestration server.

Intentionally free of eager imports: importing ``app.gateway`` or ``app.db``
must not construct Settings or the ASGI app. Import ``app.main:app`` directly.
"""

__all__: list[str] = []
