#!/usr/bin/env python3
"""SimpleFTP 0.0.1 - a small FTP / FTPS client with a Tkinter GUI.
Made by KartoffelOger.

Needs only the Python standard library plus Tk.
On Arch / CachyOS:   sudo pacman -S --needed python tk
Run it with:         python3 simpleftp.py          (add --scale 1.5 on HiDPI screens)
"""

from __future__ import annotations

import argparse
import ftplib
import itertools
import json
import os
import posixpath
import queue
import re
import shutil
import socket
import ssl
import sys
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlsplit

try:
    import tkinter as tk
    from tkinter import font as tkfont
    from tkinter import messagebox, simpledialog, ttk
except ImportError:  # the FTP core below still works without Tk (e.g. for tests)
    tk = None

APP_NAME = "SimpleFTP"
APP_VERSION = "0.0.1"
APP_AUTHOR = "KartoffelOger"
BLOCK_SIZE = 64 * 1024
CONFIG_DIR = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "simpleftp")
BOOKMARKS_FILE = os.path.join(CONFIG_DIR, "bookmarks.json")

# What to do when the target file already exists.
POLICY_RESUME = "resume"        # resume a smaller file, skip one of identical size, else overwrite
POLICY_OVERWRITE = "overwrite"
POLICY_SKIP = "skip"
POLICY_LABELS = {
    POLICY_RESUME: "Resume partial / skip same size",
    POLICY_OVERWRITE: "Overwrite",
    POLICY_SKIP: "Skip",
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def human_size(n):
    if n is None:
        return ""
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def fmt_duration(seconds):
    if seconds is None or seconds < 0 or seconds > 99 * 3600:
        return "--:--"
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def fmt_time(dt):
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def is_safe_name(name):
    """Reject names from a server listing that could escape the target folder."""
    return (bool(name) and name not in (".", "..")
            and "/" not in name and "\\" not in name and "\0" not in name)


def describe_error(exc):
    """Turn an exception into a message a person can act on."""
    if isinstance(exc, socket.gaierror):
        return "Host not found. Check the server address."
    if isinstance(exc, ConnectionRefusedError):
        return "Connection refused. Is the server running and is the port correct?"
    if isinstance(exc, TimeoutError):
        return "The connection timed out."
    if isinstance(exc, ssl.SSLCertVerificationError):
        return (f"The server's TLS certificate could not be verified ({exc.verify_message}).\n\n"
                "If you trust this server (for example it uses a self-signed certificate), "
                "untick 'Verify certificate' and connect again.")
    if isinstance(exc, ftplib.Error):
        return str(exc).strip()
    if isinstance(exc, EOFError):
        return "The server closed the connection."
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror + (f": {exc.filename}" if exc.filename else "")
    return f"{type(exc).__name__}: {exc}"


class TransferCancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# Directory listings
# ---------------------------------------------------------------------------

@dataclass
class FileEntry:
    name: str
    is_dir: bool
    size: int | None = None
    modified: datetime | None = None
    is_link: bool = False


def parse_mlsd_time(value):
    """MLSD 'modify' facts look like 20240131235959(.123) and are in UTC."""
    if not value:
        return None
    try:
        dt = datetime.strptime(value[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)


_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}

# drwxr-xr-x   2 owner group   4096 Jan  1 12:00 name   (group is optional)
_UNIX_LIST_RE = re.compile(
    r"^(?P<perms>[-dlbcps][-\w]{9})\S*\s+\d+\s+(?:\S+\s+){1,2}"
    r"(?P<size>\d+)\s+(?P<mon>[A-Za-z]{3})\s+(?P<day>\d{1,2})\s+"
    r"(?P<yt>\d{1,2}:\d{2}|\d{4})\s(?P<name>.+)$")
# 01-31-24  09:15PM       <DIR>          name     (Windows / IIS)
_DOS_LIST_RE = re.compile(
    r"^(?P<date>\d{1,2}-\d{1,2}-\d{2,4})\s+(?P<time>\d{1,2}:\d{2}\s*(?:[AP]M)?)\s+"
    r"(?P<size><DIR>|\d+)\s+(?P<name>.+)$", re.IGNORECASE)


def _parse_unix_date(mon, day, year_or_time):
    month = _MONTHS.get(mon.lower())
    if not month:
        return None
    try:
        if ":" in year_or_time:  # recent file: no year given
            hour, minute = (int(x) for x in year_or_time.split(":"))
            now = datetime.now()
            dt = datetime(now.year, month, int(day), hour, minute)
            if dt > now + timedelta(days=2):
                dt = dt.replace(year=now.year - 1)
            return dt
        return datetime(int(year_or_time), month, int(day))
    except ValueError:
        return None


def _parse_dos_date(date, tm):
    try:
        month, day, year = (int(x) for x in date.split("-"))
        if year < 100:
            year += 2000 if year < 70 else 1900
        tm = tm.strip().upper()
        hour, minute = (int(x) for x in tm.rstrip("APM ").split(":"))
        if tm.endswith("PM") and hour < 12:
            hour += 12
        elif tm.endswith("AM") and hour == 12:
            hour = 0
        return datetime(year, month, day, hour, minute)
    except ValueError:
        return None


def parse_list_line(line):
    """Parse one line of LIST output (Unix `ls -l` style or Windows/IIS style)."""
    m = _UNIX_LIST_RE.match(line)
    if m:
        kind = m["perms"][0]
        name = m["name"]
        is_link = kind == "l"
        if is_link and " -> " in name:
            name = name.split(" -> ", 1)[0]
        is_dir = kind == "d"
        return FileEntry(name, is_dir, None if is_dir else int(m["size"]),
                         _parse_unix_date(m["mon"], m["day"], m["yt"]), is_link)
    m = _DOS_LIST_RE.match(line.strip())
    if m:
        is_dir = m["size"].upper() == "<DIR>"
        return FileEntry(m["name"], is_dir, None if is_dir else int(m["size"]),
                         _parse_dos_date(m["date"], m["time"]))
    return None


def list_local(path, show_hidden=False):
    entries = []
    with os.scandir(path) as it:
        for d in it:
            if not show_hidden and d.name.startswith("."):
                continue
            try:
                is_dir = d.is_dir()
                st = d.stat()
                size = None if is_dir else st.st_size
                modified = datetime.fromtimestamp(st.st_mtime)
            except OSError:  # e.g. a broken symlink
                is_dir, size, modified = False, None, None
            entries.append(FileEntry(d.name, is_dir, size, modified, d.is_symlink()))
    return entries


# ---------------------------------------------------------------------------
# FTP protocol layer
# ---------------------------------------------------------------------------

class _LoggingMixin:
    """Reports every command and reply line to `log_callback` (passwords masked)."""
    log_callback = None

    def putline(self, line):
        if self.log_callback:
            shown = "PASS ********" if line[:5].upper() == "PASS " else line
            self.log_callback("> " + shown)
        super().putline(line)

    def getline(self):
        line = super().getline()
        if self.log_callback:
            self.log_callback("< " + line)
        return line


class LoggingFTP(_LoggingMixin, ftplib.FTP):
    pass


class LoggingFTPS(_LoggingMixin, ftplib.FTP_TLS):
    def ntransfercmd(self, cmd, rest=None):
        # Many servers (vsftpd, FileZilla Server, ...) require the data connection to
        # reuse the control connection's TLS session; plain ftplib doesn't do that.
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host,
                                            session=self.sock.session)
        return conn, size


class NewlineConverter:
    """Converts line endings in a byte stream (for ASCII mode), even when a CR LF
    pair is split across two chunks."""

    def __init__(self, eol):
        self.eol = eol
        self.carry = b""

    def feed(self, data):
        data = self.carry + data
        self.carry = b""
        if data.endswith(b"\r"):
            self.carry, data = b"\r", data[:-1]
        return data.replace(b"\r\n", b"\n").replace(b"\n", self.eol)

    def flush(self):
        rest, self.carry = self.carry, b""
        return rest


def _unwrap(conn):
    if isinstance(conn, ssl.SSLSocket):
        try:
            conn.unwrap()
        except (OSError, ValueError):
            pass


@dataclass
class ConnInfo:
    host: str
    port: int = 21
    user: str = "anonymous"
    password: str = ""
    passive: bool = True
    tls: bool = False
    verify_cert: bool = True
    initial_dir: str = ""
    timeout: float = 30


