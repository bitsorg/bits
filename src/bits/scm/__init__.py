# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Source-code management: the base class SCM. Git (scm/git) and Sapling
(scm/sl) derive from it; this file imports nothing they do not need."""

from bits.errors import BitsError

class SCMError(BitsError):
  """Signal that an SCM-related error occurred."""


class SCM:
  def checkedOutCommitName(self, directory):
    raise NotImplementedError
  def branchOrRef(self, directory):
    raise NotImplementedError
  def listRefsCmd(self, repository):
    raise NotImplementedError
  def parseRefs(self, output):
    raise NotImplementedError
  def exec(self, *args, **kwargs):
    raise NotImplementedError
  def checkoutCmd(self, tag):
    raise NotImplementedError
  def cleanCmd(self):
    raise NotImplementedError
  def fetchCmd(self, remote, *refs):
    raise NotImplementedError
  def cloneReferenceCmd(self, spec, referenceRepo, usePartialClone):
    raise NotImplementedError
  def cloneSourceCmd(self, source, destination, referenceRepo, usePartialClone):
    raise NotImplementedError
  def setWriteUrlCmd(self, url):
    raise NotImplementedError
  def diffCmd(self, directory):
    raise NotImplementedError
  def checkUntracked(self, line):
    raise NotImplementedError
