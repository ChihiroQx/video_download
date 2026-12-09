# -*- coding: utf-8 -*-
"""通用视频下载工具(图形界面版)

流程:
    1. 输入链接 -> 点「提取」
    2. 展示视频列表(封面 + 标题 + 时长,可勾选)
    3. 勾选要下载的视频 -> 点「下载所选」
    4. 下载中可用「暂停 / 继续 / 取消」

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
import re
import shutil
import subprocess
import threading
import time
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
from download_engine import DownloadCancelled, DownloadPaused, download_video
from extractor import enrich_media_sizes, extract_via_ytdlp, sniff_via_playwright
from site_rules import RuleConfig, load_json, save_json
from sniffer import BrowserPool, sniff_page
from stream_utils import (
    DEFAULT_UA as UA,
    first_stream_url,
    fmt_bytes,
    fmt_duration,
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


def safe_name(s):
    return re.sub(r'[\\/:*?"<>|\r\n]+', '_', str(s)).strip()[:120]


class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.videos = []
        self.rows = []
        self.thumb_refs = []
        self.paused = False             # 全局/当前任务暂停
        self.cancelled = False          # 全局取消整批
        self.extract_cancelled = False  # 提取取消
        self.busy = False               # 提取或下载进行中
        self.current_proc = None
        self.current_row_idx = None
        self.browser_pool = None
        self._dl_queue = []             # 批量队列中追加的 row_idx
        self._dl_active = False         # 下载线程是否在跑
        ensure_user_data_dir()
        migrate_legacy_data()
        seed_user_file('rules.json')
        self.config = RuleConfig(RULES_PATH)
        self.settings = load_json(SETTINGS_PATH, {})
        root.title('视频下载工具')
        root.geometry(self.settings.get('geometry', '980x820'))
        root.minsize(780, 620)
        self._build_ui()
        self._apply_settings()
        root.protocol('WM_DELETE_WINDOW', self._on_close)
        root.after(100, self._poll)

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
        }
        save_json(SETTINGS_PATH, data)
        self.settings = data

    def _on_close(self):
        self.extract_cancelled = True
        self.cancelled = True
        for r in self.rows:
            r['cancelled'] = True
            r['paused'] = False
        if self.current_proc and self.current_proc.poll() is None:
            try:
                self.current_proc.kill()
            except Exception:
                pass
        self._save_settings()
        if self.browser_pool:
            try:
                self.browser_pool.close()
            except Exception:
                pass
        self.root.destroy()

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
        ttk.Button(top_btns, text='规则配置', command=self._open_config).pack(side='left', padx=3)

        list_head = ttk.Frame(self.root)
        list_head.pack(fill='x', padx=12, pady=(6, 2))
        ttk.Label(list_head, text='可下载视频(勾选要下载的):').pack(side='left')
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
        ttk.Label(opt, text='  嗅探并发:').pack(side='left', padx=(12, 0))
        self.concurrency_var = tk.StringVar(value='2')
        ttk.Spinbox(opt, from_=1, to=4, width=3, textvariable=self.concurrency_var).pack(side='left')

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
        self.dl_btn = ttk.Button(btns, text='下载所选', command=self._on_download)
        self.dl_btn.pack(side='left', padx=3)
        self.pause_btn = ttk.Button(btns, text='暂停', command=self._on_pause, state='disabled')
        self.pause_btn.pack(side='left', padx=3)
        self.resume_btn = ttk.Button(btns, text='继续', command=self._on_resume, state='disabled')
        self.resume_btn.pack(side='left', padx=3)
        self.cancel_btn = ttk.Button(btns, text='取消', command=self._on_cancel, state='disabled')
        self.cancel_btn.pack(side='left', padx=3)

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
        d = filedialog.askdirectory(initialdir=self.out_dir_var.get() or DEFAULT_DIR)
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

    def _set_row_status(self, index, text, color='#0066cc'):
        self.q.put(('row_status', (index, text, color)))

    def _set_progress(self, value, maximum=100, label=''):
        self.q.put(('progress', (value, maximum, label)))

    def _poll(self):
        try:
            while True:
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
                    self.status_var.set(data)
                elif kind == 'add_rows':
                    for v in data:
                        self._add_row(v)
                    self._refresh_count()
                elif kind == 'clear_rows':
                    self._clear_rows_ui()
                elif kind == 'thumb':
                    idx, photo = data
                    if 0 <= idx < len(self.rows):
                        self.rows[idx]['thumb_label'].configure(image=photo, text='')
                    self.thumb_refs.append(photo)
                elif kind == 'thumb_bytes':
                    idx, jpeg = data
                    try:
                        img = Image.open(io.BytesIO(jpeg))
                        photo = ImageTk.PhotoImage(img)
                        if 0 <= idx < len(self.rows):
                            self.rows[idx]['thumb_label'].configure(image=photo, text='')
                        self.thumb_refs.append(photo)
                    except Exception:
                        pass
                elif kind == 'row_status':
                    idx, text, color = data
                    if 0 <= idx < len(self.rows):
                        self.rows[idx]['status_label'].configure(text=text, foreground=color)
                elif kind == 'row_controls':
                    idx, state = data
                    if 0 <= idx < len(self.rows):
                        self._apply_row_controls(idx, state)
                elif kind == 'progress':
                    value, maximum, label = data
                    self.progress.configure(maximum=max(maximum, 1), value=value)
                    self.progress_label.configure(text=label)
                elif kind == 'global_dl_btns':
                    if data == 'running':
                        self.pause_btn.configure(state='normal')
                        self.resume_btn.configure(state='disabled')
                        self.cancel_btn.configure(state='normal')
                    elif data == 'paused':
                        self.pause_btn.configure(state='disabled')
                        self.resume_btn.configure(state='normal')
                        self.cancel_btn.configure(state='normal')
                elif kind == 'done':
                    self.busy = False
                    self._dl_active = False
                    self._set_idle_buttons()
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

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
        self.pause_btn.configure(state='disabled')
        self.resume_btn.configure(state='disabled')
        self.cancel_btn.configure(state='disabled')
        for i, r in enumerate(self.rows):
            st = r.get('ui_state', 'idle')
            if st in ('idle', 'done', 'failed', 'cancelled', 'skipped'):
                self._apply_row_controls(i, st if st != 'idle' else 'idle')
            elif st == 'locked':
                self._apply_row_controls(i, 'idle')

    def _set_extracting_buttons(self):
        self.extract_btn.configure(state='disabled')
        self.extract_cancel_btn.configure(state='normal')
        self.dl_btn.configure(state='disabled')
        self.pause_btn.configure(state='disabled')
        self.resume_btn.configure(state='disabled')
        self.cancel_btn.configure(state='disabled')
        for i in range(len(self.rows)):
            self._apply_row_controls(i, 'locked')

    def _set_downloading_buttons(self):
        self.extract_btn.configure(state='disabled')
        self.extract_cancel_btn.configure(state='disabled')
        self.dl_btn.configure(state='disabled')
        self.pause_btn.configure(state='normal')
        self.resume_btn.configure(state='disabled')
        self.cancel_btn.configure(state='normal')

    # ---------- 行级控件状态 ----------
    def _set_row_controls(self, index, state):
        """线程安全投递。state: idle/waiting/running/paused/done/failed/cancelled/skipped/locked"""
        self.q.put(('row_controls', (index, state)))

    def _apply_row_controls(self, index, state):
        if not (0 <= index < len(self.rows)):
            return
        r = self.rows[index]
        r['ui_state'] = state
        btns = r.get('btns') or {}
        if not btns:
            return

        def set_state(name, enabled):
            b = btns.get(name)
            if b is not None:
                b.configure(state='normal' if enabled else 'disabled')

        for n in ('dl', 'pause', 'resume', 'cancel'):
            set_state(n, False)

        if state == 'idle':
            set_state('dl', True)
        elif state == 'waiting':
            set_state('cancel', True)
        elif state == 'running':
            set_state('pause', True)
            set_state('cancel', True)
        elif state == 'paused':
            set_state('resume', True)
            set_state('cancel', True)
        elif state in ('done', 'failed', 'cancelled', 'skipped'):
            set_state('dl', True)
        elif state == 'locked':
            pass
        else:
            set_state('dl', True)

    # ---------- 全局暂停/继续/取消 ----------
    def _on_pause(self):
        self.paused = True
        idx = self.current_row_idx
        if idx is not None and 0 <= idx < len(self.rows):
            self.rows[idx]['paused'] = True
        if self.current_proc and self.current_proc.poll() is None:
            try:
                self.current_proc.terminate()
            except Exception:
                pass
        self.pause_btn.configure(state='disabled')
        self.resume_btn.configure(state='normal')
        if idx is not None:
            self._set_row_status(idx, '已暂停', '#e67e00')
            self._set_row_controls(idx, 'paused')
        self._status('暂停中...')

    def _on_resume(self):
        self.paused = False
        idx = self.current_row_idx
        if idx is not None and 0 <= idx < len(self.rows):
            self.rows[idx]['paused'] = False
        self.pause_btn.configure(state='normal')
        self.resume_btn.configure(state='disabled')
        if idx is not None:
            self._set_row_status(idx, '下载中', '#0066cc')
            self._set_row_controls(idx, 'running')
        self._status('继续下载...')

    def _on_cancel(self):
        self.cancelled = True
        for i, r in enumerate(self.rows):
            if r.get('ui_state') in ('waiting', 'running', 'paused'):
                r['cancelled'] = True
                r['paused'] = False
        if self.current_proc and self.current_proc.poll() is None:
            try:
                self.current_proc.kill()
            except Exception:
                pass
        self._status('取消中...')

    def _on_extract_cancel(self):
        self.extract_cancelled = True
        self._status('正在停止提取...')
        self._log('用户停止提取。\n')

    def _wait_resume(self, row=None):
        """等待全局或单行暂停结束。"""
        while not self.cancelled:
            row_paused = bool(row and row.get('paused'))
            row_cancelled = bool(row and row.get('cancelled'))
            if row_cancelled:
                break
            if not self.paused and not row_paused:
                break
            self._status('已暂停,点击「继续」恢复...')
            time.sleep(0.3)

    # ---------- 单行控制 ----------
    def _on_row_download(self, idx):
        if not (0 <= idx < len(self.rows)):
            return
        if self.busy and not self._dl_active:
            messagebox.showinfo('提示', '当前正在提取,请稍候')
            return
        r = self.rows[idx]
        if r.get('ui_state') in ('waiting', 'running', 'paused'):
            return
        out_dir = self.out_dir_var.get().strip() or DEFAULT_DIR
        want_audio = self.audio_var.get()
        dur = self.duration_var.get().strip()
        duration = int(dur) if dur.isdigit() else None
        skip_exist = self.skip_exist_var.get()
        self._save_settings()

        r['cancelled'] = False
        r['paused'] = False
        self._set_row_status(idx, '等待中', '#888')
        self._set_row_controls(idx, 'waiting')

        if self._dl_active:
            if idx not in self._dl_queue and idx != self.current_row_idx:
                self._dl_queue.append(idx)
            self._status(f'已加入队列(队中 {len(self._dl_queue)} 项)')
            return

        self._start_download_session([(idx, r)], out_dir, want_audio, duration, skip_exist)

    def _on_row_pause(self, idx):
        if not (0 <= idx < len(self.rows)):
            return
        if self.current_row_idx != idx:
            return
        self.rows[idx]['paused'] = True
        self.paused = True
        if self.current_proc and self.current_proc.poll() is None:
            try:
                self.current_proc.terminate()
            except Exception:
                pass
        self.pause_btn.configure(state='disabled')
        self.resume_btn.configure(state='normal')
        self._set_row_status(idx, '已暂停', '#e67e00')
        self._set_row_controls(idx, 'paused')
        self._status(f'已暂停: {self.rows[idx]["title"][:40]}')

    def _on_row_resume(self, idx):
        if not (0 <= idx < len(self.rows)):
            return
        if self.current_row_idx != idx:
            return
        self.rows[idx]['paused'] = False
        self.paused = False
        self.pause_btn.configure(state='normal')
        self.resume_btn.configure(state='disabled')
        self._set_row_status(idx, '下载中', '#0066cc')
        self._set_row_controls(idx, 'running')
        self._status(f'继续: {self.rows[idx]["title"][:40]}')

    def _on_row_cancel(self, idx):
        if not (0 <= idx < len(self.rows)):
            return
        r = self.rows[idx]
        r['cancelled'] = True
        r['paused'] = False
        if idx in self._dl_queue and self.current_row_idx != idx:
            try:
                self._dl_queue.remove(idx)
            except ValueError:
                pass
            self._set_row_status(idx, '已取消', '#999')
            self._set_row_controls(idx, 'cancelled')
            self._log(f'已从队列取消: {r["title"]}\n')
            return
        if self.current_row_idx == idx:
            if self.current_proc and self.current_proc.poll() is None:
                try:
                    self.current_proc.kill()
                except Exception:
                    pass
            self._status('正在取消当前项...')
        elif r.get('ui_state') == 'waiting':
            self._set_row_status(idx, '已取消', '#999')
            self._set_row_controls(idx, 'cancelled')

    def _on_extract(self):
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
        self._clear_rows_ui()
        self.extract_cancelled = False
        self.busy = True
        self._set_extracting_buttons()
        self._set_progress(0, 1, '')
        self._status('正在提取视频列表...')
        self._save_settings()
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
                    threading.Thread(target=self._thumb_worker, daemon=True).start()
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
            threading.Thread(target=self._thumb_worker, daemon=True).start()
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
        status_label = ttk.Label(info, text='', foreground='#0066cc')
        status_label.pack(anchor='w')

        idx = len(self.rows)
        ops = ttk.Frame(row)
        ops.pack(side='right', padx=4)
        btn_dl = ttk.Button(ops, text='下载', width=5,
                            command=lambda i=idx: self._on_row_download(i))
        btn_dl.pack(side='left', padx=1)
        btn_pause = ttk.Button(ops, text='暂停', width=4, state='disabled',
                               command=lambda i=idx: self._on_row_pause(i))
        btn_pause.pack(side='left', padx=1)
        btn_resume = ttk.Button(ops, text='继续', width=4, state='disabled',
                                command=lambda i=idx: self._on_row_resume(i))
        btn_resume.pack(side='left', padx=1)
        btn_cancel = ttk.Button(ops, text='取消', width=4, state='disabled',
                                command=lambda i=idx: self._on_row_cancel(i))
        btn_cancel.pack(side='left', padx=1)

        self.rows.append({
            'var': var,
            'thumb_label': lbl,
            'url': v['url'],
            'title': v['title'],
            'is_m3u8': v.get('is_m3u8'),
            'is_episode': v.get('is_episode'),
            'referer': v.get('referer'),
            'status_label': status_label,
            'frame': row,
            'btns': {
                'dl': btn_dl,
                'pause': btn_pause,
                'resume': btn_resume,
                'cancel': btn_cancel,
            },
            'paused': False,
            'cancelled': False,
            'ui_state': 'idle',
        })

    def _thumb_worker(self):
        """并行加载封面,最多 6 线程。"""
        tasks = [(i, v.get('thumbnail')) for i, v in enumerate(self.videos) if v.get('thumbnail')]
        if not tasks:
            self._status(f'提取到 {len(self.videos)} 个播放源')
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
                    self.q.put(('thumb_bytes', (i, jpeg)))
                if done == len(tasks):
                    self._status(f'提取到 {len(self.videos)} 个播放源')


    # ---------- 下载 ----------
    def _on_download(self):
        if self.busy and not self._dl_active:
            messagebox.showinfo('提示', '当前正在提取,请稍候')
            return
        selected = [(i, r) for i, r in enumerate(self.rows) if r['var'].get()]
        if not selected:
            messagebox.showwarning('提示', '请先勾选至少一个视频')
            return
        out_dir = self.out_dir_var.get().strip() or DEFAULT_DIR
        want_audio = self.audio_var.get()
        dur = self.duration_var.get().strip()
        duration = int(dur) if dur.isdigit() else None
        skip_exist = self.skip_exist_var.get()
        self._save_settings()

        if self._dl_active:
            added = 0
            for i, r in selected:
                if r.get('ui_state') in ('waiting', 'running', 'paused'):
                    continue
                if i in self._dl_queue or i == self.current_row_idx:
                    continue
                r['cancelled'] = False
                r['paused'] = False
                self._dl_queue.append(i)
                self._set_row_status(i, '等待中', '#888')
                self._set_row_controls(i, 'waiting')
                added += 1
            if added:
                self._status(f'已追加 {added} 项到队列')
            else:
                messagebox.showinfo('提示', '所选项目已在队列中')
            return

        self._start_download_session(selected, out_dir, want_audio, duration, skip_exist)

    def _start_download_session(self, selected, out_dir, want_audio, duration, skip_exist):
        self.paused = False
        self.cancelled = False
        self.current_proc = None
        self.busy = True
        self._dl_active = True
        self._dl_queue = []
        self._set_downloading_buttons()
        self._set_progress(0, len(selected), f'0/{len(selected)}')
        selected_ids = {i for i, _ in selected}
        for i, r in selected:
            r['cancelled'] = False
            r['paused'] = False
            self._set_row_status(i, '等待中', '#888')
            self._set_row_controls(i, 'waiting')
        for i, r in enumerate(self.rows):
            if i not in selected_ids and r.get('ui_state') == 'idle':
                self._set_row_controls(i, 'locked')
        self._status(f'准备下载 {len(selected)} 个视频...')
        threading.Thread(
            target=self._download_worker,
            args=(selected, out_dir, want_audio, duration, skip_exist),
            daemon=True,
        ).start()

    def _expected_path(self, out_dir, title):
        return os.path.join(out_dir, safe_name(title) + '.mp4')

    def _find_existing(self, out_dir, title):
        expect = self._expected_path(out_dir, title)
        if os.path.exists(expect) and os.path.getsize(expect) > 1024:
            return expect
        sn = safe_name(title)
        try:
            files = os.listdir(out_dir)
        except Exception:
            return None
        for f in files:
            if f.lower().endswith('.mp4') and (sn in f or f.startswith(sn[:40])):
                p = os.path.join(out_dir, f)
                try:
                    if os.path.getsize(p) > 1024:
                        return p
                except Exception:
                    continue
        return None

    def _download_worker(self, selected, out_dir, want_audio, duration, skip_exist):
        try:
            ffmpeg = find_ffmpeg()
            if not ffmpeg:
                self._log('未找到 ffmpeg\n')
                return
            os.makedirs(out_dir, exist_ok=True)

            pending = list(selected)
            pending_ids = {i for i, _ in pending}
            ok_n = fail_n = skip_n = 0
            done_n = 0
            pool = None

            while pending or self._dl_queue:
                if self.cancelled:
                    while self._dl_queue:
                        qi = self._dl_queue.pop(0)
                        if 0 <= qi < len(self.rows):
                            self._set_row_status(qi, '已取消', '#999')
                            self._set_row_controls(qi, 'cancelled')
                    for row_idx, r in pending:
                        if r.get('ui_state') == 'waiting':
                            self._set_row_status(row_idx, '已取消', '#999')
                            self._set_row_controls(row_idx, 'cancelled')
                    pending.clear()
                    break

                while self._dl_queue:
                    qi = self._dl_queue.pop(0)
                    if qi in pending_ids:
                        continue
                    if 0 <= qi < len(self.rows):
                        pending.append((qi, self.rows[qi]))
                        pending_ids.add(qi)

                if not pending:
                    break

                row_idx, r = pending.pop(0)
                pending_ids.discard(row_idx)

                if r.get('cancelled'):
                    self._set_row_status(row_idx, '已取消', '#999')
                    self._set_row_controls(row_idx, 'cancelled')
                    continue

                total_hint = done_n + 1 + len(pending) + len(self._dl_queue)
                self.current_row_idx = row_idx
                self.paused = False
                r['paused'] = False
                self._set_progress(done_n, max(total_hint, 1), f'{done_n}/{total_hint}')
                self._status(f'({done_n + 1}) 下载中: {r["title"][:40]}')
                self._log(f'\n===== [{done_n + 1}] {r["title"]} =====\n')
                self._set_row_controls(row_idx, 'running')
                self.q.put(('global_dl_btns', 'running'))

                if skip_exist:
                    exist = self._find_existing(out_dir, r['title'])
                    if exist:
                        self._log(f'已存在,跳过: {exist}\n')
                        self._set_row_status(row_idx, '已存在(跳过)', '#888')
                        self._set_row_controls(row_idx, 'skipped')
                        skip_n += 1
                        done_n += 1
                        continue

                url, title = r['url'], r['title']
                is_m3u8, referer = r.get('is_m3u8'), r.get('referer')
                is_episode = r.get('is_episode')

                if is_episode:
                    self._set_row_status(row_idx, '嗅探中', '#0066cc')
                    if pool is None:
                        pool = BrowserPool(log_fn=self._log)
                    mp4 = self._download_episode(r, out_dir, ffmpeg, row_idx, pool)
                elif is_m3u8:
                    self._set_row_status(row_idx, '下载中', '#0066cc')
                    mp4 = self._download_m3u8(url, title, referer, out_dir, ffmpeg, row_idx)
                else:
                    self._set_row_status(row_idx, '下载中', '#0066cc')
                    mp4 = self._download_regular(url, out_dir, ffmpeg, row_idx)

                if mp4 == 'CANCELLED' or r.get('cancelled'):
                    self._set_row_status(row_idx, '已取消', '#999')
                    self._set_row_controls(row_idx, 'cancelled')
                    done_n += 1
                    continue

                if mp4:
                    ok_n += 1
                    if want_audio:
                        self._status(f'提取音频: {title[:40]}')
                        self._set_row_status(row_idx, '提取音频中', '#0066cc')
                        mp3 = self._extract_audio(mp4, ffmpeg, duration)
                        if mp3:
                            self._log(f'音频已保存: {mp3}\n')
                    self._set_row_status(row_idx, '已完成', '#00aa00')
                    self._set_row_controls(row_idx, 'done')
                else:
                    fail_n += 1
                    self._set_row_status(row_idx, '失败', '#cc0000')
                    self._set_row_controls(row_idx, 'failed')
                done_n += 1
                left = len(pending) + len(self._dl_queue)
                self._set_progress(done_n, max(done_n + left, 1), f'{done_n}/{done_n + left}')

            if pool:
                try:
                    pool.close()
                except Exception:
                    pass
            if self.cancelled:
                self._status('已取消')
                self._log('\n已取消下载。\n')
            else:
                summary = f'完成:成功 {ok_n},失败 {fail_n},跳过 {skip_n}'
                self._status(summary)
                self._log(f'\n全部完成。{summary}\n')
                self._set_progress(done_n, max(done_n, 1), '完成')
        except Exception as e:
            self._log(f'下载出错: {e}\n')
            self._status('下载出错')
        finally:
            self.current_proc = None
            self.current_row_idx = None
            self.paused = False
            self.cancelled = False
            self._dl_active = False
            self._dl_queue = []
            self.q.put(('done', None))

    def _download_regular(self, url, out_dir, ffmpeg, row_idx=None):
        headers = {'Referer': 'https://www.bilibili.com/'} if (
            'bilibili' in url or 'b23.tv' in url) else None
        options = {
            'ffmpeg_location': ffmpeg,
            'retries': 5,
            'fragment_retries': 5,
            'format': 'bv*+ba/b',
            'merge_output_format': 'mp4',
            'outtmpl': os.path.join(out_dir, '%(title)s.%(ext)s'),
        }
        if headers:
            options['http_headers'] = headers
        return self._run_download(url, options, out_dir, row_idx)

    def _download_m3u8(self, url, title, referer, out_dir, ffmpeg, row_idx=None):
        headers = {'User-Agent': UA}
        if referer:
            headers['Referer'] = referer
            # 部分 CDN 还校验 Origin
            try:
                origin_match = re.match(r'(https?://[^/]+)', referer)
                if origin_match:
                    headers['Origin'] = origin_match.group(1)
            except Exception:
                pass
        options = {
            'ffmpeg_location': ffmpeg,
            'retries': 5,
            'fragment_retries': 5,
            'format': 'bv*+ba/b',
            'merge_output_format': 'mp4',
            'concurrent_fragment_downloads': 8,
            'outtmpl': os.path.join(out_dir, safe_name(title) + '.%(ext)s'),
            'http_headers': headers,
        }
        return self._run_download(url, options, out_dir, row_idx)

    def _download_episode(self, r, out_dir, ffmpeg, row_idx=None, pool=None):
        """下载剧集条目:先嗅探该集的 m3u8,再下载。"""
        url = r['url']
        self._log('嗅探该集视频源...\n')
        own = pool is None
        if own:
            pool = BrowserPool(log_fn=self._log)
        try:
            profile = self.config.find_profile(url)
            _title, streams, _ = sniff_page(
                url, pool, profile,
                collect_episodes=False,
                should_cancel=lambda: self.extract_cancelled or self.cancelled,
                log=self._log)
        finally:
            if own:
                pool.close()
        stream_url = first_stream_url(streams)
        if not stream_url:
            self._log('嗅探视频源失败。\n')
            return None
        return self._download_m3u8(stream_url, r['title'], url, out_dir, ffmpeg, row_idx)

    def _run_download(self, url, options, out_dir, row_idx=None):
        """执行下载任务，支持暂停、取消和断点续传。"""
        row = self.rows[row_idx] if row_idx is not None and 0 <= row_idx < len(self.rows) else None
        while True:
            if self.cancelled or (row and row.get('cancelled')):
                return 'CANCELLED'
            self._wait_resume(row)
            if self.cancelled or (row and row.get('cancelled')):
                return 'CANCELLED'

            before = {f for f in os.listdir(out_dir) if f.lower().endswith(('.mp4', '.mkv', '.webm'))}
            before_mtime = {f: os.path.getmtime(os.path.join(out_dir, f)) for f in before}

            def should_cancel():
                return self.cancelled or bool(row and row.get('cancelled'))

            def should_pause():
                return self.paused or bool(row and row.get('paused'))

            def on_progress(status):
                if status.get('status') != 'downloading':
                    return
                downloaded = status.get('downloaded_bytes') or 0
                total = status.get('total_bytes') or status.get('total_bytes_estimate')
                pct = f'{downloaded * 100 / total:.1f}' if total else '?'
                speed = status.get('speed')
                speed_text = f'{fmt_bytes(speed)}/s' if speed else '速度计算中'
                eta = status.get('eta')
                eta_text = f' · 剩余 {fmt_duration(eta)}' if eta is not None else ''
                total_text = f' / {fmt_bytes(total)}' if total else ''
                self._status(
                    f'下载中 {pct}% · {fmt_bytes(downloaded)}{total_text} · '
                    f'{speed_text}{eta_text}')
                if row_idx is not None:
                    self._set_row_status(
                        row_idx, f'下载中 {pct}% · {speed_text}', '#0066cc')

            try:
                download_video(
                    url, options, should_cancel, should_pause, on_progress, self._log)
            except DownloadCancelled:
                return 'CANCELLED'
            except DownloadPaused:
                self._log('已暂停，当前视频保留进度（断点续传）。\n')
                continue
            except Exception as e:
                if should_cancel():
                    return 'CANCELLED'
                self._log(f'下载失败: {e}\n')
                return None

            after_files = [f for f in os.listdir(out_dir)
                           if f.lower().endswith(('.mp4', '.mkv', '.webm'))]
            candidates = []
            for filename in after_files:
                output = os.path.join(out_dir, filename)
                if filename not in before:
                    candidates.append(output)
                elif os.path.getmtime(output) > before_mtime.get(filename, 0) + 0.5:
                    candidates.append(output)
            if candidates:
                candidates.sort(key=lambda output: os.path.getmtime(output), reverse=True)
                mp4 = candidates[0]
                self._log(f'视频已保存: {mp4}\n')
                return mp4
            self._log('下载完成，但未找到新增的视频文件。\n')
            return None

    def _extract_audio(self, mp4, ffmpeg, duration):
        suffix = f'_前{duration}秒' if duration else ''
        base, ext = os.path.splitext(mp4)
        mp3 = base + suffix + '.mp3'
        cmd = [ffmpeg, '-y', '-loglevel', 'error', '-i', mp4,
               '-vn', '-c:a', 'libmp3lame', '-b:a', '192k']
        if duration:
            cmd += ['-t', str(duration)]
        cmd += [mp3]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
        if r.returncode == 0 and os.path.exists(mp3):
            return mp3
        self._log('音频提取失败: ' + (r.stderr or '')[-300:] + '\n')
        return None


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
