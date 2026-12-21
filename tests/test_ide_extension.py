import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

from workbench import remote_agent


class ExtensionTests(unittest.TestCase):
    def fixture(self, home):
        p = dict(scope='b' * 32, commit='a' * 40)
        root = home / '.local/share/edge-ssh-ai' / p['scope'] / '.vscode-server'
        server = root / 'bin' / p['commit'] / 'bin/code-server'
        server.parent.mkdir(parents=True)
        server.touch()
        return p, root

    def extension(self, root, arch='linux-aarch64', version='1.0.0'):
        package = root / ('openai.chatgpt-' + version)
        binary = package / 'bin' / arch / 'codex'
        binary.parent.mkdir(parents=True)
        binary.touch()
        binary.chmod(0o700)
        (package / 'package.json').write_text(json.dumps(dict(publisher='openai', name='chatgpt', version=version)))
        return package

    def test_existing_board_extension_is_copied_and_registered_in_private_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            p, root = self.fixture(home)
            source = self.extension(home / '.vscode-server/extensions')
            (home / '.vscode-server/data').mkdir()
            (home / '.vscode-server/data/auth.json').write_text('never-copy')
            def command(args, **kwargs):
                return 'openai.chatgpt' if '--list-extensions' in args else 'codex 1.0.0'
            with patch.object(Path, 'home', return_value=home), \
                 patch.object(remote_agent.platform, 'machine', return_value='aarch64'), \
                 patch.dict(sys.modules, fcntl=SimpleNamespace(flock=Mock(), LOCK_EX=1, LOCK_NB=2)), \
                 patch.object(remote_agent, 'command', side_effect=command) as run:
                result = remote_agent.prepare_ide(p)
            self.assertTrue(result['ready'] and result['reused'])
            self.assertTrue((root / 'extensions' / source.name / 'bin/linux-aarch64/codex').exists())
            self.assertFalse((root / 'data/auth.json').exists())
            self.assertFalse(any('--install-extension' in call.args[0] for call in run.call_args_list))
            self.assertTrue(any(str(root / 'extensions') in call.args[0] for call in run.call_args_list))

    def test_success_exit_without_remote_extension_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            p, root = self.fixture(home)
            with patch.object(Path, 'home', return_value=home), \
                 patch.object(remote_agent.platform, 'machine', return_value='aarch64'), \
                 patch.dict(sys.modules, fcntl=SimpleNamespace(flock=Mock(), LOCK_EX=1, LOCK_NB=2)), \
                 patch.object(remote_agent, 'command', return_value=''):
                with self.assertRaisesRegex(RuntimeError, '未声明安装成功'):
                    remote_agent.prepare_ide(p)

    def test_wrong_architecture_or_manifest_not_counted_ready(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.extension(root, 'linux-x86_64')
            with patch.object(remote_agent.platform, 'machine', return_value='aarch64'):
                self.assertEqual(remote_agent.ide_candidates(root), [])
            package = self.extension(root / 'another')
            (package / 'package.json').write_text('{"publisher":"other","name":"chatgpt"}')
            with patch.object(remote_agent.platform, 'machine', return_value='aarch64'):
                self.assertEqual(remote_agent.ide_candidates(root / 'another'), [])

    def test_update_switches_only_the_scoped_ide_launcher_after_registration(self):
        for registers in (True, False):
            with self.subTest(registers=registers), tempfile.TemporaryDirectory() as folder:
                home = Path(folder)
                p, root = self.fixture(home)
                workspace = root.parent
                (root / 'bin' / p['commit'] / 'product.json').write_text('{"version":"1.125.1"}')
                old = self.extension(root / 'extensions') / 'bin/linux-aarch64/codex'
                marker = workspace / 'ide-runtime.json'
                marker.write_text(json.dumps(dict(binary=str(old))))
                (workspace / 'run-ide-codex').touch()
                config = workspace / 'codex-chatgpt-home/config.toml'
                config.parent.mkdir()
                config.write_bytes(b'model_provider = "edge"\n')
                p.update(version='2.0.0', installed_version='1.0.0', upload_id='c' * 32)
                archive = workspace / ('codex-update-' + p['upload_id'] + '.vsix')
                with zipfile.ZipFile(archive, 'w') as bundle:
                    bundle.writestr('extension/package.json', json.dumps(dict(publisher='openai', name='chatgpt', version=p['version'])))
                    bundle.writestr('extension/bin/linux-aarch64/codex', b'test')
                p['sha256'] = hashlib.sha256(archive.read_bytes()).hexdigest()

                def run(args, **kwargs):
                    if '--install-extension' in args and registers:
                        self.extension(root / 'extensions', version='2.0.0')
                    if '--list-extensions' in args:
                        return 'openai.chatgpt@2.0.0' if registers else 'openai.chatgpt@1.0.0'
                    return 'codex-cli 0.178.0'

                with patch.object(Path, 'home', return_value=home), \
                     patch.object(remote_agent.platform, 'machine', return_value='aarch64'), \
                     patch.dict(sys.modules, fcntl=SimpleNamespace(flock=Mock(), LOCK_EX=1, LOCK_NB=2)), \
                     patch.object(remote_agent, 'command', side_effect=run):
                    if registers:
                        result = remote_agent.update_ide_extension(p)
                        self.assertEqual(result['configured_version'], '2.0.0')
                        self.assertTrue(result['restart_required'])
                    else:
                        with self.assertRaisesRegex(RuntimeError, '尚未注册'):
                            remote_agent.update_ide_extension(p)
                        self.assertEqual(json.loads(marker.read_text())['binary'], str(old))
                self.assertEqual(config.read_bytes(), b'model_provider = "edge"\n')
                self.assertFalse(archive.exists())

    def test_prepare_ide_uses_extended_timeout_and_surfaces_timeout_and_error_detail(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            p, _ = self.fixture(home)
            timeouts = []

            def timeout_run(args, **kwargs):
                if '--list-extensions' in args:
                    return ''
                timeouts.append(kwargs.get('timeout'))
                raise RuntimeError('操作超时；已停止本次任务进程，保留安装阶段目录供排查')

            with patch.object(Path, 'home', return_value=home), \
                 patch.object(remote_agent.platform, 'machine', return_value='aarch64'), \
                 patch.dict(sys.modules, fcntl=SimpleNamespace(flock=Mock(), LOCK_EX=1, LOCK_NB=2)), \
                 patch.object(remote_agent, 'command', side_effect=timeout_run):
                with self.assertRaisesRegex(RuntimeError, '超时（超过 600 秒）'):
                    remote_agent.prepare_ide(p)
            self.assertEqual(timeouts, [600])

            def fail_run(args, **kwargs):
                if '--list-extensions' in args:
                    return ''
                raise RuntimeError('line1\nError: EACCES permission denied')

            with patch.object(Path, 'home', return_value=home), \
                 patch.object(remote_agent.platform, 'machine', return_value='aarch64'), \
                 patch.dict(sys.modules, fcntl=SimpleNamespace(flock=Mock(), LOCK_EX=1, LOCK_NB=2)), \
                 patch.object(remote_agent, 'command', side_effect=fail_run):
                with self.assertRaisesRegex(RuntimeError, 'EACCES permission denied'):
                    remote_agent.prepare_ide(p)


if __name__ == '__main__':
    unittest.main()
