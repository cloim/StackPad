"""Find, read and split the logs of local pads.

A service keeps the log it was started with, so one that runs for weeks would fill a single file. The part already
written is therefore moved into numbered files (2026-12-23.1.log) when the day changes or the log grows large.

cmd.exe holds a running service's log open and shares it for reading only: nobody else can cut or rename it, and the
service would not reopen it anyway. The space is freed through cmd's own handle instead, by turning the moved part into
a hole. The service keeps writing at the end undisturbed, no line is lost, and positions in the file stay valid.
"""
import contextlib
import ctypes
import logging
import msvcrt
import os
import re
import shutil
import stat
import time
from ctypes import wintypes
from datetime import datetime, timedelta
from pathlib import Path

SPLIT_SIZE = 10 * 1024 * 1024
SPLIT_SECONDS = 30
TAIL_SIZE = 48_000
LOG_NAME = re.compile(r'(\d{4}-\d{2}-\d{2})(?:\.(\d+))?')

PROCESS_DUP_HANDLE = 0x0040
DUPLICATE_SAME_ACCESS = 2
FILE_TYPE_DISK = 1
FSCTL_SET_SPARSE = 0x000900C4
FSCTL_SET_ZERO_DATA = 0x000980C8
FSCTL_QUERY_ALLOCATED_RANGES = 0x000940CF
ERROR_MORE_DATA = 234

kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
kernel32.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.HANDLE),
                                     wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.SetEndOfFile.argtypes = [wintypes.HANDLE]
kernel32.GetFileType.argtypes = [wintypes.HANDLE]
kernel32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
kernel32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]


def device_control(handle, code, given=None, answer=None):
    returned = wintypes.DWORD()
    done = kernel32.DeviceIoControl(handle, code, given, ctypes.sizeof(given) if given is not None else 0,
                                    answer, ctypes.sizeof(answer) if answer is not None else 0, ctypes.byref(returned), None)
    if not done and ctypes.get_last_error() != ERROR_MORE_DATA:
        raise ctypes.WinError(ctypes.get_last_error())
    return returned.value


def is_split(path):
    return bool(os.stat(path).st_file_attributes & stat.FILE_ATTRIBUTE_SPARSE_FILE)


def data_start(path):
    """Position of the first byte that was not moved into a numbered file yet."""
    if not is_split(path):
        return 0
    with open(path, 'rb') as source:
        size = os.fstat(source.fileno()).st_size
        first = (ctypes.c_longlong * 2)()
        if not device_control(msvcrt.get_osfhandle(source.fileno()), FSCTL_QUERY_ALLOCATED_RANGES, (ctypes.c_longlong * 2)(0, size), first):
            return size
        # Windows frees whole blocks only, so the moved part can end with some remaining zeros.
        position = first[0]
        source.seek(position)
        while chunk := source.read(64 * 1024):
            rest = chunk.lstrip(b'\0')
            if rest:
                return position + len(chunk) - len(rest)
            position += len(chunk)
        return position


def free_start(handle, end):
    device_control(handle, FSCTL_SET_SPARSE)
    device_control(handle, FSCTL_SET_ZERO_DATA, (ctypes.c_longlong * 2)(0, end))


@contextlib.contextmanager
def process_file(pid, path):
    """The handle with which a process holds a file open, usable here."""
    process = kernel32.OpenProcess(PROCESS_DUP_HANDLE, False, pid)
    if not process:
        raise ctypes.WinError(ctypes.get_last_error())
    wanted = os.path.normcase(os.path.realpath(path))
    found = None
    try:
        for value in range(4, 0x1000, 4):
            handle = wintypes.HANDLE()
            if not kernel32.DuplicateHandle(process, value, kernel32.GetCurrentProcess(), ctypes.byref(handle), 0, False, DUPLICATE_SAME_ACCESS):
                continue
            if kernel32.GetFileType(handle) == FILE_TYPE_DISK:
                name = ctypes.create_unicode_buffer(32768)
                kernel32.GetFinalPathNameByHandleW(handle, name, len(name), 0)
                plain = name.value.replace('\\\\?\\UNC\\', '\\\\').removeprefix('\\\\?\\')
                if os.path.normcase(plain) == wanted:
                    found = handle
                    break
            kernel32.CloseHandle(handle)
    finally:
        kernel32.CloseHandle(process)
    if found is None:
        raise OSError(f'Process {pid} does not hold {path}')
    try:
        yield found
    finally:
        kernel32.CloseHandle(found)


