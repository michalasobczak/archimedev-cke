"""Markdown mirror of the procedure library (spec 003)."""
from __future__ import annotations

import copy
import os
import shutil
import subprocess
import tempfile
import unittest

from cke.schema import DOMAINS

from cke import config, library_md
from cke.repository_sqlite import Repository
from cke.storage import Storage
from tests import seed_library as pilot


def revise(document, key, **changes):
    recipe = copy.deepcopy(next(r for r in document["recipes"] if r["id"] == key))
    recipe.update(changes, revision=recipe["revision"] + 1,
                  change={"previous_revision": recipe["revision"], "reason": "Revised in test"})
    return {"schema_version": 1, "recipes": [recipe]}


class MirrorTest(unittest.TestCase):
    def setUp(self):
        self.store = Storage(None)
        self.addCleanup(self.store.close)
        self.repo = Repository(self.store)
        self.document = pilot.library()
        self.repo.import_library(self.document)
        self.dir = tempfile.mkdtemp(prefix="cke-md-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.out = os.path.join(self.dir, "library")

    def read(self, rel):
        with open(os.path.join(self.out, rel), encoding="utf-8") as fh:
            return fh.read()

    def test_export_writes_one_file_per_procedure_and_indexes(self):
        result = library_md.export(self.repo, self.out)
        self.assertIn("epistemology/assumpti-check-consequential-assumptions.md", result["written"])
        self.assertIn("README.md", result["written"])
        self.assertEqual(len(result["written"]), 3 + len(DOMAINS) + 1)
        text = self.read("epistemology/assumpti-check-consequential-assumptions.md")
        self.assertTrue(text.startswith("---\nid: cke-assumptions\nrevision: 1\ndomain: epistemology\n"))
        self.assertIn("# Check consequential assumptions", text)
        self.assertIn("## Steps\n1. Write down only the premises", text)
        self.assertIn(f"3 procedures in {len(DOMAINS)} domains.", self.read("README.md"))
        self.assertIn("(assumpti-check-consequential-assumptions.md)", self.read("epistemology/README.md"))

    def test_export_is_deterministic_and_removes_stale_files(self):
        library_md.export(self.repo, self.out)
        self.assertEqual(library_md.export(self.repo, self.out), {"written": [], "removed": []})
        self.repo.import_library(revise(self.document, "cke-assumptions", name="Check hidden assumptions"))
        result = library_md.export(self.repo, self.out)
        self.assertIn("epistemology/assumpti-check-hidden-assumptions.md", result["written"])
        self.assertEqual(result["removed"], ["epistemology/assumpti-check-consequential-assumptions.md"])
        self.assertIn("revision: 2", self.read("epistemology/assumpti-check-hidden-assumptions.md"))

    def test_mirror_reexports_only_after_library_changes(self):
        mirror = library_md.LibraryMirror(self.repo, self.out)
        self.assertEqual(len(mirror.export_if_changed()["written"]), 3 + len(DOMAINS) + 1)
        self.assertIsNone(mirror.export_if_changed())
        self.repo.import_library(revise(self.document, "cke-counterexample", purpose="Find one failing case."))
        self.assertEqual(mirror.export_if_changed()["written"],
                         ["logic/README.md", "logic/countere-search-for-a-counterexample.md"])

    def test_export_failure_never_raises_from_tick(self):
        mirror = library_md.LibraryMirror(self.repo, os.path.join(self.dir, "file"))
        open(os.path.join(self.dir, "file"), "w").close()
        mirror.tick()  # logged, not raised
        self.assertIsNone(mirror.last_signature)


def git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, text=True).stdout


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class GitSyncTest(MirrorTest):
    def setUp(self):
        super().setUp()
        self.remote = os.path.join(self.dir, "remote.git")
        self.work = os.path.join(self.dir, "work")
        git(self.dir, "init", "--quiet", "--bare", self.remote)
        git(self.dir, "init", "--quiet", "-b", "main", self.work)
        for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid"), ("commit.gpgsign", "false")):
            git(self.work, "config", key, value)
        with open(os.path.join(self.work, "code.py"), "w") as fh:
            fh.write("x = 1\n")
        git(self.work, "add", "code.py")
        git(self.work, "commit", "--quiet", "-m", "init")
        git(self.work, "remote", "add", "origin", self.remote)
        git(self.work, "push", "--quiet", "-u", "origin", "main")
        self.out = os.path.join(self.work, "library")
        self.now = 1_000_000_000_000.0

    def mirror(self, push=True):
        return library_md.LibraryMirror(self.repo, self.out, git_interval_s=3600, push=push, clock=lambda: self.now)

    def test_commits_and_pushes_only_the_library_at_most_once_per_interval(self):
        with open(os.path.join(self.work, "code.py"), "w") as fh:
            fh.write("x = 2\n")  # unrelated work in progress must stay uncommitted
        git(self.work, "add", "code.py")
        mirror = self.mirror()
        mirror.tick()
        self.assertEqual(git(self.work, "log", "-1", "--format=%s").strip(), "Library: 3 new")
        self.assertEqual(git(self.work, "status", "--porcelain").strip(), "M  code.py")
        self.assertEqual(git(self.remote, "log", "-1", "--format=%s", "main").strip(), "Library: 3 new")
        self.assertNotIn("code.py", git(self.work, "show", "--stat", "--format=", "HEAD"))

        self.repo.import_library(revise(self.document, "cke-constraints", purpose="Find a feasible answer."))
        self.now = float(git(self.work, "log", "-1", "--format=%ct")) + 60
        mirror.tick()  # exported, but the hour has not passed yet
        self.assertIn("revision: 2", self.read("problem-solving/constrai-decompose-constraints-before-choosing.md"))
        self.assertEqual(git(self.work, "rev-list", "--count", "HEAD").strip(), "2")

        self.now += 3600
        mirror.tick()
        self.assertEqual(git(self.work, "log", "-1", "--format=%s").strip(), "Library: 1 updated")
        self.assertEqual(git(self.remote, "rev-parse", "main"), git(self.work, "rev-parse", "HEAD"))

    def test_without_push_commits_stay_local(self):
        self.mirror(push=False).tick()
        self.assertEqual(git(self.remote, "log", "-1", "--format=%s", "main").strip(), "init")
        self.assertEqual(git(self.work, "log", "-1", "--format=%s").strip(), "Library: 3 new")

    def test_nothing_to_commit_creates_no_commit(self):
        mirror = self.mirror()
        mirror.tick()
        self.now += 7200
        mirror.tick()
        self.assertEqual(git(self.work, "rev-list", "--count", "HEAD").strip(), "2")


class ConfigTest(unittest.TestCase):
    def test_library_settings(self):
        cfg = config.parse({"library": {"git_interval_s": 3600, "push": True, "dir": "out", "x": 1}})
        self.assertEqual((cfg.library_export, cfg.library_dir, cfg.library_git_interval_s, cfg.library_push),
                         (True, "out", 3600.0, True))
        self.assertEqual(cfg.ignored, ["library.x"])
        cfg = config.parse({"library": {"export": False, "git_interval_s": "3600", "push": "yes"}})
        self.assertEqual((cfg.library_export, cfg.library_git_interval_s, cfg.library_push), (False, 0, False))
        self.assertEqual((config.Config().library_export, config.Config().library_git_interval_s), (True, 0))


if __name__ == "__main__":
    unittest.main()