class FTPSession:
    """One FTP control connection plus the operations the GUI needs.

    Not thread-safe: a session must only ever be used from one thread.
    Dead connections (server idle timeout, network hiccup) are re-opened
    automatically and the operation is retried once.
    """

    def __init__(self, info, log=None, tag=""):
        self.info = info
        self._log = log
        self.tag = tag
        self.ftp = None
        self.cwd = "/"
        self.use_mlsd = True
        self.list_cmd = "LIST -a"

    def log(self, msg):
        if self._log:
            self._log(f"[{self.tag}] {msg}" if self.tag else msg)

    # -- connection ---------------------------------------------------------

    def connect(self):
        self.close(polite=False)
        info = self.info
        if info.tls:
            ctx = ssl.create_default_context()
            if not info.verify_cert:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            ftp = LoggingFTPS(context=ctx, timeout=info.timeout)
        else:
            ftp = LoggingFTP(timeout=info.timeout)
        ftp.log_callback = self.log
        self.log(f"Connecting to {info.host}:{info.port}{' with TLS' if info.tls else ''} ...")
        try:
            ftp.connect(info.host, info.port)
            ftp.login(info.user or "anonymous", info.password)
            if info.tls:
                ftp.prot_p()  # encrypt file transfers and listings too
            try:
                ftp.sendcmd("OPTS UTF8 ON")
            except ftplib.Error:
                pass
            ftp.set_pasv(info.passive)
            cwd = ftp.pwd()
            if info.initial_dir:
                try:
                    ftp.cwd(info.initial_dir)
                    cwd = ftp.pwd()
                except ftplib.error_perm as exc:
                    self.log(f"Could not open {info.initial_dir}: {exc}")
        except BaseException:
            ftp.close()
            raise
        self.ftp = ftp
        self.cwd = cwd
        return ftp.welcome

    def close(self, polite=True):
        ftp, self.ftp = self.ftp, None
        if ftp is None:
            return
        try:
            if polite:
                ftp.quit()
        except Exception:
            pass
        finally:
            ftp.close()

    def reconnect(self):
        cwd = self.cwd
        self.connect()
        if cwd and cwd != self.cwd:
            try:
                self.ftp.cwd(cwd)
                self.cwd = cwd
            except ftplib.Error:
                pass

    @staticmethod
    def is_connection_error(exc):
        if isinstance(exc, (EOFError, ConnectionError, TimeoutError)):
            return True
        return isinstance(exc, ftplib.error_temp) and str(exc).startswith("421")

    def _ensure(self):
        if self.ftp is None:
            self.reconnect()
        self.ftp.set_pasv(self.info.passive)
        return self.ftp

    def run(self, fn):
        """Run fn(ftp). If the connection turns out to be dead, reconnect and retry once."""
        try:
            return fn(self._ensure())
        except Exception as exc:
            if not self.is_connection_error(exc):
                raise
            self.log(f"Connection lost ({describe_error(exc)}), reconnecting ...")
        self.reconnect()
        return fn(self._ensure())

    # -- browsing -----------------------------------------------------------

    def pwd(self):
        self.cwd = self.run(lambda f: f.pwd())
        return self.cwd

    def chdir(self, path):
        def op(f):
            f.cwd(path)
            return f.pwd()
        self.cwd = self.run(op)
        return self.cwd

    def listdir(self, path=None):
        path = path or self.cwd
        if self.use_mlsd:
            try:
                return self.run(lambda f: self._list_mlsd(f, path))
            except ftplib.error_perm as exc:
                if str(exc)[:3] not in ("500", "502", "504"):
                    raise
                self.use_mlsd = False
                self.log("Server does not support MLSD, falling back to LIST.")
        return self.run(lambda f: self._list_plain(f, path))

    @staticmethod
    def _list_mlsd(f, path):
        entries = []
        for name, facts in f.mlsd(path):
            kind = facts.get("type", "").lower()
            name = posixpath.basename(name.rstrip("/")) or name
            if kind in ("cdir", "pdir") or name in (".", ".."):
                continue
            is_dir = kind == "dir"
            size = facts.get("size", "")
            entries.append(FileEntry(
                name, is_dir, int(size) if size.isdigit() and not is_dir else None,
                parse_mlsd_time(facts.get("modify")), "link" in kind))
        return entries

    def _list_plain(self, f, path):
        lines = []
        previous = f.pwd()
        f.cwd(path)
        try:
            try:
                f.retrlines(self.list_cmd, lines.append)
            except ftplib.error_perm:
                if self.list_cmd == "LIST":
                    raise
                self.list_cmd = "LIST"  # server doesn't understand "-a"
                lines.clear()
                f.retrlines("LIST", lines.append)
            if not lines and self.list_cmd != "LIST":
                f.retrlines("LIST", lines.append)
        finally:
            f.cwd(previous)
        entries = []
        for line in lines:
            entry = parse_list_line(line)
            if entry and entry.name not in (".", ".."):
                entries.append(entry)
        return entries

    def mkdir(self, path):
        return self.run(lambda f: f.mkd(path))

    def rmdir(self, path):
        self.run(lambda f: f.rmd(path))

    def delete(self, path):
        self.run(lambda f: f.delete(path))

    def rename(self, old, new):
        self.run(lambda f: f.rename(old, new))

    def size(self, path):
        """Size of a remote file in bytes, or None if it doesn't exist / is unknown."""
        def op(f):
            try:
                f.voidcmd("TYPE I")  # some servers refuse SIZE in ASCII mode
                return f.size(path)
            except ftplib.error_perm:
                return None
        return self.run(op)

    def remove_tree(self, path):
        for entry in self.listdir(path):
            child = posixpath.join(path, entry.name)
            if entry.is_dir and not entry.is_link:
                self.remove_tree(child)
            else:
                self.delete(child)
        self.rmdir(path)

    # -- transfers ----------------------------------------------------------
    # progress(done_bytes, total_bytes_or_None) is called as data flows.
    # Setting the `cancel` event aborts the transfer with TransferCancelled; the
    # control connection is then out of sync, so the caller must close() it.

    def download(self, remote, local, *, binary=True, policy=POLICY_RESUME,
                 progress=None, cancel=None):
        total = self.size(remote)
        offset = 0
        if os.path.exists(local):
            if policy == POLICY_SKIP:
                return "skipped"
            if policy == POLICY_RESUME and binary and total is not None:
                have = os.path.getsize(local)
                if have == total:
                    return "skipped"
                if have < total:
                    offset = have
        ftp = self._ensure()
        conv = None if binary else NewlineConverter(os.linesep.encode())
        done = offset
        if progress:
            progress(done, total)
        if offset:
            self.log(f"Resuming {remote} at {human_size(offset)}")
        ftp.voidcmd("TYPE I" if binary else "TYPE A")
        # The local file is only opened once the server has accepted RETR, so a
        # refused download doesn't clobber an existing file.
        with ftp.transfercmd(f"RETR {remote}", offset or None) as conn, \
                open(local, "ab" if offset else "wb") as fh:
            while True:
                if cancel is not None and cancel.is_set():
                    raise TransferCancelled()
                data = conn.recv(BLOCK_SIZE)
                if not data:
                    break
                fh.write(conv.feed(data) if conv else data)
                done += len(data)
                if progress:
                    progress(done, total)
            if conv:
                fh.write(conv.flush())
            _unwrap(conn)
        ftp.voidresp()
        return "done"

    def upload(self, local, remote, *, binary=True, policy=POLICY_RESUME,
               progress=None, cancel=None):
        total = os.path.getsize(local)
        offset = 0
        existing = self.size(remote)
        if existing is not None:
            if policy == POLICY_SKIP:
                return "skipped"
            if policy == POLICY_RESUME and binary:
                if existing == total:
                    return "skipped"
                if existing < total:
                    offset = existing
        ftp = self._ensure()
        conv = None if binary else NewlineConverter(b"\r\n")
        done = offset
        if progress:
            progress(done, total)
        with open(local, "rb") as fh:
            fh.seek(offset)
            if offset:
                self.log(f"Resuming {remote} at {human_size(offset)}")
            ftp.voidcmd("TYPE I" if binary else "TYPE A")
            with ftp.transfercmd(f"STOR {remote}", offset or None) as conn:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise TransferCancelled()
                    data = fh.read(BLOCK_SIZE)
                    if not data:
                        break
                    conn.sendall(conv.feed(data) if conv else data)
                    done += len(data)
                    if progress:
                        progress(done, total)
                if conv:
                    tail = conv.flush()
                    if tail:
                        conn.sendall(tail)
                _unwrap(conn)
            ftp.voidresp()
        return "done"


