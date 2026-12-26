"""Unit tests for t3_lfs_worktree.mounts (mount parsing, identity, nesting)."""

from __future__ import annotations

import os
import unittest

from t3_lfs_worktree.errors import AppError
from t3_lfs_worktree.mounts import (
    check_directory_identity,
    dir_identity,
    directory_is_empty,
    mount_fs_error,
    mount_is_layerfs,
    parse_linux_mountinfo_text,
    parse_macos_mount_output,
    reject_nested_layout_items,
    safe_rmdir,
)
from tests.v2.fakes import TempStateEnv


class TestMounts(unittest.TestCase):
    def test_parse_macos_mount_output_and_layerfs_detection(self) -> None:
        sample = (
            "/dev/disk3s1s1 on / (apfs, sealed, local, read-only, journaled)\n"
            "127.0.0.1:/export/wt1 on /Users/me/wt 1 (nfs, nodev, nosuid, mounted by me)\n"
            "127.0.0.1:/export/dup on /Users/me/stacked (nfs, nodev)\n"
            "127.0.0.1:/export/dup2 on /Users/me/stacked (nfs, nodev)\n"
        )
        parsed = parse_macos_mount_output(sample)
        self.assertEqual(parsed["/"]["kind"], "apfs")
        self.assertFalse(mount_is_layerfs(parsed["/"], macos=True))
        self.assertEqual(parsed["/Users/me/wt 1"], {"kind": "nfs", "source": "127.0.0.1:/export/wt1"})
        self.assertTrue(mount_is_layerfs(parsed["/Users/me/wt 1"], macos=True))
        self.assertEqual(parsed["/Users/me/stacked"]["kind"], "stacked")
        self.assertFalse(mount_is_layerfs(parsed["/Users/me/stacked"], macos=True))

        with self.assertRaises(AppError):
            parse_macos_mount_output("unparseable garbage line\n")

    def test_parse_linux_mountinfo_text_with_escapes_and_stacking(self) -> None:
        sample = (
            "36 35 98:0 / /mnt/with\\040space rw,relatime - fuse layerfs rw\n"
            "37 35 0:50 / /mnt/other rw - ext4 /dev/sda1 rw\n"
            "38 35 0:51 / /mnt/stacked rw - fuse layerfs rw\n"
            "39 38 0:52 / /mnt/stacked rw - fuse layerfs rw\n"
        )
        parsed = parse_linux_mountinfo_text(sample)
        self.assertIn("/mnt/with space", parsed)
        self.assertTrue(mount_is_layerfs(parsed["/mnt/with space"], macos=False))
        self.assertFalse(mount_is_layerfs(parsed["/mnt/other"], macos=False))
        self.assertEqual(parsed["/mnt/stacked"]["kind"], "stacked")
        self.assertFalse(mount_is_layerfs(parsed["/mnt/stacked"], macos=False))

    def test_reject_nested_layout_items(self) -> None:
        with TempStateEnv() as env:
            p1 = str(env.root / "task" / "repo-a")
            p2 = str(env.root / "task" / "repo-b")
            # Siblings are allowed.
            reject_nested_layout_items(
                [{"worktreePath": p1, "repoRoot": "/a"}, {"worktreePath": p2, "repoRoot": "/b"}],
                context="siblings",
            )
            # Nested checkout must be rejected.
            nested = str(env.root / "task" / "repo-a" / "subrepo")
            with self.assertRaises(AppError):
                reject_nested_layout_items(
                    [{"worktreePath": p1, "repoRoot": "/a"}, {"worktreePath": nested, "repoRoot": "/sub"}],
                    context="nested",
                )

    def test_dir_identity_safe_rmdir_and_mount_fs_error(self) -> None:
        with TempStateEnv() as env:
            d = env.root / "empty-dir"
            d.mkdir()
            ident = dir_identity(str(d))
            check_directory_identity(str(d), ident)
            self.assertTrue(directory_is_empty(str(d)))
            # Missing .git -> mount_fs_error reports error string.
            self.assertIsNotNone(mount_fs_error(str(d)))

            # Non-empty dir refused by safe_rmdir.
            (d / ".git").write_text("gitdir: /tmp/x\n", encoding="utf-8")
            self.assertIsNone(mount_fs_error(str(d)))
            with self.assertRaises(AppError):
                safe_rmdir(str(d), expected=ident)

            (d / ".git").unlink()
            # Wrong identity refused.
            with self.assertRaises(AppError):
                safe_rmdir(str(d), expected={"dev": ident["dev"], "ino": ident["ino"] + 99999})
            # Correct empty dir removed cleanly.
            safe_rmdir(str(d), expected=ident)
            self.assertFalse(d.exists())

            # Symlink rejected by dir_identity and safe_rmdir.
            target = env.root / "real"
            target.mkdir()
            sym = env.root / "sym"
            os.symlink(target, sym)
            with self.assertRaises(AppError):
                dir_identity(str(sym))
            with self.assertRaises(AppError):
                safe_rmdir(str(sym))


if __name__ == "__main__":
    unittest.main()
