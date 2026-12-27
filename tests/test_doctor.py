"""Inspect synthetic startup files without launching anything or opening the ledger."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from qp import cli, control, desktop, doctor
from qp.collectors.base import CollectorError


class DoctorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / 'native'
        env = patch.dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / 'codex'),
                         QPOOL_CONFIG=str(self.home / 'pools.json'), QPOOL_DB=str(self.home / 'db'))
        env.start()
        self.addCleanup(env.stop)
        probe = patch('qp.desktop.health', side_effect=ConnectionRefusedError())
        self.health = probe.start()
        self.addCleanup(probe.stop)

    def connect(self):
        self.root.mkdir()
        path = self.home / 'codex/config.toml'
        path.parent.mkdir()
        url = 'http://127.0.0.1:12345/switch/v1'
        path.write_text(f'model_provider="openai"\nopenai_base_url="{url}"\n')
        self.state = dict(hot_switch=True, switch_mode='native', port=12345, config_path=str(path),
                          pool_config=os.environ['QPOOL_CONFIG'], db_path=os.environ['QPOOL_DB'],
                          python=sys.executable, code_root=str(doctor.SOURCE),
                          managed=dict(model_provider='openai', openai_base_url=url))
        self.save()

    def save(self):
        (self.root / 'desktop.json').write_text(json.dumps(self.state))

    def test_command_on_empty_home_never_opens_database_or_bootstraps_service(self):
        out = io.StringIO()
        with patch('qp.cli.Database') as db, patch('qp.desktop.token') as token, \
                patch('subprocess.Popen') as spawn, redirect_stdout(out):
            cli.main(['doctor'])
            db.assert_not_called()
            token.assert_not_called()
            spawn.assert_not_called()
        self.health.assert_called_once_with(self.root, 8765)
        self.assertIn('未监听', out.getvalue())
        self.assertIn('未发现接入记录', out.getvalue())
        self.assertIn('~/pools.json', out.getvalue())
        self.assertIn('~/db', out.getvalue())
        self.assertIn('qpool web --port 8765', out.getvalue())
        self.assertEqual([], list(self.home.iterdir()))
        with self.assertRaises(SystemExit):
            cli.main(['doctor', '--port', '0'])
        self.assertEqual(1, self.health.call_count)

    def test_effective_paths_dependencies_and_saved_settings_do_not_touch_login(self):
        self.root.mkdir()
        config = self.home / 'pools.json'
        account = {'id': 'sensitive-account', 'agent': 'codex',
                   'source': {'expected_subject': 'sensitive-subject', 'subject_field': 'id',
                              'credentials_file': str(self.home / 'auth.json'), 'fields': {}}}
        config.write_text(json.dumps({'accounts': [account]}))
        routes = self.root / 'routes.json'
        routes.write_text('{"routes":[{"id":"sensitive-route"}]}')
        project = self.home / '.qpool/console/pools.json'
        project.parent.mkdir(parents=True)
        project.write_text('sensitive-unselected')
        with patch('qp.doctor.shutil.which', side_effect=lambda cmd: '/bin/codex' if cmd == 'codex' else None), \
                patch('qp.profiles.credentials', side_effect=AssertionError), \
                patch('sqlite3.connect', side_effect=AssertionError):
            previous = Path.cwd()
            try:
                os.chdir(self.home)
                output = doctor.report()
            finally:
                os.chdir(previous)
        self.assertIn('另有 .qpool/console/pools.json', output)
        self.assertIn('Codex CLI 已找到', output)
        self.assertIn('CLIProxyAPI 未找到', output)
        self.assertIn('已配置 1 个', output)
        self.assertIn('已保存 1 个', output)
        self.assertNotIn('sensitive', output)
        self.assertFalse((self.home / 'db').exists())
        config.write_text('{"accounts": null}')
        routes.write_text('{"routes":"sensitive"}')
        output = doctor.report()
        self.assertIn('无法确认，请检查账号配置文件', output)
        self.assertIn('无法确认，请检查 native/routes.json', output)
        self.assertNotIn('sensitive', output)

    def test_legacy_gateway_and_mismatched_config_never_infer_settings(self):
        self.connect()
        self.health.side_effect = None
        self.health.return_value = {'active': True}
        output = doctor.report()
        self.health.assert_called_once_with(self.root, 12345)
        self.assertIn('原生直通', output)
        self.assertIn('版本无法确认', output)
        self.assertNotIn('已开启', output)
        self.state['config_path'] = str(self.home / 'other/config.toml')
        self.save()
        self.health.side_effect = CollectorError('private upstream data')
        output = doctor.report(12346)
        self.health.assert_called_with(self.root, 12346)
        self.assertIn('CODEX_HOME', output)
        self.assertIn('指定端口', output)
        self.assertIn('其他配置', output)
        self.assertNotIn('private', output)
        self.assertNotIn('已启用', output)

    def test_separate_pinned_versions_and_missing_python(self):
        self.connect()
        old = self.home / 'old release'
        source = old / 'lib/python3.11/site-packages'
        shutil.copytree(doctor.SOURCE / 'qp', source / 'qp', ignore=shutil.ignore_patterns('__pycache__'))
        (source / 'qp/cli.py').write_text('# previous release')
        (old / 'BUILD').write_text('qpool main ' + 'e' * 40 + '\n')
        self.state['code_root'] = str(source)
        self.save()
        with patch('qp.desktop.subprocess.run') as launch:
            launch.return_value.returncode = 0
            desktop.install_startup(self.root, self.state)
        proxy, launcher = control.control_scripts(self.root, sys.executable, doctor.SOURCE, sys.executable)
        for name, body in [('codex-control', proxy), ('launch-controlled-codex', launcher)]:
            file = self.root / name
            file.write_text(body)
            file.chmod(0o700)
        result = doctor.report()
        self.assertIn('提交 eeeeeeeeeeee', result)
        self.assertEqual(1, result.count('与命令行版本不一致'))
        self.assertEqual(2, result.count(doctor.build_info()['code']))
        self.state['python'] = '/missing-qpool-python'
        self.save()
        self.assertIn('启动文件与接入记录不匹配', doctor.report())
        desktop.startup_path(self.root)[0].unlink()
        with patch('qp.desktop.subprocess.run') as launch:
            launch.return_value.returncode = 0
            desktop.install_startup(self.root, self.state)
        self.assertIn('Python 启动路径失效', doctor.report())
        (self.root / 'desktop-service.py').unlink()
        self.assertIn('后台启动脚本缺失', doctor.report())
        file.write_text('private changed launcher')
        result = doctor.report()
        self.assertIn('启动器已变化', result)
        self.assertNotIn('private', result)

    def test_legacy_provider_requires_config_and_port_match(self):
        self.connect()
        provider = {'base_url': 'http://127.0.0.1:12345/v1'}
        self.state.update(hot_switch=False, managed={'model_provider': 'qpool'}, provider=provider)
        self.save()
        Path(self.state['config_path']).write_text(
            'model_provider="qpool"\n[model_providers.qpool]\nbase_url="http://127.0.0.1:12345/v1"')
        result = doctor.report()
        self.assertIn('旧版入口配置匹配', result)
        self.assertNotIn('默认模式', result)
        self.state['port'] = 12346
        self.save()
        self.assertIn('旧入口端口无法确认', doctor.report())

    def test_bad_files_and_responses_are_not_echoed_or_executed(self):
        self.connect()
        (self.home / 'codex/config.toml').write_text('model_provider="private"')
        for name in ('codex-control', 'launch-controlled-codex'):
            file = self.root / name
            file.write_text('raise Exception("private")')
            file.chmod(0o700)
        self.health.side_effect = None
        self.health.return_value = {'active': 'private', 'auto_failover': 'private', 'build': {'code': 'private'}}
        output = doctor.report()
        self.assertIn('配置不匹配', output)
        self.assertIn('无法确认', output)
        self.assertNotIn('private', output)
        (self.root / 'desktop.json').write_text('{"port":true}')
        self.health.side_effect = TimeoutError('private')
        output = doctor.report()
        self.assertIn('端口无效', output)
        self.assertIn('超时', output)
        self.assertNotIn('private', output)