# ---------------------------------------------------------------------------
# Transfer queue (own thread + own connection, so browsing stays responsive)
# ---------------------------------------------------------------------------

FINAL_STATES = ("done", "skipped", "cancelled", "error")


@dataclass
class TransferJob:
    id: int
    direction: str              # "down" or "up"
    local: str
    remote: str
    is_dir: bool = False
    size: int | None = None
    parent: int | None = None
    binary: bool = True
    policy: str = POLICY_RESUME
    state: str = "queued"       # queued, running, done, skipped, cancelled, error
    message: str = ""
    done: int = 0

    @property
    def name(self):
        if self.direction == "down":
            return posixpath.basename(self.remote.rstrip("/")) or self.remote
        return os.path.basename(self.local.rstrip(os.sep)) or self.local

    @property
    def finished(self):
        return self.state in FINAL_STATES


class TransferManager:
    """Works through queued uploads/downloads one at a time.

    Folders are expanded into their contents when their turn comes. Events are
    reported through `post(listener.method, *args)` so a GUI can handle them on
    its own thread: job_added(job), job_changed(job),
    job_progress(job, done, total, speed), queue_idle().
    """

    IDLE_DISCONNECT = 15  # seconds an idle transfer connection is kept open

    def __init__(self, post, listener, log=None):
        self.post = post
        self.listener = listener
        self.log = log
        self.info = None
        self.session = None          # only touched by the worker thread
        self.jobs = deque()
        self.current = None
        self.cond = threading.Condition()
        self.cancel_event = threading.Event()
        self._ids = itertools.count(1)
        threading.Thread(target=self._loop, name="transfers", daemon=True).start()

    def _notify(self, method, *args):
        self.post(getattr(self.listener, method), *args)

    def _log(self, msg):
        if self.log:
            self.log(f"[transfer] {msg}")

    # -- called from the GUI thread -----------------------------------------

    def set_connection(self, info):
        """Use a new server (or None). Anything queued for the old one is cancelled."""
        self.cancel_all()
        with self.cond:
            self.info = info

    @property
    def busy(self):
        with self.cond:
            return self.current is not None or bool(self.jobs)

    def enqueue(self, direction, local, remote, *, is_dir=False, size=None,
                binary=True, policy=POLICY_RESUME):
        job = TransferJob(next(self._ids), direction, local, remote, is_dir, size,
                          binary=binary, policy=policy)
        with self.cond:
            self._notify("job_added", job)
            self.jobs.append(job)
            self.cond.notify()
        return job

    def cancel_current(self):
        with self.cond:
            if self.current is not None:
                self.cancel_event.set()

    def cancel_all(self):
        with self.cond:
            pending = list(self.jobs)
            self.jobs.clear()
            if self.current is not None:
                self.cancel_event.set()
        for job in pending:
            job.state = "cancelled"
            self._notify("job_changed", job)

    # -- worker thread --------------------------------------------------------

    def _loop(self):
        worked = False
        while True:
            with self.cond:
                job = self.jobs.popleft() if self.jobs else None
                self.current = job
                self.cancel_event.clear()
                info = self.info
            if job is not None:
                self._run_job(job, info)
                worked = True
                continue
            if worked:
                worked = False
                self._notify("queue_idle")
            with self.cond:
                if not self.jobs:
                    self.cond.wait(self.IDLE_DISCONNECT if self.session else None)
                idle = not self.jobs
            if idle and self.session is not None:
                self.session.close()
                self.session = None

    def _drop_session(self):
        if self.session is not None:
            self.session.close(polite=False)
            self.session = None

    def _run_job(self, job, info):
        job.state = "running"
        self._notify("job_changed", job)
        try:
            if info is None:
                raise RuntimeError("Not connected")
            if self.session is None or self.session.info is not info:
                self._drop_session()
                self.session = FTPSession(info, log=self.log, tag="transfer")
            if job.is_dir:
                self._expand(job)
            else:
                self._transfer(job)
        except TransferCancelled:
            job.state = "cancelled"
            self._drop_session()
        except Exception as exc:
            job.state, job.message = "error", describe_error(exc)
            self._log(f"{job.name}: {job.message}")
            self._drop_session()  # the control connection may be out of sync now
        self._notify("job_changed", job)

    def _transfer(self, job):
        session = self.session
        start = time.monotonic()
        last = 0.0
        base = None

        def progress(done, total):
            nonlocal last, base
            if base is None:
                base = done  # don't count resumed bytes towards the speed
            job.done = done
            if total is not None:
                job.size = total
            now = time.monotonic()
            if now - last >= 0.2 or (total is not None and done >= total):
                last = now
                speed = (done - base) / max(now - start, 1e-3)
                self._notify("job_progress", job, done, job.size, speed)

        if job.direction == "down":
            fn, args = session.download, (job.remote, job.local)
        else:
            fn, args = session.upload, (job.local, job.remote)
        for attempt in (1, 2):
            try:
                result = fn(*args, binary=job.binary, policy=job.policy,
                            progress=progress, cancel=self.cancel_event)
                break
            except Exception as exc:
                if attempt == 2 or not FTPSession.is_connection_error(exc):
                    raise
                self._log(f"Connection lost during {job.name} ({describe_error(exc)}), retrying ...")
                session.close(polite=False)  # the retry reconnects (and resumes if allowed)
                start, base = time.monotonic(), None
        job.state = "skipped" if result == "skipped" else "done"

    def _child(self, parent, local, remote, is_dir, size):
        return TransferJob(next(self._ids), parent.direction, local, remote, is_dir, size,
                           parent=parent.id, binary=parent.binary, policy=parent.policy)

    def _expand(self, job):
        session = self.session
        children = []
        if job.direction == "down":
            os.makedirs(job.local, exist_ok=True)
            entries = sorted(session.listdir(job.remote),
                             key=lambda e: (not e.is_dir, e.name.casefold()))
            for e in entries:
                if not is_safe_name(e.name):
                    self._log(f"Skipping suspicious file name from server: {e.name!r}")
                    continue
                children.append(self._child(
                    job, os.path.join(job.local, e.name), posixpath.join(job.remote, e.name),
                    e.is_dir and not e.is_link, e.size))
        else:
            try:
                session.mkdir(job.remote)
            except ftplib.error_perm:
                pass  # most likely it exists already
            with os.scandir(job.local) as it:
                local_entries = sorted(
                    it, key=lambda d: (not d.is_dir(follow_symlinks=False), d.name.casefold()))
            for d in local_entries:
                remote = posixpath.join(job.remote, d.name)
                if d.is_dir(follow_symlinks=False):  # symlinked folders are skipped (loops)
                    children.append(self._child(job, d.path, remote, True, None))
                elif d.is_file():
                    children.append(self._child(job, d.path, remote, False, d.stat().st_size))
        if self.cancel_event.is_set():
            raise TransferCancelled()
        with self.cond:
            for child in children:
                self._notify("job_added", child)
            self.jobs.extendleft(reversed(children))  # run them before anything queued later
        job.state = "done"
        job.message = f"{len(children)} item{'s' if len(children) != 1 else ''}"


# ---------------------------------------------------------------------------
# Bookmarks (no passwords are stored)
# ---------------------------------------------------------------------------

