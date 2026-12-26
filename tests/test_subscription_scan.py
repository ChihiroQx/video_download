"""仅使用隔离的临时目录测试订阅扫描，不依赖用户目录或网络。"""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from subscription_scan import scan_directory


class SubscriptionScanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / '专属目录'
        self.root.mkdir()

    def video(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'test')
        return str(path)

    def scan(self, recursive=False, season=1):
        return scan_directory(str(self.root), recursive, season, lambda: False)

    def test_supported_names_and_queue_uuid(self):
        names = ['动漫 第1集.mp4', '动漫 EP002.MKV', '动漫 S01E03.mp4', '动漫 - 004.mp4',
                 '动漫 [05][1080P].mkv', '006.mp4', '动漫 第7集-85f979d0-6277-4780-aead-376260121112.mp4',
                 '动漫 第一季 第０８话.mp4', '动漫 第9集 1920x1080.mp4']
        expected = {i: self.video(name) for i, name in enumerate(names, 1)}
        self.assertEqual(self.scan(), (expected, []))
        for path in expected.values():
            self.assertEqual(Path(path).read_bytes(), b'test')

    def test_conflicts_years_quality_and_ranges(self):
        unclear = [self.video(n) for n in ('2026.mp4', '预告-1080.mkv', '电影.1080P.mp4',
                   '剧名 S02E01.mp4', '剧名 第二季 第2集.mkv', '剧名 EP03-04.mp4', '剧名 第5集 第6集.mp4',
                   '无编号.mp4', '剧 [07][08].mp4', '剧 EP09 [10].mkv', '剧 S01E11E12.mp4', '000.mp4')]
        for name in ('01.mp4.part', '02.part.mp4', '03.tmp.mp4', '.04.mp4', '05.srt', '06.f137.mp4'):
            self.video(name)
        self.assertEqual(self.scan(), ({}, sorted(unclear)))

    def test_recursion_and_duplicate_versions(self):
        first = self.video('001.mkv')
        duplicate = self.video('001.mp4')
        second = self.video('Season 02/002.mp4')
        self.assertEqual(self.scan(), ({1: first}, [duplicate]))
        self.assertEqual(self.scan(True), ({1: first}, sorted([duplicate, second])))
        self.assertEqual(self.scan(True, 2), ({1: first, 2: second}, [duplicate]))

    def test_cancel_offline_and_nested_error_are_not_empty_results(self):
        self.video('folder/012.mp4')
        with self.assertRaises(OSError):
            scan_directory(str(self.root / 'offline'), False, 1, lambda: False)
        with self.assertRaises(OSError):
            scan_directory(str(self.root), True, 1, lambda: True)
        original = os.scandir

        def fail_subfolder(path):
            if Path(path).name == 'folder':
                raise PermissionError('目录不可用')
            return original(path)

        with patch('subscription_scan.os.scandir', side_effect=fail_subfolder):
            with self.assertRaises(PermissionError):
                self.scan(True)
