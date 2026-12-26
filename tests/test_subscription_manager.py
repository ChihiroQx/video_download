"""追剧账本回归：使用隔离目录，不访问真实用户设置和站点。"""
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from site_rules import RuleConfig
from subscription_manager import SubscriptionManager


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'subscriptions.json'
        self.lookup = RuleConfig(str(self.root / 'rules.json')).find_profile
        self.events = Queue()
        self.queue = Mock(load_error=None)
        self.queue.snapshot.return_value = []
        self.queue.add.return_value = 1
        self.manager = self.open_manager()
        self.pages = {n: f'https://www.olevod.com/player/vod/2-88282-{n}.html' for n in range(1, 6)}
        self.sid = 'olevod:2-88282'

    def open_manager(self):
        manager = SubscriptionManager(self.path, self.queue, self.lookup, lambda: 4, self.events, lambda: None)
        self.addCleanup(manager.close)
        return manager

    def check(self, pages):
        with patch('subscription_manager.fetch_episodes', return_value=pages):
            self.manager.check()
            kind, result = self.events.get(timeout=3)
            self.assertEqual(kind, 'subscription_result')
            self.manager.accept(*result)

    def test_auto_join_and_unsubscribe(self):
        task = dict(id='1', title='动画 第2集', state='done', url=self.pages[2], is_episode=True,
                    output=str(self.root / '2.mp4'), options=dict(out_dir=str(self.root)))
        self.queue.snapshot.return_value = [task]
        self.manager.sync([task])
        self.assertEqual(self.manager.states(self.sid), {2: 'owned'})
        self.manager.remove(self.sid)
        manager = self.open_manager()
        manager.sync([task, dict(task, id='2', url=self.pages[3], title='动画 第3集')])
        self.assertFalse(manager.items)

    def test_offline_preserves_scan_and_site_failure_preserves_pages(self):
        local = self.root / 'show'
        local.mkdir()
        (local / 'EP02.mp4').write_bytes(b'test')
        m = self.manager
        m.add(self.pages[1], '动画', str(self.root), scan_dir=str(local), auto_download=True)
        self.check(self.pages)
        self.queue.add.assert_not_called()
        self.check({})
        self.assertTrue(m.items[self.sid]['error'])
        self.assertEqual(m.states(self.sid)[5], 'new')
        with patch('subscription_manager.scan_directory', side_effect=OSError('offline')):
            self.check(self.pages)
        restored = self.open_manager()
        self.assertEqual(restored.states(self.sid)[2], 'owned')
        self.assertIn('offline', restored.items[self.sid]['error'])
        self.queue.add.assert_not_called()

    def test_only_new_releases_auto_download(self):
        m = self.manager
        m.add(self.pages[1], '动画', str(self.root), auto_download=True)
        self.check({1: self.pages[1], 2: self.pages[2]})
        m.ignore(self.sid, [4])
        self.check(self.pages)
        batch, options = self.queue.add.call_args.args
        self.assertEqual([x['url'] for x in batch], [self.pages[3], self.pages[5]])
        self.assertEqual(options['fragment_concurrency'], 4)
        m.edit(self.sid, completed=True)
        m.check()
        self.assertFalse(m.busy)

    def test_stale_check_after_removal_is_discarded(self):
        m = self.manager
        m.add(self.pages[1], '动画', str(self.root))
        with patch('subscription_manager.fetch_episodes', return_value=self.pages):
            m.check()
            _, response = self.events.get(timeout=3)
        m.remove(self.sid)
        m.add(self.pages[1], '新订阅', str(self.root))
        m.accept(*response)
        self.assertEqual(m.items[self.sid]['pages'], {})
