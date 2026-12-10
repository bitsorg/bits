# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

# Standard library
import errno
import os
import os.path
import re
import time
from shlex import quote
from subprocess import Popen, PIPE, STDOUT, TimeoutExpired
from textwrap import dedent

# Internal
from bits.container_engine import engine
from bits.log import debug, die_on_error, error

def decode_with_fallback(data):
  """Try to decode DATA as utf-8; if that doesn't work, fall back to latin-1.

  This combination should cover every possible byte string, as latin-1 covers
  every possible single byte.
  """
  if isinstance(data, bytes):
    try:
      return data.decode("utf-8")
    except UnicodeDecodeError:
      return data.decode("latin-1")
  else:
    return str(data)


def getoutput(command, timeout=None):
  """Run command, check it succeeded, and return its stdout as a string."""
  proc = Popen(command, shell=isinstance(command, str), stdout=PIPE, stderr=PIPE)
  try:
    stdout, stderr = proc.communicate(timeout=timeout)
  except TimeoutExpired:
    error("Process %r timed out; terminated", command)
    proc.terminate()
    stdout, stderr = proc.communicate()
  die_on_error(proc.returncode, "Command %s failed with code %d: %s" %
             (command, proc.returncode, decode_with_fallback(stderr)))
  return decode_with_fallback(stdout)


# S3 secrets, the run's and each bucket's: never handed to recipe code.
_SECRET = re.compile(r"^(AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|"
                     r"BITS_AWS_(ACCESS_KEY_ID|SECRET_ACCESS_KEY|SESSION_TOKEN)|"
                     r"BITS_S3_.+_(ACCESS_KEY_ID|SECRET_ACCESS_KEY|SESSION_TOKEN))$")


def secret_free_env():
  """os.environ without the S3 secrets (build_template.sh unsets the same)."""
  return {k: v for k, v in os.environ.items() if not _SECRET.match(k)}


# Named as a credential: tokens (prepub's, CI's, the forge's), secrets, passwords, keys;
# and a value that is a URL with credentials (CI_REPOSITORY_URL holds the job token).
_CREDENTIAL = re.compile(r"TOKEN|SECRET|PASSW|PASSPHRASE|CREDENTIAL|JWT|_KEY$|AUTH_CONFIG", re.I)
_URL_USERINFO = re.compile(r"://[^/@\s]+@")

# What lends one without holding it: agents, askpass helpers, tickets, proxies. Those with
# a default path (Kerberos, the grid proxy, kubeconfig) stay readable there: a sandbox's job.
_LENDS = re.compile(r"^(SSH_AUTH_SOCK|SSH_AGENT_PID|GPG_AGENT_INFO|GIT_ASKPASS|SSH_ASKPASS|"
                    r"NETRC|KUBECONFIG|DOCKER_CONFIG|AWS_CONFIG_FILE|KRB5CCNAME|X509_USER_PROXY|"
                    r"X509_USER_CERT)$")


def credential_free_env():
  """secret_free_env() without anything named as a credential or holding a URL with
  one: for a package's own scripts run where the publish credentials are."""
  return {k: v for k, v in secret_free_env().items()
          if not _CREDENTIAL.search(k) and not _LENDS.match(k) and not _URL_USERINFO.search(v)}


def getstatusoutput(command, timeout=None, cwd=None, env=None):
  """Run command and return its return code and output (stdout and stderr)."""
  proc = Popen(command, shell=isinstance(command, str), stdout=PIPE, stderr=STDOUT, cwd=cwd,
               env=env)
  try:
    merged_output, _ = proc.communicate(timeout=timeout)
  except TimeoutExpired:
    error("Process %r timed out; terminated", command)
    proc.terminate()
    merged_output, _ = proc.communicate()
  merged_output = decode_with_fallback(merged_output)

  # Strip a single trailing newline, if one exists, to match the behaviour of
  # subprocess.getstatusoutput.
  if merged_output.endswith("\n"):
    merged_output = merged_output[:-1]
  return proc.returncode, merged_output


def execute(command, printer=debug, timeout=None, env=None):
  popen = Popen(command, shell=isinstance(command, str), stdout=PIPE, stderr=STDOUT, env=env)
  return monitor_progress(popen, printer, timeout)


