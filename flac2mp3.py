#!/usr/bin/env python3
"""
FLAC to MP3 Converter (prototype v7)
- Drag & drop FLAC files / folders (or use the Add button)
- Batch convert to MP3, preserving tags (incl. furigana/sort) and cover art
- Output folder keeps the original folder structure
- Skip already-converted files, parallel conversion, VBR, saved settings
Requires: ffmpeg (brew install ffmpeg)
Optional: tkinterdnd2 (drag & drop), mutagen (furigana/sort tags)
"""
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

# label -> ffmpeg args for the audio encoder
ENCODINGS = {
    "320 kbps": ["-b:a", "320k"],
    "256 kbps": ["-b:a", "256k"],
    "192 kbps": ["-b:a", "192k"],
    "160 kbps": ["-b:a", "160k"],
    "128 kbps": ["-b:a", "128k"],
    "VBR V0 (最高音質)": ["-q:a", "0"],
    "VBR V2 (高音質)": ["-q:a", "2"],
}

# FLAC (Vorbis comment) keys that hold furigana / sort readings,
# mapped to the ID3 frames tag editors and iTunes actually read.
SORT_TAG_MAP = {
    "TSOT": ("titlesort", "title_kana", "titlekana", "sort_title"),
    "TSOP": ("artistsort", "artist_kana", "artistkana", "sort_artist"),
    "TSOA": ("albumsort", "album_kana", "albumkana", "sort_album"),
    "TSO2": ("albumartistsort", "album_artist_kana", "sort_album_artist"),
    "TSOC": ("composersort", "composer_kana", "sort_composer"),
}

STATUS_WAIT = "未処理"
STATUS_RUN = "処理中"
STATUS_DONE = "完了"
STATUS_SKIP = "スキップ"
STATUS_ERROR = "エラー"


def settings_path():
    base = Path.home() / "Library" / "Application Support" / "flac2mp3"
    if not (Path.home() / "Library").exists():
        base = Path.home() / ".config" / "flac2mp3"
    return base / "settings.json"


