# -*- coding: utf-8 -*-
"""覆盖追剧来源识别与目录检查，所有网络测试均使用内存页面。"""
from email.message import Message
from unittest import TestCase
from unittest.mock import MagicMock, patch

from extractor import ep_item
from site_rules import BUILTIN_RULES, SiteProfile, match_profile
from subscription_source import fetch_episodes, identify, task_source


class SubscriptionSourceTests(TestCase):
    def setUp(self):
        self.url = 'https://www.olevod.com/player/vod/2-88282-1.html'
        self.third = self.url.replace('-1.html', '-3.html')
        self.lookup = lambda url: match_profile(url, BUILTIN_RULES)
        self.profile = self.lookup(self.url)
        self.sid = 'olevod:2-88282'
        self.open = patch('subscription_source.urlopen').start()
        self.pool = patch('subscription_source.BrowserPool').start()
        self.addCleanup(patch.stopall)
        self.response = self.open.return_value.__enter__.return_value
        self.response.headers = Message()
        self.response.url = self.url

    def test_identity_checks_host_and_path(self):
        self.assertEqual(identify(self.url + '?ref=abc#play', self.profile), (self.sid, 1))
        for bad in (self.url.replace('.com', '.com.invalid'), self.url + '.mp4',
                    self.url.replace('https:', 'file:'), self.url.replace('-1.html', '-0.html'),
                    'https://www.olevod.com/?target=' + self.url):
            self.assertIsNone(identify(bad, self.profile))
        self.assertIsNone(identify('https://ddys.pro/title/', self.lookup('https://ddys.pro/title/')))

    def test_queue_records_with_and_without_pre_resolved_stream(self):
        # 即便从第一集开始批量解析，预嗅探失败时仍要取当前集而非 referer 的第一集。
        for streams in ([], ['https://cdn.example/clip.m3u8']):
            task = ep_item('标题-A', 3, self.third, streams, self.url)
            self.assertEqual(task_source(task, self.lookup), (self.sid, 3, self.third, '标题-A'))
            task['options'] = {'want_audio': True}
            self.assertIsNone(task_source(task, self.lookup))

    def test_movie_and_inconsistent_episode_not_subscribed(self):
        task = {'title': '未确认', 'url': 'https://cdn.example/movie.mp4', 'referer': self.url}
        self.assertIsNone(task_source(task, self.lookup))
        self.assertEqual(task_source(task, self.lookup, allow_single=True)[1], 1)
        task['title'] = '剧名 第03集'
        self.assertIsNone(task_source(task, self.lookup))

    def test_http_catalog_ignores_foreign_series_and_gaps(self):
        self.response.read.return_value = '''
            <a href="/player/vod/2-88282-1.html">第1集</a>
            <a href="2-88282-3.html">第3集</a>
            <a title="第80集" href="/player/vod/2-991-80.html">推荐</a>
            <a title="第90集" href="https://other.test/player/vod/2-88282-90.html"></a>
        '''.encode()
        self.assertEqual(fetch_episodes(self.url, self.profile, lambda: False),
                         {1: self.url, 3: self.third})
        self.open.assert_called_once()
        self.pool.assert_not_called()

    def test_custom_rule_without_links(self):
        profile = SiteProfile.from_dict(dict(name='local', domain='example.org',
            url_pattern=r'/ep/(\w+)/(\d+)', episode_pattern=r'data-ep="(\d+)"',
            url_template='{origin}/ep/{vid}/{ep}'))
        self.response.url = 'https://example.org/ep/test/3'
        self.response.read.return_value = b'<b data-ep="1"></b><b data-ep="3"></b>'
        self.assertEqual(list(fetch_episodes(self.response.url, profile, lambda: False)), [1, 3])

    def test_dynamic_page_blocks_media_and_closes_browser(self):
        self.open.side_effect = TimeoutError()
        page = self.pool.return_value.new_page.return_value
        page.url = self.url
        page.content.return_value = '<b title="第1集"></b><b title="第3集"></b>'
        self.assertEqual(fetch_episodes(self.url, self.profile, lambda: False),
                         {1: self.url, 3: self.third})
        route = MagicMock()
        route.request.resource_type = 'fetch'
        route.request.url = 'https://cdn.example/stream.ts?x=1'
        page.route.call_args.args[1](route)
        route.abort.assert_called_once()
        self.pool.return_value.close.assert_called_once()

    def test_unrecognized_redirect_and_cancel(self):
        with self.assertRaises(InterruptedError):
            fetch_episodes(self.url, self.profile, lambda: True)
        self.open.assert_not_called()
        self.response.url = self.third
        self.response.read.return_value = b''
        with self.assertRaises(ValueError):
            fetch_episodes(self.url, self.profile, lambda: False)
        self.pool.assert_not_called()

    def test_empty_page_is_not_an_empty_success(self):
        self.profile.load_wait_ms = 0
        self.response.read.return_value = b''
        page = self.pool.return_value.new_page.return_value
        page.url = self.url
        page.content.return_value = ''
        with self.assertRaises(ValueError):
            fetch_episodes(self.url, self.profile, lambda: False)
        self.pool.return_value.close.assert_called_once()

    def test_network_error_does_not_disclose_url(self):
        self.open.side_effect = TimeoutError()
        page = self.pool.return_value.new_page.return_value
        page.goto.side_effect = RuntimeError(self.url)
        with self.assertRaisesRegex(RuntimeError, 'TimeoutError') as caught:
            fetch_episodes(self.url, self.profile, lambda: False)
        self.assertNotIn(self.url, str(caught.exception))
        self.pool.return_value.close.assert_called_once()
