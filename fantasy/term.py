"""Terminal colors. Off when output isn't a terminal or NO_COLOR is set."""
import os
import sys

ENABLED = sys.stdout.isatty() and "NO_COLOR" not in os.environ
if ENABLED and os.name == "nt":
    os.system("")  # turns on ANSI escape handling in the Windows console

CODES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "cyan": "36"}


def style(text, *names):
    if not ENABLED or not names:
        return str(text)
    return f"\033[{';'.join(CODES[n] for n in names)}m{text}\033[0m"


def signed(value, fmt="+.2f", suffix=""):
    """A gain in green, a loss in red, zero plain."""
    text = f"{value:{fmt}}{suffix}"
    if round(value, 2) > 0:
        return style(text, "green")
    if round(value, 2) < 0:
        return style(text, "red")
    return text