def monitor_progress(popen, printer=debug, timeout=None):
  start_time = time.time()
  try:
    for line in iter(popen.stdout.readline, b""):
      printer("%s", decode_with_fallback(line).strip("\n"))
      if timeout is not None and time.time() > start_time + timeout:
        popen.terminate()
        break
    out = decode_with_fallback(popen.communicate()[0]).strip("\n")
    if out:
      printer("%s", out)
  except Exception:
    # The printer raised: stop the command we started and collect it. Not
    # communicate(): a grandchild may hold the pipe open for long.
    popen.kill()
    popen.stdout.close()
    popen.wait()
    raise
  return popen.returncode


# Looked up, not run: importing this module must not start a process.
BASH = "/bin/bash" if os.access("/bin/bash", os.X_OK) else "bash"


class DockerRunner:
  """A context manager for running commands inside a Docker container.

  If the Docker image given is None or empty, the commands are run on the host
  instead.
  """

  def __init__(self, docker_image, docker_run_args=(), extra_env={}, extra_volumes=[],
               platform=None) -> None:
    self._docker_image = docker_image
    self._docker_run_args = docker_run_args
    self._container = None
    self._extra_env = extra_env
    self._extra_volumes = extra_volumes
    self._platform = platform  # e.g. "linux/arm64"; None means use daemon default

  def __enter__(self):
    if self._docker_image:
      # "sleep inf" pauses forever, until we kill it.
      env_opts = [opt for k, v in self._extra_env.items() for opt in ("-e", f"{k}={v}")]
      volumes = [opt for v in self._extra_volumes for opt in ("-v", v)]
      cmd = [engine(), "run", "--detach"] + env_opts + volumes + ["--rm", "--entrypoint="]
      if self._platform:
        cmd += ["--platform", self._platform]
      cmd += self._docker_run_args
      cmd += [self._docker_image, "sleep", "inf"]
      self._container = getoutput(cmd).strip()

    def getstatusoutput_docker(cmd, cwd=None):
      if self._container is None:
        command_prefix=""
        if self._extra_env:
          command_prefix="env " + " ".join(f"{k}={quote(v)}" for (k,v) in self._extra_env.items()) + " "
        return getstatusoutput(f"{command_prefix}{BASH} -c {quote(cmd)}",
                               cwd=cwd, env=credential_free_env())   # recipe code
      env_opts = []
      for env in self._extra_env.items():
        env_opts.append("-e")
        env_opts.append(f"{env[0]}={env[1]}")
      exec_cmd = [engine(), "container", "exec"] + env_opts + [self._container, "bash", "-c", cmd]
      return getstatusoutput(exec_cmd, cwd=cwd)

    return getstatusoutput_docker

  def __exit__(self, exc_type, exc_value, traceback):
    if self._container is not None:
      # 'docker container stop' sends SIGTERM, which doesn't work on 'sleep'
      # for some reason. Kill it directly instead, so we don't have to wait.
      getstatusoutput(engine() + " container kill " + quote(self._container))
    self._container = None
    return False   # propagate any exception that may have occurred


def install_wrapper_script(name, work_dir):
  script_dir = os.path.join(work_dir, "wrapper-scripts")
  try:
    os.makedirs(script_dir)
  except OSError as exc:
    if exc.errno != errno.EEXIST:  # directory already exists — that's fine
      raise

  # Create a wrapper script that cleans up the environment, so we don't see the
  # OpenSSL built by Bits
  with open(os.path.join(script_dir, name), "w") as scriptf:
    # Compute the "real" executable path each time, as the wrapper script might
    # be called on the host or in a container.
    scriptf.write(dedent("""\
    #!/bin/sh
    exec env -u LD_LIBRARY_PATH -u DYLD_LIBRARY_PATH \\
         "$(which -a "$(basename "$0")" | grep -Fxv "$0" | head -1)" "$@"
    """))
    os.fchmod(scriptf.fileno(), 0o755)  # make the wrapper script executable

  # If $PATH is empty, this is bad, because we need to fall back to the "real"
  # executable that our script is wrapping.
  die_on_error(not os.environ.get("PATH"),
             "$PATH is unset or empty. Cannot find any executables. Try "
             "rerunning this command inside a login shell (e.g. `bash -l`). "
             "If that doesn't work, run `export PATH` manually.")
  os.environ["PATH"] = script_dir + ":" + os.environ["PATH"]
