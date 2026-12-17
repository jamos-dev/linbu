from __future__ import annotations


class LinbuError(Exception):
    """Base class for errors that should be shown without a traceback."""


class ConfigError(LinbuError):
    pass


class HostError(LinbuError):
    pass


class CommandFailed(LinbuError):
    def __init__(self, argv: list[str] | str, returncode: int, log: str | None = None):
        self.argv = argv
        self.returncode = returncode
        self.log = log
        cmd = argv if isinstance(argv, str) else " ".join(argv)
        msg = f"command failed ({returncode}): {cmd}"
        if log:
            msg += f"\n  log: {log}"
        super().__init__(msg)


class StateError(LinbuError):
    pass
