#!/usr/bin/env python3
"""Portable prepare/export/restore core with a deterministic empty-folder boundary."""
from contextlib import ExitStack
import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
from types import MappingProxyType
import uuid

HERE = Path(__file__).resolve().parent
HELPER_SHA = '8b139202dc0e4ab4dbd1aaa8f8a0496b7393dc6654d8025051985873856f8944'
if hashlib.sha256((HERE/'recovery_process.py').read_bytes()).hexdigest() != HELPER_SHA:
    raise RuntimeError('Process helper changed before import')
spec = importlib.util.spec_from_file_location('recovery_functional_v1', HERE / 'recovery_process.py')
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
require = base.require
GIB = 1024 ** 3
MIB = 1024 ** 2
CAPS = dict(total_seconds=1500, cleanup_seconds=120, receipt_seconds=10,
            phase_seconds=600, testcase_seconds=300, admission_free_bytes=16*GIB,
            work_free_bytes=8*GIB, output_bytes=8*GIB, xcresult_bytes=2*GIB,
            stream_bytes=16*MIB, total_log_bytes=64*MIB, scan_seconds=5, phase_scan_seconds=30, boot_scan_seconds=15,
            scan_entries=100000, scan_depth=40, scan_interval_seconds=1)
# Preparation reached local Files checks at 132s on a cold hosted run.
# The separate cold-start command allowance shares the original work deadline.
PREPARE_CASE_SECONDS = 180
PREPARE_PHASE_SECONDS = 780
# Immutable scheduling policies. Standalone callers keep the original defaults;
# only the hosted adapter can select its separately validated host policy.
EXECUTION_PROFILES = MappingProxyType({
    'default': MappingProxyType(dict(name='default', total_seconds=1500,
        cleanup_seconds=120, prepare_command_seconds=780, phase_command_seconds=600,
        prepare_case_seconds=180, phase_case_seconds=300, ui_profile=None, boot_scan_seconds=15,
        cleanup_action_seconds=30, cleanup_inventory_seconds=20)),
    'hosted-intel-v1': MappingProxyType(dict(name='hosted-intel-v1', total_seconds=6000,
        cleanup_seconds=360, prepare_command_seconds=1500, phase_command_seconds=1500,
        prepare_case_seconds=900, phase_case_seconds=900, ui_profile='hosted-intel-v1', boot_scan_seconds=300,
        cleanup_action_seconds=90, cleanup_inventory_seconds=60)),
    'hosted-arm-v1': MappingProxyType(dict(name='hosted-arm-v1', total_seconds=5340,
        cleanup_seconds=360, prepare_command_seconds=1200, phase_command_seconds=900,
        prepare_case_seconds=300, phase_case_seconds=600, ui_profile='hosted-arm-v1', boot_scan_seconds=60,
        cleanup_action_seconds=90, cleanup_inventory_seconds=60)),
})


def execution_profile(name='default'):
    require(type(name) is str and name in EXECUTION_PROFILES, 'Unknown Recovery execution profile')
    return EXECUTION_PROFILES[name]


def validated_execution_profile(profile):
    require(any(profile is value for value in EXECUTION_PROFILES.values()),
            'Recovery execution profile must be an immutable known policy')
    return profile


_FINAL_CHECKOUT_COMMANDS = (
    ('git-final-head', ('/usr/bin/git', 'rev-parse', 'HEAD')),
    ('git-final-clean', ('/usr/bin/git', 'status', '--porcelain')),
)


class _FinalCheckoutScope:
    """Live authority for one final checkout command; never read from a receipt."""
    def __init__(self, owner, command, end):
        self.owner, self.command, self.end = owner, command, end
        self.commands = owner.report['commands']
        self.index = len(self.commands)
        self.previous = self.commands[-1] if self.commands else None
        self.record = None

    def scan_deadline(self, pending, finalized):
        owner = self.owner
        if (owner.report['commands'] is not self.commands or owner.unknown_spawn
                or owner.cleaning or owner.limit > self.end):
            return None
        if self.command == _FINAL_CHECKOUT_COMMANDS[1] and (
                self.previous is None or self.previous.get('id') != 'git-final-head'
                or self.previous.get('argv') != list(_FINAL_CHECKOUT_COMMANDS[0][1])
                or self.previous.get('outcome') != 'completed'
                or type(self.previous.get('returncode')) is not int
                or self.previous['returncode'] != 0):
            return None
        if len(self.commands) == self.index:
            if (self.record is None and pending is self.previous and not owner.active
                    and (pending is None or 'finish' in pending)):
                return self.end - 8  # First checkpoint, before a record exists.
            return None
        if len(self.commands) != self.index + 1 or pending is not self.commands[self.index]:
            return None
        label, argv = self.command
        if (pending.get('id') != label or pending.get('argv') != list(argv)
                or 'finish' in pending or pending.get('requested_cap_seconds') != 20
                or pending.get('stop_reserve_seconds') != 8
                or pending.get('command_deadline') != self.end - owner.t0
                or pending.get('work_deadline') != self.end - 8 - owner.t0):
            return None
        if self.record is None:
            if 'pgid' in pending or owner.active:
                return None  # Bind only the exact record's pre-spawn admission.
            self.record = pending
        if pending is not self.record:
            return None
        if finalized and type(getattr(owner, '_finalizing_success')[1].returncode) is int:
            return self.end
        if 'pgid' not in pending and not owner.active:
            return self.end - 8
        process = owner.active.get(pending.get('pgid'))
        if process is not None and len(owner.active) == 1 and process.pid == pending['pgid']:
            return self.end - 8
        return None


CASES = {
    'prepare': 'BatchImportUITests/testRecoveryPrepareFilesProvider()',
    'export': 'BatchImportUITests/testRecoveryExportFullBackupThroughFiles()',
    'restore': 'BatchImportUITests/testRecoveryRestoreIntoEmptyFreeLibraryAndOpenOriginal()',
}
BUNDLE = 'com.4alvit.tripfolio'
FILES_BUNDLE = 'com.apple.DocumentsApp'
GROUP = 'group.com.apple.FileProvider.LocalStorage'


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode() + b'\n'


def json_file(path, limit=MIB):
    path = Path(path)
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= limit, 'Invalid JSON input')
    return json.loads(path.read_text())


def identity_of(path):
    path = Path(path)
    require(path.is_absolute() and path.resolve(strict=True) == path, 'Unresolved/symlink path')
    s = path.lstat()
    require(stat.S_ISDIR(s.st_mode), 'Expected real directory')
    return [s.st_dev, s.st_ino]


def file_digest(path, checkpoint=lambda: None):
    checkpoint()
    path = Path(path)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags)
    try:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode), 'Expected regular evidence file')
        h = hashlib.sha256()
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            while chunk := stream.read(MIB):
                checkpoint()
                h.update(chunk)
        after = os.fstat(fd)
        require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns), 'File changed while hashing')
        checkpoint()
        return h.hexdigest()
    finally:
        os.close(fd)


def tree_manifest(root, checkpoint=lambda: None, max_bytes=2*GIB):
    """Complete stable file/directory manifest, never follows links."""
    root = Path(root)
    root_id = identity_of(root)
    result, total = {}, 0
    def walk(folder, depth):
        nonlocal total
        checkpoint()
        require(depth <= CAPS['scan_depth'], 'Manifest depth exceeded')
        before = folder.lstat()
        require(stat.S_ISDIR(before.st_mode), 'Manifest directory replaced by link')
        children = []
        for path in folder.iterdir():
            checkpoint()
            require(len(result)+len(children) < CAPS['scan_entries'], 'Manifest entry cap exceeded')
            children.append(path)
        for path in sorted(children):
            checkpoint()
            s = path.lstat()
            require(len(result) < CAPS['scan_entries'], 'Manifest entry cap exceeded')
            relative = path.relative_to(root).as_posix()
            mode = stat.S_IMODE(s.st_mode)
            if stat.S_ISDIR(s.st_mode):
                result[relative] = {'kind': 'directory', 'mode': mode}
                walk(path, depth + 1)
            else:
                require(stat.S_ISREG(s.st_mode), 'Manifest rejects links and special files')
                total += s.st_size
                require(total <= max_bytes, 'Manifest size cap exceeded')
                result[relative] = {'kind': 'file', 'bytes': s.st_size, 'mode': mode,
                                    'sha256': file_digest(path, checkpoint)}
        after = folder.lstat()
        require(stat.S_ISDIR(after.st_mode), 'Manifest directory replaced by link')
        require((before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns)
                == (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns), 'Directory changed during manifest')
    walk(root, 0)
    require(identity_of(root) == root_id, 'Manifest root changed')
    return result


