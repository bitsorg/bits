# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

from shlex import quote
from bits.scm import git_mirror
from bits.cmd import getstatusoutput
from bits.log import debug
from bits.scm import SCM, SCMError
import os

GIT_COMMAND_TIMEOUT_SEC = 120
"""Default value for how many seconds to let any git command execute before being terminated."""

GIT_CMD_TIMEOUTS = {
  "clone": 600,
  "checkout": 600
}
"""Customised timeout for some commands."""

def clone_speedup_options():
  """Return a list of options supported by the system git which speed up cloning."""
  for filter_option in ("--filter=tree:0", "--filter=blob:none"):
    _, out = getstatusoutput("LANG=C git clone " + filter_option)
    if "unknown option" not in out and "invalid filter-spec" not in out:
      return [filter_option]
  return []


class Git(SCM):
  name = "Git"

  def checked_out_commit_name(self, directory):
    return git(("rev-parse", "HEAD"), directory)

  def branch_or_ref(self, directory):
    out = git(("rev-parse", "--abbrev-ref", "HEAD"), directory=directory)
    if out == "HEAD":
      out = git(("rev-parse", "HEAD"), directory)[:10]
    return out

  def exec(self, *args, **kwargs):
    return git(*args, **kwargs)

  def parse_refs(self, output):
    return {
      git_ref: git_hash for git_hash, sep, git_ref
      in (line.partition("\t") for line in output.splitlines()) if sep
    }

  def list_refs_cmd(self, repository):
    return ["ls-remote", "--heads", "--tags", repository]

  def clone_reference_cmd(self, spec, reference_repo, use_partial_clone):
    cmd = ["clone", "--bare", spec, reference_repo]
    if use_partial_clone:
      cmd.extend(clone_speedup_options())
    return cmd

  def clone_source_cmd(self, source, destination, reference_repo, use_partial_clone):
    cmd = ["clone", "-n", source, destination]
    if reference_repo:
      # If we're building inside a Docker container, we can't refer to the
      # mirror repo directly, since Git uses an absolute path. With
      # "--dissociate", we still copy the objects locally, but we don't refer
      # to them by path.
      cmd.extend(["--dissociate", "--reference", reference_repo])
    if use_partial_clone:
      cmd.extend(clone_speedup_options())
    return cmd

  def checkout_cmd(self, tag):
    return ["checkout", "-f", tag]

  def clean_cmd(self):
    return ["clean", "-fdxq"]

  def fetch_cmd(self, remote, *refs):
    return ["fetch", "-f", "--prune"] + clone_speedup_options() + [remote, *refs]

  def set_write_url_cmd(self, url):
    return ["remote", "set-url", "--push", "origin", url]

  def diff_cmd(self, directory):
    return "cd %s && git diff HEAD && git status --porcelain" % directory

  def check_untracked(self, line):
    return line.startswith("?? ")


def git(args, directory=".", check=True, prompt=True):
  # https sources through the site's git mirror (git_mirror), upstream when it fails;
  # a checkout's too: git fetches the files of a partial clone then
  mirror = git_mirror.config() if args and args[0] in ("clone", "fetch", "ls-remote", "checkout") else []
  err, output = _git(args, directory, prompt, mirror)
  if mirror and err != 0:
    git_mirror.failed(args, output)
    err, output = _git(args, directory, prompt, [])
  if check and err != 0:
    raise SCMError("Error {} from git {}: {}".format(err, " ".join(args), output))
  return output if check else (err, output)


def _git(args, directory, prompt, extra):
  last_git_override = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
  debug("Executing git %s (in directory %s)", " ".join(args), directory)

  # Nothing a repository's own config or hooks name runs: bits fetches and checks
  # out in mirrors and sources a build could have written to.
  overrides = ([("safe.directory", "$PWD"), ("gc.auto", "0")] if directory else []) + \
    [("core.hooksPath", "/dev/null"), ("core.fsmonitor", "false"), ("protocol.ext.allow", "never")] + \
    [(k, quote(v)) for k, v in extra]
  config = "GIT_CONFIG_COUNT=%d " % (last_git_override + len(overrides)) + " ".join(
    "GIT_CONFIG_KEY_{n}={k} GIT_CONFIG_VALUE_{n}={v}".format(n=last_git_override + i, k=quote(k), v=v)
    for i, (k, v) in enumerate(overrides)) if overrides else ""

  # We can't use git --git-dir=%s/.git or git -C %s here as the former requires
  # that the directory we're inspecting to be the root of a git directory, not
  # just contained in one (and that breaks CI tests), and the latter isn't
  # supported by the git version we have on slc6.
  # Silence cd as shell configuration can cause the new directory to be echoed.
  err, output = getstatusoutput("""\
  set -e +x
  cd {directory} >/dev/null 2>&1
  {prompt_var} {directory_safe_var} git {args}
  """.format(
    directory=quote(directory),
    args=" ".join(map(quote, args)),
    # GIT_TERMINAL_PROMPT is only supported in git 2.3+.
    prompt_var="GIT_TERMINAL_PROMPT=0" if not prompt else "",
    directory_safe_var=config,
  ), timeout=GIT_CMD_TIMEOUTS.get(args[0] if len(args) else "*", GIT_COMMAND_TIMEOUT_SEC))
  return err, output
