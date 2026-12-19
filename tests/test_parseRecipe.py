# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

import unittest
from unittest.mock import ANY, patch
from bits.recipes.defaults import parse_defaults
from bits.recipes.reader import parse_recipe, get_recipe_reader
from bits.recipes.reader import FileReader, GitReader, GeneratedPackage
from bits.recipes.defaults import validate_defaults, incompatible_flavor_defaults
from bits.errors import BitsError
from collections import OrderedDict

TEST1="""package: foo
version: bar
---
"""

TEST_BROKEN_1 = "broken"
TEST_BROKEN_2 = "---"
TEST_BROKEN_3 = """gfooo:
   - :
---
"""
TEST_BROKEN_4 = """broken
---
"""

TEST_BROKEN_5 = """tag: foo
---
"""

TEST_BROKEN_6 = """tag: "foo
---
"""

ERROR_MSG_3 = """Unable to parse test_broken_3.sh
while parsing a block mapping
expected <block end>, but found ':'
  in "<unicode string>", line 2, column 6:
       - :
         ^"""

ERROR_MSG_4 = """Malformed header for test_broken_4.sh
Not a YAML key / value."""

ERROR_MSG_5 = """Malformed header for test_broken_5.sh
Missing package field in header."""

ERROR_MSG_6 = """Unable to parse test_broken_6.sh
while scanning a quoted scalar
  in "<unicode string>", line 1, column 6:
    tag: "foo
         ^
found unexpected end of stream
  in "<unicode string>", line 2, column 1:
    
    ^"""

class Recoder:
  def __init__(self) -> None:
    self.buffer = ""
  def __call__(self, s, *a) -> None:
    self.buffer += s % a

class BufferReader:
  def __init__(self, filename, recipe) -> None:
    self.url = filename
    self.buffer = recipe
  def __call__(self):
    if type(self.buffer) == bytes:
      return self.buffer.decode()
    else:
      return self.buffer

class TestGeneratedPackage(unittest.TestCase):
  def test_callable_only(self):
    reader = GeneratedPackage({"url": "generate:foo@1", "generate": lambda: "  recipe  \n"})
    with patch("bits.recipes.reader.getoutput") as command:
      self.assertEqual(reader(), "recipe")
    command.assert_not_called()

  def test_callable_failure_falls_back_with_warning(self):
    def broken():
      raise ValueError("bad generator")
    reader = GeneratedPackage({"url": "generate:foo@1", "generate": broken, "command": "legacy"})
    with patch("bits.recipes.reader.getoutput", return_value=" legacy recipe \n") as command, \
         patch("bits.recipes.reader.warning") as warning:
      self.assertEqual(reader(), "legacy recipe")
    command.assert_called_once_with("legacy")
    warning.assert_called_once_with(
      "generated recipe %s: callable failed (%s); falling back to command",
      "generate:foo@1", ANY)

  def test_callable_failure_without_command_raises(self):
    def broken():
      raise ValueError("bad generator")
    reader = GeneratedPackage({"url": "generate:foo@1", "generate": broken})
    with self.assertRaisesRegex(BitsError, "generate:foo@1.*ValueError: bad generator"):
      reader()

  def test_callable_failure_without_command_is_a_message_naming_the_package(self):
    reader = GeneratedPackage({"url": "generate:foo@1", "generate": lambda: 1 / 0})
    with self.assertRaisesRegex(BitsError, "generate:foo@1.*ZeroDivisionError"):
      reader()

  def test_callable_non_string_falls_back_when_there_is_a_command(self):
    reader = GeneratedPackage({"url": "generate:foo@1", "generate": lambda: None, "command": "legacy"})
    with patch("bits.recipes.reader.getoutput", return_value="legacy recipe") as command, \
         patch("bits.recipes.reader.warning") as warning:
      self.assertEqual(reader(), "legacy recipe")
    command.assert_called_once_with("legacy")
    self.assertEqual(warning.call_count, 1)

  def test_parseRecipe_reports_a_failed_callable_by_its_own_message(self):
    reader = GeneratedPackage({"url": "generate:foo@1", "generate": lambda: 1 / 0})
    err, _, _ = parse_recipe(reader)
    self.assertEqual(err, "generated recipe generate:foo@1: callable failed: "
                          "ZeroDivisionError: division by zero")

  def test_generate_must_be_callable(self):
    with self.assertRaisesRegex(BitsError, "generate:foo@1.*not callable"):
      GeneratedPackage({"url": "generate:foo@1", "generate": "echo recipe", "command": "legacy"})

  def test_command_only(self):
    reader = GeneratedPackage({"url": "generate:foo@1", "command": "legacy"})
    with patch("bits.recipes.reader.getoutput", return_value=" legacy recipe \n") as command:
      self.assertEqual(reader(), "legacy recipe")
    command.assert_called_once_with("legacy")

  def test_missing_generator_names_package(self):
    with self.assertRaisesRegex(ValueError, "generate:foo@1") as raised:
      GeneratedPackage({"url": "generate:foo@1"})
    self.assertIsInstance(raised.exception, BitsError)      # a line, not a traceback

  def test_callable_non_string_names_package(self):
    reader = GeneratedPackage({"url": "generate:foo@1", "generate": lambda: None})
    with self.assertRaisesRegex(BitsError, "generate:foo@1.*string.*NoneType"):
      reader()

