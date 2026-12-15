# hp_storage.py - 三级自适应事件黑匣子与离线持久化队列（SD: -> UFS: -> /flash）

import json
import os


class _LocalFlashBackend:
    """STM32 内部 /flash 或 CPython 单元测试本地目录后端。"""

    def __init__(self, base_dir="/flash"):
        self.base_dir = base_dir.rstrip("/")
        if self.base_dir and self.base_dir != "/flash":
            try:
                os.makedirs(self.base_dir, exist_ok=True)
            except Exception:
                pass

    def _p(self, name):
        clean = str(name).replace("SD:", "").replace("/", "_")
        return "%s/%s" % (self.base_dir, clean) if self.base_dir else clean

    def probe_sd(self):
        return False

    def ufs_free_bytes(self):
        return -1

    def read_text(self, path):
        try:
            with open(self._p(path), "rb") as f:
                return f.read().decode("utf-8")
        except Exception:
            return None

    def write_text(self, path, text):
        data = text.encode("utf-8") if isinstance(text, str) else text
        with open(self._p(path), "wb") as f:
            f.write(data)
        if hasattr(os, "sync"):
            try:
                os.sync()
            except Exception:
                pass

    def append_line(self, path, line, max_bytes=16384):
        fp = self._p(path)
        data = (line + "\n").encode("utf-8")
        try:
            sz = os.stat(fp)[6]
        except Exception:
            sz = 0
        if sz + len(data) <= max_bytes:
            with open(fp, "ab") as f:
                f.write(data)
            try:
                os.sync()
            except Exception:
                pass
            return
        cur = self.read_text(path) or ""
        nxt = cur + line + "\n"
        lines = [x for x in nxt.replace("\r\n", "\n").split("\n") if x]
        nxt = "\n".join(lines[-(max(10, len(lines) // 2)):]) + "\n"
        self.write_text(path, nxt)

    def remove(self, path):
        try:
            os.remove(self._p(path))
        except Exception:
            pass


class _QuectelFileBackend:
    """
    封装 EC200U quectel.File（SD: 与 UFS:），严格规避三个底层坑：
    1. 不依赖 listdir('*') 判存在；
    2. 读文件前先 seek(0, SEEK_END) + tell() 获取精确字节数，绝不在 EOF 多读一次防 AT+QFREAD 阻塞；
    3. 并发 TTS 写 UFS 抛 EIO 时无缝降级至 STM32 /flash。
    """

    def __init__(self, file_cls):
        self._File = file_cls
        self._size_hint = {}

    def probe_sd(self):
        probe_path = "SD:hp_sd_probe.tmp"
        try:
            f = self._File.open(probe_path, "w")
            try:
                f.write(b"ok")
            finally:
                f.close()
            self.remove(probe_path)
            return True
        except Exception:
            return False

    def ufs_free_bytes(self):
        try:
            st = self._File.statvfs("UFS")
            if isinstance(st, (tuple, list)) and len(st) >= 2:
                return int(st[1])
        except Exception:
            pass
        return -1

    def read_text(self, path):
        f = None
        try:
            f = self._File.open(path, "r")
            f.seek(0, self._File.SEEK_END)
            size = int(f.tell())
            if size <= 0:
                return ""
            f.seek(0, self._File.SEEK_SET)
            buf = bytearray()
            rem = size
            while rem > 0:
                chunk = f.read(min(512, rem))
                if not chunk:
                    break
                buf.extend(chunk)
                rem -= len(chunk)
            return bytes(buf).decode("utf-8")
        except Exception:
            return None
        finally:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass

    def write_text(self, path, text):
        data = text.encode("utf-8") if isinstance(text, str) else text
        self.remove(path)
        f = self._File.open(path, "w")
        try:
            f.write(data)
        finally:
            f.close()

    def append_line(self, path, line, max_bytes=32768):
        data = (line + "\n").encode("utf-8")
        f = None
        need_rotate = False
        try:
            # EC200U AT+QFOPEN("a") 打开后文件指针停在偏移 0，必须先 SEEK_END 才能真正追加并获得准确长度
            f = self._File.open(path, "a")
            f.seek(0, self._File.SEEK_END)
            cur_sz = int(f.tell())
            if cur_sz + len(data) <= max_bytes:
                f.write(data)
                self._size_hint[path] = cur_sz + len(data)
                return
            need_rotate = True
        except Exception:
            need_rotate = True
        finally:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
        if need_rotate:
            cur = self.read_text(path) or ""
            nxt = cur + line + "\n"
            if len(nxt.encode("utf-8")) > max_bytes:
                lines = [x for x in nxt.replace("\r\n", "\n").split("\n") if x]
                nxt = "\n".join(lines[-(max(20, len(lines) // 2)):]) + "\n"
            self.write_text(path, nxt)
            self._size_hint[path] = len(nxt.encode("utf-8"))

    def remove(self, path):
        try:
            self._File.remove(path)
        except Exception:
            pass


class HelpPostStorage:
    """社区无障碍求助桩三级事件黑匣子与持久化存储管理器。"""

    def __init__(self, backend=None, flash_dir="/flash", min_ufs_free=16384):
        self._flash = _LocalFlashBackend(flash_dir)
        self._q_backend = None
        self.media_name = "FLASH"
        self.prefix = ""
        self._max_log_bytes = 8192

        if backend is not None:
            self._q_backend = backend
            if backend.probe_sd():
                self.media_name = "SD"
                self.prefix = "SD:"
                self._max_log_bytes = 65536
            else:
                self.media_name = "UFS"
                self.prefix = ""
                self._max_log_bytes = 24576
        else:
            try:
                from quectel import File
                qb = _QuectelFileBackend(File)
                if qb.probe_sd():
                    self._q_backend = qb
                    self.media_name = "SD"
                    self.prefix = "SD:"
                    self._max_log_bytes = 65536
                else:
                    free_b = qb.ufs_free_bytes()
                    if free_b < 0 or free_b >= min_ufs_free:
                        self._q_backend = qb
                        self.media_name = "UFS"
                        self.prefix = ""
                        self._max_log_bytes = 24576
                    else:
                        print("[STORAGE] UFS free=%dB < %dB -> fallback /flash" % (free_b, min_ufs_free))
            except Exception:
                self.media_name = "FLASH"

        self.cfg_path = self.prefix + "hp_cfg.json"
        self.loc_path = self.prefix + "hp_loc.json"
        self.ref_path = self.prefix + "hp_ref.json"
        self.queue_path = self.prefix + "hp_queue.jsonl"
        self.log_path = self.prefix + "hp_blackbox.jsonl"
        self._seq_path = self.prefix + "hp_seq.txt"
        self._seq = self._load_seq()
        self._queue_count = None

    def _read(self, path):
        if self._q_backend is not None:
            txt = self._q_backend.read_text(path)
            if txt is not None:
                return txt
        return self._flash.read_text(path)

    def _write(self, path, text):
        if self._q_backend is not None:
            try:
                self._q_backend.write_text(path, text)
                return
            except Exception as e:
                print("[STORAGE] %s write err (%s) -> fallback /flash" % (self.media_name, e))
                self._q_backend = None
                self.media_name = "FLASH"
                self._max_log_bytes = 8192
        self._flash.write_text(path, text)

    def _load_seq(self):
        raw = self._read(self._seq_path)
        try:
            return max(0, int((raw or "0").strip()))
        except Exception:
            return 0

    def next_seq(self):
        self._seq += 1
        try:
            self._write(self._seq_path, str(self._seq))
        except Exception:
            pass
        return self._seq

    def load_json(self, path):
        raw = self._read(path)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    def save_json(self, path, obj):
        self._write(path, json.dumps(obj))

    def load_config(self):
        obj = self.load_json(self.cfg_path)
        return obj if isinstance(obj, dict) else None

    def save_config(self, cfg):
        self.save_json(self.cfg_path, cfg)

    def load_last_location(self):
        obj = self.load_json(self.loc_path)
        return obj if isinstance(obj, dict) else None

    def save_last_location(self, rec):
        self.save_json(self.loc_path, rec)

    def load_tilt_baseline(self):
        obj = self.load_json(self.ref_path)
        return obj if isinstance(obj, dict) else None

    def save_tilt_baseline(self, vec):
        self.save_json(self.ref_path, vec)

    def append_blackbox_event(self, record):
        line = json.dumps(record)
        if self._q_backend is not None:
            try:
                self._q_backend.append_line(self.log_path, line, max_bytes=self._max_log_bytes)
                return
            except Exception:
                self._q_backend = None
                self.media_name = "FLASH"
        self._flash.append_line(self.log_path, line, max_bytes=self._max_log_bytes)

    def read_blackbox_tail(self, limit=20):
        raw = self._read(self.log_path) or ""
        out = []
        for ln in [x for x in raw.replace("\r\n", "\n").split("\n") if x][-int(limit):]:
            ln = ln.strip()
            if not ln:
                continue
            try:
                out.append(json.loads(ln))
            except Exception:
                pass
        return out

    def load_queue(self):
        raw = self._read(self.queue_path) or ""
        items = []
        for ln in raw.replace("\r\n", "\n").split("\n"):
            ln = ln.strip()
            if not ln:
                continue
            try:
                items.append(json.loads(ln))
            except Exception:
                pass
        self._queue_count = len(items)
        return items

    def save_queue(self, items):
        trimmed = items[-30:]
        body = "\n".join(json.dumps(it) for it in trimmed)
        if body:
            body += "\n"
        self._write(self.queue_path, body)
        self._queue_count = len(trimmed)

    def enqueue_event(self, kind, payload):
        items = self.load_queue()
        items.append({"kind": kind, "payload": payload})
        self.save_queue(items)
        return len(items)

    def queue_size(self):
        if self._queue_count is None:
            self.load_queue()
        return self._queue_count
