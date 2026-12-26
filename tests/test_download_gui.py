"""Tk integration: extraction rows can be replaced while queue downloads persist."""
import contextlib
import gc
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch

import app_runtime
import download_engine
import video_dl_gui as gui


class DownloadGuiTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.directory = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(app_runtime, 'user_data_dir', return_value=self.directory))
        self.stack.enter_context(patch.object(gui, 'SETTINGS_PATH', str(self.directory / 'settings.json')))
        self.stack.enter_context(patch.object(gui, 'RULES_PATH', str(self.directory / 'rules.json')))
        self.stack.enter_context(patch.object(gui, 'migrate_legacy_data'))
        self.stack.enter_context(patch.object(gui, 'find_ffmpeg', return_value=None))
        self.errors = []
        self.stack.enter_context(patch.object(gui.messagebox, 'showerror', side_effect=lambda *args, **kw: self.errors.append(args)))
        self.stack.enter_context(patch.object(gui.messagebox, 'showinfo'))
        self.release = threading.Event()
        self.entered = threading.Event()
        self.stack.enter_context(patch.object(download_engine, 'download_video', side_effect=self.download))
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.root.withdraw()
        self.app = gui.App(self.root)
        self.app.out_dir_var.set(str(self.directory / 'output'))
        self.addCleanup(self.cleanup_app)

    def cleanup_app(self):
        self.release.set()
        self.app.download_manager.close()
        try:
            for callback in self.root.tk.call('after', 'info'):
                self.root.after_cancel(callback)
            self.root.destroy()
        except tk.TclError:
            pass
        # Tk 对象的循环引用必须在主线程回收，不能留给后续队列 worker 的 GC。
        self.app.download_manager.on_change = None
        self.app.download_manager.log = None
        self.app.download_manager = None
        self.app = None
        self.root = None
        gc.collect()

    def download(self, url, options, cancel, pause, progress, log):
        progress(dict(status='downloading', downloaded_bytes=25, total_bytes=100, speed=2048))
        self.entered.set()
        while not self.release.wait(.01):
            if cancel():
                raise download_engine.DownloadCancelled()
            if pause():
                raise download_engine.DownloadPaused()
        if cancel():
            raise download_engine.DownloadCancelled()
        target = Path(options['outtmpl'].replace('%%', '%').replace('%(ext)s', 'mp4'))
        target.write_bytes(b'video')
        progress(dict(status='finished', downloaded_bytes=100, total_bytes=100, filename=str(target)))

    def pump(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            threading.Event().wait(.01)
        self.fail('等待 GUI 状态超时')

    @staticmethod
    def item(title, url):
        return dict(title=title, url=url, is_m3u8=False, is_episode=False, referer=None)

    def test_subscription_history_scan_and_download(self):
        # 真实 Tk、队列和目录；仅替换网络边界，确保检查时不解析视频源。
        app = self.app
        manager = app.subscriptions
        page = 'https://www.olevod.com/player/vod/2-88282-{}.html'
        pages = {n: page.format(n) for n in range(1, 6)}
        local = self.directory / 'local'
        local.mkdir()
        (local / '剧名 S01E03.mkv').write_bytes(b'video')
        app.subscription_btn.invoke()
        with patch('subscription_manager.fetch_episodes', return_value=pages):
            sid = manager.add(pages[1], '剧名', app.out_dir_var.get(), scan_dir=str(local))
            manager.check()
            self.pump(lambda: not manager.busy)
        self.assertEqual(manager.states(sid), {1: 'gap', 2: 'gap', 3: 'owned', 4: 'new', 5: 'new'})
        manager.ignore(sid, [4])
        self.assertEqual(manager.states(sid)[4], 'ignored')
        with patch('download_queue.sniff_page', return_value=('剧名', [{'url': 'https://example.test/test.m3u8'}], [])), \
                patch('download_queue.BrowserPool'):
            self.assertEqual(manager.download(sid, [3, 4, 5]), 1)
            self.pump(self.entered.is_set)
            self.assertEqual(manager.states(sid)[5], 'queued')
            self.release.set()
            self.pump(lambda: manager.states(sid)[5] == 'owned')
        self.assertEqual(manager.history()[sid]['numbers'], [5])
        self.assertEqual(self.errors, [])
        manager.close()

    def test_fragment_setting_is_independent_and_captured_on_enqueue(self):
        app = self.app
        self.assertEqual(app.fragment_var.get(), 4)
        app.fragment_var.set(8)
        app._save_settings()
        app.fragment_var.set(1)
        app._apply_settings()
        self.assertEqual(app.concurrency_var.get(), '2')
        app._add_row(self.item('分片测试', 'https://example.test/video.m3u8'))
        app._on_row_download(0)
        self.pump(self.entered.is_set)
        # 修改界面设置不应影响已入队任务的暂停、恢复和重试。
        app.fragment_var.set(16)
        self.assertEqual(app.download_manager.snapshot()[0]['options']['fragment_concurrency'], 8)

    def test_replace_extraction_rows_while_downloading(self):
        app = self.app
        app._add_row(self.item('第一部', 'https://example.test/one.mp4'))
        app._on_row_download(0)
        self.pump(lambda: self.entered.is_set())
        app._open_download_list()
        self.pump(lambda: '25.0%' in app.download_entry_var.get())
        original_id = app.download_manager.snapshot()[0]['id']
        # 实际提取入口应在下载中保持可用；网络提取边界用确定结果替代。
        def extracted(*args):
            app.q.put(('add_rows', [self.item('第二部', 'https://example.test/two.mp4')]))
            app.q.put(('done', None))
        app.url_text.insert('1.0', 'https://example.test/series')
        with patch.object(app, '_extract_worker', side_effect=extracted):
            app._on_extract()
            self.pump(lambda: not app.busy and len(app.rows) == 1)
        app._on_row_download(0)
        self.assertFalse(app.busy)
        self.assertEqual(str(app.extract_btn['state']), 'normal')
        self.assertTrue(app.download_entry_var.get().startswith('下载列表'))
        self.assertEqual(len(app.download_manager.snapshot()), 2)
        self.assertEqual(app.download_manager.snapshot()[0]['id'], original_id)
        self.release.set()
        self.pump(lambda: all(t['state'] == 'done' for t in app.download_manager.snapshot()))
        self.pump(lambda: len(app.download_tree.get_children()) == 2)
        self.assertEqual(app.rows[0]['title'], '第二部')
        self.assertEqual(self.errors, [])
        # 下载窗口关闭只隐藏窗口，不清空任务，重新打开仍可查看。
        app.download_window.withdraw()
        app._open_download_list()
        self.assertEqual(len(app.download_tree.get_children()), 2)

    def test_close_waits_for_queue_and_destroys_window(self):
        app = self.app
        app._add_row(self.item('关闭时未完成', 'https://example.test/close.mp4'))
        app._on_download()
        self.pump(lambda: self.entered.is_set())
        with patch.object(self.root, 'destroy') as destroy:
            app._on_close()
            self.pump(lambda: destroy.called)
            destroy.assert_called_once()
        self.assertEqual(app.download_manager.snapshot()[0]['state'], 'paused')
        self.assertEqual(self.errors, [])

    def test_restart_restores_paused_without_autostart(self):
        app = self.app
        app._add_row(self.item('未完成', 'https://example.test/one.mp4'))
        app._on_download()
        self.pump(lambda: self.entered.is_set())
        app.download_manager.close()
        from download_queue import DownloadQueue
        restored = DownloadQueue(app.download_manager.path, None, None)
        try:
            self.assertEqual(restored.snapshot()[0]['state'], 'paused')
            self.assertEqual(restored.snapshot()[0]['options']['out_dir'], str(self.directory / 'output'))
            self.assertIsNone(restored._worker)
        finally:
            restored.close()


if __name__ == '__main__':
    unittest.main()