def load_bookmarks():
    try:
        with open(BOOKMARKS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [b for b in data if isinstance(b, dict) and b.get("name") and b.get("host")]


def save_bookmarks(bookmarks):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = BOOKMARKS_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(bookmarks, fh, indent=2)
    os.replace(tmp, BOOKMARKS_FILE)


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

class Worker:
    """Runs callables one after another on a background thread. Results and
    errors are handed back to the Tk thread through `post`."""

    def __init__(self, post):
        self.post = post
        self.tasks = queue.Queue()
        threading.Thread(target=self._loop, name="browse", daemon=True).start()

    def submit(self, fn, on_done=None, on_error=None):
        self.tasks.put((fn, on_done, on_error))

    def _loop(self):
        while True:
            fn, on_done, on_error = self.tasks.get()
            try:
                result = fn()
            except Exception as exc:
                if on_error:
                    self.post(on_error, exc)
                else:
                    traceback.print_exc()
            else:
                if on_done:
                    self.post(on_done, result)


def make_icons(zoom=1):
    folder = tk.PhotoImage(width=16, height=16)
    folder.put("#b07d10", to=(1, 2, 7, 4))
    folder.put("#b07d10", to=(1, 3, 15, 14))
    folder.put("#f4c542", to=(2, 5, 14, 13))
    page = tk.PhotoImage(width=16, height=16)
    page.put("#7a7a7a", to=(3, 1, 13, 15))
    page.put("#ffffff", to=(4, 2, 12, 14))
    for y in (5, 8, 11):
        page.put("#a8a8a8", to=(6, y, 11, y + 1))
    up = tk.PhotoImage(width=16, height=16)
    for i in range(6):  # a small upward arrow
        up.put("#5a7fa8", to=(8 - i, 3 + i, 9 + i, 4 + i))
    up.put("#5a7fa8", to=(7, 8, 10, 14))
    icons = {"folder": folder, "file": page, "up": up}
    for kind in ("folder", "file"):
        link = icons[kind].copy()
        link.put("#2f80ed", to=(0, 11, 5, 16))  # blue corner marks a symlink
        icons[kind + "_link"] = link
    if zoom > 1:
        icons = {k: v.zoom(zoom) for k, v in icons.items()}
    return icons


class FilePane:
    """A folder listing with a path bar and action buttons. LocalPane and
    RemotePane fill in what the actions actually do."""

    title = ""
    transfer_label = ""

    def __init__(self, master, app):
        self.app = app
        self.path = ""
        self.entries = {}          # tree item id -> FileEntry
        self._raw = []
        self.sort_col, self.sort_rev = "name", False
        self._drag = None

        self.frame = ttk.Frame(master, padding=4)
        head = ttk.Frame(self.frame)
        head.pack(fill="x")
        ttk.Label(head, text=self.title, style="Header.TLabel").pack(side="left")
        self.count_label = ttk.Label(head, style="Dim.TLabel")
        self.count_label.pack(side="left", padx=(10, 0))
        self._add_header_widgets(head)

        nav = ttk.Frame(self.frame)
        nav.pack(fill="x", pady=4)
        ttk.Button(nav, text="Up", width=4, command=self.go_up).pack(side="left")
        self._add_nav_widgets(nav)
        self.path_var = tk.StringVar()
        entry = ttk.Entry(nav, textvariable=self.path_var)
        entry.pack(side="left", fill="x", expand=True, padx=4)
        entry.bind("<Return>", lambda e: self.navigate(self.path_var.get().strip()))
        ttk.Button(nav, text="Refresh", command=self.refresh).pack(side="left")

        body = ttk.Frame(self.frame)
        body.pack(fill="both", expand=True)
        self.tree = tree = ttk.Treeview(body, columns=("size", "modified"), height=8,
                                        selectmode="extended")
        tree.heading("#0", anchor="w", command=lambda: self.sort_by("name"))
        tree.heading("size", anchor="e", command=lambda: self.sort_by("size"))
        tree.heading("modified", anchor="w", command=lambda: self.sort_by("modified"))
        tree.column("#0", width=260, minwidth=120, stretch=True)
        tree.column("size", width=90, minwidth=60, anchor="e", stretch=False)
        tree.column("modified", width=135, minwidth=80, stretch=False)
        ysb = ttk.Scrollbar(body, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=ysb.set)
        tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")
        self._update_headings()

        buttons = ttk.Frame(self.frame)
        buttons.pack(fill="x", pady=(4, 0))
        ttk.Button(buttons, text=self.transfer_label, style="Accent.TButton",
                   command=self.transfer_selected).pack(side="left")
        ttk.Button(buttons, text="New folder", command=self.new_folder).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Rename", command=self.rename_selected).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Delete", command=self.delete_selected).pack(side="left", padx=(6, 0))

        self.menu = tk.Menu(tree, tearoff=0)
        self.menu.add_command(label=self.transfer_label, command=self.transfer_selected)
        self.menu.add_separator()
        self.menu.add_command(label="New folder", command=self.new_folder)
        self.menu.add_command(label="Rename", command=self.rename_selected, accelerator="F2")
        self.menu.add_command(label="Delete", command=self.delete_selected, accelerator="Del")
        self.menu.add_separator()
        self.menu.add_command(label="Refresh", command=self.refresh, accelerator="F5")

        tree.bind("<Double-1>", self._on_double_click)
        tree.bind("<Return>", lambda e: self.activate(tree.focus()))
        tree.bind("<BackSpace>", lambda e: self.go_up())
        tree.bind("<Delete>", lambda e: self.delete_selected())
        tree.bind("<F2>", lambda e: self.rename_selected())
        tree.bind("<F5>", lambda e: self.refresh())
        tree.bind("<Control-a>", lambda e: (tree.selection_set(list(self.entries)), "break")[1])
        tree.bind("<Button-3>", self._popup)
        tree.bind("<ButtonPress-1>", self._drag_start, add="+")
        tree.bind("<B1-Motion>", self._drag_motion, add="+")
        tree.bind("<ButtonRelease-1>", self._drag_end, add="+")

    # -- to be provided by subclasses ---------------------------------------
    def _add_header_widgets(self, parent): pass
    def _add_nav_widgets(self, parent): pass
    def navigate(self, path): raise NotImplementedError
    def refresh(self): raise NotImplementedError
    def go_up(self): raise NotImplementedError
    def join(self, name): raise NotImplementedError
    def has_parent(self): raise NotImplementedError
    def transfer(self, entries): raise NotImplementedError
    def new_folder(self): raise NotImplementedError
    def rename_selected(self): raise NotImplementedError
    def delete_selected(self): raise NotImplementedError

    # -- display ----------------------------------------------------------------
    def show(self, path, entries):
        """Show `entries` for `path`. Re-showing the same folder keeps the
        selection and scroll position."""
        same = path == self.path
        keep = {e.name for e in self.selected_entries()} if same else set()
        yview = self.tree.yview()[0] if same else 0.0
        self.path = path
        self.path_var.set(path)
        self._raw = list(entries)
        self._render(keep)
        self.tree.yview_moveto(yview)

    def _render(self, keep=()):
        tree, icons = self.tree, self.app.icons
        tree.delete(*tree.get_children())
        self.entries.clear()
        if self.has_parent():
            tree.insert("", "end", iid="..", text="..", image=icons["up"], values=("", ""))
        keys = {
            "name": lambda e: e.name.casefold(),
            "size": lambda e: (e.size or 0, e.name.casefold()),
            "modified": lambda e: (e.modified or datetime.min, e.name.casefold()),
        }
        key = keys[self.sort_col]
        dirs = sorted((e for e in self._raw if e.is_dir), key=key, reverse=self.sort_rev)
        files = sorted((e for e in self._raw if not e.is_dir), key=key, reverse=self.sort_rev)
        selected = []
        for n, e in enumerate(dirs + files):
            iid = f"e{n}"
            icon = ("folder" if e.is_dir else "file") + ("_link" if e.is_link else "")
            tree.insert("", "end", iid=iid, text=e.name, image=icons[icon],
                        values=("" if e.is_dir else human_size(e.size), fmt_time(e.modified)))
            self.entries[iid] = e
            if e.name in keep:
                selected.append(iid)
        if selected:
            tree.selection_set(selected)
            tree.focus(selected[0])
        total = sum(e.size or 0 for e in files)
        self.count_label.configure(
            text=f"{len(dirs)} folders, {len(files)} files, {human_size(total)}")

    def sort_by(self, col):
        if self.sort_col == col:
            self.sort_rev = not self.sort_rev
        else:
            self.sort_col, self.sort_rev = col, False
        self._update_headings()
        self._render({e.name for e in self.selected_entries()})

    def _update_headings(self):
        for col, label in (("name", "Name"), ("size", "Size"), ("modified", "Modified")):
            arrow = (" ▼" if self.sort_rev else " ▲") if col == self.sort_col else ""
            self.tree.heading("#0" if col == "name" else col, text=label + arrow)

    def selected_entries(self):
        return [self.entries[i] for i in self.tree.selection() if i in self.entries]

    # -- interaction -------------------------------------------------------------
    def activate(self, iid):
        if iid == "..":
            self.go_up()
            return
        entry = self.entries.get(iid)
        if entry is None:
            return
        if entry.is_dir or (entry.is_link and isinstance(self, RemotePane)):
            self.navigate(self.join(entry.name))
        else:
            self.transfer([entry])

    def _on_double_click(self, event):
        if self.tree.identify_region(event.x, event.y) in ("tree", "cell"):
            iid = self.tree.identify_row(event.y)
            if iid:
                self.activate(iid)

    def transfer_selected(self):
        entries = self.selected_entries()
        if not entries:
            self.app.set_status("Select one or more files or folders first.")
            return
        self.transfer(entries)

    def single_selection(self):
        entries = self.selected_entries()
        if len(entries) != 1:
            self.app.set_status("Select exactly one item to rename.")
            return None
        return entries[0]

    def _popup(self, event):
        iid = self.tree.identify_row(event.y)
        if iid and iid not in self.tree.selection():
            self.tree.selection_set(iid)
            self.tree.focus(iid)
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    # Drag the selection onto the other pane to transfer it.
    def _drag_start(self, event):
        self._drag = (event.x, event.y, False)

    def _drag_motion(self, event):
        if not self._drag or self._drag[2]:
            return
        x, y, _ = self._drag
        if abs(event.x - x) + abs(event.y - y) > 10 and self.selected_entries():
            self._drag = (x, y, True)
            self.tree.configure(cursor="hand2")

    def _drag_end(self, event):
        drag, self._drag = self._drag, None
        if not drag or not drag[2]:
            return
        self.tree.configure(cursor="")
        target = self.tree.winfo_containing(event.x_root, event.y_root)
        other = str(self.app.other_pane(self).frame)
        if target is not None and (str(target) == other or str(target).startswith(other + ".")):
            self.transfer(self.selected_entries())


