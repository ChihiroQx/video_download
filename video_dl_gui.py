# -*- coding: utf-8 -*-
"""通用视频下载工具(图形界面版)

流程:
    1. 输入链接 -> 点「提取」
    2. 展示视频列表(封面 + 标题 + 时长,可勾选)
    3. 勾选要下载的视频 -> 加入下载队列
    4. 打开独立下载列表查看进度、速度并管理任务

双引擎:
    - 主流站:yt-dlp 直接解析
    - 网页播放器站:Playwright 通用嗅探 + 站点档案(rules.json)

依赖:
    yt-dlp        -> pip install yt-dlp
    ffmpeg        -> pip install imageio-ffmpeg
    pillow        -> pip install pillow
    playwright    -> pip install playwright(用系统 Chrome,无需额外下载浏览器)
"""

import io
import os
import queue
import shutil
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
try:
    from PIL import Image, ImageTk
except ImportError:
    Image = None
    ImageTk = None

from app_runtime import (
    configure_playwright_browsers,
    default_output_dir,
    ensure_user_data_dir,
    is_frozen,
    migrate_legacy_data,
    open_directory,
    seed_user_file,
    user_data_path,
)
from gettext import gettext
from download_queue import DownloadQueue
from subscription_manager import SubscriptionManager
from subscription_gui import SubscriptionWindow
from extractor import enrich_media_sizes, extract_via_ytdlp, sniff_via_playwright
from site_rules import RuleConfig, load_json, save_json
from sniffer import BrowserPool
from stream_utils import (
    DEFAULT_UA as UA,
    fmt_bytes,
    format_item_tag,
    select_preferred_sources,
)

DEFAULT_DIR = str(default_output_dir())
THUMB_SIZE = (240, 240)  # 封面长边上限,等比缩放适配横竖
SETTINGS_PATH = str(user_data_path('settings.json'))
RULES_PATH = str(user_data_path('rules.json'))


def find_ffmpeg():
    try:
        import imageio_ffmpeg
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and os.path.exists(p):
            return p
    except Exception:
        pass
    return shutil.which('ffmpeg')


def check_dependencies():
    missing = []
    if Image is None or ImageTk is None:
        missing.append('Pillow')
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        missing.append('yt-dlp')
    if not find_ffmpeg():
        missing.append('FFmpeg')
    try:
        import playwright  # noqa: F401
    except ImportError:
        missing.append('Playwright')
    if is_frozen() and not configure_playwright_browsers():
        missing.append('内置 Chromium')
    return missing