def live_sizes(root, root_id, now, deadline, checkpoint=lambda: None, *, observation=None,
               allow_xcresult_restart=False, allow_products_restart=False):
    """Bounded no-follow FD traversal of the owned output, including active jobs.

    Directory mtimes may change during a writer. Every encountered entry consumes
    the entry budget. Confirmed absent known regular or symbolic-link leaves in mutable DerivedData
    build/cache output contribute no bytes, excluding Build/Products and every
    xcresult bundle. Link targets are never followed, read, or counted. Unknown
    entry kinds remain hard failures. Only an explicitly active owned test writer may request one
    complete fresh traversal after confirmed absence of a regular direct
    <root>.xcresult/Data/_tmp. leaf or a known regular/directory entry below the
    same top-level bundle Staging directory. No staging entry is skipped.
    The same owned writer may replace regular Build/Products leaves while
    rebuilding between phases. Their confirmed disappearance also requires a
    complete fresh traversal, never the mutable-cache leaf skip above. Both
    kinds share one restart; product directories and symlinks stay strict.
    Both passes share the original deadline and
    encounter cap; no partial accounting is accepted. Other errors fail closed.
    The disk cap uses allocated
    512-byte blocks, not sparse logical lengths. Hardlinks are conservatively
    charged per entry with fresh stats, including growth seen on later aliases
    or scans. This is sampled accounting, not a quota or an instantaneous peak.
    """
    totals = {'logical': 0, 'allocated': 0, 'entries': 0, 'xcresults': {}}
    encounters = 0
    class RestartScan(Exception):
        def __init__(self, error, relative, kind):
            self.error, self.relative, self.kind = error, relative, kind
    observation = {} if observation is None else observation
    started = now()
    observation.update(status='running', operation_count=0, max_depth=0)
    def observe(operation, relative, depth, call):
        # These are elapsed operation spans (including scheduling), not syscall
        # timings. Keep only the last and longest span, with bounded path/error.
        path = '/'.join(relative) or '.'
        span = dict(operation=operation, path=path[:256], path_truncated=len(path)>256,
                    depth=depth, started_seconds=now()-started)
        observation['operation_count'] += 1
        observation['last_operation'] = span
        try:
            value = call()
            span['outcome'] = 'returned'
            return value
        except BaseException as error:
            span.update(outcome='raised', error=repr(error)[:512])
            raise
        finally:
            span['finished_seconds'] = now()-started
            span['duration_seconds'] = span['finished_seconds']-span['started_seconds']
            if span['duration_seconds'] >= observation.get('longest_operation', {}).get('duration_seconds', -1):
                observation['longest_operation'] = dict(span)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    def allocated_bytes(metadata):
        blocks = getattr(metadata, 'st_blocks', None)
        require(type(blocks) is int and blocks >= 0, 'Allocation unknown')
        return blocks * 512
    def check():
        checkpoint()
        require(now() < deadline, 'Output scan deadline exceeded')
    def charge_entry():
        nonlocal encounters
        encounters += 1
        totals['entries'] += 1
        observation['encounter_count'] = encounters
        require(encounters <= CAPS['scan_entries'], 'Output scan entry cap exceeded')
    def walk(fd, depth, prefix=(), bundle=None, pin=None):
        check()
        observation['max_depth'] = max(observation['max_depth'], depth)
        require(depth <= CAPS['scan_depth'], 'Output scan depth exceeded')
        with observe('scandir_open', prefix, depth, lambda: os.scandir(fd)) as children:
            check()
            iterator, exhausted = iter(children), object()
            while True:
                check()
                child = observe('scandir_next', prefix, depth, lambda: next(iterator, exhausted))
                check()
                if child is exhausted:
                    break
                relative = prefix + (child.name,)
                try:
                    s = observe('entry_stat', relative, depth, lambda: child.stat(follow_symlinks=False))
                except FileNotFoundError as error:
                    result_temp = (allow_xcresult_restart and len(prefix) == 2
                            and bundle == prefix[0] and prefix[0].endswith('.xcresult')
                            and prefix[1] == 'Data' and child.name.startswith('_tmp.')
                            and len(child.name) > len('_tmp.'))
                    result_staging = (allow_xcresult_restart and len(prefix) >= 2
                            and bundle == prefix[0] and prefix[0].endswith('.xcresult')
                            and prefix[1] == 'Staging')
                    product_leaf = (allow_products_restart and bundle is None
                            and prefix[:3] == ('DerivedData', 'Build', 'Products')
                            and not child.name.endswith('.xcresult'))
                    derived_leaf = (bundle is None and prefix and prefix[0] == 'DerivedData'
                            and relative[:3] != ('DerivedData', 'Build', 'Products')
                            and not child.name.endswith('.xcresult'))
                    if error.errno != errno.ENOENT or not (result_temp or result_staging or product_leaf or derived_leaf):
                        raise
                    check()
                    # Count every missing encounter, including any discarded pass.
                    # Restarting accounting never renews this shared entry budget.
                    charge_entry()
                    def confirm_parent():
                        check()
                        require(observe('root_identity', (), 0, lambda: identity_of(root)) == root_id,
                                'Output root replaced')
                        check()
                        metadata = observe('absent_parent_fstat', prefix, depth, lambda: os.fstat(fd))
                        check()
                        require(stat.S_ISDIR(metadata.st_mode) and [metadata.st_dev, metadata.st_ino] == pin,
                                'Output absent-entry parent descriptor replaced')
                        require(observe('absent_parent_identity', prefix, depth,
                                        lambda: identity_of(Path(root).joinpath(*prefix))) == pin,
                                'Output absent-entry parent replaced')
                        check()
                    confirm_parent()
                    # Cached DirEntry kind must identify a real entry. A vanished
                    # staging directory can request a full restart, never a skip.
                    # Data temp remains regular-file only. Mutable DerivedData
                    # also accounts known symlinks without ever following targets.
                    known_regular = observe('absent_entry_kind', relative, depth,
                                            lambda: child.is_file(follow_symlinks=False))
                    known_symlink = derived_leaf and not known_regular and observe(
                            'absent_symlink_kind', relative, depth, child.is_symlink)
                    known_directory = result_staging and not known_regular and observe(
                            'absent_staging_directory_kind', relative, depth,
                            lambda: child.is_dir(follow_symlinks=False))
                    require(known_regular or known_directory or known_symlink,
                            'Missing entry is not a known permitted entry kind')
                    check()
                    try:
                        observe('absence_stat', relative, depth,
                                lambda: os.stat(child.name, dir_fd=fd, follow_symlinks=False))
                    except FileNotFoundError as absent:
                        if absent.errno != errno.ENOENT: raise
                    else:
                        raise RuntimeError('Entry reappeared during absence confirmation')
                    check()
                    confirm_parent()
                    if result_temp or result_staging or product_leaf:
                        # Never skip a result/product entry or return this partial sample.
                        # All open traversal descriptors unwind before a fresh pass.
                        raise RestartScan(error, relative, 'products' if product_leaf else 'xcresult')
                    totals['confirmed_absent_derived_entries'] = totals.get('confirmed_absent_derived_entries', 0) + 1
                    observation['confirmed_absent_derived_entries'] = totals['confirmed_absent_derived_entries']
                    observation['last_confirmed_absent_path'] = '/'.join(relative)[:256]
                    continue
                check()
                charge_entry()
                require(s.st_dev == root_id[0], 'Output filesystem boundary')
                logical = s.st_size if stat.S_ISREG(s.st_mode) else 0
                allocated = allocated_bytes(s)
                totals['logical'] += logical
                totals['allocated'] += allocated
                current = '/'.join(relative) if child.name.endswith('.xcresult') else bundle
                if current:
                    row = totals['xcresults'].setdefault(current, {'logical': 0, 'allocated': 0})
                    row['logical'] += logical
                    row['allocated'] += allocated
                    require(max(row.values()) <= CAPS['xcresult_bytes'], 'xcresult size cap exceeded')
                require(totals['allocated'] <= CAPS['output_bytes'], 'Owned output size cap exceeded')
                if stat.S_ISDIR(s.st_mode):
                    check()
                    nested = observe('directory_open', relative, depth+1,
                                     lambda: os.open(child.name,flags,dir_fd=fd))
                    try:
                        check()
                        opened = observe('directory_fstat', relative, depth+1, lambda: os.fstat(nested))
                        check()
                        require((opened.st_dev,opened.st_ino)==(s.st_dev,s.st_ino), 'Output directory replaced')
                        walk(nested,depth+1,relative,current,[s.st_dev,s.st_ino])
                    finally: os.close(nested)
                else:
                    require(stat.S_ISREG(s.st_mode) or stat.S_ISLNK(s.st_mode), 'Unexpected output special file')
    try:
        for attempt in range(2):
            observation['traversal_attempts'] = attempt + 1
            try:
                check()
                require(observe('root_identity', (), 0, lambda: identity_of(root)) == root_id, 'Output root replaced')
                check()
                fd = observe('directory_open', (), 0, lambda: os.open(root,flags))
                try:
                    check()
                    opened = observe('directory_fstat', (), 0, lambda: os.fstat(fd))
                    check()
                    require([opened.st_dev,opened.st_ino]==root_id,'Output root replaced at open')
                    totals['allocated'] = allocated_bytes(opened)
                    require(totals['allocated'] <= CAPS['output_bytes'], 'Owned output size cap exceeded')
                    walk(fd,0,pin=root_id)
                finally: os.close(fd)
                check()
                require(observe('root_identity', (), 0, lambda: identity_of(root)) == root_id, 'Output root replaced')
                check()
            except RestartScan as restart:
                if attempt:
                    raise restart.error
                check()
                require(observe('root_identity', (), 0, lambda: identity_of(root)) == root_id,
                        'Output root replaced before complete rescan')
                check()
                observation['discarded_scan'] = {
                    'reason': ('Confirmed absent regular Build/Products leaf' if restart.kind == 'products'
                               else 'Confirmed absent xcresult Data temporary leaf or Staging entry'),
                    'kind': restart.kind,
                    'path': '/'.join(restart.relative)[:256],
                    'error': repr(restart.error)[:512],
                    'partial_counts_are_not_valid_accounting': True,
                    'partial_totals': {key: totals[key] for key in ('logical', 'allocated', 'entries')}}
                # Fresh complete accounting, with the original deadline, depth/byte
                # caps and cumulative encounter budget. No previous sample is reused.
                totals = {'logical': 0, 'allocated': 0, 'entries': 0, 'xcresults': {}}
                continue
            if attempt:
                totals.update(complete_scan_attempts=attempt+1, scan_encounters=encounters,
                              **{observation['discarded_scan']['kind'] + '_rescan_path':
                                 observation['discarded_scan']['path']})
            observation['status'] = 'completed'
            return totals
    except BaseException as error:
        observation.update(status='failed', error=repr(error)[:512])
        raise
    finally:
        observation.update(duration_seconds=now()-started,
            partial_totals={key:totals[key] for key in ('logical','allocated','entries')},
            xcresult_count=len(totals['xcresults']))








