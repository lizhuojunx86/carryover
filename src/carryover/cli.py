"""carryover CLI.

  carryover scan                 what is there, what will not survive a switch (writes nothing)
  carryover export <folder>      build a browsable archive + restore packs in <folder>
  carryover disk                 how full Cowork's VM session disk is (writes nothing)
  carryover disk rotate          move a full session disk aside so Claude starts a fresh one (never deletes)
  carryover disk launchd         print a macOS LaunchAgent that rotates it when due
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, claude_code, cowork, report, vmdisk
from .locate import Sources
from .safety import UnsafeOutput, check_output_dir
from .util import Writer


def _add_sources(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group('sources (auto-detected if omitted)')
    g.add_argument('--claude-home', help='Claude Code config dir (default: $CLAUDE_CONFIG_DIR or ~/.claude)')
    g.add_argument('--cowork-root', help='Cowork local sessions dir (default: <Claude app dir>/local-agent-mode-sessions)')
    g.add_argument('--documents-claude', help='Cowork prompts/artifacts dir (default: ~/Documents/Claude)')
    g.add_argument('--only', choices=['claude-code', 'cowork'], help='limit to one product')


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog='carryover', description='Move a Claude workspace (Claude Code + Cowork) to a '
                                 'new account or machine. Reads only; never copies credentials.')
    ap.add_argument('--version', action='version', version=f'carryover {__version__}')
    sub = ap.add_subparsers(dest='cmd', required=True)

    s = sub.add_parser('scan', help='inventory and warnings; writes nothing')
    _add_sources(s)
    s.add_argument('--json', action='store_true', help='machine-readable output')

    e = sub.add_parser('export', help='write an archive with transcripts, memory and restore packs')
    e.add_argument('out', help='output folder (must not be inside a source folder)')
    _add_sources(e)
    e.add_argument('--no-outputs', action='store_true', help='skip copying Cowork session output files')
    e.add_argument('--max-file-mb', type=float, default=None, help='skip output files larger than this')
    e.add_argument('--max-chars', type=int, default=20000, help='truncate single messages longer than this (0 = never)')
    e.add_argument('--no-redact', action='store_true', help='do not mask secret-looking strings in text')
    e.add_argument('--force', action='store_true', help='allow a non-empty output folder')

    d = sub.add_parser('disk', help="Cowork VM session disk: status, rotate, launchd",
                       description="Cowork runs tasks in a VM whose /sessions disk is a fixed ~10 GB image. "
                       "Every task leaves a folder there, so it fills up. 'status' reports it, 'rotate' moves the "
                       "image aside (Claude builds a fresh one), 'launchd' schedules that on macOS.")
    dsub = d.add_subparsers(dest='disk_cmd')
    st = dsub.add_parser('status', help='how full the session disk is (default; writes nothing)')
    r = dsub.add_parser('rotate', help='move the session disk into a dated backup folder; never deletes')
    lj = dsub.add_parser('launchd', help='print a LaunchAgent plist that rotates when due (macOS)')
    for p in (d, st, r, lj):
        # Options work before or after the subcommand; subcommands must not reset a value given before them.
        kw = {} if p is d else {'default': argparse.SUPPRESS}
        p.add_argument('--bundle', help='claudevm.bundle folder (default: auto-detect)', **kw)
        p.add_argument('--backup-dir', help=f'where old disks go (default: {vmdisk.default_backup_dir()})', **kw)
        p.add_argument('--cowork-root', help='Cowork local sessions dir (default: auto-detect)', **kw)
    d.add_argument('--json', action='store_true', help='machine-readable output')
    st.add_argument('--json', action='store_true', help='machine-readable output', default=argparse.SUPPRESS)
    r.add_argument('--dry-run', action='store_true', help='show what would happen; change nothing')
    r.add_argument('--yes', action='store_true', help='do not ask for confirmation')
    r.add_argument('--quit-claude', action='store_true', help='quit Claude first if it is running (macOS)')
    r.add_argument('--relaunch', action='store_true', help='reopen Claude afterwards (macOS)')
    r.add_argument('--if-due', action='store_true', help='only rotate when due (see --max-days / --full-ratio)')
    r.add_argument('--max-days', type=float, default=30, help='with --if-due: rotate at least this often (default 30)')
    r.add_argument('--full-ratio', type=float, default=vmdisk.FULL_RATIO,
                   help='with --if-due: also rotate when the image is this full (default 0.95)...')
    r.add_argument('--min-days', type=float, default=7, help='...but not more often than this (default 7)')
    r.add_argument('--window', help='only act between these local times, e.g. 01:30-03:15')
    r.add_argument('--idle-minutes', type=int, help='skip if a Cowork session wrote anything in the last N minutes')
    r.add_argument('--keep', type=int, default=3, help='list backups beyond this many (they are never deleted)')
    r.add_argument('--allow-copy', action='store_true', help='allow a backup folder on another disk (slow copy)')
    lj.add_argument('--times', default='01:37,02:13,02:49', help='when launchd checks (default 01:37,02:13,02:49)')
    lj.add_argument('--window', default='01:30-03:15', help='rotate only inside this window (default 01:30-03:15)')
    lj.add_argument('--keep', type=int, default=3, help='backups to keep before listing older ones (default 3)')
    lj.add_argument('--max-days', type=float, default=30, help='rotate at least this often (default 30)')
    lj.add_argument('--idle-minutes', type=int, default=20,
                    help='skip if a Cowork session wrote anything in the last N minutes (default 20)')
    return ap


def _collect(src: Sources, only):
    cc = claude_code.scan(src.claude_home) if only != 'cowork' else []
    orgs = cowork.scan(src.cowork_root, src.documents_claude) if only != 'claude-code' else []
    orphans = cowork.orphan_prompts(orgs, src.documents_claude) if only != 'claude-code' else []
    return cc, orgs, orphans


def cmd_scan(a) -> int:
    src = Sources.from_args(a.claude_home, a.cowork_root, a.documents_claude)
    cc, orgs, orphans = _collect(src, a.only)
    ret = claude_code.retention(src.claude_home, cc) if a.only != 'cowork' else None
    d = report.summary_dict(src, cc, orgs, orphans, ret)
    print(json.dumps(d, ensure_ascii=False, indent=1) if a.json else report.summary_text(d))
    return 0


def cmd_export(a) -> int:
    src = Sources.from_args(a.claude_home, a.cowork_root, a.documents_claude)
    out = Path(a.out).expanduser()
    try:
        out = check_output_dir(out, src.roots())
    except UnsafeOutput as ex:
        print(f'carryover: {ex}', file=sys.stderr)
        return 2
    if out.exists() and any(out.iterdir()) and not a.force:
        print(f'carryover: {out} is not empty (use --force to write into it anyway)', file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)

    cc, orgs, orphans = _collect(src, a.only)
    w = Writer(out, do_redact=not a.no_redact, max_copy_mb=a.max_file_mb)
    cc_stats = claude_code.export(src.claude_home, w, cc, a.max_chars) if a.only != 'cowork' else None
    cw_stats = cowork.export(orgs, orphans, w, a.max_chars, outputs=not a.no_outputs) if a.only != 'claude-code' else None
    ret = claude_code.retention(src.claude_home, cc) if a.only != 'cowork' else None
    d = report.summary_dict(src, cc, orgs, orphans, ret)
    orgs = [o for o in orgs if o.sessions or o.spaces or o.tasks or o.artifacts or o.global_memory]
    man = w.manifest()
    w.text('INDEX.md', report.index_md(src, d, cc_stats, cw_stats, orgs, man, out))
    with open(out / 'manifest.json', 'w', encoding='utf-8') as f:
        json.dump({'version': __version__, 'summary': d, 'claude_code': cc_stats, 'cowork': cw_stats, **w.manifest()},
                  f, ensure_ascii=False, indent=1)
    print(f'Wrote {len(w.files)} files to {out}')
    if cc_stats:
        print(f'  Claude Code: {cc_stats["projects"]} projects, {cc_stats["sessions"]} sessions, {cc_stats["memory"]} memory files')
    if cw_stats:
        print(f'  Cowork: {cw_stats.get("sessions", 0)} sessions, {cw_stats.get("outputs", 0)} output files, '
              f'{cw_stats.get("projects", 0)} restore packs, {cw_stats.get("tasks", 0)} scheduled tasks')
    print(f'  Masked {sum(man["redactions"].values())} secret-looking strings; skipped {len(man["skipped"])} files '
          '(see manifest.json)')
    print(f'Start with {out / "INDEX.md"}')
    return 0


def cmd_disk(a) -> int:
    bundle = vmdisk.find_bundle(a.bundle)
    backup_dir = Path(a.backup_dir).expanduser() if a.backup_dir else vmdisk.default_backup_dir()
    cowork_root = Path(a.cowork_root).expanduser() if a.cowork_root else Sources.from_args().cowork_root
    try:
        if a.disk_cmd in (None, 'status'):
            d = vmdisk.status(bundle, cowork_root, backup_dir)
            print(json.dumps(d, ensure_ascii=False, indent=1) if a.json else vmdisk.status_text(d))
            return 0
        if a.disk_cmd == 'launchd':
            sys.stdout.write(vmdisk.launchd_plist(times=a.times, window=a.window, keep=a.keep,
                                                  backup_dir=backup_dir, max_days=a.max_days,
                                                  idle_minutes=a.idle_minutes).decode('utf-8'))
            print(vmdisk.LAUNCHD_HELP, file=sys.stderr)
            return 0
        return vmdisk.rotate(bundle, backup_dir=backup_dir, cowork_root=cowork_root, keep=a.keep,
                             dry_run=a.dry_run, yes=a.yes, quit=a.quit_claude, relaunch=a.relaunch,
                             if_due=a.if_due, max_days=a.max_days, full_ratio=a.full_ratio, min_days=a.min_days,
                             window=a.window, idle_minutes=a.idle_minutes, allow_copy=a.allow_copy)
    except vmdisk.DiskError as ex:
        print(f'carryover: {ex}', file=sys.stderr)
        return 2


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    return {'scan': cmd_scan, 'export': cmd_export, 'disk': cmd_disk}[a.cmd](a)
