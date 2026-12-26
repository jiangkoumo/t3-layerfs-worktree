"""Unit tests for t3_lfs_worktree.external_dirs (symlinks, conflicts, cleanup, APFS cp -cR)."""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from t3_lfs_worktree.config import is_macos
from t3_lfs_worktree.errors import AppError
from t3_lfs_worktree.external_dirs import (
    cleanup_external_dirs,
    clone_tree_cow,
    detect_default_external_dirs,
    ensure_external_links,
    external_target_path,
    external_worktree_dir,
    inspect_external_links,
)
from tests.v2.fakes import TempStateEnv, make_temp_git_repo


class TestExternalDirs(unittest.TestCase):
    def test_detect_default_external_dirs(self) -> None:
        with TempStateEnv() as env:
            cargo_repo = make_temp_git_repo(env.root, name="rust-repo", cargo=True)
            js_repo = make_temp_git_repo(env.root, name="js-repo", cargo=False)
            self.assertEqual(detect_default_external_dirs(str(cargo_repo), macos=True), ["target"])
            self.assertEqual(detect_default_external_dirs(str(cargo_repo), macos=False), [])
            self.assertEqual(detect_default_external_dirs(str(js_repo), macos=True), [])

    def test_ensure_and_inspect_all_states_and_never_delete_conflicts(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="crate", cargo=True)
            cfg = env.make_config(repo, external_dirs=["target", "web/dist"])
            wt = env.root / "wt-main"
            wt.mkdir()
            receipt = env.make_receipt(cfg, wt)

            # 1. Missing before creation.
            insp0 = inspect_external_links(cfg, receipt)
            self.assertEqual([c.status for c in insp0], ["missing", "missing"])

            # 2. First ensure creates APFS dirs and symlinks.
            res1 = ensure_external_links(cfg, receipt)
            self.assertEqual([c.status for c in res1], ["created", "created"])
            target_dir = external_target_path(cfg, receipt, "target")
            self.assertTrue(os.path.isdir(target_dir))
            self.assertEqual(os.readlink(wt / "target"), target_dir)

            # 3. Inspect and second ensure report ok.
            self.assertEqual([c.status for c in inspect_external_links(cfg, receipt)], ["ok", "ok"])
            self.assertEqual([c.status for c in ensure_external_links(cfg, receipt)], ["ok", "ok"])

            # 4. Snapshot/fork brings back a symlink pointing to another worktree's APFS dir -> wrong_target / relinked.
            old_target = env.root / "old-thread-target"
            old_target.mkdir()
            os.unlink(wt / "target")
            os.symlink(str(old_target), str(wt / "target"))
            insp_wrong = inspect_external_links(cfg, receipt)
            self.assertEqual(insp_wrong[0].status, "wrong_target")
            self.assertEqual(insp_wrong[0].actual_target, str(old_target))

            relinked = ensure_external_links(cfg, receipt)
            self.assertEqual(relinked[0].status, "relinked")
            self.assertEqual(relinked[0].actual_target, str(old_target))
            self.assertEqual(os.readlink(wt / "target"), target_dir)

            # 5. Real directory conflict: NEVER delete or overwrite real dir contents!
            os.unlink(wt / "target")
            (wt / "target").mkdir()
            precious = wt / "target" / "keep.bin"
            precious.write_text("do-not-delete", encoding="utf-8")
            self.assertEqual(inspect_external_links(cfg, receipt)[0].status, "real_dir_conflict")
            conflict_res = ensure_external_links(cfg, receipt)
            self.assertEqual(conflict_res[0].status, "real_dir_conflict")
            self.assertTrue(precious.is_file())
            self.assertEqual(precious.read_text(encoding="utf-8"), "do-not-delete")

            # 6. Regular file conflict on web/dist: NEVER delete or overwrite file!
            os.unlink(wt / "web" / "dist")
            (wt / "web" / "dist").write_text("file-data", encoding="utf-8")
            self.assertEqual(inspect_external_links(cfg, receipt)[1].status, "file_conflict")
            conflict_res2 = ensure_external_links(cfg, receipt)
            self.assertEqual(conflict_res2[1].status, "file_conflict")
            self.assertEqual((wt / "web" / "dist").read_text(encoding="utf-8"), "file-data")

    def test_clone_tree_cow_and_seed_sources_on_apfs(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="crate-cow", cargo=True)
            cfg = env.make_config(repo, external_dirs=["target"])
            wt = env.root / "wt-cow"
            wt.mkdir()
            receipt = env.make_receipt(cfg, wt)

            seed = env.root / "baseline-seed-target"
            (seed / "debug" / "deps").mkdir(parents=True)
            (seed / "debug" / "deps" / "libdemo.rlib").write_text("compiled-bytes", encoding="utf-8")
            (seed / ".rustc_info.json").write_text('{"rustc":"1.85"}\n', encoding="utf-8")

            res = ensure_external_links(cfg, receipt, seed_sources={"target": str(seed)})
            self.assertEqual(res[0].status, "created")

            cloned_lib = wt / "target" / "debug" / "deps" / "libdemo.rlib"
            cloned_dot = wt / "target" / ".rustc_info.json"
            self.assertEqual(cloned_lib.read_text(encoding="utf-8"), "compiled-bytes")
            self.assertEqual(cloned_dot.read_text(encoding="utf-8"), '{"rustc":"1.85"}\n')

            # Writing to cloned file must not mutate baseline seed (CoW independence).
            cloned_lib.write_text("mutated-in-wt", encoding="utf-8")
            self.assertEqual((seed / "debug" / "deps" / "libdemo.rlib").read_text(encoding="utf-8"), "compiled-bytes")

            # Direct clone_tree_cow refuses non-empty destination.
            with self.assertRaises(AppError):
                clone_tree_cow(str(seed), external_target_path(cfg, receipt, "target"), macos=is_macos())

    def test_cleanup_external_dirs_and_escape_rejection(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="crate-clean", cargo=True)
            cfg = env.make_config(repo, external_dirs=["target"])
            wt = env.root / "wt-clean"
            wt.mkdir()
            receipt = env.make_receipt(cfg, wt)

            ensure_external_links(cfg, receipt)
            wt_ext_dir = Path(external_worktree_dir(cfg, receipt))
            (wt_ext_dir / "target" / "artifact.o").write_text("obj", encoding="utf-8")
            self.assertTrue(wt_ext_dir.is_dir())

            self.assertTrue(cleanup_external_dirs(cfg, receipt))
            self.assertFalse(wt_ext_dir.exists())
            # Cleaning an already-deleted dir returns False cleanly.
            self.assertFalse(cleanup_external_dirs(cfg, receipt))

            # Path traversal keys must be rejected.
            bad_receipt = dict(receipt, id="../escape")
            with self.assertRaises(AppError):
                cleanup_external_dirs(cfg, bad_receipt)
            bad_cfg = dict(cfg, repoKey="../escape")
            with self.assertRaises(AppError):
                cleanup_external_dirs(bad_cfg, receipt)

            # Symlink planted inside externalDirsRoot pointing outside must be refused!
            outside = env.root / "outside-precious"
            outside.mkdir()
            (outside / "safe.txt").write_text("keep", encoding="utf-8")
            repo_ext_parent = wt_ext_dir.parent
            repo_ext_parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(outside), str(wt_ext_dir))
            with self.assertRaises(AppError):
                cleanup_external_dirs(cfg, receipt)
            self.assertTrue((outside / "safe.txt").is_file())

    def test_partial_seed_clone_failure_is_atomic_and_retries_cleanly(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="crate-atomic", cargo=True)
            cfg = env.make_config(repo, external_dirs=["target"])
            wt = env.root / "wt-atomic"
            wt.mkdir()
            receipt = env.make_receipt(cfg, wt)

            seed = env.root / "seed-partial"
            unreadable = seed / "zzz_unreadable"
            unreadable.mkdir(parents=True)
            (seed / "aaa_first.txt").write_text("first", encoding="utf-8")
            (unreadable / "needed.o").write_text("needed", encoding="utf-8")
            os.chmod(unreadable, 0o000)
            try:
                with self.assertRaises(AppError):
                    ensure_external_links(cfg, receipt, seed_sources={"target": str(seed)})
            finally:
                os.chmod(unreadable, 0o755)

            target_dir = Path(external_target_path(cfg, receipt, "target"))
            self.assertFalse(target_dir.exists())
            self.assertFalse((wt / "target").exists())
            parent = target_dir.parent
            if parent.exists():
                self.assertEqual([p.name for p in parent.iterdir() if p.name.startswith(".t3-lfs-")], [])

            # Retry after fixing permissions clones all seed files completely.
            res = ensure_external_links(cfg, receipt, seed_sources={"target": str(seed)})
            self.assertEqual([c.status for c in res], ["created"])
            self.assertEqual([c.status for c in inspect_external_links(cfg, receipt)], ["ok"])
            self.assertEqual((target_dir / "aaa_first.txt").read_text(encoding="utf-8"), "first")
            self.assertEqual((target_dir / "zzz_unreadable" / "needed.o").read_text(encoding="utf-8"), "needed")

            # Destination inside source directory is explicitly rejected.
            with self.assertRaises(AppError):
                clone_tree_cow(str(seed), str(seed / "nested-dst"), macos=is_macos())

    def test_empty_keys_rejected_and_parent_file_returns_file_conflict(self) -> None:
        with TempStateEnv() as env:
            repo = make_temp_git_repo(env.root, name="crate-edge", cargo=True)
            cfg = env.make_config(repo, external_dirs=["sub/target"])
            wt = env.root / "wt-edge"
            wt.mkdir()
            receipt = env.make_receipt(cfg, wt)

            # Empty repoKey / id must raise AppError rather than falling back to path_id.
            with self.assertRaises(AppError):
                external_worktree_dir(dict(cfg, repoKey=""), receipt)
            with self.assertRaises(AppError):
                external_worktree_dir(cfg, dict(receipt, id=""))

            # Omitted (None) keys still fall back to path_id.
            cfg_no_key = {k: v for k, v in cfg.items() if k != "repoKey"}
            rec_no_id = {k: v for k, v in receipt.items() if k != "id"}
            self.assertEqual(external_worktree_dir(cfg_no_key, rec_no_id), external_worktree_dir(cfg, receipt))

            # Intermediate parent regular file reports file_conflict instead of raising NotADirectoryError.
            parent_file = wt / "sub"
            parent_file.write_text("regular-file", encoding="utf-8")
            insp = inspect_external_links(cfg, receipt)
            self.assertEqual([c.status for c in insp], ["file_conflict"])
            ens = ensure_external_links(cfg, receipt)
            self.assertEqual([c.status for c in ens], ["file_conflict"])
            self.assertEqual(parent_file.read_text(encoding="utf-8"), "regular-file")

            # Case-variant .git path is rejected before touching <wt>/.git.
            (wt / ".git").mkdir()
            bad_cfg = dict(cfg, externalDirs=[".GIT/hooks"])
            with self.assertRaises(AppError):
                ensure_external_links(bad_cfg, receipt)
            self.assertFalse((wt / ".git" / "hooks").is_symlink())


if __name__ == "__main__":
    unittest.main()
