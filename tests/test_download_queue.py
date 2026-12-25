import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

import download_engine
from download_queue import DownloadQueue

REAL_DOWNLOAD = download_engine.download_video


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / 'queue.json'
        self.options = dict(out_dir=str(self.root / 'out'), want_audio=False,
                            duration=None, skip_exist=True)
        self.queues = []
        self.mock = patch('download_engine.download_video', side_effect=self.success).start()
        self.addCleanup(patch.stopall)

    def tearDown(self):
        for queue in self.queues:
            queue.close()
        self.tmp.cleanup()

    def queue(self, **kwargs):
        queue = DownloadQueue(self.path, lambda _: None, 'ffmpeg', **kwargs)
        self.queues.append(queue)
        return queue

    @staticmethod
    def item(url='https://example/video', **kwargs):
        return dict(title='固定标题', url=url, **kwargs)

    @staticmethod
    def success(url, options, cancel, pause, progress, log):
        if cancel():
            raise download_engine.DownloadCancelled()
        if pause():
            raise download_engine.DownloadPaused()
        filename = options['outtmpl'].replace('%%', '%').replace('%(ext)s', 'mp4')
        Path(filename).write_bytes(b'video')
        progress(dict(status='finished', downloaded_bytes=10, total_bytes=10,
                      speed=20, filename=filename))
        for processor in options.get('postprocessors', []):
            if processor['key'] == 'FFmpegExtractAudio':
                Path(filename).with_suffix('.mp3').write_bytes(b'audio')

    def wait(self, predicate, timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            threading.Event().wait(.005)
        self.fail('等待队列状态超时')

    def done(self, queue, count=1):
        self.wait(lambda: len(queue.snapshot()) == count and
                  all(t['state'] == 'done' for t in queue.snapshot()))

    def test_fragment_limits_reach_engine_and_survive_reload(self):
        queue = self.queue()
        # 旧版调用不传并发数；损坏的值也必须限制在安全范围内。
        cases = [({}, 4), ({'fragment_concurrency': 9999}, 4),
                 ({'fragment_concurrency': 1}, 1), ({'fragment_concurrency': 8}, 8)]
        for i, (extra, _) in enumerate(cases):
            queue.add([self.item(f'https://example/{i}.m3u8')], {**self.options, **extra})
        self.done(queue, len(cases))
        expected = [value for _, value in cases]
        self.assertEqual([call.args[1]['concurrent_fragment_downloads']
                          for call in self.mock.call_args_list], expected)
        queue.close()
        self.assertEqual([t['options']['fragment_concurrency']
                          for t in self.queue().snapshot()], expected)

    def test_add_copy_options_dedupe_and_completed(self):
        queue = self.queue()
        items = [self.item(), self.item('https://example/second')]
        self.assertEqual(queue.add(items, self.options), 2)
        self.done(queue, 2)
        items[0]['title'] = 'changed'
        self.options['out_dir'] = 'changed'
        snapshot = queue.snapshot()
        uuid.UUID(snapshot[0]['id'])
        snapshot[0]['options']['out_dir'] = 'changed'
        snapshot.clear()
        self.assertEqual(len(queue.snapshot()), 2)
        self.assertEqual(queue.snapshot()[0]['title'], '固定标题')
        self.assertNotEqual(queue.snapshot()[0]['options']['out_dir'], 'changed')
        original = queue.snapshot()[0]['options']
        self.assertEqual(queue.add([self.item()], original), 0)
        calls = self.mock.call_count
        queue.start()
        self.assertEqual(self.mock.call_count, calls)
        outputs = [Path(t['output']) for t in queue.snapshot()]
        queue.clear_completed()
        self.assertEqual(queue.snapshot(), [])
        self.assertTrue(all(path.exists() for path in outputs))

    def test_restore_states_without_autostart(self):
        queue = self.queue()
        queue.add([self.item(str(i)) for i in range(5)], self.options)
        self.done(queue, 5)
        queue.close()
        data = json.loads(self.path.read_text(encoding='utf-8'))
        for task, state in zip(data['tasks'], ['running', 'waiting', 'paused', 'done', 'failed']):
            task['state'] = state
        self.path.write_text(json.dumps(data), encoding='utf-8')
        calls = self.mock.call_count
        restored = self.queue()
        self.assertEqual([t['state'] for t in restored.snapshot()],
                         ['paused', 'paused', 'paused', 'done', 'failed'])
        self.assertEqual(self.mock.call_count, calls)
        self.assertEqual([t['id'] for t in restored.snapshot()], [t['id'] for t in data['tasks']])
        restored.start()
        self.done(restored, 5)

    def controlled(self):
        entered = threading.Event()
        release = threading.Event()
        def download(url, options, cancel, pause, progress, log):
            entered.set()
            while not release.wait(.003):
                if cancel():
                    raise download_engine.DownloadCancelled()
                if pause():
                    raise download_engine.DownloadPaused()
            return self.success(url, options, cancel, pause, progress, log)
        self.mock.side_effect = download
        return entered, release

    def test_pause_resume_remove_and_dynamic_append(self):
        entered, release = self.controlled()
        queue = self.queue()
        queue.add([self.item()], self.options)
        self.assertTrue(entered.wait(2))
        first = queue.snapshot()[0]['id']
        queue.add([self.item('https://example/second')], self.options)
        queue.pause()
        self.wait(lambda: queue._active is None)
        self.assertEqual([t['state'] for t in queue.snapshot()], ['paused', 'paused'])
        queue.resume([first])
        self.wait(lambda: queue._active == first)
        queue.remove([first])
        self.wait(lambda: queue._active is None)
        self.assertEqual(len(queue.snapshot()), 1)
        release.set()
        queue.resume()
        self.done(queue)
        queue.add([self.item('https://example/third')], self.options)
        self.done(queue, 2)

    def test_fast_resume_retains_request(self):
        entered, release = self.controlled()
        queue = self.queue()
        queue.add([self.item()], self.options)
        self.assertTrue(entered.wait(2))
        queue.pause()
        queue.resume()
        release.set()
        self.done(queue)

    def test_failure_does_not_stop_next_and_start_retries_failed(self):
        def download(url, *args):
            if url.endswith('bad'):
                raise RuntimeError('download error')
            self.success(url, *args)
        self.mock.side_effect = download
        queue = self.queue()
        queue.add([self.item('https://example/bad'), self.item()], self.options)
        self.wait(lambda: [t['state'] for t in queue.snapshot()] == ['failed', 'done'])
        self.assertIn('download error', queue.snapshot()[0]['error'])
        self.mock.side_effect = self.success
        queue.start()
        self.done(queue, 2)

    def test_close_saves_all_unfinished_and_rejects_late_add(self):
        entered, _ = self.controlled()
        queue = self.queue()
        queue.add([self.item(str(i)) for i in range(8)], self.options)
        self.assertTrue(entered.wait(2))
        queue.close()
        self.assertFalse(queue._worker.is_alive())
        self.assertEqual([t['state'] for t in queue.snapshot()], ['paused'] * 8)
        with self.assertRaises(RuntimeError):
            queue.add([self.item('late')], self.options)
        restored = self.queue()
        self.assertEqual(queue.snapshot(), restored.snapshot())

    def test_concurrent_add_and_close_no_lost_accepted_tasks(self):
        self.controlled()
        queue = self.queue()
        accepted = []
        barrier = threading.Barrier(2)
        def add():
            barrier.wait()
            for i in range(30):
                try:
                    accepted.append(queue.add([self.item(str(i))], self.options))
                except RuntimeError:
                    break
        thread = threading.Thread(target=add)
        thread.start()
        barrier.wait()
        queue.close()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        restored = self.queue()
        self.assertEqual(len(restored.snapshot()), sum(accepted))

    def test_atomic_failure_visible_and_previous_file_unchanged(self):
        queue = self.queue()
        queue.add([self.item()], self.options)
        self.done(queue)
        queue.close()
        original = self.path.read_bytes()
        second = self.queue()
        with patch('download_queue.os.replace', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                second.add([self.item('new')], self.options)
        self.assertIn('disk full', second.save_error)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.root.glob('*.tmp')), [])

    def test_corrupt_load_preserves_original_even_on_close(self):
        original = b'{broken json'
        self.path.write_bytes(original)
        queue = self.queue()
        self.assertTrue(queue.load_error)
        self.assertEqual(queue.snapshot(), [])
        with self.assertRaises(RuntimeError):
            queue.start()
        queue.close()
        self.assertEqual(self.path.read_bytes(), original)

    def test_corrupt_schema_preserved_and_exposed(self):
        queue = self.queue()
        queue.add([self.item()], self.options)
        self.done(queue)
        queue.close()
        baseline = queue.snapshot()[0]
        cases = [('title', 123), ('url', []), ('referer', {}),
                 ('progress', '50'), ('progress', -1), ('progress', 101),
                 ('progress', float('nan')), ('speed', '1'),
                 ('speed', float('inf')), ('downloaded_bytes', -1),
                 ('total_bytes', '20'), ('total_bytes', True),
                 ('options.duration', '30'), ('options.duration', -1),
                 ('options.duration', float('nan')), ('options.duration', True)]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                task = json.loads(json.dumps(baseline))
                if field.startswith('options.'):
                    task['options'][field.split('.')[1]] = value
                else:
                    task[field] = value
                original = json.dumps({'tasks': [task]}).encode('utf-8')
                self.path.write_bytes(original)
                restored = self.queue()
                self.assertTrue(restored.load_error)
                self.assertEqual(restored.snapshot(), [])
                restored.close()
                self.assertEqual(self.path.read_bytes(), original)

    def test_episode_refresh_and_browser_thread_ownership(self):
        threads = []
        class Pool:
            def __init__(self, **kwargs):
                threads.append(('create', threading.get_ident()))
            def close(self):
                threads.append(('close', threading.get_ident()))
        with patch('download_queue.BrowserPool', Pool), patch('download_queue.sniff_page',
                return_value=('new title', ['https://cdn/new.m3u8'], [])) as sniff:
            queue = self.queue()
            queue.add([self.item('https://site/episode', is_episode=True)], self.options)
            self.done(queue)
            self.assertEqual(self.mock.call_args.args[0], 'https://cdn/new.m3u8')
            self.assertEqual(queue.snapshot()[0]['title'], '固定标题')
            self.assertFalse(sniff.call_args.kwargs['collect_episodes'])
            queue.close()
        self.assertEqual(threads[0][1], threads[1][1])
        self.assertNotEqual(threads[0][1], threading.get_ident())

    def test_expired_stream_refresh_keeps_original_url_and_path(self):
        urls = []
        templates = []
        def download(url, options, *args):
            urls.append(url)
            templates.append(options['outtmpl'])
            if len(urls) == 1:
                raise RuntimeError('403 expired')
            self.success(url, options, *args)
        self.mock.side_effect = download
        with patch('download_queue.BrowserPool'), patch('download_queue.sniff_page',
                return_value=('ignored', ['https://cdn/new'], [])):
            queue = self.queue()
            queue.add([self.item('https://cdn/old', referer='https://site/ep', is_m3u8=True)], self.options)
            self.done(queue)
            queue.close()
        self.assertEqual(urls, ['https://cdn/old', 'https://cdn/new'])
        self.assertEqual(templates[0], templates[1])
        self.assertEqual(queue.snapshot()[0]['url'], 'https://cdn/old')

    def test_audio_success_and_failure(self):
        queue = self.queue()
        options = dict(self.options, want_audio=True, duration=30)
        queue.add([self.item()], options)
        self.done(queue)
        self.assertTrue(queue.snapshot()[0]['output'].endswith('.mp3'))
        self.assertEqual(self.mock.call_args.args[1]['postprocessor_args'],
                         {'ExtractAudio+ffmpeg_o': ['-t', '30']})
        def fail(url, options, *args):
            raise RuntimeError('audio conversion failed')
        self.mock.side_effect = fail
        queue.add([self.item('https://example/audio-fail')], options)
        self.wait(lambda: queue.snapshot()[1]['state'] == 'failed')
        self.assertIn('audio conversion failed', queue.snapshot()[1]['error'])

    def test_audio_missing_output_is_failed(self):
        self.mock.side_effect = lambda *args: None
        queue = self.queue()
        queue.add([self.item()], dict(self.options, want_audio=True))
        self.wait(lambda: queue.snapshot()[0]['state'] == 'failed')
        self.assertIn('MP3', queue.snapshot()[0]['error'])

    def test_progress_unknown_total_and_callback_copy(self):
        values = []
        def callback(tasks):
            values.extend(t['progress'] for t in tasks)
            if tasks:
                tasks[0]['title'] = 'mutated callback copy'
        def download(url, options, cancel, pause, progress, log):
            progress(dict(downloaded_bytes=15, speed=12))
            progress(dict(downloaded_bytes=500, total_bytes=100, speed=12))
            self.success(url, options, cancel, pause, progress, log)
        self.mock.side_effect = download
        queue = self.queue(on_change=callback)
        queue.add([self.item()], self.options)
        self.done(queue)
        self.assertIn(None, values)
        self.assertIn(100, values)
        self.assertEqual(queue.snapshot()[0]['title'], '固定标题')


    def test_dedupe_includes_audio_duration(self):
        queue = self.queue()
        self.assertEqual(queue.add([self.item()], dict(self.options, want_audio=True, duration=30)), 1)
        self.assertEqual(queue.add([self.item()], dict(self.options, want_audio=True, duration=60)), 1)
        self.assertEqual(queue.add([self.item()], dict(self.options, want_audio=True, duration=30.0)), 0)
        self.done(queue, 2)
        self.assertNotEqual(queue.snapshot()[0]['output'], queue.snapshot()[1]['output'])

    def test_real_engine_with_mock_ytdlp_audio_hooks(self):
        settings_seen = []
        class FakeYDL:
            def __init__(self, settings):
                self.settings = settings
                settings_seen.append(settings)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def download(self, urls):
                self.settings['logger'].debug('mock extractor')
                filename = self.settings['outtmpl'].replace('%(ext)s', 'mp3')
                Path(filename).write_bytes(b'audio')
                for hook in self.settings['progress_hooks']:
                    hook(dict(status='finished', total_bytes=5, downloaded_bytes=5))
                for hook in self.settings['postprocessor_hooks']:
                    hook(dict(status='finished', info_dict={'filepath': filename}))
                return 0
        self.mock.side_effect = REAL_DOWNLOAD
        with patch('yt_dlp.YoutubeDL', FakeYDL):
            queue = self.queue()
            queue.add([self.item()], dict(self.options, want_audio=True, duration=12))
            self.done(queue)
            queue.close()
        settings = settings_seen[0]
        self.assertTrue(settings['continuedl'])
        self.assertEqual(settings['postprocessors'][0]['key'], 'FFmpegExtractAudio')
        self.assertEqual(settings['postprocessor_args'], {'ExtractAudio+ffmpeg_o': ['-t', '12']})
        self.assertEqual(queue.snapshot()[0]['progress'], 100)

    def test_real_engine_resumes_persisted_partial_with_range(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        payload = b'range resume deterministic fixture\x00\xff' * 1024
        offset = 4096
        ranges = []
        served = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requested = self.headers.get('Range')
                if requested:
                    ranges.append(requested)
                    start_text, end_text = requested.removeprefix('bytes=').split('-', 1)
                    start = int(start_text)
                    end = int(end_text) if end_text else len(payload) - 1
                    body = payload[start:end + 1]
                    self.send_response(206)
                    self.send_header('Content-Range', f'bytes {start}-{end}/{len(payload)}')
                    served.append((start, len(body)))
                else:
                    body = payload
                    self.send_response(200)
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Content-Type', 'video/mp4')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # Metadata extraction may close its initial request early.
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            entered, _ = self.controlled()
            original = self.queue()
            original.add([self.item(f'http://127.0.0.1:{server.server_port}/resume.mp4')], self.options)
            self.assertTrue(entered.wait(2))
            task = original.snapshot()[0]
            original.close()
            expected = Path(self.options['out_dir']) / (task['title'] + '-' + task['id'] + '.mp4')
            partial = Path(str(expected) + '.part')
            partial.write_bytes(payload[:offset])
            self.mock.side_effect = REAL_DOWNLOAD
            restored = self.queue()
            self.assertEqual(restored.snapshot()[0]['id'], task['id'])
            self.assertEqual(restored.snapshot()[0]['state'], 'paused')
            restored.resume([task['id']])
            self.wait(lambda: restored.snapshot()[0]['state'] in {'done', 'failed'}, timeout=30)
            result = restored.snapshot()[0]
            self.assertEqual(result['state'], 'done', result['error'])
            self.assertEqual(result['output'], str(expected))
            self.assertEqual(expected.read_bytes(), payload)
            self.assertFalse(partial.exists())
            self.assertIn(f'bytes={offset}-', ranges)
            self.assertIn((offset, len(payload) - offset), served)
            restored.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_real_engine_local_http_download(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        payload = b'local deterministic video fixture' * 100
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', 'video/mp4')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.mock.side_effect = REAL_DOWNLOAD
        try:
            queue = self.queue()
            queue.add([self.item(f'http://127.0.0.1:{server.server_port}/fixture.mp4')], self.options)
            self.wait(lambda: queue.snapshot()[0]['state'] in {'done', 'failed'}, timeout=30)
            task = queue.snapshot()[0]
            self.assertEqual(task['state'], 'done', task['error'])
            self.assertEqual(Path(task['output']).read_bytes(), payload)
            queue.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)


if __name__ == '__main__':
    unittest.main()
