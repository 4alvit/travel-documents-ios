"""Offline regressions for hosted-only boundaries. No native process execution."""
import contextlib
import copy
import errno
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
from pathlib import Path
import signal
import stat
import sys
import uuid
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

HERE=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('hosted',HERE/'recovery_hosted.py')
hosted=importlib.util.module_from_spec(spec)
with patch('subprocess.Popen') as startup,patch('os.killpg') as signals:
    spec.loader.exec_module(hosted)
    startup.assert_not_called();signals.assert_not_called()
PROFILE=json.loads((HERE/'recovery-hosted-profile.json').read_text())
ARM_PROFILE=json.loads((HERE/'recovery-hosted-arm-profile.json').read_text())
SHA='a'*40;BASE='b'*40;HEAD='c'*40
FILES_ALREADY_ABSENT = b'An error was encountered processing the command (domain=NSPOSIXErrorDomain, code=3):\nSimulator device failed to terminate com.apple.DocumentsApp.\nfound nothing to terminate\nUnderlying error (domain=NSPOSIXErrorDomain, code=3):\n\tThe request to terminate "com.apple.DocumentsApp" failed. found nothing to terminate\n\tfound nothing to terminate\n'


class Process:
    def __init__(self, ops, pid, options):
        self.ops, self.pid, self.options = ops, pid, options
        self.started, self.returncode = ops.now(), None
        self.dead = False
        self.poll_calls, self.probe_calls = 0, 0
        self.output = list(options.get('output', []))

    def poll(self):
        self.poll_calls += 1
        if self.poll_calls in self.options.get('poll_errors', {}):
            raise self.options['poll_errors'][self.poll_calls]
        if self.dead:
            self.returncode = self.options.get('exit', 0)
        elif self.ops.now() - self.started >= self.options.get('delay', 0):
            self.returncode = self.options.get('exit', 0)
        return self.returncode


class Ops:
    def __init__(self, *plans):
        self.t, self.plans, self.processes, self.signals = 0., list(plans), [], []
        self.on_spawn = None
        self.probes = []

    def now(self):
        return self.t

    def sleep(self, amount):
        assert amount >= 0
        self.t += amount

    def spawn(self, argv):
        if self.on_spawn:
            self.on_spawn(argv)
        options = self.plans.pop(0) if self.plans else {}
        if options.get('spawn_error'):
            raise OSError('ambiguous constructor failure')
        p = Process(self, len(self.processes) + 101, options)
        self.processes.append(p)
        return p

    def prepare(self, p):
        if p.options.get('prepare_error'):
            raise OSError('pipe setup failure')

    def read(self, p):
        self.t += p.options.get('read_seconds', 0)
        if p.output:
            return [p.output.pop(0)]
        if p.options.get('flood'):
            return [('stdout', b'flood')]
        return []

    def absent(self, p):
        self.probes.append(p.pid)
        p.probe_calls += 1
        if p.probe_calls in p.options.get('probe_errors', {}):
            raise p.options['probe_errors'][p.probe_calls]
        if p.options.get('probe_error'):
            raise PermissionError(errno.EPERM, 'EPERM probe')
        if p.options.get('absent_sequence'):
            return p.options['absent_sequence'].pop(0)
        return p.dead or (p.returncode is not None and not p.options.get('lingering'))

    def send(self, p, sig):
        self.signals.append((p.pid, sig, self.t))
        if p.options.get('signal_error'):
            raise PermissionError(errno.EPERM, 'EPERM signal')
        if not p.options.get('ignore_all') and (sig == signal.SIGKILL or not p.options.get('ignore_term')):
            p.dead = True
        return 'syscall_returned'

    def close(self, p):
        if p.options.get('close_error'):
            raise OSError('close failed')


class PostKillOps(Ops):
    """Pure clock model: post-KILL EPERM stays unknown until explicit absence."""
    def __init__(self, reap_after=.1, absent_after=.2, probe_error=None, kill_result='syscall_returned'):
        super().__init__({'delay': float('inf'), 'ignore_all': True, 'exit': -9})
        self.reap_after, self.absent_after = reap_after, absent_after
        self.probe_error, self.kill_result = probe_error, kill_result
        self.kill_at, self.unknown_count, self.events = None, 0, []
        self.after_poll = self.after_probe = self.after_send = lambda: None

    def spawn(self, argv):
        p = super().spawn(argv)
        original_poll = p.poll
        def poll():
            self.events.append(('poll', self.t))
            if self.kill_at is not None and self.t - self.kill_at >= self.reap_after:
                p.dead = True
            result = original_poll()
            self.after_poll()
            return result
        p.poll = poll
        return p

    def absent(self, p):
        self.events.append(('probe', self.t))
        self.probes.append(p.pid)
        p.probe_calls += 1
        self.after_probe()
        if self.kill_at is None:
            return False
        if self.probe_error is not None:
            raise self.probe_error
        if self.t - self.kill_at < self.absent_after:
            self.unknown_count += 1
            raise PermissionError(errno.EPERM, 'post-KILL unknown')
        return True  # Model RealOps.absent's explicit ESRCH result only.

    def send(self, p, sig):
        self.events.append(('signal', self.t))
        super().send(p, sig)
        if sig == signal.SIGKILL:
            self.kill_at = self.t
        self.after_send()
        return self.kill_result if sig == signal.SIGKILL else 'syscall_returned'


class PostTermOps(Ops):
    """Pure clock model: post-TERM EPERM stays unknown until explicit absence."""
    def __init__(self, reap_after=.1, absent_after=.2, probe_error=None, term_result='syscall_returned'):
        super().__init__({'delay': float('inf'), 'ignore_all': True, 'exit': -15})
        self.reap_after, self.absent_after = reap_after, absent_after
        self.probe_error, self.term_result = probe_error, term_result
        self.term_at, self.unknown_count, self.events = None, 0, []
        self.after_poll = self.after_probe = self.after_send = lambda: None

    def spawn(self, argv):
        p = super().spawn(argv)
        original_poll = p.poll
        def poll():
            self.events.append(('poll', self.t))
            if self.term_at is not None and self.t - self.term_at >= self.reap_after:
                p.dead = True
            result = original_poll()
            self.after_poll()
            return result
        p.poll = poll
        return p

    def absent(self, p):
        self.events.append(('probe', self.t))
        self.probes.append(p.pid)
        p.probe_calls += 1
        self.after_probe()
        if self.term_at is None:
            return False
        if self.probe_error is not None:
            raise self.probe_error
        if self.t - self.term_at < self.absent_after:
            self.unknown_count += 1
            raise PermissionError(errno.EPERM, 'post-TERM unknown')
        return True  # Model RealOps.absent's explicit ESRCH result only.

    def send(self, p, sig):
        assert sig == signal.SIGTERM, 'No escalation after TERM became unknown'
        self.events.append(('signal', self.t))
        super().send(p, sig)
        if sig == signal.SIGTERM:
            self.term_at = self.t
        self.after_send()
        return self.term_result if sig == signal.SIGTERM else 'syscall_returned'


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='trip-hosted-injected-')
        self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name).resolve()
        self.guards=[]
        for name in ['subprocess.Popen','os.killpg','os.kill','os.system']:
            p=patch(name,side_effect=AssertionError('NO NATIVE PROCESS OR SIGNAL'))
            self.guards.append(p.start());self.addCleanup(p.stop)
        p=patch.object(hosted.core.shutil,'disk_usage',return_value=SimpleNamespace(free=32*hosted.core.GIB))
        p.start();self.addCleanup(p.stop)

    def tearDown(self):
        for guard in self.guards:guard.assert_not_called()

    def env(self, profile=None):
        profile = PROFILE if profile is None else profile
        return {'CI':'true','GITHUB_ACTIONS':'true','GITHUB_REPOSITORY':PROFILE['repository'],'GITHUB_JOB':'recovery',
                'GITHUB_WORKFLOW':'CI','TRIPDOCKET_RUNNER_LABEL':profile['runner_label'],'TRIPDOCKET_RUNNER_ENVIRONMENT':'github-hosted',
                'RUNNER_OS':'macOS','TRIPDOCKET_RUNNER_ARCH':profile['runner_arch'],'ImageOS':'macos15','ImageVersion':'test-image',
                'GITHUB_RUN_ATTEMPT':'1','GITHUB_RUN_ID':'123','GITHUB_EVENT_NAME':'pull_request',
                'GITHUB_SHA':SHA,'GITHUB_REF':'refs/pull/1/merge'}

    def test_failure_summary_names_short_errors_and_receipt(self):
        out=self.root/'RecoveryHosted-1-1'
        report={'status':'failed','errors':['Work: phase-export failed','Cleanup: offline','three','four','five','six']}
        summary=hosted.failure_summary(report,out)
        self.assertEqual(summary,{'status':'failed','errors':['Work: phase-export failed','Cleanup: offline',
                         'three','four','five'],'error_count':6,'output':str(out),
                         'receipt':str(out/'receipt.json')})
        self.assertEqual(hosted.failure_summary({},out)['errors'],[])

    def test_main_prints_failure_summary_on_nonzero_run(self):
        event=self.root/'event.json';event.write_text('{}')
        out=self.root/'RecoveryHosted-123-1'
        report={'status':'failed','errors':['Work: phase-export failed']}
        class Fake:
            def __init__(self,*args,**kwargs):self.report=report
            def signal(self,*args):pass
            def run(self):return 1
        env={**self.env(),'GITHUB_WORKSPACE':str(HERE.parent),'GITHUB_EVENT_PATH':str(event)}
        with patch.dict(os.environ,env,clear=True), \
             patch.object(hosted.core,'json_file',side_effect=[PROFILE,{}]), \
             patch.object(hosted,'job_context',return_value={'GITHUB_RUN_ID':'123'}), \
             patch.object(hosted,'select_execution_profile',return_value='hosted-intel-v1'), \
             patch.object(hosted.platform,'machine',return_value='x86_64'), \
             patch.object(hosted,'attempt_output',return_value=out), \
             patch.object(hosted,'HostedRecovery',Fake), \
             contextlib.redirect_stdout(io.StringIO()) as text:
            self.assertEqual(hosted.main(['--run','--profile','hosted-intel-v1']),1)
        self.assertEqual(json.loads(text.getvalue()),{'status':'failed',
                         'errors':['Work: phase-export failed'],'error_count':1,
                         'output':str(out),'receipt':str(out/'receipt.json')})

    def test_arm_profile_cli_is_closed_and_legacy_default_is_unchanged(self):
        for args, expected in [(['--run'], 'hosted-intel-v1'),
                               (['--run', '--profile', 'hosted-arm-v1'], 'hosted-arm-v1')]:
            profile = PROFILE if expected == 'hosted-intel-v1' else ARM_PROFILE
            with patch.object(hosted.core, 'json_file', return_value=profile) as read, \
                 patch.object(hosted, 'job_context', side_effect=RuntimeError('stop before work')), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hosted.main(args), 2)
                read.assert_called_once_with(hosted.PROFILE_FILES[expected])
        with patch.object(hosted.core, 'json_file') as read, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hosted.main(['--profile', 'hosted-arm-v1']), 0)
            read.assert_not_called()
        for value in ('../recovery-hosted-profile.json', '/tmp/profile.json', 'default', 'hosted-arm-v1 '):
            with self.subTest(value=value), patch.object(hosted.core, 'json_file') as read, \
                 contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                hosted.main(['--run', '--profile', value])
            read.assert_not_called()
        with patch.object(hosted.core, 'json_file', return_value=PROFILE), \
             patch.object(hosted, 'job_context') as context, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hosted.main(['--run', '--profile', 'hosted-arm-v1']), 2)
            context.assert_not_called()
        with self.assertRaises(TypeError): hosted.PROFILE_FILES['other'] = Path('/tmp/profile.json')

    def test_arm_profile_has_identical_bounds_and_exact_host_admission(self):
        changed = {'runner_label', 'runner_arch', 'machine', 'execution_profile', 'total_seconds'}
        self.assertEqual({k:v for k,v in ARM_PROFILE.items() if k not in changed},
                         {k:v for k,v in PROFILE.items() if k not in changed})
        intel = hosted.core.execution_profile('hosted-intel-v1')
        arm = hosted.core.execution_profile('hosted-arm-v1')
        self.assertEqual({k:v for k,v in arm.items() if k not in ('name', 'ui_profile', 'total_seconds', 'prepare_command_seconds', 'prepare_case_seconds', 'phase_case_seconds', 'phase_command_seconds', 'boot_scan_seconds')},
                         {k:v for k,v in intel.items() if k not in ('name', 'ui_profile', 'total_seconds', 'prepare_command_seconds', 'prepare_case_seconds', 'phase_case_seconds', 'phase_command_seconds', 'boot_scan_seconds')})
        self.assertEqual((arm['total_seconds'], arm['prepare_command_seconds'], arm['prepare_case_seconds'], arm['phase_case_seconds'], arm['phase_command_seconds'], arm['boot_scan_seconds']), (5340, 1200, 300, 600, 900, 60))
        self.assertEqual((intel['total_seconds'], intel['prepare_command_seconds'], intel['prepare_case_seconds'], intel['phase_case_seconds'], intel['phase_command_seconds'], intel['boot_scan_seconds']), (6000, 1500, 900, 900, 1500, 300))
        for label in ('macos-15', 'macos-15-intel'):
            for arch in ('ARM64', 'X64'):
                for machine in ('arm64', 'x86_64'):
                    env = {**self.env(ARM_PROFILE), 'TRIPDOCKET_RUNNER_LABEL': label,
                           'TRIPDOCKET_RUNNER_ARCH': arch}
                    with self.subTest(label=label, arch=arch, machine=machine):
                        if (label, arch, machine) == ('macos-15', 'ARM64', 'arm64'):
                            job = hosted.job_context(env, ARM_PROFILE, machine)
                            self.assertIs(hosted.select_execution_profile(ARM_PROFILE, job, machine), arm)
                        else:
                            with self.assertRaises(RuntimeError): hosted.job_context(env, ARM_PROFILE, machine)
                            with self.assertRaises(RuntimeError): hosted.select_execution_profile(ARM_PROFILE, env, machine)
        with self.assertRaises(TypeError): arm['total_seconds'] = 9999
        r = self.runner(execution_profile='hosted-arm-v1')
        self.assertEqual((r.t0, r.limit, r.final), (0, 4980, 5340))
        with self.assertRaisesRegex(AttributeError, 'reselected'): r._execution_profile = intel
        for machine in ('x86_64', '', None):
            with self.assertRaises(RuntimeError):
                hosted.core.Recovery(Ops(), self.root/'not-created', {}, {'machine':machine}, 'test', 0,
                    candidate=self.root/'source', source_manifest={}, execution_profile=arm)
        self.assertFalse((self.root/'not-created').exists())
        for field,value in [('total_seconds',5341), ('cleanup_seconds',361), ('runner_environment','self-hosted'),
                            ('execution_profile','hosted-intel-v1')]:
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                hosted.select_execution_profile({**ARM_PROFILE,field:value}, self.env(ARM_PROFILE), 'arm64')

    def test_arm_boot_finalization_requires_verified_success_and_original_bounds(self):
        r,row,_,_,payload,ok=self.hosted_boot_finalization(profile='hosted-arm-v1',label='arm-success')
        self.assertTrue(ok)
        self.assertEqual(r.report['resources'][-1]['scan']['requested_scan_seconds'],60)
        self.assertGreaterEqual(r.report['resources'][-1]['logical'],payload.stat().st_size)
        self.assertEqual((row['work_deadline'],row['command_deadline'],r.limit,r.final),(592.,600.,4980.,5340.))
        for fault in ('unknown','active','unreaped','unconfirmed','unattempted','absence-cache',
                      'identity','nonzero','boolean-exit','profile-copy','unowned','copied-record',
                      'receipt-only','other-argv','other-command'):
            with self.subTest(fault=fault):
                r,row,_,_,_,ok=self.hosted_boot_finalization(profile='hosted-arm-v1',label='arm-'+fault,fault=fault)
                self.assertFalse(ok)
                self.assertEqual(r.report['resource_scan_failure']['requested_scan_seconds'],5)
        for label,options in [('scan',{'delay':60.}),('total',{'closed_at':599.,'delay':1.}),
                              ('global',{'limit':505.}),('cancel',{'fault':'cancel'})]:
            with self.subTest(boundary=label):
                r,row,_,_,_,ok=self.hosted_boot_finalization(profile='hosted-arm-v1',label='arm-'+label,**options)
                self.assertFalse(ok)
                self.assertEqual(row['outcome'],'failed')
        self.assertEqual((hosted.core.CAPS['scan_seconds'],hosted.core.CAPS['phase_scan_seconds'],
                          hosted.core.CAPS['scan_entries'],hosted.core.CAPS['scan_depth']), (5,30,100000,40))

    def test_default_cli_and_invalid_environment_are_inert(self):
        with contextlib.redirect_stdout(io.StringIO()) as text:
            self.assertEqual(hosted.main([]),0)
        self.assertEqual(json.loads(text.getvalue())['native_calls'],0)
        with patch.dict(os.environ,{},clear=True),contextlib.redirect_stdout(io.StringIO()), \
             patch.object(hosted.core.base,'RealOps',side_effect=AssertionError('NO BOUNDARY')) as boundary:
            self.assertEqual(hosted.main(['--run']),2);boundary.assert_not_called()

    def test_job_requires_matching_host_profile_and_valid_attempt(self):
        env=self.env();hosted.job_context(env,PROFILE,'x86_64')
        hosted.job_context({**env,'GITHUB_EVENT_NAME':'schedule','GITHUB_REF':'refs/heads/main'},PROFILE,'x86_64')
        for key,value in [('GITHUB_ACTIONS','false'),('GITHUB_REPOSITORY','other/repo'),('GITHUB_JOB','validate'),
                          ('TRIPDOCKET_RUNNER_LABEL','macos-15'),('TRIPDOCKET_RUNNER_ENVIRONMENT','self-hosted'),
                          ('TRIPDOCKET_RUNNER_ARCH','ARM64'),('GITHUB_RUN_ATTEMPT','0'),('ImageVersion',''),
                          ('ImageOS','macos14'),('GITHUB_EVENT_NAME','pull_request_target'),('GITHUB_SHA','bad'),
                          ('SIMCTL_CHILD_TEST','1'),('DYLD_INSERT_LIBRARIES','/tmp/example')]:
            with self.subTest(key=key),self.assertRaises(RuntimeError):hosted.job_context({**env,key:value},PROFILE,'x86_64')
        with self.assertRaises(RuntimeError):hosted.job_context(env,PROFILE,'arm64')
        # The release pipeline calls this job from its own workflow, where the
        # workflow keeps the caller's name and the job reports the caller's id.
        self.assertEqual(hosted.JOB_IDENTITIES,
                         frozenset({('CI','recovery'),('Quality gate','recovery'),('Release pipeline','recovery')}))
        for workflow in ('Quality gate','Release pipeline'):
            hosted.job_context({**env,'GITHUB_WORKFLOW':workflow,'GITHUB_JOB':'recovery'},PROFILE,'x86_64')
        for workflow,job in [('Release pipeline','check-0'),('Quality gate','validate'),
                             ('checks','recovery'),('Release pipeline','validate')]:
            with self.subTest(workflow=workflow,job=job),self.assertRaises(RuntimeError):
                hosted.job_context({**env,'GITHUB_WORKFLOW':workflow,'GITHUB_JOB':job},PROFILE,'x86_64')

    def test_intel_job_requires_all_three_host_identity_fields(self):
        env=self.env();job=hosted.job_context(env,PROFILE,'x86_64')
        self.assertEqual((job['TRIPDOCKET_RUNNER_LABEL'],job['TRIPDOCKET_RUNNER_ARCH'],PROFILE['machine']),
                         ('macos-15-intel','X64','x86_64'))
        for label in ('macos-15-intel','macos-15'):
            for architecture in ('X64','ARM64'):
                for machine in ('x86_64','arm64'):
                    if (label,architecture,machine)==('macos-15-intel','X64','x86_64'):
                        continue
                    crossed={**env,'TRIPDOCKET_RUNNER_LABEL':label,'TRIPDOCKET_RUNNER_ARCH':architecture}
                    with self.subTest(label=label,architecture=architecture,machine=machine),self.assertRaises(RuntimeError):
                        hosted.job_context(crossed,PROFILE,machine)

    def test_explicit_workflow_attempt_metadata_is_positive_and_canonical(self):
        for attempt in ('1', '2', '17'):
            with self.subTest(attempt=attempt):
                env={**self.env(),'GITHUB_RUN_ATTEMPT':attempt}
                self.assertEqual(hosted.job_context(env,PROFILE,'x86_64')['GITHUB_RUN_ATTEMPT'],attempt)
        for attempt in (None, '', '0', '-1', '+2', '02', '2.0', '2 ', ' 2', '2\n', '٢', 2):
            with self.subTest(attempt=attempt),self.assertRaises(RuntimeError):
                hosted.job_context({**self.env(),'GITHUB_RUN_ATTEMPT':attempt},PROFILE,'x86_64')
        env=self.env();del env['GITHUB_RUN_ATTEMPT']
        with self.assertRaises(RuntimeError):hosted.job_context(env,PROFILE,'x86_64')

    def test_explicit_attempts_keep_distinct_owned_identity_and_receipts(self):
        workspace=self.root/'repo';workspace.mkdir()
        runners=[];original=[]
        for run,attempt in [('123','1'),('123','2'),('124','2')]:
            env={**self.env(),'GITHUB_RUN_ID':run,'GITHUB_RUN_ATTEMPT':attempt}
            job=hosted.job_context(env,PROFILE,'x86_64')
            out=hosted.attempt_output(workspace,job)
            selected=hosted.select_execution_profile(PROFILE,job,'x86_64')
            r=hosted.HostedRecovery(Ops(),out,copy.deepcopy(PROFILE),job,self.event(),workspace,0,
                                    execution_profile=selected)
            receipt=(out/'receipt.json').read_bytes()
            self.assertEqual(json.loads(receipt)['job']['GITHUB_RUN_ID'],run)
            self.assertEqual(json.loads(receipt)['job']['GITHUB_RUN_ATTEMPT'],attempt)
            with self.assertRaisesRegex(RuntimeError,'never reused'):
                hosted.attempt_output(workspace,job)
            with self.assertRaises(FileExistsError):
                hosted.HostedRecovery(Ops(),out,copy.deepcopy(PROFILE),job,self.event(),workspace,0,
                                      execution_profile=selected)
            runners.append(r);original.append(receipt)
        self.assertEqual(len({r.out for r in runners}),3)
        self.assertEqual(len({r.folder_name for r in runners}),3)
        for r,receipt in zip(runners,original):
            self.assertEqual((r.out/'receipt.json').read_bytes(),receipt)
            self.assertEqual(r.ops.processes,[])

    def test_attempt_output_rejects_dangling_evidence_and_symlink_parent(self):
        workspace=self.root/'repo';workspace.mkdir();job=hosted.job_context(self.env(),PROFILE,'x86_64')
        out=hosted.attempt_output(workspace,job)
        out.symlink_to(self.root/'missing')
        with self.assertRaisesRegex(RuntimeError,'never reused'):hosted.attempt_output(workspace,job)
        out.unlink();out.parent.rmdir()
        target=self.root/'other';target.mkdir();(workspace/'build').symlink_to(target,target_is_directory=True)
        with self.assertRaises(RuntimeError):hosted.attempt_output(workspace,job)
        self.assertEqual(list(target.iterdir()),[])

    def test_ci_artifacts_bind_run_attempt_without_broadening_recovery_uploads(self):
        workflow=(HERE.parent/'.github/workflows/ci.yml').read_text()
        names=[line.strip() for line in workflow.splitlines() if 'name: TripDocket-' in line]
        self.assertEqual(len(names),9)
        self.assertEqual(len(set(names)),8)
        self.assertEqual({name.split('${{')[0].strip() for name in names},
                         {'name: TripDocket-tests-core-purchase-', 'name: TripDocket-tests-ui-guidance-',
                          'name: TripDocket-simulator-', 'name: TripDocket-privacy-ipad-',
                          'name: TripDocket-recovery-', 'name: TripDocket-qualification-toolchain-',
                          'name: TripDocket-files-picker-failure-core-purchase-',
                          'name: TripDocket-files-picker-failure-ui-guidance-'})
        self.assertTrue(all('${{ github.sha }}-${{ github.run_id }}-${{ github.run_attempt }}' in name for name in names))
        prefix='build/RecoveryHosted-${{ github.run_id }}-${{ github.run_attempt }}/'
        paths=[line.strip() for line in workflow.splitlines() if line.strip().startswith('build/RecoveryHosted')]
        self.assertTrue(all(path.startswith(prefix) for path in paths))
        self.assertEqual({path[len(prefix):] for path in paths},
                         {'*.json','PhaseLogs/','Capability/','*.xcresult/','BeforeReset/','AfterRestore/','*-attachments/','attempt1-failed/'})
        self.assertNotIn('/*.log',workflow)

    def test_recovery_workflow_bounds_hosted_profile_and_evidence(self):
        workflow=(HERE.parent/'.github/workflows/ci.yml').read_text()
        recovery=workflow.split('  recovery:\n',1)[1].split('\n  gate:\n',1)[0]
        environment=recovery.split('    env:\n',1)[1].split('    steps:\n',1)[0]
        self.assertEqual(environment.splitlines(),[
            '      TRIPDOCKET_RUNNER_LABEL: macos-15-intel',
            '      DEVELOPER_DIR: /Applications/Xcode_26.2.app/Contents/Developer'])
        self.assertIn('    runs-on: macos-15-intel\n    timeout-minutes: 240\n',recovery)
        checkout=recovery.split('    steps:\n',1)[1].split('      - name:',1)[0]
        self.assertIn('        timeout-minutes: 2\n',checkout)
        generator=recovery.split('      - name: Generate the pinned Xcode project\n',1)[1].split('      - name:',1)[0]
        self.assertIn('        timeout-minutes: 3\n',generator)
        self.assertIn('install-xcodegen.py',generator)
        self.assertIn("generate --spec project.yml\n",generator)
        regressions=recovery.split('      - name: Hosted adapter regression checks\n',1)[1].split('      - name:',1)[0]
        self.assertIn('        timeout-minutes: 15\n',regressions)
        attempt=recovery.split('      - name: One bounded recovery attempt\n',1)[1].split('      - name:',1)[0]
        self.assertIn('        timeout-minutes: 210\n',attempt)
        self.assertIn('python3 -B scripts/recovery_hosted.py --run --profile hosted-intel-v1',attempt)
        self.assertIn('attempt1-failed',attempt)
        self.assertIn('if [ "$status" -eq 1 ]; then',attempt)
        self.assertIn('if [ -d "$first" ]; then\n              mv "$first" "$failed"\n            fi',attempt)
        self.assertEqual(attempt.count('python3 -B scripts/recovery_hosted.py --run --profile hosted-intel-v1'),2)
        evidence=recovery.split('      - name: Recovery evidence\n',1)[1]
        self.assertIn('        if: always()\n        timeout-minutes: 5\n',evidence)
        step_minutes=[int(re.search(r'timeout-minutes: (\d+)',step).group(1))
                      for step in (checkout,generator,regressions,attempt,evidence)]
        job_minutes=int(re.search(r'^    timeout-minutes: (\d+)$',recovery,re.M).group(1))
        self.assertEqual(step_minutes,[2,3,15,210,5])
        self.assertEqual(sum(step_minutes)+5,job_minutes)
        self.assertEqual(PROFILE['total_seconds'],6000)
        self.assertEqual(step_minutes[3]*60-PROFILE['total_seconds'],6600)

    def test_main_cohorts_partition_test_targets_without_changing_local_default_or_case_limits(self):
        driver=(HERE/'test-simulator.sh').read_text()
        plan=json.loads((HERE.parent/'Tripfolio.xctestplan').read_text())
        targets={row['target']['name'] for row in plan['testTargets']}
        self.assertEqual(targets,{'TripfolioTests','TripfolioUITests'})
        arrays=[shlex.split(body) for body in re.findall(r'TEST_ARGUMENTS=\(([^)]*)\)',driver)]
        self.assertEqual(arrays,[['test'],
            ['test','-only-testing:TripfolioTests','-only-testing:TripfolioUITests/PurchaseUITests',
             '-skip-testing:TripfolioUITests/PurchaseUITests/testCancellingSystemPurchaseSheetKeepsFreeAccess',
             '-only-testing:TripfolioUITests/TripfolioUITests'],
            ['test','-only-testing:TripfolioUITests/PurchaseUITests/testCancellingSystemPurchaseSheetKeepsFreeAccess'],
            ['test','-only-testing:TripfolioUITests','-skip-testing:TripfolioUITests/PurchaseUITests',
             '-skip-testing:TripfolioUITests/TripfolioUITests']])
        # Evaluate the actual fixed selectors on current classes and future
        # classes: no cohort can silently drop newly added test methods, and the
        # native sheet case runs in one cohort only.
        cases={target+'/FutureTests/testFuture' for target in targets}
        cases.update('TripfolioUITests/'+name+'/testExample' for name in
                     ['PurchaseUITests','TripfolioUITests','AccessibilityUITests',
                      'BatchImportUITests','LocalizationUITests','PrivacySupportUITests',
                      'PrivacyTransitionUITests'])
        cases.add('TripfolioUITests/PurchaseUITests/testCancellingSystemPurchaseSheetKeepsFreeAccess')
        def selected(argv,case):
            included=[arg.split(':',1)[1] for arg in argv if arg.startswith('-only-testing:')]
            excluded=[arg.split(':',1)[1] for arg in argv if arg.startswith('-skip-testing:')]
            matches=lambda prefix:case==prefix or case.startswith(prefix+'/')
            return any(map(matches,included)) and not any(map(matches,excluded))
        cohorts=[{case for case in cases if selected(argv,case)} for argv in arrays[1:]]
        self.assertFalse(cohorts[0]&cohorts[1]);self.assertFalse(cohorts[0]&cohorts[2])
        self.assertFalse(cohorts[1]&cohorts[2]);self.assertEqual(cohorts[0]|cohorts[1]|cohorts[2],cases)
        self.assertEqual(cohorts[1],
                         {'TripfolioUITests/PurchaseUITests/testCancellingSystemPurchaseSheetKeepsFreeAccess'})
        parser=driver.split('xcodegen generate',1)[0]
        self.assertIn('if [[ $# -ne 0 ]]; then',parser)
        self.assertIn('if [[ $# -ne 2 || "$1" != "--cohort" ]]; then',parser)
        self.assertIn('echo "Unknown test cohort: $2" >&2\n      exit 2',parser)
        self.assertIn('"${2:-}" != "ui-guidance"',parser)
        self.assertEqual(re.findall(r'^    ([a-z-]+)\)$',parser,re.MULTILINE),
                         ['core-purchase','native-sheet','ui-guidance'])
        self.assertIn('CODE_SIGNING_ALLOWED=NO "${TEST_ARGUMENTS[@]}"',driver)
        for bound in ['-parallel-testing-enabled NO','-maximum-concurrent-test-simulator-destinations 1',
                      '-default-test-execution-time-allowance "$DEFAULT_TEST_SECONDS" -maximum-test-execution-time-allowance "$MAXIMUM_TEST_SECONDS"']:
            self.assertIn(bound,driver)
        workflow=(HERE.parent/'.github/workflows/ci.yml').read_text()
        self.assertEqual(workflow.count('bash scripts/verify.sh'),1)
        self.assertEqual(workflow.count('bash scripts/package-ci-preview.sh'),1)
        gate=workflow.split('  gate:\n',1)[1]
        self.assertIn('needs: [scope, validate, ui_guidance, privacy_ipad, recovery]',gate)
        for variable,job in [('CORE_PURCHASE_RESULT','validate'),('UI_GUIDANCE_RESULT','ui_guidance'),
                             ('IPAD_RESULT','privacy_ipad'),('RECOVERY_RESULT','recovery')]:
            self.assertIn(variable+': ${{ needs.'+job+'.result }}',gate)
            self.assertIn('test "$'+variable+'" = success',gate)

    def test_settings_counts_bind_real_model_to_localized_visible_and_accessible_value(self):
        source=(HERE.parent/'App/Views.swift').read_text()
        for key,label,member in [('trips','Trips','trips'),('people','People','travelers'),('documents','Documents','documents')]:
            localization='documents.title' if key=='documents' else 'nav.'+key
            binding=f'libraryCount(L10n.ui("{localization}", defaultValue: "{label}"), count: model.library.{member}.count, identifier: "settings.count.{key}")'
            self.assertEqual(source.count(binding),1)
            self.assertEqual(source.count(f'"settings.count.{key}"'),1)
        helper=source.split('private func libraryCount(',1)[1].split('\n    }',1)[0]
        for contract in ['count.formatted(.number.locale(L10n.formattingLocale()))','LabeledContent(label, value: value)',
                         '.accessibilityElement(children: .ignore)','.accessibilityLabel(Text(verbatim: label))',
                         '.accessibilityValue(Text(verbatim: value))','.accessibilityIdentifier(identifier)']:
            self.assertIn(contract,helper)

    def test_recovery_counts_require_unique_reachable_row_exact_label_and_value(self):
        source=(HERE.parent/'UITests/BatchImportUITests.swift').read_text()
        helper=source.split('private func recoveryCounts(',1)[1].split('private func localStoreSession()',1)[0]
        for key,label,count in [('trips','Trips','trips'),('people','People','people'),('documents','Documents','documents')]:
            self.assertIn(f'("settings.count.{key}", "{label}", {count})',helper)
        self.assertIn('app.descendants(matching: .any).matching(identifier: identifier)',helper)
        self.assertIn('try await reveal(row, app: app, navigation: "Settings")',helper)
        self.assertIn('self.recoveryCountMatches(rows, row: row, identifier: identifier, label: label, count: count)',helper)
        predicate=source.split('private func recoveryCountMatches(',1)[1].split('private func wait(',1)[0]
        self.assertIn('guard rows.count == 1, row.isHittable, let snapshot = try? row.snapshot()',predicate)
        self.assertIn('snapshot.identifier == identifier && snapshot.label == label',predicate)
        self.assertIn('(snapshot.value as? String) == String(count)',predicate)
        self.assertNotIn('||',helper+predicate);self.assertNotIn('row.staticTexts',helper+predicate)
        for expected in ['recoveryCounts(trips: 1, people: 1, documents: 1, app: app)',
                         'recoveryCounts(trips: 1, people: 2, documents: 1, app: app)',
                         'recoveryCounts(trips: 0, people: 0, documents: 0, app: app)']:
            self.assertIn(expected,source)

    def runtime(self,version='18.5'):
        return {'version':version,'identifier':'com.apple.CoreSimulator.SimRuntime.iOS-'+version.replace('.','-'),
                'isAvailable':True,'supportedArchitectures':['arm64','x86_64'],
                'supportedDeviceTypes':[{'identifier':PROFILE['device_type']}]}

    def test_runtime_matches_complete_sdk_version_not_latest(self):
        selected=self.runtime();newer=self.runtime('26.0.1')
        self.assertEqual(hosted.select_runtime('18.5',{'runtimes':[newer,selected]},PROFILE),selected)
        with self.assertRaises(RuntimeError):hosted.select_runtime('26.0',{'runtimes':[newer]},PROFILE)

    def test_runtime_unknown_ambiguous_or_incompatible_fails(self):
        row=self.runtime()
        variants=[[],[row,row],[{**row,'isAvailable':False}],[{**row,'supportedArchitectures':['arm64']}],
                  [{**row,'supportedArchitectures':'arm64'}],[{**row,'supportedDeviceTypes':[]}],
                  [{**row,'supportedDeviceTypes':row['supportedDeviceTypes']*2}]]
        for values in variants:
            with self.subTest(values=values),self.assertRaises(RuntimeError):hosted.select_runtime('18.5',{'runtimes':values},PROFILE)

    def test_toolchain_paths_cannot_mix_xcodes_or_escape_applications(self):
        dev=Path('/Applications/Xcode_16.4.app/Contents/Developer')
        hosted.toolchain_paths(dev,dev/'Platforms/iPhoneSimulator.platform/Developer/SDKs/iPhoneSimulator18.5.sdk')
        for bad in [Path('/tmp/Xcode.app/Contents/Developer'),Path('/Applications/Developer'),Path('/Applications/Xcode/Contents/Developer')]:
            with self.assertRaises(RuntimeError):hosted.toolchain_paths(bad)
        with self.assertRaises(RuntimeError):hosted.toolchain_paths(dev,Path('/Applications/Other.app/Contents/Developer/SDKs/iPhone.sdk'))

    def commit(self,parents=(),signed=False):
        raw='tree '+SHA+'\n'+''.join('parent '+p+'\n' for p in parents)+'author Test <test@example.invalid> 0 +0000\ncommitter Test <test@example.invalid> 0 +0000\n'
        if signed:raw+='gpgsig -----BEGIN PGP SIGNATURE-----\n synthetic\n -----END PGP SIGNATURE-----\n'
        raw+='\nsynthetic source object\n'
        data=raw.encode();oid=hashlib.sha1(b'commit '+str(len(data)).encode()+b'\0'+data).hexdigest()
        return raw,oid

    def test_raw_commit_object_binds_tree_parents_and_signature_scope(self):
        raw,oid=self.commit([BASE,HEAD],True);result=hosted.parse_commit(raw,oid)
        self.assertEqual(result['parents'],[BASE,HEAD]);self.assertEqual(result['tree'],SHA)
        self.assertTrue(result['signature_present']);self.assertFalse(result['signature_cryptographically_verified_here'])
        with self.assertRaises(RuntimeError):hosted.parse_commit(raw+'changed',oid)

    def event(self,head=HEAD,base=BASE):
        return {'repository':{'full_name':PROFILE['repository']},'number':1,
                'pull_request':{'head':{'sha':head,'repo':{'full_name':PROFILE['repository']}},'base':{'sha':base}}}

    def test_pr_merge_is_distinct_from_signed_head_and_requires_exact_parents(self):
        job=self.env();commit={'commit':SHA,'parents':[BASE,HEAD],'tree':'d'*40}
        result=hosted.source_event(job,self.event(),commit)
        self.assertEqual(result['pr_head'],HEAD);self.assertEqual(result['checkout']['commit'],SHA)
        for changed in [{**commit,'commit':HEAD},{**commit,'parents':[HEAD,BASE]},{**commit,'parents':[BASE]}]:
            with self.assertRaises(RuntimeError):hosted.source_event(job,self.event(),changed)
        event=self.event();event['pull_request']['head']['repo']['full_name']='fork/repo'
        with self.assertRaises(RuntimeError):hosted.source_event(job,event,commit)

    def test_push_and_merge_group_bind_their_actual_checkout(self):
        job=self.env();commit={'commit':SHA,'parents':[BASE],'tree':'d'*40}
        event={'repository':{'full_name':PROFILE['repository']},'after':SHA}
        hosted.source_event({**job,'GITHUB_EVENT_NAME':'push','GITHUB_REF':'refs/heads/main'},event,commit)
        with self.assertRaises(RuntimeError):hosted.source_event({**job,'GITHUB_EVENT_NAME':'push'},event,commit)
        event['merge_group']={'head_sha':SHA,'base_sha':BASE}
        result=hosted.source_event({**job,'GITHUB_EVENT_NAME':'merge_group'},event,commit)
        self.assertEqual(result['merge_group_base'],BASE)
        schedule={'repository':{'full_name':PROFILE['repository']}}
        result=hosted.source_event({**job,'GITHUB_EVENT_NAME':'schedule','GITHUB_REF':'refs/heads/main'},schedule,commit)
        self.assertEqual(result['kind'],'schedule')
        with self.assertRaises(RuntimeError):hosted.source_event({**job,'GITHUB_EVENT_NAME':'schedule'},schedule,commit)

    def test_git_tree_rejects_links_submodules_duplicate_and_unsafe_names(self):
        entry='100644 blob '+SHA+'\tApp/a.swift\0'
        self.assertEqual(hosted.parse_tree(entry)['App/a.swift']['oid'],SHA)
        variants=[entry+entry,entry[:-1],entry.replace('100644','120000'),entry.replace('blob','commit'),
                  entry.replace('App/a.swift','../escape'),entry.replace('App/a.swift','/escape'),
                  entry.replace('App/a.swift','build/owned'),entry.replace('App/a.swift','App//a.swift')]
        for raw in variants:
            with self.subTest(raw=raw),self.assertRaises((RuntimeError,ValueError)):hosted.parse_tree(raw)

    def runner(self,ops=None,*,execution_profile='default',label=''):
        suffix='-'+label if label else ''
        workspace=self.root/('repo'+suffix);workspace.mkdir();out=self.root/('out'+suffix)
        ops=ops or Ops();ops.env={};ops.cwd=workspace
        selected=hosted.core.execution_profile(execution_profile)
        profile=copy.deepcopy(ARM_PROFILE if execution_profile == 'hosted-arm-v1' else PROFILE)
        profile.update(execution_profile=selected['name'],total_seconds=selected['total_seconds'],
                       cleanup_seconds=selected['cleanup_seconds'])
        if execution_profile == 'default':
            # Legacy injected-boundary tests exercise hosted methods with the
            # portable budget. This fixture is not a production admission path.
            r=hosted.HostedRecovery.__new__(hosted.HostedRecovery)
            r.profile,r.job,r.event,r.workspace=profile,self.env(),self.event(),workspace
            hosted.core.Recovery.__init__(r,ops,out,
                {'runtime':'UNSELECTED','device_type':profile['device_type']},
                {'machine':profile['machine'],'python':str(Path(sys.executable).resolve())},
                str(uuid.uuid5(uuid.NAMESPACE_URL,r.job['GITHUB_REPOSITORY']+'/'+r.job['GITHUB_RUN_ID']+'/recovery/'+r.job['GITHUB_RUN_ATTEMPT'])),
                0,candidate=out/'Source',source_manifest={},execution_profile=selected)
            r.report['job']=r.job;r.save()
        else:
            r=hosted.HostedRecovery(ops,out,profile,self.env(profile),self.event(),workspace,0,
                                    execution_profile=selected)
        r.report['source_manifest']={'path':'synthetic-only','sha256':'0'*64}
        return r

    def test_execution_profile_is_known_immutable_and_selected_before_output(self):
        r=self.runner(execution_profile='hosted-intel-v1')
        self.assertEqual((r.t0,r.limit,r.final),(0,5640,6000))
        self.assertEqual(r.execution_profile['boot_scan_seconds'],300)
        self.assertEqual(hosted.core.execution_profile()['boot_scan_seconds'],15)
        self.assertEqual((r.execution_profile['cleanup_seconds'],r.execution_profile['cleanup_action_seconds'],
                          r.execution_profile['cleanup_inventory_seconds']),(360,90,60))
        default=hosted.core.execution_profile()
        self.assertEqual((default['cleanup_seconds'],default['cleanup_action_seconds'],
                          default['cleanup_inventory_seconds']),(120,30,20))
        self.assertEqual(r.report['execution_profile'],dict(r.execution_profile))
        with self.assertRaises(TypeError):r.execution_profile['total_seconds']=9999
        with self.assertRaises(TypeError):r.execution_profile['boot_scan_seconds']=9999
        with self.assertRaises(TypeError):r.execution_profile['cleanup_action_seconds']=9999
        with self.assertRaises(TypeError):r.execution_profile['cleanup_inventory_seconds']=9999
        with self.assertRaises(AttributeError):r.execution_profile=hosted.core.execution_profile()
        selected=r.execution_profile;deadlines=(r.t0,r.limit,r.final)
        with self.assertRaisesRegex(AttributeError,'reselected'):r._execution_profile=hosted.core.execution_profile()
        self.assertIs(r.execution_profile,selected)
        self.assertEqual((r.t0,r.limit,r.final),deadlines)
        with self.assertRaisesRegex(AttributeError,'removed'):del r._execution_profile
        self.assertIs(r.execution_profile,selected)
        self.assertEqual((r.t0,r.limit,r.final),deadlines)
        r.ordinary_attribute='allowed'
        self.assertEqual(r.ordinary_attribute,'allowed')
        del r.ordinary_attribute
        self.assertFalse(hasattr(r,'ordinary_attribute'))
        for name in ('unknown','',None,True):
            with self.subTest(name=name),self.assertRaises(RuntimeError):hosted.core.execution_profile(name)
        out=self.root/'unadmitted'
        with self.assertRaisesRegex(RuntimeError,'immutable known policy'):
            hosted.core.Recovery(Ops(),out,{}, {},'test',0,candidate=self.root/'source',source_manifest={},
                                 execution_profile=dict(r.execution_profile))
        self.assertFalse(out.exists())
        for machine in ('arm64', '', None):
            with self.subTest(machine=machine),self.assertRaisesRegex(RuntimeError,'requires an Intel host'):
                hosted.core.Recovery(Ops(),out,{}, {'machine':machine},'test',0,
                    candidate=self.root/'source',source_manifest={},execution_profile=r.execution_profile)
            self.assertFalse(out.exists())
        self.assertEqual((hosted.core.CAPS['total_seconds'],hosted.core.CAPS['cleanup_seconds'],
                          hosted.core.PREPARE_PHASE_SECONDS,hosted.core.PREPARE_CASE_SECONDS),
                         (1500,120,780,180))

    def test_hosted_profile_rejects_crossed_host_or_policy_before_constructor_effects(self):
        job=hosted.job_context(self.env(),PROFILE,'x86_64')
        selected=hosted.select_execution_profile(PROFILE,job,'x86_64')
        self.assertIs(selected,hosted.core.execution_profile('hosted-intel-v1'))
        invalid=[(dict(PROFILE),dict(job),'arm64')]
        for field,value in [('runner_label','macos-15'),('runner_arch','ARM64'),('machine','arm64'),
                            ('runner_environment','self-hosted'),
                            ('total_seconds',5341),('total_seconds',True),('cleanup_seconds',361),
                            ('execution_profile','default'),('unexpected',1)]:
            invalid.append(({**PROFILE,field:value},dict(job),'x86_64'))
        for field,value in [('TRIPDOCKET_RUNNER_LABEL','macos-15'),('TRIPDOCKET_RUNNER_ARCH','ARM64'),
                            ('TRIPDOCKET_RUNNER_ENVIRONMENT','self-hosted')]:
            invalid.append((dict(PROFILE),{**job,field:value},'x86_64'))
        for policy,context,machine in invalid:
            with self.subTest(policy=policy,context=context,machine=machine),self.assertRaises(RuntimeError):
                hosted.select_execution_profile(policy,context,machine)
        out=self.root/'wrong-host'
        with self.assertRaises(RuntimeError):
            hosted.HostedRecovery(Ops(),out,PROFILE,{**job,'TRIPDOCKET_RUNNER_ARCH':'ARM64'},
                                  self.event(),self.root,0,execution_profile=selected)
        self.assertFalse(out.exists())
        default_profile={**PROFILE,'execution_profile':'default','total_seconds':1500,'cleanup_seconds':120}
        with self.assertRaisesRegex(RuntimeError,'Unexpected hosted execution profile'):
            hosted.HostedRecovery(Ops(),out,default_profile,job,self.event(),self.root,0,
                                  execution_profile=hosted.core.execution_profile())
        self.assertFalse(out.exists())

    def test_profiles_keep_independent_original_deadlines(self):
        default=self.runner(label='default')
        intel=self.runner(execution_profile='hosted-intel-v1',label='intel')
        self.assertEqual((default.limit,default.final),(1380,1500))
        self.assertEqual((intel.limit,intel.final),(5640,6000))
        default.ops.t=intel.ops.t=400
        self.assertEqual((default.limit,default.final,intel.limit,intel.final),(1380,1500,5640,6000))
        self.assertEqual(default.execution_profile['ui_profile'],None)

    def test_hosted_phases_use_one_profile_for_native_command_receipt_and_environment(self):
        r=self.runner(execution_profile='hosted-intel-v1');r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer';r.owned='10000000-0000-4000-8000-000000000001'
        r.report['files_ui_baseline']={'absent':True};r.report['files_folder']={'fixture_verified':True}
        r.ops.plans=[{'delay':.1} for _ in range(3)];observed=[]
        r.ops.on_spawn=lambda argv:observed.append((list(argv),dict(r.ops.env)))
        old_env=r.ops.env
        def read(phase,path):r.report.setdefault('phase_passed',{})[phase]=True
        with patch.object(r,'preserve_result',return_value=r.out/'copy.xcresult'), \
             patch.object(r,'read_result',side_effect=read),patch.object(r,'app_state'), \
             patch.object(r,'verify_folder'),patch.object(r,'authorize_restore'):
            for phase,command_seconds,native_seconds in [('prepare',1500,900),('export',1500,900),('restore',1500,900)]:
                hosted.core.Recovery.run_phase(r,phase)
                row=r.report['commands'][-1];budget=r.report['phase_budget'][phase]
                self.assertEqual(row['requested_cap_seconds'],command_seconds)
                self.assertEqual(budget['selected_case_max_seconds'],native_seconds)
                self.assertEqual(budget['original_work_deadline_elapsed'],5640)
                self.assertEqual(row['stop_reserve_seconds'],8)
                argv,env=observed[-1]
                for flag in ['-default-test-execution-time-allowance','-maximum-test-execution-time-allowance']:
                    self.assertEqual(argv[argv.index(flag)+1],str(native_seconds))
                self.assertEqual(env['TEST_RUNNER_TRIPDOCKET_RECOVERY_EXECUTION_PROFILE'],'hosted-intel-v1')
                self.assertIs(r.ops.env,old_env)
                self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
        self.assertEqual(len(observed),3)
        self.assertEqual((r.limit,r.final),(5640,6000))

    def test_hosted_arm_phases_use_one_profile_for_native_command_receipt_and_environment(self):
        r=self.runner(execution_profile='hosted-arm-v1');r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer';r.owned='10000000-0000-4000-8000-000000000001'
        r.report['files_ui_baseline']={'absent':True};r.report['files_folder']={'fixture_verified':True}
        r.ops.plans=[{'delay':.1} for _ in range(3)];observed=[]
        r.ops.on_spawn=lambda argv:observed.append((list(argv),dict(r.ops.env)))
        old_env=r.ops.env
        def read(phase,path):r.report.setdefault('phase_passed',{})[phase]=True
        with patch.object(r,'preserve_result',return_value=r.out/'copy.xcresult'), \
             patch.object(r,'read_result',side_effect=read),patch.object(r,'app_state'), \
             patch.object(r,'verify_folder'),patch.object(r,'authorize_restore'):
            for phase,command_seconds,native_seconds in [('prepare',1200,300),('export',900,600),('restore',900,600)]:
                hosted.core.Recovery.run_phase(r,phase)
                row=r.report['commands'][-1];budget=r.report['phase_budget'][phase]
                self.assertEqual(row['requested_cap_seconds'],command_seconds)
                self.assertEqual(budget['selected_case_max_seconds'],native_seconds)
                self.assertEqual(budget['original_work_deadline_elapsed'],4980)
                self.assertEqual(row['stop_reserve_seconds'],8)
                argv,env=observed[-1]
                for flag in ['-default-test-execution-time-allowance','-maximum-test-execution-time-allowance']:
                    self.assertEqual(argv[argv.index(flag)+1],str(native_seconds))
                self.assertEqual(env['TEST_RUNNER_TRIPDOCKET_RECOVERY_EXECUTION_PROFILE'],'hosted-arm-v1')
                self.assertIs(r.ops.env,old_env)
                self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
        self.assertEqual(len(observed),3)
        self.assertEqual((r.limit,r.final),(4980,5340))

    def test_hosted_prepare_budget_causally_accepts_startup_rejected_by_default(self):
        for name,passes in [('default',False),('hosted-intel-v1',True)]:
            with self.subTest(profile=name):
                r=self.runner(execution_profile=name,label=name);r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer';r.owned='10000000-0000-4000-8000-000000000001'
                r.report['files_ui_baseline']={'absent':True};r.ops.plans=[{'delay':1100}]
                with patch.object(r,'preserve_result',return_value=r.out/'copy.xcresult') as preserve, \
                     patch.object(r,'read_result'),patch.object(r,'failure_evidence'):
                    if passes:
                        hosted.core.Recovery.run_phase(r,'prepare');preserve.assert_called_once()
                    else:
                        with self.assertRaisesRegex(RuntimeError,'phase-prepare failed'):
                            hosted.core.Recovery.run_phase(r,'prepare')
                        preserve.assert_not_called()
                self.assertEqual(len(r.ops.processes),1)
                self.assertEqual(r.report['attempts']['phase-prepare'],1)
                self.assertTrue(r.report['commands'][0]['stop']['group_absent'])

    def test_hosted_prepare_still_clips_to_original_work_and_reserves_cleanup(self):
        r=self.runner(execution_profile='hosted-intel-v1');r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer';r.owned='10000000-0000-4000-8000-000000000001'
        r.report['files_ui_baseline']={'absent':True};r.ops.t=5600;r.ops.plans=[{'delay':35}]
        with patch.object(r,'failure_evidence'),patch.object(r,'preserve_result') as preserve:
            with self.assertRaisesRegex(RuntimeError,'phase-prepare failed'):
                hosted.core.Recovery.run_phase(r,'prepare')
        preserve.assert_not_called();row=r.report['commands'][0]
        self.assertEqual((row['requested_cap_seconds'],row['work_deadline'],row['command_deadline']),(1500,5632,5640))
        self.assertEqual((r.limit,r.final),(5640,6000));self.assertFalse(r.active)
        with self.assertRaisesRegex(RuntimeError,'One-shot action already attempted'):
            hosted.core.Recovery.run_phase(r,'prepare')
        self.assertEqual(len(r.ops.processes),1)

    def test_default_phase_strips_inherited_hosted_token(self):
        r=self.runner();r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer';r.owned='10000000-0000-4000-8000-000000000001'
        r.report['files_ui_baseline']={'absent':True}
        r.ops.env['TEST_RUNNER_TRIPDOCKET_RECOVERY_EXECUTION_PROFILE']='hosted-intel-v1'
        observed=[];r.ops.on_spawn=lambda argv:observed.append(dict(r.ops.env))
        with patch.object(r,'preserve_result',return_value=r.out/'copy.xcresult'),patch.object(r,'read_result'):
            hosted.core.Recovery.run_phase(r,'prepare')
        self.assertNotIn('TEST_RUNNER_TRIPDOCKET_RECOVERY_EXECUTION_PROFILE',observed[0])
        self.assertEqual(r.report['commands'][0]['requested_cap_seconds'],780)
        self.assertEqual(r.ops.env['TEST_RUNNER_TRIPDOCKET_RECOVERY_EXECUTION_PROFILE'],'hosted-intel-v1')

    def test_recovery_index_policy_preserves_exact_phase_selection(self):
        r=self.runner();r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer';r.owned='10000000-0000-0000-0000-000000000001'
        for phase,case in hosted.core.CASES.items():
            with self.subTest(phase=phase):
                argv=r.phase_argv(phase)
                self.assertEqual(argv.count('COMPILER_INDEX_STORE_ENABLE=NO'),1)
                self.assertEqual([arg for arg in argv if arg.startswith('-only-testing:')],
                                 ['-only-testing:TripfolioUITests/'+case.removesuffix('()')])
                self.assertEqual(argv[argv.index('-configuration')+1],'Debug')
                self.assertEqual(argv[argv.index('-derivedDataPath')+1],str(r.out/'DerivedData'))
                self.assertEqual(argv[argv.index('-resultBundlePath')+1],str(r.out/(phase+'.xcresult')))
                self.assertEqual(argv[argv.index('-parallel-testing-enabled')+1],'NO')
                self.assertEqual(argv[argv.index('-maximum-concurrent-test-simulator-destinations')+1],'1')
                self.assertEqual(argv[argv.index('-default-test-execution-time-allowance')+1],'180' if phase=='prepare' else '300')
                self.assertEqual(argv[argv.index('-maximum-test-execution-time-allowance')+1],'180' if phase=='prepare' else '300')
                self.assertEqual(argv[-2:],['CODE_SIGNING_ALLOWED=NO','test'])
        self.assertEqual((hosted.core.CAPS['scan_seconds'],hosted.core.CAPS['phase_seconds'],r.limit,r.final),(5,600,1380,1500))

    def test_recovery_index_policy_keeps_phase_gates_and_command_budget(self):
        r=self.runner();r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer';r.owned='10000000-0000-0000-0000-000000000001'
        original_env,original_cwd=r.ops.env,r.ops.cwd
        r.report['phase_passed']={'prepare':True}
        r.report['files_folder']={'fixture_verified':True}
        with patch.object(r,'verify_folder'),patch.object(r,'once') as once, \
             patch.object(r,'authorize_restore') as authorize,patch.object(r,'command') as command, \
             patch.object(r,'preserve_result',return_value=r.out/'copy.xcresult') as preserve, \
             patch.object(r,'read_result') as read,patch.object(r,'app_state',return_value='validated library'):
            for phase in ['export','restore']:
                def observed(label,argv,cap):
                    self.assertEqual(label,'phase-'+phase);self.assertEqual(cap,600)
                    self.assertIn('COMPILER_INDEX_STORE_ENABLE=NO',argv)
                    self.assertEqual(r.ops.env['TEST_RUNNER_TRIPDOCKET_RECOVERY_PHASE'],phase)
                    self.assertEqual(r.ops.cwd,r.candidate)
                command.side_effect=observed
                self.assertEqual(hosted.core.Recovery.run_phase(r,phase),'validated library')
                once.assert_called_with('phase-'+phase);preserve.assert_called_with(phase)
                read.assert_called_with(phase,r.out/'copy.xcresult')
                self.assertIs(r.ops.env,original_env);self.assertIs(r.ops.cwd,original_cwd)
            authorize.assert_called_once_with();self.assertEqual(command.call_count,2)
            with self.assertRaisesRegex(RuntimeError,'Unknown phase'):hosted.core.Recovery.run_phase(r,'other')
            self.assertEqual(command.call_count,2)

    def xcodegen(self):
        path = Path(self.root)/'tools'/'xcodegen'; path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text('#!/bin/sh\nexit 0\n'); path.chmod(0o755); return path

    def source_fixture(self,r):
        signed,head=self.commit(signed=True);merged,merge=self.commit([BASE,head])
        r.job['GITHUB_SHA']=merge;r.event=self.event(head)
        files={'project.yml':b'name: Tripfolio\n','scripts/example.py':b'print(1)\n'}
        tree=''
        for name,data in files.items():
            p=r.workspace/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data);p.chmod(0o644)
            oid=hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()
            tree+='100644 blob '+oid+'\t'+name+'\0'
        responses={'git-clean':'','git-head':merge+'\n','git-commit':merged,'git-pr-head':signed,'git-tree':tree,
                   'xcodegen-install':str(self.xcodegen()),'generate-project':''}
        r.command=lambda label,*args:responses[label]
        def generate(label,*args):
            if label=='generate-project':
                project=r.candidate/'Tripfolio.xcodeproj';project.mkdir(parents=True,exist_ok=True)
                (project/'project.pbxproj').write_bytes(b'project')
            return responses[label]
        r.command=generate
        return responses

    def test_source_snapshot_is_bound_to_actual_git_bytes_and_modes(self):
        r=self.runner();self.source_fixture(r);r.capture_source()
        self.assertEqual(len(r.source_manifest),2)
        identity=json.loads((r.out/'source-identity.json').read_text())
        self.assertNotEqual(identity['checkout']['commit'],identity['pr_head'])
        self.assertTrue(identity['pr_head_commit']['signature_present'])
        self.assertEqual((r.candidate/'scripts/example.py').read_bytes(),b'print(1)\n')
        (r.workspace/'scripts/example.py').write_bytes(b'changed')
        with self.assertRaises(RuntimeError):r.source()

    def test_source_capture_rejects_dirty_symlink_changed_blob_or_mode(self):
        for kind in ['dirty','symlink','blob','mode']:
            with self.subTest(kind=kind):
                case=self.root/kind;case.mkdir();old=self.root;self.root=case
                r=self.runner();responses=self.source_fixture(r)
                p=r.workspace/'scripts/example.py'
                if kind=='dirty':responses['git-clean']=' M App/file\n'
                if kind=='symlink':p.unlink();p.symlink_to(r.workspace/'project.yml')
                if kind=='blob':p.write_bytes(b'changed')
                if kind=='mode':p.chmod(0o755)
                with self.assertRaises(RuntimeError):r.capture_source()
                self.root=old

    def proof(self):
        stop={'group_absent':True,'leader_reaped':True}
        normal={'pgid':101,'returncode':0,'outcome':'completed','stop':copy.deepcopy(stop)}
        failed={'pgid':102,'error':"RuntimeError('Command timeout')",'outcome':'failed','start':1,'finish':20,
                'stop':{**stop,'signals':[int(signal.SIGTERM),int(signal.SIGKILL)]},
                'process_observations':{'stop.signal_'+str(int(sig)):
                    {'calls':1,'outcome':'returned','result':'syscall_returned'}
                    for sig in [signal.SIGTERM,signal.SIGKILL]}}
        observations=[[{'kind':'normal','pid':101,'pgid':101}],
                      [{'kind':'parent','pid':102,'pgid':102},{'kind':'descendant','pid':103,'ppid':102,'pgid':102}]]
        return normal,failed,observations

    def test_only_actual_complete_capability_can_be_approved(self):
        normal,failed,observations=self.proof()
        result=hosted.capability_result(normal,failed,observations,21,True)
        self.assertTrue(result['approved']);self.assertEqual(result['scope'],'owned subprocess boundary only')
        with self.assertRaises(RuntimeError):hosted.capability_result(normal,failed,observations,21,False)
        for kind in ['lineage','timeout','unreaped','signals','elapsed','missing_outcome','ESRCH','repeated_signal']:
            n,f,o=copy.deepcopy(self.proof());elapsed=21
            if kind=='lineage':o[1][1]['ppid']=999
            if kind=='timeout':f['error']='unrelated failure'
            if kind=='unreaped':f['stop']['leader_reaped']=False
            if kind=='signals':f['stop']['signals']=[int(signal.SIGTERM)]
            if kind=='elapsed':elapsed=61
            if kind=='missing_outcome':f.pop('process_observations')
            if kind=='ESRCH':f['process_observations']['stop.signal_15']['result']='already_absent_ESRCH'
            if kind=='repeated_signal':f['process_observations']['stop.signal_15']['calls']=2
            with self.subTest(kind=kind),self.assertRaises(RuntimeError):hosted.capability_result(n,f,o,elapsed,True)

    def test_failed_log_publication_cannot_expose_process_listing(self):
        r=self.runner();ps=r.out/'2-stdout.log';ps.write_text('private process listing')
        xcode=r.out/'1-stdout.log';xcode.write_text('xcode diagnostic')
        r.report['commands']=[{'id':'phase-export','logs':{'stdout':str(xcode)}},
                              {'id':'export-app-stopped','logs':{'stdout':str(ps)}}]
        primary=RuntimeError('app running')
        with patch.object(hosted.core.Recovery,'run_phase',side_effect=primary), \
             patch.object(Path,'rename',side_effect=OSError('failed move')):
            with self.assertRaises(RuntimeError) as failure:r.run_phase('export')
        self.assertIs(failure.exception,primary)
        self.assertIn('failed move',r.report['phase_log_publication_error'])
        self.assertEqual(list((r.out/'PhaseLogs').glob('*')),[])
        self.assertEqual(ps.read_text(),'private process listing')
        workflow=(HERE.parent/'.github/workflows/ci.yml').read_text()
        self.assertNotIn('/*.log',workflow)
        self.assertIn('build/RecoveryHosted-${{ github.run_id }}-${{ github.run_attempt }}/PhaseLogs/',workflow)

    def test_only_xcode_phase_logs_enter_public_directory(self):
        r=self.runner();ps=r.out/'2-stdout.log';ps.write_text('private process listing')
        xcode=r.out/'1-stdout.log';xcode.write_text('xcode diagnostic')
        r.report['commands']=[{'id':'phase-export','logs':{'stdout':str(xcode)}},
                              {'id':'export-app-stopped','logs':{'stdout':str(ps)}}]
        with patch.object(hosted.core.Recovery,'run_phase',return_value=Path('/synthetic')):
            r.run_phase('export')
        self.assertEqual((r.out/'PhaseLogs/export-stdout.log').read_text(),'xcode diagnostic')
        self.assertEqual(ps.read_text(),'private process listing')

    def attachment_argv(self,r,phase):
        return ['/usr/bin/xcrun','xcresulttool','export','attachments',
                '--path',str(r.out/(phase+'-inspection.xcresult')),
                '--output-path',str(r.out/(phase+'-attachments')),
                '--test-id',hosted.core.CASES[phase]]

    def test_phase_retains_closed_attachment_failure_logs(self):
        diagnostic=b'attachment export failed\n'
        for profile in ('hosted-intel-v1','hosted-arm-v1'):
            for phase in hosted.core.CASES:
                with self.subTest(profile=profile,phase=phase):
                    r=self.runner(Ops({'exit':1,'output':[('stderr',diagnostic)]}),
                                  execution_profile=profile,label=profile+'-'+phase)
                    def failed_export(actual_phase):
                        self.assertEqual(actual_phase,phase)
                        r.command(phase+'-attachments',self.attachment_argv(r,phase),60)
                    with patch.object(hosted.core.Recovery,'run_phase',side_effect=failed_export):
                        with self.assertRaisesRegex(RuntimeError,phase+'-attachments failed'):
                            r.run_phase(phase)
                    row=r.report['commands'][0]
                    self.assertEqual(row['returncode'],1)
                    self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
                    self.assertFalse(r.active);self.assertFalse(r.unknown_spawn)
                    for channel,expected in [('stderr',diagnostic),('stdout',b'')]:
                        public=r.out/'PhaseLogs'/(phase+'-attachments-'+channel+'.log')
                        self.assertTrue(public.is_file(),str(public))
                        self.assertEqual(public.read_bytes(),expected)
                        self.assertEqual(row['logs'][channel],str(public))
                        self.assertFalse((r.out/('1-'+channel+'.log')).exists())
                    saved=json.loads((r.out/'receipt.json').read_text())
                    self.assertEqual(saved['commands'][0]['logs'],row['logs'])
                    self.assertEqual(r.log_total,len(diagnostic))
                    self.assertEqual(len(r.ops.processes),1);self.assertEqual(r.ops.signals,[])

    def test_phase_attachment_allowlist_keeps_prior_other_phase_and_raw_logs_private(self):
        r=self.runner(Ops(*[{'output':[('stdout',b'private or selected output')]} for _ in range(4)]))
        r.command('prepare-attachments',self.attachment_argv(r,'prepare'),60)
        prior=dict(r.report['commands'][0]['logs'])
        result=Path('/synthetic')
        def phase_commands(_):
            r.command('prepare-app-stopped',['/bin/ps','-axww'],60)
            r.command('export-attachments',self.attachment_argv(r,'export'),60)
            r.command('prepare-attachments',self.attachment_argv(r,'prepare'),60)
            return result
        with patch.object(hosted.core.Recovery,'run_phase',side_effect=phase_commands):
            self.assertIs(r.run_phase('prepare'),result)
        self.assertEqual(r.report['commands'][0]['logs'],prior)
        for row in r.report['commands'][:3]:
            for path in row['logs'].values():
                self.assertEqual(Path(path).parent,r.out);self.assertTrue(Path(path).is_file())
        self.assertEqual({p.name for p in (r.out/'PhaseLogs').iterdir()},
                         {'prepare-attachments-stdout.log','prepare-attachments-stderr.log'})
        self.assertEqual(r.log_total,4*len(b'private or selected output'))
        self.assertEqual(len(r.ops.processes),4);self.assertEqual(r.ops.signals,[])

    def test_phase_attachment_logs_require_exact_closed_bounded_owned_streams(self):
        kinds=['argv','raw-path','symlink','unreaped','group-present','unclosed','unknown',
               'collision','size','limit','deadline']
        for kind in kinds:
            with self.subTest(kind=kind),contextlib.ExitStack() as patches:
                r=self.runner(Ops({'output':[('stdout',b'four')]}),label=kind)
                private=r.out/'private-ps.log';private.write_text('private process listing')
                def changed_export(_):
                    r.command('prepare-attachments',self.attachment_argv(r,'prepare'),60)
                    row=r.report['commands'][0]
                    if kind=='argv':row['argv']=['/bin/ps','-axww']
                    if kind=='raw-path':row['logs']['stdout']=str(private)
                    if kind=='symlink':
                        path=Path(row['logs']['stdout']);path.unlink();path.symlink_to(private)
                    if kind=='unreaped':row['stop']['leader_reaped']=False
                    if kind=='group-present':row['stop']['group_absent']=False
                    if kind=='unclosed':row['log_close_errors']={'stdout':'unknown'}
                    if kind=='unknown':r.unknown_spawn=True
                    if kind=='collision':
                        public=r.out/'PhaseLogs';public.mkdir()
                        (public/'prepare-attachments-stdout.log').write_text('prior evidence')
                    if kind=='size':row['bytes']['stdout']+=1
                    if kind=='limit':patches.enter_context(patch.object(hosted.core.base,'PER_LOG',3))
                    if kind=='deadline':r.ops.t=r.limit
                with patch.object(hosted.core.Recovery,'run_phase',side_effect=changed_export):
                    with self.assertRaises(RuntimeError):r.run_phase('prepare')
                self.assertEqual(private.read_text(),'private process listing')
                if (r.out/'PhaseLogs').exists():
                    self.assertTrue(all(p.read_text()=='prior evidence' for p in (r.out/'PhaseLogs').iterdir()))
                self.assertEqual(len(r.ops.processes),1);self.assertEqual(r.ops.signals,[])

    def test_phase_failure_identity_survives_attachment_log_publication_failure(self):
        r=self.runner(Ops({'output':[('stderr',b'closed export diagnostic')]}))
        primary=RuntimeError('original Recovery AX failure')
        publication=OSError('attachment log move failed')
        def failed_phase(_):
            r.command('prepare-attachments',self.attachment_argv(r,'prepare'),60)
            raise primary
        with patch.object(hosted.core.Recovery,'run_phase',side_effect=failed_phase), \
             patch.object(r,'retain_closed_logs',side_effect=publication):
            with self.assertRaises(RuntimeError) as failure:r.run_phase('prepare')
        self.assertIs(failure.exception,primary)
        self.assertEqual(r.report['phase_log_publication_error'],repr(publication))
        self.assertIn('Phase log publication: '+repr(publication),r.report['errors'])
        self.assertEqual((r.out/'1-stderr.log').read_bytes(),b'closed export diagnostic')
        self.assertFalse((r.out/'PhaseLogs').exists());self.assertFalse(r.active)
        self.assertEqual(len(r.ops.processes),1);self.assertEqual(r.ops.signals,[])

    def test_successful_phase_still_fails_when_attachment_logs_cannot_be_published(self):
        r=self.runner(Ops({'output':[('stderr',b'closed export diagnostic')]}))
        publication=OSError('attachment log move failed')
        def successful_phase(_):
            r.command('prepare-attachments',self.attachment_argv(r,'prepare'),60)
            return Path('/synthetic')
        with patch.object(hosted.core.Recovery,'run_phase',side_effect=successful_phase), \
             patch.object(r,'retain_closed_logs',side_effect=publication):
            with self.assertRaises(OSError) as failure:r.run_phase('prepare')
        self.assertIs(failure.exception,publication)
        self.assertEqual(r.report['phase_log_publication_error'],repr(publication))
        self.assertIn('Phase log publication: '+repr(publication),r.report['errors'])
        self.assertEqual((r.out/'1-stderr.log').read_bytes(),b'closed export diagnostic')
        self.assertFalse((r.out/'PhaseLogs').exists());self.assertFalse(r.active)
        self.assertEqual(len(r.ops.processes),1);self.assertEqual(r.ops.signals,[])

    def capability_ops(self):
        normal=(json.dumps({'kind':'normal','pid':101,'pgid':101})+'\n').encode()
        timed=('\n'.join(json.dumps(row) for row in [
            {'kind':'parent','pid':102,'pgid':102},
            {'kind':'descendant','pid':103,'ppid':102,'pgid':102}])+'\n').encode()
        return Ops({'output':[('stdout',normal)]},
                   {'output':[('stdout',timed)],'delay':float('inf'),'ignore_term':True})

    def test_actual_check_orchestration_rejects_fake_and_preserves_shared_log_count(self):
        r=self.runner(self.capability_ops());r.log_total=123
        with self.assertRaisesRegex(RuntimeError,'Injected boundary'):r.check_capability()
        saved=json.loads((r.out/'Capability/receipt.json').read_text())
        self.assertEqual(len(saved['commands']),2)
        count=sum(sum(x['bytes'].values()) for x in saved['commands'])
        self.assertEqual(r.log_total,123+count)
        self.assertFalse(r.active);self.assertFalse(r.unknown_spawn)
        self.assertNotIn('host_capability',r.report)
        self.assertEqual(r.limit,1380)

    def test_capability_wakeup_at_deadline_stops_before_next_output_scan(self):
        for overshoot in (0., .115):
            with self.subTest(overshoot=overshoot):
                original_root=self.root
                self.root=original_root/str(overshoot);self.root.mkdir()
                try:
                    r=self.runner(self.capability_ops())
                    original_sleep=r.ops.sleep;original_read=r.ops.read
                    woke_late=False;late_reads=[]
                    def sleep(amount):
                        nonlocal woke_late
                        before=r.ops.now();original_sleep(amount)
                        if not woke_late and before<12<=r.ops.now():
                            woke_late=True;r.ops.t=12+overshoot
                            # Reproduce a resource scan due at this wakeup.
                            r.next_scan=0.
                    def read(process):
                        if r.ops.now()>=12:late_reads.append(r.ops.now())
                        return original_read(process)
                    r.ops.sleep=sleep;r.ops.read=read
                    # Fake process evidence still cannot approve real capability.
                    with self.assertRaisesRegex(RuntimeError,'Injected boundary'):
                        r.check_capability()
                    rows=json.loads((r.out/'Capability/receipt.json').read_text())['commands']
                    self.assertTrue(woke_late);self.assertEqual(late_reads,[])
                    self.assertEqual(len(rows),2)
                    row=rows[1]
                    self.assertEqual(row['error'],"RuntimeError('Command timeout')")
                    self.assertEqual((row['work_deadline'],row['command_deadline']),(12.,20.))
                    self.assertEqual(row['stop']['signals'],[15,9])
                    self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
                    self.assertLess(row['finish'],20.)
                    self.assertNotIn('resource_scan_failure',r.report)
                    self.assertFalse(r.active);self.assertFalse(r.unknown_spawn)
                    self.assertNotIn('host_capability',r.report)
                    self.assertEqual((r.limit,r.final),(1380.,1500.))
                finally:self.root=original_root

    def test_capability_output_stall_stops_before_expired_resource_scan(self):
        for overshoot in (0., .115):
            with self.subTest(overshoot=overshoot):
                original_root=self.root
                self.root=original_root/str(overshoot);self.root.mkdir()
                try:
                    r=self.runner(self.capability_ops())
                    original_read=r.ops.read;original_monitor=r.monitor
                    stalled=False;scan_starts=[]
                    def read(process):
                        nonlocal stalled
                        result=original_read(process)
                        if process.pid==102 and not stalled:
                            stalled=True;r.ops.t=12+overshoot;r.next_scan=0.
                        return result
                    def monitor(**kwargs):
                        scan_starts.append(r.ops.now())
                        return original_monitor(**kwargs)
                    r.ops.read=read;r.monitor=monitor
                    with self.assertRaisesRegex(RuntimeError,'Injected boundary'):
                        r.check_capability()
                    rows=json.loads((r.out/'Capability/receipt.json').read_text())['commands']
                    self.assertTrue(stalled);self.assertTrue(scan_starts)
                    self.assertTrue(all(start<12 for start in scan_starts))
                    row=rows[1]
                    self.assertEqual(row['error'],"RuntimeError('Command timeout')")
                    self.assertEqual((row['work_deadline'],row['command_deadline']),(12.,20.))
                    self.assertEqual(row['stop']['signals'],[15,9])
                    self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
                    self.assertLess(row['finish'],20.)
                    self.assertNotIn('resource_scan_failure',r.report)
                    self.assertFalse(r.active);self.assertFalse(r.unknown_spawn)
                    self.assertNotIn('host_capability',r.report)
                    self.assertEqual((r.limit,r.final),(1380.,1500.))
                finally:self.root=original_root

    def delegated_capability_scan(self, stage):
        r=self.runner(self.capability_ops());r.ops.t=100.
        # The actual parent previously finished runtime discovery; only the
        # delegated probe has a pending normal command (work107, stop115).
        r.report['commands']=[{'id':'profile-runtimes','work_deadline':52.,'finish':80.}]
        original_save=hosted.core.Recovery.save;original_stop=hosted.core.Recovery.stop
        probe=None;fired=False;stopping=False;stop_intervals=[]
        def save(subject):
            nonlocal probe
            value=original_save(subject)
            if subject is not r and subject.out==r.out/'Capability':
                probe=subject
                if stage=='admission' and subject.report['commands']:
                    row=subject.report['commands'][-1]
                    if row['id']=='normal' and 'pgid' not in row and 'finish' not in row:
                        r.ops.t=106.
            return value
        def stop(subject,p,deadline,record):
            nonlocal stopping
            stopping=True;began=r.ops.t
            try:return original_stop(subject,p,deadline,record)
            finally:
                stop_intervals.append((began,r.ops.t,deadline));stopping=False
                if stage=='finalization':
                    r.ops.t=106.
                    r.report['commands'].append({'id':'selected-tests','work_deadline':107.})
        def usage(_):
            nonlocal fired
            self.assertFalse(stopping,'Resource sampling must not enter process-stop grace')
            if probe is not None and probe.report['commands'] and r.ops.t==106. and not fired:
                fired=True;r.ops.t=107.
            return SimpleNamespace(free=32*hosted.core.GIB)
        if stage=='active':
            r.ops.plans[0]['delay']=float('inf')
            r.ops.on_spawn=lambda argv:setattr(r.ops,'t',106.)
        with patch.object(hosted.core.Recovery,'save',save), \
             patch.object(hosted.core.Recovery,'stop',stop), \
             patch.object(hosted.core.shutil,'disk_usage',side_effect=usage):
            with self.assertRaisesRegex(RuntimeError,'normal failed'):r.check_capability()
        self.assertTrue(fired);self.assertIsNotNone(probe)
        row=probe.report['commands'][0];failed=r.report['resource_scan_failure']
        self.assertEqual((row['start'],row['work_deadline'],row['command_deadline']),(100.,107.,115.))
        self.assertEqual(row['error'],"RuntimeError('Output scan deadline exceeded')")
        self.assertEqual((failed['started_elapsed'],failed['deadline_elapsed'],failed['finished_elapsed']),(106.,107.,107.))
        self.assertEqual(failed['stage'],'free_space_before')
        self.assertEqual(len(probe.report['commands']),1)
        self.assertEqual(len(r.ops.processes),0 if stage=='admission' else 1)
        self.assertFalse(probe.active);self.assertFalse(r.active)
        self.assertNotIn('host_capability',r.report)
        self.assertEqual((r.limit,r.final),(1380.,1500.))
        self.assertEqual(probe.limit,160.)
        if stage=='admission':self.assertEqual(stop_intervals,[])
        else:
            self.assertEqual(len(stop_intervals),1)
            self.assertEqual(stop_intervals[0][2],115.)
            self.assertLessEqual(stop_intervals[0][1],115.)
        # No probe deadline remains installed on parent work after finally.
        if stage=='finalization':r.report['commands'][-1]['finish']=r.ops.t
        deadlines=[];original_scan=hosted.core.live_sizes
        def scan(*args,**kwargs):
            deadlines.append(args[3]);return original_scan(*args,**kwargs)
        with patch.object(hosted.core,'live_sizes',side_effect=scan):r.monitor()
        self.assertEqual(deadlines,[112.])
        self.assertEqual(r.report['resource_scan_failure'],failed)
        return row

    def test_delegated_capability_pending_admission_preserves_stop_reserve(self):
        row=self.delegated_capability_scan('admission')
        self.assertNotIn('pgid',row);self.assertNotIn('stop',row)

    def test_delegated_capability_active_scan_preserves_stop_and_cleanup(self):
        row=self.delegated_capability_scan('active')
        self.assertEqual(row['stop']['signals'],[15])
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertNotIn('stop_error',row)

    def test_delegated_capability_finalization_restores_parent_deadline(self):
        row=self.delegated_capability_scan('finalization')
        self.assertEqual(row['stop']['signals'],[])
        self.assertEqual(row['finalization_error'],"RuntimeError('Output scan deadline exceeded')")

    def test_prep_cannot_spend_a_second_global_log_allowance(self):
        r=self.runner(Ops({'output':[('stdout',b'abcdef')]}))
        r.log_total=64*hosted.core.MIB-3
        with self.assertRaises(RuntimeError):r.check_capability()
        self.assertEqual(r.log_total,64*hosted.core.MIB)
        self.assertEqual((r.out/'Capability/1-stdout.log').read_bytes(),b'abc')
        self.assertEqual(len(r.ops.processes),1)

    def test_unknown_capability_spawn_blocks_simulator_setup(self):
        r=self.runner(Ops({'spawn_error':True}))
        r.capture_source=lambda:None;r.discover_profile=lambda:None
        with patch.object(hosted.core.Recovery,'setup',side_effect=AssertionError('NO SIMULATOR')) as setup:
            with self.assertRaises(RuntimeError) as failure:r.setup()
            self.assertIsInstance(failure.exception.__cause__,OSError)
            setup.assert_not_called()
        self.assertTrue(r.unknown_spawn)
        with patch.object(r,'sim',side_effect=AssertionError('NO CLEANUP SPAWN')) as sim:
            r.cleanup();sim.assert_not_called()

    def test_unresolved_capability_group_propagates_to_cleanup(self):
        r=self.runner(Ops({'delay':float('inf'),'ignore_all':True}))
        with self.assertRaises(RuntimeError):r.check_capability()
        self.assertTrue(r.active)
        with patch.object(r,'sim',side_effect=AssertionError('NO CLEANUP SPAWN')) as sim:
            r.cleanup();sim.assert_not_called()
        self.assertFalse(r.report['cleanup_verified'])

    def test_signal_during_capability_spawn_is_reaped_and_not_accepted(self):
        r=self.runner(self.capability_ops());r.ops.on_spawn=lambda _:r.signal()
        with self.assertRaises(RuntimeError):r.check_capability()
        self.assertTrue(r.interrupted);self.assertFalse(r.active)
        self.assertNotIn('host_capability',r.report);self.assertEqual(r.limit,1380)

    def test_capability_keeps_original_global_start_and_cleanup_reserve(self):
        r=self.runner(self.capability_ops());r.ops.t=1373
        with self.assertRaises(RuntimeError):r.check_capability()
        self.assertEqual(r.t0,0);self.assertEqual(r.limit,1380);self.assertEqual(r.final,1500)
        self.assertFalse(r.ops.processes)

    def test_prep_receipt_hash_past_deadline_blocks_simulator_setup(self):
        r=self.runner(self.capability_ops());r.capture_source=lambda:None;r.discover_profile=lambda:None
        original=hosted.core.file_digest
        def slow_hash(path,checkpoint=lambda:None):
            if Path(path)==r.out/'Capability/receipt.json':r.ops.t=61
            return original(path,checkpoint)
        # The proof remains explicitly synthetic; this injection reaches the
        # post-proof hashing boundary without ever fabricating actual approval.
        with patch.object(hosted,'capability_result',return_value={'approved':False,'actual_execution':False}), \
             patch.object(hosted.core,'file_digest',side_effect=slow_hash), \
             patch.object(hosted.core.Recovery,'setup',side_effect=AssertionError('NO SIMULATOR')) as setup:
            with self.assertRaisesRegex(RuntimeError,'deadline'):r.setup()
            setup.assert_not_called()
        self.assertNotIn('host_capability',r.report)
        self.assertFalse((r.out/'host-capability.json').exists());self.assertEqual(r.limit,1380)

    def test_base_recovery_nonzero_exit_is_strict_and_reaps_owned_group(self):
        ops=Ops({'exit':65});ops.env={};ops.cwd=self.root
        r=hosted.core.Recovery(ops,self.root/'base-output',{'runtime':'synthetic','device_type':'synthetic'}, {},'strict-nonzero',0,
                              candidate=self.root,source_manifest={})
        with patch.object(ops,'close',wraps=ops.close) as close:
            with self.assertRaisesRegex(RuntimeError,'rejected failed') as caught:
                r.command('rejected',['synthetic-only'],38)
        self.assertIsInstance(caught.exception.__cause__,RuntimeError)
        self.assertEqual(str(caught.exception.__cause__),'Nonzero command exit: 65')
        row=r.report['commands'][0]
        self.assertEqual((row['returncode'],row['outcome']),(65,'failed'))
        self.assertEqual(row['error'],"RuntimeError('Nonzero command exit: 65')")
        self.assertTrue(row['stop']['group_absent']);self.assertTrue(row['stop']['leader_reaped'])
        self.assertFalse(r.active);self.assertFalse(r.unknown_spawn)
        self.assertEqual(len(ops.processes),1);close.assert_called_once_with(ops.processes[0])
        self.assertEqual((row['requested_cap_seconds'],row['work_deadline'],row['command_deadline']),(38,30,38))
        self.assertEqual((r.limit,r.final),(1380,1500))
        self.assertIs(hosted.core.Recovery.accept_nonzero_exit,hosted.core.base.Smoke.accept_nonzero_exit)

    def test_existing_core_process_and_recovery_methods_are_reused(self):
        for name in ['take_snapshot','authorize_restore','copy_tree','preserve_result','read_result','cleanup']:
            self.assertIs(getattr(hosted.HostedRecovery,name),getattr(hosted.core.Recovery,name))
        for name in ['command','pump','stop','save','signal','recover']:
            self.assertIs(getattr(hosted.HostedRecovery,name),getattr(hosted.core.base.Smoke,name))
        self.assertEqual((hosted.core.CAPS['total_seconds'],hosted.core.CAPS['cleanup_seconds']),(1500,120))

    def discovery_runner(self, **runtime_options):
        developer=self.root/'Xcode.app/Contents/Developer'
        sdk_path=developer/'Platforms/iPhoneSimulator.platform/Developer/SDKs/iPhoneSimulator18.5.sdk'
        sdk_path.mkdir(parents=True)
        texts=[str(developer),'Xcode 16.4\nBuild version 16F6','18.5',str(sdk_path)]
        plans=[{'output':[('stdout',text.encode())]} for text in texts]
        plans.append({'output':[('stdout',json.dumps({'runtimes':[self.runtime()]}).encode())],**runtime_options})
        return self.runner(Ops(*plans))

    def discover(self, runner):
        # Only filesystem/tool identities are synthetic; command, timing, stop,
        # parsing and selection use the actual candidate implementation.
        with patch.object(hosted,'toolchain_paths'),patch.object(hosted.core,'file_digest',return_value='a'*64):
            runner.discover_profile()

    def test_matched_262_discovery_freezes_toolchain_and_rejects_older_runtime_fallback(self):
        developer=self.root/'Xcode_26.2.app/Contents/Developer'
        sdk_path=developer/'Platforms/iPhoneSimulator.platform/Developer/SDKs/iPhoneSimulator26.2.sdk'
        sdk_path.mkdir(parents=True)
        selected={**self.runtime('26.2'),'buildversion':'23C54','supportedArchitectures':['x86_64']}
        older=self.runtime('18.5')
        texts=[str(developer),'Xcode 26.2\nBuild version 17C52','26.2',str(sdk_path),
               json.dumps({'runtimes':[older,self.runtime('27.0'),selected]})]
        r=self.runner(Ops(*[{'output':[('stdout',text.encode())]} for text in texts]))
        self.discover(r)
        resolved=json.loads((r.out/'resolved-profile.json').read_text())
        self.assertEqual(resolved['runtime'],selected)
        self.assertEqual(resolved['host']['xcode_version'],'Xcode 26.2\nBuild version 17C52')
        self.assertEqual(resolved['host']['sdk_version'],'26.2')
        self.assertEqual(resolved['host']['machine'],'x86_64')
        self.assertEqual(r.ops.env['DEVELOPER_DIR'],str(developer))
        self.assertEqual(r.plan['runtime'],selected['identifier'])
        self.assertEqual([row['requested_cap_seconds'] for row in r.report['commands']],
                         [60,60,60,60,300])
        self.assertEqual((r.t0,r.limit,r.final),(0,300,1500))
        for runtimes in [[older],[{**selected,'isAvailable':False}],[selected,selected],
                         [{**selected,'supportedArchitectures':['arm64']},older]]:
            with self.subTest(runtimes=runtimes),self.assertRaises(RuntimeError):
                hosted.select_runtime('26.2',{'runtimes':runtimes},PROFILE)

    def test_first_runtime_query_allows_150_seconds_inside_shared_300_budget(self):
        r=self.discovery_runner(delay=150)
        self.discover(r)
        rows=r.report['commands']
        self.assertEqual([x['requested_cap_seconds'] for x in rows],[60,60,60,60,300])
        self.assertEqual(rows[-1]['argv'],['/usr/bin/xcrun','simctl','list','runtimes','--json'])
        self.assertEqual(len(r.ops.processes),5)
        self.assertEqual((r.t0,r.limit,r.final),(0,300,1500))
        self.assertEqual(PROFILE['prep_seconds'],60)
        self.assertEqual(r.report['profile_discovery']['sdk_version'],'18.5')
        self.assertEqual(r.report['profile_discovery']['runtime_inventory_status'],'returned')
        self.assertTrue((r.out/'resolved-profile.json').is_file())
        self.assertEqual(r.report['profile_discovery']['runtime_inventory_cap_seconds'],300)
        self.assertAlmostEqual(rows[-1]['work_deadline']-rows[-1]['start'],292,places=6)
        self.assertGreaterEqual(rows[-1]['finish']-rows[-1]['start'],150)
        self.assertLess(rows[-1]['finish']-rows[-1]['start'],292)
        # The pre-create inventory shares the original deadline; unrelated calls keep 30s.
        with patch.object(r,'command',return_value='{}') as call:
            r.sim('runtime-inventory','list','runtimes','--json')
        self.assertEqual(call.call_args.args[-1],300)
        with patch.object(r,'command',return_value='{}') as call:
            r.sim('unrelated','list','devices','--json')
        self.assertEqual(call.call_args.args[-1],30)

    def test_runtime_query_still_times_out_once_and_preserves_pending_facts(self):
        r=self.discovery_runner(delay=float('inf'))
        with self.assertRaises(RuntimeError):self.discover(r)
        row=r.report['commands'][-1]
        self.assertEqual(row['error'],"RuntimeError('Command timeout')")
        self.assertAlmostEqual(row['finish']-row['start'],292,places=6)
        self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
        self.assertFalse(r.active)
        self.assertEqual(len(r.ops.processes),5)
        saved=json.loads((r.out/'receipt.json').read_text())
        self.assertEqual(saved['profile_discovery']['runtime_inventory_status'],'pending')
        self.assertEqual(saved['profile_discovery']['xcode_version'],'Xcode 16.4\nBuild version 16F6')
        self.assertNotIn('resolved_profile',saved)
        self.assertNotIn('host_capability',saved)

    def test_runtime_command_uses_remaining_global_budget_and_reserves_stop(self):
        r=self.discovery_runner(delay=float('inf'));r.ops.t=1370
        with self.assertRaises(RuntimeError):self.discover(r)
        row=r.report['commands'][-1]
        self.assertEqual((row['work_deadline'],row['command_deadline']),(1372,1380))
        self.assertLessEqual(row['finish'],1380)
        self.assertEqual((r.limit,r.final),(1380,1500))
        r.ops.t=1372
        with self.assertRaisesRegex(RuntimeError,'Insufficient command/stop budget'):
            r.sim('runtime-inventory','list','runtimes','--json')
        self.assertEqual(len(r.ops.processes),5)

    def test_first_runtime_response_at_or_after_work_deadline_is_not_accepted(self):
        for delay in (292.,292.01):
            with self.subTest(delay=delay):
                old=self.root;self.root=old/str(delay);self.root.mkdir()
                r=self.discovery_runner(delay=delay)
                with self.assertRaises(RuntimeError):self.discover(r)
                self.assertNotIn('resolved_profile',r.report)
                self.assertNotIn('host_capability',r.report)
                self.assertEqual(r.report['profile_discovery']['runtime_inventory_status'],'pending')
                self.assertEqual(len(r.ops.processes),5)
                self.assertFalse(r.active)
                self.assertLessEqual(r.report['commands'][-1]['finish'],300.)
                self.root=old

    def test_initial_runtime_timeout_keeps_TERM_KILL_inside_original_stop_reserve(self):
        r=self.discovery_runner(delay=float('inf'),ignore_term=True)
        with self.assertRaises(RuntimeError):self.discover(r)
        row=r.report['commands'][-1]
        self.assertEqual((row['requested_cap_seconds'],row['work_deadline'],row['command_deadline']),(300,292,300))
        self.assertEqual(row['stop']['signals'],[15,9])
        self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
        self.assertGreaterEqual(row['finish'],297)
        self.assertLess(row['finish'],300)
        self.assertEqual((r.limit,r.final,PROFILE['prep_seconds']),(300,1500,60))
        self.assertNotIn('resolved_profile',r.report);self.assertEqual(len(r.ops.processes),5)

    def test_runtime_output_cap_invalid_json_and_wrong_sdk_have_no_fallback(self):
        for kind in ['output','json','sdk']:
            with self.subTest(kind=kind):
                old=self.root;self.root=old/kind;self.root.mkdir()
                data=b'not json' if kind=='json' else json.dumps({'runtimes':[self.runtime('26.0')]}).encode()
                r=self.discovery_runner(delay=70,output=[('stdout',data)])
                if kind=='output':
                    r.ops.on_spawn=lambda _:setattr(r,'log_total',64*hosted.core.MIB-1) if len(r.ops.processes)==4 else None
                with self.assertRaises((RuntimeError,json.JSONDecodeError)):self.discover(r)
                self.assertLessEqual(len(r.ops.processes),5)
                self.assertNotIn('host_capability',r.report)
                self.assertFalse(r.create_attempted)
                self.assertNotIn('resolved_profile',r.report)
                self.root=old

    def queue_owned_discovery(self,r,delays=(0,0,0,0)):
        owned='10000000-0000-0000-0000-000000000001'
        runtime=self.runtime()['identifier']
        baseline=json.dumps({'devices':{runtime:[]}})
        created=json.dumps({'devices':{runtime:[{'udid':owned,'name':r.intent['name'],
            'deviceTypeIdentifier':r.intent['type']}]}})
        outputs=[json.dumps({'runtimes':[self.runtime()]}),baseline,owned,created]
        r.ops.plans.extend({'delay':delay,'output':[('stdout',text.encode())]}
                           for delay,text in zip(delays,outputs))
        return owned,baseline,created

    @contextlib.contextmanager
    def synthetic_discovery_boundaries(self,r):
        # Keep the real hosted/core orchestration, commands, ownership matching,
        # budgets and stop behavior; replace only external filesystem/capability.
        with patch.object(r,'capture_source'),patch.object(r,'source'), \
             patch.object(r,'check_capability'),patch.object(r,'prepare_runtime_cache'), \
             patch.object(hosted,'toolchain_paths'), \
             patch.object(hosted.core,'file_digest',return_value='a'*64), \
             patch.object(hosted.core.Recovery,'owned_root',return_value=self.root), \
             patch.object(hosted.core.Recovery,'prepare_files_ui_baseline'):
            yield

    def test_discovery_commands_share_one_deadline_then_restore_original_work_limit(self):
        r=self.discovery_runner(delay=150)
        owned,_,_=self.queue_owned_discovery(r,(35,35,30,20))
        with self.synthetic_discovery_boundaries(r):r.setup()
        rows=r.report['commands'];discovery=rows[4:9]
        self.assertEqual([x['id'] for x in discovery],
            ['profile-runtimes','runtime-inventory','baseline-inventory','create','created-inventory'])
        self.assertTrue(all(x['requested_cap_seconds']==300 and x['command_deadline']==300
                            and x['work_deadline']==292 for x in discovery))
        self.assertEqual([x['requested_cap_seconds'] for x in rows[9:]],[30,600])
        self.assertEqual(r.report['discovery_budget']['status'],'completed')
        self.assertGreaterEqual(r.report['discovery_budget']['finished_elapsed'],270)
        self.assertLess(r.report['discovery_budget']['finished_elapsed'],292)
        self.assertEqual((r.owned,r.limit,r.final),(owned,1380,1500))
        self.assertEqual(r.report['attempts'],{'create':1})
        self.assertFalse(hasattr(r,'_discovery_deadline'))

    def test_discovery_window_cannot_restart_after_success(self):
        r=self.discovery_runner();self.queue_owned_discovery(r)
        with self.synthetic_discovery_boundaries(r):r.setup()
        count=len(r.ops.processes)
        with self.assertRaisesRegex(RuntimeError,'Discovery already started'):self.discover(r)
        self.assertEqual(len(r.ops.processes),count)
        self.assertEqual(r.report['discovery_budget']['requested_seconds'],300)
        self.assertEqual(r.report['attempts'],{'create':1})

    def test_hosted_owned_boot_ready_can_finish_after_300_without_renewing_global_budget(self):
        r=self.runner(Ops({'delay':350.,'output':[('stdout',b'Finished synthetic boot')]}),execution_profile='hosted-intel-v1')
        r.owned='10000000-0000-0000-0000-000000000001'
        self.assertEqual(r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120),'Finished synthetic boot')
        row=r.report['commands'][0]
        self.assertEqual(row['argv'],['/usr/bin/xcrun','simctl','bootstatus',r.owned,'-b'])
        self.assertEqual((row['requested_cap_seconds'],row['work_deadline'],row['command_deadline'],
                          row['stop_reserve_seconds']),(600,592.,600.,8))
        self.assertEqual((row['outcome'],row['returncode']),('completed',0))
        self.assertGreaterEqual(row['finish'],350.);self.assertLess(row['finish'],592.)
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertEqual(r.ops.signals,[]);self.assertEqual(len(r.ops.processes),1)
        self.assertFalse(r.active);self.assertFalse(r.unknown_spawn)
        self.assertEqual((r.limit,r.final),(5640.,6000.))
        self.assertTrue(all(sample['scan']['requested_scan_seconds'] in (5,300)
                            for sample in r.report['resources']))

    def test_prior_hosted_boot_cap_rejects_same_delayed_success(self):
        import types
        current=hosted.HostedRecovery.sim
        self.assertEqual(current.__code__.co_consts.count(600),1)
        prior=types.FunctionType(current.__code__.replace(co_consts=tuple(
            300 if value==600 else value for value in current.__code__.co_consts)),
            current.__globals__,argdefs=current.__defaults__,closure=current.__closure__)
        prior.__kwdefaults__=current.__kwdefaults__
        r=self.runner(Ops({'delay':350.,'output':[('stdout',b'Finished synthetic boot')]}),
                      execution_profile='hosted-intel-v1')
        r.owned='10000000-0000-0000-0000-000000000001'
        with patch.object(hosted.HostedRecovery,'sim',prior):
            with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):
                r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
        row=r.report['commands'][0]
        self.assertEqual((row['requested_cap_seconds'],row['work_deadline'],row['command_deadline']),
                         (300,292.,300.))
        self.assertEqual(row['outcome'],'failed')
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertEqual(len(r.ops.processes),1);self.assertFalse(r.active)
        self.assertEqual((r.t0,r.limit,r.final),(0,5640,6000))

    def test_standalone_boot_keeps_120_second_limit(self):
        ops=Ops({'delay':180.})
        r=hosted.core.Recovery(ops,self.root/'standalone',
                              {'runtime':'synthetic-runtime','device_type':'synthetic-device'},
                              {'machine':'arm64'},'test',0,
                              candidate=self.root/'source',source_manifest={})
        r.owned='10000000-0000-0000-0000-000000000001'
        with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):
            r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
        row=r.report['commands'][0]
        self.assertEqual((row['requested_cap_seconds'],row['work_deadline'],row['command_deadline']),
                         (120,112.,120.))
        self.assertEqual((r.t0,r.limit,r.final),(0,1380,1500))
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertEqual(len(r.ops.processes),1);self.assertFalse(r.active)

    def test_hosted_owned_boot_ready_exhaustion_stops_once_inside_original_reserve(self):
        r=self.runner(Ops({'delay':float('inf'),'ignore_term':True,'exit':-9}),execution_profile='hosted-intel-v1')
        r.owned='10000000-0000-0000-000000000001'
        with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):
            r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
        row=r.report['commands'][0]
        self.assertEqual(row['error'],"RuntimeError('Command timeout')")
        self.assertEqual((row['requested_cap_seconds'],row['work_deadline'],row['command_deadline'],
                          row['stop_reserve_seconds']),(600,592.,600.,8))
        self.assertEqual(row['outcome'],'failed');self.assertEqual(row['stop']['signals'],[15,9])
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertGreaterEqual(row['finish'],597.);self.assertLess(row['finish'],600.)
        self.assertEqual(len(r.ops.processes),1);self.assertFalse(r.active);self.assertFalse(r.unknown_spawn)
        self.assertNotIn('resource_scan_failure',r.report);self.assertNotIn('cap_error',row)
        self.assertEqual((r.limit,r.final),(5640.,6000.))

    def test_hosted_owned_boot_ready_is_clipped_by_remaining_work_not_cleanup_budget(self):
        r=self.runner(Ops({'delay':float('inf'),'ignore_term':True,'exit':-9}),execution_profile='hosted-intel-v1');r.ops.t=5560.
        r.owned='10000000-0000-0000-0000-000000000001'
        with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):
            r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
        row=r.report['commands'][0]
        self.assertEqual((row['requested_cap_seconds'],row['work_deadline'],row['command_deadline']),
                         (600,5632.,5640.))
        self.assertEqual(row['stop']['signals'],[15,9])
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertGreaterEqual(row['finish'],5637.);self.assertLess(row['finish'],5640.)
        self.assertEqual((r.limit,r.final),(5640.,6000.));self.assertFalse(r.active)
        with self.assertRaisesRegex(RuntimeError,'Insufficient command/stop budget'):
            r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
        self.assertEqual(len(r.ops.processes),1)

    def test_hosted_boot_ready_override_rejects_nonowned_or_changed_command_before_spawn(self):
        r=self.runner();owned='10000000-0000-0000-0000-000000000001'
        other='20000000-0000-0000-0000-000000000002'
        for current,cleaning,args,cap in [
                (None,False,('bootstatus',owned,'-b'),120),
                (owned,True,('bootstatus',owned,'-b'),120),
                (owned,False,('bootstatus',other,'-b'),120),
                (owned,False,('bootstatus',owned),120),
                (owned,False,('bootstatus',owned,'-b','--extra'),120),
                (owned,False,('boot',owned),120),
                (owned,False,('bootstatus',owned,'-b'),30),
                (owned,False,('bootstatus',owned,'-b'),300)]:
            with self.subTest(current=current,cleaning=cleaning,args=args,cap=cap):
                r.owned=current;r.cleaning=cleaning
                with self.assertRaisesRegex(RuntimeError,'Unexpected hosted boot readiness command'):
                    r.sim('boot-ready',*args,cap=cap)
        self.assertEqual(r.report['commands'],[]);self.assertEqual(r.ops.processes,[])
        r.owned=owned;r.cleaning=False
        r.sim('boot','boot',owned)
        r.sim('other-readiness','bootstatus',owned,'-b',cap=120)
        hosted.core.Recovery.sim(r,'boot-ready','bootstatus',owned,'-b',cap=120)
        r.cleaning=True;r.sim('shutdown','shutdown',owned)
        self.assertEqual([row['requested_cap_seconds'] for row in r.report['commands']],[30,120,120,30])
        self.assertEqual((r.limit,r.final),(1380.,1500.))

    def test_late_runtime_parse_or_selection_does_not_admit_selected_profile(self):
        for stage in ('parse','selection'):
            with self.subTest(stage=stage):
                old=self.root;self.root=old/stage;self.root.mkdir()
                r=self.discovery_runner();original_loads=json.loads;original_select=hosted.select_runtime
                def parse(raw,*args,**kwargs):
                    value=original_loads(raw,*args,**kwargs)
                    if stage=='parse' and isinstance(value,dict) and 'runtimes' in value:r.ops.t=300
                    return value
                def select(*args):
                    value=original_select(*args)
                    if stage=='selection':r.ops.t=300
                    return value
                with patch.object(hosted.json,'loads',side_effect=parse), \
                     patch.object(hosted,'select_runtime',side_effect=select):
                    with self.assertRaisesRegex(RuntimeError,'deadline'):self.discover(r)
                self.assertEqual(r.plan['runtime'],'UNSELECTED')
                self.assertNotIn('resolved_profile',r.report)
                self.assertEqual(len(r.ops.processes),5)
                self.root=old

    def test_late_created_inventory_parse_preserves_owned_cleanup_but_never_boots(self):
        r=self.discovery_runner();owned,baseline,created=self.queue_owned_discovery(r)
        original=json.loads
        def parse(raw,*args,**kwargs):
            value=original(raw,*args,**kwargs)
            if raw==created and not r.cleaning:r.ops.t=300
            return value
        with self.synthetic_discovery_boundaries(r),patch.object(hosted.json,'loads',side_effect=parse):
            with self.assertRaisesRegex(RuntimeError,'deadline'):r.setup()
            self.assertEqual(r.owned,owned)
            self.assertEqual((r.limit,r.final),(1380,1500))
            self.assertEqual(r.report['discovery_budget']['status'],'failed')
            self.assertNotIn('boot',[x['id'] for x in r.report['commands']])
            r.ops.plans.extend([{}, {}, {'output':[('stdout',baseline.encode())]}])
            r.cleanup()
        self.assertTrue(r.report['cleanup_verified'])
        self.assertEqual([x['id'] for x in r.report['commands'][-3:]],['shutdown','delete','final-inventory'])
        self.assertTrue(all(x['requested_cap_seconds']<=30 for x in r.report['commands'][-3:]))
        self.assertFalse(r.active or r.unknown_spawn)

    def test_expired_post_create_confirmation_recovers_once_inside_cleanup_budget(self):
        r=self.discovery_runner();owned,baseline,created=self.queue_owned_discovery(r,(0,0,0,float('inf')))
        with self.synthetic_discovery_boundaries(r):
            with self.assertRaises(RuntimeError):r.setup()
            self.assertTrue(r.create_attempted);self.assertIsNone(r.owned)
            self.assertEqual((r.limit,r.final),(1380,1500))
            r.ops.plans.extend([{'output':[('stdout',created.encode())]}, {}, {},
                                {'output':[('stdout',baseline.encode())]}])
            r.cleanup()
        self.assertEqual(r.owned,owned);self.assertTrue(r.report['cleanup_verified'])
        self.assertEqual([x['id'] for x in r.report['commands'][-4:]],
                         ['recover-created','shutdown','delete','final-inventory'])
        self.assertEqual([x['requested_cap_seconds'] for x in r.report['commands'][-4:]],[20,30,30,20])
        self.assertEqual(r.report['attempts'],{'create':1,'shutdown':1,'delete':1})
        self.assertFalse(r.active or r.unknown_spawn)

    @contextlib.contextmanager
    def owned_cleanup(self, label, *, profile='hosted-intel-v1', recover=False,
                      delays=(0,0,0,0), jump=None, start=0, shutdown_options=None):
        """Real constructor/cleanup/command path; only OS clock/process/device effects are fake."""
        ops=Ops();r=self.runner(ops,execution_profile=profile,label=label)
        home=self.root/('home-'+label)
        owned=str(uuid.uuid5(uuid.NAMESPACE_URL,label)).upper()
        root=home/'Library/Developer/CoreSimulator/Devices'/owned
        root.mkdir(parents=True)
        baseline={'devices':{r.intent['runtime']:[]}}
        created={'devices':{r.intent['runtime']:[{'udid':owned,'name':r.intent['name'],
                                                 'deviceTypeIdentifier':r.intent['type']}]}}
        r.create_attempted=True;r.report['baseline']=baseline;r.baseline=set()
        if not recover:r.owned=owned;r.recovered=True
        if recover:ops.plans.append({'delay':delays[0],'output':[('stdout',json.dumps(created).encode())]})
        ops.plans.extend([{'delay':delays[1],**(shutdown_options or {})},{'delay':delays[2]},
                          {'delay':delays[3],'output':[('stdout',json.dumps(baseline).encode())]}])
        original_spawn=ops.spawn;original_sleep=ops.sleep
        def spawn(argv):
            p=original_spawn(argv);p.action=argv[2]
            original_poll=p.poll
            def poll():
                result=original_poll()
                if p.action=='delete' and result==0 and not p.dead and root.exists():root.rmdir()
                return result
            p.poll=poll
            return p
        jumped=False
        def sleep(amount):
            nonlocal jumped
            if jump is not None and not jumped and ops.processes[-1].action=='shutdown':
                ops.t=ops.processes[-1].started+jump;jumped=True
            else:original_sleep(amount)
        ops.spawn=spawn;ops.sleep=sleep;ops.t=start
        with patch.object(Path,'home',return_value=home):yield r,owned,root

    def test_hosted_cleanup_actions_cover_late_wakeup_without_changing_default(self):
        for profile,accepted in [('hosted-intel-v1',True),('default',False)]:
            with self.subTest(profile=profile),self.owned_cleanup(profile,profile=profile,
                    delays=(0,61,0,0),jump=61.4) as (r,owned,root):
                r.cleanup()
                self.assertEqual(r.report['cleanup_verified'],accepted)
                first=r.report['commands'][0]
                self.assertEqual((first['requested_cap_seconds'],first['stop_reserve_seconds']),
                                 (90 if accepted else 30,8))
                self.assertEqual(first['argv'],['/usr/bin/xcrun','simctl','shutdown',owned])
                if accepted:
                    self.assertEqual([x['id'] for x in r.report['commands']],['shutdown','delete','final-inventory'])
                    self.assertFalse(r.active or r.unknown_spawn or root.exists())
                else:
                    self.assertEqual(len(r.report['commands']),1)
                    self.assertTrue(r.active);self.assertTrue(root.exists())
                    self.assertEqual(first['stop']['signals'],[])

    def test_hosted_cleanup_optional_recovery_and_queries_share_one_window(self):
        with self.owned_cleanup('full-cleanup',recover=True,delays=(40,70,70,40)) as (r,owned,root):
            r.cleanup()
            self.assertTrue(r.report['cleanup_verified']);self.assertFalse(root.exists())
            self.assertEqual([x['id'] for x in r.report['commands']],
                             ['recover-created','shutdown','delete','final-inventory'])
            self.assertEqual([x['requested_cap_seconds'] for x in r.report['commands']],[60,90,90,60])
            self.assertTrue(all(x['stop_reserve_seconds']==8 and x['stop']['group_absent']
                                and x['stop']['leader_reaped'] for x in r.report['commands']))
            self.assertEqual((r.t0,r.final,r.limit,r.write_deadline),(0,6000,350,360))
            self.assertGreaterEqual(r.ops.t,220);self.assertLess(r.ops.t,221)
            self.assertEqual(r.report['attempts'],{'shutdown':1,'delete':1})

    def test_old_cleanup_window_causally_rejects_the_same_delayed_chain(self):
        source=(HERE/'recovery_core.py').read_text()
        method=source[source.index('    def cleanup(self):'):source.index('    def run(self):')]
        import textwrap
        changed=method.replace("self.execution_profile['cleanup_seconds']",'120')
        self.assertNotEqual(method,changed)
        scope=dict(vars(hosted.core));exec(textwrap.dedent(changed),scope)
        with self.owned_cleanup('old-cleanup',recover=True,delays=(40,70,70,40)) as (r,_,root), \
             patch.object(hosted.core.Recovery,'cleanup',scope['cleanup']):
            r.cleanup()
            self.assertFalse(r.report['cleanup_verified']);self.assertTrue(root.exists())
            self.assertEqual((r.final,r.limit,r.write_deadline),(6000,110,120))
            self.assertTrue(r.report['errors']);self.assertLessEqual(r.ops.t,120)

    def test_hosted_cleanup_global_final_and_action_deadlines_are_not_reset(self):
        for label,start,jump,end in [('late-action',0,91,90),('late-global',5940,61.4,5990)]:
            with self.subTest(label=label),self.owned_cleanup(label,start=start,jump=jump,
                    delays=(0,1000,0,0)) as (r,_,root):
                r.cleanup()
                self.assertEqual(len(r.report['commands']),1)
                row=r.report['commands'][0]
                self.assertEqual((row['command_deadline'],row['work_deadline']),(end,end-8))
                self.assertEqual(row['stop']['signals'],[])
                self.assertTrue(r.active);self.assertTrue(root.exists())
                self.assertFalse(r.report['cleanup_verified']);self.assertEqual(r.final,6000)
                self.assertEqual(r.write_deadline,min(6000,start+360))

    def test_cleanup_ownership_errors_still_withhold_later_commands(self):
        with self.owned_cleanup('unknown-group',shutdown_options={'delay':float('inf'),'probe_error':True}) as (r,_,root):
            r.cleanup()
            self.assertEqual(len(r.report['commands']),1);self.assertTrue(r.active)
            self.assertFalse(r.report['cleanup_verified']);self.assertTrue(root.exists())
        for reason in ['active','unknown-spawn']:
            with self.subTest(reason=reason),self.owned_cleanup(reason) as (r,_,root):
                if reason=='active':r.active[999]=object()
                else:r.unknown_spawn=True
                r.cleanup()
                self.assertEqual(r.report['commands'],[])
                self.assertFalse(r.report['cleanup_verified']);self.assertTrue(root.exists())

    def test_interruption_allows_only_existing_owned_cleanup_and_nonnative_query_caps_stay_default(self):
        with self.owned_cleanup('interrupted') as (r,owned,root):
            r.interrupted=True;r.cleanup()
            self.assertTrue(r.report['cleanup_verified']);self.assertTrue(r.interrupted)
            self.assertEqual([x['argv'] for x in r.report['commands'][:2]],
                             [['/usr/bin/xcrun','simctl',action,owned] for action in ['shutdown','delete']])
            self.assertFalse(root.exists())
        r=self.runner(label='ordinary-query',execution_profile='hosted-intel-v1')
        with patch.object(r,'monitor'):
            r.sim('ordinary-query','list','devices','--json',cap=20)
        self.assertEqual(r.report['commands'][0]['requested_cap_seconds'],20)

    def test_nested_capability_restores_discovery_limit_instead_of_global_work_limit(self):
        r=self.discovery_runner(delay=250);self.discover(r)
        r.ops.plans.extend([{'delay':float('inf')}])
        with self.assertRaises(RuntimeError):r.check_capability()
        self.assertEqual((r.limit,r.final),(300,1500))
        self.assertLessEqual(r.ops.t,300)
        self.assertFalse(r.active or r.unknown_spawn)
        self.assertNotIn('host_capability',r.report)
        self.assertEqual(r.report['discovery_budget']['deadline_elapsed'],300)

    def test_nested_capability_stop_is_clipped_to_remaining_discovery_budget(self):
        r=self.discovery_runner(delay=280);self.discover(r)
        r.ops.plans.extend([{}, {'delay':float('inf'),'ignore_term':True}])
        # This fixture exercises orchestration only, never certifies actual
        # process capability. The nested child shares the parent's clock/stop.
        with patch.object(hosted,'capability_result',return_value={'approved':False,'actual_execution':False}):
            r.check_capability()
        child=json.loads((r.out/'Capability/receipt.json').read_text())
        row=child['commands'][-1]
        self.assertEqual((row['work_deadline'],row['command_deadline']),(292,300))
        self.assertEqual(row['stop']['signals'],[15,9])
        self.assertEqual(r.limit,300)
        self.assertGreaterEqual(r.ops.t,297);self.assertLess(r.ops.t,300)
        self.assertFalse(r.active or r.unknown_spawn)

    def test_real_signal_boundary_distinguishes_return_ESRCH_and_EPERM(self):
        ops=hosted.core.base.RealOps({},self.root);p=SimpleNamespace(pid=321)
        outcomes=[None,ProcessLookupError(errno.ESRCH,'gone'),PermissionError(errno.EPERM,'denied'),ProcessLookupError('unknown')]
        with patch('os.killpg',side_effect=outcomes) as raw:
            self.assertEqual(ops.send(p,signal.SIGTERM),'syscall_returned')
            self.assertEqual(ops.send(p,signal.SIGTERM),'already_absent_ESRCH')
            with self.assertRaises(PermissionError):ops.send(p,signal.SIGTERM)
            with self.assertRaises(ProcessLookupError):ops.send(p,signal.SIGTERM)
            self.assertEqual(raw.call_count,4)
            self.assertTrue(all(x.args==(321,signal.SIGTERM) for x in raw.call_args_list))
        with patch('os.killpg',side_effect=[ProcessLookupError(errno.ESRCH,'gone'),PermissionError(errno.EPERM,'denied'),ProcessLookupError('unknown')]):
            self.assertTrue(ops.absent(p))
            with self.assertRaises(PermissionError):ops.absent(p)
            with self.assertRaises(ProcessLookupError):ops.absent(p)

    def test_command_and_stop_poll_errors_are_separate_and_fail_closed(self):
        r=self.runner(Ops({'poll_errors':{1:OSError(errno.EIO,'first poll'),2:PermissionError(errno.EPERM,'stop poll')}}))
        with self.assertRaises(RuntimeError):r.command('poll-errors',['synthetic'],30)
        row=r.report['commands'][0];obs=row['process_observations']
        self.assertEqual(obs['command.poll']['errno'],errno.EIO)
        self.assertEqual(obs['stop.poll']['errno'],errno.EPERM)
        self.assertEqual(obs['stop.poll']['exception_type'],'PermissionError')
        self.assertGreaterEqual(obs['stop.poll']['last_finish'],obs['stop.poll']['last_start'])
        self.assertFalse(row['stop']['group_absent'] or row['stop']['leader_reaped'])
        with self.assertRaisesRegex(RuntimeError,'ownership unresolved'):r.command('next',['synthetic'],30)
        self.assertEqual(len(r.ops.processes),1)

    def owned_stop(self, ops):
        r = hosted.core.base.Smoke()
        r.ops, r.t0, r.absent_groups = ops, 0., set()
        p = ops.spawn(['synthetic'])
        r.active = {p.pid: p}
        return r, p, {}

    def test_reaped_leader_present_group_is_never_signalled(self):
        ops = Ops({'lingering': True, 'ignore_all': True})
        r, p, row = self.owned_stop(ops)
        with self.assertRaisesRegex(RuntimeError, 'Reaped leader.*group identity'):
            r.stop(p, 8., row)
        self.assertEqual(ops.signals, [])
        self.assertTrue(row['stop']['leader_reaped'])
        self.assertFalse(row['stop']['group_absent'])
        self.assertIs(r.active[p.pid], p)

    def test_reaped_leader_with_absent_group_closes_without_signal(self):
        ops = Ops({})
        r, p, row = self.owned_stop(ops)
        r.stop(p, 8., row)
        self.assertEqual(ops.signals, [])
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertFalse(r.active)

    def test_reaped_after_TERM_present_group_is_not_sent_KILL(self):
        ops = Ops({'delay': float('inf')})
        r, p, row = self.owned_stop(ops)
        def present(_):
            return False  # Presence alone cannot identify a group after reap.
        ops.absent = present
        with self.assertRaisesRegex(RuntimeError, 'Reaped leader.*group identity'):
            r.stop(p, 8., row)
        self.assertEqual([sig for _, sig, _ in ops.signals], [signal.SIGTERM])
        self.assertTrue(row['stop']['leader_reaped'])
        self.assertFalse(row['stop']['group_absent'])
        self.assertIs(r.active[p.pid], p)

    def test_short_stop_reserves_kill_confirmation_after_slow_initial_probe(self):
        ops = PostKillOps()
        r, p, row = self.owned_stop(ops)
        def slow_first_probe():
            if p.probe_calls == 1:
                ops.t = 5.25
        ops.after_probe = slow_first_probe
        r.stop(p, 8., row)
        self.assertEqual(row['stop']['signals'], [15, 9])
        self.assertGreater(ops.kill_at, 5.25)
        self.assertLess(ops.kill_at, 8.)
        self.assertEqual(row['stop']['post_kill_confirmation'],
                         {'deadline': 8., 'status': 'confirmed'})
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertFalse(r.active)
        self.assertLess(ops.t, 8.)
        self.assertTrue(all(t < 8. for _, t in ops.events))

    def test_short_stop_observes_after_term_and_escalates_with_remaining_budget(self):
        for deadline, term_cost in ((.01, 0.), (.5, 0.), (1., 0.), (2., 0.),
                                    (2.75, 1.5), (8., 6.5)):
            with self.subTest(deadline=deadline, term_cost=term_cost):
                ops = PostKillOps(reap_after=0., absent_after=0.)
                r, p, row = self.owned_stop(ops)
                def slow_term():
                    if ops.kill_at is None:
                        ops.t += term_cost
                ops.after_send = slow_term
                r.stop(p, deadline, row)
                self.assertEqual(row['stop']['signals'], [15, 9])
                first_signal = next(i for i, e in enumerate(ops.events) if e[0] == 'signal')
                second_signal = next(i for i in range(first_signal + 1, len(ops.events))
                                     if ops.events[i][0] == 'signal')
                self.assertTrue(any(e[0] == 'probe' for e in ops.events[first_signal + 1:second_signal]))
                self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
                self.assertEqual(row['stop']['post_kill_confirmation']['status'], 'confirmed')
                self.assertFalse(r.active)
                self.assertLess(ops.t, deadline)
                self.assertTrue(all(t < deadline for _, t in ops.events))

    def test_short_stop_retains_term_observation_when_unknown_settles_in_reserved_slice(self):
        ops = PostTermOps(reap_after=1.5, absent_after=2.)
        r, p, row = self.owned_stop(ops)
        r.stop(p, 2.75, row)
        self.assertEqual(row['stop']['signals'], [15])
        self.assertEqual(row['stop']['post_term_confirmation'],
                         {'deadline': 2.75, 'status': 'confirmed'})
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertFalse(r.active)
        self.assertGreaterEqual(ops.t, 2.)
        self.assertLess(ops.t, 2.75)
        self.assertTrue(all(t < 2.75 for _, t in ops.events))

    def test_short_stop_permanent_term_unknown_keeps_original_observation_cap(self):
        for deadline, observation_end in ((.5, .5), (2., 2.), (2.75, 2.75), (5.25, 5.)):
            with self.subTest(deadline=deadline):
                ops = PostTermOps(absent_after=float('inf'))
                r, p, row = self.owned_stop(ops)
                with self.assertRaisesRegex(RuntimeError, 'Stop deadline reached'):
                    r.stop(p, deadline, row)
                self.assertEqual(row['stop']['signals'], [15])
                self.assertEqual(row['stop']['post_term_confirmation'],
                                 {'deadline': observation_end, 'status': 'unconfirmed'})
                self.assertEqual(ops.t, observation_end)
                self.assertTrue(row['stop']['leader_reaped'])
                self.assertFalse(row['stop']['group_absent'])
                self.assertIs(r.active[p.pid], p)
                self.assertTrue(all(t < observation_end for _, t in ops.events))

    def test_post_kill_unknown_can_settle_only_with_both_actual_proofs(self):
        ops = PostKillOps()
        r, p, row = self.owned_stop(ops)
        r.stop(p, 8., row)
        stop = row['stop']
        self.assertEqual(stop['signals'], [15, 9])
        self.assertTrue(stop['leader_reaped'] and stop['group_absent'])
        self.assertFalse(r.active)
        self.assertEqual(stop['post_kill_confirmation']['status'], 'confirmed')
        self.assertEqual(stop['post_kill_confirmation']['deadline'], ops.kill_at + 2.)
        self.assertLess(ops.t, stop['post_kill_confirmation']['deadline'])
        self.assertEqual(stop['post_kill_unknown_probes']['count'], ops.unknown_count)
        self.assertGreater(ops.unknown_count, 1)
        probe = row['process_observations']['stop.group_probe']
        self.assertTrue(probe['result'])
        self.assertNotIn('errno', probe)
        self.assertNotIn('error', stop)
        self.assertEqual(len(ops.signals), 2)

    def test_post_kill_permanent_unknown_stops_at_fixed_deadline_with_bounded_history(self):
        ops = PostKillOps(absent_after=float('inf'))
        r, p, row = self.owned_stop(ops)
        with self.assertRaisesRegex(RuntimeError, 'Stop deadline reached'):
            r.stop(p, 8., row)
        stop = row['stop']; unknown = stop['post_kill_unknown_probes']
        self.assertTrue(stop['leader_reaped'])
        self.assertFalse(stop['group_absent'])
        self.assertIs(r.active[p.pid], p)
        self.assertEqual(stop['post_kill_confirmation']['status'], 'unconfirmed')
        self.assertEqual(ops.t, ops.kill_at + 2.)
        self.assertEqual(unknown['count'], ops.unknown_count)
        self.assertGreater(unknown['count'], 20)
        self.assertEqual(set(unknown), {'count', 'first_start', 'last_start', 'last_finish', 'exception_type', 'errno'})
        self.assertLess(len(json.dumps(unknown)), 300)
        self.assertEqual(row['process_observations']['stop.group_probe']['errno'], errno.EPERM)
        self.assertTrue(all(t < ops.t for _, t in ops.events))
        with self.assertRaisesRegex(RuntimeError, 'No repeated signalling'):
            r.stop(p, 20., row)
        self.assertEqual(len(ops.signals), 2)

    def test_post_kill_group_absence_alone_never_releases_owned_child(self):
        ops = PostKillOps(reap_after=float('inf'), absent_after=0.)
        r, p, row = self.owned_stop(ops)
        with self.assertRaisesRegex(RuntimeError, 'Stop deadline reached'):
            r.stop(p, 8., row)
        self.assertTrue(row['stop']['group_absent'])
        self.assertFalse(row['stop']['leader_reaped'])
        self.assertIs(r.active[p.pid], p)
        self.assertEqual(len(ops.signals), 2)

    def test_post_kill_other_errors_and_unsuccessful_send_are_not_settled(self):
        poll_error = PostKillOps()
        def denied_poll():
            if poll_error.kill_at is not None:
                raise PermissionError(errno.EPERM, 'poll denied')
        poll_error.after_poll = denied_poll
        cases = [poll_error, PostKillOps(probe_error=PermissionError(errno.EACCES, 'denied')),
                 PostKillOps(probe_error=OSError(errno.EIO, 'probe I/O')),
                 PostKillOps(kill_result='already_absent_ESRCH')]
        for ops in cases:
            with self.subTest(error=repr(ops.probe_error), result=ops.kill_result):
                r, p, row = self.owned_stop(ops)
                with self.assertRaises(OSError):
                    r.stop(p, 8., row)
                self.assertNotIn('post_kill_unknown_probes', row['stop'])
                self.assertIs(r.active[p.pid], p)
                self.assertEqual(ops.t, ops.kill_at)
                self.assertEqual(len(ops.signals), 2)

    def test_post_kill_late_poll_or_probe_cannot_supply_terminal_proof(self):
        for operation in ('poll', 'probe'):
            with self.subTest(operation=operation):
                ops = PostKillOps(reap_after=0., absent_after=0.)
                r, p, row = self.owned_stop(ops)
                def late():
                    if ops.kill_at is not None:
                        ops.t = ops.kill_at + 2.
                setattr(ops, 'after_' + operation, late)
                with self.assertRaisesRegex(RuntimeError, 'Stop deadline reached'):
                    r.stop(p, 8., row)
                self.assertIs(r.active[p.pid], p)
                self.assertFalse(row['stop']['group_absent'])
                if operation == 'poll':
                    self.assertFalse(row['stop']['leader_reaped'])
                    self.assertEqual(ops.events[-1][0], 'poll')
                self.assertTrue(all(t < ops.t for _, t in ops.events))
                self.assertEqual(len(ops.signals), 2)

    def test_post_kill_confirmation_uses_original_deadline_and_exact_owner(self):
        ops = PostKillOps(absent_after=float('inf'))
        r, p, row = self.owned_stop(ops)
        with self.assertRaisesRegex(RuntimeError, 'Stop deadline reached'):
            r.stop(p, 5.25, row)
        self.assertEqual(row['stop']['post_kill_confirmation']['deadline'], 5.25)
        self.assertEqual(ops.t, 5.25)
        self.assertTrue(all(t < 5.25 for _, t in ops.events))
        ops = PostKillOps()
        r, p, row = self.owned_stop(ops)
        def rebind():
            if ops.kill_at is not None:
                r.active[p.pid] = SimpleNamespace(pid=p.pid)
        ops.after_poll = rebind
        with self.assertRaisesRegex(RuntimeError, 'Unowned group'):
            r.stop(p, 8., row)
        self.assertNotIn('post_kill_unknown_probes', row['stop'])
        self.assertEqual(ops.events[-1][0], 'poll')
        self.assertEqual(len(ops.signals), 2)

    def test_stop_never_observes_or_signals_after_deadline(self):
        ops = PostKillOps()
        r, p, row = self.owned_stop(ops)
        with self.assertRaisesRegex(RuntimeError, 'Stop deadline reached'):
            r.stop(p, 0., row)
        self.assertEqual(ops.events, [])
        ops = PostKillOps()
        r, p, row = self.owned_stop(ops)
        ops.after_send = lambda: setattr(ops, 't', 8.)
        with self.assertRaisesRegex(RuntimeError, 'Stop deadline reached'):
            r.stop(p, 8., row)
        self.assertEqual(row['stop']['signals'], [15])
        self.assertEqual(ops.events[-1][0], 'signal')
        self.assertTrue(all(t < 8. for _, t in ops.events))

    def test_EPERM_after_TERM_can_confirm_without_another_signal(self):
        r=self.runner(Ops({'delay':float('inf'),'probe_errors':{2:PermissionError(errno.EPERM,'after TERM')}}))
        with self.assertRaises(RuntimeError):r.command('after-term',['synthetic'],30)
        row=r.report['commands'][0];obs=row['process_observations']
        self.assertEqual(row['error'],"RuntimeError('Command timeout')")
        self.assertEqual(obs['stop.signal_15']['result'],'syscall_returned')
        self.assertNotIn('stop.signal_9',obs)
        self.assertEqual(row['stop']['signals'],[15])
        self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
        self.assertFalse(r.active)
        self.assertNotIn('stop_error',row)
        self.assertEqual(row['stop']['post_term_unknown_probes']['count'],1)
        self.assertEqual(row['stop']['post_term_confirmation']['status'],'confirmed')

    def test_post_term_transient_unknown_requires_both_actual_proofs(self):
        ops=PostTermOps();r,p,row=self.owned_stop(ops)
        r.stop(p,8.,row)
        self.assertEqual(row['stop']['signals'],[15])
        self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
        self.assertFalse(r.active)
        self.assertEqual(row['stop']['post_term_confirmation'],{'deadline':5.,'status':'confirmed'})
        self.assertEqual(row['stop']['post_term_unknown_probes']['count'],ops.unknown_count)
        self.assertGreater(ops.unknown_count,1)
        self.assertEqual(len(ops.signals),1)
        self.assertNotIn('errno',row['process_observations']['stop.group_probe'])

    def test_post_term_permanent_unknown_fails_at_same_grace_without_escalation(self):
        ops=PostTermOps(absent_after=float('inf'));r,p,row=self.owned_stop(ops)
        with self.assertRaisesRegex(RuntimeError,'Stop deadline reached'):r.stop(p,8.,row)
        self.assertEqual(ops.t,5.);self.assertIs(r.active[p.pid],p)
        self.assertTrue(row['stop']['leader_reaped']);self.assertFalse(row['stop']['group_absent'])
        self.assertEqual(row['stop']['signals'],[15])
        self.assertEqual(row['stop']['post_term_confirmation']['status'],'unconfirmed')
        unknown=row['stop']['post_term_unknown_probes']
        self.assertEqual(unknown['count'],ops.unknown_count);self.assertGreater(unknown['count'],50)
        self.assertLess(len(json.dumps(unknown)),300)
        self.assertTrue(all(t<5. for _,t in ops.events))
        with self.assertRaisesRegex(RuntimeError,'No repeated signalling'):r.stop(p,20.,row)
        self.assertEqual(len(ops.signals),1)

    def test_post_term_absence_without_reap_is_still_unconfirmed(self):
        ops=PostTermOps(reap_after=float('inf'),absent_after=.1);r,p,row=self.owned_stop(ops)
        with self.assertRaisesRegex(RuntimeError,'Stop deadline reached'):r.stop(p,8.,row)
        self.assertTrue(row['stop']['group_absent']);self.assertFalse(row['stop']['leader_reaped'])
        self.assertIs(r.active[p.pid],p);self.assertEqual(len(ops.signals),1)
        self.assertEqual(ops.t,5.)

    def test_post_term_deadline_and_owner_are_not_relaxed(self):
        ops=PostTermOps(absent_after=float('inf'));r,p,row=self.owned_stop(ops)
        with self.assertRaisesRegex(RuntimeError,'Stop deadline reached'):r.stop(p,.15,row)
        self.assertEqual(row['stop']['post_term_confirmation']['deadline'],.15)
        self.assertEqual(ops.t,.15);self.assertTrue(all(t<.15 for _,t in ops.events))
        ops=PostTermOps(reap_after=0,absent_after=0);r,p,row=self.owned_stop(ops)
        def late():
            if ops.term_at is not None:ops.t=5.
        ops.after_probe=late
        with self.assertRaisesRegex(RuntimeError,'Stop deadline reached'):r.stop(p,5.,row)
        self.assertFalse(row['stop']['group_absent']);self.assertIs(r.active[p.pid],p)
        ops=PostTermOps();r,p,row=self.owned_stop(ops)
        def rebind():
            if ops.term_at is not None:r.active[p.pid]=SimpleNamespace(pid=p.pid)
        ops.after_probe=rebind
        with self.assertRaisesRegex(RuntimeError,'Unowned group'):r.stop(p,8.,row)
        self.assertNotIn('post_term_unknown_probes',row['stop']);self.assertEqual(len(ops.signals),1)

    def test_post_term_only_group_probe_EPERM_after_successful_TERM_may_settle(self):
        ops=Ops({'delay':float('inf'),'probe_error':True});r,p,row=self.owned_stop(ops)
        with self.assertRaises(PermissionError):r.stop(p,8.,row)
        self.assertEqual(ops.signals,[]);self.assertNotIn('post_term_confirmation',row['stop'])
        denied=PostTermOps()
        def poll_denied():
            if denied.term_at is not None:raise PermissionError(errno.EPERM,'poll')
        denied.after_poll=poll_denied
        for ops in [denied,PostTermOps(probe_error=PermissionError(errno.EACCES,'probe')),PostTermOps(term_result='already_absent_ESRCH')]:
            with self.subTest(kind=repr(ops.probe_error),result=ops.term_result):
                r,p,row=self.owned_stop(ops)
                with self.assertRaises(OSError):r.stop(p,8.,row)
                self.assertNotIn('post_term_unknown_probes',row['stop'])
                self.assertEqual(ops.t,0.);self.assertEqual(len(ops.signals),1)

    def test_signal_EPERM_is_distinct_from_probe_failure(self):
        r=self.runner(Ops({'delay':float('inf'),'signal_error':True}))
        with self.assertRaises(RuntimeError):r.command('signal-denied',['synthetic'],30)
        row=r.report['commands'][0];obs=row['process_observations']
        self.assertEqual(obs['stop.signal_15']['outcome'],'raised')
        self.assertEqual(obs['stop.signal_15']['errno'],errno.EPERM)
        self.assertEqual(obs['stop.group_probe']['outcome'],'returned')
        self.assertEqual(row['stop']['signals'],[])
        self.assertTrue(r.active)
        with self.assertRaisesRegex(RuntimeError,'ownership unresolved'):r.command('next',['synthetic'],30)
        self.assertEqual(len(r.ops.signals),1)

    def test_signal_ESRCH_is_recorded_without_claiming_delivery(self):
        r=self.runner(Ops({'delay':float('inf')}));real=hosted.core.base.RealOps({},self.root)
        def vanished(p,sig):
            outcome=real.send(p,sig);p.dead=True;return outcome
        with patch('os.killpg',side_effect=ProcessLookupError(errno.ESRCH,'gone')) as raw,patch.object(r.ops,'send',side_effect=vanished):
            with self.assertRaises(RuntimeError):r.command('gone',['synthetic'],30)
            self.assertEqual(raw.call_count,1)
        row=r.report['commands'][0]
        self.assertEqual(row['process_observations']['stop.signal_15']['result'],'already_absent_ESRCH')
        self.assertEqual(row['stop']['signals_semantics'],'send_wrapper_returned_not_delivery')
        self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
        self.assertFalse(r.active)
        self.assertEqual(row['error'],"RuntimeError('Command timeout')")

    def test_returned_signals_do_not_establish_absence_or_reap(self):
        r=self.runner(Ops({'delay':float('inf'),'ignore_all':True}))
        with self.assertRaises(RuntimeError):r.command('unresolved',['synthetic'],30)
        row=r.report['commands'][0]
        for sig in [15,9]:self.assertEqual(row['process_observations']['stop.signal_'+str(sig)]['result'],'syscall_returned')
        self.assertFalse(row['stop']['group_absent'] or row['stop']['leader_reaped'])
        self.assertTrue(r.active)
        with self.assertRaisesRegex(RuntimeError,'ownership unresolved'):r.command('next',['synthetic'],30)
        self.assertEqual(len(r.ops.processes),1)

    def test_exited_leader_with_live_group_is_never_command_success(self):
        r=self.runner(Ops({'lingering':True}))
        with self.assertRaises(RuntimeError):r.command('descendant',['synthetic'],30)
        row=r.report['commands'][0]
        self.assertIn('Leader exited but process group remains',row['error'])
        self.assertFalse(row['process_observations']['command.group_probe']['result'])
        self.assertTrue(row['stop']['leader_reaped'])
        self.assertFalse(row['stop']['group_absent'])
        self.assertIn('Reaped leader', row['stop_error'])
        self.assertEqual(r.ops.signals, [])
        self.assertTrue(r.active)
        with self.assertRaisesRegex(RuntimeError, 'ownership unresolved'):
            r.command('next', ['synthetic'], 30)

    def test_many_polls_keep_fixed_diagnostics_and_existing_save_count(self):
        r=self.runner(Ops({'delay':25}))
        with patch.object(r,'save',wraps=r.save) as save:r.command('slow',['synthetic'],60)
        row=r.report['commands'][0];obs=row['process_observations'];p=r.ops.processes[0]
        self.assertGreater(p.poll_calls,1000)
        self.assertEqual(p.poll_calls,sum(v['calls'] for k,v in obs.items() if k.endswith('.poll')))
        self.assertEqual(p.probe_calls,sum(v['calls'] for k,v in obs.items() if k.endswith('.group_probe')))
        self.assertLessEqual(len(obs),6)
        self.assertLess(len(json.dumps(obs)),3000)
        self.assertEqual(save.call_count,3)
        self.assertFalse(r.ops.signals)

    def test_setup_proves_files_absent_before_boot_writers_start(self):
        r,provider=self.files_runner()
        # An unbooted device may not have populated its group containers yet.
        provider.rmdir();provider.parent.rmdir();provider.parent.parent.rmdir()
        owned=r.owned;r.owned=None;r.recovered=False
        calls=[]
        def sim(label,*args,cap=30):
            calls.append(label)
            if label=='runtime-inventory':
                return json.dumps({'runtimes':[{'identifier':r.plan['runtime'],'isAvailable':True,
                    'supportedArchitectures':[r.host['machine']],
                    'supportedDeviceTypes':[{'identifier':r.plan['device_type']}]}]})
            if label=='baseline-inventory':return json.dumps({'devices':{r.plan['runtime']:[]}})
            if label=='create':return owned
            if label=='created-inventory':
                return json.dumps({'devices':{r.plan['runtime']:[{'udid':owned,
                    'name':r.intent['name'],'deviceTypeIdentifier':r.intent['type']}]}})
            if label=='boot':
                self.assertTrue(r.report.get('files_ui_baseline',{}).get('absent'),
                    'The absence proof must finish before boot starts changing AppGroup')
                self.assertNotIn('data/Containers/Shared/AppGroup',r.report['files_ui_baseline']['anchors'])
                # System apps can add unrelated containers during their first boot.
                provider.mkdir(parents=True)
                (provider.parent.parent/'30000000-0000-0000-0000-000000000003').mkdir()
                return ''
            if label=='boot-ready':return ''
            self.fail('Unexpected setup command: '+label)
        with patch.object(r,'source'),patch.object(r,'sim',side_effect=sim):
            hosted.core.Recovery.setup(r)
        self.assertEqual(calls,['runtime-inventory','baseline-inventory','create','created-inventory','boot','boot-ready'])
        self.assertEqual(r.report['files_discovery']['baseline']['passes'],1)
        self.assertEqual((r.limit,r.final),(1380,1500));self.assertEqual(r.ops.processes,[])
        r.report['phase_passed']={'prepare':True};r.create_owned_files_fixture()
        self.assertTrue(r.report['files_folder']['initially_empty'])

    def test_setup_absence_failure_does_not_boot_the_device(self):
        r,provider=self.files_runner()
        (provider/r.folder_name).mkdir()
        owned=r.owned;r.owned=None;r.recovered=False
        calls=[]
        def sim(label,*args,cap=30):
            calls.append(label)
            if label=='runtime-inventory':
                return json.dumps({'runtimes':[{'identifier':r.plan['runtime'],'isAvailable':True,
                    'supportedArchitectures':[r.host['machine']],
                    'supportedDeviceTypes':[{'identifier':r.plan['device_type']}]}]})
            if label=='baseline-inventory':return json.dumps({'devices':{r.plan['runtime']:[]}})
            if label=='create':return owned
            if label=='created-inventory':
                return json.dumps({'devices':{r.plan['runtime']:[{'udid':owned,
                    'name':r.intent['name'],'deviceTypeIdentifier':r.intent['type']}]}})
            return ''
        with patch.object(r,'source'),patch.object(r,'sim',side_effect=sim):
            with self.assertRaisesRegex(RuntimeError,'already exists'):hosted.core.Recovery.setup(r)
        self.assertNotIn('boot',calls);self.assertNotIn('boot-ready',calls)
        self.assertNotIn('files_ui_baseline',r.report);self.assertEqual(r.ops.processes,[])

    def prepared_files_runner(self):
        r,provider=self.files_runner()
        r.prepare_files_ui_baseline()
        r.report['phase_passed']={'prepare':True}
        return r,provider

    def test_owned_fixture_requires_real_prepare_before_any_lookup_or_mkdir(self):
        r,provider=self.files_runner();r.prepare_files_ui_baseline()
        with self.assertRaisesRegex(RuntimeError,'did not pass'):r.create_owned_files_fixture()
        self.assertFalse((provider/r.folder_name).exists());self.assertEqual(r.ops.processes,[])
        r.report['phase_passed']={'prepare':True};r.unknown_spawn=True
        with self.assertRaisesRegex(RuntimeError,'ownership unresolved'):r.create_owned_files_fixture()
        self.assertFalse((provider/r.folder_name).exists());self.assertEqual(r.ops.processes,[])

    def test_owned_fixture_integrates_exclusive_create_and_independent_empty_proof(self):
        r,provider=self.prepared_files_runner();r.create_owned_files_fixture()
        self.assertEqual(r.folder,provider/r.folder_name)
        self.assertEqual(list(r.folder.iterdir()),[])
        self.assertEqual(r.folder.stat().st_mode & 0o777,0o700)
        self.assertTrue(r.report['files_folder']['fixture_verified'])
        self.assertEqual(r.report['files_fixture_creation']['identity'],hosted.core.identity_of(r.folder))
        self.assertEqual(r.report['files_folder']['empty_boundary'],'after prepare case, before export case')
        self.assertEqual([x['id'] for x in r.report['commands']],['files-group'])
        self.assertEqual((r.limit,r.final),(1380,1500))
        with self.assertRaisesRegex(RuntimeError,'already initialized'):r.create_owned_files_fixture()

    def test_owned_fixture_never_adopts_existing_leaf_or_lookup_race(self):
        r,provider=self.prepared_files_runner();folder=provider/r.folder_name;folder.mkdir()
        with self.assertRaisesRegex(RuntimeError,'already exists'):r.create_owned_files_fixture()
        self.assertEqual(r.ops.processes,[]);folder.rmdir()
        original=r.wait_files_provider
        def race(*args):
            result=original(*args);folder.mkdir();return result
        with patch.object(r,'wait_files_provider',side_effect=race):
            with self.assertRaises(FileExistsError):r.create_owned_files_fixture()
        self.assertNotIn('files_fixture_creation',r.report)
        self.assertIsNone(r.folder);self.assertEqual(list(folder.iterdir()),[])

    def test_owned_fixture_binding_requires_exclusive_creation_evidence(self):
        r,provider=self.prepared_files_runner();(provider/r.folder_name).mkdir()
        with self.assertRaisesRegex(RuntimeError,'exclusive fixture creation proof'):r.bind_created_empty_folder()
        self.assertIsNone(r.folder)

    def test_owned_fixture_rejects_replacement_after_create_without_adopting(self):
        r,provider=self.prepared_files_runner();r.setup_files()
        expected=r.report['files_fixture_creation']['identity']
        r.folder.rename(provider/'retained-original');r.folder.mkdir()
        with self.assertRaisesRegex(RuntimeError,'fixture identity changed'):r.bind_created_empty_folder()
        self.assertEqual(r.report['files_fixture_creation']['identity'],expected)
        self.assertNotIn('fixture_verified',r.report['files_folder'])

    def test_owned_fixture_refuses_nonempty_before_any_export(self):
        r,provider=self.prepared_files_runner();r.setup_files()
        (r.folder/'Documents.tripbackup').write_bytes(b'not accepted')
        with self.assertRaisesRegex(RuntimeError,'was not empty'):r.bind_created_empty_folder()
        self.assertNotIn('fixture_verified',r.report['files_folder'])
        with self.assertRaisesRegex(RuntimeError,'verification missing'):
            hosted.core.Recovery.run_phase(r,'export')
        self.assertEqual(len(r.ops.processes),1)

    def test_owned_fixture_refuses_duplicate_or_linked_destinations(self):
        r,provider=self.prepared_files_runner();r.setup_files()
        other=provider.parent.parent/'30000000-0000-0000-0000-000000000003'/'File Provider Storage'
        other.mkdir(parents=True);(other/r.folder_name).mkdir()
        with self.assertRaisesRegex(RuntimeError,'Ambiguous'):r.bind_created_empty_folder()
        (other/r.folder_name).rmdir();other.rmdir();other.parent.rmdir()
        r.folder.rmdir();r.folder.symlink_to(provider,target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError,'Unresolved/symlink'):r.bind_created_empty_folder()
        self.assertNotIn('fixture_verified',r.report['files_folder'])

    def test_owned_fixture_preserves_deadline_and_permission_failures(self):
        r,provider=self.prepared_files_runner();r.setup_files()
        with patch.object(hosted.core.os,'scandir',side_effect=PermissionError(errno.EACCES,'denied')):
            with self.assertRaises(PermissionError):r.bind_created_empty_folder()
        original=hosted.core.os.scandir
        def slow(path):
            result=original(path);r.ops.t+=5.1;return result
        with patch.object(hosted.core.os,'scandir',side_effect=slow):
            with self.assertRaisesRegex(RuntimeError,'deadline'):r.bind_created_empty_folder()
        self.assertNotIn('fixture_verified',r.report['files_folder'])
        self.assertEqual((r.limit,r.final),(1380,1500))

    def test_owned_fixture_detects_baseline_ancestor_replacement_before_mkdir(self):
        r,provider=self.prepared_files_runner()
        groups=provider.parent.parent;groups.rename(groups.with_name('OldAppGroup'))
        new=groups/provider.parent.name/'File Provider Storage';new.mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError,'baseline ancestor changed'):r.create_owned_files_fixture()
        self.assertFalse((new/r.folder_name).exists());self.assertEqual(r.ops.processes,[])

    def test_owned_fixture_rechecks_baseline_after_group_lookup_before_mkdir(self):
        r,provider=self.prepared_files_runner()
        original=r.wait_files_provider
        def replace_ancestor(*args):
            result=original(*args)
            shared=provider.parent.parent.parent
            previous=shared.with_name('OldShared')
            shared.rename(previous);shared.mkdir()
            (previous/'AppGroup').rename(shared/'AppGroup')
            return result
        with patch.object(r,'wait_files_provider',side_effect=replace_ancestor):
            with self.assertRaisesRegex(RuntimeError,'baseline ancestor changed before mkdir'):
                r.create_owned_files_fixture()
        self.assertFalse((provider/r.folder_name).exists())
        self.assertNotIn('files_fixture_creation',r.report)

    def test_prepare_failure_prevents_fixture_and_export_in_real_work_sequence(self):
        r,provider=self.files_runner()
        with patch.object(r,'setup'),patch.object(r,'run_phase',side_effect=RuntimeError('native prepare failed')) as phase, \
             patch.object(r,'create_owned_files_fixture') as create,patch.object(r,'take_snapshot') as snapshot:
            with self.assertRaisesRegex(RuntimeError,'native prepare failed'):hosted.core.Recovery.work(r)
        phase.assert_called_once_with('prepare');create.assert_not_called();snapshot.assert_not_called()
        self.assertFalse((provider/r.folder_name).exists())

    def test_owned_fixture_retains_original_global_deadline(self):
        r,provider=self.prepared_files_runner();r.setup_files();r.ops.t=1379.9
        original=hosted.core.os.scandir
        def delayed(path):
            result=original(path);r.ops.t+=.2;return result
        with patch.object(hosted.core.os,'scandir',side_effect=delayed):
            with self.assertRaisesRegex(RuntimeError,'deadline'):r.bind_created_empty_folder()
        self.assertNotIn('fixture_verified',r.report['files_folder'])
        self.assertEqual((r.limit,r.final),(1380,1500))

    def changed_files_inventory(self, groups, action):
        original=hosted.core.os.scandir
        calls=[]
        @contextlib.contextmanager
        def scan(path):
            with original(path) as entries:
                yield entries
            if path==groups:
                calls.append(path)
                action(len(calls))
        return scan,calls

    def test_ui_baseline_timestamp_change_discards_then_completes_fresh_pass(self):
        r,provider=self.files_runner();groups=provider.parent.parent
        new_group=groups/'30000000-0000-0000-0000-000000000003'
        def change(n):
            if n==1:new_group.mkdir()
        scan,calls=self.changed_files_inventory(groups,change)
        with patch.object(hosted.core.os,'scandir',side_effect=scan):r.prepare_files_ui_baseline()
        obs=r.report['files_discovery']['baseline']
        self.assertEqual((obs['status'],obs['passes'],obs['restarts'],obs['entries']),('complete',2,1,3))
        self.assertEqual(obs['work_deadline'],5)
        self.assertTrue(r.report['files_ui_baseline']['absent']);self.assertEqual(len(calls),2)
        self.assertEqual(r.ops.processes,[]);self.assertEqual((r.limit,r.final),(1380,1500))

    def test_ui_baseline_timestamp_change_repeated_is_failure_without_partial_baseline(self):
        r,provider=self.files_runner();groups=provider.parent.parent
        def change(n):
            metadata=groups.stat();os.utime(groups,ns=(metadata.st_atime_ns,metadata.st_mtime_ns+1000000))
        scan,calls=self.changed_files_inventory(groups,change)
        with patch.object(hosted.core.os,'scandir',side_effect=scan):
            with self.assertRaisesRegex(RuntimeError,'inventory changed'):r.prepare_files_ui_baseline()
        self.assertEqual(len(calls),2);self.assertNotIn('files_ui_baseline',r.report)
        self.assertEqual(r.report['files_discovery']['baseline']['status'],'failed')

    def test_ui_baseline_restart_shares_scan_global_deadline_and_encounter_cap(self):
        for start,delay,cap,error in [(0,5.1,100000,'deadline'),(1379.9,.2,100000,'deadline'),(0,0,2,'entry cap')]:
            with self.subTest(start=start,cap=cap):
                # Independent fixtures retain exact first-pass and second-pass counts.
                with tempfile.TemporaryDirectory() as temporary:
                    old_root=self.root;self.root=Path(temporary).resolve()
                    try:
                        r,provider=self.files_runner();groups=provider.parent.parent;r.ops.t=start
                        def change(n):
                            if n==1:(groups/'30000000-0000-0000-0000-000000000003').mkdir()
                            else:r.ops.t+=delay
                        scan,calls=self.changed_files_inventory(groups,change)
                        with patch.dict(hosted.core.CAPS,scan_entries=cap),patch.object(hosted.core.os,'scandir',side_effect=scan):
                            with self.assertRaisesRegex(RuntimeError,error):r.prepare_files_ui_baseline()
                        obs=r.report['files_discovery']['baseline']
                        self.assertEqual(obs['work_deadline'],min(1380,start+5))
                        self.assertEqual(obs['status'],'failed');self.assertLessEqual(obs['entries'],cap)
                        self.assertNotIn('files_ui_baseline',r.report);self.assertEqual((r.limit,r.final),(1380,1500))
                    finally:self.root=old_root

    def test_ui_baseline_changed_inventory_cannot_forget_seen_owned_folder(self):
        r,provider=self.files_runner();groups=provider.parent.parent;folder=provider/r.folder_name;folder.mkdir()
        original=hosted.core.identity_of;seen=[False]
        def identity(path):
            value=original(path)
            if path==folder:seen[0]=True
            elif seen[0] and path==provider:
                folder.rmdir();(groups/'30000000-0000-0000-0000-000000000003').mkdir();seen[0]=False
            return value
        with patch.object(hosted.core,'identity_of',side_effect=identity):
            with self.assertRaisesRegex(RuntimeError,'already exists'):r.prepare_files_ui_baseline()
        self.assertFalse(folder.exists());self.assertEqual(r.report['files_discovery']['baseline']['passes'],1)
        self.assertNotIn('files_ui_baseline',r.report)

    def test_ui_baseline_restart_finds_owned_folder_in_new_group(self):
        r,provider=self.files_runner();groups=provider.parent.parent
        def change(n):
            if n==1:(groups/'30000000-0000-0000-0000-000000000003'/'File Provider Storage'/r.folder_name).mkdir(parents=True)
        scan,calls=self.changed_files_inventory(groups,change)
        with patch.object(hosted.core.os,'scandir',side_effect=scan):
            with self.assertRaisesRegex(RuntimeError,'already exists'):r.prepare_files_ui_baseline()
        self.assertEqual(len(calls),2);self.assertNotIn('files_ui_baseline',r.report)

    def test_ui_baseline_root_replacement_never_restarts(self):
        r,provider=self.files_runner();groups=provider.parent.parent
        def replace(n):
            groups.rename(groups.with_name('OldAppGroup'))
            (groups/provider.parent.name/'File Provider Storage').mkdir(parents=True)
        scan,calls=self.changed_files_inventory(groups,replace)
        with patch.object(hosted.core.os,'scandir',side_effect=scan):
            with self.assertRaisesRegex(RuntimeError,'root identity changed'):r.prepare_files_ui_baseline()
        self.assertEqual(len(calls),1);self.assertEqual(r.report['files_discovery']['baseline']['restarts'],0)
        self.assertNotIn('files_ui_baseline',r.report)

    def test_ui_baseline_link_permission_type_errors_never_restart(self):
        r,provider=self.files_runner();groups=provider.parent.parent
        with patch.object(hosted.core.os,'scandir',side_effect=PermissionError(errno.EACCES,'denied')) as scan:
            with self.assertRaises(PermissionError):r.prepare_files_ui_baseline()
        self.assertEqual(scan.call_count,1);self.assertEqual(r.report['files_discovery']['baseline']['restarts'],0)
        for kind in ['file','link']:
            with self.subTest(kind=kind):
                r.report['attempts']={};bad=groups/'30000000-0000-0000-0000-000000000003'
                if kind=='file':bad.write_text('unexpected')
                else:bad.symlink_to(provider,target_is_directory=True)
                try:
                    with self.assertRaisesRegex(RuntimeError,'entry type'):r.prepare_files_ui_baseline()
                    self.assertEqual(r.report['files_discovery']['baseline']['passes'],1)
                    self.assertEqual(r.report['files_discovery']['baseline']['restarts'],0)
                    self.assertNotIn('files_ui_baseline',r.report)
                finally:bad.unlink()

    def test_ui_baseline_ancestor_replacement_between_passes_never_succeeds(self):
        r,provider=self.files_runner();groups=provider.parent.parent
        original=hosted.core.identity_of;calls=[0]
        def identity(path):
            value=original(path)
            if path==groups:
                calls[0]+=1
                if calls[0]==2:
                    shared=groups.parent;shared.rename(shared.with_name('OldShared'))
                    (groups/provider.parent.name/'File Provider Storage').mkdir(parents=True)
            return value
        def change(n):
            if n==1:(groups/'30000000-0000-0000-0000-000000000003').mkdir()
        scan,_=self.changed_files_inventory(groups,change)
        with patch.object(hosted.core.os,'scandir',side_effect=scan),patch.object(hosted.core,'identity_of',side_effect=identity):
            with self.assertRaisesRegex(RuntimeError,'ancestor changed'):r.prepare_files_ui_baseline()
        self.assertNotIn('files_ui_baseline',r.report)

    def test_ui_created_folder_discovery_remains_strict_single_pass(self):
        r,provider=self.files_runner();r.prepare_files_ui_baseline();r.report['phase_passed']={'prepare':True}
        r.setup_files();groups=provider.parent.parent
        scan,calls=self.changed_files_inventory(groups,lambda n:(groups/'30000000-0000-0000-0000-000000000003').mkdir())
        with patch.object(hosted.core.os,'scandir',side_effect=scan):
            with self.assertRaisesRegex(RuntimeError,'inventory changed'):r.bind_created_empty_folder()
        self.assertEqual(len(calls),1);self.assertNotIn('fixture_verified',r.report['files_folder'])
        self.assertEqual(r.report['files_discovery']['created_folder']['restarts'],0)

    def test_ui_prepare_actual_command_records_shared_remaining_budget(self):
        r,provider=self.files_runner();r.prepare_files_ui_baseline()
        r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer'
        r.ops.plans=[{'delay':35}];r.ops.t=155.9
        def read(phase,path):r.report.setdefault('phase_passed',{})[phase]=True
        with patch.object(r,'preserve_result',return_value=r.out/'copy.xcresult'), \
             patch.object(r,'read_result',side_effect=read),patch.object(r,'app_state') as state:
            self.assertIsNone(hosted.core.Recovery.run_phase(r,'prepare'))
        state.assert_not_called();self.assertEqual(len(r.ops.processes),1)
        row=r.report['commands'][-1];budget=r.report['phase_budget']['prepare']
        self.assertEqual(row['requested_cap_seconds'],780)
        self.assertAlmostEqual(row['work_deadline'],927.9)
        self.assertEqual(budget['requested_command_cap_seconds'],row['requested_cap_seconds'])
        self.assertAlmostEqual(budget['command_deadline_ceiling_elapsed'],row['command_deadline'])
        self.assertEqual(row['stop_reserve_seconds'],8)
        self.assertEqual(budget['original_work_deadline_elapsed'],1380)
        self.assertEqual(budget['selected_case_max_seconds'],180)
        self.assertAlmostEqual(budget['remaining_work_before_seconds'],1224.1)
        self.assertLess(budget['remaining_work_after_command_seconds'],1190)
        self.assertEqual((r.limit,r.final),(1380,1500))
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])

    def test_ui_prepare_actual_command_clips_to_original_work_and_stop_reserve(self):
        r,provider=self.files_runner();r.prepare_files_ui_baseline()
        r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer'
        r.ops.plans=[{'delay':35}];r.ops.t=1360
        with patch.object(r,'failure_evidence'),patch.object(r,'preserve_result') as preserve:
            with self.assertRaisesRegex(RuntimeError,'phase-prepare failed'):
                hosted.core.Recovery.run_phase(r,'prepare')
        preserve.assert_not_called();row=r.report['commands'][-1]
        self.assertEqual(row['error'],"RuntimeError('Command timeout')")
        self.assertEqual(row['command_deadline'],1380);self.assertEqual(row['work_deadline'],1372)
        self.assertEqual(row['requested_cap_seconds'],780)
        self.assertEqual(r.report['phase_budget']['prepare']['command_deadline_ceiling_elapsed'],1380)
        self.assertEqual((r.limit,r.final),(1380,1500))
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertNotIn('prepare',r.report.get('phase_passed',{}))
        self.assertEqual(len(r.ops.processes),1)

    def test_ui_prepare_late_startup_and_full_case_fit_without_second_attempt(self):
        r,provider=self.files_runner();r.prepare_files_ui_baseline()
        r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer'
        r.ops.t=125.42;r.ops.plans=[{'delay':700}]
        original_env,original_cwd=r.ops.env,r.ops.cwd
        def read(phase,path):r.report.setdefault('phase_passed',{})[phase]=True
        with patch.object(r,'preserve_result',return_value=r.out/'copy.xcresult') as preserve, \
             patch.object(r,'read_result',side_effect=read) as result:
            self.assertIsNone(hosted.core.Recovery.run_phase(r,'prepare'))
            with self.assertRaisesRegex(RuntimeError,'One-shot action already attempted'):
                hosted.core.Recovery.run_phase(r,'prepare')
        preserve.assert_called_once_with('prepare')
        result.assert_called_once_with('prepare',r.out/'copy.xcresult')
        row=r.report['commands'][-1];budget=r.report['phase_budget']['prepare']
        self.assertGreaterEqual(row['finish']-row['start'],700)
        self.assertEqual(row['requested_cap_seconds'],780)
        self.assertAlmostEqual(row['work_deadline'],897.42)
        self.assertAlmostEqual(row['command_deadline'],905.42)
        self.assertEqual(budget['requested_command_cap_seconds'],row['requested_cap_seconds'])
        self.assertAlmostEqual(budget['command_deadline_ceiling_elapsed'],row['command_deadline'])
        self.assertEqual(budget['selected_case_max_seconds'],180)
        self.assertTrue(r.report['phase_passed']['prepare'])
        self.assertEqual(len(r.ops.processes),1)
        self.assertEqual(r.report['attempts']['phase-prepare'],1)
        self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
        self.assertIs(r.ops.env,original_env);self.assertIs(r.ops.cwd,original_cwd)
        self.assertEqual((r.limit,r.final),(1380,1500))

    def test_ui_prepare_stop_reserve_only_starts_no_process(self):
        r,provider=self.files_runner();r.prepare_files_ui_baseline()
        r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer'
        r.ops.t=1372;original_env,original_cwd=r.ops.env,r.ops.cwd
        with patch.object(r,'failure_evidence'),patch.object(r,'preserve_result') as preserve:
            with self.assertRaisesRegex(RuntimeError,'Insufficient command/stop budget'):
                hosted.core.Recovery.run_phase(r,'prepare')
        preserve.assert_not_called();self.assertEqual(r.ops.processes,[])
        self.assertNotIn('prepare',r.report.get('phase_passed',{}))
        self.assertIs(r.ops.env,original_env);self.assertIs(r.ops.cwd,original_cwd)
        self.assertEqual((r.limit,r.final),(1380,1500))

    def test_ui_export_restore_actual_commands_keep600_and_case300(self):
        r=self.runner();r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer'
        r.owned='10000000-0000-0000-0000-000000000001'
        r.report['phase_passed']={'prepare':True};r.report['files_folder']={'fixture_verified':True}
        r.ops.plans=[{'delay':1},{'delay':1}];r.ops.t=100
        with patch.object(r,'verify_folder'),patch.object(r,'authorize_restore') as authorize, \
             patch.object(r,'preserve_result',return_value=r.out/'copy.xcresult'), \
             patch.object(r,'read_result'),patch.object(r,'app_state',return_value='validated library'):
            for phase in ['export','restore']:
                self.assertEqual(hosted.core.Recovery.run_phase(r,phase),'validated library')
                row=r.report['commands'][-1];budget=r.report['phase_budget'][phase]
                self.assertEqual(row['requested_cap_seconds'],600)
                self.assertAlmostEqual(row['command_deadline']-row['start'],600)
                self.assertAlmostEqual(row['work_deadline']-row['start'],592)
                self.assertEqual(budget['requested_command_cap_seconds'],600)
                self.assertEqual(budget['selected_case_max_seconds'],300)
                self.assertAlmostEqual(budget['command_deadline_ceiling_elapsed'],row['command_deadline'])
                self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
        authorize.assert_called_once_with();self.assertEqual(len(r.ops.processes),2)
        self.assertEqual((r.limit,r.final),(1380,1500))

    def native_prepared_files_runner(self):
        r,provider=self.files_runner()
        r.prepare_files_ui_baseline()
        r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer'
        r.ops.plans=[{'delay':.1}]
        # Model the native writer creating its leaf while the phase is active.
        r.ops.on_spawn=lambda argv:(provider/r.folder_name).mkdir(mode=0o700)
        def read(phase,path):r.report.setdefault('phase_passed',{})[phase]=True
        with patch.object(r,'preserve_result',return_value=r.out/'copy.xcresult'), \
             patch.object(r,'read_result',side_effect=read):
            hosted.core.Recovery.run_phase(r,'prepare')
        r.ops.on_spawn=None
        return r,provider

    def test_native_fixture_adopts_empty_ui_leaf_without_host_write_or_command(self):
        r,provider=self.native_prepared_files_runner()
        before=len(r.report['commands'])
        with patch.object(hosted.core.os,'mkdir',side_effect=AssertionError('host mkdir')), \
             patch.object(r,'setup_files',side_effect=AssertionError('host fixture route')):
            r.adopt_native_files_fixture()
        self.assertEqual(r.folder,provider/r.folder_name)
        self.assertEqual(r.folder_id,hosted.core.identity_of(r.folder))
        self.assertEqual(list(r.folder.iterdir()),[])
        self.assertTrue(r.report['files_folder']['fixture_verified'])
        self.assertEqual(r.report['files_folder']['creation'],
                         'native Files New Folder during prepare; host adopted after fixture stopped')
        self.assertNotIn('files_fixture_creation',r.report)
        self.assertEqual(len(r.report['commands']),before)
        self.assertEqual(r.report['attempts']['native-files-adopt'],1)
        self.assertEqual((r.limit,r.final),(1380,1500))
        with self.assertRaisesRegex(RuntimeError,'already initialized'):r.adopt_native_files_fixture()

    def test_native_fixture_requires_exact_intent_success_and_closed_writer(self):
        r,provider=self.native_prepared_files_runner()
        original=copy.deepcopy(r.report)
        for fault in ['missing_intent','wrong_folder','wrong_phase','missing_pass','active','unknown',
                      'missing_command','duplicate_command','nonzero','failed','unreaped','group_live','pipe_error','log_error']:
            with self.subTest(fault=fault):
                r.report=copy.deepcopy(original);r.active={};r.unknown_spawn=False
                if fault=='missing_intent':r.report.pop('native_files_preparation')
                elif fault=='wrong_folder':r.report['native_files_preparation']['folder_name']='other'
                elif fault=='wrong_phase':r.report['native_files_preparation']['phase']='export'
                elif fault=='missing_pass':r.report['phase_passed']={}
                elif fault=='active':r.active={999:object()}
                elif fault=='unknown':r.unknown_spawn=True
                elif fault=='missing_command':r.report['commands']=[]
                elif fault=='duplicate_command':r.report['commands']*=2
                elif fault=='nonzero':r.report['commands'][0]['returncode']=1
                elif fault=='failed':r.report['commands'][0]['outcome']='failed'
                elif fault=='unreaped':r.report['commands'][0]['stop']['leader_reaped']=False
                elif fault=='group_live':r.report['commands'][0]['stop']['group_absent']=False
                elif fault=='pipe_error':r.report['commands'][0]['close_error']='synthetic'
                elif fault=='log_error':r.report['commands'][0]['log_close_errors']=['synthetic']
                with patch.object(r,'discover_ui_files_folder',side_effect=AssertionError('premature lookup')):
                    with self.assertRaises(RuntimeError):r.adopt_native_files_fixture()
                self.assertIsNone(r.folder)
        r.active={};r.unknown_spawn=False

    def test_native_fixture_rejects_missing_nonempty_duplicate_and_symlink_leaves(self):
        base=self.root
        for fault in ['missing','nonempty','duplicate','symlink']:
            with self.subTest(fault=fault):
                self.root=base/fault;self.root.mkdir()
                r,provider=self.native_prepared_files_runner();folder=provider/r.folder_name
                if fault=='missing':folder.rmdir()
                elif fault=='nonempty':(folder/'unexpected').write_bytes(b'not a fixture')
                elif fault=='duplicate':
                    other=provider.parent.parent/'30000000-0000-0000-0000-000000000003'/'File Provider Storage'
                    other.mkdir(parents=True);(other/r.folder_name).mkdir()
                else:folder.rmdir();folder.symlink_to(provider,target_is_directory=True)
                with self.assertRaises((RuntimeError,OSError)):r.adopt_native_files_fixture()
                self.assertIsNone(r.folder);self.assertNotIn('fixture_verified',r.report.get('files_folder',{}))
                self.assertEqual(r.report['attempts']['native-files-adopt'],1)
                with self.assertRaisesRegex(RuntimeError,'One-shot'):r.adopt_native_files_fixture()
        self.root=base

    def test_native_fixture_rejects_baseline_and_opened_leaf_identity_changes(self):
        base=self.root
        for fault in ['baseline','leaf_open']:
            with self.subTest(fault=fault):
                self.root=base/fault;self.root.mkdir()
                r,provider=self.native_prepared_files_runner();folder=provider/r.folder_name
                if fault=='baseline':
                    groups=provider.parent.parent;groups.rename(groups.with_name('OldAppGroup'))
                    (groups/provider.parent.name/'File Provider Storage'/r.folder_name).mkdir(parents=True)
                    with self.assertRaisesRegex(RuntimeError,'baseline ancestor changed'):r.adopt_native_files_fixture()
                else:
                    original=hosted.core.os.open;changed=[]
                    def opened(path,*args,**kwargs):
                        if path==folder and not changed:
                            folder.rename(provider/'retained-ui-leaf');folder.mkdir();changed.append(True)
                        return original(path,*args,**kwargs)
                    with patch.object(hosted.core.os,'open',side_effect=opened):
                        with self.assertRaisesRegex(RuntimeError,'directory changed'):r.adopt_native_files_fixture()
                    self.assertTrue(changed)
                self.assertIsNone(r.folder)
        self.root=base

    def test_native_fixture_preserves_permission_and_original_scan_deadlines(self):
        base=self.root
        for fault in ['permission','scan_time','global_time']:
            with self.subTest(fault=fault):
                self.root=base/fault;self.root.mkdir();r,provider=self.native_prepared_files_runner()
                original=hosted.core.os.scandir
                def scanned(path):
                    if fault=='permission':raise PermissionError('denied')
                    result=original(path);r.ops.t+=5.1 if fault=='scan_time' else .2;return result
                if fault=='global_time':r.ops.t=1379.9
                with patch.object(hosted.core.os,'scandir',side_effect=scanned):
                    with self.assertRaises((RuntimeError,PermissionError)):r.adopt_native_files_fixture()
                self.assertIsNone(r.folder);self.assertEqual((r.limit,r.final),(1380,1500))
                self.assertEqual(r.report['attempts']['native-files-adopt'],1)
        self.root=base

    def test_snapshot_pin_reads_valid_receipt_larger_than_one_megabyte(self):
        r,provider=self.files_runner()
        r.report['padding']='x'*(2*hosted.core.MIB)
        pin='a'*64
        with patch.object(r,'comparator',return_value={'stage':'snapshot','manifest_sha256':pin}), \
             patch.object(r,'snapshot_valid'):
            r.take_snapshot('library')
        self.assertEqual(r.before_pin,pin)
        self.assertGreater((r.out/'receipt.json').stat().st_size,hosted.core.MIB)

    def test_native_create_flag_is_prepare_only_and_restores_inherited_environment(self):
        r,provider=self.files_runner();r.prepare_files_ui_baseline()
        r.host['developer_dir']='/Applications/Controlled.app/Contents/Developer'
        r.ops.env['TEST_RUNNER_TRIPDOCKET_RECOVERY_CREATE_FOLDER']='untrusted-inherited'
        original=r.ops.env;r.report['phase_passed']={'prepare':True};r.report['files_folder']={'fixture_verified':True}
        observed=[]
        def command(label,argv,cap):
            observed.append((label,r.ops.env.get('TEST_RUNNER_TRIPDOCKET_RECOVERY_CREATE_FOLDER'),cap))
        with patch.object(r,'command',side_effect=command),patch.object(r,'verify_folder'), \
             patch.object(r,'authorize_restore'),patch.object(r,'preserve_result',return_value=r.out/'copy.xcresult'), \
             patch.object(r,'read_result'),patch.object(r,'app_state'):
            for phase in ['prepare','export','restore']:
                hosted.core.Recovery.run_phase(r,phase)
                self.assertIs(r.ops.env,original)
        self.assertEqual(observed,[('phase-prepare','1',780),('phase-export',None,600),('phase-restore',None,600)])
        self.assertEqual(original['TEST_RUNNER_TRIPDOCKET_RECOVERY_CREATE_FOLDER'],'untrusted-inherited')
        self.assertEqual(r.report['native_files_preparation'],
                         {'folder_name':r.folder_name,'phase':'prepare','request':'native_new_folder'})

    def test_native_fixture_work_orders_adoption_before_export_without_host_creation(self):
        r,provider=self.files_runner();calls=[]
        def phase(name):
            calls.append(name)
            if name=='export':raise RuntimeError('stop before unrelated snapshot work')
        with patch.object(r,'setup',side_effect=lambda:calls.append('setup')), \
             patch.object(r,'run_phase',side_effect=phase), \
             patch.object(r,'adopt_native_files_fixture',side_effect=lambda:calls.append('adopt')), \
             patch.object(r,'create_owned_files_fixture',side_effect=AssertionError('legacy host create')), \
             patch.object(r,'take_snapshot') as snapshot:
            with self.assertRaisesRegex(RuntimeError,'stop before unrelated'):hosted.core.Recovery.work(r)
        self.assertEqual(calls,['setup','prepare','adopt','export']);snapshot.assert_not_called()

    def files_runner(self, group=None):
        home=self.root/'home'
        owned='10000000-0000-0000-0000-000000000001'
        container=home/'Library/Developer/CoreSimulator/Devices'/owned/'data/Containers/Shared/AppGroup/20000000-0000-0000-0000-000000000002'
        provider=container/'File Provider Storage';provider.mkdir(parents=True)
        home_patch=patch.object(Path,'home',return_value=home)
        home_patch.start();self.addCleanup(home_patch.stop)
        lookup={'output':[('stdout',(hosted.core.GROUP+'\t'+str(container)+'\n').encode())],**(group or {})}
        r=self.runner(Ops(lookup))
        r.owned,r.recovered=owned,True
        return r,provider

    def test_files_group60_allows35seconds_and_reuses_original_lookup_work_deadline(self):
        r,provider=self.files_runner(group={'delay':35});r.setup_files()
        group=r.report['commands'][0]
        self.assertEqual(group['argv'],['/usr/bin/xcrun','simctl','get_app_container',r.owned,hosted.core.FILES_BUNDLE,'groups'])
        self.assertEqual(group['requested_cap_seconds'],60)
        self.assertAlmostEqual(group['work_deadline']-group['start'],52)
        self.assertAlmostEqual(group['command_deadline']-group['start'],60)
        self.assertEqual(r.report['files_provider_readiness']['work_deadline'],group['work_deadline'])
        self.assertEqual([x['requested_cap_seconds'] for x in r.report['commands']],[60])
        self.assertEqual(r.folder,provider/r.folder_name);self.assertEqual(len(r.ops.processes),1)
        self.assertEqual((r.limit,r.final),(1380,1500));self.assertFalse(r.active)

    def test_files_group60_times_out_at52_keeps_primary_and_stop_proofs(self):
        r,_=self.files_runner(group={'delay':52.5,'output':[]})
        with self.assertRaisesRegex(RuntimeError,'files-group failed'):r.setup_files()
        group=r.report['commands'][0]
        self.assertEqual(group['requested_cap_seconds'],60)
        self.assertAlmostEqual(group['work_deadline']-group['start'],52)
        self.assertEqual(group['stop_reserve_seconds'],8)
        self.assertLessEqual(group['finish'],group['command_deadline'])
        self.assertEqual(group['bytes']['stdout'],0)
        self.assertTrue(group['stop']['leader_reaped'] and group['stop']['group_absent'])
        self.assertEqual(r.report['files_setup_primary_error'],"RuntimeError('files-group failed')")
        self.assertEqual(r.report['files_setup_failure']['stage'],'group_lookup')
        self.assertNotIn('files_provider_readiness',r.report)
        self.assertNotIn('files_setup_terminate_error',r.report)
        self.assertEqual(len(r.ops.processes),1);self.assertIsNone(r.folder)

    def test_files_group60_clips_to_original_global_work_and_retains_cleanup(self):
        r,_=self.files_runner(group={'delay':30,'output':[]});r.ops.t=1350
        with self.assertRaisesRegex(RuntimeError,'files-group failed'):r.setup_files()
        group=r.report['commands'][0]
        self.assertEqual((group['requested_cap_seconds'],group['work_deadline'],group['command_deadline']),(60,1372,1380))
        self.assertTrue(group['stop']['leader_reaped'] and group['stop']['group_absent'])
        self.assertLessEqual(r.ops.t,1380);self.assertEqual((r.limit,r.final),(1380,1500))
        self.assertEqual(len(r.ops.processes),1);self.assertFalse(r.active)
        self.assertNotIn('files_provider_readiness',r.report)

    def test_files_group60_scope_is_exact_and_other_app_state_lookups_stay30(self):
        r=self.runner();r.owned='10000000-0000-0000-0000-000000000001'
        wrong=[('get_app_container','other',hosted.core.FILES_BUNDLE,'groups'),
               ('get_app_container',r.owned,hosted.core.BUNDLE,'groups'),
               ('get_app_container',r.owned,hosted.core.FILES_BUNDLE,'app'),
               ('launch',r.owned,hosted.core.FILES_BUNDLE)]
        for argv in wrong:
            with self.assertRaisesRegex(RuntimeError,'Unexpected Files group lookup'):r.sim('files-group',*argv)
        with self.assertRaisesRegex(RuntimeError,'Unexpected Files group lookup'):
            r.sim('files-group','get_app_container',r.owned,hosted.core.FILES_BUNDLE,'groups',cap=60)
        self.assertEqual(r.ops.processes,[])
        for label,kind in [('export-bundle','app'),('export-data','data'),('restore-bundle','app'),('restore-data','data')]:
            r.sim(label,'get_app_container',r.owned,hosted.core.BUNDLE,kind)
        self.assertEqual([x['requested_cap_seconds'] for x in r.report['commands']],[30]*4)
        r.ops.t=1372
        with self.assertRaisesRegex(RuntimeError,'Insufficient command/stop budget'):
            r.sim('files-group','get_app_container',r.owned,hosted.core.FILES_BUNDLE,'groups')
        self.assertEqual(len(r.ops.processes),4)

    def test_provider_readiness_observes_exact_leaf_without_relaunch_or_bootstrap(self):
        r,provider=self.files_runner(group={'delay':3})
        provider.rmdir()
        original_sleep=r.ops.sleep
        def appear(seconds):
            original_sleep(seconds)
            observation=r.report.get('files_provider_readiness')
            if observation and r.ops.now()>=observation['start']+.2 and not provider.exists():
                provider.mkdir()  # Model the provider, never production bootstrap.
        r.ops.sleep=appear
        r.setup_files()
        observation=r.report['files_provider_readiness']
        self.assertEqual(observation['status'],'ready')
        self.assertGreater(observation['absent_observations'],0)
        self.assertEqual(observation['work_deadline'],r.report['commands'][0]['work_deadline'])
        self.assertLess(observation['finish'],observation['work_deadline'])
        self.assertEqual([x['id'] for x in r.report['commands']],['files-group'])
        self.assertEqual([x['requested_cap_seconds'] for x in r.report['commands']],[60])
        self.assertEqual(r.folder,provider/r.folder_name)
        self.assertEqual((r.limit,r.final),(1380,1500))
        self.assertFalse(r.active)

    def test_provider_readiness_does_not_renew_lookup_work_deadline(self):
        r,provider=self.files_runner(group={'delay':51})
        provider.rmdir()
        with self.assertRaisesRegex(RuntimeError,'(?:provider readiness|work) deadline reached'):r.setup_files()
        observation=r.report['files_provider_readiness'];lookup=r.report['commands'][0]
        self.assertEqual(observation['work_deadline'],lookup['work_deadline'])
        self.assertLess(observation['finish']-observation['start'],1.1)
        self.assertEqual(observation['status'],'failed')
        self.assertEqual(observation['last_absence'],{'errno':errno.ENOENT,'filename':'File Provider Storage'})
        self.assertEqual(r.report['files_setup_failure']['stage'],'provider_readiness')
        self.assertFalse(provider.exists())
        self.assertEqual(len(r.ops.processes),1)
        self.assertEqual((r.limit,r.final),(1380,1500))
        self.assertLess(observation['probes'],25)

    def test_provider_readiness_global_clip_keeps_stop_and_cleanup_reserves(self):
        r,provider=self.files_runner();provider.rmdir();r.ops.t=1350
        with self.assertRaisesRegex(RuntimeError,'(?:provider readiness|work) deadline reached'):r.setup_files()
        observation=r.report['files_provider_readiness'];lookup=r.report['commands'][0]
        self.assertEqual((lookup['work_deadline'],lookup['command_deadline']),(1372,1380))
        self.assertEqual(observation['finish'],1372)
        self.assertEqual((r.limit,r.final),(1380,1500))
        self.assertEqual(len(r.ops.processes),1)
        self.assertNotIn('files_setup_terminate_error',r.report)
        self.assertFalse(r.active)
        self.assertLessEqual(observation['probes'],445)

    def test_provider_readiness_rejects_appearance_at_original_deadline(self):
        r,provider=self.files_runner(group={'delay':51});provider.rmdir()
        original_sleep=r.ops.sleep
        def too_late(seconds):
            original_sleep(seconds)
            observation=r.report.get('files_provider_readiness')
            if observation and r.ops.now()>=observation['work_deadline'] and not provider.exists():provider.mkdir()
        r.ops.sleep=too_late
        with self.assertRaisesRegex(RuntimeError,'(?:provider readiness|work) deadline reached'):r.setup_files()
        self.assertTrue(provider.exists());self.assertIsNone(r.folder)
        self.assertEqual(r.report['files_provider_readiness']['status'],'failed')
        self.assertEqual((r.limit,r.final),(1380,1500))

    def test_provider_readiness_rejects_symlink_without_wait(self):
        r,provider=self.files_runner();provider.rmdir()
        target=self.root/'alternate';target.mkdir();provider.symlink_to(target,target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError,'not a real directory'):r.setup_files()
        self.assertEqual(r.report['files_provider_readiness']['probes'],1)
        self.assertEqual(r.report['files_provider_readiness']['absent_observations'],0)
        self.assertFalse(list(target.iterdir()))
        self.assertEqual(len(r.ops.processes),1)

    def test_provider_readiness_permission_error_is_immediate_and_bounded(self):
        r,provider=self.files_runner();original_stat=hosted.core.os.stat
        def denied(path,*args,**kwargs):
            if path==provider.name and kwargs.get('dir_fd') is not None:
                raise PermissionError(errno.EACCES,'denied',provider.name)
            return original_stat(path,*args,**kwargs)
        with patch.object(hosted.core.os,'stat',side_effect=denied):
            with self.assertRaises(PermissionError):r.setup_files()
        diagnostic=r.report['files_setup_failure']
        self.assertEqual(diagnostic,{'stage':'provider_readiness','type':'PermissionError',
            'errno':errno.EACCES,'provider_leaf_filename':'File Provider Storage'})
        self.assertEqual(r.report['files_provider_readiness']['probes'],1)
        self.assertEqual(r.report['files_provider_readiness']['absent_observations'],0)
        self.assertEqual(len(r.ops.processes),1)

    def test_provider_readiness_rejects_group_replacement_during_absence(self):
        r,provider=self.files_runner();provider.rmdir();original_sleep=r.ops.sleep;replaced=[]
        def replace_group(seconds):
            original_sleep(seconds)
            if r.report.get('files_provider_readiness') and not replaced:
                group=provider.parent;group.rename(group.with_name('old-group'));group.mkdir();replaced.append(True)
        r.ops.sleep=replace_group
        with self.assertRaisesRegex(RuntimeError,'group changed while observing'):r.setup_files()
        self.assertEqual(r.report['files_provider_readiness']['probes'],1)
        self.assertIsNone(r.folder);self.assertEqual((r.limit,r.final),(1380,1500))
        self.assertEqual(len(r.ops.processes),1)

    def test_provider_readiness_does_not_rebind_disappeared_observed_leaf(self):
        r,provider=self.files_runner();original_open=hosted.core.os.open
        def vanished(path,*args,**kwargs):
            if path==provider.name and kwargs.get('dir_fd') is not None:provider.rmdir()
            return original_open(path,*args,**kwargs)
        with patch.object(hosted.core.os,'open',side_effect=vanished):
            with self.assertRaises(FileNotFoundError):r.setup_files()
        observation=r.report['files_provider_readiness']
        self.assertEqual((observation['probes'],observation['absent_observations']),(1,0))
        self.assertEqual(r.report['files_setup_failure']['provider_leaf_filename'],'File Provider Storage')
        self.assertIsNone(r.folder);self.assertEqual(len(r.ops.processes),1)

    def test_provider_readiness_expiry_during_open_closes_descriptors_and_restores_deadline(self):
        r,provider=self.files_runner();original_open=hosted.core.os.open;opened=[]
        def expire_after_open(path,*args,**kwargs):
            fd=original_open(path,*args,**kwargs)
            if path==provider.parent or (path==provider.name and kwargs.get('dir_fd') is not None):opened.append(fd)
            if path==provider.name and kwargs.get('dir_fd') is not None:
                r.ops.t=r.report['files_provider_readiness']['work_deadline']
            return fd
        with patch.object(hosted.core.os,'open',side_effect=expire_after_open):
            with self.assertRaisesRegex(RuntimeError,'(?:provider readiness|work) deadline reached'):r.setup_files()
        self.assertEqual(len(opened),2)
        for fd in opened:
            with self.assertRaises(OSError):os.fstat(fd)
        self.assertEqual((r.limit,r.final),(1380,1500));self.assertIsNone(r.folder)
        self.assertEqual(r.report['files_provider_readiness']['status'],'failed')
        self.assertEqual(len(r.ops.processes),1)

    def test_provider_readiness_expired_identity_cannot_start_later_filesystem_open(self):
        for kind in ('group','provider'):
            with self.subTest(kind=kind):
                r,provider=self.files_runner();original_identity=hosted.core.identity_of
                original_open=hosted.core.os.open;expired=[];late_opens=[]
                target=provider.parent if kind=='group' else provider
                def identity(path):
                    result=original_identity(path)
                    if path==target and r.report.get('files_provider_readiness') and not expired:
                        r.ops.t=r.report['files_provider_readiness']['work_deadline'];expired.append(True)
                    return result
                def opened(path,*args,**kwargs):
                    if expired and (path==provider.parent or path==provider.name):late_opens.append(str(path))
                    return original_open(path,*args,**kwargs)
                with patch.object(hosted.core,'identity_of',side_effect=identity),patch.object(hosted.core.os,'open',side_effect=opened):
                    with self.assertRaisesRegex(RuntimeError,'(?:provider readiness|work) deadline reached'):r.setup_files()
                self.assertTrue(expired);self.assertEqual(late_opens,[])
                self.assertEqual((r.limit,r.final),(1380,1500));self.assertIsNone(r.folder)
                self.assertEqual(len(r.ops.processes),1)
                self.tearDown();self.doCleanups();self.setUp()

    def test_provider_readiness_missing_group_fails_before_observation_with_relative_filename(self):
        r,provider=self.files_runner();provider.rmdir();provider.parent.rmdir()
        with self.assertRaises(FileNotFoundError):r.setup_files()
        diagnostic=r.report['files_setup_failure']
        self.assertEqual(diagnostic['stage'],'group_identity')
        self.assertEqual(diagnostic['errno'],errno.ENOENT)
        self.assertTrue(diagnostic['owned_relative_filename'].startswith('data/Containers/Shared/AppGroup/'))
        self.assertNotIn(str(self.root),json.dumps(diagnostic))
        self.assertNotIn('files_provider_readiness',r.report)
        self.assertEqual(len(r.ops.processes),1)


    def test_files_already_absent_is_not_generic_exit3_or_direct_sim_policy(self):
        r,_=self.files_runner()
        r.ops.plans=[{'exit':3,'output':[('stderr',FILES_ALREADY_ABSENT)]}]
        with self.assertRaisesRegex(RuntimeError,'files-terminate failed'):
            r.sim('files-terminate','terminate',r.owned,hosted.core.FILES_BUNDLE)
        self.assertNotIn('accepted_nonzero_exit',r.report['commands'][-1])
        r.ops.plans=[{'exit':3,'output':[('stderr',FILES_ALREADY_ABSENT)]}]
        with self.assertRaisesRegex(RuntimeError,'other failed'):
            r.command('other',['synthetic'],30)
        self.assertNotIn('accepted_nonzero_exit',r.report['commands'][-1])
        self.assertFalse(hosted.core.base.Smoke.accept_nonzero_exit(r,None,{},{}))


    def test_files_cancelled_before_lookup_creates_no_process(self):
        r,_=self.files_runner();r.interrupted=True
        with self.assertRaisesRegex(RuntimeError,'Interrupted'):r.setup_files()
        self.assertEqual(r.ops.processes,[])

    def test_files_cancelled_during_spawn_stops_group_without_later_spawn(self):
        r,_=self.files_runner();r.ops.on_spawn=lambda _:r.signal()
        with self.assertRaisesRegex(RuntimeError,'files-group failed'):r.setup_files()
        self.assertEqual(len(r.ops.processes),1);self.assertFalse(r.active)
        self.assertTrue(r.interrupted);self.assertIsNone(r.folder)

    def test_files_unknown_spawn_or_unresolved_group_withholds_later_work(self):
        for kind,plan in [('unknown',{'spawn_error':True}),('unresolved',{'delay':float('inf'),'ignore_all':True})]:
            with self.subTest(kind=kind):
                old=self.root;self.root=old/kind;self.root.mkdir()
                r,_=self.files_runner(group=plan)
                with self.assertRaisesRegex(RuntimeError,'files-group failed'):r.setup_files()
                self.assertEqual(r.report['attempts'],{'files-group':1})
                self.assertEqual(len(r.report['commands']),1)
                self.assertTrue(r.unknown_spawn or r.active)
                self.root=old

    def test_files_caps_use_remaining_budget_and_never_spend_cleanup_reserve(self):
        r,_=self.files_runner(group={'delay':float('inf')});r.ops.t=1370
        with self.assertRaisesRegex(RuntimeError,'files-group failed'):r.setup_files()
        row=r.report['commands'][0]
        self.assertEqual((row['work_deadline'],row['command_deadline']),(1372,1380))
        self.assertLessEqual(r.ops.t,1380);self.assertEqual(len(r.ops.processes),1)
        self.assertFalse(r.active);self.assertEqual((r.limit,r.final),(1380,1500))

    def test_only_exact_hosted_files_actions_get_larger_caps(self):
        r,_=self.files_runner()
        with patch.object(r,'command',return_value='') as command:
            r.sim('other','launch',r.owned,hosted.core.FILES_BUNDLE)
            self.assertEqual(command.call_args.args[-1],30)
            hosted.core.Recovery.sim(r,'files-launch','launch',r.owned,hosted.core.FILES_BUNDLE)
            self.assertEqual(command.call_args.args[-1],30)
            for args in [('launch','foreign',hosted.core.FILES_BUNDLE),('terminate',r.owned,hosted.core.FILES_BUNDLE),('launch',r.owned,'foreign.bundle')]:
                with self.assertRaisesRegex(RuntimeError,'Unexpected Files'):r.sim('files-launch',*args)
            with self.assertRaisesRegex(RuntimeError,'Unexpected Files'):
                r.sim('files-launch','launch',r.owned,hosted.core.FILES_BUNDLE,cap=90)
            self.assertEqual(command.call_count,2)
            r.sim('files-launch','launch',r.owned,hosted.core.FILES_BUNDLE)
            self.assertEqual(command.call_args.args[1],['/usr/bin/xcrun','simctl','launch',r.owned,hosted.core.FILES_BUNDLE])
            self.assertEqual(command.call_args.args[-1],120)
            r.sim('files-terminate','terminate',r.owned,hosted.core.FILES_BUNDLE)
            self.assertEqual(command.call_args.args[-1],60)
            self.assertEqual(command.call_count,4)

    def test_files_group_failure_keeps_primary_and_raw_logs_private(self):
        r,_=self.files_runner(group={'delay':float('inf'),'output':[]})
        private=r.out/'1-stdout.log';private.write_text('private process listing')
        r.report['commands'].append({'id':'export-app-stopped','finish':0,'outcome':'completed','logs':{'stdout':str(private)}})
        with self.assertRaisesRegex(RuntimeError,'files-group failed') as failure:r.setup_files()
        self.assertEqual(str(failure.exception.__cause__),'Command timeout')
        self.assertEqual(private.read_text(),'private process listing')
        self.assertFalse((r.out/'PhaseLogs').exists())
        self.assertTrue((r.out/'2-stdout.log').exists())
        self.assertEqual(len(r.ops.processes),1);self.assertFalse(r.active)
        self.assertEqual(r.report['attempts'],{'files-group':1})
        self.assertNotIn('files_setup_terminate_error',r.report)

    def test_files_log_finalization_failure_keeps_lookup_primary(self):
        r,_=self.files_runner(group={'delay':float('inf')})
        with patch.object(r,'retain_files_logs',side_effect=OSError('synthetic publication failed')):
            with self.assertRaisesRegex(RuntimeError,'files-group failed') as failure:r.setup_files()
        self.assertEqual(str(failure.exception.__cause__),'Command timeout')
        self.assertIn('synthetic publication failed',r.report['files_log_publication_error'])
        self.assertFalse((r.out/'PhaseLogs').exists())
        self.assertTrue((r.out/'1-stdout.log').exists());self.assertFalse(r.active)
        self.assertNotIn('/*.log',(HERE.parent/'.github/workflows/ci.yml').read_text())

    def test_files_log_publication_failure_after_provider_ready_still_fails(self):
        r,_=self.files_runner()
        with patch.object(r,'retain_files_logs',side_effect=OSError('synthetic publication failed')):
            with self.assertRaisesRegex(OSError,'synthetic publication failed'):r.setup_files()
        self.assertIn('synthetic publication failed',r.report['files_log_publication_error'])
        self.assertTrue(any('Files log publication' in e for e in r.report['errors']))
        self.assertFalse(r.active);self.assertEqual(len(r.ops.processes),1)

    def test_files_log_allowlist_rejects_forgery_unknown_ownership_and_replacement(self):
        kinds=['argv','ps-path','symlink','unreaped','unclosed','unknown','collision','size','deadline']
        for kind in kinds:
            with self.subTest(kind=kind):
                root=self.root;self.root=root/kind;self.root.mkdir()
                r=self.runner(Ops({'output':[('stdout',b'synthetic Files output')]}));r.owned='10000000-0000-0000-0000-000000000001'
                r.sim('files-launch','launch',r.owned,hosted.core.FILES_BUNDLE)
                row=r.report['commands'][0];private=r.out/'private-ps.log';private.write_text('private process listing')
                if kind=='argv':row['argv']=['/bin/ps','-axww']
                if kind=='ps-path':row['logs']['stdout']=str(private)
                if kind=='symlink':
                    path=Path(row['logs']['stdout']);path.unlink();path.symlink_to(private)
                if kind=='unreaped':row['stop']['leader_reaped']=False
                if kind=='unclosed':row['log_close_errors']={'stdout':'unknown'}
                if kind=='unknown':r.unknown_spawn=True
                if kind=='collision':
                    public=r.out/'PhaseLogs';public.mkdir();(public/'files-launch-stdout.log').write_text('prior evidence')
                if kind=='size':row['bytes']['stdout']+=1
                if kind=='deadline':r.ops.t=r.limit
                with self.assertRaises(RuntimeError):r.retain_files_logs(0)
                self.assertEqual(private.read_text(),'private process listing')
                if (r.out/'PhaseLogs').exists():
                    self.assertTrue(all(p.read_text()=='prior evidence' for p in (r.out/'PhaseLogs').iterdir()))
                self.assertEqual(len(r.ops.processes),1)
                self.root=root

    def test_files_log_unknown_group_is_not_published_or_reinterpreted(self):
        r,_=self.files_runner(group={'delay':float('inf'),'ignore_all':True})
        with self.assertRaisesRegex(RuntimeError,'files-group failed'):r.setup_files()
        self.assertTrue(r.active);self.assertIsNone(r.folder)
        self.assertFalse((r.out/'PhaseLogs').exists())
        self.assertEqual(r.report['attempts'],{'files-group':1})
        self.assertEqual(len(r.ops.processes),1)

    def test_files_log_read_checks_consuming_deadline_withhold_rename(self):
        r=self.runner(Ops({'output':[('stdout',b'synthetic Files output')]}));r.owned='10000000-0000-0000-0000-000000000001'
        r.sim('files-launch','launch',r.owned,hosted.core.FILES_BUNDLE)
        original=hosted.os.path.lexists
        def late_check(path):
            result=original(path)
            if str(path).endswith('files-launch-stdout.log'):r.ops.t=r.limit
            return result
        with patch.object(hosted.os.path,'lexists',side_effect=late_check), \
             patch.object(Path,'rename',side_effect=AssertionError('NO LATE MUTATION')) as rename:
            with self.assertRaisesRegex(RuntimeError,'deadline reached'):r.retain_files_logs(0)
        rename.assert_not_called();self.assertEqual(list((r.out/'PhaseLogs').iterdir()),[])

    def test_files_provider_only_ready_creates_exact_empty_folder_once(self):
        r,provider=self.files_runner();r.setup_files()
        self.assertEqual([x['id'] for x in r.report['commands']],['files-group'])
        self.assertEqual(r.report['attempts'],{'files-group':1})
        self.assertEqual(r.folder,provider/r.folder_name);self.assertEqual(list(r.folder.iterdir()),[])
        self.assertEqual(r.report['files_folder']['identity'],hosted.core.identity_of(r.folder))
        self.assertEqual(r.report['files_folder']['provider_identity'],hosted.core.identity_of(provider))
        self.assertTrue(r.report['files_folder']['initially_empty']);self.assertFalse(r.active)
        with self.assertRaisesRegex(RuntimeError,'One-shot'):r.setup_files()
        self.assertEqual(len(r.ops.processes),1)

    def test_files_provider_only_rejects_lookup_errors_without_startup_fallback(self):
        for kind,plan,error in [('malformed',{'output':[('stdout',b'invalid-group-list')]},'Malformed Files group list'),
                                ('nonzero',{'exit':3,'output':[('stderr',FILES_ALREADY_ABSENT)]},'files-group failed'),
                                ('close',{'close_error':True},'files-group failed')]:
            with self.subTest(kind=kind):
                root=self.root;self.root=root/kind;self.root.mkdir()
                r,_=self.files_runner(group=plan)
                with self.assertRaisesRegex(RuntimeError,error):r.setup_files()
                self.assertIsNone(r.folder);self.assertEqual(len(r.ops.processes),1)
                self.assertEqual([x['id'] for x in r.report['commands']],['files-group'])
                self.assertIn('files_setup_primary_error',r.report)
                self.assertNotIn('files_setup_terminate_error',r.report)
                self.assertNotIn('accepted_nonzero_exit',r.report['commands'][0])
                self.root=root

    def test_files_provider_identity_rechecked_before_owned_mkdir(self):
        r,provider=self.files_runner();original=r.wait_files_provider
        def ready(*args):
            result=original(*args)
            provider.rename(provider.with_name('original-provider'));provider.mkdir()
            return result
        with patch.object(r,'wait_files_provider',side_effect=ready):
            with self.assertRaisesRegex(RuntimeError,'Provider changed before mkdir'):r.setup_files()
        self.assertFalse((provider/r.folder_name).exists());self.assertIsNone(r.folder)
        self.assertEqual(len(r.ops.processes),1)

    def test_files_provider_only_keeps_later_phases_clipped_to_original_global_limit(self):
        r,_=self.files_runner(group={'delay':20});r.ops.t=500;r.setup_files()
        r.ops.plans=[{'delay':590},{'delay':float('inf')}]
        r.command('phase-export',['synthetic-export'],hosted.core.CAPS['phase_seconds'])
        with self.assertRaisesRegex(RuntimeError,'phase-restore failed'):
            r.command('phase-restore',['synthetic-restore'],hosted.core.CAPS['phase_seconds'])
        export,restore=r.report['commands'][-2:]
        self.assertEqual(export['requested_cap_seconds'],600)
        self.assertEqual((restore['requested_cap_seconds'],restore['work_deadline'],restore['command_deadline']),(600,1372,1380))
        self.assertLessEqual(r.ops.t,1380);self.assertEqual((r.limit,r.final),(1380,1500))
        self.assertFalse(r.active or r.unknown_spawn)
        self.assertFalse(r.report['cleanup_verified'] or r.report['runtime_accepted'])

    def test_files_provider_only_no_admission_with_stop_reserve_only(self):
        r,_=self.files_runner();r.ops.t=1372
        with self.assertRaisesRegex(RuntimeError,'Insufficient command/stop budget'):r.setup_files()
        self.assertEqual(r.ops.processes,[]);self.assertEqual(r.report['commands'],[])
        self.assertEqual(r.ops.t,1372);self.assertEqual((r.limit,r.final),(1380,1500));self.assertIsNone(r.folder)

    def test_nested_capability_probe_preserves_exact_EPERM_operation(self):
        r=self.runner(Ops({'probe_error':True}))
        with self.assertRaises(RuntimeError):r.check_capability()
        saved=json.loads((r.out/'Capability/receipt.json').read_text())
        obs=saved['commands'][0]['process_observations']
        self.assertEqual(obs['command.group_probe']['errno'],errno.EPERM)
        self.assertEqual(obs['stop.group_probe']['errno'],errno.EPERM)
        self.assertTrue(r.active)
        self.assertEqual(r.limit,1380)
        with self.assertRaisesRegex(RuntimeError,'ownership unresolved'):r.command('next',['synthetic'],30)
        self.assertEqual(len(r.ops.processes),1)


    # C12: exercise the actual command implementation with synthetic process/file boundaries.
    def c12_after_first_save(self, runner, action):
        original=runner.save;calls=0
        def save():
            nonlocal calls
            calls+=1
            if calls==1:action()
            return original()
        return patch.object(runner,'save',side_effect=save)

    def c12_command_pair(self, runner, cap=60):
        runner.command('first',['synthetic-only'],cap)
        runner.command('second',['synthetic-only'],cap)

    def test_c12_deadline_during_intent_prevents_spawn(self):
        r=self.runner()
        with self.c12_after_first_save(r,lambda:setattr(r.ops,'t',61)):
            with self.assertRaises(RuntimeError):self.c12_command_pair(r)
        self.assertEqual(r.ops.processes,[]);self.assertFalse(r.unknown_spawn)
        self.assertEqual(r.report['commands'][0]['outcome'],'failed')

    def test_c12_cancel_during_intent_prevents_spawn(self):
        r=self.runner()
        with self.c12_after_first_save(r,r.signal):
            with self.assertRaises(RuntimeError):self.c12_command_pair(r)
        self.assertEqual(r.ops.processes,[]);self.assertFalse(r.unknown_spawn)

    def test_c12_resource_during_intent_forces_fresh_scan(self):
        r=self.runner();free=SimpleNamespace(free=32*hosted.core.GIB)
        with patch.object(hosted.core.shutil,'disk_usage',return_value=free),self.c12_after_first_save(r,lambda:setattr(free,'free',1)):
            with self.assertRaises(RuntimeError):self.c12_command_pair(r)
        self.assertEqual(r.ops.processes,[]);self.assertFalse(r.unknown_spawn)
        self.assertEqual(r.ops.now(),0)  # The periodic scan is not due yet.

    def test_c12_exact_eight_seconds_rejected(self):
        r=self.runner()
        with self.c12_after_first_save(r,lambda:setattr(r.ops,'t',52)):
            with self.assertRaises(RuntimeError):self.c12_command_pair(r)
        self.assertEqual(r.ops.processes,[])
        row=r.report['commands'][0];self.assertEqual((row['command_deadline'],row['work_deadline'],row['stop_reserve_seconds']),(60,52,8))

    def test_c12_more_than_eight_seconds_retains_positive_control(self):
        r=self.runner()
        with self.c12_after_first_save(r,lambda:setattr(r.ops,'t',51.999)):
            self.c12_command_pair(r)
        self.assertEqual(len(r.ops.processes),2);self.assertTrue(all(row['outcome']=='completed' for row in r.report['commands']))

    def c12_open_hook(self, runner, action):
        original=Path.open
        def open_(path,*args,**kwargs):
            if path==runner.out/'1-stderr.log':action()
            return original(path,*args,**kwargs)
        return patch.object(Path,'open',open_)

    def test_c12_cancel_during_log_setup_prevents_spawn(self):
        r=self.runner()
        with self.c12_open_hook(r,r.signal):
            with self.assertRaises(RuntimeError):self.c12_command_pair(r)
        self.assertEqual(r.ops.processes,[])

    def test_c12_resource_during_log_setup_prevents_spawn(self):
        r=self.runner();free=SimpleNamespace(free=32*hosted.core.GIB)
        with patch.object(hosted.core.shutil,'disk_usage',return_value=free),self.c12_open_hook(r,lambda:setattr(free,'free',1)):
            with self.assertRaises(RuntimeError):self.c12_command_pair(r)
        self.assertEqual(r.ops.processes,[]);self.assertEqual(r.ops.now(),0)

    def test_c12_deadline_during_log_setup_prevents_spawn(self):
        r=self.runner()
        with self.c12_open_hook(r,lambda:setattr(r.ops,'t',61)):
            with self.assertRaises(RuntimeError):self.c12_command_pair(r)
        self.assertEqual(r.ops.processes,[])

    def test_c12_partial_log_open_closes_first_handle(self):
        r=self.runner();opened=[];original=Path.open
        def open_(path,*args,**kwargs):
            if path==r.out/'1-stderr.log':raise OSError('synthetic second log open')
            f=original(path,*args,**kwargs)
            if path==r.out/'1-stdout.log':opened.append(f)
            return f
        with patch.object(Path,'open',open_):
            with self.assertRaises(RuntimeError) as caught:self.c12_command_pair(r)
        self.assertIsInstance(caught.exception.__cause__,OSError)
        self.assertEqual(len(opened),1);self.assertTrue(opened[0].closed);self.assertEqual(r.ops.processes,[])
        self.assertEqual(r.report['commands'][0]['outcome'],'failed')

    def c12_log_close_errors(self, runner, names=('1-stdout.log','1-stderr.log')):
        original=Path.open;closed=[]
        class Log:
            def __init__(self,f,name):self.file,self.name=f,name
            def write(self,data):return self.file.write(data)
            def close(self):
                self.file.close();closed.append(self.name)
                raise OSError('synthetic close '+self.name)
        def open_(path,*args,**kwargs):
            f=original(path,*args,**kwargs)
            return Log(f,path.name) if path.parent==runner.out and path.name in names and args and args[0]=='wb' else f
        return patch.object(Path,'open',open_),closed

    def test_c12_primary_and_all_secondary_errors_are_preserved(self):
        primary=RuntimeError('synthetic primary poll')
        r=self.runner(Ops({'poll_errors':{1:primary,2:PermissionError(errno.EPERM,'synthetic stop poll')},'close_error':True}))
        original=r.save;calls=0
        def save():
            nonlocal calls
            calls+=1
            if calls==3:raise OSError('synthetic receipt failure')
            return original()
        logs,closed=self.c12_log_close_errors(r)
        with logs,patch.object(r,'save',side_effect=save):
            with self.assertRaises(RuntimeError) as caught:self.c12_command_pair(r)
        self.assertIs(caught.exception.__cause__,primary)
        row=r.report['commands'][0];self.assertEqual(row['error'],repr(primary));self.assertEqual(row['outcome'],'failed')
        self.assertCountEqual(closed,['1-stdout.log','1-stderr.log'])
        self.assertEqual(set(row['log_close_errors']),{'stdout','stderr'})
        self.assertIn('stop_error',row);self.assertIn('close_error',row);self.assertIn('receipt_error',row)
        self.assertEqual(row['process_observations']['command.poll']['exception_type'],'RuntimeError')
        self.assertEqual(row['process_observations']['stop.poll']['errno'],errno.EPERM)
        self.assertEqual(len(r.ops.processes),1)

    def test_c12_initial_receipt_failure_is_recorded_without_spawn(self):
        r=self.runner();original=r.save;calls=0
        def save():
            nonlocal calls
            calls+=1
            if calls==1:raise OSError('synthetic intent write failure')
            return original()
        with patch.object(r,'save',side_effect=save):
            with self.assertRaises(RuntimeError) as caught:self.c12_command_pair(r)
        self.assertIn('intent write failure',str(caught.exception.__cause__))
        self.assertEqual(r.ops.processes,[]);self.assertEqual(r.report['commands'][0]['outcome'],'failed')
        saved=json.loads((r.out/'receipt.json').read_text());self.assertIn('intent write failure',saved['commands'][0]['error'])

    def test_c12_successful_child_then_stdout_read_failure_stops_pair(self):
        r=self.runner();original=Path.read_text
        def read(path,*args,**kwargs):
            if path==r.out/'1-stdout.log':raise OSError('synthetic stdout read failure')
            return original(path,*args,**kwargs)
        with patch.object(Path,'read_text',read):
            with self.assertRaises(RuntimeError) as caught:self.c12_command_pair(r)
        self.assertIn('stdout read failure',str(caught.exception.__cause__));self.assertEqual(len(r.ops.processes),1)
        row=r.report['commands'][0];self.assertEqual(row['outcome'],'failed');self.assertIn('stdout_read_error',row)

    def test_c12_final_save_failure_after_success_stops_pair(self):
        r=self.runner();original=r.save;calls=0
        def save():
            nonlocal calls
            calls+=1
            if calls==3:raise OSError('synthetic final receipt error')
            return original()
        with patch.object(r,'save',side_effect=save):
            with self.assertRaises(RuntimeError) as caught:self.c12_command_pair(r)
        self.assertIn('final receipt error',str(caught.exception.__cause__));self.assertEqual(len(r.ops.processes),1)
        row=r.report['commands'][0];self.assertEqual(row['outcome'],'failed');self.assertIn('receipt_error',row)

    def test_c12_final_save_crossing_cap_keeps_command_failure(self):
        r=self.runner();original=r.save;calls=0
        def save():
            nonlocal calls
            calls+=1;result=original()
            if calls==3:r.ops.t=61
            return result
        with patch.object(r,'save',side_effect=save):
            with self.assertRaises(RuntimeError):self.c12_command_pair(r)
        self.assertEqual(len(r.ops.processes),1);row=r.report['commands'][0]
        self.assertEqual(row['outcome'],'failed');self.assertIn('exceeded cap',row['error'])
        self.assertTrue(any('exceeded cap' in e for e in r.report['errors']))
        self.assertEqual((row['requested_cap_seconds'],row['work_deadline'],row['command_deadline'],row['stop_reserve_seconds']),(60,52,60,8))

    def test_c12_capability_rejects_secondary_errors_and_wrong_outcomes(self):
        for which in [0,1]:
            for key,value in [('log_close_errors',{'stdout':'synthetic'}),('receipt_error','synthetic'),('stdout_read_error','synthetic'),('finalization_error','synthetic'),('cap_error','synthetic'),('outcome','unknown')]:
                with self.subTest(which=which,key=key):
                    normal,failed,observations=self.proof();[normal,failed][which][key]=value
                    with self.assertRaises(RuntimeError):hosted.capability_result(normal,failed,observations,21,True)

    def test_c12_capability_secondary_failure_cannot_reach_setup(self):
        r=self.runner(self.capability_ops());r.capture_source=lambda:None;r.discover_profile=lambda:None
        original_save=hosted.core.Recovery.save;injected=False;checked=[]
        def save(probe):
            nonlocal injected
            if probe is not r and len(probe.report['commands'])==2 and 'finish' in probe.report['commands'][-1] and not injected:
                injected=True;raise OSError('synthetic capability final receipt failure')
            return original_save(probe)
        real_validator=hosted.capability_result
        def validate(normal,failed,observations,elapsed,actual):
            # Exercise validation on synthetic records without fabricating accepted capability.
            self.assertFalse(actual);checked.append(True)
            return real_validator(normal,failed,observations,elapsed,True)
        with patch.object(hosted.core.Recovery,'save',save),patch.object(hosted,'capability_result',side_effect=validate),patch.object(hosted.core.Recovery,'setup',side_effect=AssertionError('NO SETUP')) as setup:
            with self.assertRaises(RuntimeError):r.setup()
        self.assertTrue(injected and checked);setup.assert_not_called();self.assertNotIn('host_capability',r.report)
        self.assertEqual(len(r.ops.processes),2)

    def test_c12_command_failure_skips_restore_and_preserves_observations(self):
        r=self.runner(Ops({'exit':7}));steps=[]
        def work():
            r.command('phase-export',['synthetic-only'],60);steps.append('restore')
        with patch.object(r,'work',side_effect=work),patch.object(r,'cleanup',side_effect=lambda:r.report.update(cleanup_verified=True)):
            self.assertEqual(r.run(),1)
        self.assertEqual(steps,[]);row=r.report['commands'][0]
        self.assertEqual(row['outcome'],'failed');self.assertEqual(row['returncode'],7)
        self.assertEqual(row['process_observations']['command.poll']['result'],7)
        self.assertEqual(r.report['status'],'failed');self.assertFalse(r.report['runtime_accepted'])


    def test_c12_cancel_in_final_admission_resource_read_prevents_spawn(self):
        r=self.runner();calls=0
        def usage(_):
            nonlocal calls
            calls+=1
            if calls==4:r.signal()
            return SimpleNamespace(free=32*hosted.core.GIB)
        with patch.object(hosted.core.shutil,'disk_usage',side_effect=usage):
            with self.assertRaises(RuntimeError):self.c12_command_pair(r)
        self.assertEqual(calls,4);self.assertEqual(r.ops.processes,[])

    def test_c12_forced_scan_cannot_spend_stop_reserve(self):
        r=self.runner();original=r.monitor;calls=0
        def monitor():
            nonlocal calls
            calls+=1;original()
            if calls==2:r.ops.t=52
        with patch.object(r,'monitor',side_effect=monitor):
            with self.assertRaises(RuntimeError):self.c12_command_pair(r)
        self.assertEqual(r.ops.processes,[])

    def test_c12_periodic_scan_and_cleanup_bypass_are_unchanged(self):
        r=self.runner()
        with patch.object(r,'monitor',wraps=r.monitor) as monitor:
            r.checkpoint();r.checkpoint();self.assertEqual(monitor.call_count,1)
            r.checkpoint(force_resources=True);self.assertEqual(monitor.call_count,2)
            r.cleaning=True;r.interrupted=True
            r.checkpoint(force_resources=True);self.assertEqual(monitor.call_count,2)

    def final_checkout_accounting(self, *, profile='hosted-arm-v1', label='',
                                  target='active', command='git-final-head', delay=6.,
                                  fault=None, limit=None, prior_delays=None):
        ops=Ops({'output':[('stdout',(SHA+'\n').encode())]}, {})
        r=self.runner(ops,execution_profile=profile,label=label)
        if limit is not None:r.limit=limit
        original_limit=r.limit
        payload=r.out/'accounted.bin';payload.write_bytes(b'full final checkout accounting'*100)
        checkpoint=r.checkpoint;scandir=hosted.core.os.scandir;close=r.ops.close
        current=[None];injected=[];seen=[];prior_delays=dict(prior_delays or {})
        def checked(**kwargs):
            scope=getattr(r,'_final_checkout_scope',None)
            row=r.report['commands'][-1] if r.report['commands'] else None
            if scope is not None:
                stage=('admission' if len(r.report['commands'])==scope.index else
                       'final' if row and 'pgid' in row and not r.active else
                       'active' if r.active else 'forced')
                current[:]=[(scope.command[0],stage)]
                if current[0]==(command,target) and not injected:
                    if fault=='scope-receipt':
                        r.report['_final_checkout_scope']=scope;r._final_checkout_scope=None
                    elif fault=='profile-copy':object.__setattr__(r,'_execution_profile',dict(r.execution_profile))
                    elif fault=='wrong-argv':row['argv']=['/usr/bin/git','status','--short']
                    elif fault=='wrong-id':row['id']='other'
                    elif fault=='copied-record':r.report['commands'][-1]=dict(row)
                    elif fault=='extra-record':r.report['commands'].append(dict(row))
                    elif fault=='cancel':r.signal()
                    elif fault=='wrong-owner':scope.owner=SimpleNamespace()
                    elif fault=='wrong-order':scope.command=hosted.core._FINAL_CHECKOUT_COMMANDS[1]
                    elif fault=='delegated':
                        kwargs['command_owner']=SimpleNamespace(report=r.report,active=r.active,
                            unknown_spawn=r.unknown_spawn,limit=r.limit,t0=r.t0,absent_groups=r.absent_groups)
                if current[0][0]==command and stage in prior_delays:
                    r.ops.t+=prior_delays.pop(stage)
            else:
                # Portable/default still exercises the same final commands.
                stage='final' if getattr(r,'_finalizing_success',None) else 'active' if r.active else 'forced' if row and 'finish' not in row else 'admission'
                current[:]=[(row['id'] if row and 'finish' not in row else 'git-final-head',stage)]
            r.next_scan=0.
            return checkpoint(**kwargs)
        def closed(process):
            close(process)
            if fault and current[0] and current[0][0]==command:
                row=r.report['commands'][-1]
                if fault=='unreaped':row['stop']['leader_reaped']=False
                elif fault=='unconfirmed':row['stop']['group_absent']=False
                elif fault=='unknown':r.unknown_spawn=True
                elif fault=='nonzero':process.returncode=7
                elif fault=='boolean-exit':process.returncode=False
                elif fault=='absence-cache':r.absent_groups.clear()
        @contextlib.contextmanager
        def scanned(fd):
            if current[0]==(command,target) and not injected:
                injected.append(r.ops.now());r.ops.t+=delay
            with scandir(fd) as entries:yield entries
        def record_scan(*args,**kwargs):
            seen.append((current[0],args[3]))
            return real_scan(*args,**kwargs)
        real_scan=hosted.core.live_sizes
        with patch.object(r,'checkpoint',side_effect=checked), \
             patch.object(r.ops,'close',side_effect=closed), \
             patch.object(hosted.core.os,'scandir',side_effect=scanned), \
             patch.object(hosted.core,'live_sizes',side_effect=record_scan):
            try:r._verify_final_checkout(SHA);ok=True
            except RuntimeError:ok=False
        self.assertEqual(r.limit,original_limit)
        self.assertIsNone(getattr(r,'_final_checkout_scope',None))
        return r,ok,injected,seen,payload

    def test_final_checkout_full_scans_cover_both_commands_and_all_stages(self):
        for profile in ('hosted-arm-v1','hosted-intel-v1'):
            for command in ('git-final-head','git-final-clean'):
                for stage in ('admission','forced','active','final'):
                    with self.subTest(profile=profile,command=command,stage=stage):
                        label=profile+command+stage
                        r,ok,delays,seen,payload=self.final_checkout_accounting(profile=profile,label=label,target=stage,command=command)
                        self.assertTrue(ok);self.assertEqual(len(delays),1)
                        self.assertEqual([x['id'] for x in r.report['commands']],['git-final-head','git-final-clean'])
                        self.assertTrue(all(x['outcome']=='completed' for x in r.report['commands']))
                        self.assertTrue(all(x['scan']['requested_scan_seconds']==30 for x in r.report['resources']))
                        self.assertTrue(all(x['logical']>=payload.stat().st_size for x in r.report['resources']))
                        self.assertEqual(r.ops.signals,[]);self.assertFalse(r.active)
                        for row in r.report['commands']:
                            self.assertEqual(row['command_deadline']-row['work_deadline'],8)
                            self.assertLessEqual(row['finish'],row['command_deadline'])
                        if command=='git-final-head':self.assertEqual(r.report['commands'][0]['command_deadline'],20)

    def test_final_checkout_admission_and_work_share_original_twelve_seconds(self):
        for stage,prior,delay,expected in [('admission',{},12.,0),('forced',{'admission':6.},6.,0),('active',{'admission':6.},6.,1)]:
            with self.subTest(stage=stage):
                r,ok,_,seen,_=self.final_checkout_accounting(label=stage,target=stage,delay=delay,prior_delays=prior)
                self.assertFalse(ok);self.assertEqual(len(r.ops.processes),expected)
                self.assertEqual(r.report['resource_scan_failure']['deadline_elapsed'],12)
                if r.report['commands']:self.assertEqual(r.report['commands'][0]['command_deadline'],20)
                self.assertLessEqual(r.ops.t,20)

    def test_final_checkout_finalization_keeps_total_global_and_cancel_boundaries(self):
        cases=[('total',dict(target='final',delay=20.)),('global',dict(target='admission',delay=6.,limit=14.)),('cancel',dict(fault='cancel'))]
        for label,options in cases:
            with self.subTest(label=label):
                r,ok,_,_,_=self.final_checkout_accounting(label=label,**options)
                self.assertFalse(ok)
                if label=='total':self.assertEqual(r.report['resource_scan_failure']['deadline_elapsed'],20)
                elif label=='global':self.assertEqual(r.report['resource_scan_failure']['deadline_elapsed'],6)
                else:self.assertTrue(r.interrupted)
                self.assertLessEqual(len(r.ops.processes),1)

    def test_final_checkout_live_scope_rejects_spoofed_or_changed_context(self):
        for fault in ('scope-receipt','profile-copy','wrong-argv','wrong-id','copied-record','extra-record','wrong-owner','wrong-order','delegated'):
            with self.subTest(fault=fault):
                r,ok,_,_,_=self.final_checkout_accounting(label=fault,fault=fault)
                self.assertFalse(ok)
                self.assertEqual(r.report['resource_scan_failure']['requested_scan_seconds'],5)
        r,ok,_,_,_=self.final_checkout_accounting(profile='default',label='default')
        self.assertFalse(ok);self.assertEqual(r.report['resource_scan_failure']['requested_scan_seconds'],5)

    def test_final_checkout_finalization_requires_verified_owned_success(self):
        for fault in ('unreaped','unconfirmed','unknown','nonzero','boolean-exit','absence-cache'):
            with self.subTest(fault=fault):
                r,ok,_,_,_=self.final_checkout_accounting(label=fault,target='final',fault=fault)
                self.assertFalse(ok)
                self.assertLessEqual(len(r.ops.processes),1)
                self.assertNotEqual(r.report['commands'][0]['outcome'],'completed')

    def test_final_checkout_complete_accounting_still_enforces_resource_caps(self):
        for key,value in [('output_bytes',1),('scan_entries',1)]:
            with self.subTest(key=key),patch.dict(hosted.core.CAPS,{key:value}):
                r,ok,_,_,_=self.final_checkout_accounting(label=key,delay=0)
                self.assertFalse(ok);self.assertEqual(r.ops.processes,[])
                self.assertEqual(r.report['resources'],[])

    def test_final_checkout_order_nested_scope_and_original_checks_remain(self):
        r=self.runner(label='order')
        with patch.object(r,'command',return_value='wrong') as command:
            with self.assertRaisesRegex(RuntimeError,'commit changed'):r._verify_final_checkout(SHA)
            self.assertEqual(command.call_count,1)
        r=self.runner(label='dirty')
        with patch.object(r,'command',side_effect=[SHA,' M tracked']) as command:
            with self.assertRaisesRegex(RuntimeError,'Checkout changed'):r._verify_final_checkout(SHA)
            self.assertEqual(command.call_args_list[1].args,('git-final-clean',['/usr/bin/git','status','--porcelain'],20))
        r=self.runner(execution_profile='hosted-arm-v1',label='nested');r._final_checkout_scope=object()
        with self.assertRaisesRegex(RuntimeError,'already active'):r._verify_final_checkout(SHA)
        r._final_checkout_scope=None;r.report['commands'].append({'id':'git-final-clean','finish':0})
        with self.assertRaisesRegex(RuntimeError,'already attempted'):r._verify_final_checkout(SHA)

    def test_phase_scan_ceiling_only_applies_to_unfinished_native_phase_context(self):
        r=self.runner();deadlines=[]
        def scan(*args,**kwargs):
            deadlines.append(args[3])
            return {'logical':0,'allocated':0,'entries':0,'xcresults':{}}
        with patch.object(hosted.core,'live_sizes',side_effect=scan):
            r.monitor()
            row={'id':'phase-export','work_deadline':592.,'command_deadline':600.}
            r.report['commands'].append(row);r.monitor()
            row['id']='phase-restore';r.monitor()
            row['id']='export-summary';r.monitor()
            row.update(id='phase-export',finish=0.);r.monitor()
            del row['finish'];row['work_deadline']=7.;r.monitor()
            row['work_deadline']=592.;r.limit=4.;r.monitor();r.limit=1380.
            probe=SimpleNamespace(t0=0.,limit=60.,report={'commands':[{'id':'normal','work_deadline':3.}]})
            r.monitor(command_owner=probe)
        self.assertEqual(deadlines,[5.,30.,30.,5.,5.,7.,4.,3.])
        self.assertEqual((hosted.core.CAPS['scan_seconds'],hosted.core.CAPS['phase_scan_seconds'],hosted.core.CAPS['boot_scan_seconds']), (5,30,15))
        self.assertEqual((r.limit,r.final,hosted.core.CAPS['phase_seconds']), (1380.,1500.,600))
        self.assertEqual(r.ops.processes,[])

    def test_phase_scan_slow_return_completes_uncached_traversal_within_fixed_30(self):
        r=self.runner();(r.out/'synthetic.bin').write_bytes(b'complete original')
        r.report['commands'].append({'id':'phase-export','work_deadline':592.})
        real=hosted.core.os.scandir;delayed=False
        def scan(fd):
            nonlocal delayed
            value=real(fd)
            if not delayed:delayed=True;r.ops.t+=6.
            return value
        with patch.object(hosted.core.os,'scandir',side_effect=scan):r.monitor()
        self.assertTrue(delayed);self.assertEqual(len(r.report['resources']),1)
        self.assertGreaterEqual(r.report['resources'][0]['entries'],2)
        self.assertEqual((r.report['resources'][0]['elapsed'],r.next_scan),(6.,7.))
        self.assertNotIn('resource_scan_failure',r.report)
        self.assertEqual(r.ops.processes,[])

    def boot_exit_accounting(self, *, drain_seconds=1.7, scan_seconds=1.,
                             cancel=False, output_cap=False):
        r=self.runner(Ops())
        r.owned='10000000-0000-0000-0000-000000000001'
        def spawned(_):
            r.ops.t=589.;r.next_scan=590.
        r.ops.on_spawn=spawned
        reads=0;scans=[]
        def read(_):
            nonlocal reads
            reads+=1
            r.ops.t+=.6 if reads==1 else drain_seconds
            if reads==2 and cancel:r.signal()
            if reads==2 and output_cap:
                r.log_total=hosted.core.base.ALL_LOG-1
                return [('stdout',b'xx')]
            return []
        r.ops.read=read
        original_scan=hosted.core.live_sizes
        def scan(*args,**kwargs):
            if r.ops.t>=590.:
                scans.append({'started':r.ops.t,'deadline':args[3],
                              'active':bool(r.active),
                              'finalizing':getattr(r,'_finalizing_success',None) is not None})
                r.ops.t+=scan_seconds
            return original_scan(*args,**kwargs)
        with patch.object(hosted.core,'live_sizes',side_effect=scan):
            try:
                r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
                succeeded=True
            except RuntimeError:succeeded=False
        return r,r.report['commands'][-1],scans,succeeded

    def test_boot_exit_drain_defers_due_scan_until_verified_closure(self):
        r,row,scans,ok=self.boot_exit_accounting()
        self.assertTrue(ok)
        self.assertEqual((row['work_deadline'],row['command_deadline'],row['stop_reserve_seconds']),
                         (592.,600.,8))
        self.assertEqual(row['outcome'],'completed')
        self.assertEqual(len(scans),1)
        self.assertFalse(scans[0]['active']);self.assertTrue(scans[0]['finalizing'])
        self.assertAlmostEqual(scans[0]['started'],591.3)
        self.assertAlmostEqual(row['finish'],592.3)
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertEqual(row['stop']['signals'],[])
        self.assertFalse(r.active)
        self.assertAlmostEqual(row['post_exit_scan_deferral']['elapsed'],591.3)
        self.assertGreaterEqual(r.report['resources'][-1]['entries'],2)
        self.assertAlmostEqual(r.report['resources'][-1]['elapsed'],592.3)

    def test_boot_exit_drain_keeps_work_cancel_and_output_bounds(self):
        cases=[('deadline',{'drain_seconds':2.4},'Command timeout'),
               ('cancel',{'cancel':True},'Interrupted'),
               ('output',{'output_cap':True},'Output cap exceeded')]
        for name,options,error in cases:
            with self.subTest(name=name):
                parent=self.root;self.root=parent/name;self.root.mkdir()
                try:r,row,scans,ok=self.boot_exit_accounting(**options)
                finally:self.root=parent
                self.assertFalse(ok);self.assertIn(error,row['error'])
                self.assertNotIn('post_exit_scan_deferral',row)
                self.assertEqual(scans,[])
                self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
                self.assertLess(row['finish'],600.)
                self.assertFalse(r.active)

    def test_boot_exit_deferral_requires_complete_final_accounting(self):
        r,row,scans,ok=self.boot_exit_accounting(scan_seconds=5.)
        self.assertFalse(ok)
        self.assertIn('post_exit_scan_deferral',row)
        self.assertIn('Output scan deadline exceeded',row['finalization_error'])
        self.assertEqual(row['outcome'],'failed')
        self.assertEqual(len(scans),1)
        self.assertFalse(scans[0]['active']);self.assertTrue(scans[0]['finalizing'])
        self.assertAlmostEqual(scans[0]['deadline'],596.3)
        self.assertLess(row['finish'],600.)
        self.assertFalse(r.active)

    def hosted_boot_finalization(self, *, label='', profile='hosted-intel-v1',
                                 delay=6.9002, closed_at=500., fault=None, limit=None):
        r=self.runner(Ops(),execution_profile=profile,label=label)
        r.owned='10000000-0000-0000-0000-000000000001'
        payload=r.out/'final-accounting.bin';payload.write_bytes(b'complete accounting\n'*512)
        original_close=r.ops.close;original_scan=hosted.core.os.scandir
        original_checkpoint=r.checkpoint;calls=[];contexts=[]
        def closed(process):
            original_close(process);r.ops.t=closed_at;r.next_scan=0.
            if limit is not None:r.limit=limit
            row=r.report['commands'][-1]
            if fault=='unknown':r.unknown_spawn=True
            if fault=='active':r.active[999]=SimpleNamespace(pid=999)
            if fault=='unreaped':row['stop']['leader_reaped']=False
            if fault=='unconfirmed':row['stop']['group_absent']=False
            if fault=='unattempted':row['stop']['attempted']=False
            if fault=='absence-cache':r.absent_groups.clear()
            if fault=='identity':row['pgid']=999
            if fault=='nonzero':process.returncode=7
            if fault=='boolean-exit':process.returncode=False
            if fault=='profile-copy':
                # Deliberately bypass immutability to test the monitor's identity guard.
                object.__setattr__(r,'_execution_profile',dict(r.execution_profile))
            if fault=='unowned':r.owned=None
            if fault=='cancel':r.signal()
        def checkpoint(**kwargs):
            context=getattr(r,'_finalizing_success',None)
            if context is not None:
                if fault=='copied-record':r._finalizing_success=(dict(context[0]),context[1])
                if fault=='receipt-only':
                    context[0]['_finalizing_success']=True;r._finalizing_success=None
                contexts.append(r._finalizing_success)
            return original_checkpoint(**kwargs)
        @contextlib.contextmanager
        def scanned(fd):
            with original_scan(fd) as children:
                def entries():
                    for child in children:
                        def read(*,follow_symlinks,child=child):
                            if child.name==payload.name and r.ops.t>=closed_at and not calls:
                                calls.append((r.ops.t,follow_symlinks));r.ops.t+=delay
                            return child.stat(follow_symlinks=follow_symlinks)
                        yield SimpleNamespace(name=child.name,stat=read)
                yield entries()
        argv=['/usr/bin/xcrun','simctl','bootstatus',r.owned,'-b']
        if fault=='other-argv':argv[-1]='--other'
        command='other' if fault=='other-command' else 'boot-ready'
        with patch.object(r.ops,'close',side_effect=closed), \
             patch.object(r,'checkpoint',side_effect=checkpoint), \
             patch.object(hosted.core.os,'scandir',side_effect=scanned):
            try:r.command(command,argv,600);ok=True
            except RuntimeError:ok=False
        self.assertIsNone(getattr(r,'_finalizing_success',None))
        self.assertEqual(len(r.ops.processes),1)
        self.assertEqual(r.ops.signals,[])
        return r,r.report['commands'][-1],calls,contexts,payload,ok

    def test_hosted_boot_finalization_accounts_full_tree_after_observed_slow_span(self):
        r,row,calls,contexts,payload,ok=self.hosted_boot_finalization()
        self.assertTrue(ok);self.assertEqual(row['outcome'],'completed')
        self.assertEqual(calls,[(500.,False)]);self.assertEqual(len(contexts),1)
        self.assertFalse(r.active);self.assertTrue(row['stop']['group_absent'])
        sample=r.report['resources'][-1]
        self.assertEqual(sample['scan']['requested_scan_seconds'],300)
        self.assertAlmostEqual(sample['scan']['duration_seconds'],6.9002)
        self.assertGreaterEqual(sample['logical'],payload.stat().st_size)
        self.assertGreaterEqual(sample['allocated'],payload.stat().st_blocks*512)
        self.assertGreaterEqual(sample['entries'],4)
        self.assertEqual((row['work_deadline'],row['command_deadline'],r.limit,r.final),
                         (592.,600.,5640.,6000.))

    def test_hosted_boot_finalization_rejects_unverified_and_receipt_only_context(self):
        faults=('unknown','active','unreaped','unconfirmed','unattempted','absence-cache',
                'identity','nonzero','boolean-exit','profile-copy','unowned',
                'copied-record','receipt-only','other-argv','other-command')
        for fault in faults:
            with self.subTest(fault=fault):
                r,row,calls,_,_,ok=self.hosted_boot_finalization(label=fault,fault=fault)
                self.assertFalse(ok);self.assertEqual(row['outcome'],'failed')
                self.assertEqual(len(calls),1)
                self.assertEqual(r.report['resource_scan_failure']['requested_scan_seconds'],5)

    def test_hosted_boot_finalization_keeps_default_five_seconds(self):
        r,row,calls,_,_,ok=self.hosted_boot_finalization(profile='default')
        self.assertFalse(ok);self.assertEqual(len(calls),1)
        self.assertEqual(r.report['resource_scan_failure']['requested_scan_seconds'],5)
        self.assertEqual(row['outcome'],'failed')

    def test_hosted_boot_finalization_keeps_scan_total_and_global_boundaries(self):
        cases=[('scan',dict(closed_at=200.,delay=300.25),500.),
               ('total',dict(closed_at=599.,delay=1.),600.),
               ('global',dict(limit=505.),505.)]
        for label,options,deadline in cases:
            with self.subTest(label=label):
                r,row,calls,_,_,ok=self.hosted_boot_finalization(label=label,**options)
                self.assertFalse(ok);self.assertEqual(len(calls),1)
                self.assertEqual(r.report['resource_scan_failure']['deadline_elapsed'],deadline)
                self.assertEqual(row['outcome'],'failed')
                self.assertTrue(r.report['resource_scan_failure']['partial_counts_are_not_valid_accounting'])

    def test_hosted_boot_finalization_cancellation_prevents_scan(self):
        r,row,calls,_,_,ok=self.hosted_boot_finalization(fault='cancel')
        self.assertFalse(ok);self.assertEqual(calls,[])
        self.assertIn('Interrupted',row['finalization_error'])

    def boot_exit_checkpoint(self):
        r=self.runner(Ops())
        r.owned='10000000-0000-0000-0000-000000000001'
        argv=['/usr/bin/xcrun','simctl','bootstatus',r.owned,'-b']
        process=r.ops.spawn(argv)
        row={'id':'boot-ready','argv':argv,'pgid':process.pid,'work_deadline':292.}
        r.report['commands'].append(row);r.active[process.pid]=process
        hosted.core.base.observed(r,row,'command','poll',process.poll)
        r.ops.t=10.;r.next_scan=9.
        return r,row,process

    def test_boot_exit_defers_one_due_scan_without_moving_schedule(self):
        r,row,process=self.boot_exit_checkpoint()
        with patch.object(r,'monitor') as monitor:
            r.checkpoint()
            monitor.assert_not_called()
            self.assertEqual(r.next_scan,9.)
            self.assertEqual(row['post_exit_scan_deferral'],{'elapsed':10.})
            r.checkpoint()
            monitor.assert_called_once_with()
        self.assertIs(r.active[process.pid],process)

    def test_boot_exit_deferral_requires_exact_live_owned_success(self):
        cases=('other-label','other-device','other-argv','missing-process','extra-process',
               'nonzero','running','boolean-exit','missing-poll','raised-poll','boolean-poll',
               'error','stop','finished','unknown-spawn','forced','delegated','not-due','cleaning')
        for name in cases:
            with self.subTest(name=name):
                parent=self.root;self.root=parent/name;self.root.mkdir()
                try:r,row,process=self.boot_exit_checkpoint()
                finally:self.root=parent
                kwargs={}
                if name=='other-label':row['id']='phase-prepare'
                if name=='other-device':r.owned='10000000-0000-0000-0000-000000000002'
                if name=='other-argv':row['argv']=row['argv'][:-1]
                if name=='missing-process':r.active.clear()
                if name=='extra-process':r.active[999]=SimpleNamespace(pid=999)
                if name=='nonzero':process.returncode=7
                if name=='running':process.returncode=None
                if name=='boolean-exit':process.returncode=False
                if name=='missing-poll':row.pop('process_observations')
                if name=='raised-poll':row['process_observations']['command.poll']['outcome']='raised'
                if name=='boolean-poll':row['process_observations']['command.poll']['result']=False
                if name=='error':row['error']='failure'
                if name=='stop':row['stop']={}
                if name=='finished':row['finish']=9.
                if name=='unknown-spawn':r.unknown_spawn=True
                if name=='forced':kwargs['force_resources']=True
                if name=='delegated':kwargs['command_owner']=r
                if name=='not-due':r.next_scan=11.
                if name=='cleaning':r.cleaning=True
                with patch.object(r,'monitor') as monitor:
                    r.checkpoint(**kwargs)
                    self.assertNotIn('post_exit_scan_deferral',row)
                    self.assertEqual(monitor.call_count,0 if name in ('not-due','cleaning') else 1)

    def final_accounting_command(self, *, closed_at=111.4, scan_seconds=1.2,
                                 fault=None, owner_limit=None, delegated=False):
        r=self.runner(Ops({'exit':7} if fault=='accepted-nonzero' else {}))
        r.owned='10000000-0000-0000-0000-000000000001'
        owner=r
        if delegated:
            owner=hosted.core.Recovery(r.ops,r.out/'child',r.plan,r.host,'child',0,
                candidate=r.candidate,source_manifest=r.source_manifest)
            owner.checkpoint=lambda *,force_resources=False:r.checkpoint(
                force_resources=force_resources,command_owner=owner)
            r.report['commands']=[{'id':'selected-tests','work_deadline':112.,'command_deadline':120.}]
            if delegated=='idle':r.report['commands'][-1]['finish']=0.
            else:r.active[999]=SimpleNamespace(pid=999)
        close=r.ops.close;scan=hosted.core.live_sizes;observations=[];log_handles=[]
        original_open=Path.open
        def opened(path,*args,**kwargs):
            stream=original_open(path,*args,**kwargs)
            if path.parent==owner.out and args and args[0]=='wb':log_handles.append(stream)
            return stream
        def closed(process):
            close(process)
            r.ops.t=closed_at;r.next_scan=0.
            if owner_limit is not None:owner.limit=owner_limit
            row=owner.report['commands'][-1]
            if fault=='unknown':owner.unknown_spawn=True
            if fault=='active':owner.active[999]=SimpleNamespace(pid=999)
            if fault=='identity':row['pgid']=999
            if fault=='unreaped':row['stop']['leader_reaped']=False
            if fault=='unconfirmed':row['stop']['group_absent']=False
            if fault=='unattempted':row['stop']['attempted']=False
            if fault=='absence-cache':owner.absent_groups.clear()
            if fault=='close':raise OSError('synthetic pipe close failure')
            if fault=='cancel':r.signal()
        def scanned(*args,**kwargs):
            if r.ops.t>=closed_at:
                context=getattr(owner,'_finalizing_success',None)
                if context is not None:
                    self.assertEqual(len(log_handles),2)
                    self.assertTrue(all(stream.closed for stream in log_handles))
                observations.append((args[3],context))
                r.ops.t+=scan_seconds
            return scan(*args,**kwargs)
        owner.accept_nonzero_exit=lambda *_:fault=='accepted-nonzero'
        with patch.object(r.ops,'close',side_effect=closed), \
             patch.object(Path,'open',opened), \
             patch.object(hosted.core,'live_sizes',side_effect=scanned):
            try:
                owner.command('boot-ready',['/usr/bin/xcrun','simctl','bootstatus',r.owned,'-b'],120)
                succeeded=True
            except RuntimeError:succeeded=False
        self.assertIsNone(getattr(owner,'_finalizing_success',None))
        row=owner.report['commands'][-1]
        self.assertEqual((row['work_deadline'],row['command_deadline'],row['stop_reserve_seconds']),(112.,120.,8))
        self.assertEqual(len(r.ops.processes),1)
        return r,owner,row,observations,succeeded

    def test_closed_success_accounting_can_finish_after_work_before_original_total(self):
        r,owner,row,scans,ok=self.final_accounting_command()
        self.assertTrue(ok);self.assertEqual(row['outcome'],'completed')
        self.assertEqual(len(scans),1);self.assertAlmostEqual(scans[0][0],116.4)
        self.assertIs(scans[0][1][0],row);self.assertIs(scans[0][1][1],r.ops.processes[0])
        self.assertAlmostEqual(row['finish'],112.6)
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertEqual(row['stop']['signals'],[]);self.assertFalse(r.active)
        sample=r.report['resources'][-1]
        self.assertGreaterEqual(sample['entries'],2)
        self.assertEqual(sample['scan']['requested_scan_seconds'],5)
        # Context ends with this checkpoint; later work cannot reuse its allowance.
        with self.assertRaisesRegex(RuntimeError,'Output scan deadline exceeded'):
            r.report['commands'].append({'id':'new','work_deadline':112.,'command_deadline':120.})
            r.monitor()

    def test_closed_child_accounting_uses_total_without_leaking_into_idle_parent(self):
        r,owner,row,scans,ok=self.final_accounting_command(delegated='idle')
        self.assertTrue(ok);self.assertIsNot(owner,r)
        self.assertAlmostEqual(scans[0][0],116.4)
        self.assertIs(scans[0][1][0],row)
        self.assertIsNone(getattr(r,'_finalizing_success',None))
        self.assertEqual((owner.limit,r.limit),(1380.,1380.))
        r.monitor()
        self.assertAlmostEqual(r.report['resources'][-1]['scan']['deadline_elapsed'],117.6)

    def test_closed_accounting_keeps_total_scan_owner_and_parent_deadlines(self):
        cases=[('total',dict(closed_at=119.,scan_seconds=1.),120.),
               ('scan',dict(scan_seconds=5.),116.4),
               ('owner',dict(owner_limit=112.),112.),
               ('parent',dict(delegated=True),112.)]
        for name,options,end in cases:
            with self.subTest(name=name):
                old=self.root;self.root=old/name;self.root.mkdir()
                try:
                    r,owner,row,scans,ok=self.final_accounting_command(**options)
                    self.assertFalse(ok);self.assertIn('finalization_error',row)
                    self.assertAlmostEqual(scans[0][0],end)
                    self.assertIsNotNone(scans[0][1])
                    self.assertEqual(row['outcome'],'failed')
                finally:self.root=old

    def test_final_accounting_never_uses_receipt_only_or_unverified_closure(self):
        for fault in ('accepted-nonzero','unknown','active','identity','unreaped','unconfirmed','unattempted','absence-cache','close','cancel'):
            with self.subTest(fault=fault):
                old=self.root;self.root=old/fault;self.root.mkdir()
                try:
                    r,owner,row,scans,ok=self.final_accounting_command(fault=fault)
                    self.assertFalse(ok);self.assertEqual(row['outcome'],'failed')
                    for end,context in scans:
                        self.assertEqual(end,112.);self.assertIsNone(context)
                    if fault in ('close','cancel'):self.assertEqual(scans,[])
                finally:self.root=old
        r=self.runner();r.ops.t=111.4
        r.report['commands']=[{'id':'boot-ready','pgid':123,'returncode':0,
            'work_deadline':112.,'command_deadline':120.,'stop':{
                'attempted':True,'leader_reaped':True,'group_absent':True},
            '_finalizing_success':True}]
        r.absent_groups.add(123)
        with patch.object(hosted.core.shutil,'disk_usage',side_effect=lambda _: (
                setattr(r.ops,'t',112.) or SimpleNamespace(free=32*hosted.core.GIB))):
            with self.assertRaisesRegex(RuntimeError,'Output scan deadline exceeded'):r.monitor()
        self.assertEqual(r.report['resource_scan_failure']['deadline_elapsed'],112.)

    def test_final_accounting_context_is_conditional_and_cleared_on_base_exception(self):
        r=self.runner();original=r.checkpoint;seen=[]
        def checkpoint(**kwargs):
            context=getattr(r,'_finalizing_success',None)
            if context is not None:
                seen.append(context);raise KeyboardInterrupt('synthetic cancellation')
            return original(**kwargs)
        with patch.object(r,'checkpoint',side_effect=checkpoint):
            with self.assertRaises(RuntimeError):r.command('normal',['synthetic'],120)
        self.assertEqual(len(seen),1);self.assertIsNone(r._finalizing_success)
        self.assertIn('KeyboardInterrupt',r.report['commands'][-1]['finalization_error'])
        # A fast command does not force another resource sample at finalization.
        r.command('normal-again',['synthetic'],120)
        self.assertIsNone(r._finalizing_success)
        self.assertEqual(len(r.report['resources']),3)

    def test_boot_scan_15_requires_active_exact_owned_wait_and_keeps_restart_disabled(self):
        r=self.runner();r.owned='10000000-0000-0000-0000-000000000001'
        argv=['/usr/bin/xcrun','simctl','bootstatus',r.owned,'-b']
        row={'id':'boot-ready','argv':argv,'pgid':123,'work_deadline':112.}
        r.report['commands'].append(row);observed=[]
        def scan(*args,**kwargs):
            observed.append((args[3],kwargs['allow_xcresult_restart'],kwargs['allow_products_restart']))
            return {'logical':0,'allocated':0,'entries':0,'xcresults':{}}
        with patch.object(hosted.core,'live_sizes',side_effect=scan):
            r.monitor()  # Admission has no active owned process.
            r.active[123]=SimpleNamespace(pid=123);r.monitor()
            r.active[123]=SimpleNamespace(pid=456);r.monitor()
            r.active[123]=SimpleNamespace(pid=123);row['finish']=0.;r.monitor();del row['finish']
            row['argv']=argv[:-2]+['unowned','-b'];r.monitor();row['argv']=argv
            row['id']='boot';r.monitor();row['id']='boot-ready'
            r.owned=None;r.monitor();r.owned=argv[3]
            row['work_deadline']=7.;r.monitor();row['work_deadline']=112.
            r.limit=4.;r.monitor();r.limit=1380.
            probe=SimpleNamespace(t0=0.,limit=60.,report={'commands':[dict(row)]},
                                  active={123:SimpleNamespace(pid=123)},owned=r.owned)
            r.monitor(command_owner=probe)
        self.assertEqual(observed,[(end,False,False) for end in [5.,15.,5.,5.,5.,5.,5.,7.,4.,5.]])
        self.assertEqual((r.limit,r.final,hosted.core.CAPS['scan_seconds'],hosted.core.CAPS['phase_scan_seconds']),
                         (1380.,1500.,5,30))
        self.assertEqual(r.ops.processes,[])

    def test_boot_scan_completes_full_uncached_traversal_after_six_second_span(self):
        r=self.runner(Ops({'delay':6.}));r.owned='10000000-0000-0000-0000-000000000001'
        payload=b'complete synthetic source';(r.out/'synthetic.bin').write_bytes(payload)
        real=hosted.core.os.scandir;delayed=False
        def scan(fd):
            nonlocal delayed
            value=real(fd)
            if r.active and not delayed:delayed=True;r.ops.t+=6.
            return value
        with patch.object(hosted.core.os,'scandir',side_effect=scan):
            hosted.core.Recovery.sim(r,'boot-ready','bootstatus',r.owned,'-b',cap=120)
        self.assertTrue(delayed);self.assertNotIn('resource_scan_failure',r.report)
        self.assertGreaterEqual(r.report['resources'][-1]['logical'],len(payload))
        self.assertGreaterEqual(r.report['resources'][-1]['entries'],2)
        row=r.report['commands'][0]
        self.assertEqual((row['work_deadline'],row['command_deadline'],row['returncode']),(112.,120.,0))
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertEqual(len(r.ops.processes),1);self.assertFalse(r.active)

    @contextlib.contextmanager
    def delayed_boot_stat(self, r, delay, *, repeat=False, cancel=False):
        """Delay one real no-follow file stat using only the injected clock."""
        payload=r.out/'scan-payload.bin';payload.write_bytes(b'complete accounting\n'*512)
        original=hosted.core.os.scandir;calls=[]
        @contextlib.contextmanager
        def scan(fd):
            with original(fd) as children:
                def entries():
                    for child in children:
                        def read(*,follow_symlinks,child=child):
                            if child.name==payload.name and r.active and (repeat or not calls):
                                calls.append((r.ops.now(),follow_symlinks))
                                r.ops.t+=delay
                                if cancel:r.interrupted=True
                            return child.stat(follow_symlinks=follow_symlinks)
                        yield SimpleNamespace(name=child.name,stat=read)
                yield entries()
        with patch.object(hosted.core.os,'scandir',side_effect=scan):
            yield calls,payload

    def test_hosted_boot_scan_300_requires_exact_owned_context(self):
        r=self.runner(execution_profile='hosted-intel-v1')
        r.owned='10000000-0000-0000-0000-000000000001'
        argv=['/usr/bin/xcrun','simctl','bootstatus',r.owned,'-b']
        row={'id':'boot-ready','argv':argv,'pgid':123,'work_deadline':592.}
        r.report['commands'].append(row);observed=[]
        def scan(*args,**kwargs):
            observed.append((args[3],kwargs['allow_xcresult_restart'],kwargs['allow_products_restart']))
            return {'logical':0,'allocated':0,'entries':0,'xcresults':{}}
        with patch.object(hosted.core,'live_sizes',side_effect=scan):
            r.monitor()
            r.active[123]=SimpleNamespace(pid=123);r.monitor()
            r.active[123]=SimpleNamespace(pid=456);r.monitor()
            r.active[123]=SimpleNamespace(pid=123);row['finish']=0.;r.monitor();del row['finish']
            row['argv']=argv[:-2]+['unowned','-b'];r.monitor();row['argv']=argv
            row['id']='boot';r.monitor();row['id']='boot-ready'
            r.owned=None;r.monitor();r.owned=argv[3]
            row['work_deadline']=7.;r.monitor();row['work_deadline']=592.
            r.limit=4.;r.monitor();r.limit=5640.
            probe=SimpleNamespace(t0=0.,limit=60.,report={'commands':[dict(row)]},
                                  active={123:SimpleNamespace(pid=123)},owned=r.owned)
            r.monitor(command_owner=probe)
            row['id']='phase-prepare';r.monitor()
        self.assertEqual(observed,[(end,False,False) for end in [5.,300.,5.,5.,5.,5.,5.,7.,4.,5.]]
                         +[(30.,True,True)])
        self.assertEqual((r.limit,r.final),(5640.,6000.))
        self.assertEqual((hosted.core.CAPS['scan_seconds'],hosted.core.CAPS['phase_scan_seconds'],
                          hosted.core.CAPS['boot_scan_seconds']),(5,30,15))
        self.assertEqual(r.ops.processes,[])

    def test_hosted_boot_scan_completes_full_traversal_after_26_second_stat(self):
        r=self.runner(Ops({'delay':26.}),execution_profile='hosted-intel-v1')
        r.owned='10000000-0000-0000-0000-000000000001'
        with self.delayed_boot_stat(r,26.) as (calls,payload):
            r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
        self.assertEqual(len(calls),1);self.assertFalse(calls[0][1])
        scans=[x for x in r.report['resources'] if x['scan']['requested_scan_seconds']==300]
        self.assertEqual(len(scans),1)
        self.assertEqual(scans[0]['scan']['traversal_duration_seconds'],26.)
        self.assertEqual(scans[0]['entries'],4)
        self.assertGreaterEqual(scans[0]['logical'],payload.stat().st_size)
        self.assertGreaterEqual(scans[0]['allocated'],payload.stat().st_blocks*512)
        self.assertNotIn('resource_scan_failure',r.report)
        row=r.report['commands'][0]
        self.assertEqual((row['requested_cap_seconds'],row['work_deadline'],row['command_deadline'],
                          row['stop_reserve_seconds'],row['returncode']),(600,592.,600.,8,0))
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertEqual(len(r.ops.processes),1);self.assertEqual(r.ops.signals,[])
        self.assertFalse(r.active);self.assertEqual((r.t0,r.limit,r.final),(0,5640,6000))

    def test_default_boot_scan_still_rejects_26_second_stat(self):
        ops=Ops({'delay':float('inf'),'exit':-15})
        r=hosted.core.Recovery(ops,self.root/'portable',
                              {'runtime':'synthetic-runtime','device_type':'synthetic-device'},
                              {'machine':'arm64'},'test',0,
                              candidate=self.root/'source',source_manifest={})
        r.owned='10000000-0000-0000-0000-000000000001'
        with self.delayed_boot_stat(r,26.) as (calls,_):
            with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):
                r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
        self.assertEqual(len(calls),1)
        failure=r.report['resource_scan_failure'];row=r.report['commands'][0]
        self.assertEqual(failure['requested_scan_seconds'],15)
        self.assertTrue(failure['partial_counts_are_not_valid_accounting'])
        self.assertEqual((row['work_deadline'],row['command_deadline']),(112.,120.))
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertFalse(r.active);self.assertEqual((r.t0,r.limit,r.final),(0,1380,1500))

    def test_hosted_boot_scan_over_300_fails_once_and_stops_owned_process(self):
        r=self.runner(Ops({'delay':float('inf'),'exit':-15}),execution_profile='hosted-intel-v1')
        r.owned='10000000-0000-0000-0000-000000000001'
        with self.delayed_boot_stat(r,300.25) as (calls,_):
            with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):
                r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
        failure=r.report['resource_scan_failure'];row=r.report['commands'][0]
        self.assertEqual(len(calls),1);self.assertEqual(failure['requested_scan_seconds'],300)
        self.assertEqual(failure['deadline_elapsed']-failure['started_elapsed'],300)
        self.assertEqual(failure['traversal']['last_operation']['operation'],'entry_stat')
        self.assertEqual(failure['traversal']['last_operation']['duration_seconds'],300.25)
        self.assertTrue(failure['partial_counts_are_not_valid_accounting'])
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertEqual(row['stop']['signals'],[15]);self.assertLess(row['finish'],600.)
        self.assertEqual(len(r.ops.processes),1);self.assertFalse(r.active)

    def test_hosted_boot_scan_late_stat_keeps_command_and_global_deadlines(self):
        for name,start,wakeup,work,deadline in [('command',0.,590.,592.,600.),
                                                 ('global',5560.,5630.,5632.,5640.)]:
            with self.subTest(name=name):
                r=self.runner(Ops({'delay':float('inf'),'exit':-15}),
                              execution_profile='hosted-intel-v1',label=name)
                r.owned='10000000-0000-0000-0000-000000000001';r.ops.t=start
                r.ops.on_spawn=lambda argv:setattr(r.ops,'t',wakeup)
                with self.delayed_boot_stat(r,2.25):
                    with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):
                        r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
                failure=r.report['resource_scan_failure'];row=r.report['commands'][0]
                self.assertEqual((failure['requested_scan_seconds'],failure['started_elapsed'],
                                  failure['deadline_elapsed'],failure['finished_elapsed']),
                                 (300,wakeup,work,wakeup+2.25))
                self.assertEqual((row['work_deadline'],row['command_deadline'],row['stop_reserve_seconds']),
                                 (work,deadline,8))
                self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
                self.assertLess(row['finish'],deadline);self.assertFalse(r.active)
                self.assertEqual((r.t0,r.limit,r.final),(0,5640,6000))

    def test_hosted_repeated_boot_scans_cannot_renew_original_command(self):
        r=self.runner(Ops({'delay':float('inf'),'exit':-15}),execution_profile='hosted-intel-v1')
        r.owned='10000000-0000-0000-0000-000000000001'
        with self.delayed_boot_stat(r,26.,repeat=True) as (calls,_):
            with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):
                r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
        self.assertGreaterEqual(len(calls),20)
        scans=[x for x in r.report['resources'] if x['scan']['requested_scan_seconds']==300]
        self.assertGreaterEqual(len(scans),19)
        self.assertTrue(all(x['scan']['deadline_elapsed']<=592 for x in scans))
        failure=r.report['resource_scan_failure'];row=r.report['commands'][0]
        self.assertEqual((failure['requested_scan_seconds'],failure['deadline_elapsed']),(300,592.))
        self.assertEqual((row['work_deadline'],row['command_deadline'],row['stop_reserve_seconds']),
                         (592.,600.,8))
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertGreaterEqual(row['finish'],592.);self.assertLess(row['finish'],600.)
        self.assertEqual(row['stop']['signals'],[15]);self.assertEqual(len(r.ops.processes),1)
        self.assertFalse(r.active);self.assertEqual((r.t0,r.limit,r.final),(0,5640,6000))

    def test_hosted_boot_scan_cancellation_still_closes_owned_process(self):
        r=self.runner(Ops({'delay':float('inf'),'exit':-15}),execution_profile='hosted-intel-v1')
        r.owned='10000000-0000-0000-0000-000000000001'
        with self.delayed_boot_stat(r,26.,cancel=True) as (calls,_):
            with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):
                r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
        self.assertEqual(len(calls),1);row=r.report['commands'][0]
        self.assertIn('Interrupted',row['error'])
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertEqual(row['stop']['signals'],[15]);self.assertFalse(r.active)
        self.assertEqual((r.t0,r.limit,r.final),(0,5640,6000))

    def test_boot_scan_over_15_fails_once_and_stops_owned_process(self):
        r=self.runner(Ops({'delay':float('inf')}));r.owned='10000000-0000-0000-0000-000000000001'
        real=hosted.core.os.scandir;delays=[]
        def scan(fd):
            value=real(fd)
            if r.active:delays.append(r.ops.t);r.ops.t+=15.25
            return value
        with patch.object(hosted.core.os,'scandir',side_effect=scan):
            with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):
                hosted.core.Recovery.sim(r,'boot-ready','bootstatus',r.owned,'-b',cap=120)
        failed=r.report['resource_scan_failure'];row=r.report['commands'][0]
        self.assertEqual(len(delays),1);self.assertEqual(failed['requested_scan_seconds'],15)
        self.assertEqual(failed['deadline_elapsed']-failed['started_elapsed'],15)
        self.assertTrue(failed['partial_counts_are_not_valid_accounting'])
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertLess(r.ops.t,120.);self.assertEqual(len(r.ops.processes),1);self.assertFalse(r.active)

    def test_boot_scan_15_is_clipped_to_original_work_deadline_and_stop_reserve(self):
        r=self.runner(Ops({'delay':float('inf')}));r.owned='10000000-0000-0000-0000-000000000001'
        r.ops.on_spawn=lambda argv:setattr(r.ops,'t',110.)
        real=hosted.core.os.scandir;delayed=False
        def scan(fd):
            nonlocal delayed
            value=real(fd)
            if r.active and not delayed:delayed=True;r.ops.t+=2.25
            return value
        with patch.object(hosted.core.os,'scandir',side_effect=scan):
            with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):
                hosted.core.Recovery.sim(r,'boot-ready','bootstatus',r.owned,'-b',cap=120)
        failed=r.report['resource_scan_failure'];row=r.report['commands'][0]
        self.assertEqual((failed['started_elapsed'],failed['deadline_elapsed'],failed['finished_elapsed']),
                         (110.,112.,112.25))
        self.assertEqual(failed['requested_scan_seconds'],15)
        self.assertEqual((row['work_deadline'],row['command_deadline']),(112.,120.))
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertLess(r.ops.t,120.);self.assertFalse(r.active)

    def test_phase_scan_measured_duration_succeeds_only_under_new_ceiling(self):
        for ceiling,success in [(15,False),(30,True)]:
            with self.subTest(ceiling=ceiling):
                parent=self.root;self.root=parent/str(ceiling);self.root.mkdir()
                try:r=self.runner()
                finally:self.root=parent
                payload=b'exact complete accounting';(r.out/'source.bin').write_bytes(payload)
                r.report['commands'].append({'id':'phase-export','work_deadline':592.})
                real=hosted.core.os.scandir;delayed=[False]
                def scan(fd):
                    result=real(fd)
                    if not delayed[0]:delayed[0]=True;r.ops.t+=16.848
                    return result
                with patch.dict(hosted.core.CAPS,phase_scan_seconds=ceiling), \
                        patch.object(hosted.core.os,'scandir',side_effect=scan):
                    if success:r.monitor()
                    else:
                        with self.assertRaisesRegex(RuntimeError,'Output scan deadline exceeded'):r.monitor()
                if success:
                    row=r.report['resources'][-1];metrics=row['scan']
                    self.assertGreaterEqual(row['logical'],len(payload))
                    self.assertGreaterEqual(row['entries'],2)
                    self.assertEqual(metrics['duration_seconds'],16.848)
                    self.assertEqual(metrics['traversal_duration_seconds'],16.848)
                    self.assertEqual(metrics['requested_scan_seconds'],30)
                    self.assertEqual(metrics['deadline_elapsed'],30)
                    self.assertEqual(metrics['encounter_count'],row['entries'])
                    self.assertGreater(metrics['operation_count'],metrics['encounter_count'])
                    self.assertEqual(metrics['traversal_attempts'],1)
                    self.assertEqual(set(metrics),{'started_elapsed','deadline_elapsed',
                        'requested_scan_seconds','duration_seconds','traversal_duration_seconds',
                        'operation_count','encounter_count','traversal_attempts','max_depth'})
                    self.assertTrue(all(type(v) in (int,float) for v in metrics.values()))
                    self.assertLess(len(json.dumps(metrics)),512)
                    self.assertEqual(r.next_scan,17.848)
                else:
                    self.assertEqual(r.report['resources'],[])
                    self.assertEqual(r.report['resource_scan_failure']['requested_scan_seconds'],15)
                self.assertEqual(r.ops.processes,[])

    def test_phase_scan_exact_new_ceiling_rejects_without_partial_success(self):
        r=self.runner();r.report['commands'].append({'id':'phase-export','work_deadline':592.})
        real=hosted.core.os.scandir;calls=[]
        def scan(fd):
            result=real(fd);calls.append(fd);r.ops.t+=30.;return result
        with patch.object(hosted.core.os,'scandir',side_effect=scan):
            with self.assertRaisesRegex(RuntimeError,'Output scan deadline exceeded'):r.monitor()
        self.assertEqual(len(calls),1);self.assertEqual(r.report['resources'],[])
        self.assertEqual(r.next_scan,0)
        self.assertEqual(r.report['resource_scan_failure']['deadline_elapsed'],30.)
        self.assertTrue(r.report['resource_scan_failure']['partial_counts_are_not_valid_accounting'])

    def test_phase_scan_cooperative_overshoot_keeps_failed_totals_and_never_renews(self):
        r=self.runner();r.report['commands'].append({'id':'phase-export','work_deadline':592.})
        real=hosted.core.os.scandir;calls=0
        def scan(fd):
            nonlocal calls
            calls+=1;value=real(fd);r.ops.t+=30.25;return value
        with patch.object(hosted.core.os,'scandir',side_effect=scan):
            with self.assertRaisesRegex(RuntimeError,'Output scan deadline exceeded'):r.monitor()
        row=r.report['resource_scan_failure']
        self.assertEqual(calls,1)
        self.assertEqual((row['started_elapsed'],row['deadline_elapsed'],row['finished_elapsed']),(0.,30.,30.25))
        self.assertEqual(row['requested_scan_seconds'],30)
        self.assertEqual(row['traversal']['last_operation']['operation'],'scandir_open')
        self.assertEqual(row['traversal']['partial_totals']['entries'],0)
        self.assertTrue(row['partial_counts_are_not_valid_accounting'])
        self.assertEqual((r.report['resources'],r.next_scan),([],0))
        self.assertEqual(r.ops.processes,[])

    def test_phase_scan_actual_command_clips_30_to_original_work_and_stop_reserve(self):
        r=self.runner(Ops({'delay':float('inf')}));real=hosted.core.os.scandir;delayed=False
        r.ops.on_spawn=lambda argv:setattr(r.ops,'t',50.)
        def scan(fd):
            nonlocal delayed
            value=real(fd)
            if r.active and not delayed:delayed=True;r.ops.t+=2.25
            return value
        with patch.object(hosted.core.os,'scandir',side_effect=scan):
            with self.assertRaisesRegex(RuntimeError,'phase-export failed'):
                r.command('phase-export',['synthetic-only'],60)
        row=r.report['commands'][0];failed=r.report['resource_scan_failure']
        self.assertTrue(delayed);self.assertEqual(len(r.ops.processes),1)
        self.assertEqual((row['work_deadline'],row['command_deadline']),(52.,60.))
        self.assertEqual((failed['started_elapsed'],failed['deadline_elapsed'],failed['finished_elapsed']),(50.,52.,52.25))
        self.assertEqual(failed['requested_scan_seconds'],30)
        self.assertTrue(failed['partial_counts_are_not_valid_accounting'])
        self.assertEqual(row['stop']['signals'],[15])
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertLess(r.ops.t,60.);self.assertEqual((r.limit,r.final),(1380.,1500.))
        self.assertFalse(r.active);self.assertFalse(r.unknown_spawn)

    def test_combined_phase30_rescan_uses_same_original_command_deadline(self):
        for name,work,success,passes in [('phase-export',592.,True,2),
                ('selected-tests',592.,False,1),('phase-export',10.,False,2)]:
            with self.subTest(name=name,work=work):
                parent=self.root;self.root=parent/(name+'-'+str(work));self.root.mkdir()
                try:r=self.runner()
                finally:self.root=parent
                target=r.out/'Tests.xcresult'/'Data'/'_tmp.IJNVOw'
                target.parent.mkdir(parents=True);target.write_bytes(b'transient')
                r.report['commands'].append({'id':name,'pgid':123,'work_deadline':work})
                r.active[123]=SimpleNamespace(pid=123)
                root_passes=[0];vanished=[False];real=os.scandir
                def entry_stat(entry,*,follow_symlinks):
                    if entry.name==target.name and not vanished[0]:
                        vanished[0]=True;target.unlink()
                    return entry.stat(follow_symlinks=follow_symlinks)
                @contextlib.contextmanager
                def scan(fd):
                    info=os.fstat(fd)
                    if [info.st_dev,info.st_ino]==r.output_id:
                        root_passes[0]+=1;r.ops.t+=6.
                    with real(fd) as it:
                        yield (SimpleNamespace(name=e.name,
                            stat=lambda *,follow_symlinks,e=e:entry_stat(e,follow_symlinks=follow_symlinks),
                            is_file=lambda *,follow_symlinks,e=e:e.is_file(follow_symlinks=follow_symlinks)) for e in it)
                with patch.object(hosted.core.os,'scandir',side_effect=scan):
                    if success:r.monitor()
                    else:
                        with self.assertRaisesRegex(RuntimeError,'Output scan deadline exceeded'):r.monitor()
                self.assertEqual(root_passes[0],passes);self.assertEqual(r.ops.t,6.*passes)
                if success:
                    row=r.report['resources'][-1];self.assertEqual(row['complete_scan_attempts'],2)
                    self.assertEqual(row['elapsed'],12.);self.assertEqual(r.next_scan,13.)
                else:
                    self.assertEqual(r.report['resources'],[]);self.assertEqual(r.next_scan,0)
                    failed=r.report['resource_scan_failure']
                    self.assertEqual(failed['deadline_elapsed'],min(work,30. if name=='phase-export' else 5.))
                    self.assertTrue(failed['partial_counts_are_not_valid_accounting'])
                self.assertEqual(r.ops.processes,[])

    def test_biometric_bridge_checkpoint_binds_primary_writer_and_both_deadlines(self):
        cases=[('active',10.,3.,True,True,3.),('active',2.,10.,True,True,2.),
               ('active',10.,10.,True,True,5.),('ended',10.,3.,True,False,3.),
               ('absent',10.,3.,True,False,3.),('unowned',10.,3.,True,False,3.),
               ('wrong-pid',10.,3.,True,False,3.),('active',10.,3.,False,False,3.),
               ('unrelated-report',10.,3.,True,False,3.),('other-command',10.,3.,True,False,3.)]
        for index,(state,primary_work,child_work,linked,expected,end) in enumerate(cases):
            with self.subTest(state=state,primary_work=primary_work,child_work=child_work):
                root=self.root;self.root=root/str(index);self.root.mkdir()
                try:r=self.runner()
                finally:self.root=root
                primary={'id':'selected-tests','pgid':123,'work_deadline':primary_work}
                if state=='ended':primary['finish']=0.
                if state=='other-command':primary['id']='initial-runtimes'
                if state!='absent':r.report['commands']=[primary]
                if state!='unowned':r.active[123]=SimpleNamespace(pid=456 if state=='wrong-pid' else 123)
                report={'commands':[{'id':'biometric-1-match','pgid':456,'work_deadline':child_work}]}
                r.report['biometric_bridge']=report
                bridge=SimpleNamespace(parent=r if linked else object(),ops=r.ops,t0=r.t0,
                    limit=50.,report=copy.deepcopy(report) if state=='unrelated-report' else report,
                    active={456:SimpleNamespace(pid=456)})
                def checkpoint(*,force_resources=False):
                    r.checkpoint(force_resources=force_resources,command_owner=bridge)
                def scan(root,pin,now,deadline,check,*,observation,allow_xcresult_restart,allow_products_restart):
                    self.assertEqual(allow_xcresult_restart,expected);self.assertEqual(deadline,end)
                    self.assertEqual(allow_products_restart,expected)
                    return {'logical':0,'allocated':0,'entries':0,'xcresults':{}}
                with patch.object(hosted.core,'live_sizes',side_effect=scan):
                    checkpoint(force_resources=True)
                self.assertEqual(len(r.report['resources']),1);self.assertEqual(r.ops.processes,[])

    def test_scan_policy_clips_allowance_to_global_and_pending_command_work(self):
        r=self.runner();deadlines=[]
        def scan(root,identity,now,deadline,checkpoint,*,observation,allow_xcresult_restart,allow_products_restart):
            deadlines.append(deadline)
            return {'logical':0,'allocated':0,'entries':0,'xcresults':{}}
        with patch.object(hosted.core,'live_sizes',side_effect=scan):
            r.monitor()
            r.report['commands'].append({'work_deadline':3,'command_deadline':11})
            r.monitor()  # Includes admission before Popen, not only an active PID.
            r.report['commands'][-1]['finish']=0
            r.monitor()
            r.limit=2;r.monitor()
        self.assertEqual(deadlines,[5,3,5,2])
        self.assertEqual(r.next_scan,1)
        self.assertEqual(r.ops.processes,[])

    def test_scan_policy_delayed_disk_read_cannot_publish_or_restart_budget(self):
        r=self.runner()
        def usage(_):
            r.ops.t+=5
            return SimpleNamespace(free=32*hosted.core.GIB)
        with patch.object(hosted.core.shutil,'disk_usage',side_effect=usage), \
             patch.object(hosted.core,'live_sizes') as scan:
            with self.assertRaisesRegex(RuntimeError,'Output scan deadline exceeded'):r.monitor()
            first=copy.deepcopy(r.report['resource_scan_failure'])
            with self.assertRaisesRegex(RuntimeError,'Output scan deadline exceeded'):r.monitor()
            scan.assert_not_called()
        self.assertEqual(r.report['resource_scan_failure'],first)
        self.assertEqual(first['stage'],'free_space_before')
        self.assertEqual((first['started_elapsed'],first['deadline_elapsed'],first['finished_elapsed']),(0,5,5))
        self.assertTrue(first['partial_counts_are_not_valid_accounting'])
        self.assertEqual(r.report['resources'],[]);self.assertEqual(r.next_scan,0)
        self.assertEqual(r.ops.processes,[])

    def test_scan_policy_late_final_disk_read_rejects_completed_traversal(self):
        r=self.runner();calls=0
        def usage(_):
            nonlocal calls
            calls+=1
            if calls==2:r.ops.t=5
            return SimpleNamespace(free=32*hosted.core.GIB)
        with patch.object(hosted.core.shutil,'disk_usage',side_effect=usage):
            with self.assertRaisesRegex(RuntimeError,'Output scan deadline exceeded'):r.monitor()
        failed=r.report['resource_scan_failure']
        self.assertEqual(failed['stage'],'free_space_after')
        self.assertEqual(failed['traversal']['status'],'completed')
        self.assertTrue(failed['partial_counts_are_not_valid_accounting'])
        self.assertEqual(r.report['resources'],[])

    def test_scan_failure_keeps_original_error_and_first_bounded_progress(self):
        r=self.runner();error=PermissionError(errno.EPERM,'synthetic denied')
        def scan(*args,observation,**kwargs):
            observation.update(status='failed',partial_totals={'entries':7,'logical':12,'allocated':512})
            raise error
        with patch.object(hosted.core,'live_sizes',side_effect=scan):
            with self.assertRaises(PermissionError) as caught:r.monitor()
        self.assertIs(caught.exception,error)
        failed=copy.deepcopy(r.report['resource_scan_failure'])
        self.assertEqual(failed['stage'],'traversal')
        self.assertEqual(failed['traversal']['partial_totals']['entries'],7)
        with patch.object(hosted.core,'live_sizes',side_effect=RuntimeError('later diagnostic scan')):
            with self.assertRaisesRegex(RuntimeError,'later diagnostic scan'):r.monitor()
        self.assertEqual(r.report['resource_scan_failure'],failed)
        self.assertEqual(r.report['resources'],[])

    def combined_scan_timeout(self, ops):
        r=self.runner(ops);original=hosted.core.os.scandir;delayed=False
        # A slow spawn returns within the existing cap, leaving two seconds
        # before the command's work deadline and the unchanged eight for stop.
        ops.on_spawn=lambda argv:setattr(ops,'t',50.)
        def scandir(fd):
            nonlocal delayed
            result=original(fd)
            if r.active and not delayed:
                delayed=True;ops.t+=2.
            return result
        with patch.object(hosted.core.os,'scandir',side_effect=scandir):
            with self.assertRaisesRegex(RuntimeError,'combined failed'):
                r.command('combined',['synthetic-only'],60)
        self.assertTrue(delayed)
        row=r.report['commands'][0]
        self.assertEqual(row['error'],"RuntimeError('Output scan deadline exceeded')")
        self.assertEqual((row['work_deadline'],row['command_deadline']),(52.,60.))
        failed=r.report['resource_scan_failure']
        self.assertEqual((failed['started_elapsed'],failed['deadline_elapsed'],failed['finished_elapsed']),(50.,52.,52.))
        self.assertEqual(failed['traversal']['last_operation']['operation'],'scandir_open')
        self.assertEqual(failed['traversal']['partial_totals']['entries'],0)
        self.assertEqual(row['stop']['signals'],[15])
        self.assertEqual(row['stop']['post_term_confirmation']['deadline'],57.)
        self.assertEqual(len(ops.processes),1)
        self.assertEqual(json.loads((r.out/'receipt.json').read_text())['resource_scan_failure'],failed)
        return r,row

    def test_combined_scan_timeout_can_confirm_TERM_without_passing_command(self):
        ops=PostTermOps();r,row=self.combined_scan_timeout(ops)
        self.assertEqual(row['outcome'],'failed')
        self.assertNotIn('stop_error',row)
        self.assertEqual(row['stop']['post_term_confirmation']['status'],'confirmed')
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertFalse(r.active);self.assertLess(ops.t,57.)
        self.assertFalse(r.report['runtime_accepted'])

    def test_combined_scan_timeout_unknown_TERM_preserves_owner_and_blocks_spawn(self):
        ops=PostTermOps(absent_after=float('inf'));r,row=self.combined_scan_timeout(ops)
        self.assertEqual(row['stop']['post_term_confirmation']['status'],'unconfirmed')
        self.assertIn('Stop deadline reached',row['stop_error'])
        self.assertEqual(ops.t,57.);self.assertEqual(len(r.active),1)
        with self.assertRaisesRegex(RuntimeError,'Prior process ownership unresolved'):
            r.command('withheld',['synthetic-only'],60)
        self.assertEqual(len(ops.processes),1);self.assertEqual(len(ops.signals),1)
        self.assertFalse(r.report['runtime_accepted'])

    def test_c12_cancel_during_stdout_finalization_stops_pair(self):
        r=self.runner();original=Path.read_text
        def read(path,*args,**kwargs):
            data=original(path,*args,**kwargs)
            if path==r.out/'1-stdout.log':r.signal()
            return data
        with patch.object(Path,'read_text',read):
            with self.assertRaises(RuntimeError):self.c12_command_pair(r)
        self.assertEqual(len(r.ops.processes),1);row=r.report['commands'][0]
        self.assertEqual(row['outcome'],'failed');self.assertIn('Interrupted',row['finalization_error'])


    def cache_runner(self, plans=(), now=250, deadline=300):
        r=self.runner(Ops(*plans));r.ops.t=now
        r._discovery_original_limit=r.limit;r._discovery_deadline=deadline;r.limit=deadline
        r.report['resolved_profile']={'path':'resolved-profile.json','sha256':'a'*64}
        r.report['host_capability']={'path':'host-capability.json','sha256':'b'*64}
        r.report['discovery_budget']={'status':'active','deadline_elapsed':deadline,
            'requested_seconds':300,'original_work_deadline_elapsed':1380}
        return r

    def test_cache_ready_once_uses_remaining_discovery_window_before_owned_setup(self):
        r=self.cache_runner([{'delay':20}]);events=[]
        r.capture_source=lambda:events.append('source')
        r.discover_profile=lambda:events.append('profile')
        r.check_capability=lambda:events.append('capability')
        r.ops.on_spawn=lambda argv:events.append(tuple(argv))
        def owned_setup():
            events.append('owned-setup')
            self.assertEqual(r.report['runtime_cache_readiness']['status'],'completed')
            self.assertFalse(r.active);self.assertIsNone(r.owned)
            with self.assertRaisesRegex(RuntimeError,'One-shot action already attempted'):
                r.prepare_runtime_cache()
        with patch.object(hosted.core.Recovery,'setup',side_effect=owned_setup):r.setup()
        row=r.report['commands'][0]
        self.assertEqual(events,['source','profile','capability',
            ('/usr/bin/xcrun','simctl','runtime','dyld_shared_cache','update','--all'),'owned-setup'])
        self.assertEqual((row['requested_cap_seconds'],row['work_deadline'],row['command_deadline']),(300,292,300))
        self.assertEqual((r.limit,r.final),(1380,1500));self.assertEqual(len(r.ops.processes),1)
        self.assertEqual(r.report['attempts'],{'runtime-cache-ready':1})
        self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
        self.assertEqual({p.name for p in (r.out/'PhaseLogs').iterdir()},
                         {'runtime-cache-ready-stdout.log','runtime-cache-ready-stderr.log'})

    def test_cache_failure_or_exhausted_budget_never_creates_device_and_keeps_primary(self):
        for fault in ('timeout','nonzero','spawn','stop-only'):
            with self.subTest(fault=fault):
                old=self.root;self.root=old/fault;self.root.mkdir()
                plan={'delay':float('inf')} if fault=='timeout' else {'exit':65} if fault=='nonzero' else {'spawn_error':True} if fault=='spawn' else {}
                plan['output']=[('stdout',b'cache diagnostic')]
                r=self.cache_runner([plan],now=292 if fault=='stop-only' else 290)
                r.capture_source=lambda:None;r.discover_profile=lambda:None;r.check_capability=lambda:None
                with patch.object(hosted.core.Recovery,'setup') as owned:
                    with self.assertRaises(RuntimeError) as failure:r.setup()
                owned.assert_not_called();self.assertFalse(r.create_attempted);self.assertIsNone(r.owned)
                self.assertEqual(r.report['runtime_cache_readiness']['status'],'failed')
                self.assertEqual((r.limit,r.final),(1380,1500))
                self.assertEqual(len(r.ops.processes),0 if fault in ('spawn','stop-only') else 1)
                self.assertNotIn('create',r.report['attempts'])
                if fault in ('timeout','nonzero'):
                    row=r.report['commands'][0]
                    self.assertTrue(row['stop']['leader_reaped'] and row['stop']['group_absent'])
                    self.assertEqual((r.out/'PhaseLogs/runtime-cache-ready-stdout.log').read_bytes(),b'cache diagnostic')
                    self.assertIn('runtime-cache-ready failed',str(failure.exception))
                if fault=='spawn':
                    self.assertTrue(r.unknown_spawn)
                    self.assertIn('runtime-cache-ready failed',str(failure.exception))
                    self.assertIn('startup_log_publication_error',r.report)
                self.root=old

    def test_cache_scope_and_original_global_clipping_do_not_expand_any_budget(self):
        r=self.cache_runner([{'delay':float('inf')}],now=1370,deadline=1380)
        with self.assertRaisesRegex(RuntimeError,'runtime-cache-ready failed'):r.prepare_runtime_cache()
        row=r.report['commands'][0]
        self.assertEqual((row['work_deadline'],row['command_deadline'],r.final),(1372,1380,1500))
        self.assertEqual(row['requested_cap_seconds'],300)
        self.assertTrue(row['stop']['group_absent'] and row['stop']['leader_reaped'])
        self.assertEqual(len(r.ops.processes),1)
        for args in [('runtime','dyld_shared_cache','delete','--all'),('runtime','dyld_shared_cache','update','other')]:
            with self.assertRaisesRegex(RuntimeError,'Unexpected runtime cache'):
                r.sim('runtime-cache-ready',*args)
        self.assertEqual(len(r.ops.processes),1)

    def test_setup_retains_only_exact_cache_and_owned_boot_failure_streams(self):
        r=self.cache_runner([{}, {'delay':float('inf'),'output':[('stdout',b'Waiting for synthetic boot')]}],now=0)
        r.capture_source=lambda:None;r.discover_profile=lambda:None;r.check_capability=lambda:None
        def owned_setup():
            r.owned='10000000-0000-0000-0000-000000000001'
            r.limit=r._discovery_original_limit
            del r._discovery_original_limit;del r._discovery_deadline
            r.sim('boot-ready','bootstatus',r.owned,'-b',cap=120)
        with patch.object(hosted.core.Recovery,'setup',side_effect=owned_setup):
            with self.assertRaisesRegex(RuntimeError,'boot-ready failed'):r.setup()
        rows=r.report['commands']
        self.assertEqual([row['id'] for row in rows],['runtime-cache-ready','boot-ready'])
        self.assertEqual(rows[-1]['requested_cap_seconds'],600)
        self.assertEqual((r.out/'PhaseLogs/boot-ready-stdout.log').read_bytes(),b'Waiting for synthetic boot')
        self.assertEqual(len(r.ops.processes),2)
        private=r.out/'3-stdout.log';private.write_text('private process listing')
        r.report['commands'].append({'id':'ps','argv':['/bin/ps','-axww'],'logs':{'stdout':str(private)}})
        r.retain_startup_logs(2)
        self.assertEqual(private.read_text(),'private process listing')
        self.assertEqual(len(list((r.out/'PhaseLogs').iterdir())),4)

    def test_startup_log_allowlist_rejects_forged_or_unclosed_streams(self):
        for fault in ('argv','private-path','unreaped','log-close','unknown','symlink','size','collision'):
            with self.subTest(fault=fault):
                old=self.root;self.root=old/fault;self.root.mkdir()
                r=self.cache_runner([{'output':[('stdout',b'cache diagnostic')]}])
                r.prepare_runtime_cache();row=r.report['commands'][0]
                private=r.out/'private-ps.log';private.write_text('private process listing')
                if fault=='argv':row['argv']=['/bin/ps','-axww']
                elif fault=='private-path':row['logs']['stdout']=str(private)
                elif fault=='unreaped':row['stop']['leader_reaped']=False
                elif fault=='log-close':row['log_close_errors']={'stdout':'unclosed'}
                elif fault=='unknown':r.unknown_spawn=True
                elif fault=='symlink':
                    path=Path(row['logs']['stdout']);path.unlink();path.symlink_to(private)
                elif fault=='size':row['bytes']['stdout']+=1
                elif fault=='collision':
                    folder=r.out/'PhaseLogs';folder.mkdir();(folder/'runtime-cache-ready-stdout.log').write_text('existing')
                with self.assertRaises(RuntimeError):r.retain_startup_logs(0)
                self.assertEqual(private.read_text(),'private process listing')
                self.assertEqual(len(r.ops.processes),1)
                self.root=old



class RecoveryWorkflowRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='recovery-workflow-retry-')
        self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name).resolve()
        workflow=(HERE.parent/'.github/workflows/ci.yml').read_text()
        step=workflow.split('      - name: One bounded recovery attempt\n',1)[1].split('      - name:',1)[0]
        lines=step.split('        run: |\n',1)[1].splitlines()
        self.assertTrue(lines and all(line.startswith('          ') for line in lines))
        self.script='\n'.join(line[10:] for line in lines)+'\n'
        self.bin=self.root/'bin';self.bin.mkdir()
        fake=self.bin/'python3'
        fake.write_text('''#!/bin/sh
n=$(cat "$FAKE_COUNT_FILE" 2>/dev/null || echo 0)
n=$((n+1))
printf '%s\\n' "$n" > "$FAKE_COUNT_FILE"
printf '%s\\n' "$*" >> "$FAKE_ARGV_FILE"
if [ "$n" -eq 1 ]; then
  if [ "$FAKE_FIRST_MAKE_DIR" = 1 ]; then
    mkdir -p build/RecoveryHosted-123-1
    printf first > build/RecoveryHosted-123-1/marker
  fi
  exit "$FAKE_FIRST_EXIT"
fi
exit "$FAKE_SECOND_EXIT"
''')
        fake.chmod(0o755)

    def run_attempt(self, name, first_exit, second_exit=0, make_dir=0):
        import subprocess
        case=self.root/name;case.mkdir()
        count=case/'count';argv=case/'argv'
        env={**os.environ,'PATH':str(self.bin)+':/usr/bin:/bin','GITHUB_RUN_ID':'123',
             'GITHUB_RUN_ATTEMPT':'1','FAKE_COUNT_FILE':str(count),'FAKE_ARGV_FILE':str(argv),
             'FAKE_FIRST_EXIT':str(first_exit),'FAKE_SECOND_EXIT':str(second_exit),
             'FAKE_FIRST_MAKE_DIR':str(make_dir)}
        result=subprocess.run(['/bin/bash','-c',self.script],cwd=case,env=env,capture_output=True,text=True)
        calls=int(count.read_text()) if count.exists() else 0
        args=argv.read_text().splitlines() if argv.exists() else []
        return result,calls,args,case

    def test_retry_when_first_attempt_makes_no_directory(self):
        result,calls,args,case=self.run_attempt('nodir',1,0)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(calls,2)
        self.assertEqual(args,['-B scripts/recovery_hosted.py --run --profile hosted-intel-v1']*2)
        self.assertFalse((case/'build/RecoveryHosted-123-1-attempt1-failed').exists())

    def test_preserve_first_attempt_only_when_it_exists(self):
        for name,second in [('second-ok',0),('second-fail',1)]:
            with self.subTest(second=second):
                result,calls,_,case=self.run_attempt(name,1,second,make_dir=1)
                self.assertEqual(result.returncode,second,result.stderr)
                self.assertEqual(calls,2)
                marker=case/'build/RecoveryHosted-123-1/attempt1-failed/marker'
                self.assertEqual(marker.read_text(),'first')

    def test_admission_failure_is_not_retried(self):
        result,calls,_,_=self.run_attempt('denied',2,0)
        self.assertEqual(result.returncode,2,result.stderr)
        self.assertEqual(calls,1)


class ResourceAccountingTests(unittest.TestCase):
    """Small filesystem fixtures and fake metadata; no native jobs or signals."""

    def setUp(self):
        stack = self.enterContext(contextlib.ExitStack())
        for name in ('subprocess.Popen', 'os.system', 'os.kill', 'os.killpg'):
            stack.enter_context(patch(name, side_effect=AssertionError('No native operation')))
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp).resolve() / 'owned'
        self.root.mkdir()

    def scan(self, **caps):
        with patch.dict(hosted.core.CAPS, caps):
            return hosted.core.live_sizes(self.root, hosted.core.identity_of(self.root), lambda: 0, 10)

    @staticmethod
    def metadata(*, size=0, blocks=0, directory=False, inode=2):
        return SimpleNamespace(st_dev=1, st_ino=inode,
            st_mode=(stat.S_IFDIR if directory else stat.S_IFREG) | 0o600,
            st_size=size, st_blocks=blocks)

    def fake_scan(self, root_stat, entries, **caps):
        """Keep the production walk/checks, replacing only filesystem reads."""
        children = []
        calls = []
        for name, metadata in entries:
            def read(*, follow_symlinks, metadata=metadata):
                calls.append(follow_symlinks)
                return metadata
            children.append(SimpleNamespace(name=name, stat=read))
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(hosted.core.CAPS, caps))
            stack.enter_context(patch.object(hosted.core, 'identity_of', return_value=[1, 1]))
            opened = stack.enter_context(patch.object(hosted.core.os, 'open', return_value=123))
            stack.enter_context(patch.object(hosted.core.os, 'fstat', return_value=root_stat))
            closed = stack.enter_context(patch.object(hosted.core.os, 'close'))
            stack.enter_context(patch.object(hosted.core.os, 'scandir',
                side_effect=lambda fd: contextlib.nullcontext(iter(children))))
            try:
                result = hosted.core.live_sizes(self.root, [1, 1], lambda: 0, 10)
            finally:
                opened.assert_called_once_with(self.root,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                closed.assert_called_once_with(123)
        self.assertEqual(calls, [False] * len(entries))
        return result

    def sparse(self, path, size=2 * 1024**2):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('wb') as stream:
            stream.truncate(size)
        self.assertEqual(path.stat().st_size, size)
        return path

    def derived_vanish_scan(self, *, relative=None, scenario='absent', entry_kind=None,
                           allow_xcresult_restart=False, allow_products_restart=False, **caps):
        relative=relative or 'DerivedData/Build/Intermediates.noindex/Tripfolio.build/Debug-iphonesimulator/Tripfolio.build/Objects-normal/arm64/OCRService-bf16349b.o.tmp'
        root=Path(tempfile.mkdtemp(dir=self.temp)).resolve();target=root/relative
        target.parent.mkdir(parents=True,exist_ok=True)
        directory=scenario in ('directory','directory_open')
        target.mkdir() if directory else target.symlink_to('missing-target') if scenario=='symlink' or entry_kind=='symlink' else target.write_bytes(b'mutable derived output')
        (root/'retained-output').write_bytes(b'x'*4096)
        if scenario=='late_dense_cap':
            caps['output_bytes']=sum(path.lstat().st_blocks*512 for path in [root]+list(root.rglob('*')) if path!=target)-1
        identity=hosted.core.identity_of(root);observation={};clock=[0.];triggered=[False]
        opened=[];closed=[];absence_stats=[]
        real_scan,real_stat,real_open,real_close,real_fstat=os.scandir,os.stat,os.open,os.close,os.fstat
        def entry_stat(entry,*,follow_symlinks):
            if entry.name==target.name and not triggered[0]:
                triggered[0]=True
                if scenario=='entry_permission':raise PermissionError(errno.EACCES,'synthetic denied')
                if scenario=='entry_eperm':raise PermissionError(errno.EPERM,'synthetic denied')
                if scenario=='entry_other_errno':raise FileNotFoundError(errno.ENOTDIR,'synthetic wrong type')
                if scenario=='directory_open':return entry.stat(follow_symlinks=follow_symlinks)
                target.rmdir() if directory else target.unlink()
                try:return entry.stat(follow_symlinks=follow_symlinks)
                except FileNotFoundError:
                    if scenario=='reappeared':target.write_bytes(b'new entry')
                    if scenario=='root_replaced':root.rename(root.with_name(root.name+'-old'));root.mkdir()
                    if scenario=='parent_replaced':target.parent.rename(target.parent.with_name(target.parent.name+'-old'));target.parent.mkdir()
                    if scenario=='late_entry':clock[0]=10.
                    raise
            return entry.stat(follow_symlinks=follow_symlinks)
        @contextlib.contextmanager
        def entries(fd):
            with real_scan(fd) as iterator:
                entries=sorted(iterator,key=lambda entry:entry.name=='retained-output')
                yield (SimpleNamespace(name=e.name,
                    stat=lambda *,follow_symlinks,e=e:entry_stat(e,follow_symlinks=follow_symlinks),
                    is_file=lambda *,follow_symlinks,e=e:False if scenario=='unknown_kind' and e.name==target.name else e.is_file(follow_symlinks=follow_symlinks),
                    is_dir=lambda *,follow_symlinks,e=e:False if scenario=='unknown_kind' and e.name==target.name else e.is_dir(follow_symlinks=follow_symlinks),
                    is_symlink=lambda e=e:False if scenario=='unknown_kind' and e.name==target.name else e.is_symlink()) for e in entries)
        def metadata(path,*args,**kwargs):
            if path==target.name and kwargs.get('dir_fd') is not None:
                self.assertIs(kwargs.get('follow_symlinks'),False);absence_stats.append(path)
                if scenario=='confirmation_permission':raise PermissionError(errno.EACCES,'synthetic denied')
                if scenario=='confirmation_eperm':raise PermissionError(errno.EPERM,'synthetic denied')
                if scenario=='confirmation_other_errno':raise FileNotFoundError(errno.ENOTDIR,'synthetic wrong type')
                try:return real_stat(path,*args,**kwargs)
                except FileNotFoundError:
                    if scenario=='late_confirmation':clock[0]=10.
                    if scenario=='final_root_replaced':root.rename(root.with_name(root.name+'-old'));root.mkdir()
                    raise
            return real_stat(path,*args,**kwargs)
        def open_fd(path,*args,**kwargs):
            if scenario=='directory_open' and path==target.name:raise FileNotFoundError(errno.ENOENT,'synthetic directory vanished')
            fd=real_open(path,*args,**kwargs);opened.append(fd);return fd
        def close_fd(fd):closed.append(fd);return real_close(fd)
        def fd_stat(fd):
            value=real_fstat(fd)
            if scenario=='fd_replaced' and triggered[0]:
                return SimpleNamespace(st_dev=value.st_dev,st_ino=value.st_ino+1,st_mode=value.st_mode)
            return value
        with patch.dict(hosted.core.CAPS,caps),patch.object(hosted.core.os,'scandir',side_effect=entries), \
             patch.object(hosted.core.os,'stat',side_effect=metadata),patch.object(hosted.core.os,'open',side_effect=open_fd), \
             patch.object(hosted.core.os,'close',side_effect=close_fd),patch.object(hosted.core.os,'fstat',side_effect=fd_stat):
            try:result=hosted.core.live_sizes(root,identity,lambda:clock[0],10,observation=observation,
                                             allow_xcresult_restart=allow_xcresult_restart,
                                             allow_products_restart=allow_products_restart)
            except BaseException as error:result=error
        self.assertTrue(triggered[0]);self.assertCountEqual(opened,closed)
        return result,observation,root,absence_stats,clock[0]

    def test_derived_leaf_stat_race_confirms_absence_and_finishes_actual_accounting(self):
        paths = [
            'DerivedData/Build/Intermediates.noindex/Tripfolio.build/Debug-iphonesimulator/Tripfolio.build/Objects-normal/arm64/OCRService-bf16349b.o.tmp',
            'DerivedData/Index.noindex/DataStore/v5/_strings-252B4LO3KJQZ2.pcm-1XFHK3MYD85V5-a4840fb3',
            'DerivedData/Index.noindex/DataStore/v5/records/AB/Tripfolio-record',
            'DerivedData/ModuleCache.noindex/AB/Tripfolio.pcm',
            'DerivedData/Build/Intermediates.noindex/Tripfolio.swiftdeps',
        ]
        for relative in paths:
            with self.subTest(relative=relative):
                result,observation,root,probes,_=self.derived_vanish_scan(relative=relative)
                self.assertIsInstance(result,dict);self.assertEqual(probes,[Path(relative).name])
                retained=[root]+list(root.rglob('*'))
                self.assertEqual(result['allocated'],sum(p.lstat().st_blocks*512 for p in retained))
                self.assertEqual(result['logical'],sum(p.stat().st_size for p in retained if p.is_file()))
                self.assertEqual(result['entries'],len(retained)) # Includes the vanished encounter.
                self.assertEqual(result['confirmed_absent_derived_entries'],1)
                self.assertEqual(observation['status'],'completed')
                self.assertEqual(observation['last_confirmed_absent_path'],relative)

    def test_derived_leaf_absence_scope_excludes_products_xcresults_and_outside(self):
        for relative in [
                'evidence.xcresult/result.o.tmp', 'Source/input.tmp', 'Cache/Index.noindex/record.tmp',
                'DerivedData/Build/Products/Debug-iphonesimulator/Tripfolio.app/Tripfolio',
                'DerivedData/Build/Products',
                'DerivedData/evidence.xcresult/result.o.tmp',
                'DerivedData/Build/Intermediates.noindex/evidence.xcresult/result.tmp',
                'DerivedData/ModuleCache.noindex/final.xcresult']:
            with self.subTest(relative=relative):
                result,observation,_,probes,_=self.derived_vanish_scan(relative=relative)
                self.assertIsInstance(result,FileNotFoundError);self.assertEqual(probes,[])
                self.assertEqual(observation['status'],'failed')
                self.assertNotIn('confirmed_absent_derived_entries',observation)

    def test_derived_leaf_absence_never_suppresses_permission_or_other_errno(self):
        for relative in [None,'DerivedData/Index.noindex/DataStore/v5/index-record']:
            for scenario in ['entry_permission','entry_other_errno','confirmation_permission','confirmation_other_errno']:
                with self.subTest(relative=relative,scenario=scenario):
                    result,observation,_,_,_=self.derived_vanish_scan(relative=relative,scenario=scenario)
                    self.assertIsInstance(result,OSError);self.assertNotEqual(result.errno,errno.ENOENT)
                    self.assertEqual(observation['status'],'failed')

    def test_derived_leaf_absence_rejects_root_parent_and_descriptor_replacement(self):
        for relative in [None,'DerivedData/ModuleCache.noindex/AB/Tripfolio.pcm']:
            for scenario in ['root_replaced','parent_replaced','fd_replaced','final_root_replaced']:
                with self.subTest(relative=relative,scenario=scenario):
                    result,observation,_,_,_=self.derived_vanish_scan(relative=relative,scenario=scenario)
                    self.assertIsInstance(result,RuntimeError);self.assertIn('replaced',str(result))
                    self.assertEqual(observation['status'],'failed')
                    self.assertNotIn('confirmed_absent_derived_entries',observation)

    def test_derived_leaf_absence_requires_known_leaf_kind_and_strict_directory_open(self):
        for relative in [None,'DerivedData/Index.noindex/DataStore/v5/index-record']:
            for scenario in ['directory','unknown_kind','directory_open']:
                with self.subTest(relative=relative,scenario=scenario):
                    result,observation,_,probes,_=self.derived_vanish_scan(relative=relative,scenario=scenario)
                    self.assertIsInstance(result,(RuntimeError,FileNotFoundError));self.assertEqual(probes,[])
                    self.assertEqual(observation['status'],'failed')

    def test_derived_leaf_reappearance_never_rebinds_or_accepts_partial_scan(self):
        for relative in [None,'DerivedData/Index.noindex/DataStore/v5/index-record']:
            with self.subTest(relative=relative):
                result,observation,_,probes,_=self.derived_vanish_scan(relative=relative,scenario='reappeared')
                self.assertIsInstance(result,RuntimeError);self.assertIn('reappeared',str(result))
                self.assertEqual(len(probes),1);self.assertEqual(observation['status'],'failed')
                self.assertNotIn('confirmed_absent_derived_entries',observation)

    def test_derived_leaf_absence_preserves_encounter_deadline_and_allocation_caps(self):
        for relative,cap in [(None,8),('DerivedData/Index.noindex/DataStore/v5/index-record',4)]:
            with self.subTest(relative=relative):
                result,observation,_,probes,_=self.derived_vanish_scan(relative=relative,scan_entries=cap)
                self.assertIsInstance(result,RuntimeError);self.assertIn('entry cap',str(result));self.assertEqual(probes,[])
                for scenario,expected_probes in [('late_entry',0),('late_confirmation',1)]:
                    with self.subTest(scenario=scenario):
                        result,observation,_,probes,elapsed=self.derived_vanish_scan(relative=relative,scenario=scenario)
                        self.assertIsInstance(result,RuntimeError);self.assertIn('deadline',str(result))
                        self.assertEqual(elapsed,10.);self.assertEqual(len(probes),expected_probes)
                        self.assertEqual(observation['status'],'failed')
                result,observation,_,_,_=self.derived_vanish_scan(relative=relative,scenario='late_dense_cap')
                self.assertIsInstance(result,RuntimeError);self.assertIn('size cap',str(result))
                self.assertEqual(observation['status'],'failed')

    def test_derived_cached_symlink_absence_uses_fresh_nofollow_proof(self):
        for relative in ['DerivedData/ModuleCache.noindex/KEZDL5D6U2O9/OpenGLES-1PP0Q99TYP0SR.pcm.lock',
                         'DerivedData/Index.noindex/DataStore/v5/cache-link']:
            with self.subTest(relative=relative):
                result,observation,root,probes,_=self.derived_vanish_scan(relative=relative,entry_kind='symlink')
                self.assertIsInstance(result,dict);self.assertEqual(probes,[Path(relative).name])
                retained=[root]+list(root.rglob('*'))
                self.assertEqual(result['allocated'],sum(p.lstat().st_blocks*512 for p in retained))
                self.assertEqual(result['logical'],4096)
                self.assertEqual(result['entries'],len(retained)) # Missing link encounter is charged.
                self.assertEqual(result['confirmed_absent_derived_entries'],1)
                self.assertEqual(observation['status'],'completed')
                self.assertEqual(observation['traversal_attempts'],1)

    def test_derived_cached_symlink_absence_keeps_strict_scope(self):
        for relative in ['Source/source-link','Other/cache-link',
                         'DerivedData/Build/Products/App.app/payload-link',
                         'DerivedData/result.xcresult/Data/_tmp.link',
                         'Tests.xcresult/Staging/link']:
            with self.subTest(relative=relative):
                result,observation,_,probes,_=self.derived_vanish_scan(
                    relative=relative,entry_kind='symlink',allow_xcresult_restart=True)
                self.assertIsInstance(result,(FileNotFoundError,RuntimeError));self.assertEqual(probes,[])
                self.assertEqual(observation['status'],'failed')
                self.assertNotIn('confirmed_absent_derived_entries',observation)

    def test_derived_cached_symlink_unknown_kind_and_reappearance_fail(self):
        for scenario in ['unknown_kind','reappeared']:
            with self.subTest(scenario=scenario):
                result,observation,_,probes,_=self.derived_vanish_scan(
                    relative='DerivedData/ModuleCache.noindex/Module.pcm.lock',entry_kind='symlink',scenario=scenario)
                self.assertIsInstance(result,RuntimeError);self.assertEqual(observation['status'],'failed')
                self.assertIn('known permitted' if scenario=='unknown_kind' else 'reappeared',str(result))
                self.assertEqual(len(probes),0 if scenario=='unknown_kind' else 1)
                self.assertNotIn('confirmed_absent_derived_entries',observation)

    def test_derived_cached_symlink_parent_root_and_fd_identity_remain_strict(self):
        for scenario in ['root_replaced','parent_replaced','fd_replaced','final_root_replaced']:
            with self.subTest(scenario=scenario):
                result,observation,_,_,_=self.derived_vanish_scan(
                    relative='DerivedData/ModuleCache.noindex/Module.pcm.lock',entry_kind='symlink',scenario=scenario)
                self.assertIsInstance(result,RuntimeError);self.assertIn('replaced',str(result))
                self.assertEqual(observation['status'],'failed')
                self.assertNotIn('confirmed_absent_derived_entries',observation)

    def test_derived_cached_symlink_permissions_and_non_enoent_remain_strict(self):
        for scenario in ['entry_permission','entry_other_errno','confirmation_permission','confirmation_other_errno']:
            with self.subTest(scenario=scenario):
                result,observation,_,_,_=self.derived_vanish_scan(
                    relative='DerivedData/ModuleCache.noindex/Module.pcm.lock',entry_kind='symlink',scenario=scenario)
                self.assertIsInstance(result,OSError);self.assertNotEqual(result.errno,errno.ENOENT)
                self.assertEqual(observation['status'],'failed')

    def test_derived_cached_symlink_keeps_deadline_encounter_and_disk_caps(self):
        path='DerivedData/ModuleCache.noindex/AB/Module.pcm.lock'
        for cap in [3,4]:
            result,observation,_,_,_=self.derived_vanish_scan(relative=path,entry_kind='symlink',scan_entries=cap)
            self.assertIsInstance(result,RuntimeError);self.assertIn('entry cap',str(result))
            self.assertEqual(observation['encounter_count'],cap+1);self.assertEqual(observation['status'],'failed')
        for scenario in ['late_entry','late_confirmation','late_dense_cap']:
            with self.subTest(scenario=scenario):
                result,observation,_,_,elapsed=self.derived_vanish_scan(relative=path,entry_kind='symlink',scenario=scenario)
                self.assertIsInstance(result,RuntimeError)
                self.assertIn('size cap' if scenario=='late_dense_cap' else 'deadline',str(result))
                self.assertEqual(observation['status'],'failed')
                if scenario!='late_dense_cap':self.assertEqual(elapsed,10.)

    def xcresult_rescan_fixture(self, *, repeated=False, end_first=False,
                                end_second=False, entry_cap=100000, dense_cap=None, staging=False,
                                directory=False, products=False, mixed=False):
        root=Path(tempfile.mkdtemp(dir=self.temp)).resolve()
        data=(root/'DerivedData/Build/Products/Debug-iphonesimulator/Tripfolio.app/PlugIns/TripfolioTests.xctest/Frameworks/TravelCore_61B56BF175111D01_PackageProduct.framework/TravelCore_TravelCore.bundle'
              if products else root/'Tests.xcresult'/('Staging' if staging else 'Data'))
        data.mkdir(parents=True)
        stable=root/'00-stable';stable.write_bytes(b'old')
        first=data/('Info.plist' if products else '9C21B21B-53DF-40FE-85BF-38A7361D7DD0' if staging else '_tmp.IJNVOw')
        first.mkdir() if directory else first.write_bytes(b'first incomplete writer entry')
        second=(root/'Tests.xcresult/Data/_tmp.second' if mixed else
                data/('Other.plist' if products else '11111111-1111-4111-8111-111111111111' if staging else '_tmp.second'))
        if mixed:second.parent.mkdir(parents=True)
        if repeated:second.mkdir() if directory else second.write_bytes(b'second incomplete writer entry')
        identity=hosted.core.identity_of(root);clock=[0.];observation={}
        root_passes=[0];seen=[];triggered=set();opened=[];closed=[]
        real_scan,real_open,real_close=os.scandir,os.open,os.close
        def entry_stat(entry,*,follow_symlinks):
            seen.append((root_passes[0],entry.name))
            if entry.name in (first.name,second.name) and entry.name not in triggered:
                triggered.add(entry.name)
                target=first if entry.name==first.name else second
                target.rmdir() if directory else target.unlink()
                stable.write_bytes(b'fresh complete sample'*4096)
            return entry.stat(follow_symlinks=follow_symlinks)
        @contextlib.contextmanager
        def entries(fd):
            metadata=os.fstat(fd)
            if [metadata.st_dev,metadata.st_ino]==identity:
                root_passes[0]+=1
                if root_passes[0]==2 and end_second:clock[0]=10.
            with real_scan(fd) as iterator:
                rows=sorted(iterator,key=lambda e:e.name)
                yield (SimpleNamespace(name=e.name,
                    stat=lambda *,follow_symlinks,e=e:entry_stat(e,follow_symlinks=follow_symlinks),
                    is_file=lambda *,follow_symlinks,e=e:e.is_file(follow_symlinks=follow_symlinks),
                    is_dir=lambda *,follow_symlinks,e=e:e.is_dir(follow_symlinks=follow_symlinks)) for e in rows)
        def open_fd(path,*args,**kwargs):
            fd=real_open(path,*args,**kwargs);opened.append(fd);return fd
        def close_fd(fd):
            info=os.fstat(fd);closed.append(fd);real_close(fd)
            if end_first and [info.st_dev,info.st_ino]==identity and root_passes[0]==1:clock[0]=10.
        caps={'scan_entries':entry_cap}
        if dense_cap is not None:caps['output_bytes']=dense_cap
        with patch.dict(hosted.core.CAPS,caps),patch.object(hosted.core.os,'scandir',side_effect=entries), \
             patch.object(hosted.core.os,'open',side_effect=open_fd),patch.object(hosted.core.os,'close',side_effect=close_fd):
            try:result=hosted.core.live_sizes(root,identity,lambda:clock[0],10,
                    observation=observation,allow_xcresult_restart=True,allow_products_restart=products)
            except BaseException as error:result=error
        self.assertCountEqual(opened,closed)
        return result,observation,root,root_passes[0],seen,clock[0]

    def test_products_plist_disappearance_requires_fresh_complete_accounting(self):
        result,observation,root,passes,seen,_=self.xcresult_rescan_fixture(products=True)
        self.assertIsInstance(result,dict);self.assertEqual(passes,2)
        paths=[root]+list(root.rglob('*'))
        self.assertEqual(result['allocated'],sum(p.lstat().st_blocks*512 for p in paths))
        self.assertEqual(result['logical'],sum(p.stat().st_size for p in paths if p.is_file()))
        self.assertEqual(result['entries'],len(paths)-1)
        self.assertEqual([name for _,name in seen].count('00-stable'),2)
        self.assertEqual(result['complete_scan_attempts'],2)
        self.assertTrue(observation['discarded_scan']['partial_counts_are_not_valid_accounting'])
        self.assertEqual(observation['discarded_scan']['kind'],'products')
        self.assertTrue(result['products_rescan_path'].endswith('TravelCore_TravelCore.bundle/Info.plist'))
        self.assertNotEqual(observation['discarded_scan']['partial_totals']['logical'],result['logical'])
        self.assertNotIn('confirmed_absent_derived_entries',result)
        self.assertEqual(observation['status'],'completed')

    def test_products_and_xcresult_churn_share_one_restart(self):
        for mixed in [False,True]:
            with self.subTest(mixed=mixed):
                result,observation,_,passes,_,_=self.xcresult_rescan_fixture(products=True,repeated=True,mixed=mixed)
                self.assertIsInstance(result,FileNotFoundError);self.assertEqual(passes,2)
                self.assertEqual(observation['status'],'failed')
                self.assertEqual(observation['traversal_attempts'],2)

    def test_products_restart_retains_original_deadline_encounter_and_byte_caps(self):
        for options,expected in [({'end_first':True},'deadline'),({'end_second':True},'deadline'),
                                ({'entry_cap':20},'entry cap'),({'dense_cap':32768},'size cap')]:
            with self.subTest(options=options):
                result,observation,_,passes,_,elapsed=self.xcresult_rescan_fixture(products=True,**options)
                self.assertIsInstance(result,RuntimeError);self.assertIn(expected,str(result))
                self.assertLessEqual(passes,2);self.assertEqual(observation['status'],'failed')
                if expected=='deadline':self.assertEqual(elapsed,10.)

    def test_products_restart_requires_regular_leaf_and_stable_identity(self):
        relative='DerivedData/Build/Products/Debug-iphonesimulator/Tripfolio.app/PlugIns/TripfolioTests.xctest/Frameworks/TravelCore_61B56BF175111D01_PackageProduct.framework/TravelCore_TravelCore.bundle/Info.plist'
        for scenario in ['directory','symlink','unknown_kind','directory_open','reappeared',
                         'root_replaced','parent_replaced','fd_replaced','final_root_replaced',
                         'entry_permission','entry_eperm','entry_other_errno','confirmation_permission',
                         'confirmation_eperm','confirmation_other_errno','late_entry','late_confirmation']:
            with self.subTest(scenario=scenario):
                result,observation,_,_,_=self.derived_vanish_scan(relative=relative,scenario=scenario,
                    allow_products_restart=True)
                self.assertIsInstance(result,(OSError,RuntimeError));self.assertEqual(observation['status'],'failed')
                self.assertEqual(observation['traversal_attempts'],1)
                self.assertNotIn('discarded_scan',observation)
        for path,enabled in [(relative,False),('DerivedData/Build/Products',True),
                             ('Source/Info.plist',True),('Tests.xcresult/Data/final-record',True),
                             ('DerivedData/Build/Products/Test.xcresult/Data/Info.plist',True)]:
            with self.subTest(path=path,enabled=enabled):
                result,observation,_,probes,_=self.derived_vanish_scan(relative=path,
                    allow_xcresult_restart=True,allow_products_restart=enabled)
                self.assertIsInstance(result,FileNotFoundError);self.assertEqual(probes,[])
                self.assertNotIn('discarded_scan',observation)

    def test_staging_disappearance_discards_partial_and_requires_complete_fresh_pass(self):
        for directory in [False,True]:
            with self.subTest(directory=directory):
                result,observation,root,passes,seen,_=self.xcresult_rescan_fixture(staging=True,directory=directory)
                self.assertIsInstance(result,dict);self.assertEqual(passes,2)
                paths=[root]+list(root.rglob('*'))
                self.assertEqual(result['allocated'],sum(p.lstat().st_blocks*512 for p in paths))
                self.assertEqual(result['logical'],sum(p.stat().st_size for p in paths if p.is_file()))
                self.assertEqual(result['entries'],len(paths)-1)
                self.assertTrue(observation['discarded_scan']['partial_counts_are_not_valid_accounting'])
                self.assertNotEqual(observation['discarded_scan']['partial_totals']['logical'],result['logical'])
                self.assertEqual(result['complete_scan_attempts'],2)
                self.assertEqual([n for _,n in seen].count('00-stable'),2)
                self.assertEqual(observation['status'],'completed')


    def test_staging_churn_exhausts_one_restart_without_partial_success(self):
        for directory in [False,True]:
            result,observation,_,passes,_,_=self.xcresult_rescan_fixture(staging=True,directory=directory,repeated=True)
            self.assertIsInstance(result,FileNotFoundError);self.assertEqual(passes,2)
            self.assertEqual(observation['status'],'failed');self.assertEqual(observation['traversal_attempts'],2)


    def test_staging_restart_preserves_original_deadline_encounter_and_byte_caps(self):
        for options,expected in [({'end_first':True},'deadline'),({'end_second':True},'deadline'),
                                ({'entry_cap':6},'entry cap'),({'dense_cap':32768},'size cap')]:
            with self.subTest(options=options):
                result,observation,_,passes,_,elapsed=self.xcresult_rescan_fixture(staging=True,**options)
                self.assertIsInstance(result,RuntimeError);self.assertIn(expected,str(result))
                self.assertLessEqual(passes,2);self.assertEqual(observation['status'],'failed')
                if 'deadline'==expected:self.assertEqual(elapsed,10.)


    def test_staging_restart_remains_owned_scoped_and_type_identity_error_strict(self):
        relative='Tests.xcresult/Staging/9C21B21B-53DF-40FE-85BF-38A7361D7DD0'
        for scenario in ['symlink','unknown_kind','directory_open','reappeared','root_replaced',
                         'parent_replaced','fd_replaced','final_root_replaced','entry_permission',
                         'entry_other_errno','confirmation_permission','confirmation_other_errno',
                         'late_entry','late_confirmation']:
            with self.subTest(scenario=scenario):
                result,observation,_,_,_=self.derived_vanish_scan(relative=relative,scenario=scenario,allow_xcresult_restart=True)
                self.assertIsInstance(result,(OSError,RuntimeError));self.assertEqual(observation['status'],'failed')
                self.assertEqual(observation['traversal_attempts'],1);self.assertNotIn('discarded_scan',observation)
        for path,enabled in [(relative,False),('Source/Staging/entry',True),('Tests.xcresult/Staging',True),
                             ('Tests.xcresult/Data/final-record',True),('nested/Tests.xcresult/Staging/entry',True)]:
            result,observation,_,probes,_=self.derived_vanish_scan(relative=path,allow_xcresult_restart=enabled)
            self.assertIsInstance(result,FileNotFoundError);self.assertEqual(probes,[])
            self.assertNotIn('discarded_scan',observation)


    def test_xcresult_temp_disappearance_restarts_complete_accounting_once(self):
        result,observation,root,passes,seen,_=self.xcresult_rescan_fixture()
        self.assertIsInstance(result,dict);self.assertEqual(passes,2)
        paths=[root]+list(root.rglob('*'))
        self.assertEqual(result['allocated'],sum(x.lstat().st_blocks*512 for x in paths))
        self.assertEqual(result['logical'],sum(x.stat().st_size for x in paths if x.is_file()))
        self.assertEqual(result['entries'],len(paths)-1)
        self.assertEqual([n for _,n in seen].count('00-stable'),2)
        self.assertEqual(observation['encounter_count'],7)
        self.assertEqual(observation['traversal_attempts'],2)
        self.assertEqual((result['complete_scan_attempts'],result['scan_encounters']), (2,7))
        self.assertTrue(observation['discarded_scan']['partial_counts_are_not_valid_accounting'])
        self.assertEqual(observation['discarded_scan']['path'],'Tests.xcresult/Data/_tmp.IJNVOw')
        self.assertNotEqual(observation['discarded_scan']['partial_totals']['logical'],result['logical'])
        self.assertEqual(observation['status'],'completed')

    def test_xcresult_second_disappearance_fails_without_third_traversal(self):
        result,observation,_,passes,_,_=self.xcresult_rescan_fixture(repeated=True)
        self.assertIsInstance(result,FileNotFoundError);self.assertEqual(passes,2)
        self.assertEqual(observation['status'],'failed')
        self.assertEqual(observation['traversal_attempts'],2)

    def test_xcresult_rescan_never_renews_deadline_or_encounter_budget(self):
        for options,passes in [({'end_first':True},1),({'end_second':True},2)]:
            with self.subTest(options=options):
                result,observation,_,actual,_,elapsed=self.xcresult_rescan_fixture(**options)
                self.assertIsInstance(result,RuntimeError);self.assertIn('deadline',str(result))
                self.assertEqual(actual,passes);self.assertEqual(elapsed,10.)
                self.assertEqual(observation['status'],'failed')
        result,observation,_,passes,_,_=self.xcresult_rescan_fixture(entry_cap=6)
        self.assertIsInstance(result,RuntimeError);self.assertIn('entry cap',str(result))
        self.assertEqual(passes,2);self.assertEqual(observation['encounter_count'],7)
        result,observation,_,passes,_,_=self.xcresult_rescan_fixture(dense_cap=32768)
        self.assertIsInstance(result,RuntimeError);self.assertIn('size cap',str(result))
        self.assertEqual(passes,2);self.assertEqual(observation['status'],'failed')

    def test_xcresult_rescan_requires_opt_in_and_exact_result_data_temp_scope(self):
        for relative in ['Tests.xcresult/Data/_tmp.IJNVOw','Tests.xcresult/Data/record',
                'Tests.xcresult/Other/_tmp.IJNVOw','Tests.xcresult/Data/nested/_tmp.IJNVOw',
                'Source/_tmp.IJNVOw','DerivedData/nested.xcresult/Data/_tmp.IJNVOw']:
            for enabled in ([False] if relative=='Tests.xcresult/Data/_tmp.IJNVOw' else [False,True]):
                with self.subTest(relative=relative,enabled=enabled):
                    result,observation,_,probes,_=self.derived_vanish_scan(relative=relative,
                        allow_xcresult_restart=enabled)
                    self.assertIsInstance(result,FileNotFoundError);self.assertEqual(probes,[])
                    self.assertEqual(observation['traversal_attempts'],1)
                    self.assertNotIn('discarded_scan',observation)

    def test_xcresult_rescan_retains_identity_kind_absence_and_error_guards(self):
        for scenario in ['directory','symlink','unknown_kind','directory_open','reappeared',
                'root_replaced','parent_replaced','fd_replaced','final_root_replaced',
                'entry_permission','entry_other_errno','confirmation_permission','confirmation_other_errno',
                'late_entry','late_confirmation']:
            with self.subTest(scenario=scenario):
                result,observation,_,_,_=self.derived_vanish_scan(
                    relative='Tests.xcresult/Data/_tmp.IJNVOw',scenario=scenario,allow_xcresult_restart=True)
                self.assertIsInstance(result,(OSError,RuntimeError))
                self.assertEqual(observation['status'],'failed')
                self.assertEqual(observation['traversal_attempts'],1)
                self.assertNotIn('discarded_scan',observation)

    def test_xcresult_rescan_monitor_requires_active_owned_test_context(self):
        for name,active,finished,expected in [
                ('selected-tests',True,False,True),('phase-export',True,False,True),
                ('phase-restore',True,False,True),('selected-tests',False,False,False),
                ('selected-tests',True,True,False),('capability-normal',True,False,False)]:
            for delegated in [False,True]:
                with self.subTest(name=name,active=active,finished=finished,delegated=delegated):
                    r=object.__new__(hosted.core.Recovery);r.ops=SimpleNamespace(now=lambda:0.)
                    r.t0=0.;r.limit=100.;r.out=self.root;r.output_id=hosted.core.identity_of(self.root)
                    r.timecheck=lambda:None;r.report={'commands':[],'resources':[]};r.active={}
                    owner=SimpleNamespace(t0=0.,limit=50.,report={'commands':[]},active={}) if delegated else r
                    command={'id':name,'pgid':123,'work_deadline':2.}
                    if finished:command['finish']=1.
                    owner.report['commands']=[command]
                    if active:owner.active[123]=SimpleNamespace(pid=123)
                    def sample(root,pin,now,deadline,checkpoint,*,observation,allow_xcresult_restart,allow_products_restart):
                        self.assertEqual(allow_xcresult_restart,expected)
                        self.assertEqual(allow_products_restart,expected)
                        self.assertEqual(deadline,5. if finished else 2.)
                        return {'allocated':0,'logical':0,'entries':0,'xcresults':{}}
                    with patch.object(hosted.core,'live_sizes',side_effect=sample), \
                         patch.object(hosted.core.shutil,'disk_usage',return_value=SimpleNamespace(free=100*hosted.core.GIB)):
                        r.monitor(command_owner=owner if delegated else None)
                    self.assertEqual(len(r.report['resources']),1)

    def test_sparse_derived_data_uses_allocated_disk_budget(self):
        sparse = self.sparse(self.root / 'DerivedData' / 'index')
        expected_allocated = sum(p.lstat().st_blocks * 512
            for p in (self.root, sparse.parent, sparse))
        self.assertLess(expected_allocated, 64 * 1024, 'Fixture must be physically sparse')
        result = self.scan(output_bytes=64 * 1024)
        self.assertEqual(result['logical'], 2 * 1024**2)
        self.assertEqual(result['allocated'], expected_allocated)
        self.assertEqual(result['entries'], 2)
        self.assertEqual(result['xcresults'], {})

    def test_dense_over_cap_still_rejected(self):
        dense = self.root / 'dense'
        dense.write_bytes(b'x' * (128 * 1024))
        self.assertGreater(dense.stat().st_blocks * 512, 64 * 1024)
        with self.assertRaisesRegex(RuntimeError, 'Owned output size cap exceeded'):
            self.scan(output_bytes=64 * 1024)

    def test_empty_root_allocation_is_capped(self):
        with self.assertRaisesRegex(RuntimeError, 'Owned output size cap exceeded'):
            self.fake_scan(self.metadata(directory=True, inode=1, blocks=129), [],
                output_bytes=64 * 1024)

    def test_root_allocation_unknown_fails_closed(self):
        for value in (None, -1, 1.5, True, '8', 'missing'):
            with self.subTest(value=value):
                root = self.metadata(directory=True, inode=1, blocks=value)
                if value == 'missing':
                    del root.st_blocks
                with self.assertRaisesRegex(RuntimeError, 'Allocation unknown'):
                    self.fake_scan(root, [])

    def test_entry_allocation_unknown_fails_closed(self):
        for value in (None, -1, 1.5, True, '8', 'missing'):
            with self.subTest(value=value):
                entry = self.metadata(size=1, blocks=value)
                if value == 'missing':
                    del entry.st_blocks
                with self.assertRaisesRegex(RuntimeError, 'Allocation unknown'):
                    self.fake_scan(self.metadata(directory=True, inode=1), [('index', entry)])

    def test_zero_blocks_remain_valid_for_sparse_files(self):
        result = self.fake_scan(self.metadata(directory=True, inode=1),
            [('index', self.metadata(size=2 * 1024**2))], output_bytes=0)
        self.assertEqual(result['allocated'], 0)
        self.assertEqual(result['logical'], 2 * 1024**2)

    def test_hardlinks_conservatively_count_each_entry_and_rescan_growth(self):
        first = self.root / 'first'
        first.write_bytes(b'x' * 4096)
        second = self.root / 'second'
        os.link(first, second)
        self.assertEqual(first.stat().st_ino, second.stat().st_ino)
        before = self.scan()
        self.assertEqual(before['logical'], 8192)
        self.assertEqual(before['allocated'],
            self.root.stat().st_blocks * 512 + 2 * first.stat().st_blocks * 512)
        with first.open('ab') as stream:
            stream.write(b'y' * (16 * 1024))
        after = self.scan()
        self.assertEqual(after['logical'], 2 * (4096 + 16 * 1024))
        self.assertEqual(after['allocated'],
            self.root.stat().st_blocks * 512 + 2 * first.stat().st_blocks * 512)
        self.assertGreater(after['allocated'], before['allocated'])
        with self.assertRaisesRegex(RuntimeError, 'Owned output size cap exceeded'):
            self.scan(output_bytes=before['allocated'])

    def test_later_hardlink_alias_uses_fresh_grown_stat(self):
        result = self.fake_scan(self.metadata(directory=True, inode=1, blocks=1), [
            ('first', self.metadata(size=4096, blocks=8, inode=2)),
            ('second', self.metadata(size=8192, blocks=16, inode=2))])
        self.assertEqual(result['logical'], 12288)
        self.assertEqual(result['allocated'], 512 + 12288)
        self.assertEqual(result['entries'], 2)

    def test_symlink_targets_are_never_counted_or_traversed(self):
        outside = Path(self.temp).resolve() / 'outside'
        outside.mkdir()
        target = outside / 'dense'
        target.write_bytes(b'x' * (128 * 1024))
        file_link, directory_link = self.root / 'file-link', self.root / 'dir-link'
        file_link.symlink_to(target)
        directory_link.symlink_to(outside, target_is_directory=True)
        result = self.scan()
        self.assertEqual(result['logical'], 0)
        self.assertEqual(result['allocated'], sum(p.lstat().st_blocks * 512
            for p in (self.root, file_link, directory_link)))
        self.assertEqual(result['entries'], 2)
        with self.assertRaisesRegex(RuntimeError, 'Manifest rejects links and special files'):
            hosted.core.tree_manifest(self.root)

    def test_xcresult_sparse_logical_content_limit_is_unchanged(self):
        self.sparse(self.root / 'result.xcresult' / 'data')
        with self.assertRaisesRegex(RuntimeError, 'xcresult size cap exceeded'):
            self.scan(output_bytes=8 * 1024**2, xcresult_bytes=64 * 1024)

    def test_xcresult_allocated_limit_also_remains(self):
        with self.assertRaisesRegex(RuntimeError, 'xcresult size cap exceeded'):
            self.fake_scan(self.metadata(directory=True, inode=1),
                [('result.xcresult', self.metadata(size=1, blocks=128))],
                output_bytes=1024**2, xcresult_bytes=32 * 1024)

    def test_manifest_logical_content_limit_still_precedes_hashing(self):
        self.sparse(self.root / 'content')
        with patch.object(hosted.core, 'file_digest', side_effect=AssertionError('No content read')) as digest:
            with self.assertRaisesRegex(RuntimeError, 'Manifest size cap exceeded'):
                hosted.core.tree_manifest(self.root, max_bytes=64 * 1024)
            digest.assert_not_called()

    def test_entry_limit_is_unchanged(self):
        (self.root / 'one').touch()
        (self.root / 'two').touch()
        with self.assertRaisesRegex(RuntimeError, 'Output scan entry cap exceeded'):
            self.scan(scan_entries=1)

    def test_depth_limit_is_unchanged(self):
        (self.root / 'nested').mkdir()
        with self.assertRaisesRegex(RuntimeError, 'Output scan depth exceeded'):
            self.scan(scan_depth=0)

    def test_scan_deadline_is_unchanged(self):
        with self.assertRaisesRegex(RuntimeError, 'Output scan deadline exceeded'):
            hosted.core.live_sizes(self.root, hosted.core.identity_of(self.root), lambda: 10, 10)

    def timed_scan(self, *, delay, deadline, operation='stat', entries=1, error=None):
        clock=[0.];observation={};stat_calls=[];next_calls=[]
        def read(*,follow_symlinks):
            stat_calls.append(follow_symlinks)
            if operation=='stat':clock[0]+=delay
            if error is not None:raise error
            return self.metadata(size=4096,blocks=8)
        children=[SimpleNamespace(name='synthetic-'+str(i),stat=read) for i in range(entries)]
        def iterate():
            for child in children:
                next_calls.append(child.name)
                if operation=='next':clock[0]+=delay
                yield child
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(hosted.core,'identity_of',return_value=[1,1]))
            stack.enter_context(patch.object(hosted.core.os,'open',return_value=123))
            stack.enter_context(patch.object(hosted.core.os,'fstat',return_value=self.metadata(directory=True,inode=1,blocks=1)))
            closed=stack.enter_context(patch.object(hosted.core.os,'close'))
            stack.enter_context(patch.object(hosted.core.os,'scandir',side_effect=lambda fd:contextlib.nullcontext(iterate())))
            try:
                value=hosted.core.live_sizes(self.root,[1,1],lambda:clock[0],deadline,observation=observation)
            except BaseException as caught:
                value=caught
            closed.assert_called_once_with(123)
        return value,observation,stat_calls,next_calls

    def test_finite_scan_policy_allows_slow_complete_accounting_but_still_times_out(self):
        value,observation,stats,_=self.timed_scan(delay=2.5,deadline=hosted.core.CAPS['scan_seconds'])
        self.assertEqual(value,{'logical':4096,'allocated':4608,'entries':1,'xcresults':{}})
        self.assertEqual(stats,[False]);self.assertEqual(observation['status'],'completed')
        self.assertEqual(observation['longest_operation']['duration_seconds'],2.5)
        value,observation,_,_=self.timed_scan(delay=2.5,deadline=2)
        self.assertIsInstance(value,RuntimeError)
        self.assertEqual(observation['partial_totals']['entries'],0)
        value,observation,_,_=self.timed_scan(delay=5,deadline=hosted.core.CAPS['scan_seconds'])
        self.assertIsInstance(value,RuntimeError)
        self.assertEqual(observation['status'],'failed')
        self.assertEqual(observation['last_operation']['operation'],'entry_stat')
        self.assertEqual(observation['last_operation']['duration_seconds'],5)

    def test_scan_next_after_deadline_cannot_start_entry_stat(self):
        value,observation,stats,nexts=self.timed_scan(delay=3,deadline=3,operation='next',entries=2)
        self.assertIsInstance(value,RuntimeError)
        self.assertEqual(stats,[]);self.assertEqual(len(nexts),1)
        self.assertEqual(observation['last_operation']['operation'],'scandir_next')
        self.assertEqual(observation['partial_totals'],{'logical':0,'allocated':512,'entries':0})

    def test_scan_entry_permission_error_is_not_skipped(self):
        error=PermissionError(errno.EACCES,'synthetic denied')
        value,observation,stats,nexts=self.timed_scan(delay=.2,deadline=5,error=error,entries=2)
        self.assertIs(value,error);self.assertEqual(stats,[False]);self.assertEqual(len(nexts),1)
        self.assertEqual(observation['last_operation']['outcome'],'raised')
        self.assertEqual(observation['last_operation']['operation'],'entry_stat')
        self.assertEqual(observation['partial_totals']['entries'],0)

    def test_scan_failure_observation_size_does_not_grow_per_entry(self):
        value,observation,_,_=self.timed_scan(delay=.1,deadline=4.95,entries=60)
        self.assertIsInstance(value,RuntimeError)
        self.assertEqual(observation['partial_totals']['entries'],49)
        self.assertEqual(set(observation),{'status','operation_count','max_depth','last_operation',
            'longest_operation','error','duration_seconds','partial_totals','xcresult_count',
            'traversal_attempts','encounter_count'})
        self.assertEqual(observation['traversal_attempts'],1)
        self.assertEqual(observation['encounter_count'],49)
        self.assertLess(len(json.dumps(observation)),2048)

    def test_scan_late_directory_open_closes_descriptor_without_fstat(self):
        clock=[0.];observation={}
        def opened(*args,**kwargs):clock[0]=5;return 123
        with patch.object(hosted.core,'identity_of',return_value=[1,1]), \
             patch.object(hosted.core.os,'open',side_effect=opened), \
             patch.object(hosted.core.os,'close') as closed, \
             patch.object(hosted.core.os,'fstat') as fstat:
            with self.assertRaisesRegex(RuntimeError,'Output scan deadline exceeded'):
                hosted.core.live_sizes(self.root,[1,1],lambda:clock[0],5,observation=observation)
        closed.assert_called_once_with(123);fstat.assert_not_called()
        self.assertEqual(observation['last_operation']['operation'],'directory_open')

    def test_scan_final_root_identity_cannot_complete_after_deadline(self):
        clock=[0.];calls=0;identity=hosted.core.identity_of(self.root);observation={}
        def read(_):
            nonlocal calls
            calls+=1
            if calls==2:clock[0]=5
            return identity
        with patch.object(hosted.core,'identity_of',side_effect=read):
            with self.assertRaisesRegex(RuntimeError,'Output scan deadline exceeded'):
                hosted.core.live_sizes(self.root,identity,lambda:clock[0],5,observation=observation)
        self.assertEqual(observation['status'],'failed')
        self.assertEqual(observation['last_operation']['operation'],'root_identity')


class DocumentationScopeGateTests(unittest.TestCase):
    def test_complete_merge_group_docs_and_source_diffs(self):
        import subprocess
        spec = importlib.util.spec_from_file_location('ci_change_scope', HERE / 'change_scope.py')
        scope = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scope)
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            def git(*arguments):
                return subprocess.check_output(['git', '-c', 'user.name=Scope Test', '-c', 'user.email=scope@example.invalid', '-c', 'commit.gpgsign=false', *arguments], cwd=repo, stderr=subprocess.DEVNULL).decode().strip()
            git('init', '-q')
            (repo / 'README.md').write_text('Initial documentation\n')
            git('add', '.'); git('commit', '-qm', 'initial')
            base = git('rev-parse', 'HEAD')
            (repo / 'README.md').write_text('Updated documentation\n')
            git('add', '.'); git('commit', '-qm', 'documentation')
            docs = git('rev-parse', 'HEAD')
            self.assertEqual(scope.classify(repo, 'merge_group', {'merge_group': {'base_sha': base, 'head_sha': docs}}), {'run': False, 'reason': 'documentation-only'})
            (repo / 'source.swift').write_text('struct Source {}\n')
            git('add', '.'); git('commit', '-qm', 'source')
            head = git('rev-parse', 'HEAD')
            self.assertTrue(scope.classify(repo, 'merge_group', {'merge_group': {'base_sha': base, 'head_sha': head}})['run'])
            self.assertTrue(scope.classify(repo, 'workflow_dispatch', {})['run'])
            self.assertTrue(scope.classify(repo, 'merge_group', {'merge_group': {'base_sha': 'a' * 40, 'head_sha': head}})['run'])

    def test_real_gate_accepts_only_complete_native_or_documentation_vectors(self):
        import subprocess
        workflow = (HERE.parent / '.github/workflows/ci.yml').read_text()
        gate = workflow.split('  gate:\n', 1)[1]
        script = '\n'.join(line[10:] for line in gate.split('        run: |\n', 1)[1].splitlines())
        keys = ['CORE_PURCHASE_RESULT', 'UI_GUIDANCE_RESULT', 'IPAD_RESULT', 'RECOVERY_RESULT']
        for run, reason, expected_result in [('false', 'documentation-only', 'skipped'), ('true', 'source-change', 'success')]:
            baseline = {key: expected_result for key in keys}
            baseline.update(SCOPE_RESULT='success', SCOPE_RUN=run, SCOPE_REASON=reason)
            variants = [(baseline, True)]
            for key in keys + ['SCOPE_RESULT']:
                for value in ['success', 'failure', 'cancelled', 'skipped', '']:
                    variants.append(({**baseline, key: value}, value == baseline[key]))
            for value in ['', 'unknown', 'FALSE']:
                variants.append(({**baseline, 'SCOPE_RUN': value}, False))
            if run == 'false':
                for invalid_reason in ['', 'source-change', 'unavailable-history']:
                    variants.append(({**baseline, 'SCOPE_REASON': invalid_reason}, False))
            for env, expected in variants:
                with self.subTest(env=env):
                    result = subprocess.run(['bash', '-c', script], env={**os.environ, **env}, capture_output=True)
                    self.assertEqual(result.returncode == 0, expected, result.stderr.decode())

if __name__=='__main__':unittest.main(verbosity=2)