class TestRecipes(unittest.TestCase):
  def test_recipes(self) -> None:
    err, meta, body = parse_recipe(BufferReader("test1.sh", TEST1))
    self.assertEqual(err, None)
    self.assertEqual(meta["package"], "foo")
    self.assertEqual(meta["version"],  "bar")
    err, meta, body = parse_recipe(BufferReader("test_broken_1.sh", TEST_BROKEN_1))
    self.assertEqual(err,  "test_broken_1.sh: recipe has no '---' front-matter terminator line")
    err, meta, body = parse_recipe(BufferReader("test_broken_2.sh", TEST_BROKEN_2))
    self.assertEqual(err, "Malformed header for test_broken_2.sh\nEmpty recipe.")
    self.assertTrue(not meta and not body)
    err, meta, body = parse_recipe(BufferReader("test_broken_3.sh", TEST_BROKEN_3))
    self.assertEqual(err.encode("ascii"), ERROR_MSG_3.encode("ascii"))
    self.assertEqual(meta, None)
    self.assertEqual(body.strip(), "")
    err, meta, body = parse_recipe(BufferReader("test_broken_4.sh", TEST_BROKEN_4))
    self.assertEqual(err, ERROR_MSG_4)
    err, meta, body = parse_recipe(BufferReader("test_broken_5.sh", TEST_BROKEN_5))
    self.assertEqual(err, ERROR_MSG_5)
    err, meta, body = parse_recipe(BufferReader("test_broken_6.sh", TEST_BROKEN_6))
    self.assertEqual(err.strip(), ERROR_MSG_6.strip())

  def test_freetext_autoquote(self) -> None:
    # A ": " inside an unquoted description used to trip YAML
    # ("mapping values are not allowed here"); it is now auto-quoted.
    err, meta, body = parse_recipe(BufferReader(
      "fq1.sh", "package: foo\nversion: 1\ndescription: Foo: the bar (baz)\n---\n"))
    self.assertEqual(err, None)
    self.assertEqual(meta["description"], "Foo: the bar (baz)")
    # acknowledgement with parentheses + colon-space.
    err, meta, body = parse_recipe(BufferReader(
      "fq2.sh", "package: foo\nversion: 1\nacknowledgement: Portions (C) 2020: ACME\n---\n"))
    self.assertEqual(err, None)
    self.assertEqual(meta["acknowledgement"], "Portions (C) 2020: ACME")
    # An already-quoted value is preserved (transform is idempotent).
    err, meta, body = parse_recipe(BufferReader(
      "fq3.sh", 'package: foo\nversion: 1\ndescription: "already: fine"\n---\n'))
    self.assertEqual(err, None)
    self.assertEqual(meta["description"], "already: fine")
    # A block scalar (|) is left untouched by the sanitizer.
    err, meta, body = parse_recipe(BufferReader(
      "fq4.sh", "package: foo\nversion: 1\ndescription: |\n  line one\n  line two\n---\n"))
    self.assertEqual(err, None)
    self.assertIn("line one", meta["description"])
    self.assertIn("line two", meta["description"])

  def test_getRecipeReader(self) -> None:
    f = get_recipe_reader("foo")
    self.assertEqual(type(f), FileReader)
    f = get_recipe_reader("dist:foo@master")
    self.assertEqual(type(f), FileReader)
    f = get_recipe_reader("dist:foo@master", "alidist")
    self.assertEqual(type(f), GitReader)

  def test_parseDefaults(self) -> None:
    disable = ["bar"]
    err, overrides, taps, _defaults_meta = parse_defaults(disable,
                                        lambda: ({ "disable": "foo",
                                                   "overrides": OrderedDict({"ROOT@master": {"requires": "GCC"}})},
                                                 ""),
                                        Recoder())
    self.assertEqual(disable, ["bar", "foo"])
    self.assertEqual(overrides, {'defaults-release': {}, 'root': {'requires': 'GCC'}})
    self.assertEqual(taps, {'root': 'dist:ROOT@master'})

  def test_parseDefaults_rejects_unknown_revision_policy(self) -> None:
    for value in ("hashes", "Hash", None):
      with self.subTest(value=value):
        err, overrides, taps, meta = parse_defaults(
            [], lambda: ({"revision_policy": value}, ""), Recoder())
        self.assertEqual(
            err, "Unknown revision_policy %r; supported value is 'hash'." % value)
        self.assertIsNone(overrides)
        self.assertIsNone(taps)
        self.assertEqual(meta, {})

  def test_parseDefaults_accepts_hash_revision_policy(self) -> None:
    err, overrides, taps, meta = parse_defaults(
        [], lambda: ({"revision_policy": "hash"}, ""), Recoder())
    self.assertIsNone(err)
    self.assertEqual(meta["revision_policy"], "hash")

  def test_validateDefault(self) -> None:
    ok, out, validDefaults = validate_defaults({"something": True}, "release")
    self.assertEqual(ok, True)
    ok, out, validDefaults = validate_defaults({"package": "foo","valid_defaults": ["o2", "o2-dataflow"]}, "release")
    self.assertEqual(ok, False)
    self.assertEqual(out, "Cannot compile foo with `release' default. Valid defaults are\n - o2\n - o2-dataflow")
    ok, out, validDefaults = validate_defaults({"package": "foo","valid_defaults": ["o2", "o2-dataflow"]}, "o2")
    self.assertEqual(ok, True)
    ok, out, validDefaults = validate_defaults({"package": "foo","valid_defaults": "o2-dataflow"}, "o2")
    self.assertEqual(ok, False)
    self.assertEqual(validDefaults, ["o2-dataflow"])
    ok, out, validDefaults = validate_defaults({"package": "foo","valid_defaults": "o2"}, "o2")
    self.assertEqual(ok, True)
    ok, out, validDefaults = validate_defaults({"package": "foo","valid_defaults": 1}, "o2")
    self.assertEqual(ok, False)
    self.assertEqual(out, 'valid_defaults needs to be a string or a list of strings. Found [1].')
    ok, out, validDefaults = validate_defaults({"package": "foo", "valid_defaults": {}}, "o2")
    self.assertEqual(ok, False)
    self.assertEqual(out, 'valid_defaults needs to be a string or a list of strings. Found [{}].')

  def test_from_in_a_recipe_at_the_repository_root(self) -> None:
    # NEGATIVE CONTROL: without the recipe's own directory as the fallback, this is
    # "expected str, bytes or os.PathLike object, not NoneType" (no BITS_REPO_DIR).
    import os
    import tempfile
    with tempfile.TemporaryDirectory() as repo, patch.dict(os.environ):
      os.environ.pop("BITS_REPO_DIR", None)
      os.makedirs(os.path.join(repo, "base"))
      with open(os.path.join(repo, "base", "foo.sh"), "w") as fh:
        fh.write("package: foo\nversion: '1'\nrequires: [a]\n---\necho parent\n")
      with open(os.path.join(repo, "foo.sh"), "w") as fh:
        fh.write("package: foo\nversion: '2'\nfrom: base\nrequires: [b]\n"
                 "merge_policy: {merge: [requires]}\n---\necho child\n")
      err, spec, body = parse_recipe(get_recipe_reader(os.path.join(repo, "foo.sh")))
    self.assertIsNone(err)
    self.assertEqual((spec["version"], sorted(spec["requires"])), ("2", ["a", "b"]))
    self.assertEqual(body.split(), ["echo", "child", "echo", "parent"])

  def test_from_twice_at_the_repository_root(self) -> None:
    # NEGATIVE CONTROL: the parent's own from: was looked up under the parent's
    # directory (base/base0/), not under the repository root.
    import os
    import tempfile
    with tempfile.TemporaryDirectory() as repo, patch.dict(os.environ):
      os.environ.pop("BITS_REPO_DIR", None)
      for d, text in (("base0", "package: foo\nversion: '0'\n---\necho grandparent\n"),
                      ("base", "package: foo\nversion: '1'\nfrom: base0\n---\necho parent\n"),
                      ("", "package: foo\nversion: '2'\nfrom: base\n---\necho child\n")):
        os.makedirs(os.path.join(repo, d), exist_ok=True)
        with open(os.path.join(repo, d, "foo.sh"), "w") as fh:
          fh.write(text)
      err, spec, body = parse_recipe(get_recipe_reader(os.path.join(repo, "foo.sh")))
    self.assertIsNone(err)
    self.assertEqual(body.split(), ["echo", "child", "echo", "parent", "echo", "grandparent"])

  def test_from_a_recipe_without_its_separator(self) -> None:
    import os
    import tempfile
    with tempfile.TemporaryDirectory() as repo:
      os.makedirs(os.path.join(repo, "base"))
      with open(os.path.join(repo, "base", "foo.sh"), "w") as fh:
        fh.write("package: foo\nversion: '1'\n")                    # no ---
      with open(os.path.join(repo, "foo.sh"), "w") as fh:
        fh.write("package: foo\nversion: '2'\nfrom: base\n---\necho child\n")
      err, _spec, _body = parse_recipe(get_recipe_reader(os.path.join(repo, "foo.sh")))
    self.assertIn("no '---' front-matter terminator line", err)

  def test_incompatibleFlavorDefaults(self) -> None:
    # No package restricts defaults -> always compatible.
    self.assertEqual(incompatible_flavor_defaults([], ["release", "o2"]), ([], False))
    # NEGATIVE CONTROL: None was taken for "no restriction" too. It is what
    # get_package_list returns when the packages' lists have no profile in common.
    self.assertEqual(incompatible_flavor_defaults(None, ["release", "o2"]), (["o2"], False))
    self.assertEqual(incompatible_flavor_defaults(None, ["release"]), ([], True))
    from bits.recipes.defaults import valid_defaults_text
    self.assertEqual(valid_defaults_text(["o2", "ali"]), "ali\n- o2")
    self.assertIn("no profile in common", valid_defaults_text(None))

    valid = ["ali", "alo", "o2", "o2-acts"]
    meta = {"_valid_defaults_exempt": ["alidist", "release"]}

    # Structural layers (release base + alidist variant) are exempt; the flavor
    # leaf 'o2' is accepted -> compatible. This is the release::alidist::o2 case.
    self.assertEqual(
        incompatible_flavor_defaults(valid, ["release", "alidist", "o2"], meta),
        ([], False))

    # A real flavor mismatch is still rejected.
    bad, missing = incompatible_flavor_defaults(valid, ["release", "alidist", "nope"], meta)
    self.assertEqual((bad, missing), (["nope"], False))

    # 'release' is always exempt even without meta; a flavor package built with
    # no flavor selected is flagged as missing (preserves the original gate).
    self.assertEqual(incompatible_flavor_defaults(valid, ["release"]), ([], True))
    self.assertEqual(incompatible_flavor_defaults(valid, ["release"], {}), ([], True))

    # A valid single flavor passes.
    self.assertEqual(incompatible_flavor_defaults(valid, ["release", "o2"]), ([], False))

if __name__ == '__main__':
    unittest.main()
