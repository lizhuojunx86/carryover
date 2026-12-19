import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import plistlib
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from carryover import cli, vmdisk  # noqa: E402

MB = 1024 * 1024
HAS_BLOCKS = hasattr(os.stat(__file__), 'st_blocks')


class DiskBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.app = self.root / 'app'
        self.bundle = self.app / 'vm_bundles' / 'claudevm.bundle'
        self.bundle.mkdir(parents=True)
        self.img = self.bundle / 'sessiondata.img'
        self.lams = self.app / 'local-agent-mode-sessions'
        (self.lams / 'acct' / 'org' / 'local_1').mkdir(parents=True)
        (self.lams / 'acct' / 'org' / 'local_2').mkdir(parents=True)
        self.backups = self.root / 'backups'
        patches = [mock.patch.object(vmdisk, 'claude_running', return_value=False),
                   mock.patch.object(vmdisk, 'image_in_use', return_value=False),
                   mock.patch.object(vmdisk, 'inside_claude', return_value=False),
                   mock.patch.object(vmdisk, 'default_app_dir', return_value=self.app)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def full_image(self, mb=2):
        with open(self.img, 'wb') as f:
            f.write(os.urandom(mb * MB))

    def sparse_image(self, mb=64):
        with open(self.img, 'wb') as f:
            f.truncate(mb * MB)

    def args(self, *extra):
        return ['disk', *extra[:1], '--bundle', str(self.bundle), '--backup-dir', str(self.backups),
                '--cowork-root', str(self.lams), *extra[1:]]

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class TestStatus(DiskBase):
    @unittest.skipUnless(HAS_BLOCKS, 'needs st_blocks')
    def test_full_and_ok(self):
        self.full_image()
        code, out, _ = self.run_cli(*self.args('status', '--json'))
        d = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(d['verdict'], 'full')
        self.assertEqual(d['cowork_sessions'], 2)
        self.sparse_image()
        d = json.loads(self.run_cli(*self.args('status', '--json'))[1])
        self.assertEqual(d['verdict'], 'ok')

    def asif_image(self, data_mb):
        cap_sectors = 64 * MB // 512
        head = bytearray(64)
        head[:4] = b'shdw'
        head[4:8] = (1).to_bytes(4, 'big')
        head[8:12] = (512).to_bytes(4, 'big')
        head[0x30:0x38] = cap_sectors.to_bytes(8, 'big')
        with open(self.img, 'wb') as f:
            f.write(bytes(head))
            f.write(b'\x01' * (data_mb * MB))

    def test_asif_header(self):
        self.asif_image(1)
        info = vmdisk._file_info(self.img)
        self.assertEqual(info['format'], 'asif')
        self.assertEqual(info['capacity'], 64 * MB)
        self.assertLess(info['ratio'], 0.1)
        self.assertIsNone(vmdisk._asif_capacity(b'shdw' + bytes(60)))   # zero sectors: implausible

    @unittest.skipUnless(HAS_BLOCKS, 'needs st_blocks')
    def test_asif_full(self):
        self.asif_image(62)
        d = json.loads(self.run_cli(*self.args('status', '--json'))[1])
        self.assertEqual(d['session_disk']['format'], 'asif')
        self.assertEqual(d['verdict'], 'full')

    def test_text_and_missing(self):
        self.full_image()
        code, out, _ = self.run_cli(*self.args('status'))
        self.assertEqual(code, 0)
        self.assertIn('session disk', out)
        self.img.unlink()
        d = json.loads(self.run_cli(*self.args('status', '--json'))[1])
        self.assertEqual(d['verdict'], 'fresh')

    def test_status_writes_nothing(self):
        self.full_image()
        before = sorted(str(p) for p in self.root.rglob('*'))
        self.run_cli(*self.args('status'))
        self.assertEqual(before, sorted(str(p) for p in self.root.rglob('*')))

    def test_option_before_subcommand(self):
        self.full_image()
        code, out, _ = self.run_cli('disk', '--bundle', str(self.bundle), '--backup-dir', str(self.backups),
                                    '--json')
        self.assertEqual(json.loads(out)['bundle'], str(self.bundle))


class TestRotate(DiskBase):
    def test_moves_never_deletes(self):
        self.full_image()
        digest = hashlib.sha256(self.img.read_bytes()).hexdigest()
        code, out, err = self.run_cli(*self.args('rotate', '--yes'))
        self.assertEqual(code, 0, err)
        self.assertFalse(self.img.exists())
        moved = list(self.backups.glob('*/sessiondata.img'))
        self.assertEqual(len(moved), 1)
        self.assertEqual(hashlib.sha256(moved[0].read_bytes()).hexdigest(), digest)
        self.assertTrue((moved[0].parent / 'README.txt').is_file())
        log = [json.loads(x) for x in (self.backups / 'rotations.jsonl').read_text().splitlines()]
        self.assertEqual(log[0]['to'], str(moved[0]))

    def test_dry_run(self):
        self.full_image()
        code, out, _ = self.run_cli(*self.args('rotate', '--dry-run'))
        self.assertEqual(code, 0)
        self.assertIn('Dry run', out)
        self.assertTrue(self.img.exists())
        self.assertFalse(self.backups.exists() and any(self.backups.iterdir()))

    def test_refuses_while_claude_runs(self):
        self.full_image()
        with mock.patch.object(vmdisk, 'claude_running', return_value=True):
            code, _, err = self.run_cli(*self.args('rotate', '--yes'))
        self.assertEqual(code, 2)
        self.assertIn('Claude is running', err)
        self.assertTrue(self.img.exists())

    def test_refuses_inside_claude(self):
        self.full_image()
        with mock.patch.object(vmdisk, 'claude_running', return_value=True), \
                mock.patch.object(vmdisk, 'inside_claude', return_value=True):
            code, _, err = self.run_cli(*self.args('rotate', '--yes', '--quit-claude'))
        self.assertEqual(code, 2)
        self.assertIn('inside Claude', err)
        self.assertTrue(self.img.exists())

    def test_quit_then_move(self):
        self.full_image()
        state = {'up': True}
        with mock.patch.object(vmdisk, 'claude_running', side_effect=lambda: state['up']), \
                mock.patch.object(vmdisk, 'quit_claude', side_effect=lambda w: state.update(up=False) or True), \
                mock.patch.object(vmdisk, 'relaunch_claude', return_value=True) as rel:
            code, out, err = self.run_cli(*self.args('rotate', '--yes', '--quit-claude', '--relaunch'))
        self.assertEqual(code, 0, err)
        self.assertFalse(self.img.exists())
        rel.assert_called_once()

    def test_refuses_when_image_in_use(self):
        self.full_image()
        with mock.patch.object(vmdisk, 'image_in_use', return_value=True):
            code, _, err = vmdisk_call(self, wait_s=0)
        self.assertEqual(code, 2)
        self.assertIn('still has the session disk open', err)
        self.assertTrue(self.img.exists())

    def test_needs_yes_without_terminal(self):
        self.full_image()
        with mock.patch.object(sys.stdin, 'isatty', return_value=False):
            code, _, err = self.run_cli(*self.args('rotate'))
        self.assertEqual(code, 2)
        self.assertIn('--yes', err)
        self.assertTrue(self.img.exists())

    def test_backup_dir_inside_app_refused(self):
        self.full_image()
        code, _, err = self.run_cli('disk', 'rotate', '--bundle', str(self.bundle), '--backup-dir',
                                    str(self.app / 'old'), '--yes')
        self.assertEqual(code, 2)
        self.assertIn('inside', err)
        self.assertTrue(self.img.exists())

    def test_if_due(self):
        self.full_image()
        self.assertEqual(self.run_cli(*self.args('rotate', '--yes', '--if-due'))[0], 0)
        self.assertFalse(self.img.exists())          # never rotated before: due
        self.full_image()
        code, out, _ = self.run_cli(*self.args('rotate', '--yes', '--if-due'))
        self.assertIn('Not due', out)                 # rotated a moment ago
        self.assertTrue(self.img.exists())

    def test_outside_window(self):
        self.full_image()
        now = dt.datetime.now()
        a, b = now - dt.timedelta(hours=3), now - dt.timedelta(hours=2)
        win = f'{a:%H:%M}-{b:%H:%M}'
        code, out, _ = self.run_cli(*self.args('rotate', '--yes', '--window', win))
        self.assertIn('outside', out)
        self.assertTrue(self.img.exists())

    def test_idle_check(self):
        self.full_image()
        (self.lams / 'acct' / 'org' / 'local_1' / 'audit.jsonl').write_text('{}')
        code, out, _ = self.run_cli(*self.args('rotate', '--yes', '--idle-minutes', '20'))
        self.assertIn('trying later', out)
        self.assertTrue(self.img.exists())

    def test_keep_lists_but_never_deletes(self):
        for _ in range(3):
            self.full_image(1)
            self.assertEqual(self.run_cli(*self.args('rotate', '--yes'))[0], 0)
            time.sleep(1.1)                            # folders are stamped to the second
        self.full_image(1)
        code, out, _ = self.run_cli(*self.args('rotate', '--yes', '--keep', '1'))
        self.assertEqual(code, 0)
        self.assertEqual(len(list(self.backups.glob('*/sessiondata.img'))), 4)
        self.assertIn('3 older backup(s)', out)
        self.assertIn('never deletes', out)


def vmdisk_call(tc, **kw):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = vmdisk.rotate(tc.bundle, backup_dir=tc.backups, cowork_root=tc.lams, yes=True, **kw)
        except vmdisk.DiskError as ex:
            print(f'carryover: {ex}', file=sys.stderr)
            code = 2
    return code, out.getvalue(), err.getvalue()


class TestHelpers(unittest.TestCase):
    def test_window(self):
        w = vmdisk.parse_window('23:30-01:00')
        self.assertTrue(vmdisk.in_window(w, dt.datetime(2026, 1, 1, 0, 10)))
        self.assertFalse(vmdisk.in_window(w, dt.datetime(2026, 1, 1, 12, 0)))
        self.assertTrue(vmdisk.in_window(vmdisk.parse_window('01:30-03:15'), dt.datetime(2026, 1, 1, 2, 0)))
        with self.assertRaises(vmdisk.DiskError):
            vmdisk.parse_window('soon')

    def test_launchd_plist(self):
        pl = plistlib.loads(vmdisk.launchd_plist(keep=5, python='/opt/py/bin/python'))
        self.assertEqual(pl['Label'], vmdisk.LAUNCHD_LABEL)
        args = pl['ProgramArguments']
        self.assertEqual(args[:5], ['/opt/py/bin/python', '-m', 'carryover', 'disk', 'rotate'])
        for flag in ('--if-due', '--quit-claude', '--relaunch', '--yes', '--window', '--idle-minutes'):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index('--keep') + 1], '5')
        self.assertEqual(len(pl['StartCalendarInterval']), 3)


if __name__ == '__main__':
    unittest.main()
