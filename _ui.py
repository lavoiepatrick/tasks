# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Patrick Lavoie
# https://github.com/lavoiepatrick/tasks

"""
_ui.py – Interactive CLI prompts and selection menus for the tasks runner.

Uses `questionary` when installed for arrow-key interactive menus,
and gracefully falls back to formatted numbered prompts when running
in environments without questionary or non-interactive terminals.
"""
from __future__ import annotations

import sys
from typing import Any, Optional, Sequence, Union

try:
    import questionary
    _HAS_QUESTIONARY = True
except ImportError:
    questionary = None
    _HAS_QUESTIONARY = False


class Choice:
    """Represents a selectable choice with a display label and underlying value."""

    def __init__(self, title: str, value: Any = None) -> None:
        self.title = str(title)
        self.value = value if value is not None else title

    def __repr__(self) -> str:
        return f"Choice(title={self.title!r}, value={self.value!r})"


def select(
    message: str,
    choices: Sequence[Union[Choice, str]],
    default: Optional[Any] = None,
) -> Optional[Any]:
    """
    Prompt the user to select an option from a list of choices.
    Returns the selected choice's `value`, or None if cancelled.
    """
    if not choices:
        return None

    # Use questionary if available and terminal is an interactive TTY
    if _HAS_QUESTIONARY and sys.stdin.isatty():
        q_choices = [
            questionary.Choice(title=c.title, value=c.value)
            if isinstance(c, Choice)
            else questionary.Choice(title=str(c), value=c)
            for c in choices
        ]
        try:
            return questionary.select(
                message,
                choices=q_choices,
                default=default,
            ).ask()
        except (KeyboardInterrupt, EOFError):
            return None

    # Numbered fallback prompt
    normalized_choices: list[Choice] = [
        c if isinstance(c, Choice) else Choice(title=str(c), value=c)
        for c in choices
    ]

    print(f"\n{message}")
    for idx, c in enumerate(normalized_choices, start=1):
        print(f"  [{idx}] {c.title}")

    # If non-interactive (stdin not a tty), read piped line if available or return default/first
    if not sys.stdin.isatty():
        line = sys.stdin.readline().strip()
        if line:
            try:
                choice_num = int(line)
                if 1 <= choice_num <= len(normalized_choices):
                    return normalized_choices[choice_num - 1].value
            except ValueError:
                for c in normalized_choices:
                    if c.title.lower() == line.lower() or str(c.value).lower() == line.lower():
                        return c.value
        if default is not None:
            for c in normalized_choices:
                if c.value == default or c.title == default:
                    return c.value
        return normalized_choices[0].value

    while True:
        try:
            prompt_str = f"Select (1-{len(normalized_choices)}) [default: 1]: "
            val = input(prompt_str).strip()
            if not val:
                return normalized_choices[0].value
            choice_num = int(val)
            if 1 <= choice_num <= len(normalized_choices):
                return normalized_choices[choice_num - 1].value
            print(f"Please enter a number between 1 and {len(normalized_choices)}.")
        except ValueError:
            print("Invalid input. Please enter a number.")
        except (KeyboardInterrupt, EOFError):
            print()
            return None


def text(
    message: str,
    default: str = "",
) -> str:
    """Prompt the user for a text input string."""
    if _HAS_QUESTIONARY and sys.stdin.isatty():
        try:
            res = questionary.text(message, default=default).ask()
            return res if res is not None else default
        except (KeyboardInterrupt, EOFError):
            return default

    if not sys.stdin.isatty():
        line = sys.stdin.readline().strip()
        return line if line else default

    try:
        prompt_str = f"{message} [{default}]: " if default else f"{message}: "
        res = input(prompt_str).strip()
        return res if res else default
    except (KeyboardInterrupt, EOFError):
        return default


def confirm(
    message: str,
    default: bool = True,
) -> bool:
    """Prompt the user with a yes/no confirmation question."""
    if _HAS_QUESTIONARY and sys.stdin.isatty():
        try:
            res = questionary.confirm(message, default=default).ask()
            return res if res is not None else default
        except (KeyboardInterrupt, EOFError):
            return default

    if not sys.stdin.isatty():
        line = sys.stdin.readline().strip().lower()
        if not line:
            return default
        return line in ("y", "yes", "true", "1")

    suffix = " [Y/n]: " if default else " [y/N]: "
    try:
        res = input(f"{message}{suffix}").strip().lower()
        if not res:
            return default
        return res in ("y", "yes", "true", "1")
    except (KeyboardInterrupt, EOFError):
        return default
