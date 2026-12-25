import os
import sys
import time
import queue
import shutil
import sqlite3
import hashlib
import threading
import datetime
import ctypes
from ctypes import wintypes
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

APP_TITLE = "Akıllı Disk & Klasör Boyut Yöneticisi"
SESSIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tarama_kayitlari")


# ==============================================================================
# YARDIMCI FONKSİYONLAR
# ==============================================================================

def format_size(size_bytes: int) -> str:
    if size_bytes is None or size_bytes < 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    val = float(size_bytes)
    for u in units:
        if val < 1024.0 or u == units[-1]:
            if u == "B":
                return f"{int(val)} B"
            return f"{val:.2f} {u}"
        val /= 1024.0
    return f"{size_bytes} B"


def norm_path(path: str) -> str:
    p = os.path.abspath(os.path.normpath(path))
    return p


def is_subpath(child_path: str, parent_path: str) -> bool:
    c = os.path.normcase(norm_path(child_path))
    p = os.path.normcase(norm_path(parent_path))
    if c == p:
        return True
    if not p.endswith(os.sep):
        p += os.sep
    return c.startswith(p)


def get_available_drives() -> list[str]:
    drives = []
    if sys.platform.startswith("win"):
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if bitmask & (1 << i):
                letter = chr(65 + i)
                drives.append(f"{letter}:\\")
    else:
        drives.append("/")
        for base in ("/mnt", "/media"):
            if os.path.isdir(base):
                try:
                    for entry in os.scandir(base):
                        if entry.is_dir():
                            drives.append(entry.path)
                except OSError:
                    pass
    return drives


def _win_send_to_recycle_bin(path: str) -> bool:
    """Windows üzerinde harici paket olmadan Geri Dönüşüm Kutusuna gönderir."""
    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", wintypes.LPVOID),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_ALLOWUNDO = 0x0040
    FOF_NOCONFIRMATION = 0x0010
    FOF_SILENT = 0x0004
    FOF_NOERRORUI = 0x0400

    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = norm_path(path) + "\0\0"
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    op.fAnyOperationsAborted = False
    op.hNameMappings = None
    op.lpszProgressTitle = None

    res = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return res == 0 and not op.fAnyOperationsAborted and not os.path.exists(path)


def safe_delete_path(path: str, use_trash: bool = True) -> tuple[bool, str]:
    if not os.path.exists(path):
        return True, "Dosya zaten diskte yoktu (kayıt temizlendi)."
    try:
        if use_trash:
            try:
                import send2trash
                send2trash.send2trash(norm_path(path))
                return True, "Çöp kutusuna taşındı."
            except ImportError:
                if sys.platform.startswith("win"):
                    if _win_send_to_recycle_bin(path):
                        return True, "Geri Dönüşüm Kutusuna taşındı."
                    return False, "Geri Dönüşüm Kutusuna taşınamadı."
                else:
                    return False, "Linux/macOS'ta çöp kutusu için 'send2trash' paketi gerekir veya 'Kalıcı Sil' seçilebilir."
        else:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
            return True, "Kalıcı olarak silindi."
    except Exception as e:
        return False, str(e)


def open_in_file_manager(path: str):
    p = norm_path(path)
    if not os.path.exists(p):
        p = os.path.dirname(p)
    if not os.path.exists(p):
        return
    try:
        if sys.platform.startswith("win"):
            if os.path.isfile(p):
                os.system(f'explorer /select,"{p}"')
            else:
                os.startfile(p)
        elif sys.platform == "darwin":
            os.system(f'open "{p}"')
        else:
            target = p if os.path.isdir(p) else os.path.dirname(p)
            os.system(f'xdg-open "{target}"')
    except Exception:
        pass


# ==============================================================================
# VERİTABANI KATMANI (SQLite + WAL)
# ==============================================================================

