"""追剧窗口：只在 Tk 主线程展示管理器快照，不直接访问网络或遍历目录。"""
from gettext import gettext as _
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from urllib.parse import urlsplit


class SubscriptionWindow:
    """窗口关闭时隐藏；下载、检查和清单持久化均由外部管理器负责。"""

    def __init__(self, app, manager):
        self.app = app
        self.manager = manager
        self.win = None
        self.current = None
        self.prefs = {}

    def show(self):
        if self.win is None or not self.win.winfo_exists():
            self._build()
        self.win.deiconify()
        self.win.lift()
        self.refresh()

    def _bar(self, parent, actions=()):
        bar = ttk.Frame(parent)
        bar.pack(fill='x', padx=8, pady=4)
        for label, command in actions:
            ttk.Button(bar, text=label, command=command).pack(side='left', padx=2)
        return bar

    def _table(self, parent, headings, mode='extended'):
        # 横向滚动保留长文件名和完整错误原因；表格内容只通过稳定的行 ID 关联。
        frame = ttk.Frame(parent)
        frame.pack(fill='both', expand=True, padx=10, pady=4)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        tree = ttk.Treeview(frame, show='headings', selectmode=mode, height=6,
                            columns=[f'c{i}' for i in range(len(headings))])
        for i, (label, width) in enumerate(headings):
            tree.heading(f'c{i}', text=label)
            tree.column(f'c{i}', width=width, minwidth=width, stretch=width >= 150)
        vertical = ttk.Scrollbar(frame, command=tree.yview)
        horizontal = ttk.Scrollbar(frame, orient='horizontal', command=tree.xview)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        tree.grid(row=0, column=0, sticky='nsew')
        vertical.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        return tree

    def _build(self):
        win = self.win = tk.Toplevel(self.app.root)
        win.title(_('追剧列表'))
        win.geometry('1020x670')
        win.minsize(800, 550)
        win.protocol('WM_DELETE_WINDOW', win.withdraw)
        self._bar(win, [(_('检查全部更新'), lambda: self._run(self.manager.check)),
                        (_('下载全部新集'), self._all_new), (_('添加订阅'), self._edit),
                        (_('导入下载记录'), self._history)])
        bar = self._bar(win)
        for key, label in [('auto_join', _('下载成功后自动追剧')), ('check_startup', _('启动时检查更新')),
                           ('check_gaps', _('检查历史缺集'))]:
            var = self.prefs[key] = tk.BooleanVar(win)
            ttk.Checkbutton(bar, text=label, variable=var, command=lambda k=key:
                            self._run(self.manager.configure, **{k: self.prefs[k].get()})).pack(side='left', padx=6)
        self.summary = tk.StringVar(win)
        ttk.Label(win, textvariable=self.summary).pack(anchor='w', padx=12)
        self.series = self._table(win, [(_('剧名'), 180), (_('来源'), 120), (_('已有'), 55), (_('最新集'), 65),
                                       (_('新集'), 55), (_('缺集'), 55), (_('状态'), 170), (_('上次检查'), 165)], 'browse')
        self.series.bind('<<TreeviewSelect>>', self._details)
        self.series.bind('<Double-1>', lambda e: self._selected(self._edit) if self.series.identify_row(e.y) else None)
        self._bar(win, [(_('检查所选'), lambda: self._selected(lambda sid: self._run(self.manager.check, [sid]))),
                        (_('下载新集'), lambda: self._download('new')), (_('补全缺集'), lambda: self._download('gap')),
                        (_('扫描目录'), lambda: self._selected(self._scan)),
                        (_('订阅设置'), lambda: self._selected(self._edit)),
                        (_('取消订阅'), lambda: self._selected(self._remove))])
        self.tabs = ttk.Notebook(win)
        self.tabs.pack(fill='both', expand=True, padx=10, pady=6)
        episodes, pending = ttk.Frame(self.tabs), ttk.Frame(self.tabs)
        self.tabs.add(episodes, text=_('集数详情'))
        self.tabs.add(pending, text=_('待确认文件'))
        self._bar(episodes, [(_('下载选中集'), self._download), (_('忽略选中'), lambda: self._ignore(True)),
                             (_('恢复提醒'), lambda: self._ignore(False))])
        self.episodes = self._table(episodes, [(_('集数'), 95), (_('状态'), 300)])
        self._bar(pending, [(_('指定集数'), self._confirm)])
        self.pending = self._table(pending, [(_('未识别的本地文件（仅建立关联，不移动或重命名）'), 550)], 'browse')
        self.pending.bind('<Double-1>', lambda e: self._confirm() if self.pending.identify_row(e.y) else None)

    def _run(self, action, *args, **kwargs):
        try:
            return action(*args, **kwargs)
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            messagebox.showerror(_('追剧操作失败'), str(error), parent=self.win)
            self.refresh()

    def _selected(self, action):
        ids = self.series.selection()
        if ids and ids[0] in self.manager.items:
            return action(ids[0])
        messagebox.showinfo(_('追剧列表'), _('请先选择一部剧。'), parent=self.win)

    def _sync(self, tree, rows):
        # 更新已有节点而不是清空重建，避免后台进度刷新反复打断多选。
        for key in tree.get_children():
            if key not in rows:
                tree.delete(key)
        for pos, (key, values) in enumerate(rows.items()):
            if tree.exists(key):
                tree.item(key, values=values)
                if tree.index(key) != pos:
                    tree.move(key, '', pos)
            else:
                tree.insert('', pos, iid=key, values=values)

    def refresh(self):
        if not self.win or not self.win.winfo_exists() or self.win.state() == 'withdrawn':
            return
        for key, var in self.prefs.items():
            var.set(self.manager.prefs[key])
        rows, total = {}, 0
        for sid, rec in self.manager.items.items():
            states = self.manager.states(sid)
            values = list(states.values())
            count = values.count('new')
            if not rec.get('completed'):
                total += count
            status = _('有更新') if count else (_('已是最新') if rec.get('last_checked') else _('未检查'))
            if rec.get('completed'):
                status = _('已完结')
            if rec.get('error'):
                status = rec['error']
            if sid in self.manager.busy:
                status = _('检查中…')
            # 网站最新集号只能来自上次成功检查的播放页，不能被本地文件或排队中的集号抬高。
            latest = max(map(int, rec.get('pages', {})), default=0)
            rows[sid] = (rec['title'], urlsplit(rec['source_url']).hostname or '—', values.count('owned'),
                         latest or '—', count, values.count('gap'), status, rec.get('last_checked') or '—')
        self._sync(self.series, rows)
        if rows and not self.series.selection():
            self.series.selection_set(next(iter(rows)))
        self.summary.set(_('共 {count} 部订阅，未完结剧集有 {new} 集更新。').format(count=len(rows), new=total)
                         if rows else _('添加播放页地址，或从已完成的下载记录导入剧集。'))
        self._details()

    def _details(self, event=None):
        sid = next(iter(self.series.selection()), None)
        if self.current != sid:
            # 集号在不同剧之间可以重复，切换时不能沿用上一部剧的选中集数。
            for table in (self.episodes, self.pending):
                table.delete(*table.get_children())
            self.tabs.select(0)
            self.current = sid
        rec = self.manager.items.get(sid, {})
        labels = {'new': _('新集'), 'gap': _('历史缺集'), 'owned': _('已有资源'), 'missing': _('已下载文件缺失'),
                  'old': _('旧集（不在追踪范围）'), 'unavailable': _('站点暂无此集'),
                  'ignored': _('已忽略'), 'queued': _('已在下载列表'), 'failed': _('下载失败，请在下载列表中重试')}
        states = self.manager.states(sid) if rec else {}
        self._sync(self.episodes, {str(n): (n, labels.get(state, _('未知状态'))) for n, state in sorted(states.items())})
        pending = rec.get('pending', [])
        self._sync(self.pending, {path: (path,) for path in pending})
        self.tabs.tab(1, text=_('待确认文件 ({count})').format(count=len(pending)))

    def _all_new(self):
        self._enqueue({sid: [n for n, state in self.manager.states(sid).items() if state == 'new']
                       for sid, rec in self.manager.items.items()
                       if not rec.get('completed') and not rec.get('error') and sid not in self.manager.busy})

    def _download(self, kind=None):
        def selected(sid):
            states = self.manager.states(sid)
            numbers = ([n for n, state in states.items() if state == kind] if kind else
                       [int(n) for n in self.episodes.selection() if states.get(int(n)) in ('new', 'gap', 'missing')])
            self._enqueue({sid: numbers})
        self._selected(selected)

    def _enqueue(self, batches):
        # 先展示实际将入队的集数，避免将一次全选误操作变成整季下载。
        count = sum(map(len, batches.values()))
        if not count:
            messagebox.showinfo(_('追剧列表'), _('没有可下载的集数。失败任务请在下载列表中重试。'), parent=self.win)
            return
        if not messagebox.askyesno(_('确认下载'), _('将 {count} 集加入下载队列？').format(count=count), parent=self.win):
            return
        added = sum(self._run(self.manager.download, sid, numbers) or 0 for sid, numbers in batches.items() if numbers)
        messagebox.showinfo(_('追剧列表'), _('已加入下载队列 {count} 集。').format(count=added), parent=self.win)

    def _ignore(self, ignored):
        def selected(sid):
            states = self.manager.states(sid)
            allowed = ('new', 'gap', 'missing') if ignored else ('ignored',)
            numbers = [int(n) for n in self.episodes.selection() if states.get(int(n)) in allowed]
            if numbers:
                self._run(self.manager.ignore, sid, numbers, ignored=ignored)
        self._selected(selected)

    def _scan(self, sid):
        if not self.manager.items[sid].get('scan_dir'):
            messagebox.showinfo(_('扫描目录'), _('请先在订阅设置中选择本地扫描目录。'), parent=self.win)
            self._edit(sid)
            return
        self._run(self.manager.check, [sid], scan_only=True)
        self.tabs.select(1)

    def _confirm(self):
        paths = self.pending.selection()
        sid = self.current
        if not paths or not sid:
            return
        number = simpledialog.askinteger(_('指定集数'), _('请输入文件对应的集数：\n{path}').format(path=paths[0]),
                                         minvalue=1, parent=self.win)
        if number is not None:
            self._run(self.manager.confirm, sid, paths[0], number)

    def _remove(self, sid):
        if messagebox.askyesno(_('取消订阅'), _('取消订阅「{title}」？本地文件不会被删除。').format(
                title=self.manager.items[sid]['title']), parent=self.win):
            self._run(self.manager.remove, sid)

    def _history(self):
        records = self._run(self.manager.history)
        if records is None:
            return
        if not records:
            messagebox.showinfo(_('导入下载记录'), _('暂无可识别的已完成剧集记录。'), parent=self.win)
            return
        dialog = tk.Toplevel(self.win)
        dialog.title(_('导入下载记录'))
        dialog.transient(self.win)
        tree = self._table(dialog, [(_('剧名'), 220), (_('已下载集数'), 350)])
        self._sync(tree, {sid: (row['title'], ', '.join(map(str, row['numbers']))) for sid, row in records.items()})

        def apply():
            ids = list(tree.selection())
            if not ids:
                messagebox.showinfo(_('导入下载记录'), _('请选择要导入的剧集。'), parent=dialog)
                return
            try:
                self.manager.import_history(ids)
            except (ValueError, OSError, RuntimeError) as error:
                messagebox.showerror(_('导入失败'), str(error), parent=dialog)
                return
            dialog.destroy()
            self.refresh()

        self._bar(dialog, [(_('全选'), lambda: tree.selection_set(tree.get_children())),
                           (_('导入所选'), apply), (_('取消'), dialog.destroy)])
        dialog.grab_set()

    def _edit(self, sid=None):
        rec = self.manager.items.get(sid, {})
        dialog = tk.Toplevel(self.win)
        dialog.title(_('订阅设置') if sid else _('添加订阅'))
        dialog.transient(self.win)
        form = ttk.Frame(dialog, padding=12)
        form.pack(fill='both', expand=True)
        form.columnconfigure(1, weight=1)
        fields = {}

        def browse(var):
            path = filedialog.askdirectory(parent=dialog, title=_('选择目录'))
            if path:
                var.set(path)

        # 播放页决定订阅唯一标识，不允许在编辑时直接改为另一部剧。
        for row, (key, label, default) in enumerate([
                ('source_url', _('播放页地址'), ''), ('title', _('剧名'), ''),
                ('download_dir', _('下载目录'), self.app.out_dir_var.get()), ('scan_dir', _('本地扫描目录（可选）'), ''),
                ('season', _('季号'), 1), ('start', _('起始集数'), 1)]):
            var = fields[key] = tk.StringVar(dialog, value=rec.get(key) or default)
            ttk.Label(form, text=label).grid(row=row, column=0, sticky='w', padx=4, pady=5)
            entry = ttk.Entry(form, textvariable=var, width=48)
            entry.grid(row=row, column=1, sticky='ew', padx=4)
            if key == 'source_url' and sid:
                entry.configure(state='readonly')
            if key.endswith('_dir'):
                ttk.Button(form, text=_('浏览…'), command=lambda v=var: browse(v)).grid(row=row, column=2)
        for row, (key, label) in enumerate([('recursive', _('扫描子目录')), ('auto_download', _('自动下载新集')),
                                            ('completed', _('已完结，不参与全部检查和批量下载'))], 6):
            fields[key] = tk.BooleanVar(dialog, value=rec.get(key, False))
            ttk.Checkbutton(form, text=label, variable=fields[key]).grid(row=row, column=1, sticky='w', pady=3)

        def save():
            data = {k: v.get().strip() if isinstance(v, tk.StringVar) else v.get() for k, v in fields.items()}
            source = data.pop('source_url')
            try:
                if not source or not data['download_dir']:
                    raise ValueError(_('请填写播放页地址和下载目录。'))
                for key in ('season', 'start'):
                    if not data[key].isdecimal() or int(data[key]) < 1:
                        raise ValueError(_('季号和起始集数应为正整数。'))
                    data[key] = int(data[key])
                if sid:
                    self.manager.edit(sid, **data)
                    target = sid
                else:
                    target = self.manager.add(source, data.pop('title'), data.pop('download_dir'), **data)
            except (ValueError, OSError, RuntimeError, KeyError) as error:
                messagebox.showerror(_('无法保存订阅'), str(error), parent=dialog)
                return
            dialog.destroy()
            self.refresh()
            self.series.selection_set(target)
            self.series.see(target)
            if not sid:
                self._run(self.manager.check, [target])
            elif data['scan_dir'] and any(data[k] != rec.get(k) for k in ('scan_dir', 'recursive', 'season')):
                # 变更绑定后立即生成新快照，避免旧目录的文件仍被计入本地资源。
                self._run(self.manager.check, [target], scan_only=True)

        self._bar(dialog, [(_('保存'), save), (_('取消'), dialog.destroy)])
        dialog.grab_set()
