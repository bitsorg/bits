# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Small file operations that several modules need done the same way."""

import os
import stat


def write_atomic(path, data, mode=None):
  """Write *data* (str, or bytes-like) to *path*: another process or thread sees
  the old file or the new one, never a part. *mode* sets the permission bits;
  without it they are what open() would give. The directory must exist."""
  # Part of the name only: a long file name must not make the temporary one too long.
  tmp = os.path.join(os.path.dirname(path) or ".",
                     ".%s.%d.%s.tmp" % (os.path.basename(path)[:40], os.getpid(), os.urandom(4).hex()))

  # O_EXCL: the name is ours alone. With a mode, private from the first instant.
  fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600)
  try:
    with os.fdopen(fd, "w" if isinstance(data, str) else "wb") as fh:
      fh.write(data)
      fh.flush()

      # After the data: a write by a non-root user clears setuid and setgid.
      if mode is not None and stat.S_IMODE(os.fstat(fh.fileno()).st_mode) != mode:
        os.fchmod(fh.fileno(), mode)
    os.replace(tmp, path)
  except BaseException:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise


def safe_relpath(path):
  """Is *path* a relative path with no way up: a non-empty str, not absolute,
  no ".." component, no NUL? A backslash counts as a separator. Links are not followed."""
  if not isinstance(path, str) or not path or "\x00" in path:
    return False
  parts = path.replace("\\", "/").split("/")
  return parts[0] != "" and ".." not in parts