class LocalPane(FilePane):
    title = "This computer"
    transfer_label = "Upload →"

    def _add_header_widgets(self, parent):
        self.hidden_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(parent, text="Show hidden files", variable=self.hidden_var,
                        command=self.refresh).pack(side="right")

    def _add_nav_widgets(self, parent):
        ttk.Button(parent, text="Home", width=6,
                   command=lambda: self.navigate("~")).pack(side="left", padx=(4, 0))

    def navigate(self, path):
        path = os.path.abspath(os.path.expanduser(path or "~"))
        try:
            entries = list_local(path, self.hidden_var.get())
        except OSError as exc:
            self.path_var.set(self.path)
            self.app.error("Cannot open folder", describe_error(exc))
            return
        self.show(path, entries)

    def refresh(self):
        self.navigate(self.path)

    def go_up(self):
        self.navigate(os.path.dirname(self.path))

    def join(self, name):
        return os.path.join(self.path, name)

    def has_parent(self):
        return os.path.dirname(self.path) != self.path

    def transfer(self, entries):
        self.app.upload(entries)

    def new_folder(self):
        name = self.app.ask_name("New folder", "Name of the new folder:")
        if not name:
            return
        try:
            os.mkdir(self.join(name))
        except OSError as exc:
            self.app.error("Could not create folder", describe_error(exc))
        self.refresh()

    def rename_selected(self):
        entry = self.single_selection()
        if not entry:
            return
        new = self.app.ask_name("Rename", f"New name for '{entry.name}':", entry.name)
        if not new or new == entry.name:
            return
        if os.path.lexists(self.join(new)):
            self.app.error("Rename", f"'{new}' already exists.")
            return
        try:
            os.rename(self.join(entry.name), self.join(new))
        except OSError as exc:
            self.app.error("Rename failed", describe_error(exc))
        self.refresh()

    def delete_selected(self):
        entries = self.selected_entries()
        if not entries:
            return
        what = f"'{entries[0].name}'" if len(entries) == 1 else f"{len(entries)} items"
        extra = "\n\nFolders are deleted with everything inside them." if any(
            e.is_dir for e in entries) else ""
        if not messagebox.askyesno(
                "Delete from this computer",
                f"Permanently delete {what} from this computer?{extra}\n\nThis cannot be undone.",
                icon="warning", parent=self.app.root):
            return
        errors = []
        for e in entries:
            path = self.join(e.name)
            try:
                if e.is_dir and not e.is_link:
                    shutil.rmtree(path)
                else:
                    os.remove(path)
            except OSError as exc:
                errors.append(f"{e.name}: {describe_error(exc)}")
        if errors:
            self.app.error("Some items could not be deleted", "\n".join(errors[:15]))
        self.refresh()


class RemotePane(FilePane):
    title = "Server"
    transfer_label = "← Download"

    def navigate(self, path):
        if path:
            self.app.remote_chdir(path)

    def refresh(self):
        self.app.remote_refresh()

    def go_up(self):
        if self.has_parent():
            self.navigate(posixpath.dirname(self.path.rstrip("/")) or "/")

    def join(self, name):
        return posixpath.join(self.path, name)

    def has_parent(self):
        return self.path not in ("", "/")

    def transfer(self, entries):
        self.app.download(entries)

    def new_folder(self):
        self.app.remote_mkdir()

    def rename_selected(self):
        entry = self.single_selection()
        if entry:
            self.app.remote_rename(entry)

    def delete_selected(self):
        entries = self.selected_entries()
        if entries:
            self.app.remote_delete(entries)

    def clear(self, message="Not connected"):
        self.path = ""
        self.path_var.set("")
        self._raw = []
        self._render()
        self.tree.insert("", "end", iid="__info__", text=message, values=("", ""))
        self.count_label.configure(text="")


