"""Cowork's VM disk: how full it is, and a safe way to start over.

Cowork runs its tasks in a small Linux VM. The VM's /sessions disk is one fixed-size image file
(about 10 GB): `sessiondata.img` on macOS, `sessiondata.vhdx` on Windows. Each task leaves a folder on it and
nothing cleans those up, so after a few hundred tasks new ones fail with ENOSPC / "No space left on device".

Claude Desktop builds a fresh image when the old one is missing. `rotate` uses that: it moves the old
image into a dated backup folder (never deletes it) so you can move it back if something you needed was in it.
Your Cowork history and output files are not on this disk; they live in `local-agent-mode-sessions`.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .locate import default_app_dir, default_cowork_root

SESSION_NAMES = ('sessiondata.img', 'sessiondata.vhdx')
ROOT_NAMES = ('rootfs.img', 'rootfs.vhdx')
MAC_APP_BIN = '/Applications/Claude.app/Contents/MacOS/Claude'
LAUNCHD_LABEL = 'io.github.carryover.cowork-disk-rotate'
FULL_RATIO = 0.95      # allocated / apparent size at which the image has (at least once) been full
FILLING_RATIO = 0.75


class DiskError(Exception):
    """A refusal with a message for the user; exit code 2."""


# ---------------------------------------------------------------- locating

def bundle_candidates() -> list[Path]:
    c = [default_app_dir() / 'vm_bundles' / 'claudevm.bundle']
    if sys.platform.startswith('win'):
        local = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
        pk = local / 'Packages'
        if pk.is_dir():
            # The MSIX build keeps its data under Packages\Claude_<publisher id>\LocalCache\Roaming\Claude.
            for d in sorted(pk.glob('Claude_*')):
                c.append(d / 'LocalCache' / 'Roaming' / 'Claude' / 'vm_bundles' / 'claudevm.bundle')
    return c


def find_bundle(explicit: str | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_dir() else None
    for p in bundle_candidates():
        if p.is_dir():
            return p
    return None


def default_backup_dir() -> Path:
    return Path.home() / 'Backups' / 'claude-cowork-sessiondata'


def _first(bundle: Path, names) -> Path | None:
    for n in names:
        p = bundle / n
        if p.is_file():
            return p
    return None


def session_image(bundle: Path) -> Path | None:
    return _first(bundle, SESSION_NAMES)


def _asif_capacity(head: bytes) -> int | None:
    """Virtual size of an Apple Sparse Image Format (ASIF, macOS 26+) file, from its header.

    Not a documented format. Observed headers start with b'shdw', hold the sector size as a big-endian u32 at
    offset 8 and the sector count as a big-endian u64 at offset 0x30 (a 10 GiB Cowork disk: 512 x 0x1400000).
    Anything implausible returns None."""
    if len(head) < 0x38 or head[:4] != b'shdw':
        return None
    sector = int.from_bytes(head[8:12], 'big')
    count = int.from_bytes(head[0x30:0x38], 'big')
    cap = sector * count
    if sector not in (512, 4096) or not (64 * 1024 ** 2 <= cap <= 16 * 1024 ** 4):
        return None
    return cap


def _file_info(p: Path | None) -> dict | None:
    """size: bytes the file claims; allocated: bytes it takes on disk (None if the OS won't say);
    capacity: what the VM sees as the disk size; used: the high-water mark of what the VM has written."""
    if not p:
        return None
    st = p.stat()
    blocks = getattr(st, 'st_blocks', None)
    alloc = blocks * 512 if blocks is not None else None
    try:
        with open(p, 'rb') as f:
            head = f.read(64)
    except OSError:
        head = b''
    if head[:4] == b'shdw':
        fmt, cap = 'asif', _asif_capacity(head)
        used = alloc if alloc is not None else st.st_size
    elif p.suffix.lower() == '.vhdx':
        fmt, cap, used = 'vhdx', None, st.st_size      # dynamic VHDX: capacity lives in its metadata region
    else:
        fmt, cap, used = 'raw', st.st_size, alloc
    ratio = round(min(used / cap, 1.0), 3) if cap and used is not None else None
    return {'path': str(p), 'format': fmt, 'size': st.st_size, 'allocated': alloc, 'capacity': cap,
            'used': used, 'ratio': ratio,
            'modified': _dt.datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d %H:%M')}


# ---------------------------------------------------------------- the running app

def _run(cmd, timeout=30) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _tool(name: str, *fallbacks: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for f in fallbacks:
        if os.path.exists(f):
            return f
    return None


def claude_running() -> bool | None:
    """Is Claude Desktop running? None when we cannot tell on this OS."""
    if sys.platform == 'darwin':
        pgrep = _tool('pgrep', '/usr/bin/pgrep')
        if not pgrep:
            return None
        # -a: macOS pgrep skips its own ancestors by default, which hides Claude when we run inside it.
        r = _run([pgrep, '-a', '-f', '^' + MAC_APP_BIN])
        return None if r is None else r.returncode == 0
    if sys.platform.startswith('win'):
        r = _run(['tasklist', '/FI', 'IMAGENAME eq claude.exe', '/NH'])
        return None if r is None else 'claude.exe' in r.stdout.lower()
    return None


def image_in_use(p: Path) -> bool | None:
    """Does any process hold the image open (the VM is running)? None when we cannot tell."""
    lsof = _tool('lsof', '/usr/sbin/lsof', '/usr/bin/lsof')
    if not lsof:
        return None
    r = _run([lsof, '-t', str(p)])
    return None if r is None else bool(r.stdout.strip())


def inside_claude() -> bool:
    """True when this process descends from Claude Desktop (for example a shell inside a Claude session).
    Quitting Claude from there would end this command halfway."""
    if sys.platform != 'darwin':
        return False
    ps = _tool('ps', '/bin/ps')
    pid = os.getppid()
    for _ in range(64):
        if pid <= 1 or not ps:
            return False
        r = _run([ps, '-o', 'ppid=,command=', '-p', str(pid)])
        if r is None or not r.stdout.strip():
            return False
        ppid, _sp, command = r.stdout.strip().partition(' ')
        if command.strip().startswith(MAC_APP_BIN):
            return True
        try:
            pid = int(ppid)
        except ValueError:
            return False
    return False


def quit_claude(wait_s: int = 90) -> bool:
    """macOS only: ask Claude to quit, then SIGTERM if it is still up after wait_s."""
    if sys.platform != 'darwin':
        raise DiskError('--quit-claude is only implemented on macOS; quit Claude yourself and run again')
    osa = _tool('osascript', '/usr/bin/osascript')
    if osa:
        try:
            subprocess.Popen([osa, '-e', 'tell application "Claude" to quit'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass
    end = time.time() + wait_s
    while time.time() < end:
        if not claude_running():
            return True
        time.sleep(2)
    pkill = _tool('pkill', '/usr/bin/pkill')
    if pkill:
        _run([pkill, '-TERM', '-f', '^' + MAC_APP_BIN])
        time.sleep(10)
    return not claude_running()


def relaunch_claude() -> bool:
    """macOS only; elsewhere the user reopens Claude."""
    if sys.platform == 'darwin':
        r = _run(['/usr/bin/open', '-a', 'Claude'])
        return r is not None and r.returncode == 0
    return False


# ---------------------------------------------------------------- backups and history

def list_backups(backup_dir: Path) -> list[Path]:
    if not backup_dir.is_dir():
        return []
    return sorted(d for d in backup_dir.iterdir()
                  if d.is_dir() and any((d / n).is_file() for n in SESSION_NAMES))


def last_rotation(backup_dir: Path) -> float | None:
    log = backup_dir / 'rotations.jsonl'
    try:
        lines = [ln for ln in log.read_text(encoding='utf-8').splitlines() if ln.strip()]
        return float(json.loads(lines[-1])['ts'])
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        pass
    b = list_backups(backup_dir)
    return b[-1].stat().st_mtime if b else None


def recent_activity(cowork_root: Path, minutes: int) -> Path | None:
    """Any file under the Cowork sessions folder written in the last `minutes`? Returns the first one."""
    if not cowork_root.is_dir():
        return None
    cutoff = time.time() - minutes * 60
    for cur, dirs, files in os.walk(cowork_root):
        for fn in files:
            p = Path(cur) / fn
            try:
                if p.stat().st_mtime >= cutoff:
                    return p
            except OSError:
                continue
    return None


def count_sessions(cowork_root: Path) -> int:
    """Cowork session folders are named local_<uuid>, two levels under the sessions root."""
    if not cowork_root.is_dir():
        return 0
    return sum(1 for p in cowork_root.glob('*/*/local_*') if p.is_dir())


# ---------------------------------------------------------------- status

def status(bundle: Path | None, cowork_root: Path | None = None, backup_dir: Path | None = None) -> dict:
    cowork_root = cowork_root or default_cowork_root()
    backup_dir = backup_dir or default_backup_dir()
    d: dict = {'bundle': str(bundle) if bundle else None, 'session_disk': None, 'root_disk': None,
               'cowork_sessions': count_sessions(cowork_root), 'claude_running': claude_running(),
               'session_disk_in_use': None, 'backups': [str(p) for p in list_backups(backup_dir)],
               'backup_dir': str(backup_dir), 'last_rotation': None, 'verdict': 'not-found', 'notes': []}
    lr = last_rotation(backup_dir)
    if lr:
        d['last_rotation'] = _dt.datetime.fromtimestamp(lr).strftime('%Y-%m-%d %H:%M')
    if not bundle:
        d['notes'].append('No Cowork VM bundle found. Cowork may never have run on this machine.')
        return d
    img = session_image(bundle)
    d['session_disk'] = _file_info(img)
    d['root_disk'] = _file_info(_first(bundle, ROOT_NAMES))
    if not img:
        d['verdict'] = 'fresh'
        d['notes'].append('No session disk yet. Claude creates one the next time a Cowork task starts.')
        return d
    d['session_disk_in_use'] = image_in_use(img)
    ratio = d['session_disk']['ratio']
    if ratio is None:
        d['verdict'] = 'unknown'
        d['notes'].append('carryover cannot tell how full this image is. Run `df -h /sessions` inside a Cowork '
                          'task to see real usage.')
    elif ratio >= FULL_RATIO:
        d['verdict'] = 'full'
        d['notes'].append('The session disk has been filled to its size at least once. The image file does '
                          'not shrink when files inside the VM are removed, so this is a high-water mark: run '
                          '`df -h /sessions` inside a Cowork task to see live usage. ENOSPC or '
                          '"No space left on device" errors mean it is full now.')
    elif ratio >= FILLING_RATIO:
        d['verdict'] = 'filling'
    else:
        d['verdict'] = 'ok'
    return d


def _gb(n) -> str:
    return '?' if n is None else f'{n / 1024 ** 3:.1f} GB'


def status_text(d: dict) -> str:
    out = []
    if not d['bundle']:
        return '\n'.join(['Cowork VM disk: not found'] + ['  ' + n for n in d['notes']])
    out.append(f'Cowork VM bundle  {d["bundle"]}')
    s = d['session_disk']
    if s:
        pct = f'{s["ratio"] * 100:.0f}%' if s['ratio'] is not None else 'fill unknown'
        out.append(f'  session disk  {Path(s["path"]).name} ({s["format"]})  {_gb(s["used"])} written of '
                   f'{_gb(s["capacity"])}  ({pct}, high-water mark)')
    r = d['root_disk']
    if r:
        out.append(f'  system disk   {Path(r["path"]).name}  {_gb(r["allocated"])} on disk')
    out.append(f'  Cowork sessions recorded: {d["cowork_sessions"]}')
    run = {True: 'running', False: 'not running', None: 'unknown'}
    out.append(f'  Claude: {run[d["claude_running"]]}; VM using the session disk: {run[d["session_disk_in_use"]]}')
    out.append(f'  backups in {d["backup_dir"]}: {len(d["backups"])}'
               + (f' (last rotation {d["last_rotation"]})' if d['last_rotation'] else ''))
    label = {'full': 'FULL (or has been)', 'filling': 'filling up', 'ok': 'ok', 'fresh': 'fresh',
             'unknown': 'unknown'}[d['verdict']]
    out.append(f'Verdict: {label}')
    out += ['  ' + n for n in d['notes']]
    if d['verdict'] in ('full', 'filling'):
        out.append('  To start over without losing anything: carryover disk rotate --dry-run, then run it '
                   'without --dry-run from Terminal (not from inside a Claude session).')
    return '\n'.join(out)


# ---------------------------------------------------------------- rotate

def parse_window(s: str) -> tuple[int, int]:
    """'01:30-03:15' -> (90, 195) minutes after midnight. A window may wrap past midnight."""
    try:
        a, b = s.split('-')
        to_min = lambda t: int(t.split(':')[0]) * 60 + int(t.split(':')[1])  # noqa: E731
        lo, hi = to_min(a.strip()), to_min(b.strip())
    except (ValueError, IndexError):
        raise DiskError(f'bad --window {s!r}; use HH:MM-HH:MM')
    if not (0 <= lo < 1440 and 0 <= hi < 1440) or lo == hi:
        raise DiskError(f'bad --window {s!r}')
    return lo, hi


def in_window(window: tuple[int, int], now: _dt.datetime | None = None) -> bool:
    now = now or _dt.datetime.now()
    m = now.hour * 60 + now.minute
    lo, hi = window
    return lo <= m < hi if lo < hi else (m >= lo or m < hi)


def is_due(img: Path, backup_dir: Path, max_days: float, full_ratio: float, min_days: float,
           now: float | None = None) -> tuple[bool, str]:
    now = now or time.time()
    last = last_rotation(backup_dir)
    info = _file_info(img)
    if last is None:
        return True, 'never rotated by carryover'
    age = (now - last) / 86400
    if age >= max_days:
        return True, f'{age:.0f} days since the last rotation'
    if info['ratio'] is not None and info['ratio'] >= full_ratio and age >= min_days:
        return True, f'session disk {info["ratio"] * 100:.0f}% full'
    return False, f'last rotation {age:.1f} days ago, disk {_pct(info["ratio"])} full'


def _pct(r) -> str:
    return '?' if r is None else f'{r * 100:.0f}%'


def _nearest_existing(p: Path) -> Path:
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def check_backup_dir(backup_dir: Path, img: Path, allow_copy: bool) -> None:
    b = backup_dir.resolve()
    app = default_app_dir().resolve()
    for forbidden in (img.parent.resolve(), app):
        if b == forbidden or forbidden in b.parents:
            raise DiskError(f'backup folder {backup_dir} is inside {forbidden}; pick a folder outside the Claude app data')
    if not allow_copy and os.stat(_nearest_existing(b)).st_dev != os.stat(img).st_dev:
        raise DiskError(f'{backup_dir} is on a different disk, so the move would be a 10 GB copy. '
                        'Pick a folder on the same disk, or pass --allow-copy.')


def rotate(bundle: Path | None, *, backup_dir: Path, cowork_root: Path, keep: int = 3, dry_run: bool = False,
           yes: bool = False, quit: bool = False, relaunch: bool = False, if_due: bool = False,
           max_days: float = 30, full_ratio: float = FULL_RATIO, min_days: float = 7,
           window: str | None = None, idle_minutes: int | None = None, allow_copy: bool = False,
           wait_s: int = 90, log=print) -> int:
    if not bundle:
        raise DiskError('no Cowork VM bundle found (use --bundle to point at claudevm.bundle)')
    img = session_image(bundle)
    if not img:
        log(f'Nothing to rotate: no session disk in {bundle} (Claude makes a new one when Cowork starts).')
        return 0
    check_backup_dir(backup_dir, img, allow_copy)

    reason = 'requested'
    if if_due:
        due, reason = is_due(img, backup_dir, max_days, full_ratio, min_days)
        if not due:
            log(f'Not due: {reason}.')
            return 0
    if window and not in_window(parse_window(window)):
        log(f'Due ({reason}) but outside {window}; waiting for the window.')
        return 0
    if idle_minutes:
        busy = recent_activity(cowork_root, idle_minutes)
        if busy:
            log(f'A Cowork session wrote to disk in the last {idle_minutes} min ({busy.name}); trying later.')
            return 0

    info = _file_info(img)
    stamp = _dt.datetime.now().strftime('%Y%m%d-%H%M%S')
    dest_dir = backup_dir / stamp
    running = claude_running()
    plan = [f'Move   {img}',
            f'  to   {dest_dir / img.name}   ({_gb(info["used"])} written, {_gb(info["allocated"])} on disk)',
            f'Why    {reason}']
    if running:
        plan.append('Claude is running: ' + ('it will be asked to quit first' if quit else 'quit it first, or pass --quit-claude'))
    if relaunch:
        plan.append('Then reopen Claude; it builds a fresh session disk when Cowork starts.')
    if dry_run:
        log('Dry run, nothing changed.')
        for ln in plan:
            log('  ' + ln)
        return 0

    if running and not quit:
        raise DiskError('Claude is running. Quit it first, or pass --quit-claude.')
    if quit and running and inside_claude():
        raise DiskError('This command is running inside Claude; quitting Claude would stop it halfway. '
                        'Run it from Terminal.')
    if not yes:
        if not sys.stdin.isatty():
            raise DiskError('refusing to rotate without a terminal to confirm; pass --yes')
        for ln in plan:
            log('  ' + ln)
        if input('Proceed? [y/N] ').strip().lower() not in ('y', 'yes'):
            log('Cancelled.')
            return 1

    if running:
        log('Asking Claude to quit...')
        if not quit_claude(wait_s):
            raise DiskError('Claude did not quit; nothing moved.')
    end = time.time() + wait_s
    while image_in_use(img) and time.time() < end:
        time.sleep(2)
    if image_in_use(img):
        if running and relaunch:
            relaunch_claude()
        raise DiskError('the VM still has the session disk open; nothing moved.')

    dest_dir.mkdir(parents=True, exist_ok=False)
    dest = dest_dir / img.name
    try:
        shutil.move(str(img), str(dest))
    except OSError as e:
        try:
            dest_dir.rmdir()
        except OSError:
            pass
        if running and relaunch:
            relaunch_claude()
        raise DiskError(f'move failed, nothing changed: {e}')
    now = time.time()
    (dest_dir / 'README.txt').write_text(
        f'Cowork session disk, moved aside by carryover on {_dt.datetime.fromtimestamp(now):%Y-%m-%d %H:%M}.\n'
        f'Reason: {reason}. {_gb(info["used"])} written, {_gb(info["allocated"])} on disk.\n\n'
        'To put it back: quit Claude, then move this file to\n'
        f'  {img}\n'
        '(replacing the new one), and reopen Claude.\n'
        'Nothing else depends on this file; delete it when you are sure you do not need it.\n', encoding='utf-8')
    with open(backup_dir / 'rotations.jsonl', 'a', encoding='utf-8') as f:
        f.write(json.dumps({'ts': now, 'from': str(img), 'to': str(dest), 'size': info['size'],
                            'allocated': info['allocated'], 'reason': reason}) + '\n')
    log(f'Moved the session disk to {dest}')

    if running and relaunch:
        log('Reopened Claude.' if relaunch_claude() else 'Reopen Claude yourself; it builds a fresh session disk.')
    backups = list_backups(backup_dir)
    extra = backups[:-keep] if keep and len(backups) > keep else []
    if extra:
        log(f'{len(extra)} older backup(s) beyond --keep {keep}; carryover never deletes, remove them yourself '
            'when ready:')
        for p in extra:
            log(f'  {p}')
    return 0


# ---------------------------------------------------------------- launchd

def launchd_plist(*, times: str = '01:37,02:13,02:49', window: str = '01:30-03:15', keep: int = 3,
                  backup_dir: Path | None = None, max_days: float = 30, idle_minutes: int = 20,
                  python: str | None = None, log_path: Path | None = None) -> bytes:
    """A LaunchAgent that checks a few times a night and rotates only when due and Cowork is idle."""
    slots = []
    for t in times.split(','):
        h, m = t.strip().split(':')
        slots.append({'Hour': int(h), 'Minute': int(m)})
    parse_window(window)
    log_path = log_path or Path.home() / 'Library' / 'Logs' / 'carryover-disk-rotate.log'
    args = [python or sys.executable, '-m', 'carryover', 'disk', 'rotate', '--if-due', '--quit-claude', '--relaunch',
            '--yes', '--window', window, '--idle-minutes', str(idle_minutes), '--keep', str(keep),
            '--max-days', str(max_days), '--backup-dir', str(backup_dir or default_backup_dir())]
    return plistlib.dumps({'Label': LAUNCHD_LABEL, 'ProgramArguments': args, 'StartCalendarInterval': slots,
                           'StandardOutPath': str(log_path), 'StandardErrorPath': str(log_path)})


LAUNCHD_HELP = f"""\
Install (macOS):
  carryover disk launchd > ~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist
Rotate once now instead of waiting for the night: run this in Terminal (not inside a Claude session)
  carryover disk rotate --quit-claude --relaunch
Remove:
  launchctl bootout gui/$(id -u)/{LAUNCHD_LABEL} && rm ~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist
"""
