"""Persistent serial downloads, independent of Tk and extraction cancellation.

on_change(tasks) receives a JSON deep copy on the caller/worker thread. Marshal
it to the UI thread before touching widgets. close() waits for cooperative
cancellation; closed queues reject further mutations. Persistence failures are
raised to callers, or exposed as save_error and logged by the worker.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import uuid

import download_engine
from extractor import item_headers
from site_rules import SiteProfile
from sniffer import BrowserPool, sniff_page
from stream_utils import first_stream_url


def _copy(value):
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def _number(value, default=0):
    try:
        result = float(value)
        return max(0, result) if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


class DownloadQueue:
    # 仅限制单个任务内的分片线程数，队列仍按顺序执行各个视频。
    FRAGMENT_CHOICES = (1, 2, 4, 8, 16)
    DEFAULT_FRAGMENTS = 4

    @classmethod
    def fragment_count(cls, value):
        # 旧队列没有这个字段；也避免损坏的设置导致创建过多线程。
        return value if type(value) is int and value in cls.FRAGMENT_CHOICES else cls.DEFAULT_FRAGMENTS

    def __init__(self, path, profile_lookup, ffmpeg, on_change=None, log=None):
        self.path = Path(path)
        self.profile_lookup = profile_lookup
        self.ffmpeg = os.fspath(ffmpeg) if ffmpeg else None
        self.on_change = on_change
        self.log = log
        self.load_error = None
        self.save_error = None
        self._condition = threading.Condition(threading.RLock())
        self._tasks = []
        self._worker = None
        self._active = None
        self._interrupt = None
        self._closed = False
        self._load()

    def _load(self):
        try:
            with self.path.open(encoding='utf-8') as handle:
                data = json.load(handle)
            tasks = data.get('tasks') if isinstance(data, dict) else data
            if not isinstance(tasks, list):
                raise ValueError('tasks 必须是列表')
            seen = set()
            restored = []
            for task in tasks:
                required = {'id', 'title', 'url', 'referer', 'is_m3u8', 'is_episode',
                            'options', 'state', 'progress', 'speed', 'downloaded_bytes',
                            'total_bytes', 'error', 'output'}
                if not isinstance(task, dict) or not required.issubset(task) or not task.get('url'):
                    raise ValueError('无效任务')
                for field in ('id', 'title', 'url'):
                    if not isinstance(task[field], str):
                        raise ValueError(f'{field} 必须为字符串')
                for field in ('referer', 'error', 'output'):
                    if task[field] is not None and not isinstance(task[field], str):
                        raise ValueError(f'{field} 必须为字符串或 null')
                for field in ('is_m3u8', 'is_episode'):
                    if not isinstance(task[field], bool):
                        raise ValueError(f'{field} 必须为布尔值')
                def validate_number(field, value, nullable=False, maximum=None):
                    if nullable and value is None:
                        return
                    if (isinstance(value, bool) or not isinstance(value, (int, float))
                            or not math.isfinite(value) or value < 0
                            or (maximum is not None and value > maximum)):
                        raise ValueError(f'{field} 必须为有效非负数值')
                validate_number('progress', task['progress'], nullable=True, maximum=100)
                validate_number('speed', task['speed'])
                validate_number('downloaded_bytes', task['downloaded_bytes'])
                validate_number('total_bytes', task['total_bytes'], nullable=True)
                options = task['options']
                if not isinstance(options, dict):
                    raise ValueError('options 必须为对象')
                if not isinstance(options.get('out_dir'), str):
                    raise ValueError('out_dir 必须为字符串')
                for field in ('want_audio', 'skip_exist'):
                    if not isinstance(options.get(field), bool):
                        raise ValueError(f'{field} 必须为布尔值')
                validate_number('duration', options.get('duration'), nullable=True)
                task = _copy(task)
                uuid.UUID(task['id'])
                if task['id'] in seen:
                    raise ValueError('重复任务 id')
                seen.add(task['id'])
                if task.get('state') not in {'waiting', 'running', 'paused', 'done', 'failed'}:
                    raise ValueError('无效任务状态')
                task['options'] = self._options(task['options'])
                if task['state'] in {'waiting', 'running', 'paused'}:
                    task['state'] = 'paused'
                task['speed'] = 0
                restored.append(task)
            self._tasks = restored
        except FileNotFoundError:
            pass
        except Exception as error:
            # Never replace the damaged file with an empty queue, even on close.
            self.load_error = f'加载队列失败，原文件已保留 ({self.path}): {error}'
            self._log(self.load_error)

    @staticmethod
    def _options(options):
        return dict(out_dir=os.path.abspath(os.fspath(options.get('out_dir') or '.')),
                    want_audio=bool(options.get('want_audio', False)),
                    duration=options.get('duration'),
                    fragment_concurrency=DownloadQueue.fragment_count(options.get('fragment_concurrency')),
                    skip_exist=bool(options.get('skip_exist', True)))

    def _log(self, message):
        if self.log:
            try:
                self.log(str(message) + ('\n' if not str(message).endswith('\n') else ''))
            except Exception:
                pass  # A consumer callback must not strand the worker.

    def _notify(self):
        if self.on_change:
            try:
                self.on_change(self.snapshot())
            except Exception as error:
                self._log(f'队列回调失败: {error}')

    def _save_locked(self):
        temporary = None
        try:
            if self.load_error:
                raise RuntimeError(self.load_error)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                             dir=self.path.parent,
                                             prefix=self.path.name + '.', suffix='.tmp',
                                             delete=False) as handle:
                temporary = handle.name
                json.dump({'version': 1, 'tasks': self._tasks}, handle,
                          ensure_ascii=False, indent=2, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            self.save_error = None
        except Exception as error:
            self.save_error = f'保存队列失败 ({self.path}): {error}'
            self._log(self.save_error)
            raise
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)  # Only our own temporary file.

    def _ensure_open(self):
        if self._closed:
            raise RuntimeError('下载队列已关闭')
        if self.load_error:
            raise RuntimeError(self.load_error)

    def snapshot(self):
        with self._condition:
            return _copy(self._tasks)

    @staticmethod
    def _key(task):
        options = task['options']
        # Extracted episodes use referer as their original episode page.
        source = task['url'] if task.get('is_episode') else (task.get('referer') or task['url'])
        duration = options.get('duration') if options['want_audio'] else None
        duration = float(duration) if duration is not None else None
        return (source, os.path.normcase(options['out_dir']), options['want_audio'], duration)

    def add(self, items, options):
        options = _copy(self._options(options))
        with self._condition:
            self._ensure_open()
            # 只有在追剧详情中显式补下丢失文件时才允许绕过完成记录；
            # 等待、暂停、失败等任务仍由原下载列表管理，避免重复入队。
            keys = {self._key(task) for task in self._tasks}
            active = {self._key(task) for task in self._tasks if task['state'] != 'done'}
            added = 0
            for item in items:
                if not item.get('url'):
                    continue
                task = dict(id=str(uuid.uuid4()), title=str(item.get('title') or '视频'),
                            url=str(item['url']), referer=item.get('referer'),
                            is_m3u8=bool(item.get('is_m3u8')),
                            is_episode=bool(item.get('is_episode')), options=_copy(options),
                            state='waiting', progress=None, speed=0,
                            downloaded_bytes=0, total_bytes=None, error=None, output=None)
                key = self._key(task)
                if key not in keys or (item.get('replace_missing') and key not in active):
                    self._tasks.append(task)
                    keys.add(key)
                    active.add(key)
                    added += 1
            self._save_locked()
            self._start_locked()
        self._notify()
        return added

    def _start_locked(self):
        if self._worker is None:
            self._worker = threading.Thread(target=self._run, name='download-queue', daemon=True)
            self._worker.start()
        self._condition.notify_all()

    def start(self):
        with self._condition:
            self._ensure_open()
            for task in self._tasks:
                if task['state'] in {'paused', 'failed'}:
                    task.update(state='waiting', error=None)
            self._save_locked()
            self._start_locked()
        self._notify()

    @staticmethod
    def _ids(task_ids):
        return {task_ids} if isinstance(task_ids, str) else set(task_ids) if task_ids is not None else None

    def pause(self, task_ids=None):
        ids = self._ids(task_ids)
        with self._condition:
            self._ensure_open()
            for task in self._tasks:
                if (ids is None or task['id'] in ids) and task['state'] in {'waiting', 'running'}:
                    task.update(state='paused', speed=0)
                    if task['id'] == self._active:
                        self._interrupt = 'pause'
            self._save_locked()
        self._notify()

    def resume(self, task_ids=None):
        ids = self._ids(task_ids)
        with self._condition:
            self._ensure_open()
            for task in self._tasks:
                if (ids is None or task['id'] in ids) and task['state'] in {'paused', 'failed'}:
                    task.update(state='waiting', error=None)
            self._save_locked()
            self._start_locked()
        self._notify()

    def remove(self, task_ids):
        ids = self._ids(task_ids) or set()
        with self._condition:
            self._ensure_open()
            if self._active in ids:
                self._interrupt = 'cancel'
            self._tasks = [task for task in self._tasks if task['id'] not in ids]
            self._save_locked()
            self._condition.notify_all()
        self._notify()

    def clear_completed(self):
        with self._condition:
            self._ensure_open()
            self._tasks = [task for task in self._tasks if task['state'] != 'done']
            self._save_locked()
        self._notify()

    def close(self):
        with self._condition:
            self._closed = True
            self._interrupt = 'cancel'
            for task in self._tasks:
                if task['state'] != 'done':
                    task.update(state='paused', speed=0)
            self._condition.notify_all()
            worker = self._worker
        if worker and worker is not threading.current_thread():
            worker.join()
        with self._condition:
            if not self.load_error:
                self._save_locked()
        self._notify()

    def _cancelled(self):
        with self._condition:
            return self._closed or self._interrupt == 'cancel'

    def _paused(self):
        with self._condition:
            return self._interrupt == 'pause'

    def _check(self):
        if self._cancelled():
            raise download_engine.DownloadCancelled()
        if self._paused():
            raise download_engine.DownloadPaused()

    def _run(self):
        pool = None
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: self._closed or any(
                        t['state'] == 'waiting' for t in self._tasks))
                    if self._closed:
                        return
                    task = next(t for t in self._tasks if t['state'] == 'waiting')
                    self._active, self._interrupt = task['id'], None
                    task.update(state='running', error=None, speed=0)
                self._notify()
                try:
                    def resolve(page):
                        nonlocal pool
                        self._check()
                        if pool is None:
                            pool = BrowserPool(log_fn=self._log)
                        profile = self.profile_lookup(page) if self.profile_lookup else SiteProfile.generic()
                        _, streams, _ = sniff_page(page, pool, profile, collect_episodes=False,
                                                   should_cancel=lambda: self._cancelled() or self._paused(),
                                                   log=self._log)
                        self._check()
                        url = first_stream_url(streams)
                        if not url:
                            raise RuntimeError('嗅探视频源失败')
                        return url

                    self._download(task, resolve)
                    self._check()
                    state, error = 'done', None
                except (download_engine.DownloadCancelled, download_engine.DownloadPaused):
                    state, error = 'paused', None
                except Exception as exc:
                    state, error = 'failed', str(exc)
                    self._log(f'下载失败 {task["title"]}: {exc}')
                with self._condition:
                    if task in self._tasks:
                        if self._closed or task['state'] == 'paused':
                            state = 'paused'
                        elif self._interrupt == 'pause' and task['state'] == 'waiting':
                            state = 'waiting'  # resume raced with cooperative pause.
                        task.update(state=state, error=error, speed=0)
                        if state == 'done':
                            task['progress'] = 100.0
                    self._active, self._interrupt = None, None
                    try:
                        self._save_locked()
                    except Exception:
                        # Stop scheduling until a public operation explicitly retries.
                        for pending in self._tasks:
                            if pending['state'] == 'waiting':
                                pending['state'] = 'paused'
                self._notify()
        finally:
            if pool is not None:
                pool.close()  # Playwright objects never cross thread boundaries.

    def _download(self, task, resolve):
        self._check()
        options = task['options']
        directory = Path(options['out_dir'])
        directory.mkdir(parents=True, exist_ok=True)
        title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', task['title']).strip(' .')[:80] or '视频'
        stem = directory / (title + '-' + task['id'])
        audio = options['want_audio']
        if audio and not self.ffmpeg:
            raise RuntimeError('音频提取需要 ffmpeg')
        expected = str(stem) + ('.mp3' if audio else '.mp4')
        headers = item_headers(task)
        if not task.get('referer') and ('bilibili' in task['url'] or 'b23.tv' in task['url']):
            headers['Referer'] = 'https://www.bilibili.com/'
        settings = dict(outtmpl=str(stem).replace('%', '%%') + '.%(ext)s',
                        format='bv*+ba/b', merge_output_format='mp4', noplaylist=True,
                        retries=5, fragment_retries=5, continuedl=True,
                        concurrent_fragment_downloads=options['fragment_concurrency'],
                        overwrites=(not options['skip_exist'] and Path(expected).is_file()),
                        nopart=False, http_headers=headers,
                        keepvideo=True)
        if self.ffmpeg:
            settings['ffmpeg_location'] = self.ffmpeg
        if audio:
            settings['postprocessors'] = [dict(key='FFmpegExtractAudio', preferredcodec='mp3', preferredquality='192')]
            duration = options.get('duration')
            if duration is not None and float(duration) > 0:
                settings['postprocessor_args'] = {'ExtractAudio+ffmpeg_o': ['-t', str(duration)]}
        outputs = []

        def postprocess(status):
            self._check()
            info = status.get('info_dict') or {}
            if info.get('filepath'):
                outputs.append(info['filepath'])

        settings['postprocessor_hooks'] = [postprocess]

        def progress(status):
            self._check()
            with self._condition:
                if task not in self._tasks:
                    return
                downloaded = _number(status.get('downloaded_bytes'), task['downloaded_bytes'])
                total = _number(status.get('total_bytes') or status.get('total_bytes_estimate'), None)
                task.update(downloaded_bytes=downloaded, total_bytes=total,
                            speed=_number(status.get('speed')),
                            progress=min(100.0, downloaded * 100.0 / total) if total else None)
                if status.get('filename'):
                    outputs.append(status['filename'])
            self._notify()

        if options['skip_exist'] and Path(expected).is_file():
            with self._condition:
                task['output'] = expected
            return
        page = task['url'] if task['is_episode'] else task.get('referer')
        url = resolve(page) if task['is_episode'] else task['url']
        if task['is_episode']:
            settings['http_headers'] = item_headers({'referer': page})
        try:
            download_engine.download_video(url, settings, self._cancelled, self._paused, progress, self._log)
        except (download_engine.DownloadPaused, download_engine.DownloadCancelled):
            raise
        except Exception:
            self._check()
            if not page:
                raise
            url = resolve(page)
            download_engine.download_video(url, settings, self._cancelled, self._paused, progress, self._log)
        self._check()
        # Never scan or delete unrelated user files. Prefer final postprocessor path.
        output = expected
        if not audio and not Path(expected).is_file():
            for candidate in reversed(outputs):
                if Path(candidate).is_file() and not str(candidate).endswith(('.part', '.ytdl')):
                    output = str(candidate)
                    break
        elif not Path(expected).is_file():
            raise RuntimeError('音频提取未生成 MP3 文件')
        if not Path(output).is_file():
            raise RuntimeError('下载未生成输出文件')
        with self._condition:
            task['output'] = output
