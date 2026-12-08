# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Source-code management: the base class SCM. Git (scm/git) and Sapling
(scm/sl) derive from it; this file imports nothing they do not need."""

from bits.errors import BitsError

class SCMError(BitsError):
  """Signal that an SCM-related error occurred."""


class SCM:
  def checked_out_commit_name(self, directory):
    raise NotImplementedError
  def branch_or_ref(self, directory):
    raise NotImplementedError
  def list_refs_cmd(self, repository):
    raise NotImplementedError
  def parse_refs(self, output):
    raise NotImplementedError
  def exec(self, *args, **kwargs):
    raise NotImplementedError
  def checkout_cmd(self, tag):
    raise NotImplementedError
  def clean_cmd(self):
    raise NotImplementedError
  def fetch_cmd(self, remote, *refs):
    raise NotImplementedError
  def clone_reference_cmd(self, spec, reference_repo, use_partial_clone):
    raise NotImplementedError
  def clone_source_cmd(self, source, destination, reference_repo, use_partial_clone):
    raise NotImplementedError
  def set_write_url_cmd(self, url):
    raise NotImplementedError
  def diff_cmd(self, directory):
    raise NotImplementedError
  def check_untracked(self, line):
    raise NotImplementedError