class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.videos = []
        self.rows = []
        self.thumb_refs = []
        self.extract_cancelled = False
        self.busy = False  # 只表示提取状态
        self.browser_pool = None
        self.download_tasks = []
        self.download_window = None
        self.download_tree = None
        self.download_manager = None
        self.download_path = str(user_data_path('download_queue.json'))
        self._closing = False
        self._download_error = None
        self._generation = 0
        ensure_user_data_dir()
        migrate_legacy_data()
        seed_user_file('rules.json')
        self.config = RuleConfig(RULES_PATH)
        self.settings = load_json(SETTINGS_PATH, {})
        root.title('视频下载工具')
        root.geometry(self.settings.get('geometry', '980x820'))
        root.minsize(780, 620)
        self.download_entry_var = tk.StringVar(value='下载列表 · 0 项')
        self.subscription_var = tk.StringVar(value=gettext('追剧列表'))
        self.subscriptions = self.subscription_window = None
        self._poll_after_id = None
        self._build_ui()
        self._apply_settings()
        self._load_download_tasks()
        self._load_subscriptions()
        root.protocol('WM_DELETE_WINDOW', self._on_close)
        self._poll_after_id = root.after(100, self._poll)

    # ---------- 设置持久化 ----------
    def _apply_settings(self):
        s = self.settings
        if s.get('out_dir'):
            self.out_dir_var.set(s['out_dir'])
        self.audio_var.set(bool(s.get('audio', False)))
        self.check_all_eps_var.set(bool(s.get('check_all_eps', False)))
        self.start_after_current_var.set(bool(s.get('start_after_current', False)))
        if s.get('duration') is not None:
            self.duration_var.set(str(s.get('duration') or ''))
        self.skip_exist_var.set(bool(s.get('skip_exist', True)))
        self.concurrency_var.set(str(s.get('sniff_concurrency', 2)))
        self.fragment_var.set(DownloadQueue.fragment_count(s.get('fragment_concurrency')))

    def _save_settings(self):
        try:
            geo = self.root.geometry()
        except Exception:
            geo = self.settings.get('geometry', '860x820')
        data = {
            'geometry': geo,
            'out_dir': self.out_dir_var.get().strip(),
            'audio': self.audio_var.get(),
            'check_all_eps': self.check_all_eps_var.get(),
            'start_after_current': self.start_after_current_var.get(),
            'duration': self.duration_var.get().strip(),
            'skip_exist': self.skip_exist_var.get(),
            'sniff_concurrency': self.concurrency_var.get().strip() or '2',
            'fragment_concurrency': self.fragment_var.get(),
        }
        save_json(SETTINGS_PATH, data)
        self.settings = data

    def _on_close(self):
        if self._closing:
            return
        self._closing = True
        if self.subscriptions:
            self.subscriptions.close()
        self.extract_cancelled = True
        self.status_var.set('正在关闭：等待下载停止并保存队列…')
        self.download_entry_var.set('正在停止下载并保存队列…')
        self.root.title('视频下载工具 · 正在关闭')
        self.extract_btn.configure(state='disabled')
        self.dl_btn.configure(state='disabled')
        try:
            self._save_settings()
        except Exception as error:
            messagebox.showerror('保存设置失败', str(error), parent=self.root)
        def close():
            errors = []
            try:
                if self.download_manager:
                    self.download_manager.close()
            except Exception as error:
                errors.append(str(error))
            self.q.put(('closed', errors))
        threading.Thread(target=close, daemon=True).start()

    # ---------- 界面 ----------
    def _build_ui(self):
        top = ttk.Frame(self.root)
        top.pack(fill='x', padx=12, pady=(10, 4))
        head = ttk.Frame(top)
        head.pack(fill='x')
        ttk.Label(head, text='视频链接(每行一个):').pack(side='left')
        ttk.Button(head, text='粘贴', command=self._paste_url).pack(side='right', padx=2)
        ttk.Button(head, text='清空', command=self._clear_url).pack(side='right', padx=2)
        self.url_text = tk.Text(top, height=2, wrap='word', font=('', 10))
        self.url_text.pack(fill='x', pady=2)
        self.url_text.bind('<Control-Return>', lambda e: self._on_extract())
        top_btns = ttk.Frame(top)
        top_btns.pack(anchor='e', pady=2)
        self.extract_btn = ttk.Button(top_btns, text='提取', command=self._on_extract)
        self.extract_btn.pack(side='left', padx=3)
        self.extract_cancel_btn = ttk.Button(
            top_btns, text='停止提取', command=self._on_extract_cancel, state='disabled')
        self.extract_cancel_btn.pack(side='left', padx=3)
        self.download_entry_btn = ttk.Button(
            top_btns, textvariable=self.download_entry_var, command=self._open_download_list)
        self.download_entry_btn.pack(side='left', padx=3)
        self.subscription_btn = ttk.Button(top_btns, textvariable=self.subscription_var,
                                           command=lambda: self.subscription_window.show())
        self.subscription_btn.pack(side='left', padx=3)
        ttk.Button(top_btns, text='规则配置', command=self._open_config).pack(side='left', padx=3)

        list_head = ttk.Frame(self.root)
        list_head.pack(fill='x', padx=12, pady=(6, 2))
        ttk.Label(list_head, text='嗅探结果(勾选后加入下载列表):').pack(side='left')
        self.count_var = tk.StringVar(value='')
        ttk.Label(list_head, textvariable=self.count_var, foreground='#0066cc').pack(
            side='left', padx=8)
        ttk.Button(list_head, text='反选', command=self._invert_sel).pack(side='right')
        ttk.Button(list_head, text='全选', command=lambda: self._set_all(True)).pack(side='right', padx=4)
        ttk.Button(list_head, text='全不选', command=lambda: self._set_all(False)).pack(side='right')

        listbox = ttk.Frame(self.root)
        listbox.pack(fill='both', expand=True, padx=12, pady=4)
        self.canvas = tk.Canvas(listbox, highlightthickness=0)
        self.scroll = ttk.Scrollbar(listbox, orient='vertical', command=self.canvas.yview)
        self.inner = ttk.Frame(self.canvas)
        self.inner.bind('<Configure>',
                        lambda e: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self._canvas_win = self.canvas.create_window((0, 0), window=self.inner, anchor='nw')
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.canvas.pack(side='left', fill='both', expand=True)
        self.scroll.pack(side='right', fill='y')
        self.canvas.bind('<Configure>', self._on_canvas_configure)
        self.canvas.bind('<Enter>', lambda e: self.canvas.bind_all('<MouseWheel>', self._on_wheel))
        self.canvas.bind('<Leave>', lambda e: self.canvas.unbind_all('<MouseWheel>'))

        opt = ttk.Frame(self.root)
        opt.pack(fill='x', padx=12, pady=4)
        self.audio_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opt, text='提取音频 mp3', variable=self.audio_var).pack(side='left')
        ttk.Label(opt, text='  时长(秒,留空=完整):').pack(side='left')
        self.duration_var = tk.StringVar(value='')
        ttk.Entry(opt, textvariable=self.duration_var, width=6).pack(side='left')
        self.check_all_eps_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opt, text='检查所有集数', variable=self.check_all_eps_var).pack(
            side='left', padx=(12, 0))
        self.start_after_current_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            opt, text='从当前输入集数开始', variable=self.start_after_current_var
        ).pack(side='left', padx=(12, 0))
        self.skip_exist_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt, text='跳过已存在', variable=self.skip_exist_var).pack(
            side='left', padx=(12, 0))
        # 两项并发设置独占一行，防止窄窗口截断右侧的下载设置。
        parallel = ttk.Frame(self.root)
        parallel.pack(fill='x', padx=12, pady=4)
        ttk.Label(parallel, text='嗅探并发:').pack(side='left')
        self.concurrency_var = tk.StringVar(value='2')
        ttk.Spinbox(parallel, from_=1, to=4, width=3, textvariable=self.concurrency_var).pack(side='left')
        ttk.Label(parallel, text=gettext('分片并发:')).pack(side='left', padx=(12, 0))
        self.fragment_var = tk.IntVar(value=DownloadQueue.DEFAULT_FRAGMENTS)
        ttk.Combobox(parallel, state='readonly', width=3, textvariable=self.fragment_var,
                     values=DownloadQueue.FRAGMENT_CHOICES).pack(side='left')

        out = ttk.Frame(self.root)
        out.pack(fill='x', padx=12, pady=4)
        ttk.Label(out, text='保存目录:').pack(side='left')
        self.out_dir_var = tk.StringVar(value=DEFAULT_DIR)
        ttk.Entry(out, textvariable=self.out_dir_var).pack(
            side='left', fill='x', expand=True, padx=6)
        ttk.Button(out, text='浏览...', command=self._browse).pack(side='right', padx=2)
        ttk.Button(out, text='打开目录', command=self._open_out_dir).pack(side='right', padx=2)

        btns = ttk.Frame(self.root)
        btns.pack(pady=6)
        self.dl_btn = ttk.Button(btns, text='加入下载队列', command=self._on_download)
        self.dl_btn.pack(side='left', padx=3)

        # 总进度条
        prog = ttk.Frame(self.root)
        prog.pack(fill='x', padx=12, pady=(0, 4))
        self.progress = ttk.Progressbar(prog, mode='determinate')
        self.progress.pack(fill='x', side='left', expand=True)
        self.progress_label = ttk.Label(prog, text='', width=10)
        self.progress_label.pack(side='left', padx=6)

        self.status_var = tk.StringVar(value='就绪 · Ctrl+Enter 快速提取')
        ttk.Label(self.root, textvariable=self.status_var, foreground='#0066cc').pack(
            anchor='w', padx=12)

        log_head = ttk.Frame(self.root)
        log_head.pack(fill='x', padx=12)
        ttk.Label(log_head, text='日志:').pack(side='left')
        ttk.Button(log_head, text='清空日志', command=self._clear_log).pack(side='right')
        self.log = scrolledtext.ScrolledText(
            self.root, height=6, state='disabled', wrap='word', font=('', 9))
        self.log.pack(fill='x', padx=12, pady=(2, 10))

    def _paste_url(self):
        try:
            text = self.root.clipboard_get().strip()
        except Exception:
            return
        if not text:
            return
        cur = self.url_text.get('1.0', 'end').strip()
        if cur:
            self.url_text.insert('end', '\n' + text)
        else:
            self.url_text.delete('1.0', 'end')
            self.url_text.insert('1.0', text)

    def _clear_url(self):
        self.url_text.delete('1.0', 'end')

    def _clear_log(self):
        self.log.configure(state='normal')
        self.log.delete('1.0', 'end')
        self.log.configure(state='disabled')

    def _browse(self):
        d = filedialog.askdirectory(initialdir=self.out_dir_var.get() or default_output_dir())
        if d:
            self.out_dir_var.set(d)
            self._save_settings()

    def _open_out_dir(self):
        d = self.out_dir_var.get().strip() or DEFAULT_DIR
        os.makedirs(d, exist_ok=True)
        try:
            open_directory(d)
        except Exception as e:
            messagebox.showerror('错误', f'无法打开目录: {e}')

    def _open_config(self):
        ConfigWindow(self.root, self.config)

    def _on_wheel(self, event):
        self.canvas.yview_scroll(int(-event.delta / 120), 'units')

    def _on_canvas_configure(self, event):
        # 让内层列表宽度跟随 canvas,避免右侧留白
        self.canvas.itemconfigure(self._canvas_win, width=event.width)

    def _set_all(self, value):
        for r in self.rows:
            r['var'].set(value)
        self._refresh_count()

    def _invert_sel(self):
        for r in self.rows:
            r['var'].set(not r['var'].get())
        self._refresh_count()

    # ---------- 日志/状态 ----------
    def _log(self, text):
        self.q.put(('log', text))

    def _status(self, text):
        self.q.put(('status', text))

    def _set_progress(self, value, maximum=100, label=''):
        self.q.put(('progress', (value, maximum, label)))

    def _poll(self):
        try:
            for _ in range(200):
                kind, data = self.q.get_nowait()
                if kind == 'log':
                    self.log.configure(state='normal')
                    self.log.insert(tk.END, data)
                    # 限制日志长度,避免越用越卡
                    lines = int(self.log.index('end-1c').split('.')[0])
                    if lines > 2000:
                        self.log.delete('1.0', f'{lines - 1500}.0')
                    self.log.see(tk.END)
                    self.log.configure(state='disabled')
                elif kind == 'status':
                    if not self._closing:
                        self.status_var.set(data)
                elif kind == 'add_rows':
                    for v in data:
                        self._add_row(v)
                    self._refresh_count()
                elif kind == 'clear_rows':
                    self._clear_rows_ui()
                elif kind == 'thumb':
                    generation, idx, photo = data
                    if generation != self._generation:
                        continue
                    if 0 <= idx < len(self.rows):
                        self.rows[idx]['thumb_label'].configure(image=photo, text='')
                    self.thumb_refs.append(photo)
                elif kind == 'thumb_bytes':
                    generation, idx, jpeg = data
                    if generation != self._generation:
                        continue
                    try:
                        img = Image.open(io.BytesIO(jpeg))
                        photo = ImageTk.PhotoImage(img)
                        if 0 <= idx < len(self.rows):
                            self.rows[idx]['thumb_label'].configure(image=photo, text='')
                        self.thumb_refs.append(photo)
                    except Exception:
                        pass
                elif kind == 'progress':
                    value, maximum, label = data
                    self.progress.configure(maximum=max(maximum, 1), value=value)
                    self.progress_label.configure(text=label)
                elif kind == 'download_change':
                    self._refresh_download_ui(data)
                    if self.subscriptions:
                        try:
                            self.subscriptions.sync(data)
                        except Exception as exc:
                            self._log(gettext('同步追剧记录失败：{}\n').format(exc))
                elif kind == 'subscription_result' and self.subscriptions and not self._closing:
                    # 工作线程不能操作 Tk；统一在现有主线程轮询中落盘和更新窗口。
                    try:
                        self.subscriptions.accept(*data)
                    except Exception as exc:
                        self._log(gettext('追剧检查失败：{}\n').format(exc))
                        self._refresh_subscriptions()
                elif kind == 'download_log':
                    self._log(data)
                    if '保存队列失败' in data or '加载队列失败' in data:
                        self._show_download_error(data)
                elif kind == 'download_error':
                    self._show_download_error(data)
                elif kind == 'closed':
                    if data:
                        messagebox.showerror('关闭时发生错误', '\n'.join(data), parent=self.root)
                    self.root.destroy()
                    return
                elif kind == 'done':
                    self.busy = False
                    if not self._closing:
                        self._set_idle_buttons()
        except queue.Empty:
            pass
        self._poll_after_id = self.root.after(100, self._poll)

    def _clear_rows_ui(self):
        for r in self.rows:
            try:
                r['thumb_label'].master.destroy()
            except Exception:
                pass
        self.rows = []
        self.thumb_refs = []
        self.videos = []
        self._refresh_count()

    def _refresh_count(self):
        sel = sum(1 for r in self.rows if r['var'].get())
        ready = sum(1 for r in self.rows if r.get('is_m3u8') or not r.get('is_episode'))
        if self.rows:
            self.count_var.set(f'共 {len(self.rows)} 个,已选 {sel} 个'
                               + (f',直链就绪 {ready}' if ready != len(self.rows) else ''))
        else:
            self.count_var.set('')

    def _set_idle_buttons(self):
        self.extract_btn.configure(state='normal')
        self.extract_cancel_btn.configure(state='disabled')
        self.dl_btn.configure(state='normal')

    def _set_extracting_buttons(self):
        self.extract_btn.configure(state='disabled')
        self.extract_cancel_btn.configure(state='normal')

    def _on_extract_cancel(self):
        self.extract_cancelled = True
        self._status('正在停止提取...')
        self._log('用户停止提取。\n')


    def _on_extract(self):
        if self._closing:
            return
        if self.busy:
            messagebox.showinfo('提示', '当前有任务进行中,请先完成或取消')
            return
        urls = [u.strip() for u in self.url_text.get('1.0', 'end').splitlines() if u.strip()]
        # 去重但保序
        seen = set()
        uniq = []
        for u in urls:
            if u not in seen:
                seen.add(u)
                uniq.append(u)
        urls = uniq
        if not urls:
            messagebox.showwarning('提示', '请先输入至少一个视频链接')
            return
        self._generation += 1
        self._clear_rows_ui()
        self.extract_cancelled = False
        self.busy = True
        self._set_extracting_buttons()
        self._set_progress(0, 1, '')
        self._status('正在提取视频列表...')
        try:
            self._save_settings()
        except Exception as error:
            self.busy = False
            self._set_idle_buttons()
            messagebox.showerror('保存设置失败', str(error), parent=self.root)
            return
        start_after_current = self.start_after_current_var.get()
        # 该选项本身需要枚举剧集列表,因此自动启用“检查所有集数”流程。
        check_all = self.check_all_eps_var.get() or start_after_current
        try:
            concurrency = max(1, min(4, int(self.concurrency_var.get().strip() or '2')))
        except ValueError:
            concurrency = 2
        threading.Thread(
            target=self._extract_worker,
            args=(urls, check_all, concurrency, start_after_current),
            daemon=True,
        ).start()

    def _extract_worker(self, urls, check_all=False, concurrency=2, start_after_current=False):
        generation = self._generation
        pool = None
        try:
            ffmpeg = find_ffmpeg()
            if not ffmpeg:
                self._log('未找到 ffmpeg,请先执行: pip install imageio-ffmpeg\n')
                return
            try:
                import yt_dlp  # noqa: F401
            except ImportError:
                self._log('未找到 yt-dlp,请先执行: pip install yt-dlp\n')
                return

            pool = BrowserPool(log_fn=self._log)
            self.browser_pool = pool
            collected = []
            total_urls = len(urls)
            for ui, url in enumerate(urls, 1):
                if self.extract_cancelled:
                    break
                self._set_progress(ui - 1, total_urls, f'链接 {ui}/{total_urls}')
                self._log(f'\n===== 提取 ({ui}/{total_urls}): {url} =====\n')
                items = extract_via_ytdlp(
                    url,
                    should_cancel=lambda: self.extract_cancelled,
                    log=self._log)
                if self.extract_cancelled:
                    break
                if not items:
                    self._log('yt-dlp 未识别,改用浏览器嗅探视频源...\n')
                    self._status(f'浏览器嗅探中 ({ui}/{total_urls})...')
                    profile = self.config.find_profile(url)
                    items = sniff_via_playwright(
                        url,
                        profile=profile,
                        check_all=check_all,
                        start_after_current=start_after_current,
                        pool=pool,
                        concurrency=concurrency,
                        should_cancel=lambda: self.extract_cancelled,
                        log=self._log,
                        status=self._status,
                        set_progress=self._set_progress)
                if items:
                    collected.extend(items)
                    self._log(f'提取到 {len(items)} 个播放源。\n')
                elif not self.extract_cancelled:
                    self._log('该链接未提取到视频。\n')

            if self.extract_cancelled:
                self._log('提取已停止。\n')
                self._status('提取已停止')
                if collected:
                    enrich_media_sizes(
                        collected,
                        should_cancel=lambda: self.extract_cancelled,
                        log=self._log,
                        status=self._status)
                    select_preferred_sources(collected)
                    self.videos = collected
                    self.q.put(('add_rows', collected))
                    self._log(f'已保留中途提取到的 {len(collected)} 个播放源。\n')
                    threading.Thread(target=self._thumb_worker, args=(list(collected), generation), daemon=True).start()
                return

            if not collected:
                self._log('未提取到任何视频(可能链接无效或需登录)。\n')
                self._status('未提取到视频')
                return

            enrich_media_sizes(
                collected,
                should_cancel=lambda: self.extract_cancelled,
                log=self._log,
                status=self._status)
            select_preferred_sources(collected)
            self.videos = collected
            self.q.put(('add_rows', collected))
            self._set_progress(total_urls, total_urls, '完成')
            self._status(f'提取到 {len(collected)} 个播放源,正在加载封面...')
            self._log(f'共提取到 {len(collected)} 个播放源。\n')
            threading.Thread(target=self._thumb_worker, args=(list(collected), generation), daemon=True).start()
        except Exception as e:
            self._log(f'提取出错: {e}\n')
            self._status('提取出错')
        finally:
            if pool:
                try:
                    pool.close()
                except Exception:
                    pass
            if self.browser_pool is pool:
                self.browser_pool = None
            self.q.put(('done', None))

    def _add_row(self, v):
        row = ttk.Frame(self.inner)
        row.pack(fill='x', pady=2)
        var = tk.BooleanVar(value=bool(v.get('selected', True)))
        cb = ttk.Checkbutton(row, variable=var, command=self._refresh_count)
        cb.pack(side='left')
        lbl = tk.Label(row, width=30, height=8, bg='#e0e0e0', text='…')
        lbl.pack(side='left', padx=4)

        def toggle(_e=None, _var=var):
            _var.set(not _var.get())
            self._refresh_count()
        lbl.bind('<Button-1>', toggle)

        info = ttk.Frame(row)
        info.pack(side='left', fill='x', expand=True)
        title_lbl = ttk.Label(info, text=v['title'], anchor='w', justify='left', wraplength=420)
        title_lbl.pack(anchor='w', fill='x')
        title_lbl.bind('<Button-1>', toggle)
        tag = format_item_tag(v)
        if v.get('is_episode'):
            tag_color = '#e67e00'
        elif v.get('filesize'):
            tag_color = '#00aa00'
        elif v.get('is_m3u8'):
            tag_color = '#00aa00'
        else:
            tag_color = '#888'
        ttk.Label(info, text=tag, foreground=tag_color).pack(anchor='w')
        idx = len(self.rows)
        ttk.Button(row, text='加入队列', command=lambda i=idx: self._on_row_download(i)).pack(side='right', padx=4)
        self.rows.append({'var': var, 'thumb_label': lbl, 'frame': row, 'data': dict(v), 'title': v['title'], 'url': v['url'], 'is_episode': v.get('is_episode'), 'is_m3u8': v.get('is_m3u8')})

    def _thumb_worker(self, videos, generation):
        """并行加载封面,最多 6 线程。"""
        tasks = [(i, v.get('thumbnail')) for i, v in enumerate(videos) if v.get('thumbnail')]
        if not tasks:
            if generation == self._generation:
                self._status(f'提取到 {len(videos)} 个播放源')
            return

        def fetch_one(item):
            i, url = item
            try:
                req = urllib.request.Request(url, headers={'User-Agent': UA})
                data = urllib.request.urlopen(req, timeout=10).read()
                img = Image.open(io.BytesIO(data))
                img.thumbnail(THUMB_SIZE, Image.LANCZOS)
                # PhotoImage 必须在主线程创建,这里只返回 bytes 路径用 JPEG 缓冲
                buf = io.BytesIO()
                img.convert('RGB').save(buf, format='JPEG', quality=85)
                return i, buf.getvalue()
            except Exception:
                return i, None

        done = 0
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(fetch_one, t) for t in tasks]
            for fut in as_completed(futs):
                i, jpeg = fut.result()
                done += 1
                if jpeg:
                    self.q.put(('thumb_bytes', (generation, i, jpeg)))
                if done == len(tasks):
                    if generation == self._generation:
                        self._status(f'提取到 {len(videos)} 个播放源')




    # ---------- 独立持久下载队列 ----------
    def _load_subscriptions(self):
        try:
            self.subscriptions = SubscriptionManager(
                user_data_path('subscriptions.json'), self.download_manager, self.config.find_profile,
                self.fragment_var.get, self.q, self._refresh_subscriptions)
            self.subscription_window = SubscriptionWindow(self, self.subscriptions)
            if self.subscriptions.prefs['check_startup']:
                self.subscriptions.check()
            else:
                self._refresh_subscriptions()
        except Exception as exc:
            # 独立账本异常不影响原有下载功能，也不覆盖无法解析的文件。
            self.subscription_btn.configure(state='disabled')
            self._log(gettext('无法加载追剧列表：{}\n').format(exc))

    def _refresh_subscriptions(self):
        if self._closing or self.subscription_window is None:
            return
        count = sum(list(self.subscriptions.states(sid).values()).count('new')
                    for sid, row in self.subscriptions.items.items() if not row['completed'])
        self.subscription_var.set(gettext('追剧列表 · {} 集更新').format(count) if count else gettext('追剧列表'))
        self.subscription_window.refresh()

    def _load_download_tasks(self):
        try:
            self.download_manager = DownloadQueue(
                self.download_path, profile_lookup=self.config.find_profile, ffmpeg=find_ffmpeg(),
                on_change=lambda tasks: self.q.put(('download_change', tasks)),
                log=lambda text: self.q.put(('download_log', text)))
            self.q.put(('download_change', self.download_manager.snapshot()))
            if self.download_manager.load_error:
                self.q.put(('download_error', self.download_manager.load_error))
        except Exception as error:
            self.q.put(('download_error', f'加载下载队列失败：{error}'))

    def _show_download_error(self, error):
        error = str(error)
        self.download_entry_var.set('下载队列出错 · 点击查看')
        if error != self._download_error:
            self._download_error = error
            messagebox.showerror('下载队列错误', error, parent=self.root)

    def _queue_action(self, method, *args):
        if self._closing:
            return
        try:
            if self.download_manager is None:
                raise RuntimeError('下载队列未成功载入，请检查日志')
            return getattr(self.download_manager, method)(*args)
        except Exception as error:
            self._show_download_error(error)
        finally:
            if self.download_manager:
                self._refresh_download_ui(self.download_manager.snapshot())

    def _on_download(self):
        self._enqueue_rows([r for r in self.rows if r['var'].get()])

    def _on_row_download(self, idx):
        if 0 <= idx < len(self.rows):
            self._enqueue_rows([self.rows[idx]])

    def _enqueue_rows(self, rows):
        if not rows:
            messagebox.showwarning('提示', '请先勾选至少一个视频', parent=self.root)
            return
        duration = self.duration_var.get().strip()
        if duration and (not duration.isdigit() or int(duration) <= 0):
            messagebox.showerror('时长错误', '时长应为正整数或留空', parent=self.root)
            return
        try:
            self._save_settings()
        except Exception as error:
            self._show_download_error(f'保存设置失败：{error}')
            return
        options = dict(out_dir=self.out_dir_var.get().strip() or DEFAULT_DIR,
                       want_audio=self.audio_var.get(), duration=int(duration) if duration else None,
                       fragment_concurrency=self.fragment_var.get(),
                       skip_exist=self.skip_exist_var.get())
        added = self._queue_action('add', [dict(r['data']) for r in rows], options)
        if added is not None:
            self._log(f'已加入下载队列 {added} 项（重复任务自动跳过）。\n')

    def _open_download_list(self):
        if self.download_window is not None and self.download_window.winfo_exists():
            self.download_window.deiconify()
            self.download_window.lift()
            return
        win = self.download_window = tk.Toplevel(self.root)
        win.title('下载列表')
        win.geometry('960x440')
        win.protocol('WM_DELETE_WINDOW', win.withdraw)
        columns = ('title', 'state', 'progress', 'speed', 'error')
        tree = self.download_tree = ttk.Treeview(win, columns=columns, show='headings', selectmode='extended')
        for key, title, width in zip(columns, ['标题', '状态', '进度', '速度', '错误 / 输出'],
                                     [260, 90, 90, 110, 260]):
            tree.heading(key, text=title)
            tree.column(key, width=width)
        scroll = ttk.Scrollbar(win, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        tree.pack(fill='both', expand=True, padx=8, pady=8)
        actions = ttk.Frame(win)
        actions.pack(fill='x', padx=8, pady=8)
        def selected(method):
            ids = tree.selection()
            if ids:
                self._queue_action(method, list(ids))
        for label, method in [('暂停所选', 'pause'), ('恢复所选', 'resume'), ('移除所选', 'remove')]:
            ttk.Button(actions, text=label, command=lambda m=method: selected(m)).pack(side='left', padx=3)
        for label, method in [('全部暂停', 'pause'), ('全部恢复', 'resume'), ('清理已完成', 'clear_completed')]:
            ttk.Button(actions, text=label, command=lambda m=method: self._queue_action(m)).pack(side='left', padx=3)
        ttk.Label(win, text='关闭此窗口后下载会继续；关闭主程序后任务保存为暂停状态。').pack(pady=(0, 8))
        self._refresh_download_ui()

    def _refresh_download_ui(self, tasks=None):
        if tasks is not None:
            self.download_tasks = tasks
        tasks = self.download_tasks
        active = [t for t in tasks if t['state'] == 'running']
        completed = sum(t['state'] == 'done' for t in tasks)
        speed = sum(float(t.get('speed') or 0) for t in active)
        progress = active[0].get('progress') if active else None
        percent = f'{progress:.1f}%' if progress is not None else '进度未知'
        text = f'下载列表 · {completed}/{len(tasks)} 完成'
        if active:
            text += f' · {percent} · {fmt_bytes(speed)}/s'
        if not self._closing:
            self.download_entry_var.set(text)
        if self.download_tree is not None and self.download_tree.winfo_exists():
            tree = self.download_tree
            ids = {t['id'] for t in tasks}
            for iid in tree.get_children():
                if iid not in ids:
                    tree.delete(iid)
            states = dict(waiting='等待', running='下载中', paused='暂停', done='完成', failed='失败')
            for t in tasks:
                p = t.get('progress')
                values = (t['title'], states.get(t['state'], t['state']),
                          f'{p:.1f}%' if p is not None else '—',
                          f'{fmt_bytes(t.get("speed") or 0)}/s', t.get('error') or t.get('output') or '')
                if tree.exists(t['id']):
                    tree.item(t['id'], values=values)
                else:
                    tree.insert('', 'end', iid=t['id'], values=values)
        if self.download_manager and self.download_manager.save_error:
            self._show_download_error(self.download_manager.save_error)


class ConfigWindow(tk.Toplevel):
    """规则配置窗口:查看/新增/编辑/删除站点规则。"""

    FIELDS = [
        ('name', '站点名称'),
        ('domain', '域名关键词'),
        ('url_pattern', 'URL 正则(vid=分组1)'),
        ('episode_pattern', '集数正则(总集数=分组1)'),
        ('url_template', 'URL 模板({origin}/{vid}/{ep})'),
    ]
    SNIFF_FIELDS = [
        ('wait_cloudflare', '等待 Cloudflare(是/否)'),
        ('play_selectors', '播放按钮选择器(逗号分隔)'),
        ('title_strip_patterns', '标题剔除词(逗号分隔)'),
    ]

    def __init__(self, master, config):
        super().__init__(master)
        self.config = config
        self.title('规则配置')
        self.geometry('760x720')
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()
        self._build()
        self._refresh_list()

    def _build(self):
        ttk.Label(self, text='站点规则列表(点击选中后编辑下方表单):').pack(
            anchor='w', padx=12, pady=(12, 2))
        cols = ('name', 'domain')
        self.tree = ttk.Treeview(self, columns=cols, show='headings', height=8)
        self.tree.heading('name', text='站点名称')
        self.tree.heading('domain', text='域名关键词')
        self.tree.column('name', width=160)
        self.tree.column('domain', width=300)
        self.tree.pack(fill='x', padx=12)
        self.tree.bind('<<TreeviewSelect>>', self._on_select)

        form = ttk.Frame(self)
        form.pack(fill='x', padx=12, pady=10)
        self.vars = {}
        rows = list(self.FIELDS) + list(self.SNIFF_FIELDS)
        for i, (key, label) in enumerate(rows):
            ttk.Label(form, text=label + ':').grid(row=i, column=0, sticky='e', pady=4)
            var = tk.StringVar()
            ttk.Entry(form, textvariable=var, width=62).grid(row=i, column=1, sticky='w', padx=8)
            self.vars[key] = var

        btns = ttk.Frame(self)
        btns.pack(pady=6)
        ttk.Button(btns, text='新增', command=self._new).pack(side='left', padx=4)
        ttk.Button(btns, text='保存', command=self._save).pack(side='left', padx=4)
        ttk.Button(btns, text='删除', command=self._delete).pack(side='left', padx=4)
        ttk.Button(btns, text='关闭', command=self.destroy).pack(side='left', padx=4)

        ttk.Label(
            self,
            text='说明:\n'
                 '· 通用嗅探始终生效(听请求/扫 HTML/点常见播放器)。这里只填站点差异。\n'
                 '· url_pattern —— 正则,从视频页链接提取「视频ID(分组1)」和「当前集数(分组2)」\n'
                 '· episode_pattern —— 正则,从页面 HTML 提取「总集数(分组1)」\n'
                 '· url_template —— 每集链接模板,{origin}=域名,{vid}=视频ID,{ep}=集数\n'
                 '· 复杂钩子(如 switchSource)请直接改用户目录中的 rules.json,保存时不会覆盖 hooks',
            foreground='#888', justify='left', wraplength=720,
        ).pack(anchor='w', padx=12, pady=8)

    def _sniff_value(self, rule, key):
        sniff = rule.get('sniff') if isinstance(rule.get('sniff'), dict) else {}
        value = sniff.get(key, '')
        if isinstance(value, bool):
            return '是' if value else '否'
        if isinstance(value, list):
            return ', '.join(str(item) for item in value)
        return '' if value is None else str(value)

    def _refresh_list(self):
        for i in self.tree.get_children():
            self.tree.delete(i)
        for idx, r in enumerate(self.config.rules):
            self.tree.insert('', 'end', iid=str(idx),
                             values=(r.get('name', ''), r.get('domain', '')))

    def _on_select(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        r = self.config.rules[idx]
        for key, _ in self.FIELDS:
            self.vars[key].set(r.get(key, ''))
        for key, _ in self.SNIFF_FIELDS:
            self.vars[key].set(self._sniff_value(r, key))

    def _new(self):
        for key in self.vars:
            self.vars[key].set('')
        self.tree.selection_remove(self.tree.selection())

    def _save(self):
        rule = {key: self.vars[key].get().strip() for key, _ in self.FIELDS}
        if not rule['name'] or not rule['domain']:
            messagebox.showwarning('提示', '站点名称和域名关键词不能为空')
            return
        sel = self.tree.selection()
        existing = dict(self.config.rules[int(sel[0])]) if sel else {}
        sniff = dict(existing.get('sniff') or {})
        wait_text = self.vars['wait_cloudflare'].get().strip()
        if wait_text:
            sniff['wait_cloudflare'] = wait_text in ('是', 'true', 'True', '1', 'yes', 'on')
        elif 'wait_cloudflare' in sniff and not wait_text:
            sniff.pop('wait_cloudflare', None)
        selectors = self.vars['play_selectors'].get().strip()
        if selectors:
            sniff['play_selectors'] = [part.strip() for part in selectors.split(',') if part.strip()]
        elif 'play_selectors' in sniff:
            sniff.pop('play_selectors', None)
        patterns = self.vars['title_strip_patterns'].get().strip()
        if patterns:
            sniff['title_strip_patterns'] = [
                part.strip() for part in patterns.split(',') if part.strip()
            ]
        elif 'title_strip_patterns' in sniff:
            sniff.pop('title_strip_patterns', None)
        if sniff:
            rule['sniff'] = sniff
        elif existing.get('sniff'):
            rule['sniff'] = existing['sniff']
        if existing.get('domains') and 'domains' not in rule:
            rule['domains'] = existing['domains']
        if sel:
            self.config.rules[int(sel[0])] = rule
        else:
            self.config.rules.append(rule)
        self.config.save()
        self._refresh_list()
        messagebox.showinfo('已保存', f'已保存,共 {len(self.config.rules)} 条规则')

    def _delete(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showwarning('提示', '请先选择要删除的规则')
            return
        self.config.rules.pop(int(sel[0]))
        self.config.save()
        self._refresh_list()
        self._new()


def main():
    missing = check_dependencies()
    if missing:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            '启动失败',
            '应用资源不完整，缺少：\n\n' + '\n'.join(missing) +
            '\n\n请重新安装完整安装包。')
        root.destroy()
        return 1
    root = tk.Tk()
    App(root)
    root.mainloop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
