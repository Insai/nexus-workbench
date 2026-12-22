"""The one error type the local tools raise for expected failures."""

from __future__ import annotations


class LocalToolError(Exception):
    """An expected failure, with a message written for a person.

    The message says what happened and what to do next. It never carries a full path, only
    the base name of the file the caller passed.
    """

    def __init__(
        self, message: str, *, code: str = "local_file", how_to_fix: tuple[str, ...] = ()
    ) -> None:
        super().__init__(message)
        self.message = message
        #: The error code an agent sees (docs/contract.md, section 3.3).
        self.code = code
        #: The steps that fix it, in order; a command is the exact command and nothing else.
        self.how_to_fix = how_to_fix

    def __str__(self) -> str:
        return self.message