class ScanDatabase:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        return conn

    def init_schema(self):
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        with self.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );

                CREATE TABLE IF NOT EXISTS folders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    parent_id INTEGER,
                    path TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    own_size INTEGER DEFAULT 0,
                    total_size INTEGER DEFAULT 0,
                    file_count INTEGER DEFAULT 0,
                    dir_count INTEGER DEFAULT 0,
                    scanned INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    folder_id INTEGER NOT NULL,
                    path TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    ext TEXT DEFAULT '',
                    size INTEGER DEFAULT 0,
                    mtime REAL DEFAULT 0,
                    quick_hash TEXT,
                    full_hash TEXT
                );

                CREATE TABLE IF NOT EXISTS scan_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    folder_id INTEGER NOT NULL,
                    path TEXT UNIQUE NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_folders_parent ON folders(parent_id);
                CREATE INDEX IF NOT EXISTS idx_folders_total_size ON folders(total_size DESC);
                CREATE INDEX IF NOT EXISTS idx_files_folder ON files(folder_id);
                CREATE INDEX IF NOT EXISTS idx_files_size ON files(size DESC);
                CREATE INDEX IF NOT EXISTS idx_files_name ON files(name COLLATE NOCASE);
                CREATE INDEX IF NOT EXISTS idx_files_ext ON files(ext);
                CREATE INDEX IF NOT EXISTS idx_files_quick_hash ON files(quick_hash);
                CREATE INDEX IF NOT EXISTS idx_files_full_hash ON files(full_hash);
            """)

    def set_meta(self, key: str, value: str, conn: sqlite3.Connection = None):
        if conn is not None:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, str(value)))
        else:
            with self.connect() as c:
                c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, str(value)))
                c.commit()

    def get_meta_all(self) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
            return {r["key"]: r["value"] for r in rows}

    def initialize_new_scan(self, root_path: str, disk_type: str):
        root_path = norm_path(root_path)
        name = os.path.basename(root_path) or root_path
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.connect() as conn:
            conn.execute("DELETE FROM scan_queue")
            conn.execute("DELETE FROM files")
            conn.execute("DELETE FROM folders")
            conn.execute("DELETE FROM meta")

            cur = conn.execute(
                "INSERT INTO folders(parent_id, path, name, scanned) VALUES (NULL, ?, ?, 0)",
                (root_path, name)
            )
            root_id = cur.lastrowid
            conn.execute(
                "INSERT INTO scan_queue(folder_id, path) VALUES (?, ?)",
                (root_id, root_path)
            )
            self.set_meta("root_path", root_path, conn)
            self.set_meta("root_id", str(root_id), conn)
            self.set_meta("disk_type", disk_type, conn)
            self.set_meta("status", "paused", conn)
            self.set_meta("created_at", now, conn)
            self.set_meta("updated_at", now, conn)
            self.set_meta("scanned_folders", "0", conn)
            self.set_meta("scanned_files", "0", conn)
            self.set_meta("total_bytes", "0", conn)
            conn.commit()

    def recalculate_sizes(self):
        """Tüm klasörlerin toplam boyutunu, alt dosya ve alt klasör sayılarını alttan üste doğru hesaplar."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, parent_id, own_size, file_count FROM folders"
            ).fetchall()

            children_map: dict[int, list[int]] = {}
            node_data: dict[int, list[int]] = {}  # id -> [parent_id, own_size, file_count, total_size, total_files, total_dirs]

            for r in rows:
                fid = r["id"]
                pid = r["parent_id"]
                node_data[fid] = [pid, r["own_size"] or 0, r["file_count"] or 0, 0, 0, 0]
                if pid is not None:
                    children_map.setdefault(pid, []).append(fid)

            # BFS sırası çıkar, sonra tersten (yapraklardan köke) topla
            roots = [fid for fid, vals in node_data.items() if vals[0] is None]
            order = []
            stack = list(roots)
            while stack:
                curr = stack.pop(0) if len(stack) < 2000 else stack.pop()
                order.append(curr)
                for ch in children_map.get(curr, []):
                    stack.append(ch)

            # Eğer DFS kullanırsak post-order her zaman doğrudur:
            order = []
            dfs_stack = [(r, False) for r in roots]
            while dfs_stack:
                nid, visited = dfs_stack.pop()
                if visited:
                    order.append(nid)
                else:
                    dfs_stack.append((nid, True))
                    for ch in children_map.get(nid, []):
                        dfs_stack.append((ch, False))

            updates = []
            for fid in order:
                pid, own_sz, own_fc, _, _, _ = node_data[fid]
                tot_sz = own_sz
                tot_fc = own_fc
                tot_dc = 0
                for ch in children_map.get(fid, []):
                    ch_vals = node_data[ch]
                    tot_sz += ch_vals[3]
                    tot_fc += ch_vals[4]
                    tot_dc += 1 + ch_vals[5]
                node_data[fid][3] = tot_sz
                node_data[fid][4] = tot_fc
                node_data[fid][5] = tot_dc
                updates.append((tot_sz, tot_fc, tot_dc, fid))

            conn.executemany(
                "UPDATE folders SET total_size=?, file_count=?, dir_count=? WHERE id=?",
                updates
            )
            # Kök boyutunu meta'ya yaz
            root_total = sum(node_data[r][3] for r in roots) if roots else 0
            root_files = sum(node_data[r][4] for r in roots) if roots else 0
            self.set_meta("total_bytes", str(root_total), conn)
            self.set_meta("scanned_files", str(root_files), conn)
            self.set_meta("updated_at", datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), conn)
            conn.commit()

    def get_queue_count(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM scan_queue").fetchone()
            return row["cnt"] if row else 0

    def get_root_folder(self):
        with self.connect() as conn:
            return conn.execute("SELECT * FROM folders WHERE parent_id IS NULL LIMIT 1").fetchone()

    def get_folder_by_id(self, folder_id: int):
        with self.connect() as conn:
            return conn.execute("SELECT * FROM folders WHERE id=?", (folder_id,)).fetchone()

    def get_folder_by_path(self, path: str):
        with self.connect() as conn:
            return conn.execute("SELECT * FROM folders WHERE path=?", (norm_path(path),)).fetchone()

    def get_child_folders(self, parent_id: int, sort_col="total_size", desc=True, limit=5000):
        allowed = {"name": "name COLLATE NOCASE", "total_size": "total_size", "file_count": "file_count", "dir_count": "dir_count"}
        col = allowed.get(sort_col, "total_size")
        direction = "DESC" if desc else "ASC"
        with self.connect() as conn:
            return conn.execute(
                f"SELECT * FROM folders WHERE parent_id=? ORDER BY {col} {direction} LIMIT ?",
                (parent_id, limit)
            ).fetchall()

    def get_folder_files(self, folder_id: int, sort_col="size", desc=True, limit=5000):
        allowed = {"name": "name COLLATE NOCASE", "size": "size", "mtime": "mtime", "ext": "ext"}
        col = allowed.get(sort_col, "size")
        direction = "DESC" if desc else "ASC"
        with self.connect() as conn:
            return conn.execute(
                f"SELECT * FROM files WHERE folder_id=? ORDER BY {col} {direction} LIMIT ?",
                (folder_id, limit)
            ).fetchall()

    def get_top_files(self, limit=500, ext_filter="", min_bytes=0):
        with self.connect() as conn:
            sql = "SELECT * FROM files WHERE size >= ?"
            params: list = [min_bytes]
            if ext_filter:
                ext = ext_filter.strip().lower()
                if not ext.startswith("."):
                    ext = "." + ext
                sql += " AND ext = ?"
                params.append(ext)
            sql += " ORDER BY size DESC LIMIT ?"
            params.append(limit)
            return conn.execute(sql, params).fetchall()

    def get_top_folders(self, limit=500, exclude_root=True):
        with self.connect() as conn:
            if exclude_root:
                return conn.execute(
                    "SELECT * FROM folders WHERE parent_id IS NOT NULL ORDER BY total_size DESC LIMIT ?",
                    (limit,)
                ).fetchall()
            return conn.execute(
                "SELECT * FROM folders ORDER BY total_size DESC LIMIT ?",
                (limit,)
            ).fetchall()

    def search_items(self, query: str, target_type: str = "all", ext_filter: str = "", min_bytes: int = 0, limit: int = 1000):
        results = []
        q_like = f"%{query.strip()}%"
        with self.connect() as conn:
            if target_type in ("all", "folder"):
                f_rows = conn.execute(
                    """SELECT id, path, name, total_size AS size, file_count, 'Klasör' AS item_type, '' AS ext, 0 AS mtime
                       FROM folders
                       WHERE name LIKE ? AND total_size >= ?
                       ORDER BY total_size DESC LIMIT ?""",
                    (q_like, min_bytes, limit)
                ).fetchall()
                results.extend([dict(r) for r in f_rows])

            if target_type in ("all", "file"):
                sql = """SELECT id, folder_id, path, name, size, 0 AS file_count, 'Dosya' AS item_type, ext, mtime
                         FROM files
                         WHERE name LIKE ? AND size >= ?"""
                params: list = [q_like, min_bytes]
                if ext_filter.strip():
                    ext = ext_filter.strip().lower()
                    if not ext.startswith("."):
                        ext = "." + ext
                    sql += " AND ext = ?"
                    params.append(ext)
                sql += " ORDER BY size DESC LIMIT ?"
                params.append(limit)
                file_rows = conn.execute(sql, params).fetchall()
                results.extend([dict(r) for r in file_rows])

        results.sort(key=lambda x: x["size"], reverse=True)
        return results[:limit]

    def remove_file_record(self, file_id: int):
        with self.connect() as conn:
            conn.execute("DELETE FROM files WHERE id=?", (file_id,))
            conn.commit()

    def remove_folder_record_tree(self, folder_id: int):
        """Bir klasörü ve tüm alt klasör/dosya kayıtlarını veritabanından siler."""
        with self.connect() as conn:
            all_ids = []
            stack = [folder_id]
            while stack:
                curr = stack.pop()
                all_ids.append(curr)
                children = conn.execute("SELECT id FROM folders WHERE parent_id=?", (curr,)).fetchall()
                for c in children:
                    stack.append(c["id"])

            # Parça parça sil (SQLite parametre sınırı 999'a karşı güvenli)
            for i in range(0, len(all_ids), 400):
                chunk = all_ids[i:i + 400]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM files WHERE folder_id IN ({placeholders})", chunk)
                conn.execute(f"DELETE FROM scan_queue WHERE folder_id IN ({placeholders})", chunk)
                conn.execute(f"DELETE FROM folders WHERE id IN ({placeholders})", chunk)
            conn.commit()


# ==============================================================================
# ARKA PLAN TARAYICI (HDD DOSTU / SSD HIZLI + KALDIĞI YERDEN DEVAM)
# ==============================================================================

class ScannerWorker(threading.Thread):
    def __init__(self, db: ScanDatabase, disk_type: str, progress_queue: queue.Queue):
        super().__init__(daemon=True)
        self.db = db
        self.disk_type = disk_type  # "HDD" veya "SSD"
        self.progress_queue = progress_queue
        self.stop_event = threading.Event()
        self.errors_count = 0

    def stop(self):
        self.stop_event.set()

    def run(self):
        is_hdd = self.disk_type.upper().startswith("HDD")
        batch_limit = 60 if is_hdd else 350
        sleep_interval = 0.004 if is_hdd else 0.0

        conn = self.db.connect()
        try:
            meta = self.db.get_meta_all()
            scanned_folders = int(meta.get("scanned_folders", "0"))
            scanned_files = int(meta.get("scanned_files", "0"))
            self.db.set_meta("status", "scanning", conn)
            conn.commit()

            last_ui_time = time.time()

            while not self.stop_event.is_set():
                queue_rows = conn.execute(
                    "SELECT id, folder_id, path FROM scan_queue ORDER BY id ASC LIMIT ?",
                    (batch_limit,)
                ).fetchall()

                if not queue_rows:
                    # Tarama tamamlandı!
                    self.db.set_meta("status", "completed", conn)
                    self.db.set_meta("scanned_folders", str(scanned_folders), conn)
                    self.db.set_meta("scanned_files", str(scanned_files), conn)
                    conn.commit()
                    self.progress_queue.put(("recalculating", 0, 0, "Boyutlar hesaplanıyor..."))
                    self.db.recalculate_sizes()
                    self.progress_queue.put(("completed", scanned_folders, scanned_files, "Tarama tamamlandı!"))
                    return

                conn.execute("BEGIN")
                current_path_display = ""
                for qrow in queue_rows:
                    if self.stop_event.is_set():
                        break

                    qid = qrow["id"]
                    folder_id = qrow["folder_id"]
                    folder_path = qrow["path"]
                    current_path_display = folder_path

                    own_size = 0
                    file_count = 0
                    sub_dirs_to_insert = []
                    files_to_insert = []

                    try:
                        with os.scandir(folder_path) as it:
                            for entry in it:
                                if self.stop_event.is_set():
                                    break
                                try:
                                    # Sembolik bağlantıları ve junction noktalarını takip etme (sonsuz döngü koruması)
                                    if entry.is_symlink():
                                        continue
                                    if entry.is_dir(follow_symlinks=False):
                                        sub_dirs_to_insert.append((folder_id, entry.path, entry.name))
                                    elif entry.is_file(follow_symlinks=False):
                                        st = entry.stat(follow_symlinks=False)
                                        fsize = st.st_size
                                        mtime = st.st_mtime
                                        _, ext = os.path.splitext(entry.name)
                                        files_to_insert.append((
                                            folder_id,
                                            entry.path,
                                            entry.name,
                                            ext.lower(),
                                            fsize,
                                            mtime
                                        ))
                                        own_size += fsize
                                        file_count += 1
                                except (PermissionError, OSError):
                                    self.errors_count += 1
                    except (PermissionError, OSError):
                        self.errors_count += 1

                    # Eğer durdurma ortada geldiyse bu klasörü yarım bırakma, kuyruktan silme
                    if self.stop_event.is_set():
                        break

                    if files_to_insert:
                        conn.executemany(
                            "INSERT OR IGNORE INTO files(folder_id, path, name, ext, size, mtime) VALUES (?, ?, ?, ?, ?, ?)",
                            files_to_insert
                        )

                    for pid, dpath, dname in sub_dirs_to_insert:
                        conn.execute(
                            "INSERT OR IGNORE INTO folders(parent_id, path, name, scanned) VALUES (?, ?, ?, 0)",
                            (pid, dpath, dname)
                        )
                        row_f = conn.execute("SELECT id FROM folders WHERE path=?", (dpath,)).fetchone()
                        if row_f:
                            conn.execute(
                                "INSERT OR IGNORE INTO scan_queue(folder_id, path) VALUES (?, ?)",
                                (row_f["id"], dpath)
                            )

                    conn.execute(
                        "UPDATE folders SET own_size=?, file_count=?, scanned=1 WHERE id=?",
                        (own_size, file_count, folder_id)
                    )
                    conn.execute("DELETE FROM scan_queue WHERE id=?", (qid,))

                    scanned_folders += 1
                    scanned_files += file_count

                    if is_hdd and sleep_interval > 0:
                        time.sleep(sleep_interval)

                self.db.set_meta("scanned_folders", str(scanned_folders), conn)
                self.db.set_meta("scanned_files", str(scanned_files), conn)
                conn.commit()

                now = time.time()
                if now - last_ui_time >= 0.25:
                    last_ui_time = now
                    self.progress_queue.put(("progress", scanned_folders, scanned_files, current_path_display))

            # Kullanıcı duraklattı
            self.db.set_meta("status", "paused", conn)
            self.db.set_meta("scanned_folders", str(scanned_folders), conn)
            self.db.set_meta("scanned_files", str(scanned_files), conn)
            conn.commit()
            self.progress_queue.put(("recalculating", scanned_folders, scanned_files, "Şu ana kadarki boyutlar hesaplanıyor..."))
            self.db.recalculate_sizes()
            self.progress_queue.put(("paused", scanned_folders, scanned_files, "Tarama duraklatıldı (kaldığı yerden devam edilebilir)."))
        except Exception as exc:
            self.progress_queue.put(("error", 0, 0, str(exc)))
        finally:
            conn.close()


# ==============================================================================
# İKİZ DOSYA ANALİZ MOTORU (3 AŞAMALI - DİSK DOSTU)
# ==============================================================================

class DuplicateWorker(threading.Thread):
    def __init__(self, db: ScanDatabase, is_hdd: bool, min_size_bytes: int, progress_queue: queue.Queue):
        super().__init__(daemon=True)
        self.db = db
        self.is_hdd = is_hdd
        self.min_size_bytes = max(1, min_size_bytes)
        self.progress_queue = progress_queue
        self.stop_event = threading.Event()

    def stop(self):
        self.stop_event.set()

    @staticmethod
    def compute_quick_hash(path: str, file_size: int) -> str | None:
        chunk = 8192
        try:
            h = hashlib.blake2b(digest_size=16)
            h.update(str(file_size).encode("utf-8"))
            with open(path, "rb") as f:
                h.update(f.read(chunk))
                if file_size > chunk * 2:
                    f.seek(-chunk, os.SEEK_END)
                    h.update(f.read(chunk))
            return h.hexdigest()
        except OSError:
            return None

    def compute_full_hash(self, path: str) -> str | None:
        buf_size = 131072  # 128 KB sıralı okuma
        try:
            h = hashlib.blake2b(digest_size=32)
            with open(path, "rb") as f:
                while not self.stop_event.is_set():
                    data = f.read(buf_size)
                    if not data:
                        break
                    h.update(data)
            if self.stop_event.is_set():
                return None
            return h.hexdigest()
        except OSError:
            return None

    def run(self):
        conn = self.db.connect()
        try:
            # Aşama 1: Aynı boyuttaki dosyaları bul
            self.progress_queue.put(("dup_status", 0, 0, "1/3: Aynı boyuttaki aday dosyalar gruplanıyor..."))
            size_rows = conn.execute(
                """SELECT size FROM files
                   WHERE size >= ?
                   GROUP BY size HAVING COUNT(*) > 1""",
                (self.min_size_bytes,)
            ).fetchall()

            candidate_sizes = [r["size"] for r in size_rows]
            if not candidate_sizes:
                self.progress_queue.put(("dup_done", 0, 0, []))
                return

            # Aşama 2: Hızlı özet (Quick Hash)
            need_quick = []
            for i in range(0, len(candidate_sizes), 400):
                chunk_sizes = candidate_sizes[i:i + 400]
                ph = ",".join("?" for _ in chunk_sizes)
                rows = conn.execute(
                    f"SELECT id, path, size FROM files WHERE quick_hash IS NULL AND size IN ({ph})",
                    chunk_sizes
                ).fetchall()
                need_quick.extend(rows)

            total_q = len(need_quick)
            for idx, r in enumerate(need_quick):
                if self.stop_event.is_set():
                    conn.commit()
                    self.progress_queue.put(("dup_stopped", idx, total_q, "İkiz taraması durduruldu."))
                    return
                qh = self.compute_quick_hash(r["path"], r["size"])
                if qh:
                    conn.execute("UPDATE files SET quick_hash=? WHERE id=?", (qh, r["id"]))
                if idx % 50 == 0:
                    conn.commit()
                    self.progress_queue.put(("dup_status", idx + 1, total_q, f"2/3: Hızlı kontrol ({idx + 1}/{total_q}): {os.path.basename(r['path'])}"))
                    if self.is_hdd:
                        time.sleep(0.002)
            conn.commit()

            # Aşama 3: Quick Hash eşleşenler için tam içerik özeti (Full Hash)
            q_groups = conn.execute(
                """SELECT size, quick_hash FROM files
                   WHERE size >= ? AND quick_hash IS NOT NULL
                   GROUP BY size, quick_hash HAVING COUNT(*) > 1""",
                (self.min_size_bytes,)
            ).fetchall()

            need_full = []
            for g in q_groups:
                rows = conn.execute(
                    "SELECT id, path, size FROM files WHERE size=? AND quick_hash=? AND full_hash IS NULL",
                    (g["size"], g["quick_hash"])
                ).fetchall()
                need_full.extend(rows)

            total_f = len(need_full)
            for idx, r in enumerate(need_full):
                if self.stop_event.is_set():
                    conn.commit()
                    self.progress_queue.put(("dup_stopped", idx, total_f, "İkiz taraması durduruldu."))
                    return
                self.progress_queue.put(("dup_status", idx + 1, total_f, f"3/3: Tam doğrulama ({idx + 1}/{total_f}): {os.path.basename(r['path'])}"))
                fh = self.compute_full_hash(r["path"])
                if fh:
                    conn.execute("UPDATE files SET full_hash=? WHERE id=?", (fh, r["id"]))
                conn.commit()
                if self.is_hdd:
                    time.sleep(0.005)

            # Sonuçları topla
            dup_hashes = conn.execute(
                """SELECT full_hash, size, COUNT(*) AS cnt FROM files
                   WHERE size >= ? AND full_hash IS NOT NULL
                   GROUP BY full_hash, size HAVING COUNT(*) > 1
                   ORDER BY (size * (COUNT(*) - 1)) DESC""",
                (self.min_size_bytes,)
            ).fetchall()

            groups = []
            for dh in dup_hashes:
                files = conn.execute(
                    "SELECT id, folder_id, path, name, size, mtime FROM files WHERE full_hash=? AND size=? ORDER BY path ASC",
                    (dh["full_hash"], dh["size"])
                ).fetchall()
                # Gerçekten diskte hala var olanları tut
                existing_files = [dict(f) for f in files if os.path.exists(f["path"])]
                if len(existing_files) > 1:
                    groups.append({
                        "hash": dh["full_hash"],
                        "size": dh["size"],
                        "files": existing_files
                    })

            self.progress_queue.put(("dup_done", len(groups), len(groups), groups))
        except Exception as exc:
            self.progress_queue.put(("dup_error", 0, 0, str(exc)))
        finally:
            conn.close()


# ==============================================================================
# KAYITLI TARAMALAR PENCERESİ
# ==============================================================================

class SessionsDialog(tk.Toplevel):
    def __init__(self, parent, on_select_callback):
        super().__init__(parent)
        self.title("Kayıtlı Taramalar & Oturumlar")
        self.geometry("760x400")
        self.transient(parent)
        self.grab_set()
        self.on_select_callback = on_select_callback

        ttk.Label(
            self,
            text="Daha önce başlatılmış (yarım kalmış veya tamamlanmış) tarama kayıtları:",
            font=("Segoe UI", 10, "bold")
        ).pack(anchor="w", padx=12, pady=(10, 6))

        cols = ("dosya", "yol", "durum", "tip", "boyut", "guncelleme")
        self.tree = ttk.Treeview(self, columns=cols, show="headings", selectmode="browse")
        self.tree.heading("dosya", text="Kayıt Dosyası")
        self.tree.heading("yol", text="Taranan Yol")
        self.tree.heading("durum", text="Durum")
        self.tree.heading("tip", text="Disk")
        self.tree.heading("boyut", text="Toplam Boyut")
        self.tree.heading("guncelleme", text="Son Güncelleme")

        self.tree.column("dosya", width=150)
        self.tree.column("yol", width=190)
        self.tree.column("durum", width=120)
        self.tree.column("tip", width=60, anchor="center")
        self.tree.column("boyut", width=100, anchor="e")
        self.tree.column("guncelleme", width=130)

        self.tree.pack(fill="both", expand=True, padx=12, pady=4)
        self.tree.bind("<Double-1>", lambda e: self.load_selected())

        btn_frame = ttk.Frame(self)
        btn_frame.pack(fill="x", padx=12, pady=10)
        ttk.Button(btn_frame, text="Seçili Kaydı Aç / Devam Et", command=self.load_selected).pack(side="left", padx=(0, 8))
        ttk.Button(btn_frame, text="Kaydı Sil", command=self.delete_selected).pack(side="left")
        ttk.Button(btn_frame, text="Kapat", command=self.destroy).pack(side="right")

        self.db_paths = {}
        self.refresh_list()

    def refresh_list(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.db_paths.clear()

        if not os.path.isdir(SESSIONS_DIR):
            return

        files = sorted(
            [f for f in os.listdir(SESSIONS_DIR) if f.endswith(".db")],
            key=lambda x: os.path.getmtime(os.path.join(SESSIONS_DIR, x)),
            reverse=True
        )
        for fname in files:
            fpath = os.path.join(SESSIONS_DIR, fname)
            try:
                db = ScanDatabase(fpath)
                meta = db.get_meta_all()
                q_cnt = db.get_queue_count()
                status_raw = meta.get("status", "paused")
                if status_raw == "completed" and q_cnt == 0:
                    durum = "Tamamlandı"
                else:
                    durum = f"Yarım ({q_cnt} kuyruk)"
                row_id = self.tree.insert("", "end", values=(
                    fname,
                    meta.get("root_path", "-"),
                    durum,
                    meta.get("disk_type", "-"),
                    format_size(int(meta.get("total_bytes", "0"))),
                    meta.get("updated_at", "-")
                ))
                self.db_paths[row_id] = fpath
            except Exception:
                pass

    def load_selected(self):
        sel = self.tree.selection()
        if not sel:
            return
        db_path = self.db_paths.get(sel[0])
        if db_path:
            self.on_select_callback(db_path)
            self.destroy()

    def delete_selected(self):
        sel = self.tree.selection()
        if not sel:
            return
        db_path = self.db_paths.get(sel[0])
        if not db_path:
            return
        if messagebox.askyesno("Onay", f"Bu tarama kaydını silmek istiyor musunuz?\n(Diskteki dosyalarınıza dokunulmaz)\n\n{os.path.basename(db_path)}"):
            for ext in ("", "-wal", "-shm"):
                p = db_path + ext
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            self.refresh_list()


# ==============================================================================
# ANA ARAYÜZ UYGULAMASI
# ==============================================================================

class DiskManagerApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1260x780")
        self.root.minsize(1020, 640)

        os.makedirs(SESSIONS_DIR, exist_ok=True)

        self.db: ScanDatabase | None = None
        self.scanner_worker: ScannerWorker | None = None
        self.dup_worker: DuplicateWorker | None = None
        self.worker_queue: queue.Queue = queue.Queue()

        self.current_folder_id: int | None = None
        self.sort_state = {"explorer": ("size", True)}
        self.tree_node_to_folder_id: dict[str, int] = {}
        self.folder_id_to_tree_node: dict[int, str] = {}

        self.master_folders: list[str] = []  # Ana Klasörler (Korunanlar)
        self.dup_groups: list[dict] = []
        self.dup_tree_meta: dict[str, dict] = {}

        self._setup_styles()
        self._build_ui()
        self._auto_load_latest_session()
        self.root.after(150, self._poll_worker_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _setup_styles(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        bg = "#F4F6F9"
        fg = "#1E293B"
        accent = "#2563EB"
        self.root.configure(bg=bg)

        style.configure("TFrame", background=bg)
        style.configure("TLabelframe", background=bg, foreground=fg)
        style.configure("TLabelframe.Label", background=bg, foreground=fg, font=("Segoe UI", 9, "bold"))
        style.configure("TLabel", background=bg, foreground=fg, font=("Segoe UI", 9))
        style.configure("Header.TLabel", background=bg, foreground="#0F172A", font=("Segoe UI", 11, "bold"))
        style.configure("Status.TLabel", background="#E2E8F0", foreground="#0F172A", font=("Segoe UI", 9))
        style.configure("TButton", font=("Segoe UI", 9), padding=(8, 4))
        style.configure("Accent.TButton", font=("Segoe UI", 9, "bold"), padding=(10, 5))
        style.configure("Danger.TButton", font=("Segoe UI", 9, "bold"), foreground="#B91C1C", padding=(8, 4))
        style.configure("Treeview", rowheight=24, font=("Segoe UI", 9), fieldbackground="#FFFFFF", background="#FFFFFF")
        style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"), background="#E2E8F0", foreground="#0F172A")
        style.map("Treeview", background=[("selected", accent)], foreground=[("selected", "#FFFFFF")])

    def _build_ui(self):
        # ---------------- ÜST KONTROL PANELİ ----------------
        top_frame = ttk.LabelFrame(self.root, text="Tarama & Disk Seçimi", padding=8)
        top_frame.pack(fill="x", padx=10, pady=(8, 4))

        row1 = ttk.Frame(top_frame)
        row1.pack(fill="x", pady=(0, 6))

        ttk.Label(row1, text="Disk / Klasör:").pack(side="left", padx=(0, 6))
        self.drive_var = tk.StringVar()
        drives = get_available_drives()
        self.drive_combo = ttk.Combobox(row1, textvariable=self.drive_var, values=drives, width=42)
        if drives:
            self.drive_combo.current(0)
        self.drive_combo.pack(side="left", padx=(0, 6))

        ttk.Button(row1, text="Klasör Seç...", command=self._browse_root_folder).pack(side="left", padx=(0, 14))

        ttk.Label(row1, text="Disk Tipi:").pack(side="left", padx=(0, 6))
        self.disk_type_var = tk.StringVar(value="HDD (Nazik & Sakin)")
        self.disk_combo = ttk.Combobox(
            row1,
            textvariable=self.disk_type_var,
            values=["HDD (Nazik & Sakin)", "SSD (Hızlı)"],
            state="readonly",
            width=20
        )
        self.disk_combo.pack(side="left", padx=(0, 14))

        self.use_trash_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row1, text="Silerken Çöp Kutusuna Gönder (Güvenli)", variable=self.use_trash_var).pack(side="left")

        row2 = ttk.Frame(top_frame)
        row2.pack(fill="x")

        self.btn_start = ttk.Button(row2, text="▶ Yeni Tarama Başlat", style="Accent.TButton", command=self._start_new_scan)
        self.btn_start.pack(side="left", padx=(0, 6))

        self.btn_resume = ttk.Button(row2, text="⏯ Devam Et", command=self._resume_scan)
        self.btn_resume.pack(side="left", padx=(0, 6))

        self.btn_pause = ttk.Button(row2, text="⏸ Duraklat", command=self._pause_scan, state="disabled")
        self.btn_pause.pack(side="left", padx=(0, 14))

        ttk.Button(row2, text="📂 Kayıtlı Taramalar", command=self._open_sessions_dialog).pack(side="left", padx=(0, 6))
        ttk.Button(row2, text="🔄 Görünümü Yenile", command=self._refresh_all_views).pack(side="left")

        self.lbl_summary = ttk.Label(row2, text="Aktif kayıt yok.", font=("Segoe UI", 9, "bold"), foreground="#1D4ED8")
        self.lbl_summary.pack(side="right", padx=6)

        # ---------------- ANA SEKMELER ----------------
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=4)

        self.tab_explorer = ttk.Frame(self.notebook)
        self.tab_top = ttk.Frame(self.notebook)
        self.tab_search = ttk.Frame(self.notebook)
        self.tab_dups = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_explorer, text="  📁 Klasör Şeması & Boyut Gezgini  ")
        self.notebook.add(self.tab_top, text="  📊 En Büyük Dosyalar & Klasörler  ")
        self.notebook.add(self.tab_search, text="  🔍 Hızlı Arama  ")
        self.notebook.add(self.tab_dups, text="  ♊ İkiz Dosya Bulucu & Ana Klasör Koruması  ")

        self._build_explorer_tab()
        self._build_top_tab()
        self._build_search_tab()
        self._build_duplicates_tab()

        # ---------------- ALT DURUM ÇUBUĞU ----------------
        status_bar = ttk.Frame(self.root)
        status_bar.pack(fill="x", padx=10, pady=(2, 6))

        self.progress_bar = ttk.Progressbar(status_bar, mode="indeterminate", length=180)
        self.progress_bar.pack(side="left", padx=(0, 10))

        self.lbl_status = ttk.Label(status_bar, text="Hazır. Bir disk veya klasör seçip taramayı başlatabilirsiniz.")
        self.lbl_status.pack(side="left", fill="x", expand=True)

    # ---------------- TAB 1: KLASÖR ŞEMASI & GEZGİN ----------------
    def _build_explorer_tab(self):
        paned = ttk.PanedWindow(self.tab_explorer, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=6, pady=6)

        # Sol Panel: Klasör Şeması (Ağaç)
        left_frame = ttk.LabelFrame(paned, text="Klasör Şeması (Hiyerarşi)", padding=4)
        paned.add(left_frame, weight=1)

        self.schema_tree = ttk.Treeview(left_frame, columns=("boyut",), show="tree headings", selectmode="browse")
        self.schema_tree.heading("#0", text="Klasör Adı")
        self.schema_tree.heading("boyut", text="Boyut")
        self.schema_tree.column("#0", width=250)
        self.schema_tree.column("boyut", width=95, anchor="e")

        ysb1 = ttk.Scrollbar(left_frame, orient="vertical", command=self.schema_tree.yview)
        xsb1 = ttk.Scrollbar(left_frame, orient="horizontal", command=self.schema_tree.xview)
        self.schema_tree.configure(yscrollcommand=ysb1.set, xscrollcommand=xsb1.set)

        self.schema_tree.grid(row=0, column=0, sticky="nsew")
        ysb1.grid(row=0, column=1, sticky="ns")
        xsb1.grid(row=1, column=0, sticky="ew")
        left_frame.rowconfigure(0, weight=1)
        left_frame.columnconfigure(0, weight=1)

        self.schema_tree.bind("<<TreeviewOpen>>", self._on_schema_expand)
        self.schema_tree.bind("<<TreeviewSelect>>", self._on_schema_select)

        # Sağ Panel: Seçili Klasörün İçeriği
        right_frame = ttk.Frame(paned)
        paned.add(right_frame, weight=3)

        nav_bar = ttk.Frame(right_frame)
        nav_bar.pack(fill="x", pady=(0, 6))

        ttk.Button(nav_bar, text="⬆ Üst Klasör", command=self._go_up_folder).pack(side="left", padx=(0, 6))
        self.lbl_current_path = ttk.Label(nav_bar, text="Yol: -", font=("Segoe UI", 9, "bold"))
        self.lbl_current_path.pack(side="left", fill="x", expand=True, padx=4)

        ttk.Button(nav_bar, text="🛡 Ana Klasör Yap", command=self._mark_selected_or_current_as_master).pack(side="right", padx=(4, 0))
        ttk.Button(nav_bar, text="📂 Konumu Aç", command=self._open_explorer_selected).pack(side="right", padx=(4, 0))
        ttk.Button(nav_bar, text="🗑 Seçileni Sil", style="Danger.TButton", command=self._delete_explorer_selected).pack(side="right", padx=(4, 0))

        cols = ("ad", "tur", "boyut", "oran", "dosya_sayisi", "tarih", "yol")
        self.exp_tree = ttk.Treeview(right_frame, columns=cols, show="headings", selectmode="extended")
        headings = [
            ("ad", "Ad", 260, "w"),
            ("tur", "Tür", 75, "center"),
            ("boyut", "Boyut", 105, "e"),
            ("oran", "Klasör %", 75, "e"),
            ("dosya_sayisi", "İçerik Dosya", 90, "e"),
            ("tarih", "Değiştirilme", 130, "center"),
            ("yol", "Tam Yol", 280, "w"),
        ]
        for cid, title, width, anchor in headings:
            self.exp_tree.heading(cid, text=title, command=lambda c=cid: self._sort_explorer(c))
            self.exp_tree.column(cid, width=width, anchor=anchor)

        ysb2 = ttk.Scrollbar(right_frame, orient="vertical", command=self.exp_tree.yview)
        xsb2 = ttk.Scrollbar(right_frame, orient="horizontal", command=self.exp_tree.xview)
        self.exp_tree.configure(yscrollcommand=ysb2.set, xscrollcommand=xsb2.set)

        tree_wrap = ttk.Frame(right_frame)
        tree_wrap.pack(fill="both", expand=True)
        self.exp_tree.grid(in_=tree_wrap, row=0, column=0, sticky="nsew")
        ysb2.grid(in_=tree_wrap, row=0, column=1, sticky="ns")
        xsb2.grid(in_=tree_wrap, row=1, column=0, sticky="ew")
        tree_wrap.rowconfigure(0, weight=1)
        tree_wrap.columnconfigure(0, weight=1)

        self.exp_tree.bind("<Double-1>", self._on_explorer_double_click)

    # ---------------- TAB 2: EN BÜYÜK DOSYALAR & KLASÖRLER ----------------
    def _build_top_tab(self):
        ctrl = ttk.Frame(self.tab_top)
        ctrl.pack(fill="x", padx=8, pady=6)

        ttk.Label(ctrl, text="Görünüm:").pack(side="left", padx=(0, 6))
        self.top_mode_var = tk.StringVar(value="files")
        ttk.Radiobutton(ctrl, text="En Büyük Dosyalar", variable=self.top_mode_var, value="files", command=self._refresh_top_tab).pack(side="left", padx=(0, 10))
        ttk.Radiobutton(ctrl, text="En Büyük Klasörler", variable=self.top_mode_var, value="folders", command=self._refresh_top_tab).pack(side="left", padx=(0, 14))

        ttk.Label(ctrl, text="Uzantı Filtresi (örn: .mp4):").pack(side="left", padx=(0, 4))
        self.top_ext_var = tk.StringVar()
        ttk.Entry(ctrl, textvariable=self.top_ext_var, width=10).pack(side="left", padx=(0, 8))

        ttk.Label(ctrl, text="Min Boyut (MB):").pack(side="left", padx=(0, 4))
        self.top_min_mb_var = tk.StringVar(value="0")
        ttk.Entry(ctrl, textvariable=self.top_min_mb_var, width=8).pack(side="left", padx=(0, 8))

        ttk.Button(ctrl, text="Listele / Yenile", command=self._refresh_top_tab).pack(side="left", padx=(0, 10))

        ttk.Button(ctrl, text="🗑 Seçileni Sil", style="Danger.TButton", command=self._delete_top_selected).pack(side="right", padx=(4, 0))
        ttk.Button(ctrl, text="📂 Konumu Aç", command=lambda: self._open_selected_from_tree(self.top_tree, 3)).pack(side="right", padx=(4, 0))
        ttk.Button(ctrl, text="🔍 Gezginde Göster", command=lambda: self._jump_to_folder_from_tree(self.top_tree)).pack(side="right")

        cols = ("ad", "tur", "boyut", "yol")
        self.top_tree = ttk.Treeview(self.tab_top, columns=cols, show="headings", selectmode="extended")
        self.top_tree.heading("ad", text="Ad")
        self.top_tree.heading("tur", text="Tür")
        self.top_tree.heading("boyut", text="Boyut")
        self.top_tree.heading("yol", text="Tam Yol")
        self.top_tree.column("ad", width=260)
        self.top_tree.column("tur", width=90, anchor="center")
        self.top_tree.column("boyut", width=110, anchor="e")
        self.top_tree.column("yol", width=650)

        ysb = ttk.Scrollbar(self.tab_top, orient="vertical", command=self.top_tree.yview)
        self.top_tree.configure(yscrollcommand=ysb.set)
        self.top_tree.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=(0, 8))
        ysb.pack(side="right", fill="y", padx=(0, 8), pady=(0, 8))

    # ---------------- TAB 3: HIZLI ARAMA ----------------
    def _build_search_tab(self):
        ctrl = ttk.Frame(self.tab_search)
        ctrl.pack(fill="x", padx=8, pady=6)

        ttk.Label(ctrl, text="Aranacak İsim:").pack(side="left", padx=(0, 6))
        self.search_query_var = tk.StringVar()
        ent = ttk.Entry(ctrl, textvariable=self.search_query_var, width=28)
        ent.pack(side="left", padx=(0, 10))
        ent.bind("<Return>", lambda e: self._run_search())

        ttk.Label(ctrl, text="Tür:").pack(side="left", padx=(0, 4))
        self.search_type_var = tk.StringVar(value="Hepsi")
        ttk.Combobox(ctrl, textvariable=self.search_type_var, values=["Hepsi", "Dosya", "Klasör"], state="readonly", width=9).pack(side="left", padx=(0, 10))

        ttk.Label(ctrl, text="Uzantı:").pack(side="left", padx=(0, 4))
        self.search_ext_var = tk.StringVar()
        ttk.Entry(ctrl, textvariable=self.search_ext_var, width=8).pack(side="left", padx=(0, 10))

        ttk.Label(ctrl, text="Min MB:").pack(side="left", padx=(0, 4))
        self.search_min_mb_var = tk.StringVar(value="0")
        ttk.Entry(ctrl, textvariable=self.search_min_mb_var, width=7).pack(side="left", padx=(0, 10))

        ttk.Button(ctrl, text="🔍 Hızlı Ara", style="Accent.TButton", command=self._run_search).pack(side="left")

        ttk.Button(ctrl, text="🗑 Seçileni Sil", style="Danger.TButton", command=self._delete_search_selected).pack(side="right", padx=(4, 0))
        ttk.Button(ctrl, text="📂 Konumu Aç", command=lambda: self._open_selected_from_tree(self.search_tree, 3)).pack(side="right", padx=(4, 0))
        ttk.Button(ctrl, text="📁 Gezginde Göster", command=lambda: self._jump_to_folder_from_tree(self.search_tree)).pack(side="right")

        self.lbl_search_count = ttk.Label(self.tab_search, text="Kayıtlı tarama içinde çok hızlı arama yapabilirsiniz.")
        self.lbl_search_count.pack(anchor="w", padx=8, pady=(0, 4))

        cols = ("ad", "tur", "boyut", "yol")
        self.search_tree = ttk.Treeview(self.tab_search, columns=cols, show="headings", selectmode="extended")
        self.search_tree.heading("ad", text="Ad")
        self.search_tree.heading("tur", text="Tür")
        self.search_tree.heading("boyut", text="Boyut")
        self.search_tree.heading("yol", text="Tam Yol")
        self.search_tree.column("ad", width=260)
        self.search_tree.column("tur", width=90, anchor="center")
        self.search_tree.column("boyut", width=110, anchor="e")
        self.search_tree.column("yol", width=650)

        ysb = ttk.Scrollbar(self.tab_search, orient="vertical", command=self.search_tree.yview)
        self.search_tree.configure(yscrollcommand=ysb.set)
        self.search_tree.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=(0, 8))
        ysb.pack(side="right", fill="y", padx=(0, 8), pady=(0, 8))

    # ---------------- TAB 4: İKİZ DOSYA BULUCU & ANA KLASÖR KORUMASI ----------------
    def _build_duplicates_tab(self):
        master_box = ttk.LabelFrame(
            self.tab_dups,
            text="Ana Klasör Koruması (Buradaki dosyalara dokunulmaz, diğer klasörlerdeki ikizleri silinebilir olarak işaretlenir)",
            padding=6
        )
        master_box.pack(fill="x", padx=8, pady=(6, 4))

        m_row = ttk.Frame(master_box)
        m_row.pack(fill="x")
        ttk.Button(m_row, text="+ Ana Klasör Ekle...", command=self._add_master_folder).pack(side="left", padx=(0, 6))
        ttk.Button(m_row, text="Temizle", command=self._clear_master_folders).pack(side="left", padx=(0, 12))
        self.lbl_masters = ttk.Label(m_row, text="Ana Klasör Seçilmedi (Seçerseniz içindekiler korunur).", foreground="#0F766E")
        self.lbl_masters.pack(side="left", fill="x", expand=True)

        ctrl = ttk.Frame(self.tab_dups)
        ctrl.pack(fill="x", padx=8, pady=4)

        ttk.Label(ctrl, text="En Az Boyut (KB):").pack(side="left", padx=(0, 4))
        self.dup_min_kb_var = tk.StringVar(value="100")
        ttk.Entry(ctrl, textvariable=self.dup_min_kb_var, width=8).pack(side="left", padx=(0, 10))

        self.btn_dup_scan = ttk.Button(ctrl, text="🔎 İkiz Dosyaları Bul", style="Accent.TButton", command=self._start_duplicate_scan)
        self.btn_dup_scan.pack(side="left", padx=(0, 6))

        self.btn_dup_stop = ttk.Button(ctrl, text="⏹ Durdur", command=self._stop_duplicate_scan, state="disabled")
        self.btn_dup_stop.pack(side="left", padx=(0, 14))

        ttk.Button(
            ctrl,
            text="🧹 Ana Klasör Dışındaki Tüm İkizleri Sil",
            style="Danger.TButton",
            command=self._delete_non_master_duplicates
        ).pack(side="right", padx=(6, 0))
        ttk.Button(ctrl, text="🗑 Seçili Satırı Sil", command=self._delete_selected_duplicate_rows).pack(side="right", padx=(6, 0))
        ttk.Button(ctrl, text="📂 Konumu Aç", command=self._open_selected_duplicate).pack(side="right")

        self.lbl_dup_summary = ttk.Label(self.tab_dups, text="Henüz ikiz analizi yapılmadı.")
        self.lbl_dup_summary.pack(anchor="w", padx=8, pady=(0, 4))

        cols = ("durum", "boyut", "yol")
        self.dup_tree = ttk.Treeview(self.tab_dups, columns=cols, show="tree headings", selectmode="extended")
        self.dup_tree.heading("#0", text="Grup / Dosya Adı")
        self.dup_tree.heading("durum", text="Koruma / Durum")
        self.dup_tree.heading("boyut", text="Boyut")
        self.dup_tree.heading("yol", text="Tam Yol")

        self.dup_tree.column("#0", width=260)
        self.dup_tree.column("durum", width=190, anchor="center")
        self.dup_tree.column("boyut", width=100, anchor="e")
        self.dup_tree.column("yol", width=550)

        self.dup_tree.tag_configure("protected", background="#DCFCE7", foreground="#166534")
        self.dup_tree.tag_configure("deletable", background="#FEE2E2", foreground="#991B1B")
        self.dup_tree.tag_configure("group", background="#E2E8F0", font=("Segoe UI", 9, "bold"))

        ysb = ttk.Scrollbar(self.tab_dups, orient="vertical", command=self.dup_tree.yview)
        self.dup_tree.configure(yscrollcommand=ysb.set)
        self.dup_tree.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=(0, 8))
        ysb.pack(side="right", fill="y", padx=(0, 8), pady=(0, 8))

    # ==============================================================================
    # TARAMA KONTROLLERİ & OTURUM YÖNETİMİ
    # ==============================================================================

    def _browse_root_folder(self):
        chosen = filedialog.askdirectory(title="Taranacak Klasörü veya Diski Seçin")
        if chosen:
            self.drive_var.set(norm_path(chosen))

    def _auto_load_latest_session(self):
        if not os.path.isdir(SESSIONS_DIR):
            return
        files = [
            os.path.join(SESSIONS_DIR, f)
            for f in os.listdir(SESSIONS_DIR)
            if f.endswith(".db")
        ]
        if not files:
            return
        latest = max(files, key=os.path.getmtime)
        self._load_session_db(latest)

    def _load_session_db(self, db_path: str):
        if self.scanner_worker and self.scanner_worker.is_alive():
            messagebox.showwarning("Uyarı", "Önce devam eden taramayı duraklatın.")
            return
        self.db = ScanDatabase(db_path)
        meta = self.db.get_meta_all()
        root_path = meta.get("root_path", "")
        if root_path:
            self.drive_var.set(root_path)
        dtype = meta.get("disk_type", "HDD (Nazik & Sakin)")
        self.disk_type_var.set(dtype)

        # Çökme durumunda 'scanning' kalmışsa 'paused' kabul et
        if meta.get("status") == "scanning":
            self.db.set_meta("status", "paused")

        self._update_summary_label()
        self._refresh_all_views()

        q_cnt = self.db.get_queue_count()
        if q_cnt > 0:
            self.lbl_status.configure(text=f"Kayıt yüklendi: {root_path} | Tarama yarım kalmış ({q_cnt} klasör bekliyor). 'Devam Et' ile sürdürebilirsiniz.")
        else:
            self.lbl_status.configure(text=f"Kayıt yüklendi: {root_path} | Tarama tamamlanmış, düzenleme yapabilirsiniz.")

    def _start_new_scan(self):
        if self.scanner_worker and self.scanner_worker.is_alive():
            messagebox.showinfo("Bilgi", "Zaten aktif bir tarama sürüyor.")
            return

        target = self.drive_var.get().strip()
        if not target or not os.path.exists(target):
            messagebox.showerror("Hata", "Lütfen geçerli bir disk veya klasör yolu seçin.")
            return

        target = norm_path(target)
        safe_name = "".join(c if c.isalnum() else "_" for c in target).strip("_")[:40]
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        db_path = os.path.join(SESSIONS_DIR, f"tarama_{safe_name}_{stamp}.db")

        self.db = ScanDatabase(db_path)
        self.db.initialize_new_scan(target, self.disk_type_var.get())
        self.dup_groups = []
        self._render_duplicates_tree()
        self._launch_scanner_worker()

    def _resume_scan(self):
        if self.scanner_worker and self.scanner_worker.is_alive():
            return
        if not self.db:
            messagebox.showinfo("Bilgi", "Devam edilecek bir tarama kaydı bulunamadı. 'Yeni Tarama Başlat' veya 'Kayıtlı Taramalar'ı kullanın.")
            return
        if self.db.get_queue_count() == 0:
            messagebox.showinfo("Bilgi", "Bu tarama zaten tamamlanmış! Yeniden taramak için 'Yeni Tarama Başlat'ı kullanabilirsiniz.")
            return
        self._launch_scanner_worker()

    def _launch_scanner_worker(self):
        self.btn_start.configure(state="disabled")
        self.btn_resume.configure(state="disabled")
        self.btn_pause.configure(state="normal")
        self.progress_bar.start(12)

        self.scanner_worker = ScannerWorker(self.db, self.disk_type_var.get(), self.worker_queue)
        self.scanner_worker.start()

    def _pause_scan(self):
        if self.scanner_worker and self.scanner_worker.is_alive():
            self.lbl_status.configure(text="Tarama güvenli şekilde duraklatılıyor...")
            self.btn_pause.configure(state="disabled")
            self.scanner_worker.stop()

    def _open_sessions_dialog(self):
        SessionsDialog(self.root, self._load_session_db)

    def _poll_worker_queue(self):
        try:
            while True:
                msg = self.worker_queue.get_nowait()
                kind = msg[0]
                if kind == "progress":
                    _, f_cnt, file_cnt, cur_path = msg
                    self.lbl_status.configure(text=f"Taranıyor ({self.disk_type_var.get()}): {f_cnt:,} klasör, {file_cnt:,} dosya | {cur_path}")
                elif kind == "recalculating":
                    _, _, _, txt = msg
                    self.lbl_status.configure(text=txt)
                elif kind in ("paused", "completed"):
                    _, f_cnt, file_cnt, txt = msg
                    self.progress_bar.stop()
                    self.btn_start.configure(state="normal")
                    self.btn_resume.configure(state="normal")
                    self.btn_pause.configure(state="disabled")
                    self.lbl_status.configure(text=f"{txt} ({f_cnt:,} klasör, {file_cnt:,} dosya)")
                    self._update_summary_label()
                    self._refresh_all_views()
                elif kind == "error":
                    _, _, _, err = msg
                    self.progress_bar.stop()
                    self.btn_start.configure(state="normal")
                    self.btn_resume.configure(state="normal")
                    self.btn_pause.configure(state="disabled")
                    messagebox.showerror("Tarama Hatası", err)

                # İkiz tarama mesajları
                elif kind == "dup_status":
                    _, cur, tot, txt = msg
                    self.lbl_dup_summary.configure(text=txt)
                    self.lbl_status.configure(text=txt)
                elif kind == "dup_done":
                    _, _, _, groups = msg
                    self.progress_bar.stop()
                    self.btn_dup_scan.configure(state="normal")
                    self.btn_dup_stop.configure(state="disabled")
                    self.dup_groups = groups
                    self._render_duplicates_tree()
                    self.lbl_status.configure(text="İkiz dosya analizi tamamlandı.")
                elif kind in ("dup_stopped", "dup_error"):
                    _, _, _, txt = msg
                    self.progress_bar.stop()
                    self.btn_dup_scan.configure(state="normal")
                    self.btn_dup_stop.configure(state="disabled")
                    self.lbl_dup_summary.configure(text=txt)
                    if kind == "dup_error":
                        messagebox.showerror("İkiz Analiz Hatası", txt)
        except queue.Empty:
            pass
        self.root.after(150, self._poll_worker_queue)

    def _update_summary_label(self):
        if not self.db:
            self.lbl_summary.configure(text="Aktif kayıt yok.")
            return
        meta = self.db.get_meta_all()
        tot_b = int(meta.get("total_bytes", "0"))
        f_cnt = int(meta.get("scanned_files", "0"))
        d_cnt = int(meta.get("scanned_folders", "0"))
        q_cnt = self.db.get_queue_count()
        durum = "Tamamlandı" if q_cnt == 0 and meta.get("status") == "completed" else f"Yarım ({q_cnt} bekliyor)"
        self.lbl_summary.configure(
            text=f"Toplam: {format_size(tot_b)} | {d_cnt:,} Klasör | {f_cnt:,} Dosya | {durum}"
        )

    # ==============================================================================
    # KLASÖR ŞEMASI & BOYUT GEZGİNİ İŞLEMLERİ
    # ==============================================================================

    def _refresh_all_views(self):
        if not self.db:
            return
        self._update_summary_label()
        self._load_schema_root()
        self._refresh_top_tab()

    def _load_schema_root(self):
        for item in self.schema_tree.get_children():
            self.schema_tree.delete(item)
        self.tree_node_to_folder_id.clear()
        self.folder_id_to_tree_node.clear()

        if not self.db:
            return
        root_row = self.db.get_root_folder()
        if not root_row:
            return

        nid = self.schema_tree.insert(
            "", "end",
            text=root_row["name"],
            values=(format_size(root_row["total_size"]),),
            open=True
        )
        self.tree_node_to_folder_id[nid] = root_row["id"]
        self.folder_id_to_tree_node[root_row["id"]] = nid
        self._populate_schema_children(nid, root_row["id"])
        self._load_explorer_folder(root_row["id"])

    def _populate_schema_children(self, parent_node: str, parent_folder_id: int):
        # Mevcut placeholder veya eski çocukları temizle
        for ch in self.schema_tree.get_children(parent_node):
            self.schema_tree.delete(ch)

        children = self.db.get_child_folders(parent_folder_id, sort_col="total_size", desc=True, limit=500)
        for ch in children:
            cid = self.schema_tree.insert(
                parent_node, "end",
                text=ch["name"],
                values=(format_size(ch["total_size"]),)
            )
            self.tree_node_to_folder_id[cid] = ch["id"]
            self.folder_id_to_tree_node[ch["id"]] = cid
            if ch["dir_count"] > 0:
                # Tembel yükleme (lazy loading) için dummy düğüm
                self.schema_tree.insert(cid, "end", text="Yükleniyor...")

    def _on_schema_expand(self, _event):
        node = self.schema_tree.focus()
        if not node:
            return
        fid = self.tree_node_to_folder_id.get(node)
        if fid is None:
            return
        children = self.schema_tree.get_children(node)
        if len(children) == 1 and self.schema_tree.item(children[0], "text") == "Yükleniyor...":
            self._populate_schema_children(node, fid)

    def _on_schema_select(self, _event):
        node = self.schema_tree.focus()
        fid = self.tree_node_to_folder_id.get(node)
        if fid is not None:
            self._load_explorer_folder(fid)

    def _load_explorer_folder(self, folder_id: int):
        if not self.db:
            return
        folder_row = self.db.get_folder_by_id(folder_id)
        if not folder_row:
            return

        self.current_folder_id = folder_id
        self.lbl_current_path.configure(text=f"Yol: {folder_row['path']}   ({format_size(folder_row['total_size'])})")

        for item in self.exp_tree.get_children():
            self.exp_tree.delete(item)

        parent_total = folder_row["total_size"] or 0
        sort_col, desc = self.sort_state["explorer"]

        items = []
        subfolders = self.db.get_child_folders(folder_id, sort_col="total_size", desc=True, limit=3000)
        for sf in subfolders:
            pct = (sf["total_size"] / parent_total * 100.0) if parent_total > 0 else 0.0
            items.append({
                "iid": f"dir:{sf['id']}",
                "ad": f"📁 {sf['name']}",
                "raw_name": sf["name"].lower(),
                "tur": "Klasör",
                "size": sf["total_size"],
                "pct": pct,
                "dosya_sayisi": sf["file_count"],
                "mtime": 0,
                "tarih": "-",
                "yol": sf["path"]
            })

        files = self.db.get_folder_files(folder_id, sort_col="size", desc=True, limit=3000)
        for fl in files:
            pct = (fl["size"] / parent_total * 100.0) if parent_total > 0 else 0.0
            dt_str = datetime.datetime.fromtimestamp(fl["mtime"]).strftime("%Y-%m-%d %H:%M") if fl["mtime"] else "-"
            items.append({
                "iid": f"file:{fl['id']}",
                "ad": f"📄 {fl['name']}",
                "raw_name": fl["name"].lower(),
                "tur": fl["ext"] or "Dosya",
                "size": fl["size"],
                "pct": pct,
                "dosya_sayisi": 1,
                "mtime": fl["mtime"] or 0,
                "tarih": dt_str,
                "yol": fl["path"]
            })

        key_map = {
            "ad": lambda x: x["raw_name"],
            "tur": lambda x: x["tur"].lower(),
            "boyut": lambda x: x["size"],
            "oran": lambda x: x["pct"],
            "dosya_sayisi": lambda x: x["dosya_sayisi"],
            "tarih": lambda x: x["mtime"],
            "yol": lambda x: x["yol"].lower(),
        }
        items.sort(key=key_map.get(sort_col, key_map["boyut"]), reverse=desc)

        for it in items:
            self.exp_tree.insert("", "end", iid=it["iid"], values=(
                it["ad"],
                it["tur"],
                format_size(it["size"]),
                f"%{it['pct']:.1f}",
                f"{it['dosya_sayisi']:,}" if it["tur"] == "Klasör" else "-",
                it["tarih"],
                it["yol"]
            ))

    def _sort_explorer(self, col: str):
        cur_col, cur_desc = self.sort_state["explorer"]
        if cur_col == col:
            self.sort_state["explorer"] = (col, not cur_desc)
        else:
            self.sort_state["explorer"] = (col, True)
        if self.current_folder_id is not None:
            self._load_explorer_folder(self.current_folder_id)

    def _on_explorer_double_click(self, _event):
        sel = self.exp_tree.selection()
        if not sel:
            return
        iid = sel[0]
        if iid.startswith("dir:"):
            fid = int(iid.split(":")[1])
            self._load_explorer_folder(fid)
            node = self.folder_id_to_tree_node.get(fid)
            if node:
                self.schema_tree.selection_set(node)
                self.schema_tree.see(node)

    def _go_up_folder(self):
        if not self.db or self.current_folder_id is None:
            return
        cur = self.db.get_folder_by_id(self.current_folder_id)
        if cur and cur["parent_id"] is not None:
            self._load_explorer_folder(cur["parent_id"])

    def _open_explorer_selected(self):
        sel = self.exp_tree.selection()
        if sel:
            path = self.exp_tree.item(sel[0], "values")[6]
            open_in_file_manager(path)
        elif self.current_folder_id and self.db:
            row = self.db.get_folder_by_id(self.current_folder_id)
            if row:
                open_in_file_manager(row["path"])

    def _mark_selected_or_current_as_master(self):
        if not self.db:
            return
        target_path = None
        sel = self.exp_tree.selection()
        if sel and sel[0].startswith("dir:"):
            target_path = self.exp_tree.item(sel[0], "values")[6]
        elif self.current_folder_id is not None:
            row = self.db.get_folder_by_id(self.current_folder_id)
            if row:
                target_path = row["path"]

        if target_path:
            np = norm_path(target_path)
            if np not in self.master_folders:
                self.master_folders.append(np)
                self._update_master_label()
                self._render_duplicates_tree()
            messagebox.showinfo("Ana Klasör İşaretlendi", f"Korunan Ana Klasör eklendi:\n{np}")

    def _delete_explorer_selected(self):
        if not self.db:
            return
        sel = self.exp_tree.selection()
        if not sel:
            messagebox.showinfo("Bilgi", "Lütfen silmek için listeden bir dosya veya klasör seçin.")
            return

        targets = []
        for iid in sel:
            vals = self.exp_tree.item(iid, "values")
            targets.append((iid, vals[6], vals[2]))  # (iid, path, size_str)

        self._confirm_and_delete_targets(targets)

    # ==============================================================================
    # EN BÜYÜKLER SEKMESİ & HIZLI ARAMA SEKMESİ
    # ==============================================================================

    def _refresh_top_tab(self):
        for item in self.top_tree.get_children():
            self.top_tree.delete(item)
        if not self.db:
            return

        try:
            min_mb = float(self.top_min_mb_var.get() or "0")
        except ValueError:
            min_mb = 0.0
        min_bytes = int(min_mb * 1024 * 1024)

        if self.top_mode_var.get() == "files":
            rows = self.db.get_top_files(limit=600, ext_filter=self.top_ext_var.get(), min_bytes=min_bytes)
            for r in rows:
                self.top_tree.insert("", "end", iid=f"file:{r['id']}", values=(
                    r["name"], r["ext"] or "Dosya", format_size(r["size"]), r["path"]
                ))
        else:
            rows = self.db.get_top_folders(limit=600, exclude_root=True)
            for r in rows:
                if r["total_size"] < min_bytes:
                    continue
                self.top_tree.insert("", "end", iid=f"dir:{r['id']}", values=(
                    r["name"], "Klasör", format_size(r["total_size"]), r["path"]
                ))

    def _delete_top_selected(self):
        sel = self.top_tree.selection()
        if not sel:
            return
        targets = [(iid, self.top_tree.item(iid, "values")[3], self.top_tree.item(iid, "values")[2]) for iid in sel]
        self._confirm_and_delete_targets(targets)

    def _run_search(self):
        if not self.db:
            messagebox.showinfo("Bilgi", "Önce bir tarama yapın veya kayıtlı tarama açın.")
            return
        for item in self.search_tree.get_children():
            self.search_tree.delete(item)

        q = self.search_query_var.get()
        t_map = {"Hepsi": "all", "Dosya": "file", "Klasör": "folder"}
        t_type = t_map.get(self.search_type_var.get(), "all")
        try:
            min_mb = float(self.search_min_mb_var.get() or "0")
        except ValueError:
            min_mb = 0.0

        t0 = time.time()
        rows = self.db.search_items(q, target_type=t_type, ext_filter=self.search_ext_var.get(), min_bytes=int(min_mb * 1024 * 1024), limit=1000)
        elapsed = (time.time() - t0) * 1000.0

        for r in rows:
            prefix = "dir" if r["item_type"] == "Klasör" else "file"
            tur = "Klasör" if prefix == "dir" else (r["ext"] or "Dosya")
            self.search_tree.insert("", "end", iid=f"{prefix}:{r['id']}", values=(
                r["name"], tur, format_size(r["size"]), r["path"]
            ))
        self.lbl_search_count.configure(text=f"{len(rows)} sonuç bulundu ({elapsed:.1f} ms).")

    def _delete_search_selected(self):
        sel = self.search_tree.selection()
        if not sel:
            return
        targets = [(iid, self.search_tree.item(iid, "values")[3], self.search_tree.item(iid, "values")[2]) for iid in sel]
        self._confirm_and_delete_targets(targets)

    def _open_selected_from_tree(self, tree: ttk.Treeview, path_col_idx: int):
        sel = tree.selection()
        if sel:
            path = tree.item(sel[0], "values")[path_col_idx]
            open_in_file_manager(path)

    def _jump_to_folder_from_tree(self, tree: ttk.Treeview):
        if not self.db:
            return
        sel = tree.selection()
        if not sel:
            return
        iid = sel[0]
        path = tree.item(iid, "values")[3]
        if iid.startswith("dir:"):
            fid = int(iid.split(":")[1])
        else:
            parent_dir = os.path.dirname(path)
            row = self.db.get_folder_by_path(parent_dir)
            if not row:
                return
            fid = row["id"]
        self.notebook.select(self.tab_explorer)
        self._load_explorer_folder(fid)

    # ==============================================================================
    # İKİZ DOSYA BULUCU & ANA KLASÖR KORUMASI İŞLEMLERİ
    # ==============================================================================

    def _add_master_folder(self):
        chosen = filedialog.askdirectory(title="Korunacak Ana Klasörü Seçin")
        if chosen:
            np = norm_path(chosen)
            if np not in self.master_folders:
                self.master_folders.append(np)
                self._update_master_label()
                self._render_duplicates_tree()

    def _clear_master_folders(self):
        self.master_folders.clear()
        self._update_master_label()
        self._render_duplicates_tree()

    def _update_master_label(self):
        if not self.master_folders:
            self.lbl_masters.configure(text="Ana Klasör Seçilmedi (Seçerseniz içindekiler korunur).")
        else:
            self.lbl_masters.configure(text="Korunan Ana Klasörler: " + "  |  ".join(self.master_folders))

    def _is_in_master(self, file_path: str) -> bool:
        return any(is_subpath(file_path, mp) for mp in self.master_folders)

    def _start_duplicate_scan(self):
        if not self.db:
            messagebox.showinfo("Bilgi", "Önce bir tarama yapın veya kayıtlı tarama açın.")
            return
        if self.scanner_worker and self.scanner_worker.is_alive():
            messagebox.showwarning("Uyarı", "Lütfen önce ana taramanın bitmesini veya duraklatılmasını bekleyin.")
            return
        if self.dup_worker and self.dup_worker.is_alive():
            return

        try:
            min_kb = float(self.dup_min_kb_var.get() or "100")
        except ValueError:
            min_kb = 100.0

        self.btn_dup_scan.configure(state="disabled")
        self.btn_dup_stop.configure(state="normal")
        self.progress_bar.start(12)

        is_hdd = self.disk_type_var.get().upper().startswith("HDD")
        self.dup_worker = DuplicateWorker(self.db, is_hdd, int(min_kb * 1024), self.worker_queue)
        self.dup_worker.start()

    def _stop_duplicate_scan(self):
        if self.dup_worker and self.dup_worker.is_alive():
            self.dup_worker.stop()
            self.btn_dup_stop.configure(state="disabled")

    def _render_duplicates_tree(self):
        for item in self.dup_tree.get_children():
            self.dup_tree.delete(item)
        self.dup_tree_meta.clear()

        if not self.dup_groups:
            self.lbl_dup_summary.configure(text="Gösterilecek ikiz dosya grubu yok.")
            return

        total_wasted = 0
        deletable_count = 0
        deletable_bytes = 0

        for idx, grp in enumerate(self.dup_groups, start=1):
            files = [f for f in grp["files"] if os.path.exists(f["path"])]
            if len(files) < 2:
                continue

            sz = grp["size"]
            wasted = sz * (len(files) - 1)
            total_wasted += wasted

            has_master = any(self._is_in_master(f["path"]) for f in files)
            gid = self.dup_tree.insert(
                "", "end",
                text=f"Grup #{idx} — {files[0]['name']} ({len(files)} kopya)",
                values=(f"Fazlalık: {format_size(wasted)}", format_size(sz), ""),
                open=True,
                tags=("group",)
            )

            for f_idx, f in enumerate(files):
                in_master = self._is_in_master(f["path"])
                if has_master:
                    if in_master:
                        durum = "🛡 ANA KLASÖR (KORUNDU)"
                        tag = "protected"
                        can_auto_del = False
                    else:
                        durum = "🗑 İKİZ (SİLİNEBİLİR)"
                        tag = "deletable"
                        can_auto_del = True
                        deletable_count += 1
                        deletable_bytes += sz
                else:
                    if f_idx == 0:
                        durum = "✔ İLK KOPYA (TUTULAN)"
                        tag = "protected"
                        can_auto_del = False
                    else:
                        durum = "⚠ İKİZ (MANUEL SİLİNEBİLİR)"
                        tag = "deletable"
                        can_auto_del = False

                fid_node = self.dup_tree.insert(
                    gid, "end",
                    text=f["name"],
                    values=(durum, format_size(sz), f["path"]),
                    tags=(tag,)
                )
                self.dup_tree_meta[fid_node] = {
                    "file_id": f["id"],
                    "path": f["path"],
                    "size": sz,
                    "can_auto_del": can_auto_del
                }

        msg = f"{len(self.dup_groups)} ikiz grup | Toplam kazanılabilir alan: {format_size(total_wasted)}"
        if self.master_folders:
            msg += f" | Ana Klasör dışındaki silinebilir ikiz: {deletable_count} dosya ({format_size(deletable_bytes)})"
        self.lbl_dup_summary.configure(text=msg)

    def _open_selected_duplicate(self):
        sel = self.dup_tree.selection()
        if not sel:
            return
        meta = self.dup_tree_meta.get(sel[0])
        if meta:
            open_in_file_manager(meta["path"])

    def _delete_selected_duplicate_rows(self):
        sel = self.dup_tree.selection()
        if not sel:
            return
        targets = []
        for node in sel:
            meta = self.dup_tree_meta.get(node)
            if meta:
                if self._is_in_master(meta["path"]):
                    if not messagebox.askyesno("Koruma Uyarısı", f"Bu dosya korunan ANA KLASÖR içinde!\nYine de silmek istiyor musunuz?\n\n{meta['path']}"):
                        continue
                targets.append((f"file:{meta['file_id']}", meta["path"], format_size(meta["size"])))
        if targets:
            self._confirm_and_delete_targets(targets)
            self._render_duplicates_tree()

    def _delete_non_master_duplicates(self):
        if not self.master_folders:
            messagebox.showwarning(
                "Ana Klasör Seçilmedi",
                "Lütfen önce korunmasını istediğiniz bir 'Ana Klasör' ekleyin.\n"
                "Böylece program Ana Klasördeki dosyalara dokunmadan yalnızca dışarıdaki ikizleri güvenle silebilir."
            )
            return

        targets = []
        total_bytes = 0
        for node, meta in self.dup_tree_meta.items():
            if meta["can_auto_del"] and os.path.exists(meta["path"]):
                targets.append((f"file:{meta['file_id']}", meta["path"], format_size(meta["size"])))
                total_bytes += meta["size"]

        if not targets:
            messagebox.showinfo("Bilgi", "Ana Klasör dışında silinebilecek ikiz dosya bulunamadı.")
            return

        mode_txt = "Çöp Kutusuna taşınacak" if self.use_trash_var.get() else "KALICI OLARAK SİLİNECEK"
        if not messagebox.askyesno(
            "İkiz Temizleme Onayı",
            f"Ana Klasördeki kopyalar KORUNARAK dışarıdaki {len(targets)} adet ikiz dosya {mode_txt}.\n\n"
            f"Kazanılacak Alan: {format_size(total_bytes)}\n\nOnaylıyor musunuz?"
        ):
            return

        self._execute_deletion(targets)
        self._render_duplicates_tree()

    # ==============================================================================
    # ORTAK SİLME & VERİTABANI SENKRONİZASYONU
    # ==============================================================================

    def _confirm_and_delete_targets(self, targets: list[tuple[str, str, str]]):
        if not targets:
            return
        preview = "\n".join(f"• {p} ({sz})" for _, p, sz in targets[:10])
        if len(targets) > 10:
            preview += f"\n... ve {len(targets) - 10} öğe daha."

        mode_txt = "Çöp Kutusuna gönderilecek" if self.use_trash_var.get() else "KALICI OLARAK SİLİNECEK (Geri alınamaz!)"
        if not messagebox.askyesno(
            "Silme Onayı",
            f"Seçili {len(targets)} öğe {mode_txt}:\n\n{preview}\n\nDevam etmek istiyor musunuz?"
        ):
            return
        self._execute_deletion(targets)

    def _execute_deletion(self, targets: list[tuple[str, str, str]]):
        use_trash = self.use_trash_var.get()
        success_cnt = 0
        errors = []

        for iid, path, _ in targets:
            ok, msg = safe_delete_path(path, use_trash=use_trash)
            if ok:
                success_cnt += 1
                if self.db:
                    if iid.startswith("file:"):
                        self.db.remove_file_record(int(iid.split(":")[1]))
                    elif iid.startswith("dir:"):
                        self.db.remove_folder_record_tree(int(iid.split(":")[1]))
            else:
                errors.append(f"{path}: {msg}")

        if self.db and success_cnt > 0:
            self.db.recalculate_sizes()
            self._update_summary_label()
            if self.current_folder_id is not None:
                # Eğer mevcut klasör silindiyse köke dön
                if not self.db.get_folder_by_id(self.current_folder_id):
                    root_f = self.db.get_root_folder()
                    self.current_folder_id = root_f["id"] if root_f else None
                self._load_schema_root()
            self._refresh_top_tab()
            if self.search_query_var.get().strip():
                self._run_search()

        if errors:
            messagebox.showwarning("Kısmi Hata", f"{success_cnt} öğe silindi, {len(errors)} hata oluştu:\n\n" + "\n".join(errors[:5]))
        else:
            self.lbl_status.configure(text=f"{success_cnt} öğe başarıyla silindi ve boyutlar güncellendi.")

    def _on_close(self):
        if self.scanner_worker and self.scanner_worker.is_alive():
            self.scanner_worker.stop()
            self.scanner_worker.join(timeout=3.0)
        if self.dup_worker and self.dup_worker.is_alive():
            self.dup_worker.stop()
            self.dup_worker.join(timeout=2.0)
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = DiskManagerApp(root)
    root.mainloop()