class Recovery:
    # Shared owned-process primitives, including bounded operation diagnostics.
    command = base.Smoke.command
    accept_nonzero_exit = base.Smoke.accept_nonzero_exit
    pump = base.Smoke.pump
    stop = base.Smoke.stop
    save = base.Smoke.save
    error = base.Smoke.error
    signal = base.Smoke.signal
    devices = staticmethod(base.Smoke.devices)
    recover = base.Smoke.recover

    def __setattr__(self, name, value):
        if name == '_execution_profile' and hasattr(self, name):
            raise AttributeError('Recovery execution profile cannot be reselected')
        super().__setattr__(name, value)

    def __delattr__(self, name):
        if name == '_execution_profile':
            raise AttributeError('Recovery execution profile cannot be removed')
        super().__delattr__(name)

    @property
    def execution_profile(self):
        return self._execution_profile

    def __init__(self, ops, out, plan, host, run_id, started=None, *, candidate, source_manifest,
                 execution_profile=None):
        self._execution_profile = validated_execution_profile(
            EXECUTION_PROFILES['default'] if execution_profile is None else execution_profile)
        if self.execution_profile['name'] == 'hosted-intel-v1':
            require(host.get('machine') == 'x86_64', 'Hosted Recovery execution profile requires an Intel host')
        elif self.execution_profile['name'] == 'hosted-arm-v1':
            require(host.get('machine') == 'arm64', 'Hosted Recovery execution profile requires an ARM host')
        self.ops, self.out, self.plan, self.host = ops, Path(out), plan, host
        self.candidate = Path(candidate)
        self.source_manifest = source_manifest
        self.t0 = ops.now() if started is None else started
        self.final = self.t0 + self.execution_profile['total_seconds']
        self.limit = self.final - self.execution_profile['cleanup_seconds']
        self.write_deadline, self.phase = self.final, 'work'
        self.active, self.absent_groups = {}, set()
        self.log_total, self.interrupted, self.cleaning = 0, False, False
        self.unknown_spawn, self.create_attempted, self.recovered = False, False, False
        self.owned, self.baseline, self.before_pin = None, set(), None
        self.originals, self.root_id, self.folder = {}, None, None
        self.folder_name = 'TripDocket-Recovery-'+run_id
        self.intent = {'name':self.folder_name, 'runtime':plan['runtime'], 'type':plan['device_type']}
        self.next_scan = self.t0
        self.report = {'status':'running','commands':[],'errors':[],'attempts':{},'resources':[],
                       'cleanup_verified':False,'ui_runtime_accepted':False,'pixel_review_accepted':False,
                       'runtime_accepted':False,'started_epoch':time.time(),'whole_device_allocation':'NOT_MEASURED'}
        self.report['execution_profile'] = dict(self.execution_profile)
        self.out.mkdir(mode=0o700)
        self.output_id = identity_of(self.out)
        self.save()

    def timecheck(self):
        require(self.ops.now() < self.limit, self.phase+' deadline reached')
        require(self.cleaning or not self.interrupted, 'Interrupted')

    def checkpoint(self, *, force_resources=False, command_owner=None):
        self.timecheck()
        if not self.cleaning and (force_resources or self.ops.now() >= self.next_scan):
            if command_owner is None:
                self.monitor()
            else:
                self.monitor(command_owner=command_owner)
        if force_resources:
            self.timecheck()  # Include the final resource read in admission.

    def monitor(self, *, command_owner=None):
        started = self.ops.now()
        # Admission and active work retain the stop reserve. Only the command's
        # transient, verified post-success context can use its original total
        # deadline for final accounting; no receipt field grants that authority.
        owner = self if command_owner is None else command_owner
        pending = owner.report['commands'][-1] if owner.report['commands'] else None
        unfinished = pending is not None and 'finish' not in pending
        context = getattr(owner, '_finalizing_success', None)
        finalized = (unfinished and context is not None and context[0] is pending
                     and context[1].pid == pending.get('pgid')
                     and context[1].returncode == 0
                     and not owner.active and not owner.unknown_spawn
                     and context[1].pid in owner.absent_groups)
        # Native phase scans allow30s after a retained export scan exceeded15s.
        # Exact active owned boot waits use the immutable profile's scan allowance:
        # default15s, hosted ARM60s, hosted Intel300s after a 61s traversal during
        # simulator migration. Only those policies keep their allowance for the same
        # verified successful boot's final accounting; ordinary finalization,
        # other discovery, capability and evidence retain5s. The separately scoped
        # final checkout checks below include admission in their fixed20s cap.
        # No command/global/stop deadline is extended.
        phase_scan = unfinished and pending.get('id') in ('phase-prepare', 'phase-export', 'phase-restore')
        boot_process = (self.active.get(pending.get('pgid'))
                        if owner is self and unfinished and pending.get('id') == 'boot-ready' else None)
        hosted_boot_finalized = (owner is self and finalized
                                 and any(self.execution_profile is EXECUTION_PROFILES[name]
                                         for name in ('hosted-intel-v1', 'hosted-arm-v1'))
                                 and type(context[1].returncode) is int)
        boot_scan = (owner is self and unfinished and pending.get('id') == 'boot-ready'
                     and ((boot_process is not None and boot_process.pid == pending.get('pgid'))
                          or hosted_boot_finalized)
                     and self.owned is not None
                     and pending.get('argv') == ['/usr/bin/xcrun', 'simctl', 'bootstatus', self.owned, '-b'])
        checkout = getattr(self, '_final_checkout_scope', None)
        checkout_end = (checkout.scan_deadline(pending, finalized)
                        if owner is self and type(checkout) is _FinalCheckoutScope
                        and checkout.owner is self
                        and checkout.command in _FINAL_CHECKOUT_COMMANDS
                        and any(self.execution_profile is EXECUTION_PROFILES[name]
                                for name in ('hosted-intel-v1', 'hosted-arm-v1')) else None)
        allowance = (CAPS['phase_scan_seconds'] if phase_scan or checkout_end is not None else
                     self.execution_profile['boot_scan_seconds'] if boot_scan else CAPS['scan_seconds'])
        deadline = min(self.limit, owner.limit, started+allowance)
        if checkout_end is not None:
            deadline = min(deadline, checkout_end)
        if unfinished:
            deadline = min(deadline, owner.t0+pending[
                'command_deadline' if finalized else 'work_deadline'])
        primary = self.report['commands'][-1] if self.report['commands'] else None
        if owner is not self and primary is not None and 'finish' not in primary:
            # A delegated child cannot spend the still-running primary's stop
            # reserve, even if the child's own work deadline is later.
            deadline = min(deadline, self.t0+primary['work_deadline'])
        def active_test_writer(context, record):
            if (record is None or 'finish' in record or record.get('id') not in
                    ('phase-prepare', 'phase-export', 'phase-restore', 'selected-tests')):
                return False
            pid = record.get('pgid')
            process = context.active.get(pid)
            return process is not None and process.pid == pid
        restart_allowed = active_test_writer(owner, pending)
        if (owner is not self and getattr(owner, 'parent', None) is self
                and owner.ops is self.ops
                and owner.report is self.report.get('biometric_bridge')
                and primary is not None and primary.get('id') == 'selected-tests'):
            # The private biometric Bridge delegates scans while the parent
            # still owns xcodebuild; the bridge is not itself the test writer.
            restart_allowed = restart_allowed or active_test_writer(self, primary)
        observation = dict(started_elapsed=started-self.t0, deadline_elapsed=deadline-self.t0,
                           requested_scan_seconds=allowance, stage='free_space_before', traversal={})
        def check():
            self.timecheck()
            require(self.ops.now() < deadline, 'Output scan deadline exceeded')
        try:
            check()
            require(shutil.disk_usage(self.out).free >= CAPS['work_free_bytes'], 'Work free-space floor reached')
            check()
            observation['stage'] = 'traversal'
            row = live_sizes(self.out, self.output_id, self.ops.now, deadline, self.timecheck,
                             observation=observation['traversal'],
                             allow_xcresult_restart=restart_allowed,
                             allow_products_restart=restart_allowed)
            check()
            observation['stage'] = 'free_space_after'
            free = shutil.disk_usage(self.out).free
            check()
            require(free >= CAPS['work_free_bytes'], 'Work free-space floor reached')
            finished = self.ops.now()
            row.update(elapsed=finished-self.t0, free_bytes=free)
            # Fixed-size successful-scan telemetry; no paths or per-entry list.
            traversal = observation['traversal']
            row['scan'] = dict(started_elapsed=started-self.t0,
                deadline_elapsed=deadline-self.t0, requested_scan_seconds=allowance,
                duration_seconds=finished-started,
                traversal_duration_seconds=traversal.get('duration_seconds'),
                operation_count=traversal.get('operation_count'),
                encounter_count=traversal.get('encounter_count', 0),
                traversal_attempts=traversal.get('traversal_attempts'),
                max_depth=traversal.get('max_depth'))
        except BaseException as error:
            observation.update(status='failed', finished_elapsed=self.ops.now()-self.t0,
                               error=repr(error)[:512], partial_counts_are_not_valid_accounting=True)
            # Preserve the first failure if later evidence handling also scans.
            # No I/O, extra probe or child process is added on this failure path.
            self.report.setdefault('resource_scan_failure', observation)
            raise
        self.report['resources'].append(row)
        self.next_scan = self.ops.now()+CAPS['scan_interval_seconds']

    def persist(self, name, value):
        self.checkpoint()
        data = encoded(value)
        require(len(data) <= 32*MIB, 'Sidecar exceeds cap')
        with (self.out/name).open('xb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        self.checkpoint()
        return {'path':name,'sha256':hashlib.sha256(data).hexdigest()}

    def sim(self, label, *args, cap=30):
        return self.command(label,['/usr/bin/xcrun','simctl',*args],cap)

    def once(self, label):
        require(not self.report['attempts'].get(label), 'One-shot action already attempted: '+label)
        self.report['attempts'][label] = 1
        self.save()

    def source(self):
        expected = self.source_manifest
        actual = tree_manifest(self.candidate,self.checkpoint,64*MIB)
        actual = {k: {'sha256':v['sha256'],'bytes':v['bytes'],'executable':bool(v['mode']&0o111)}
                  for k,v in actual.items() if v['kind']=='file'}
        require(actual == expected,'Integrated candidate changed')
        self.report['candidate_verified'] = True

    def owned_root(self):
        require(self.owned and self.recovered and self.owned not in self.baseline,'Unconfirmed device ownership')
        root = Path.home()/'Library/Developer/CoreSimulator/Devices'/self.owned
        current = identity_of(root)
        if self.root_id is None: self.root_id = current
        require(current == self.root_id,'Owned simulator root changed')
        return root

    def owned_path(self, value, relative_prefix, leaf=None):
        root = self.owned_root()
        path = Path(value.strip())
        identity_of(path)
        require(path.is_relative_to(root),'Path escaped owned simulator')
        relative = path.relative_to(root).parts
        require(tuple(relative[:len(relative_prefix)]) == relative_prefix,'Unexpected container layout')
        tail = relative[len(relative_prefix):]
        require(len(tail) == (2 if leaf else 1),'Unexpected container depth')
        uuid.UUID(tail[0])
        if leaf: require(tail[1] == leaf,'Unexpected app bundle')
        return path

    def setup(self):
        self.source()
        require(shutil.disk_usage(self.out).free >= CAPS['admission_free_bytes'],'Admission space fell before native work')
        runtime = json.loads(self.sim('runtime-inventory','list','runtimes','--json'))
        matches = [r for r in runtime['runtimes'] if r['identifier']==self.plan['runtime']]
        require(len(matches)==1 and matches[0].get('isAvailable') is True,'Runtime unavailable')
        require(self.host['machine'] in matches[0].get('supportedArchitectures',[]) and any(
            d['identifier']==self.plan['device_type'] for d in matches[0].get('supportedDeviceTypes',[])), 'Unsupported device/runtime')
        inventory = json.loads(self.sim('baseline-inventory','list','devices','--json'))
        self.baseline = {d['udid'].upper() for _,d in self.devices(inventory)}
        require(not any(d.get('name')==self.intent['name'] for _,d in self.devices(inventory)),'Device intent collision')
        self.report['baseline'] = inventory
        self.report['create_intent'] = self.intent
        self.create_attempted = True
        self.once('create')
        claimed = self.sim('create','create',self.intent['name'],self.intent['type'],self.intent['runtime']).strip()
        claimed = str(uuid.UUID(claimed)).upper()
        self.recover(json.loads(self.sim('created-inventory','list','devices','--json')))
        require(self.owned == claimed,'Create output/inventory mismatch')
        self.owned_root()
        # Establish the run-specific absence proof before first boot starts
        # populating AppGroup. Its ancestor pins still apply after the UI phase.
        self.prepare_files_ui_baseline()
        self.sim('boot','boot',self.owned)
        self.sim('boot-ready','bootstatus',self.owned,'-b',cap=120)

    def discover_ui_files_folder(self, deadline=None, *, allow_inventory_restart=False):
        """A complete bounded, read-only traversal of direct local-provider roots.

        Only pre-UI baseline discovery may discard one timestamp-unstable pass.
        Both passes share the original deadline and cumulative entry cap. Root,
        ancestor, type, link and syscall failures remain fatal; a seen owned
        folder is never forgotten. Post-prepare discovery remains single-pass.
        No Apple storage creation, container RPC or first-match selection.
        """
        root = self.owned_root()
        deadline = min(self.limit, self.ops.now()+CAPS['scan_seconds']) if deadline is None else min(self.limit,deadline)
        fixed_anchors = {}
        observation = {'status':'running','passes':0,'restarts':0,'entries':0,
                       'work_deadline':deadline-self.t0}
        key = 'baseline' if allow_inventory_restart else 'created_folder'
        self.report.setdefault('files_discovery',{})[key] = observation
        def check():
            self.timecheck()
            require(self.ops.now()<deadline,'Files folder discovery deadline reached')
            require(self.owned_root()==root,'Owned root changed during Files discovery')
        def directory(path):
            check()
            value = identity_of(path)
            check()
            return value
        def complete_pass():
            anchors, candidates = {}, []
            parent = root
            for part in ('data','Containers','Shared','AppGroup'):
                parent = parent/part
                check()
                try: current = directory(parent)
                except FileNotFoundError as error:
                    if error.errno != errno.ENOENT: raise
                    # Missing container ancestors are permitted only before the
                    # owned folder exists. Existing baseline anchors remain strict.
                    check()
                    for relative,pin in {**self.report.get('files_ui_baseline',{}).get('anchors',{}),**fixed_anchors}.items():
                        require(directory(root/relative)==pin,'Files baseline ancestor changed')
                    return candidates,anchors,True
                relative = parent.relative_to(root).as_posix()
                if relative in fixed_anchors:
                    require(current==fixed_anchors[relative],'Files baseline ancestor changed between discovery passes')
                anchors[relative] = current
            groups = parent
            root_before = groups.stat()
            names = []
            with os.scandir(groups) as entries:
                for entry in entries:
                    check()
                    require(observation['entries']<CAPS['scan_entries'],'Files group entry cap exceeded')
                    observation['entries'] += 1
                    metadata = entry.stat(follow_symlinks=False)
                    check()
                    require(stat.S_ISDIR(metadata.st_mode),'Unexpected Files group entry type')
                    uuid.UUID(entry.name)
                    names.append(entry.name)
            for name in sorted(names):
                group = groups/name
                group_id = directory(group)
                provider = group/'File Provider Storage'
                try: provider_id = directory(provider)
                except FileNotFoundError as error:
                    if error.errno != errno.ENOENT: raise
                    require(directory(group)==group_id,'Files group changed during discovery')
                    continue
                folder = provider/self.folder_name
                try: folder_id = directory(folder)
                except FileNotFoundError as error:
                    if error.errno != errno.ENOENT: raise
                else:
                    candidates.append({'path':str(folder),'identity':folder_id,
                                       'provider_identity':provider_id,'group_identity':group_id})
                    require(len(candidates)<=1,'Ambiguous owned Files destination')
                require(directory(provider)==provider_id and directory(group)==group_id,
                        'Files ancestor changed during discovery')
            check()
            root_after = groups.stat()
            require(stat.S_ISDIR(root_before.st_mode) and stat.S_ISDIR(root_after.st_mode)
                    and [root_before.st_dev,root_before.st_ino]==anchors[groups.relative_to(root).as_posix()]
                    and [root_after.st_dev,root_after.st_ino]==anchors[groups.relative_to(root).as_posix()],
                    'Files group root identity changed during discovery')
            stable = ((root_before.st_mtime_ns,root_before.st_ctime_ns)
                      ==(root_after.st_mtime_ns,root_after.st_ctime_ns))
            for relative,pin in self.report.get('files_ui_baseline',{}).get('anchors',{}).items():
                require(directory(root/relative)==pin,'Files baseline ancestor changed')
            for relative,pin in anchors.items():
                require(directory(root/relative)==pin,'Files ancestor changed after discovery')
            check()
            return candidates,anchors,stable
        try:
            for attempt in range(2 if allow_inventory_restart else 1):
                check()
                observation['passes'] += 1
                candidates,anchors,stable = complete_pass()
                if allow_inventory_restart:
                    require(not candidates,'Owned Files name already exists before UI preparation')
                if stable:
                    observation['status'] = 'complete'
                    return candidates,anchors
                require(allow_inventory_restart and attempt==0,
                        'Files group inventory changed during discovery')
                # No candidate/partial result survives. These already verified
                # ancestor identities must also hold throughout the fresh pass.
                fixed_anchors = anchors
                observation['restarts'] += 1
                check()
        except Exception as error:
            observation.update(status='failed',error=repr(error)[:256])
            raise

    def prepare_files_ui_baseline(self):
        self.once('files-ui-baseline')
        candidates,anchors = self.discover_ui_files_folder(allow_inventory_restart=True)
        require(not candidates,'Owned Files name already exists before UI preparation')
        self.report['files_ui_baseline'] = {'owned_root_identity':self.root_id,
            'folder_name':self.folder_name,'absent':True,'anchors':anchors}
        self.save()

    def create_owned_files_fixture(self):
        # The real picker initialized its provider and the exact selected case
        # proved the fixture stopped. Only then create this run's empty leaf.
        require(self.report.get('phase_passed',{}).get('prepare') is True,
                'UI provider preparation did not pass')
        require(not self.active and not self.unknown_spawn,'Preparation writer ownership unresolved')
        baseline = self.report.get('files_ui_baseline',{})
        require(baseline.get('absent') is True and baseline.get('folder_name')==self.folder_name
                and baseline.get('owned_root_identity')==self.root_id,'Files baseline is unbound')
        require(self.folder is None,'Owned fixture already initialized')
        candidates,_ = self.discover_ui_files_folder()
        require(not candidates,'Owned Files name already exists after UI preparation')
        self.setup_files()
        self.bind_created_empty_folder()

    def bind_created_empty_folder(self):
        require(self.report.get('phase_passed',{}).get('prepare') is True,
                'UI provider preparation did not pass')
        baseline = self.report.get('files_ui_baseline',{})
        require(baseline.get('absent') is True and baseline.get('folder_name')==self.folder_name
                and baseline.get('owned_root_identity')==self.root_id,'Files baseline is unbound')
        expected = self.report.get('files_fixture_creation')
        require(isinstance(expected,dict) and expected.get('exclusive_mkdir') is True,
                'Missing exclusive fixture creation proof')
        deadline = min(self.limit,self.ops.now()+CAPS['scan_seconds'])
        candidates,_ = self.discover_ui_files_folder(deadline)
        require(len(candidates)==1,'Missing unique owned Files destination')
        selected = candidates[0]
        require(all(selected.get(key)==expected.get(key) for key in
                    ('path','identity','provider_identity','group_identity')),
                'Exclusively created Files fixture identity changed')
        self.bind_empty_files_folder(selected,deadline,
                'exclusive host mkdir after real Files provider preparation')

    def adopt_native_files_fixture(self):
        require(self.report.get('phase_passed',{}).get('prepare') is True,
                'UI provider preparation did not pass')
        require(not self.active and not self.unknown_spawn,'Preparation writer ownership unresolved')
        baseline = self.report.get('files_ui_baseline',{})
        require(baseline.get('absent') is True and baseline.get('folder_name')==self.folder_name
                and baseline.get('owned_root_identity')==self.root_id,'Files baseline is unbound')
        require(self.report.get('native_files_preparation')=={
                    'folder_name':self.folder_name,'phase':'prepare','request':'native_new_folder'},
                'Native folder preparation was not requested')
        commands = [row for row in self.report['commands'] if row['id']=='phase-prepare']
        require(len(commands)==1 and commands[0].get('outcome')=='completed'
                and commands[0].get('returncode')==0
                and commands[0].get('stop',{}).get('leader_reaped') is True
                and commands[0].get('stop',{}).get('group_absent') is True
                and not commands[0].get('close_error') and not commands[0].get('log_close_errors'),
                'Native folder preparation command did not close successfully')
        require(self.folder is None,'Owned fixture already initialized')
        self.once('native-files-adopt')
        deadline = min(self.limit,self.ops.now()+CAPS['scan_seconds'])
        candidates,_ = self.discover_ui_files_folder(deadline)
        require(len(candidates)==1,'Missing unique native Files destination')
        self.bind_empty_files_folder(candidates[0],deadline,
                'native Files New Folder during prepare; host adopted after fixture stopped')

    def bind_empty_files_folder(self, selected, deadline, creation):
        # Both origins share the exact descriptor/identity/empty verification.
        # Native adoption never creates a provider directory or writes a file.
        folder = Path(selected['path'])
        def check():
            self.timecheck()
            require(self.ops.now()<deadline,'Empty Files folder verification deadline reached')
            self.owned_root()
        # All reader descriptors close even if another close raises. The UI
        # test is already terminal; no poll/bridge race or inferred empty state.
        with ExitStack() as descriptors:
            opened = []
            for path,pin in [(folder.parent.parent,selected['group_identity']),
                             (folder.parent,selected['provider_identity']),
                             (folder,selected['identity'])]:
                check()
                fd = os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                descriptors.callback(os.close,fd)
                opened.append((fd,path,pin))
                check()
                metadata = os.fstat(fd)
                require([metadata.st_dev,metadata.st_ino]==pin and identity_of(path)==pin,
                        'Owned Files directory changed before pin')
                check()
            empty_fd = fd
            before = os.fstat(empty_fd)
            check()
            with os.scandir(empty_fd) as entries:
                for _ in entries:
                    check()
                    raise RuntimeError('Owned Files folder was not empty')
            check()
            after = os.fstat(empty_fd)
            require((before.st_dev,before.st_ino,before.st_mtime_ns,before.st_ctime_ns)
                    ==(after.st_dev,after.st_ino,after.st_mtime_ns,after.st_ctime_ns),
                    'Owned Files folder changed during empty verification')
            for descriptor,path,pin in opened:
                check()
                final_metadata = os.fstat(descriptor)
                require(stat.S_ISDIR(final_metadata.st_mode)
                        and [final_metadata.st_dev,final_metadata.st_ino]==pin,
                        'Owned Files descriptor changed after pin')
                check()
                require(identity_of(path)==pin,'Owned Files path changed after pin')
            check()
        self.folder,self.folder_id,self.provider_id = folder,selected['identity'],selected['provider_identity']
        self.files_group_id = selected['group_identity']
        self.report['files_folder'] = {**selected,'initially_empty':True,
            'creation':creation,
            'empty_boundary':'after prepare case, before export case','fixture_verified':True}
        self.save()


    def wait_files_provider(self, group, deadline):
        # Observe only the existing provider leaf within the original lookup
        # work deadline. Never create Apple storage or issue another command.
        provider = group/'File Provider Storage'
        original_limit = self.limit
        self.limit = min(original_limit, deadline)
        observation = {'start':self.ops.now()-self.t0, 'work_deadline':self.limit-self.t0,
                       'probes':0, 'absent_observations':0, 'status':'pending', 'stage':'group_pin'}
        self.report['files_provider_readiness'] = observation
        group_fd = None
        try:
            self.checkpoint()
            group_id = identity_of(group)
            self.timecheck()
            group_fd = os.open(group,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            self.timecheck()
            def checked():
                require(self.ops.now()<self.limit,'Files provider readiness deadline reached')
                self.checkpoint()
                self.owned_root()
                self.timecheck()
                require(identity_of(group)==group_id,'Files group changed while observing provider')
                self.timecheck()
                st = os.fstat(group_fd)
                require([st.st_dev,st.st_ino]==group_id,'Pinned Files group changed')
                require(self.ops.now()<self.limit,'Files provider readiness deadline reached')
            while True:
                checked()
                observation['probes'] += 1
                observation['stage'] = 'leaf_stat'
                try:
                    leaf = os.stat(provider.name,dir_fd=group_fd,follow_symlinks=False)
                except FileNotFoundError as error:
                    if error.errno != errno.ENOENT: raise
                    # This syscall addresses only the exact leaf beneath the
                    # pinned group. A missing group/root is never retried.
                    observation['absent_observations'] += 1
                    observation['last_absence'] = {'errno':error.errno,'filename':error.filename if error.filename==provider.name else None}
                    checked()
                    self.ops.sleep(min(.05,self.limit-self.ops.now()))
                    continue
                checked()
                require(stat.S_ISDIR(leaf.st_mode),'Files provider is not a real directory')
                provider_id = [leaf.st_dev,leaf.st_ino]
                observation['stage'] = 'leaf_identity'
                require(identity_of(provider)==provider_id,'Provider changed during readiness observation')
                self.timecheck()
                observation['stage'] = 'leaf_open'
                provider_fd = os.open(provider.name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=group_fd)
                try:
                    self.timecheck()
                    st = os.fstat(provider_fd)
                    self.timecheck()
                    require([st.st_dev,st.st_ino]==provider_id,'Provider changed during open')
                    observation['stage'] = 'leaf_recheck'
                    checked()
                    require(identity_of(provider)==provider_id,'Provider changed after open')
                    checked()
                    closing_group = group_fd
                    group_fd = None
                    os.close(closing_group)
                    self.timecheck()
                    observation.update(status='ready',finish=self.ops.now()-self.t0,group_identity=group_id)
                    return provider,provider_id,provider_fd
                except BaseException:
                    os.close(provider_fd)
                    raise
        except BaseException:
            observation.update(status='failed',finish=self.ops.now()-self.t0)
            raise
        finally:
            try:
                if group_fd is not None: os.close(group_fd)
            finally:
                self.limit = original_limit

    def setup_files(self):
        self.once('files-group')
        provider_fd = None
        stage = 'group_lookup'
        try:
            try:
                output = self.sim('files-group','get_app_container',self.owned,FILES_BUNDLE,'groups')
                lookup_deadline = self.t0+self.report['commands'][-1]['work_deadline']
                stage = 'group_parse'
                pairs = [line.split('\t') for line in output.splitlines() if line.strip()]
                require(all(len(x)==2 and all(x) for x in pairs),'Malformed Files group list')
                matches = [value for key,value in pairs if key==GROUP]
                require(len(matches)==1,'Missing or ambiguous local Files group')
                stage = 'group_identity'
                group = self.owned_path(matches[0],('data','Containers','Shared','AppGroup'))
                stage = 'provider_readiness'
                provider,self.provider_id,provider_fd = self.wait_files_provider(group,lookup_deadline)
            except BaseException as error:
                self.report['files_setup_primary_error'] = repr(error)
                diagnostic = {'stage':stage,'type':type(error).__name__,'errno':getattr(error,'errno',None)}
                filename = getattr(error,'filename',None)
                if isinstance(filename,str) and len(filename)<=1024:
                    root = Path.home()/'Library/Developer/CoreSimulator/Devices'/self.owned
                    path = Path(filename)
                    if path.is_absolute() and path.is_relative_to(root) and '..' not in path.parts:
                        diagnostic['owned_relative_filename'] = str(path.relative_to(root))
                    elif filename=='File Provider Storage':
                        diagnostic['provider_leaf_filename'] = filename
                self.report['files_setup_failure'] = diagnostic
                raise
            # Readiness, not prior process startup, authorizes only this owned
            # empty folder. Recheck both named provider and its held descriptor.
            root = self.owned_root()
            for relative,pin in self.report.get('files_ui_baseline',{}).get('anchors',{}).items():
                self.timecheck()
                require(identity_of(root/relative)==pin,'Files baseline ancestor changed before mkdir')
            self.files_group_id = self.report['files_provider_readiness']['group_identity']
            require(identity_of(group)==self.files_group_id,'Files group changed before mkdir')
            require(identity_of(provider)==self.provider_id,'Provider changed before mkdir')
            st = os.fstat(provider_fd)
            require([st.st_dev,st.st_ino]==self.provider_id,'Pinned provider descriptor changed')
            self.timecheck()
            os.mkdir(self.folder_name,mode=0o700,dir_fd=provider_fd)
            self.timecheck()
            child_fd = os.open(self.folder_name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=provider_fd)
            try:
                child = os.fstat(child_fd)
                self.folder_id = [child.st_dev,child.st_ino]
                self.timecheck()
                with os.scandir(child_fd) as entries:
                    require(next(entries,None) is None,'Owned folder did not start empty')
                self.timecheck()
            finally: os.close(child_fd)
            self.folder = provider/self.folder_name
            self.verify_folder()
            self.report['files_fixture_creation'] = {'path':str(self.folder),
                'identity':self.folder_id,'provider_identity':self.provider_id,
                'group_identity':self.files_group_id,'exclusive_mkdir':True}
            self.report['files_folder'] = {'path':str(self.folder),'identity':self.folder_id,'provider_identity':self.provider_id,'initially_empty':True}
            self.save()
        finally:
            if provider_fd is not None: os.close(provider_fd)

    def verify_folder(self):
        self.owned_root()
        require(self.folder is not None and identity_of(self.folder)==self.folder_id
                and identity_of(self.folder.parent)==self.provider_id,'Files ownership changed')
        if hasattr(self,'files_group_id'):
            require(identity_of(self.folder.parent.parent)==self.files_group_id,'Files group ownership changed')

    def copy_tree(self, source, target, manifest):
        self.checkpoint()
        target.mkdir(mode=0o700)
        for relative, item in manifest.items():
            self.checkpoint()
            destination = target/relative
            if item['kind']=='directory':
                destination.mkdir(mode=0o700)
            else:
                fd = os.open(source/relative,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
                with os.fdopen(fd,'rb') as inp, destination.open('xb') as out:
                    while chunk := inp.read(MIB):
                        self.checkpoint()
                        out.write(chunk)
                destination.chmod(item['mode'])
        for relative,item in reversed(list(manifest.items())):
            if item['kind']=='directory': (target/relative).chmod(item['mode'])
        require(tree_manifest(target,self.checkpoint)==manifest,'Copied evidence mismatch')
        require(tree_manifest(source,self.checkpoint)==manifest,'Original changed during copy')

    def preserve_result(self, phase):
        raw = self.out/(phase+'.xcresult')
        manifest = tree_manifest(raw,self.checkpoint)
        require(manifest,'Empty xcresult')
        reference = self.persist(phase+'-original-manifest.json',manifest)
        self.originals[phase] = manifest
        self.report.setdefault('original_results',{})[phase] = reference
        self.save()  # Original manifest is durable before any reader starts.
        copy = self.out/(phase+'-inspection.xcresult')
        self.copy_tree(raw,copy,manifest)
        return copy

    def verify_original_results(self):
        for phase,manifest in self.originals.items():
            require(tree_manifest(self.out/(phase+'.xcresult'),self.checkpoint)==manifest,'Original xcresult changed or disappeared')

    def read_result(self, phase, copy, diagnostic=False):
        summary = json.loads(self.command(phase+'-summary',['/usr/bin/xcrun','xcresulttool','get','test-results','summary','--path',str(copy),'--compact'],30))
        tree = json.loads(self.command(phase+'-tests',['/usr/bin/xcrun','xcresulttool','get','test-results','tests','--path',str(copy),'--compact'],30))
        validation_error = None
        try: validate_result(summary,tree,CASES[phase],self.owned)
        except BaseException as error: validation_error = error
        if validation_error is None and not diagnostic:
            self.report.setdefault('phase_passed',{})[phase] = True
        self.persist(phase+'-parsed-tests.json',{'summary':summary,'tests':tree})
        destination = self.out/(phase+'-attachments')
        require(not destination.exists(),'Attachment destination preexists')
        self.command(phase+'-attachments',['/usr/bin/xcrun','xcresulttool','export','attachments','--path',str(copy),'--output-path',str(destination),'--test-id',CASES[phase]],60)
        attachments = tree_manifest(destination,self.checkpoint)
        require(any(n.endswith('.png') for n in attachments) and any(n.endswith('.txt') for n in attachments),'Missing PNG or AX attachments')
        self.persist(phase+'-attachment-manifest.json',attachments)
        self.verify_original_results()
        if validation_error is not None and not diagnostic: raise validation_error

    def app_state(self, phase):
        bundle = self.owned_path(self.sim(phase+'-bundle','get_app_container',self.owned,BUNDLE,'app'),
                                 ('data','Containers','Bundle','Application'),'Tripfolio.app')
        manifest = tree_manifest(bundle,self.checkpoint,256*MIB)
        require('Tripfolio' in manifest and manifest['Tripfolio']['mode']&0o111,'App executable missing')
        if 'app_manifest' in self.report: require(manifest==self.report['app_manifest'],'App changed across phases')
        self.report['app_manifest'] = manifest
        # Exact executable path, not a substring of a bundle ID or a global kill.
        processes = self.command(phase+'-app-stopped',['/bin/ps','-axww','-o','pid=,command='],20)
        executable = str(bundle/'Tripfolio')
        records = [record for record in self.report['commands'] if record['id']==phase+'-app-stopped']
        require(len(records)==1 and records[0].get('returncode')==0
                and type(records[0].get('pgid')) is int, 'Unbound process listing')
        reader_pid = records[0]['pgid']
        reader_seen = False
        require(processes.strip(), 'Empty process listing cannot prove the app stopped')
        for line in processes.splitlines():
            match = re.fullmatch(r'\s*([0-9]+)\s+(.*)',line)
            require(match is not None,'Unexpected process listing')
            command = match.group(2)
            if int(match.group(1)) == reader_pid:
                require(command.startswith('/bin/ps ') or command.startswith('ps '), 'Process reader PID has unexpected command')
                reader_seen = True
            require(command != executable and not command.startswith(executable+' ')
                    and command != 'Tripfolio' and not command.startswith('Tripfolio '),
                    'App running or ambiguous at snapshot boundary')
        require(reader_seen, 'Process listing omitted its own reader')
        data = self.owned_path(self.sim(phase+'-data','get_app_container',self.owned,BUNDLE,'data'),
                               ('data','Containers','Data','Application'))
        root = data/'Library/Application Support/TripfolioUITesting'
        identity_of(root)
        self.source()
        return root

    def phase_argv(self, phase):
        testcase = str(self.execution_profile['prepare_case_seconds' if phase=='prepare' else 'phase_case_seconds'])
        return [self.host['developer_dir']+'/usr/bin/xcodebuild','-project','Tripfolio.xcodeproj','-scheme','Tripfolio',
                '-configuration','Debug','-destination','platform=iOS Simulator,id='+self.owned,
                '-destination-timeout','30','-parallel-testing-enabled','NO','-maximum-concurrent-test-simulator-destinations','1',
                '-collect-test-diagnostics','never','-default-test-execution-time-allowance',testcase,
                '-maximum-test-execution-time-allowance',testcase,'-derivedDataPath',str(self.out/'DerivedData'),
                '-resultBundlePath',str(self.out/(phase+'.xcresult')),
                '-only-testing:TripfolioUITests/'+CASES[phase].removesuffix('()'),
                'COMPILER_INDEX_STORE_ENABLE=NO','CODE_SIGNING_ALLOWED=NO','test']

    def run_phase(self, phase):
        require(phase in CASES,'Unknown phase')
        phase_cap = self.execution_profile['prepare_command_seconds' if phase=='prepare' else 'phase_command_seconds']
        if phase=='restore': self.authorize_restore()
        if phase=='prepare':
            require(self.folder is None and self.report.get('files_ui_baseline',{}).get('absent') is True,
                    'UI folder preparation requires an absent owned destination')
        else:
            require(self.report.get('phase_passed',{}).get('prepare') is True,
                    'Deterministic UI preparation boundary missing')
            require(self.report.get('files_folder',{}).get('fixture_verified') is True,
                    'Exclusive empty fixture verification missing')
            self.verify_folder()
        self.once('phase-'+phase)
        # Observations are bounded to these three one-shot phases. The shared
        # original work deadline is never reset or extended for preparation.
        started = self.ops.now()
        budget = {'started_elapsed':started-self.t0,
                  'original_work_deadline_elapsed':self.limit-self.t0,
                  'remaining_work_before_seconds':self.limit-started,
                  'requested_command_cap_seconds':phase_cap,
                  'selected_case_max_seconds':self.execution_profile['prepare_case_seconds' if phase=='prepare' else 'phase_case_seconds'],
                  'stop_reserve_seconds':8,
                  'command_deadline_ceiling_elapsed':min(self.limit,started+phase_cap)-self.t0}
        self.report.setdefault('phase_budget',{})[phase] = budget
        old_env,old_cwd = self.ops.env,self.ops.cwd
        self.ops.env = {**old_env,'TEST_RUNNER_TRIPDOCKET_RECOVERY_UI':'1',
                        'TEST_RUNNER_TRIPDOCKET_RECOVERY_PHASE':phase,'TEST_RUNNER_TRIPDOCKET_RECOVERY_FOLDER':self.folder_name,
                        'TEST_RUNNER_NSUnbufferedIO':'YES','NSUnbufferedIO':'YES'}
        self.ops.env.pop('TEST_RUNNER_TRIPDOCKET_RECOVERY_CREATE_FOLDER',None)
        self.ops.env.pop('TEST_RUNNER_TRIPDOCKET_RECOVERY_EXECUTION_PROFILE',None)
        if self.execution_profile['ui_profile'] is not None:
            self.ops.env['TEST_RUNNER_TRIPDOCKET_RECOVERY_EXECUTION_PROFILE'] = self.execution_profile['ui_profile']
        if phase=='prepare':
            self.ops.env['TEST_RUNNER_TRIPDOCKET_RECOVERY_CREATE_FOLDER']='1'
            self.report['native_files_preparation'] = {
                'folder_name':self.folder_name,'phase':'prepare','request':'native_new_folder'}
        self.ops.cwd = self.candidate
        try:
            self.command('phase-'+phase,self.phase_argv(phase),phase_cap)
        except BaseException:
            self.failure_evidence(phase)
            raise
        finally:
            self.ops.env,self.ops.cwd = old_env,old_cwd
            budget['remaining_work_after_command_seconds'] = self.limit-self.ops.now()
        copy = self.preserve_result(phase)
        self.read_result(phase,copy)
        budget['remaining_work_after_evidence_seconds'] = self.limit-self.ops.now()
        if phase=='prepare': return None
        return self.app_state(phase)

    def failure_evidence(self, phase):
        row = self.report.setdefault('failure_evidence',{}).setdefault(phase,{'preserved':False})
        original_limit = self.limit
        try:
            require(not self.active and not self.unknown_spawn, 'Writer ownership unresolved')
            require(original_limit-self.ops.now() > 10, 'No work budget remains for failure evidence')
            self.limit = min(original_limit,self.ops.now()+60)
            raw = self.out/(phase+'.xcresult')
            require(raw.is_dir() and not raw.is_symlink(), 'No complete result directory was produced')
            copy = self.preserve_result(phase)
            row['preserved'] = True
            row['manifest'] = self.report['original_results'][phase]
            # Diagnostic readers never mark a phase passed and never run a test.
            self.read_result(phase,copy,diagnostic=True)
            row['diagnostics_complete'] = True
        except BaseException as error:
            row['unpreserved_or_incomplete_reason'] = repr(error)
        finally:
            self.limit = original_limit
            self.save()

    def comparator(self, label, args):
        self.verify_folder()
        self.source()
        raw = self.command(label,[self.host['python'],'-B',str(self.candidate/'scripts/verify-recovery-evidence.py'),
                                *args,'--files-folder',str(self.folder)],45)
        result = json.loads(raw)
        require(result.get('comparison')=='PASS' and result.get('ui_execution_accepted') is False
                and result.get('pixel_review_accepted') is False,'Comparator did not return bounded evidence PASS')
        return result

    def snapshot_valid(self, path, pin):
        require(file_digest(path/'manifest.json',self.checkpoint)==pin,'Snapshot manifest changed')
        manifest = json_file(path/'manifest.json',16384)
        required = {'active-before.json','catalog-before.json','original-before.pdf','Documents.tripbackup'}
        require(manifest.get('format')==1 and manifest.get('scope')=='offline-synthetic-equality-only'
                and set(manifest.get('files',{}))==required,'Incomplete snapshot manifest')
        require({p.name for p in path.iterdir()}==required|{'manifest.json'},'Unexpected snapshot contents')
        for name,item in manifest['files'].items():
            require(file_digest(path/name,self.checkpoint)==item['sha256'] and (path/name).stat().st_size==item['bytes'],'Incomplete or changed snapshot')
        self.verify_folder()
        require(file_digest(self.folder/'Documents.tripbackup',self.checkpoint)==manifest['files']['Documents.tripbackup']['sha256'],
                'UI backup changed after snapshot')
        return manifest

    def take_snapshot(self, library):
        result = self.comparator('before-snapshot',['snapshot','--library-root',str(library),'--output',str(self.out/'BeforeReset')])
        require(result.get('stage')=='snapshot','Wrong snapshot stage')
        pin = result['manifest_sha256']
        self.snapshot_valid(self.out/'BeforeReset',pin)
        self.before_pin = pin
        self.report['before_reset_pin'] = pin
        self.save()
        require(json_file(self.out/'receipt.json',32*MIB)['before_reset_pin']==pin,'Snapshot pin was not durably recorded')

    def authorize_restore(self):
        require(self.report.get('phase_passed',{}).get('export') is True and self.before_pin,'Export or snapshot gate incomplete')
        require(json_file(self.out/'receipt.json',32*MIB).get('before_reset_pin')==self.before_pin,'Durable snapshot pin missing')
        self.snapshot_valid(self.out/'BeforeReset',self.before_pin)
        self.verify_original_results()

    def work(self):
        self.setup()
        self.run_phase('prepare')
        self.adopt_native_files_fixture()
        library = self.run_phase('export')
        self.take_snapshot(library)
        library = self.run_phase('restore')
        result = self.comparator('after-compare',['compare','--library-root',str(library),'--baseline',str(self.out/'BeforeReset'),
                                                '--expected-manifest-sha256',self.before_pin])
        require(result.get('stage')=='compare' and all(result.get(k) is True for k in
                ['metadata_equal','original_bytes_equal','backup_unchanged','new_active_generation']),'Incomplete restored equality')
        self.persist('comparison.json',result)
        after = self.comparator('after-snapshot',['snapshot','--library-root',str(library),'--output',str(self.out/'AfterRestore')])
        self.snapshot_valid(self.out/'AfterRestore',after['manifest_sha256'])
        self.report['after_restore_pin'] = after['manifest_sha256']
        self.verify_original_results()
        self.source()
        self.monitor()
        self.report['work_complete'] = True
        self.save()

    def cleanup(self):
        self.cleaning,self.phase = True,'cleanup'
        self.write_deadline = min(self.final,self.ops.now()+self.execution_profile['cleanup_seconds'])
        self.limit = self.write_deadline-CAPS['receipt_seconds']
        if self.active or self.unknown_spawn:
            self.error('Unresolved process ownership; all further child processes withheld')
            return
        if self.create_attempted and self.owned is None and not self.recovered:
            try: self.recover(json.loads(self.sim('recover-created','list','devices','--json',
                                                  cap=self.execution_profile['cleanup_inventory_seconds'])))
            except BaseException as error: self.error('Create recovery: '+repr(error))
        if self.owned:
            try:
                self.owned_root()
                for label in ['shutdown','delete']:
                    if self.active or self.unknown_spawn: break
                    try:
                        self.once(label)
                        self.sim(label,label,self.owned,cap=self.execution_profile['cleanup_action_seconds'])
                    except BaseException as error: self.error('Cleanup '+label+': '+repr(error))
            except BaseException as error: self.error('Owned root: '+repr(error))
        if self.create_attempted and not self.active and not self.unknown_spawn:
            try:
                final = json.loads(self.sim('final-inventory','list','devices','--json',
                                           cap=self.execution_profile['cleanup_inventory_seconds']))
                self.report['final_inventory'] = final
                root = Path.home()/'Library/Developer/CoreSimulator/Devices'/(self.owned or '')
                self.report['cleanup_verified'] = (self.owned is not None and final==self.report['baseline']
                                                   and not os.path.lexists(root))
                require(self.report['cleanup_verified'],'Final inventory or owned root differs')
            except BaseException as error: self.error('Final inventory: '+repr(error))
        elif not self.create_attempted:
            self.report['cleanup_verified'] = True

    def run(self):
        require(not self.report.get('run_started'),'Run already attempted')
        self.report['run_started'] = True
        self.save()
        try: self.work()
        except BaseException as error: self.error('Work: '+repr(error))
        finally:
            try: self.cleanup()
            except BaseException as error: self.error('Cleanup: '+repr(error))
            self.phase,self.limit = 'receipt',self.write_deadline
            if self.interrupted: self.error('Interrupted')
            good = (not self.report['errors'] and self.report.get('work_complete') is True
                    and self.report['cleanup_verified'] and not self.active and not self.unknown_spawn)
            self.report['status'] = 'completed_pending_independent_ui_and_pixel_review' if good else 'failed'
            self.report['unresolved_groups'] = sorted(self.active)
            self.report['unknown_spawn'] = self.unknown_spawn
            self.save()
        return 0 if good else 1


def validate_result(summary, tree, case, device):
    counts = {'totalTestCount':1,'passedTests':1,'failedTests':0,'skippedTests':0,'expectedFailures':0}
    require(summary.get('result')=='Passed' and all(type(summary.get(k)) is int and summary[k]==v for k,v in counts.items()),'Unexpected result counts')
    nodes,cases = list(tree['testNodes']),[]
    while nodes:
        require(len(nodes)<10000 and len(cases)<2,'Unexpected result tree size')
        node=nodes.pop();nodes.extend(node.get('children',[]))
        if node.get('nodeType')=='Test Case': cases.append((node.get('nodeIdentifier'),node.get('result')))
    require(cases==[(case,'Passed')],'Expected exactly the selected passing case')
    require([{'id':d.get('deviceId','').upper(),'platform':d.get('platform')} for d in tree['devices']]
            ==[{'id':device,'platform':'iOS Simulator'}],'Unexpected result device')
    configurations=summary.get('devicesAndConfigurations',[])
    require(len(configurations)==1 and configurations[0].get('device',{}).get('deviceId','').upper()==device,'Unexpected result configuration')




