# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Failures the user should read. A library function raises one of these;
only an entry point ends the program, with the exception's exit code: the
dispatcher of bitsBuild, and run() for the others."""

import sys
import traceback

from bits_helpers.log import debug, error


class BitsError(Exception):
  """The operation failed. *message* says what and on which object; *hint*,
  when given, what to do about it."""
  exit_code = 1

  def __init__(self, message, *, exit_code=None, hint=None):
    super().__init__(message)
    self.message = message
    self.hint = hint
    # 0 would read as success, and the shell keeps only the low 8 bits.
    if exit_code is not None and 1 <= exit_code <= 255:
      self.exit_code = exit_code


class UsageError(BitsError):
  """The command line or the configuration is wrong."""
  exit_code = 2


class Unavailable(BitsError):
  """A service could not be reached: trying again may help."""
  exit_code = 75


class Refused(BitsError):
  """A security check said no. Not an Unavailable: a retry must not pass it."""


class InvalidValue(BitsError, ValueError):
  """A value bits was given (a file, an option, a URL) is not acceptable.
  Also a ValueError, so the handlers that catch one keep catching it."""


class ToolFailed(BitsError, RuntimeError):
  """A tool or a service that bits called did not do what was asked.
  Also a RuntimeError, so the handlers that catch one keep catching it."""


def report(exc):
  """Log a BitsError as the user sees it; return the exit code to end with."""
  error("%s", exc.message)
  if exc.hint:
    error("%s", exc.hint)
  debug("%s", "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
  return exc.exit_code


def run(main):
  """End the process as the entry point *main* says: with what it returns or,
  when it raises a BitsError, with the error's message and exit code."""
  try:
    sys.exit(main())
  except BitsError as exc:
    sys.exit(report(exc))


def quiet_interrupt():
  """An uncaught Ctrl-C in the main thread prints one line, not a traceback.
  Python then ends the process by SIGINT (a shell reports 130)."""
  previous = sys.excepthook
  def hook(kind, value, tb):
    if issubclass(kind, KeyboardInterrupt):
      sys.stderr.write("Interrupted by user (Ctrl-C)\n")
    else:
      previous(kind, value, tb)
  sys.excepthook = hook