class App:
    def __init__(self, root, zoom=1):
        self.root = root
        self.ui_queue = queue.Queue()
        self.session = None           # FTPSession used for browsing (on self.browse's thread)
        self.browse = Worker(self.post)
        self.transfers = TransferManager(self.post, listener=self, log=self.log_threadsafe)
        self.bookmarks = load_bookmarks()
        self.icons = make_icons(zoom)
        self.jobs = {}
        self._busy_count = 0
        self._reset_batch()

        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("1200x780")
        root.minsize(900, 600)

        self.host_var = tk.StringVar()
        self.port_var = tk.StringVar(value="21")
        self.user_var = tk.StringVar()
        self.pass_var = tk.StringVar()
        self.anon_var = tk.BooleanVar(value=False)
        self.passive_var = tk.BooleanVar(value=True)
        self.tls_var = tk.BooleanVar(value=False)
        self.verify_var = tk.BooleanVar(value=True)
        self.type_var = tk.StringVar(value="binary")
        self.policy_var = tk.StringVar(value=POLICY_LABELS[POLICY_RESUME])
        self.passive_var.trace_add("write", self._passive_changed)

        self._build_menu()
        self._build_ui()
        self._update_form_state()
        self.local.navigate("~")
        self.remote.clear()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(30, self._pump)

    # -- thread plumbing ------------------------------------------------------------
    def post(self, fn, *args):
        """Thread-safe: run fn(*args) on the Tk thread."""
        self.ui_queue.put((fn, args))

    def _pump(self):
        try:
            for _ in range(500):
                fn, args = self.ui_queue.get_nowait()
                try:
                    fn(*args)
                except Exception:
                    traceback.print_exc()
        except queue.Empty:
            pass
        self.root.after(30, self._pump)

    # -- layout ------------------------------------------------------------------------
    def _build_menu(self):
        menubar = tk.Menu(self.root)
        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="Connect / Disconnect", command=self.toggle_connection)
        file_menu.add_separator()
        file_menu.add_command(label="Quit", command=self.on_close, accelerator="Ctrl+Q")
        menubar.add_cascade(label="File", menu=file_menu)
        self.bm_menu = tk.Menu(menubar, tearoff=0)
        self._bm_delete_menu = None
        menubar.add_cascade(label="Bookmarks", menu=self.bm_menu)
        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="Keyboard shortcuts", command=self._show_shortcuts)
        help_menu.add_command(label="About", command=lambda: messagebox.showinfo(
            f"About {APP_NAME}", f"{APP_NAME}  version {APP_VERSION}\n\n"
            "A small FTP / FTPS client written in Python and Tk.\n\n"
            f"Made by {APP_AUTHOR}",
            parent=self.root))
        menubar.add_cascade(label="Help", menu=help_menu)
        self.root.configure(menu=menubar)
        self.root.bind_all("<Control-q>", lambda e: self.on_close())
        self._rebuild_bookmarks_menu()

    def _build_ui(self):
        root = self.root
        bar = ttk.Frame(root, padding=(8, 8, 8, 4))
        bar.pack(fill="x")
        ttk.Label(bar, text="Host").grid(row=0, column=0, sticky="w")
        host = ttk.Entry(bar, textvariable=self.host_var, width=28)
        host.grid(row=0, column=1, sticky="ew", padx=(4, 12))
        ttk.Label(bar, text="Port").grid(row=0, column=2)
        port = ttk.Entry(bar, textvariable=self.port_var, width=6)
        port.grid(row=0, column=3, padx=(4, 12))
        ttk.Label(bar, text="User").grid(row=0, column=4)
        self.user_entry = ttk.Entry(bar, textvariable=self.user_var, width=16)
        self.user_entry.grid(row=0, column=5, padx=(4, 12))
        ttk.Label(bar, text="Password").grid(row=0, column=6)
        self.pass_entry = ttk.Entry(bar, textvariable=self.pass_var, show="*", width=16)
        self.pass_entry.grid(row=0, column=7, padx=(4, 12))
        self.connect_btn = ttk.Button(bar, text="Connect", style="Accent.TButton", width=12,
                                      command=self.toggle_connection)
        self.connect_btn.grid(row=0, column=8)
        bar.columnconfigure(1, weight=1)
        for widget in (host, port, self.user_entry, self.pass_entry):
            widget.bind("<Return>", lambda e: None if self.session else self.connect())

        opts = ttk.Frame(root, padding=(8, 0, 8, 6))
        opts.pack(fill="x")
        ttk.Checkbutton(opts, text="Anonymous", variable=self.anon_var,
                        command=self._update_form_state).pack(side="left")
        ttk.Checkbutton(opts, text="Passive mode", variable=self.passive_var).pack(side="left", padx=(12, 0))
        ttk.Checkbutton(opts, text="FTPS (explicit TLS)", variable=self.tls_var,
                        command=self._update_form_state).pack(side="left", padx=(12, 0))
        self.verify_check = ttk.Checkbutton(opts, text="Verify certificate", variable=self.verify_var)
        self.verify_check.pack(side="left", padx=(6, 0))
        ttk.Separator(opts, orient="vertical").pack(side="left", fill="y", padx=12)
        ttk.Label(opts, text="Transfer type:").pack(side="left")
        ttk.Radiobutton(opts, text="Binary", value="binary", variable=self.type_var).pack(side="left", padx=(4, 0))
        ttk.Radiobutton(opts, text="ASCII", value="ascii", variable=self.type_var).pack(side="left", padx=(4, 0))
        ttk.Separator(opts, orient="vertical").pack(side="left", fill="y", padx=12)
        ttk.Label(opts, text="If file exists:").pack(side="left")
        ttk.Combobox(opts, textvariable=self.policy_var, values=list(POLICY_LABELS.values()),
                     state="readonly", width=30).pack(side="left", padx=(4, 0))

        # Packed before the panes so it never gets squeezed out on small windows.
        self.status_var = tk.StringVar(value=f"{APP_NAME} {APP_VERSION} by {APP_AUTHOR} - ready.")
        ttk.Label(root, textvariable=self.status_var, style="Status.TLabel",
                  anchor="w").pack(fill="x", side="bottom")

        vpaned = ttk.PanedWindow(root, orient="vertical")
        vpaned.pack(fill="both", expand=True, padx=4)
        hpaned = ttk.PanedWindow(vpaned, orient="horizontal")
        self.local = LocalPane(hpaned, self)
        self.remote = RemotePane(hpaned, self)
        hpaned.add(self.local.frame, weight=1)
        hpaned.add(self.remote.frame, weight=1)
        vpaned.add(hpaned, weight=3)

        self.notebook = ttk.Notebook(vpaned)
        vpaned.add(self.notebook, weight=1)
        self._build_transfers_tab()
        self._build_log_tab()

    def _build_transfers_tab(self):
        tab = ttk.Frame(self.notebook, padding=4)
        self.transfers_tab = tab
        self.notebook.add(tab, text="Transfers")
        body = ttk.Frame(tab)
        body.pack(fill="both", expand=True)
        cols = ("direction", "size", "progress", "status", "path")
        self.queue_tree = qt = ttk.Treeview(body, columns=cols, height=6, selectmode="extended")
        for col, text, width, stretch, anchor in (
                ("#0", "File", 220, False, "w"), ("direction", "Direction", 95, False, "w"),
                ("size", "Size", 85, False, "e"), ("progress", "Progress", 75, False, "e"),
                ("status", "Status", 220, False, "w"), ("path", "From → To", 300, True, "w")):
            qt.heading(col, text=text, anchor=anchor)
            qt.column(col, width=width, minwidth=50, stretch=stretch, anchor=anchor)
        qt.tag_configure("error", foreground="#c62828")
        qt.tag_configure("done", foreground="#2e7d32")
        qt.tag_configure("muted", foreground="#808080")
        ysb = ttk.Scrollbar(body, orient="vertical", command=qt.yview)
        qt.configure(yscrollcommand=ysb.set)
        qt.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")

        bottom = ttk.Frame(tab)
        bottom.pack(fill="x", pady=(4, 0))
        self.progress_label = ttk.Label(bottom, text="No transfers running.")
        self.progress_label.pack(side="top", anchor="w")
        row = ttk.Frame(bottom)
        row.pack(fill="x", pady=(2, 0))
        self.progress_bar = ttk.Progressbar(row, mode="determinate", maximum=100)
        self.progress_bar.pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Cancel current", command=self.transfers.cancel_current).pack(side="left", padx=(8, 0))
        ttk.Button(row, text="Cancel all", command=self.transfers.cancel_all).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Clear finished", command=self.clear_finished).pack(side="left", padx=(6, 0))

    def _build_log_tab(self):
        tab = ttk.Frame(self.notebook, padding=4)
        self.notebook.add(tab, text="Log")
        body = ttk.Frame(tab)
        body.pack(fill="both", expand=True)
        self.log_text = tk.Text(body, height=6, wrap="none", font="TkFixedFont",
                                state="disabled", borderwidth=0)
        ysb = ttk.Scrollbar(body, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=ysb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")
        self.log_text.tag_configure("cmd", foreground="#1565c0")
        self.log_text.tag_configure("err", foreground="#c62828")
        self.log_text.tag_configure("dim", foreground="#808080")
        ttk.Button(tab, text="Clear log", command=self._clear_log).pack(anchor="e", pady=(4, 0))

    # -- small UI helpers ---------------------------------------------------------------
    def set_status(self, text):
        self.status_var.set(text)

    def error(self, title, message):
        messagebox.showerror(title, message, parent=self.root)

    def ask_name(self, title, prompt, initial=""):
        name = simpledialog.askstring(title, prompt, initialvalue=initial, parent=self.root)
        if name is None:
            return None
        name = name.strip()
        if not name:
            return None
        if not is_safe_name(name):
            self.error(title, "Names cannot be '.' or '..' or contain '/' or '\\'.")
            return None
        return name

    def other_pane(self, pane):
        return self.remote if pane is self.local else self.local

    def _busy(self, delta, text=None):
        self._busy_count = max(0, self._busy_count + delta)
        self.root.configure(cursor="watch" if self._busy_count else "")
        if text:
            self.set_status(text)

    def log(self, msg):
        body = msg.split("] ", 1)[-1]
        if body.startswith("> "):
            tag = "cmd"
        elif body[:3] in ("< 4", "< 5") or body.startswith(("Error", "Connection lost")):
            tag = "err"
        else:
            tag = None
        text = self.log_text
        text.configure(state="normal")
        text.insert("end", time.strftime("%H:%M:%S "), "dim")
        text.insert("end", msg + "\n", tag)
        lines = int(text.index("end-1c").split(".")[0])
        if lines > 4000:
            text.delete("1.0", f"{lines - 3000}.0")
        text.configure(state="disabled")
        text.see("end")

    def log_threadsafe(self, msg):
        self.post(self.log, msg)

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _show_shortcuts(self):
        messagebox.showinfo("Keyboard shortcuts", "\n".join((
            "Double-click / Enter   open folder, or transfer file",
            "Backspace                  go up one folder",
            "F5                              refresh",
            "F2                              rename",
            "Delete                       delete",
            "Ctrl+A                       select all",
            "Right-click                 more actions",
            "Drag & drop               drag files onto the other side to transfer",
            "Ctrl+Q                       quit")), parent=self.root)

    # -- connection ------------------------------------------------------------------
    def _update_form_state(self):
        anon = self.anon_var.get()
        for entry in (self.user_entry, self.pass_entry):
            entry.configure(state="disabled" if anon else "normal")
        self.verify_check.configure(state="normal" if self.tls_var.get() else "disabled")

    def _passive_changed(self, *_):
        if self.session:  # shared with the transfer connection, applied on the next command
            self.session.info.passive = self.passive_var.get()

    def _conn_info_from_form(self):
        host = self.host_var.get().strip()
        port_text = self.port_var.get().strip() or "21"
        user = self.user_var.get().strip()
        password = self.pass_var.get()
        tls = self.tls_var.get()
        initial_dir = ""
        if "://" in host:  # accept ftp://user@host:port/path
            try:
                url = urlsplit(host)
                url_port = url.port
            except ValueError:
                raise ValueError("That address doesn't look valid.") from None
            if url.scheme.lower() == "ftps":
                tls = True
                self.tls_var.set(True)
            host = url.hostname or ""
            self.host_var.set(host)
            if url_port:
                port_text = str(url_port)
                self.port_var.set(port_text)
            if url.username:
                user = unquote(url.username)
                self.user_var.set(user)
                self.anon_var.set(False)
                self._update_form_state()
            if url.password:
                password = unquote(url.password)
                self.pass_var.set(password)
            if url.path not in ("", "/"):
                initial_dir = unquote(url.path)
        if not host:
            raise ValueError("Please enter a server address.")
        try:
            port = int(port_text)
            if not 0 < port < 65536:
                raise ValueError
        except ValueError:
            raise ValueError("The port must be a number between 1 and 65535.") from None
        if self.anon_var.get() or not user:
            user, password = "anonymous", ""
        return ConnInfo(host, port, user, password, self.passive_var.get(), tls,
                        self.verify_var.get(), initial_dir)

    def toggle_connection(self):
        if self.session:
            self.disconnect()
        else:
            self.connect()

    def connect(self, initial_dir=""):
        if self.session or str(self.connect_btn["state"]) == "disabled":
            return
        try:
            info = self._conn_info_from_form()
        except ValueError as exc:
            self.error(APP_NAME, str(exc))
            return
        if initial_dir:
            info.initial_dir = initial_dir
        session = FTPSession(info, log=self.log_threadsafe, tag="browse")
        self.connect_btn.configure(state="disabled", text="Connecting…")
        self._busy(+1, f"Connecting to {info.host}:{info.port} …")

        def work():
            session.connect()
            try:
                return session.cwd, session.listdir(session.cwd), None
            except Exception as exc:  # logged in, but listing failed (often a passive/active issue)
                return session.cwd, [], exc

        def done(result):
            self._busy(-1)
            cwd, entries, list_error = result
            self.session = session
            self.transfers.set_connection(info)
            self.connect_btn.configure(state="normal", text="Disconnect")
            self.remote.show(cwd, entries)
            secure = " (TLS)" if info.tls else ""
            self.set_status(f"Connected to {info.host}{secure} as {info.user}.")
            self.root.title(f"{APP_NAME} {APP_VERSION} — {info.user}@{info.host}")
            if list_error:
                hint = ("Try turning Passive mode " + ("off" if info.passive else "on") + ".")
                self.error("Listing failed",
                           f"Connected, but the folder listing failed:\n{describe_error(list_error)}\n\n{hint}")

        def failed(exc):
            self._busy(-1)
            session.close(polite=False)
            self.connect_btn.configure(state="normal", text="Connect")
            self.set_status("Connection failed.")
            self.log(f"Error: {describe_error(exc)}")
            self.error("Connection failed", describe_error(exc))

        self.browse.submit(work, done, failed)

    def disconnect(self, ask=True):
        session = self.session
        if session is None:
            return True
        if ask and self.transfers.busy and not messagebox.askyesno(
                "Disconnect", "Transfers are still running. Cancel them and disconnect?",
                parent=self.root):
            return False
        self.session = None
        self.transfers.set_connection(None)
        self.browse.submit(session.close)  # sends QUIT in the background
        self.remote.clear()
        self.connect_btn.configure(text="Connect")
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        self.set_status("Disconnected.")
        return True

    # -- remote operations (run on the browse thread) ---------------------------
    def remote_task(self, work, *, done=None, busy="Working …", error_title="Error"):
        """Run work(session) in the background, then re-list the current folder."""
        session = self.session
        if session is None:
            self.set_status("Not connected.")
            return
        self._busy(+1, busy)

        def job():
            result = work(session)
            return result, session.cwd, session.listdir(session.cwd)

        def ok(res):
            self._busy(-1)
            if session is not self.session:
                return  # disconnected in the meantime
            result, cwd, entries = res
            self.remote.show(cwd, entries)
            self.set_status(f"{cwd}")
            if done:
                done(result)

        def failed(exc):
            self._busy(-1)
            if session is not self.session:
                return
            self.remote.path_var.set(self.remote.path)
            msg = describe_error(exc)
            self.log(f"Error: {msg}")
            self.set_status(msg)
            if error_title:
                self.error(error_title, msg)

        self.browse.submit(job, ok, failed)

    def remote_chdir(self, path):
        self.remote_task(lambda s: s.chdir(path), busy=f"Opening {path} …",
                         error_title="Cannot open folder")

    def remote_refresh(self, quiet=False):
        self.remote_task(lambda s: None, busy="Refreshing …",
                         error_title=None if quiet else "Refresh failed")

    def remote_mkdir(self):
        if not self.session:
            self.set_status("Not connected.")
            return
        name = self.ask_name("New folder", "Name of the new folder on the server:")
        if name:
            path = self.remote.join(name)
            self.remote_task(lambda s: s.mkdir(path), busy=f"Creating {name} …",
                             error_title="Could not create folder")

    def remote_rename(self, entry):
        new = self.ask_name("Rename", f"New name for '{entry.name}':", entry.name)
        if not new or new == entry.name:
            return
        old_path, new_path = self.remote.join(entry.name), self.remote.join(new)
        self.remote_task(lambda s: s.rename(old_path, new_path), busy="Renaming …",
                         error_title="Rename failed")

    def remote_delete(self, entries):
        what = f"'{entries[0].name}'" if len(entries) == 1 else f"{len(entries)} items"
        extra = "\n\nFolders are deleted with everything inside them." if any(
            e.is_dir for e in entries) else ""
        if not messagebox.askyesno("Delete from server",
                                   f"Delete {what} from the server?{extra}\n\nThis cannot be undone.",
                                   icon="warning", parent=self.root):
            return
        targets = [(e, self.remote.join(e.name)) for e in entries]

        def work(s):
            errors = []
            for e, path in targets:
                try:
                    if e.is_dir and not e.is_link:
                        s.remove_tree(path)
                    else:
                        s.delete(path)
                except ftplib.Error as exc:
                    errors.append(f"{e.name}: {describe_error(exc)}")
            return errors

        def done(errors):
            if errors:
                self.error("Some items could not be deleted", "\n".join(errors[:15]))

        self.remote_task(work, done=done, busy=f"Deleting {what} …", error_title="Delete failed")

    # -- transfers --------------------------------------------------------------
    def _transfer_options(self):
        policy = next((k for k, v in POLICY_LABELS.items() if v == self.policy_var.get()),
                      POLICY_RESUME)
        return {"binary": self.type_var.get() == "binary", "policy": policy}

    def upload(self, entries):
        if not self.session:
            self.set_status("Connect to a server first.")
            return
        opts = self._transfer_options()
        for e in entries:
            self.transfers.enqueue("up", self.local.join(e.name), self.remote.join(e.name),
                                   is_dir=e.is_dir, size=e.size, **opts)
        self.notebook.select(self.transfers_tab)

    def download(self, entries):
        if not self.session:
            self.set_status("Connect to a server first.")
            return
        opts = self._transfer_options()
        for e in entries:
            if not is_safe_name(e.name):
                self.log(f"Error: refusing to download suspicious name {e.name!r}")
                continue
            self.transfers.enqueue("down", self.local.join(e.name), self.remote.join(e.name),
                                   is_dir=e.is_dir and not e.is_link, size=e.size, **opts)
        self.notebook.select(self.transfers_tab)

    # TransferManager listener methods (called on the Tk thread via post)
    def _reset_batch(self):
        self.batch_total = 0
        self.batch_stats = {}
        self._counted = set()

    def _job_values(self, job):
        direction = "↓ Download" if job.direction == "down" else "↑ Upload"
        if job.is_dir:
            size = progress = ""
        else:
            size = human_size(job.size)
            if job.state == "done":
                progress = "100%"
            elif job.size and job.done:
                progress = f"{min(100, job.done * 100 // job.size)}%"
            else:
                progress = ""
        status = {
            "queued": "Queued",
            "running": "Listing folder…" if job.is_dir else "Transferring…",
            "done": f"Done ({job.message})" if job.message else "Done",
            "skipped": "Skipped (already there)",
            "cancelled": "Cancelled",
            "error": f"Error: {job.message}",
        }[job.state]
        path = (f"{job.remote}  →  {job.local}" if job.direction == "down"
                else f"{job.local}  →  {job.remote}")
        return direction, size, progress, status, path

    def _job_tags(self, job):
        return {"error": ("error",), "done": ("done",), "skipped": ("muted",),
                "cancelled": ("muted",)}.get(job.state, ())

    def job_added(self, job):
        self.jobs[job.id] = job
        parent = f"j{job.parent}" if job.parent else ""
        if parent and not self.queue_tree.exists(parent):
            parent = ""
        icon = self.icons["folder" if job.is_dir else "file"]
        self.queue_tree.insert(parent, "end", iid=f"j{job.id}", text=job.name, image=icon,
                               values=self._job_values(job), tags=self._job_tags(job))
        if not job.is_dir:
            self.batch_total += 1

    def job_changed(self, job):
        iid = f"j{job.id}"
        if self.queue_tree.exists(iid):
            self.queue_tree.item(iid, values=self._job_values(job), tags=self._job_tags(job))
        if job.is_dir:
            return
        if job.state == "running":
            verb = "Downloading" if job.direction == "down" else "Uploading"
            self.progress_label.configure(text=f"{verb} {job.name} …")
            self.progress_bar.configure(value=0)
        elif job.finished and job.id not in self._counted:
            self._counted.add(job.id)
            self.batch_stats[job.state] = self.batch_stats.get(job.state, 0) + 1

    def job_progress(self, job, done, total, speed):
        iid = f"j{job.id}"
        if self.queue_tree.exists(iid):
            self.queue_tree.item(iid, values=self._job_values(job))
        pct = done * 100 / total if total else 0
        self.progress_bar.configure(value=pct)
        eta = (total - done) / speed if total and speed > 0 else None
        verb = "Downloading" if job.direction == "down" else "Uploading"
        self.progress_label.configure(text=(
            f"{verb} {job.name}  —  {human_size(done)} of {human_size(total) or '?'}"
            f"  —  {human_size(speed)}/s  —  ETA {fmt_duration(eta)}"
            f"  —  file {len(self._counted) + 1} of {self.batch_total}"))

    def queue_idle(self):
        stats = self.batch_stats
        parts = [f"{stats.get('done', 0)} transferred"]
        for key, label in (("skipped", "skipped"), ("error", "failed"), ("cancelled", "cancelled")):
            if stats.get(key):
                parts.append(f"{stats[key]} {label}")
        self.progress_label.configure(text="Queue finished: " + ", ".join(parts) + ".")
        self.progress_bar.configure(value=0)
        self.set_status("Transfers finished" + (" with errors (see Transfers tab)." if stats.get("error") else "."))
        self._reset_batch()
        self.local.refresh()
        if self.session:
            self.remote_refresh(quiet=True)

    def clear_finished(self):
        qt = self.queue_tree

        def finished(iid):
            job = self.jobs.get(int(iid[1:]))
            return job is not None and job.finished and all(finished(c) for c in qt.get_children(iid))

        def forget(iid):
            for child in qt.get_children(iid):
                forget(child)
            self.jobs.pop(int(iid[1:]), None)

        for iid in qt.get_children(""):
            if finished(iid):
                forget(iid)
                qt.delete(iid)

    # -- bookmarks ------------------------------------------------------------------
    def _rebuild_bookmarks_menu(self):
        menu = self.bm_menu
        menu.delete(0, "end")
        if self._bm_delete_menu is not None:
            self._bm_delete_menu.destroy()
        menu.add_command(label="Save current connection…", command=self.add_bookmark)
        self._bm_delete_menu = delete_menu = tk.Menu(menu, tearoff=0)
        for bm in self.bookmarks:
            delete_menu.add_command(label=bm["name"], command=lambda b=bm: self.delete_bookmark(b))
        menu.add_cascade(label="Delete bookmark", menu=delete_menu,
                         state="normal" if self.bookmarks else "disabled")
        if self.bookmarks:
            menu.add_separator()
        for bm in self.bookmarks:
            who = "anonymous" if bm.get("anonymous") or not bm.get("user") else bm["user"]
            menu.add_command(label=f"{bm['name']}   ({who}@{bm['host']})",
                             command=lambda b=bm: self.open_bookmark(b))

    def add_bookmark(self):
        try:
            info = self._conn_info_from_form()
        except ValueError as exc:
            self.error("Save bookmark", str(exc))
            return
        name = simpledialog.askstring("Save bookmark", "Bookmark name:",
                                      initialvalue=info.host, parent=self.root)
        if not name or not name.strip():
            return
        name = name.strip()
        bm = {
            "name": name, "host": info.host, "port": info.port,
            "user": "" if info.user == "anonymous" else info.user,
            "anonymous": info.user == "anonymous",
            "passive": info.passive, "tls": info.tls, "verify_cert": info.verify_cert,
            "path": self.remote.path if self.session else info.initial_dir,
        }
        self.bookmarks = [b for b in self.bookmarks if b["name"] != name] + [bm]
        self.bookmarks.sort(key=lambda b: b["name"].casefold())
        self._save_bookmarks()
        self.set_status(f"Bookmark '{name}' saved (passwords are never stored).")

    def delete_bookmark(self, bm):
        if messagebox.askyesno("Delete bookmark", f"Delete bookmark '{bm['name']}'?", parent=self.root):
            self.bookmarks = [b for b in self.bookmarks if b is not bm]
            self._save_bookmarks()

    def _save_bookmarks(self):
        try:
            save_bookmarks(self.bookmarks)
        except OSError as exc:
            self.error("Could not save bookmarks", describe_error(exc))
        self._rebuild_bookmarks_menu()

    def open_bookmark(self, bm):
        if self.session:
            if not self.disconnect():
                return
        self.host_var.set(bm["host"])
        self.port_var.set(str(bm.get("port", 21)))
        anonymous = bool(bm.get("anonymous")) or not bm.get("user")
        self.anon_var.set(anonymous)
        self.user_var.set("" if anonymous else bm["user"])
        self.pass_var.set("")
        self.passive_var.set(bm.get("passive", True))
        self.tls_var.set(bm.get("tls", False))
        self.verify_var.set(bm.get("verify_cert", True))
        self._update_form_state()
        if not anonymous:
            password = simpledialog.askstring(
                "Password", f"Password for {bm['user']}@{bm['host']}:", show="*", parent=self.root)
            if password is None:
                return
            self.pass_var.set(password)
        self.connect(initial_dir=bm.get("path", ""))

    # -- shutdown -------------------------------------------------------------------
    def on_close(self):
        if self.transfers.busy and not messagebox.askyesno(
                "Quit", "Transfers are still running. Quit anyway?\n\n"
                "Partly transferred files can be resumed later.", parent=self.root):
            return
        self.root.destroy()


def setup_style(root, scale):
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    if scale and scale != 1:
        for name in tkfont.names(root):
            f = tkfont.nametofont(name)
            size = f.cget("size")
            f.configure(size=round(size * scale) or size)
    default = tkfont.nametofont("TkDefaultFont")
    bold = default.copy()
    bold.configure(weight="bold")
    root._bold_font = bold  # keep a reference, Tk drops fonts that are garbage collected
    zoom = max(1, round(scale or 1))
    style.configure("Treeview", rowheight=max(default.metrics("linespace") + 8, 16 * zoom + 4))
    style.configure("Header.TLabel", font=bold)
    style.configure("Accent.TButton", font=bold)
    style.configure("Dim.TLabel", foreground="#707070")
    style.configure("Status.TLabel", padding=(8, 3), relief="sunken")
    return zoom


def main(argv=None):
    parser = argparse.ArgumentParser(description=f"{APP_NAME} {APP_VERSION} - a small FTP / FTPS client by {APP_AUTHOR}")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION} by {APP_AUTHOR}")
    parser.add_argument("--scale", type=float, default=1.0,
                        help="enlarge the interface for HiDPI screens, e.g. 1.5 or 2")
    args = parser.parse_args(argv)
    if tk is None:
        sys.stderr.write("Tkinter is not available. On Arch / CachyOS install it with:\n"
                         "    sudo pacman -S tk\n")
        return 1
    try:
        root = tk.Tk(className="SimpleFTP")
    except tk.TclError as exc:
        sys.stderr.write(f"Could not open a window: {exc}\n")
        return 1
    zoom = setup_style(root, args.scale)
    App(root, zoom=zoom)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