def load_settings():
    try:
        return json.loads(settings_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(data):
    try:
        path = settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    except Exception:
        pass


def find_ffmpeg():
    # Bundled binary when packaged with PyInstaller
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "ffmpeg"
        if bundled.exists():
            return str(bundled)
    path = shutil.which("ffmpeg")
    if path:
        return path
    for cand in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.path.exists(cand):
            return cand
    return None


SUPPORTED_EXTS = {".flac", ".wav", ".m4a"}


def collect_flac(paths):
    """Return list of (audio_path, relative_path) preserving folder structure.

    Accepts FLAC, WAV and ALAC (.m4a).
    """
    items = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and f.suffix.lower() in SUPPORTED_EXTS:
                    items.append((f, f.relative_to(p.parent)))
        elif p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
            items.append((p, Path(p.name)))
    return items


def read_mp4_tags(path):
    """Normalize ALAC (.m4a) iTunes-style tags to the FLAC key names."""
    from mutagen.mp4 import MP4

    mp4 = MP4(str(path))
    if not mp4.tags:
        return {}
    raw = mp4.tags
    tags = {}
    sort_keys = {
        "sonm": "titlesort", "soar": "artistsort", "soal": "albumsort",
        "soaa": "albumartistsort", "soco": "composersort",
    }
    for atom, key in sort_keys.items():
        if raw.get(atom):
            tags[key] = [str(raw[atom][0])]
    if raw.get("trkn"):
        number, total = raw["trkn"][0]
        tags["tracknumber"] = [str(number)]
        if total:
            tags["tracktotal"] = [str(total)]
    if raw.get("disk"):
        number, total = raw["disk"][0]
        tags["discnumber"] = [str(number)]
        if total:
            tags["disctotal"] = [str(total)]
    for atom in ("----:com.apple.iTunes:ISRC", "isrc"):
        if raw.get(atom):
            value = raw[atom][0]
            tags["isrc"] = [value.decode("utf-8", "ignore")
                            if isinstance(value, bytes) else str(value)]
            break
    return tags


def apply_sort_tags(flac_path, mp3_path):
    """Write furigana/sort readings as proper ID3 frames (TSOT etc.).

    ffmpeg copies unknown Vorbis fields as TXXX custom frames, which tag
    editors don't show as furigana. mutagen writes the real frames.
    Also fixes track/disc totals (TRCK "n/total", TPOS "d/total")
    and ISRC (TSRC), which ffmpeg drops into TXXX as well.
    Returns True if mutagen was available.
    """
    try:
        from mutagen.flac import FLAC
        from mutagen.id3 import ID3, TPOS, TRCK, TSO2, TSOA, TSOC, TSOP, TSOT, TSRC
    except ImportError:
        return False
    frame_classes = {"TSOT": TSOT, "TSOP": TSOP, "TSOA": TSOA,
                     "TSO2": TSO2, "TSOC": TSOC}
    try:
        ext = Path(flac_path).suffix.lower()
        if ext == ".m4a":
            tags = read_mp4_tags(flac_path)
        elif ext == ".flac":
            flac = FLAC(str(flac_path))
            if not flac.tags:
                return True
            tags = {k.lower(): v for k, v in flac.tags.items()}
        else:
            return True  # WAV rarely carries sort tags; ffmpeg handles the rest
        if not tags:
            return True
        id3 = ID3(str(mp3_path))
        changed = False
        for frame_id, keys in SORT_TAG_MAP.items():
            for key in keys:
                values = tags.get(key)
                if values:
                    id3.add(frame_classes[frame_id](encoding=3, text=values[0]))
                    changed = True
                    break

        def combined(number_keys, total_keys):
            number = next((tags[k][0] for k in number_keys if tags.get(k)), None)
            if not number:
                return None
            if "/" in number:
                return number
            total = next((tags[k][0] for k in total_keys if tags.get(k)), None)
            return f"{number}/{total}" if total else number

        track = combined(("tracknumber",), ("tracktotal", "totaltracks"))
        if track:
            id3.add(TRCK(encoding=3, text=track))
            changed = True
        disc = combined(("discnumber",), ("disctotal", "totaldiscs"))
        if disc:
            id3.add(TPOS(encoding=3, text=disc))
            changed = True
        if tags.get("isrc"):
            id3.add(TSRC(encoding=3, text=tags["isrc"][0]))
            changed = True

        if changed:
            id3.save(str(mp3_path), v2_version=3)
    except Exception:
        pass  # never fail the conversion over sort tags
    return True


def convert_one(ffmpeg, src, dst, encoding_args):
    dst.parent.mkdir(parents=True, exist_ok=True)
    base = [ffmpeg, "-y", "-v", "error", "-i", str(src)]
    tail = ["-c:a", "libmp3lame", *encoding_args,
            "-id3v2_version", "3", "-map_metadata", "0", str(dst)]
    # Re-encode cover art as plain JPEG instead of copying it: some
    # source covers carry EXIF/Photoshop metadata that Apple Music
    # refuses to display. Clearing the stream title keeps the APIC
    # description empty, and comment="Cover (front)" makes ffmpeg
    # write picture type 3 (front cover).
    cmd = base + ["-map", "0:a", "-map", "0:v?",
                  "-c:v", "mjpeg", "-q:v", "2",
                  "-metadata:s:v", "title=",
                  "-metadata:s:v", "comment=Cover (front)",
                  "-disposition:v", "attached_pic"] + tail
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        # Retry without cover art (some FLACs have incompatible pictures)
        cmd = base + ["-map", "0:a", "-vn"] + tail
        result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode == 0:
        apply_sort_tags(src, dst)
    return result.returncode == 0, result.stderr.strip()


def notify_done(message):
    """macOS notification + sound; harmless elsewhere."""
    try:
        subprocess.run(
            ["osascript", "-e",
             f'display notification "{message}" with title "FLAC2MP3"'],
            capture_output=True, timeout=5)
        subprocess.run(
            ["afplay", "/System/Library/Sounds/Glass.aiff"],
            capture_output=True, timeout=5)
    except Exception:
        pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("FLAC2MP3")
        self.geometry("680x560")
        self.minsize(560, 460)
        self.items = []          # dicts: src, rel, status, error, row
        self.ui_queue = queue.Queue()
        self.settings = load_settings()

        self.ffmpeg = find_ffmpeg()
        if not self.ffmpeg:
            messagebox.showerror(
                "ffmpeg が見つかりません",
                "ffmpeg が必要です。ターミナルで次を実行してください:\n\nbrew install ffmpeg",
            )

        frame = ttk.LabelFrame(
            self, text="変換するファイル（FLAC / WAV / ALAC、ドロップまたは「追加」）")
        frame.pack(fill="both", expand=True, padx=12, pady=(12, 6))

        self.tree = ttk.Treeview(frame, columns=("status", "file"),
                                 show="headings", selectmode="extended")
        self.tree.heading("status", text="状態")
        self.tree.heading("file", text="ファイル")
        self.tree.column("status", width=80, stretch=False, anchor="center")
        self.tree.column("file", width=520)
        scrollbar = ttk.Scrollbar(frame, orient="vertical",
                                  command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        scrollbar.pack(side="right", fill="y", padx=(0, 8), pady=8)
        self.tree.bind("<Double-1>", self.show_error_detail)
        self.tree.bind("<MouseWheel>", self.on_mousewheel)

        btn_row = ttk.Frame(self)
        btn_row.pack(fill="x", padx=12, pady=2)
        self.add_btn = ttk.Button(btn_row, text="追加", command=self.add_menu)
        self.add_btn.pack(side="left")
        ttk.Button(btn_row, text="選択を削除",
                   command=self.remove_selected).pack(side="left", padx=6)
        ttk.Button(btn_row, text="クリア", command=self.clear).pack(side="right")

        opt = ttk.Frame(self)
        opt.pack(fill="x", padx=12, pady=6)
        ttk.Label(opt, text="音質:").pack(side="left")
        self.encoding = tk.StringVar(
            value=self.settings.get("encoding", "320 kbps"))
        if self.encoding.get() not in ENCODINGS:
            self.encoding.set("320 kbps")
        ttk.Combobox(opt, textvariable=self.encoding,
                     values=list(ENCODINGS), state="readonly",
                     width=16).pack(side="left", padx=6)
        self.skip_done = tk.BooleanVar(
            value=self.settings.get("skip_done", True))
        ttk.Checkbutton(opt, text="変換済みをスキップ",
                        variable=self.skip_done).pack(side="left", padx=10)
        ttk.Label(opt, text="同時変換数:").pack(side="left")
        self.workers = tk.IntVar(
            value=min(8, max(1, self.settings.get("workers", 4))))
        ttk.Spinbox(opt, from_=1, to=8, textvariable=self.workers,
                    width=4).pack(side="left", padx=6)

        out_row = ttk.Frame(self)
        out_row.pack(fill="x", padx=12, pady=6)
        ttk.Label(out_row, text="出力先:").pack(side="left")
        self.outdir = tk.StringVar(
            value=self.settings.get("outdir", str(Path.home() / "Music" / "MP3")))
        ttk.Entry(out_row, textvariable=self.outdir).pack(
            side="left", fill="x", expand=True, padx=6)
        ttk.Button(out_row, text="選択", command=self.choose_outdir).pack(side="left")

        self.convert_btn = ttk.Button(self, text="変換する",
                                      command=self.start_convert)
        self.convert_btn.pack(pady=(6, 4))
        self.progress = ttk.Progressbar(self, mode="determinate", maximum=100)
        self.progress.pack(fill="x", padx=12)
        self.status = tk.StringVar(value="待機中")
        ttk.Label(self, textvariable=self.status).pack(pady=(4, 12))

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self.poll_queue)
        self.setup_menu()

    def setup_menu(self):
        menubar = tk.Menu(self)
        app_menu = tk.Menu(menubar, name="apple", tearoff=0)
        app_menu.add_command(label="FLAC2MP3 について", command=self.show_about)
        app_menu.add_separator()
        menubar.add_cascade(menu=app_menu)
        self.config(menu=menubar)

    def show_about(self):
        messagebox.showinfo(
            "FLAC2MP3 について",
            "FLAC2MP3 1.0.1\n\n"
            "FLAC / WAV / ALAC を、タグとジャケットを保ったまま\n"
            "MP3に変換するシンプルなアプリです。",
        )

    # --- settings ---
    def persist_settings(self):
        save_settings({
            "encoding": self.encoding.get(),
            "outdir": self.outdir.get(),
            "skip_done": self.skip_done.get(),
            "workers": self.workers.get(),
        })

    def on_close(self):
        self.persist_settings()
        self.destroy()

    # --- list management ---
    def add_paths(self, paths):
        existing = {str(it["src"]) for it in self.items}
        added = 0
        for src, rel in collect_flac(paths):
            if str(src) in existing:
                continue
            row = self.tree.insert("", "end", values=(STATUS_WAIT, str(rel)))
            self.items.append({"src": src, "rel": rel,
                               "status": STATUS_WAIT, "error": "", "row": row})
            existing.add(str(src))
            added += 1
        if added:
            self.status.set(f"{len(self.items)} 件のファイル")

    def add_menu(self):
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="ファイルを選択…", command=self.add_files)
        menu.add_command(label="フォルダを選択…", command=self.add_folder)
        x = self.add_btn.winfo_rootx()
        y = self.add_btn.winfo_rooty() + self.add_btn.winfo_height()
        menu.tk_popup(x, y)

    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="音声ファイルを選択",
            filetypes=[("音声ファイル", "*.flac *.wav *.m4a"),
                       ("すべてのファイル", "*.*")],
        )
        self.add_paths(list(paths))

    def add_folder(self):
        path = filedialog.askdirectory(title="フォルダを選択")
        if path:
            self.add_paths([path])

    def remove_selected(self):
        rows = set(self.tree.selection())
        for row in rows:
            self.tree.delete(row)
        self.items = [it for it in self.items if it["row"] not in rows]

    def clear(self):
        self.items.clear()
        self.tree.delete(*self.tree.get_children())
        self.progress["value"] = 0
        self.status.set("待機中")

    def choose_outdir(self):
        path = filedialog.askdirectory(title="出力先フォルダを選択")
        if path:
            self.outdir.set(path)

    def on_mousewheel(self, event):
        # macOS Tk's default wheel handling scrolls in uneven steps;
        # normalize to a fixed number of rows per notch.
        if event.delta:
            step = -3 if event.delta > 0 else 3
            self.tree.yview_scroll(step, "units")
        return "break"

    def show_error_detail(self, _event):
        selection = self.tree.selection()
        if not selection:
            return
        for it in self.items:
            if it["row"] == selection[0] and it["status"] == STATUS_ERROR:
                messagebox.showerror(
                    "変換エラー",
                    f"{it['rel']}\n\n{it['error'] or '詳細不明'}")
                return

    # --- conversion ---
    def start_convert(self):
        if not self.ffmpeg:
            messagebox.showerror(
                "エラー",
                "ffmpeg が見つかりません。brew install ffmpeg を実行してください。")
            return
        if not self.items:
            messagebox.showinfo("お知らせ", "変換するファイルがありません。")
            return
        self.persist_settings()
        outdir = Path(self.outdir.get()).expanduser()
        encoding_args = ENCODINGS[self.encoding.get()]
        skip = self.skip_done.get()
        workers = max(1, self.workers.get())
        for it in self.items:
            it["status"] = STATUS_WAIT
            it["error"] = ""
            self.tree.set(it["row"], "status", STATUS_WAIT)
        self.convert_btn.config(state="disabled")
        self.progress["value"] = 0
        self.status.set("変換中…")
        threading.Thread(
            target=self.convert_all,
            args=(outdir, encoding_args, skip, workers),
            daemon=True,
        ).start()

    def convert_all(self, outdir, encoding_args, skip, workers):
        total = len(self.items)
        done = 0
        counts = {STATUS_DONE: 0, STATUS_SKIP: 0, STATUS_ERROR: 0}
        lock = threading.Lock()

        def work(it):
            nonlocal done
            dst = outdir / it["rel"].with_suffix(".mp3")
            if skip and dst.exists() and \
                    dst.stat().st_mtime >= it["src"].stat().st_mtime:
                status, error = STATUS_SKIP, ""
            else:
                self.ui_queue.put(("status", it, STATUS_RUN, ""))
                ok, err = convert_one(self.ffmpeg, it["src"], dst, encoding_args)
                status = STATUS_DONE if ok else STATUS_ERROR
                error = err
            with lock:
                done += 1
                counts[status] += 1
                percent = round(done / total * 100)
            self.ui_queue.put(("status", it, status, error))
            self.ui_queue.put(("progress", percent, done, total))

        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(work, self.items))
        finally:
            msg = (f"完了: {counts[STATUS_DONE]} 件成功"
                   f" / {counts[STATUS_SKIP]} 件スキップ"
                   f" / {counts[STATUS_ERROR]} 件失敗")
            self.ui_queue.put(("finished", msg))

    def poll_queue(self):
        try:
            while True:
                event = self.ui_queue.get_nowait()
                kind = event[0]
                if kind == "status":
                    _, it, status, error = event
                    it["status"] = status
                    it["error"] = error
                    self.tree.set(it["row"], "status", status)
                elif kind == "progress":
                    _, percent, done, total = event
                    self.progress["value"] = percent
                    self.status.set(f"変換中 {done}/{total}（{percent}%）")
                elif kind == "finished":
                    msg = event[1]
                    self.status.set(msg)
                    self.progress["value"] = 100
                    self.convert_btn.config(state="normal")
                    threading.Thread(target=notify_done, args=(msg,),
                                     daemon=True).start()
                    errors = [it for it in self.items
                              if it["status"] == STATUS_ERROR]
                    if errors:
                        detail = "\n".join(
                            f"- {it['rel']}" for it in errors[:10])
                        messagebox.showwarning(
                            "変換に失敗したファイル",
                            detail + "\n\n行をダブルクリックすると詳細が見られます。")
        except queue.Empty:
            pass
        self.after(100, self.poll_queue)


def main():
    try:
        from tkinterdnd2 import DND_FILES, TkinterDnD

        class DnDApp(App, TkinterDnD.Tk):
            pass

        app = DnDApp()

        def on_drop(event):
            paths = app.tk.splitlist(event.data)
            app.add_paths(list(paths))

        app.tree.drop_target_register(DND_FILES)
        app.tree.dnd_bind("<<Drop>>", on_drop)
    except ImportError:
        app = App()
        app.status.set("待機中（ドラッグ＆ドロップには tkinterdnd2 が必要です）")
    app.mainloop()


if __name__ == "__main__":
    main()
