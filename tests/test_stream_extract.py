import json
import tempfile
import unittest
from pathlib import Path

from download_engine import _media_size_from_info
from extractor import ep_item, items_from_streams
from site_rules import (
    BUILTIN_RULES,
    RuleConfig,
    match_profile,
    merge_missing_rules,
)
from stream_utils import (
    clean_page_title,
    extract_hook_sources_from_html,
    extract_streams_from_html,
    format_item_tag,
    fmt_filesize,
    pick_streams,
    dedupe_stream_records,
    select_preferred_sources,
)


DDYS_HTML = '''
<button onclick="switchSource(39164, 'https://fengbao12.com/video/weilai/fdbe695d475d/index.m3u8', 'm3u8')">
播放源 1
</button>
<script>
lastSource = {"id":39164,"name":"播放源 1",
  "url":"https:\\/\\/fengbao12.com\\/video\\/weilai\\/fdbe695d475d\\/index.m3u8",
  "quality":"1080P","format":"m3u8"};
</script>
<video src="https://fengbao12.com/video/weilai/fdbe695d475d/index.m3u8"></video>
'''


class StreamExtractTests(unittest.TestCase):
    def test_generic_html_extracts_plain_m3u8(self):
        html = '<script>var u = "https://cdn.example/video/index.m3u8";</script>'
        streams = extract_streams_from_html(html)
        self.assertEqual(streams, ['https://cdn.example/video/index.m3u8'])

    def test_generic_html_extracts_quoted_m3u8_without_site_hook(self):
        html = "customPlay(1, 'https://cdn.example/video/index.m3u8', 'm3u8')"
        streams = extract_streams_from_html(html)
        self.assertEqual(streams, ['https://cdn.example/video/index.m3u8'])

    def test_ddys_hooks_extract_labeled_index(self):
        profile = match_profile('https://ddys.pro/weilai/', BUILTIN_RULES)
        self.assertEqual(profile.name, 'ddys')
        sources = extract_hook_sources_from_html(DDYS_HTML, profile.hooks)
        urls = [item['url'] for item in sources]
        self.assertTrue(any(u.endswith('index.m3u8') for u in urls))
        self.assertTrue(any(item.get('label') == '播放源 1' for item in sources))
        picked = pick_streams(urls)
        self.assertEqual(
            picked,
            ['https://fengbao12.com/video/weilai/fdbe695d475d/index.m3u8'],
        )

    def test_pick_streams_keeps_index_m3u8(self):
        picked = pick_streams([
            'https://cdn.example/video/index.m3u8',
            'https://cdn.example/video/master.m3u8',
        ])
        self.assertEqual(picked, ['https://cdn.example/video/master.m3u8'])

        picked2 = pick_streams(['https://cdn.example/video/index.m3u8'])
        self.assertEqual(picked2, ['https://cdn.example/video/index.m3u8'])

    def test_clean_page_title_generic_keeps_subtitle(self):
        self.assertEqual(
            clean_page_title('某剧 - 第二季 | 站点名'),
            '某剧 - 第二季',
        )

    def test_clean_page_title_ddys_strips_marketing(self):
        profile = match_profile('https://ddys.pro/weilai/', BUILTIN_RULES)
        self.assertEqual(
            clean_page_title(
                '未来免费在线观看_高清网盘下载 - 低端影视',
                profile.title_strip_patterns,
            ),
            '未来',
        )

    def test_dedupe_same_m3u8_with_query(self):
        records = dedupe_stream_records([
            {'url': 'https://cdn.example/video/index.m3u8', 'label': '播放源 1'},
            {'url': 'https://cdn.example/video/index.m3u8?token=1', 'label': None},
            'https://cdn.example/video/index.m3u8#frag',
        ])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['label'], '播放源 1')

    def test_format_item_tag_includes_size(self):
        tag = format_item_tag({
            'duration': 7320,
            'filesize': 1.5 * 1024 * 1024 * 1024,
            'filesize_estimated': True,
            'quality': '1080P',
            'source_label': '播放源 1',
            'is_m3u8': True,
        })
        self.assertIn('2:02:00', tag)
        self.assertIn('约 1.5 GiB', tag)
        self.assertIn('1080P', tag)
        self.assertIn('播放源 1', tag)

    def test_select_preferred_source_checks_largest(self):
        items = [
            {'title': '未来 · 源1', 'filesize': 100, 'selected': True},
            {'title': '未来 · 源2', 'filesize': 400, 'selected': True},
            {'title': '未来 · 源3', 'filesize': 250, 'selected': True},
        ]
        select_preferred_sources(items)
        self.assertFalse(items[0]['selected'])
        self.assertTrue(items[1]['selected'])
        self.assertFalse(items[2]['selected'])

    def test_media_size_from_duration_and_bitrate(self):
        size, estimated = _media_size_from_info({
            'duration': 100,
            'tbr': 8000,
        })
        self.assertTrue(estimated)
        self.assertAlmostEqual(size, 100 * 8000 * 1000 / 8)

    def test_fmt_filesize(self):
        self.assertEqual(fmt_filesize(None), '')
        self.assertEqual(fmt_filesize(1024, estimated=False), '1.0 KiB')
        self.assertEqual(fmt_filesize(1024, estimated=True), '约 1.0 KiB')

    def test_generic_profile_defaults(self):
        profile = match_profile('https://unknown.example/watch/1', [])
        self.assertEqual(profile.name, 'generic')
        self.assertFalse(profile.wait_cloudflare)
        self.assertEqual(profile.goto_timeout_ms, 30000)
        self.assertEqual(profile.load_wait_ms, 8000)

    def test_merge_missing_rules_keeps_user_olevod(self):
        user = [{
            'name': 'olevod',
            'domain': 'olevod.com',
            'url_pattern': 'custom',
        }]
        merged = merge_missing_rules(user, BUILTIN_RULES)
        names = [rule['name'] for rule in merged]
        self.assertIn('olevod', names)
        self.assertIn('ddys', names)
        olevod = next(rule for rule in merged if rule['name'] == 'olevod')
        self.assertEqual(olevod['url_pattern'], 'custom')

    def test_rule_config_fills_missing_builtin(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'rules.json'
            path.write_text(
                json.dumps({'rules': [{'name': 'olevod', 'domain': 'olevod.com'}]}),
                encoding='utf-8',
            )
            config = RuleConfig(str(path))
            names = [rule['name'] for rule in config.rules]
            self.assertIn('ddys', names)
            saved = json.loads(path.read_text(encoding='utf-8'))
            self.assertIn('ddys', [rule['name'] for rule in saved['rules']])

    def test_items_from_streams_labels_sources(self):
        items = items_from_streams(
            '未来',
            [
                {'url': 'https://a.example/index.m3u8', 'label': '播放源 1'},
                {'url': 'https://b.example/index.m3u8', 'label': None},
            ],
            'https://ddys.pro/weilai/',
        )
        self.assertEqual(items[0]['title'], '未来 · 播放源 1')
        self.assertEqual(items[1]['source_label'], '源2')
        self.assertTrue(items[0]['is_m3u8'])

    def test_ep_item_uses_first_stream(self):
        ready = ep_item(
            '某剧', 2, 'https://site/ep2',
            [{'url': 'https://cdn/index.m3u8'}], 'https://site/',
        )
        self.assertEqual(ready['url'], 'https://cdn/index.m3u8')
        self.assertTrue(ready['is_m3u8'])
        pending = ep_item('某剧', 3, 'https://site/ep3', [], 'https://site/')
        self.assertTrue(pending['is_episode'])


if __name__ == '__main__':
    unittest.main()
