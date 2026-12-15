"""측정이 큰·바이너리 파일을 통째로 읽지 않는다 · 측정은 프로젝트당 하나만 (2026-12-15 회귀).

편집 목록에 10GB 영상(미추적·gitignore)이 들어가 numstat이 read_text로 통째 읽었고, 훅마다 뜬 측정 프로세스가 겹쳐
수십 GB까지 커져 PC가 재부팅됐다. 합성 데이터만(크기 상한을 작게 잡아 재현).
"""

import os
from unittest import mock

from tests.util import HarnessTestCase

from vmc_harness.core import textfile
from vmc_harness.task import lifecycle, scope


def _cfg(small):
    from vmc_harness.core import config
    real = config.get

    def get(key, root=None):
        if key == "task.text_read_max_bytes":
            return small
        return real(key, root)
    return mock.patch("vmc_harness.core.config.get", side_effect=get)


class ReadSmallTest(HarnessTestCase):
    def test_big_untracked_file_not_read(self):
        self.write("src/a.py", "a = 1\n")
        self.commit()
        self.write("raw/clip.txt", "x\n" * 100)
        task = {"base": {"head": None}, "edits": ["raw/clip.txt"]}
        with _cfg(50), mock.patch("pathlib.Path.read_text", side_effect=AssertionError("통째 읽기")):
            self.assertEqual(scope.numstat(self.root, task, ["raw/clip.txt"]), {"raw/clip.txt": (0, 0)})
        self.assertEqual(scope.numstat(self.root, task, ["raw/clip.txt"]), {"raw/clip.txt": (100, 0)})

    def test_binary_file_returns_none(self):
        self.write("raw/v.bin", "abc\x00def\n")
        self.assertIsNone(textfile.read_small(self.root, "raw/v.bin"))
        (self.root / "raw" / "t.txt").write_bytes("한글\r\n".encode("utf-8"))
        self.assertEqual(textfile.read_small(self.root, "raw/t.txt"), "한글\n")
        self.assertIsNone(textfile.read_small(self.root, "raw/none.txt"))


class MeasureLockTest(HarnessTestCase):
    def test_second_measure_skips_while_first_runs(self):
        lock = lifecycle._measure_lock(self.root)
        self.assertIsNotNone(lock)
        with mock.patch.object(lifecycle, "measure_pending", side_effect=AssertionError("겹쳐 잼")):
            self.assertEqual(lifecycle.run_measure(self.root), [])
        lock.unlink()
        with mock.patch.object(lifecycle, "measure_pending", return_value=["r"]) as mp:
            self.assertEqual(lifecycle.run_measure(self.root), ["r"])
            mp.assert_called_once()
        self.assertFalse(lock.exists())  # 끝나면 잠금을 푼다

    def test_stale_lock_taken_over(self):
        lock = lifecycle._measure_lock(self.root)
        old = lock.stat().st_mtime - 10 ** 6
        os.utime(str(lock), (old, old))
        with mock.patch.object(lifecycle, "measure_pending", return_value=[]):
            lifecycle.run_measure(self.root)
        self.assertFalse(lock.exists())