def copy_log(source, target):
    """shutil.copy2 that keeps the hole of a split log, so the copy has the same positions and stays small."""
    if not is_split(source):
        return shutil.copy2(source, target)
    start = data_start(source)
    with open(source, 'rb') as reader, open(target, 'wb', buffering=0) as writer:
        handle = msvcrt.get_osfhandle(writer.fileno())
        device_control(handle, FSCTL_SET_SPARSE)
        reader.seek(start)
        writer.seek(start)
        # truncate() would fill the hole with real zeros.
        if not kernel32.SetEndOfFile(handle):
            raise ctypes.WinError(ctypes.get_last_error())
        shutil.copyfileobj(reader, writer, 1024 * 1024)
    shutil.copystat(source, target)
    return target


def log_order(path):
    """Oldest first: logs of earlier versions, then by day; a day's numbered files come before the log started that day."""
    match = LOG_NAME.fullmatch(path.stem)
    return (match[1], not match[2], int(match[2] or 0), '') if match else ('', False, 0, path.name)


def is_numbered(path):
    match = LOG_NAME.fullmatch(path.stem)
    return bool(match and match[2])


def day_text(moment):
    return moment.strftime('%Y-%m-%d')


class ServiceLogs:
    """Part of Engine. `log_lock` guards the files; take it after the engine lock, never the other way round."""

    def service_logs_dir(self, service_id):
        directory = self.service_dir(service_id) / 'logs'
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def current_service_log(self, service_id):
        return self.service_logs_dir(service_id) / f"{time.strftime('%Y-%m-%d')}.log"

    def log_source(self, service_id):
        """The file a started service writes to. It is in the former folder when the data folder was moved meanwhile."""
        service = next((s for s in self.config['services'] if s['id'] == service_id), {})
        return (service.get('runtime') or {}).get('log_source')

    def latest_service_log(self, service_id):
        log_dir = self.service_logs_dir(service_id)
        source = self.log_source(service_id)
        if source and (log_dir / Path(source).name).exists():
            return log_dir / Path(source).name
        log_files = list(log_dir.glob('*.log'))
        if log_files:
            return max(log_files, key=log_order)
        legacy = self.logs / f'{service_id}.log'
        if legacy.exists():
            return legacy
        return self.current_service_log(service_id)

    def read_log_end(self, path, limit):
        """The last bytes of a log, continued from its numbered files, and the position where they end."""
        with self.log_lock:
            start = data_start(path)
            with path.open('rb') as source:
                position = max(start, os.fstat(source.fileno()).st_size - limit)
                source.seek(position)
                raw = source.read()
            end = position + len(raw)
            # A split log continues from any numbered file; one that is still whole only from an earlier run that day.
            day = '*' if start or is_numbered(path) else path.stem
            earlier = sorted((p for p in path.parent.glob(f'{day}.*.log') if p != path and is_numbered(p)), key=log_order)
            while earlier and len(raw) < limit:
                raw = earlier.pop().read_bytes()[-(limit - len(raw)):] + raw
            return raw, end

    def split_service_logs(self):
        """Move finished parts of the logs into numbered files. Runs beside the monitor."""
        with self.lock:
            services = [dict(s) for s in self.config['services'] if s.get('kind', 'local') == 'local']
        for service in services:
            sid = service['id']
            process = self.owned(service)
            key = (sid, process.pid if process else None)
            if key in self.unsplit_logs:
                continue
            try:
                if process:
                    self.sync_service_log(sid)
                    while not self.closed.is_set() and self.split_running_log(sid, process.pid):
                        pass
                elif not service.get('runtime'):
                    with self.log_lock:
                        if sid not in self.local_busy and not self.log_source(sid):
                            self.finish_split_logs(sid)
            except (OSError, KeyError) as error:
                if process and not process.is_running():
                    continue  # It ended meanwhile; the next pass handles it as a stopped pad.
                self.unsplit_logs.add(key)
                logging.warning('The log of %s stays in one file: %s', service['name'], error)

    def split_running_log(self, service_id, pid):
        """Move one part. True when more is waiting; the lock is released in between so that nobody waits long."""
        with self.log_lock:
            live = self.latest_service_log(service_id)
            source = self.log_source(service_id)
            if not source or not live.exists() or not LOG_NAME.fullmatch(live.stem) or is_numbered(live):
                return False
            now = datetime.now()
            today, size, start = day_text(now), live.stat().st_size, data_start(live)
            state = self.split_days.get(service_id)
            if not state or state['name'] != live.name:
                # After an engine restart the newest numbered file tells since when the rest has been written.
                parts = [p.stat().st_mtime for p in live.parent.glob('*.log') if is_numbered(p)] if start else []
                day = day_text(datetime.fromtimestamp(max(parts))) if parts else live.stem
                state = self.split_days[service_id] = {'name': live.name, 'day': day, 'until': None}
            if state['day'] < today and state['until'] is None:
                state['until'] = size
            overdue = state['until'] is not None
            # Outside the change of day the newest lines stay, so that an open log view reads on without starting over.
            until = state['until'] if overdue else size - TAIL_SIZE
            if overdue or until - start >= SPLIT_SIZE:
                label = day_text(now - timedelta(days=1)) if overdue else today
                cut = self.write_part(live, label, start, min(until, start + SPLIT_SIZE), lambda end: self.free_log(live, source, pid, end))
                if overdue and (cut == start or cut >= until):
                    state.update(day=today, until=None)
                    overdue = False
                return cut > start and (overdue or size - TAIL_SIZE - cut >= SPLIT_SIZE)
            return False

    @staticmethod
    def free_log(live, source, pid, end):
        with process_file(pid, source) as handle:
            free_start(handle, end)
        if os.path.normcase(os.path.realpath(source)) != os.path.normcase(os.path.realpath(live)):
            with live.open('r+b') as copy:
                free_start(msvcrt.get_osfhandle(copy.fileno()), end)

    @staticmethod
    def write_part(log, label, start, end, free, whole=False):
        """Copy [start, end) up to the last full line into the next numbered file, then free it. Returns the new start."""
        with log.open('rb') as reader:
            reader.seek(start)
            data = reader.read(end - start)
        if not whole:
            line_end = data.rfind(b'\n') + 1
            # A single line longer than a part is cut where it is; an unfinished last line waits for its end.
            data = data[:line_end] if line_end or len(data) < SPLIT_SIZE else data
        if not data:
            return start
        numbers = [int(match[2]) for p in log.parent.glob(f'{label}.*.log') if (match := LOG_NAME.fullmatch(p.stem)) and match[2]]
        part = log.with_name(f'{label}.{max(numbers, default=0) + 1}.log')
        temporary = part.with_suffix('.tmp')
        try:
            with temporary.open('wb') as writer:
                writer.write(data)
                writer.flush()
                os.fsync(writer.fileno())
            os.replace(temporary, part)
        except OSError:
            temporary.unlink(missing_ok=True)
            raise
        try:
            free(start + len(data))
        except OSError:
            part.unlink(missing_ok=True)  # Still in the log itself, so a kept part would show up twice.
            raise
        return start + len(data)

    def finish_split_logs(self, service_id):
        """After a service ended, its log is a small rest behind a hole: move that too and remove the file."""
        self.split_days.pop(service_id, None)
        for log in list(self.service_logs_dir(service_id).glob('*.log')):
            if not LOG_NAME.fullmatch(log.stem) or not is_split(log):
                continue
            try:
                held = log.open('r+b')
            except OSError:
                continue  # A process left behind by the service still writes to it.
            with held:
                label = day_text(datetime.fromtimestamp(log.stat().st_mtime))
                start, size = data_start(log), log.stat().st_size
                while start < size:
                    start = self.write_part(log, label, start, min(size, start + SPLIT_SIZE),
                                            lambda end: free_start(msvcrt.get_osfhandle(held.fileno()), end), whole=True)
            log.unlink()
