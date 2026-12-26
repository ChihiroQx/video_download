"""订阅账本由主线程独占；工作线程只处理目录和剧集页的快照。"""
from copy import deepcopy
from datetime import datetime
from gettext import gettext as _
import json
import os
from pathlib import Path
import queue
import tempfile
import threading
from urllib.parse import urlsplit

from subscription_scan import scan_directory
from subscription_source import fetch_episodes, identify, task_source


class SubscriptionManager:
    def __init__(self, path, downloads, lookup, fragments, events, refresh):
        self.path = Path(path)
        self.downloads = downloads
        self.lookup = lookup
        self.fragments = fragments
        self.events = events
        self.refresh = refresh
        self.items = {}
        self.prefs = dict(auto_join=True, check_startup=True, check_gaps=True)
        self.busy = set()
        self.jobs = queue.Queue()
        self.stop = threading.Event()
        self.workers = []
        self.running = {}
        self.blocked = set()
        self.queue_states = {}
        self.observed = {}
        if self.path.exists():
            # 损坏或来自新版本的账本不能当成空白数据覆盖。
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(data, dict) or data.get('version') != 1:
                raise ValueError(_('无法识别追剧数据版本'))
            self.items = data['items']
            self.blocked = set(data.get('blocked', []))
            for key in self.prefs:
                self.prefs[key] = data['prefs'].get(key, self.prefs[key]) is True
            for sid, row in self.items.items():
                self._validate(row)
                self.states(sid)
        # 历史记录需要用户主动选择导入，不能每次打开都复活已取消的订阅。
        self.sync(downloads.snapshot(), initial=True)

    def _save(self):
        payload = dict(version=1, items=self.items, prefs=self.prefs, blocked=sorted(self.blocked))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile('w', dir=self.path.parent, encoding='utf-8', delete=False) as f:
            tmp = Path(f.name)
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)
        self.refresh()

    def configure(self, **prefs):
        self.prefs.update({k: bool(v) for k, v in prefs.items() if k in self.prefs})
        self._save()

    @staticmethod
    def _record(url, title, directory):
        # 所有按集号索引的映射使用字符串键，确保保存后重载的行为一致。
        return dict(source_url=url, title=title, download_dir=directory, scan_dir='',
                    start=1, season=1, recursive=False, completed=False, auto_download=False,
                    last_checked='', error='', pending=[], ignored=[], pages={}, files={},
                    scanned={}, confirmed={}, missing=[], previous=[], baseline=None)

    @staticmethod
    def _validate(row):
        if not row['title'].strip() or not os.path.isabs(row['download_dir']):
            raise ValueError(_('请填写剧名并选择下载目录'))
        if row['scan_dir'] and not os.path.isabs(row['scan_dir']):
            raise ValueError(_('请指定完整的扫描目录路径'))
        if any(type(row[k]) is not int or row[k] < 1 for k in ('season', 'start')):
            raise ValueError(_('季数和起始集必须是正整数'))
        if any(type(row[k]) is not bool for k in ('recursive', 'auto_download', 'completed')):
            raise ValueError(_('订阅选项无效'))

    def add(self, source_url, title, download_dir, **kw):
        identity = identify(source_url, self.lookup(source_url))
        if not identity:
            raise ValueError(_('请使用支持剧集规则的播放页地址'))
        sid, _episode = identity
        if sid in self.items:
            raise ValueError(_('这部剧已订阅'))
        row = self._record(source_url, title.strip() or sid, download_dir)
        row.update(kw)
        self._validate(row)
        self.items[sid] = row
        self.blocked.discard(sid)
        self._merge_history({sid})
        self._save()
        return sid

    def edit(self, sid, **kw):
        row = self.items[sid]
        new = {**row, **kw}
        self._validate(new)
        if new['source_url'] != row['source_url']:
            ident = identify(new['source_url'], self.lookup(new['source_url']))
            if not ident or ident[0] != sid:
                raise ValueError(_('不同剧集请添加为新订阅'))
        if any(row[k] != new[k] for k in ('scan_dir', 'recursive', 'season')):
            new.update(scanned={}, confirmed={}, pending=[], previous=[])
        self.items[sid] = new
        self._save()

    def remove(self, sid):
        del self.items[sid]
        self.blocked.add(sid)
        self.running.pop(sid, None)
        self.busy.discard(sid)
        self._save()

    def ignore(self, sid, numbers, ignored=True):
        row = self.items[sid]
        old, selected = set(row['ignored']), set(numbers)
        row['ignored'] = sorted(old | selected if ignored else old - selected)
        self._save()

    def confirm(self, sid, path, number):
        row = self.items[sid]
        if path not in row['pending'] or number < 1:
            raise ValueError(_('请确认待识别文件和集号'))
        row['pending'].remove(path)
        row['confirmed'][str(number)] = path
        self._save()

    def _history_rows(self, include=()):
        for task in self.downloads.snapshot():
            if task['state'] == 'done' and task.get('output'):
                source = task_source(task, self.lookup)
                if not source:
                    # 无编号的第一集和电影可能使用相同地址格式，只有已确认剧集才接纳。
                    candidate = task_source(task, self.lookup, allow_single=True)
                    if candidate and (candidate[0] in self.items or candidate[0] in include):
                        source = candidate
                if source:
                    yield task, source

    def history(self):
        groups = {}
        for task, (sid, num, url, title) in self._history_rows():
            groups.setdefault(sid, dict(title=title, numbers=set()))['numbers'].add(num)
        for group in groups.values():
            group['numbers'] = sorted(group['numbers'])
        return groups

    def _merge_history(self, ids):
        for task, (sid, num, url, title) in self._history_rows(ids):
            if sid in ids:
                self.blocked.discard(sid)
                row = self.items.setdefault(sid, self._record(url, title, task['options']['out_dir']))
                row['files'][str(num)] = task['output']

    def import_history(self, ids):
        ids = set(ids)
        self._merge_history(ids)
        self._save()
        self.check(ids)

    def sync(self, tasks, initial=False):
        # 进度回调频繁；只有任务集合或状态改变才重新解析剧集，不在此处访问磁盘目录。
        current = {t['id']: t['state'] for t in tasks}
        if current == self.observed:
            return
        changed = False
        self.queue_states = {}
        for task in tasks:
            info = task_source(task, self.lookup)
            if not info and self.items:
                candidate = task_source(task, self.lookup, allow_single=True)
                if candidate and candidate[0] in self.items:
                    info = candidate
            if not info:
                continue
            sid, num, url, title = info
            if task['state'] != 'done':
                state = 'failed' if task['state'] == 'failed' else 'queued'
                self.queue_states.setdefault(sid, {})[num] = state
                continue
            if (initial and sid not in self.items) or self.observed.get(task['id']) == 'done' or not task.get('output'):
                continue
            if sid not in self.items:
                if sid in self.blocked or not self.prefs['auto_join']:
                    continue
                self.items[sid] = self._record(url, title, task['options']['out_dir'])
                self._merge_history({sid})
            row = self.items[sid]
            if initial and row['files'].get(str(num)) == task['output']:
                continue
            row['files'][str(num)] = task['output']
            row['missing'] = [n for n in row['missing'] if n != num]
            changed = True
        self.observed = current
        if changed:
            self._save()
        elif not initial and self.items:
            self.refresh()

    def states(self, sid):
        row = self.items[sid]
        pages = set(map(int, row['pages']))
        recorded = set(map(int, row['files'])) | set(row['previous'])
        local = set(map(int, row['scanned'])) | set(map(int, row['confirmed']))
        owned = (set(map(int, row['files'])) - set(row['missing'])) | local
        cutoff = max(recorded | local, default=0)
        ignored = set(row['ignored'])
        queued = self.queue_states.get(sid, {})
        result = {}
        for n in sorted(pages | recorded | local | set(queued)):
            if n in owned:
                state = 'owned'
            elif n in queued:
                state = queued[n]
            elif n in ignored:
                state = 'ignored'
            elif n not in pages:
                state = 'unavailable'
            elif n in recorded:
                state = 'missing'
            elif n < row['start']:
                state = 'old'
            elif n < cutoff:
                state = 'gap' if self.prefs['check_gaps'] else 'old'
            else:
                state = 'new'
            result[n] = state
        return result

    def download(self, sid, numbers):
        row = self.items[sid]
        if sid in self.busy or row['error']:
            raise ValueError(_('请等待检查成功后再下载'))
        self.sync(self.downloads.snapshot())
        states = self.states(sid)
        batch = []
        for n in sorted(set(numbers)):
            if states.get(n) not in ('new', 'gap', 'missing'):
                continue
            url = row['pages'][str(n)]
            if identify(url, self.lookup(url)) != (sid, n):
                raise ValueError(_('剧集地址与订阅不匹配，请重新检查'))
            batch.append(dict(title=_('{title} 第{number}集').format(title=row['title'], number=n),
                              url=url, is_episode=True, replace_missing=states[n] == 'missing'))
        if not batch:
            return 0
        count = self.downloads.add(batch, dict(out_dir=row['download_dir'], skip_exist=True,
                                               fragment_concurrency=self.fragments()))
        self.sync(self.downloads.snapshot())
        return count

    def check(self, ids=None, scan_only=False):
        if self.stop.is_set():
            return
        # 按域名分组，同站点顺序请求；常驻工作线程上限为 3，不阻塞 Tk。
        groups = {}
        for sid in list(self.items if ids is None else ids):
            row = self.items.get(sid)
            if not row or sid in self.busy or (row['completed'] and ids is None):
                continue
            token = object()
            self.running[sid] = token
            self.busy.add(sid)
            url = row['source_url']
            groups.setdefault(urlsplit(url).hostname, []).append(
                (sid, token, deepcopy(row), self.lookup(url), scan_only))
        for group in groups.values():
            self.jobs.put(group)
        while len(self.workers) < min(3, len(self.busy)):
            worker = threading.Thread(target=self._worker, args=(self.jobs, self.events, self.stop), daemon=True)
            worker.start()
            self.workers.append(worker)
        self.refresh()

    @staticmethod
    def _worker(jobs, events, stop):
        while not stop.is_set():
            group = jobs.get()
            if group is None:
                return
            for sid, token, row, profile, scan_only in group:
                if stop.is_set():
                    return
                result = {}
                try:
                    # 全部扫描成功后才替换此前的本地快照；离线磁盘不应变成空目录。
                    if row['scan_dir']:
                        files, pending = scan_directory(row['scan_dir'], row['recursive'], row['season'], stop.is_set)
                        result['scan'] = (files, pending)
                    result['missing'] = [int(k) for k, path in row['files'].items() if not Path(path).is_file()]
                    if not scan_only:
                        pages = fetch_episodes(row['source_url'], profile, stop.is_set)
                        if not pages:
                            raise ValueError(_('未找到剧集列表'))
                        result['pages'] = {str(k): v for k, v in pages.items()}
                except Exception as exc:
                    result['error'] = str(exc) or _('检查失败')
                events.put(('subscription_result', (sid, token, row, result)))

    def accept(self, sid, token, snapshot, result):
        # 网络请求期间用户可能已经删除、重建或修改订阅，不能覆盖新设置。
        if self.stop.is_set() or self.running.get(sid) is not token:
            return
        del self.running[sid]
        self.busy.remove(sid)
        row = self.items[sid]
        if any(row[k] != snapshot[k] for k in ('source_url', 'scan_dir', 'recursive', 'season')):
            self.check([sid])
            return
        if 'scan' in result:
            files, pending = result['scan']
            row['previous'] = sorted(set(row['previous']) | set(map(int, row['scanned'])) |
                                     set(map(int, row['confirmed'])))
            row['scanned'] = {str(n): p for n, p in files.items()}
            row['confirmed'] = {k: p for k, p in row['confirmed'].items() if p in pending}
            row['pending'] = sorted(set(pending) - set(row['confirmed'].values()))
        if 'missing' in result:
            row['missing'] = [n for n in result['missing'] if row['files'].get(str(n)) == snapshot['files'][str(n)]]
        # 仅扫描目录不能把上一次站点请求失败误报为检查成功。
        if 'pages' in result or 'error' in result:
            row['error'] = result.get('error', '')
        if 'pages' in result:
            row['pages'] = result['pages']
            row['last_checked'] = datetime.now().strftime('%Y-%m-%d %H:%M')
            # 第一次检查建立更新基线，不因勾选自动下载而把整部旧剧全部加入队列。
            if row['baseline'] is None:
                row['baseline'] = max(map(int, row['pages']))
        self._save()
        if ('pages' in result and row['auto_download'] and not row['completed'] and not row['pending']
                and not row['error'] and not self.downloads.load_error):
            self.download(sid, [n for n, s in self.states(sid).items() if s == 'new' and n > row['baseline']])

    def close(self):
        self.stop.set()
        for worker in self.workers:
            self.jobs.put(None)
