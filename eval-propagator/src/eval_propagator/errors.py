class PropagatorError(Exception):
    """Base error for the propagator."""


class ConfigError(PropagatorError):
    """The catalog or project configuration is invalid."""


class LangfuseApiError(PropagatorError):
    """A Langfuse API call failed."""

    def __init__(self, method: str, path: str, status: int, body: str):
        self.method = method
        self.path = path
        self.status = status
        self.body = body
        super().__init__(f"{method} {path} -> HTTP {status}: {body[:500]}")


class ConflictError(PropagatorError):
    """The live project contains something the propagator refuses to overwrite."""
