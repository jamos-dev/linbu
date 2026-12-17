from __future__ import annotations

import shutil
import sys
import textwrap


class Logger:
    def __init__(self, verbose: bool = True):
        self.verbose = verbose

    def _print(self, text: str) -> None:
        if self.verbose:
            print(text, flush=True)

    def info(self, message: str) -> None:
        self._print(message)

    def detail(self, message: str) -> None:
        self._print(f"  {message}")

    def step(self, message: str) -> None:
        self._print(f"\n\033[1;36m==>\033[0m \033[1m{message}\033[0m")

    def stage(self, message: str) -> None:
        width = shutil.get_terminal_size((80, 20)).columns
        line = "=" * min(width, 78)
        self._print(f"\n\033[1;36m{line}\033[0m")
        self._print(f"\033[1;36m  {message}\033[0m")
        self._print(f"\033[1;36m{line}\033[0m")

    def warn(self, message: str) -> None:
        print(f"\033[1;33mwarning:\033[0m {message}", file=sys.stderr, flush=True)

    def warning(self, message: str) -> None:
        self.warn(message)

    def error(self, message: str) -> None:
        print(f"\033[1;31merror:\033[0m {message}", file=sys.stderr, flush=True)

    def note(self, message: str) -> None:
        print(textwrap.dedent(message).strip("\n"), flush=True)

    def success(self, message: str) -> None:
        self._print(f"\033[1;32m{message}\033[0m")
