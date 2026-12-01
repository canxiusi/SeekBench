import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('dataset_release', ROOT / 'ci/release/build_dataset.py')
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


class DatasetReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.task = self.repo / 'tasks/example-task'
        self.task.mkdir(parents=True)
        self.output = self.root / 'release'
        for name in ('instruction.md','tests/test.sh','solution/solve.sh'):
            path = self.task / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('#!/bin/bash\nexit 0\n' if name.endswith('.sh') else 'Implement a service.\n')
            if name.endswith('.sh'):
                path.chmod(0o755)
        (self.task/'empty').mkdir()
        (self.task/'task.toml').write_text('[metadata]\nlanguage="python"\ndifficulty="hard"\n')
        (self.task/'metadata.json').write_text(json.dumps({'id':'example-task','category':'paper-detail',
            'sources':[{'url':'https://example.org/paper','date':'2026-01-01'}],
            'validation':{'oracle':1,'nop':0.25},'known_issues':[]}))
        self.manifest()
        for name in ('LICENSE','LICENSES.md','NOTICE','CANARY'):
            (self.repo/name).write_text('Example license/notice\n')
        (self.repo/'docs').mkdir()
        shutil.copyfile(ROOT/'docs/dataset-lifecycle.md', self.repo/'docs/dataset-lifecycle.md')

    def manifest(self):
        lines = [release.sha(p)+'  '+p.relative_to(self.task).as_posix() for p in sorted(self.task.rglob('*'))
                 if p.is_file() and p.name != 'MANIFEST.sha256']
        (self.task/'MANIFEST.sha256').write_text('\n'.join(lines)+'\n')

    def test_deterministic_archives_roundtrip_and_original_immutability(self):
        before = release.inventory(self.task)
        result = release.build(self.repo,self.output,'0.1.0-rc.1')
        other = self.root/'second'
        release.build(self.repo,other,'0.1.0-rc.1')
        self.assertEqual(result['task_count'],1)
        self.assertEqual(release.inventory(self.task),before)
        self.assertEqual((self.output/'checksums.json').read_bytes(),(other/'checksums.json').read_bytes())
        with tarfile.open(self.output/'archives/example-task.tar.gz') as tar:
            self.assertEqual(tar.getmember('example-task/tests/test.sh').mode,0o755)
            self.assertTrue(tar.getmember('example-task/empty').isdir())
        row = json.loads((self.output/'data/tasks.jsonl').read_text())
        self.assertEqual(row['knowledge_gap_status'],'historical_evidence_only')
        self.assertEqual(row['historical_nop'],0.25)
        self.assertNotIn(str(self.root),(self.output/'release.json').read_text())
        self.assertEqual(release.verify(self.output)['status'],'VERIFIED')

    def test_generated_noise_is_omitted_but_unknown_files_are_rejected(self):
        (self.task/'.DS_Store').write_bytes(b'junk')
        release.build(self.repo,self.output,'0.1.0')
        self.assertTrue((self.task/'.DS_Store').exists())
        with tarfile.open(self.output/'archives/example-task.tar.gz') as tar:
            self.assertFalse(any('.DS_Store' in name for name in tar.getnames()))
        (self.task/'secret.env').write_text('unlisted')
        with self.assertRaises(ValueError):
            release.inventory(self.task)

    def test_changed_files_and_duplicate_or_escaping_manifests_are_rejected(self):
        path=self.task/'MANIFEST.sha256'
        before=path.read_text()
        for content in (before+before.splitlines()[0]+'\n', '0'*64+'  ../outside\n'):
            path.write_text(content)
            with self.assertRaises(ValueError):
                release.inventory(self.task)
        path.write_text(before)
        (self.task/'instruction.md').write_text('changed')
        with self.assertRaises(ValueError):
            release.inventory(self.task)

    def test_symlink_source_and_overlapping_output_are_rejected(self):
        (self.task/'linked').symlink_to(self.task/'instruction.md')
        with self.assertRaises(ValueError):
            release.inventory(self.task)
        (self.task/'linked').unlink()
        with self.assertRaises(ValueError):
            release.build(self.repo,self.task/'release','0.1.0')

    def test_tampered_archives_and_extra_release_files_are_rejected(self):
        release.build(self.repo,self.output,'0.1.0')
        (self.output/'unexpected').write_text('not in inventory')
        with self.assertRaises(ValueError):
            release.verify(self.output)
        (self.output/'unexpected').unlink()
        with (self.output/'archives/example-task.tar.gz').open('ab') as stream:
            stream.write(b'changed')
        with self.assertRaises(ValueError):
            release.verify(self.output)

    def test_install_restores_task_manifest_and_executable_modes(self):
        import sys
        sys.path.insert(0,str(ROOT/'ci/release'))
        from install_dataset import install
        release.build(self.repo,self.output,'0.1.0')
        destination=self.root/'installed'
        install(self.output,destination)
        self.assertEqual(release.inventory(destination/'example-task'),release.inventory(self.task))
        with self.assertRaises(ValueError):
            install(self.output,destination)

    def test_existing_versions_are_never_overwritten(self):
        release.build(self.repo,self.output,'0.1.0')
        with self.assertRaises(ValueError):
            release.build(self.repo,self.output,'0.1.0')
        with self.assertRaises(ValueError):
            release.build(self.repo,self.root/'bad','../latest')

    def test_code_checkout_installs_pinned_dataset_and_refuses_edits(self):
        import sys
        sys.path.insert(0,str(ROOT/'ci/release'))
        from ensure_dataset import ensure
        release.build(self.repo,self.output,'0.1.0')
        code=self.root/'code';code.mkdir()
        record=json.loads((self.output/'release.json').read_text())
        (code/'dataset-requirement.json').write_text(json.dumps({
            'dataset_version':'0.1.0','task_count':1,
            'source_content_sha256':record['source_content_sha256'],
            'hf_repository':None,'hf_revision':None}))
        with self.assertRaisesRegex(ValueError,'not configured'):
            ensure(code,download=True)
        self.assertFalse((code/'tasks').exists())
        self.assertEqual(ensure(code,self.output)['status'],'INSTALLED_LOCAL')
        self.assertEqual(ensure(code)['status'],'VERIFIED_EXISTING')
        (code/'tasks/example-task/instruction.md').write_text('changed')
        with self.assertRaises(ValueError):
            ensure(code,self.output)
        self.assertEqual((code/'tasks/example-task/instruction.md').read_text(),'changed')

    def test_code_checkout_refuses_different_release_before_installing(self):
        import sys
        sys.path.insert(0,str(ROOT/'ci/release'))
        from ensure_dataset import ensure
        release.build(self.repo,self.output,'0.1.0')
        code=self.root/'code';code.mkdir()
        (code/'dataset-requirement.json').write_text(json.dumps({
            'dataset_version':'0.1.0','task_count':1,'source_content_sha256':'0'*64}))
        with self.assertRaisesRegex(ValueError,'does not match'):
            ensure(code,self.output)
        self.assertFalse((code/'tasks').exists())

    def test_hf_restore_uses_immutable_commit_and_materializes_cached_links(self):
        import sys
        import types
        from unittest.mock import Mock,patch
        sys.path.insert(0,str(ROOT/'ci/release'))
        from ensure_dataset import ensure
        release.build(self.repo,self.output,'0.1.0')
        code=self.root/'code';code.mkdir()
        record=json.loads((self.output/'release.json').read_text())
        requirement={'dataset_version':'0.1.0','task_count':1,
                     'source_content_sha256':record['source_content_sha256'],
                     'hf_repository':'example/benchmark','hf_revision':'main'}
        pin=code/'dataset-requirement.json';pin.write_text(json.dumps(requirement))
        cache=self.root/'cache';cache.mkdir()
        for source in self.output.rglob('*'):
            target=cache/source.relative_to(self.output)
            if source.is_dir():target.mkdir()
            else:target.symlink_to(source)
        download=Mock(return_value=str(cache))
        with patch.dict(sys.modules,{'huggingface_hub':types.SimpleNamespace(snapshot_download=download)}):
            with self.assertRaisesRegex(ValueError,'immutable'):
                ensure(code,download=True)
            download.assert_not_called()
            requirement['hf_revision']='1'*40;pin.write_text(json.dumps(requirement))
            self.assertEqual(ensure(code,download=True)['status'],'INSTALLED_HF')
            download.assert_called_once_with(repo_id='example/benchmark',repo_type='dataset',revision='1'*40)
        self.assertEqual(release.inventory(code/'tasks/example-task'),release.inventory(self.task))

    def test_code_export_keeps_rubrics_and_excludes_tasks_private_files_and_logs(self):
        import sys
        sys.path.insert(0, str(ROOT/'ci/release'))
        from build_code import build
        (self.repo/'README.md').write_text('Example benchmark\n')
        for name in ('rubrics/task-implementation.toml', 'ci/validate/run.sh',
                     'tools/task-readme/generate.py', 'rl-validation/report/附件-14B/steps.csv',
                     'rl-validation/report/附件-14B/raw.jsonl',
                     'ci_checks/results/fail-static-results-consistency.json',
                     'ci_checks/results/private.log', '_盘点/private.env', 'delivery.zip'):
            path=self.repo/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('test content')
        release.build(self.repo,self.output,'0.1.0')
        code=self.root/'code'
        build(self.repo,self.output,code)
        self.assertTrue((code/'rubrics/task-implementation.toml').is_file())
        self.assertTrue((code/'tools/task-readme/generate.py').is_file())
        self.assertTrue((code/'ci_checks/results/fail-static-results-consistency.json').is_file())
        self.assertTrue((code/'rl-validation/report/附件-14B/steps.csv').is_file())
        for excluded in ('tasks','ci_checks/results/private.log','_盘点','delivery.zip',
                         'rl-validation/report/附件-14B/raw.jsonl'):
            self.assertFalse((code/excluded).exists())
        manifest=json.loads((code/'CODE_MANIFEST.json').read_text())
        self.assertEqual(manifest['files'], {p.relative_to(code).as_posix():release.sha(p)
                         for p in code.rglob('*') if p.is_file() and p.name!='CODE_MANIFEST.json'})
        requirement=json.loads((code/'dataset-requirement.json').read_text())
        self.assertEqual(requirement['task_count'],1)
        self.assertIsNone(requirement['hf_revision'])


if __name__=='__main__':
    unittest.main()
