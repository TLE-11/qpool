"""Read-only diagnostics. Never initialize the gateway, database or login helpers."""
import ast
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import warnings

from . import desktop, profiles
from .collectors.base import CollectorError
from .db import default_db_path

SOURCE = Path(__file__).resolve().parent.parent
UNKNOWN = '无法确认'


def configuration_id(db_path):
    # Two pool files in one directory share a runtime folder, but not a route.
    paths = (str(profiles.config_path().resolve()), str(Path(db_path).resolve()))
    return hashlib.sha256(json.dumps(paths).encode()).hexdigest()[:24]


def build_info(source=SOURCE):
    """Compare package contents even for editable installs without a release manifest."""
    package = source / 'qp'
    digest = hashlib.sha256()
    try:
        if not all((package / name).is_file() for name in ('__init__.py', '__main__.py', 'cli.py', 'web.py', 'desktop.py')):
            return None
        for folder in ('', 'collectors', '_vendor', '_vendor/hiroute', 'static'):
            directory = package / folder
            if directory.is_symlink():
                return None
            for path in sorted(directory.iterdir()):
                if path.suffix not in ('.py', '.js', '.html', '.css'):
                    continue
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
                    return None
                digest.update(path.relative_to(package).as_posix().encode() + b'\0')
                digest.update(hashlib.sha256(path.read_bytes()).digest())
    except (OSError, ValueError):
        return None
    result = {'code': digest.hexdigest()[:16]}
    # qpool releases keep BUILD at the venv root, above lib/python*/site-packages.
    if source.name == 'site-packages' and len(source.parents) >= 3:
        manifest = source.parents[2] / 'BUILD'
        try:
            if manifest.is_file() and not manifest.is_symlink():
                with manifest.open('rb') as stream:
                    match = re.fullmatch(rb'qpool main ([0-9a-f]{40})', stream.readline(100).strip())
                if match:
                    result['commit'] = match[1].decode()[:12]
        except OSError:
            pass
    return result


def _version(info, cli):
    # Never echo arbitrary strings from the port or a manifest.
    code = info.get('code') if isinstance(info, dict) else None
    if not isinstance(code, str) or not re.fullmatch('[0-9a-f]{16}', code):
        return '版本无法确认'
    commit = info.get('commit')
    label = '代码 ' + code
    valid_commit = isinstance(commit, str) and re.fullmatch('[0-9a-f]{12}', commit)
    if valid_commit:
        label = '提交 ' + commit + ' · ' + label
    if cli and code != cli['code']:
        label += '（与命令行版本不一致）'
    elif cli and cli.get('commit') and valid_commit and cli['commit'] != commit:
        label += '（提交不同，代码一致）'
    return label


def _gateway(root, port, cli):
    try:
        live = desktop.health(root, port)
    except ConnectionRefusedError:
        return [f'本地网关    未监听，核对配置和端口后可运行 qpool web --port {port}']
    except CollectorError:
        return ['本地网关    端口属于其他配置或服务不兼容，请核对端口']
    except (OSError, http.client.HTTPException, ValueError, AttributeError, RecursionError):
        return ['本地网关    无法确认，连接超时或健康响应异常']
    if 'configuration' in live and live['configuration'] != configuration_id(default_db_path()):
        return ['本地网关    配置文件或数据库路径不一致，请核对 QPOOL_CONFIG 和 QPOOL_DB']
    active = live.get('active')
    auto = live.get('auto_failover')
    routing = '已启用' if active is True else '未启用' if active is False else UNKNOWN
    failover = UNKNOWN
    if active is False:
        failover = '不适用'
    elif active is True and type(auto) is bool:
        failover = '已开启' if auto else '未开启'
    version = _version(live.get('build'), cli)
    if 'configuration' not in live:
        version += '（仅核对了配置目录）'
    lines = ['本地网关    已响应 · ' + version, '活动路由    ' + routing, '自动切换订阅  ' + failover]
    if active is True:
        lines.append('试用建议    在「Agent 接入」打开专用 CLI，新建聊天提问后查看接入结果。')
    elif active is False:
        lines.append('启用路由    在「Agent 接入」选择已保存的方案并启用。')
    return lines


def _read(path, limit=65536):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError
    return path.read_text(encoding='utf-8')


def _executable(path):
    return path.is_absolute() and path.is_file() and os.access(path, os.X_OK)


def _desktop(state):
    config = Path(os.environ.get('CODEX_HOME', '~/.codex')).expanduser() / 'config.toml'
    if Path(state['config_path']).resolve() != config.resolve():
        return '接入记录与当前 CODEX_HOME 不一致'
    if not config.is_file():
        return '未找到 Codex 配置文件'
    _, doc = desktop.read_config(config)
    if not state['managed'] or doc.get('profile') or not desktop.config_matches(state, doc):
        return '配置不匹配，请检查 Codex 接入设置'
    hot = state.get('hot_switch') is True
    url = f"http://127.0.0.1:{state['port']}"
    if hot or state.get('transport') == 'builtin-openai':
        prefix = '/switch/v1' if hot else '/legacy/v1'
        if doc.get('openai_base_url') != url + prefix or doc.get('model_provider') != 'openai':
            return '配置与接入端口不匹配'
    elif state['provider'].get('base_url') != url + '/v1':
        return '旧入口端口无法确认'
    if not hot:
        return '旧版入口配置匹配'
    mode = {'native': '原生直通', 'qpool': 'qpool 路由'}.get(state.get('switch_mode'), UNKNOWN)
    return '常驻入口配置匹配\n默认模式    ' + mode


def _startup(root, state, cli):
    plist, label = desktop.startup_path(root)
    if not plist.exists() and not plist.is_symlink():
        return '未配置登录自启'
    helper = root / 'desktop-service.py'
    if not helper.is_file():
        return '后台启动脚本缺失'
    script, definition = desktop.startup_files(root, state, label)
    if _read(plist) != definition or _read(helper) != script:
        return '启动文件与接入记录不匹配'
    if (Path(state['pool_config']).resolve() != profiles.config_path().resolve()
            or Path(state['db_path']).resolve() != default_db_path().resolve()):
        return '将使用不同的配置或数据库，请核对路径'
    if not _executable(Path(state['python'])):
        return 'Python 启动路径失效'
    source = Path(state['code_root'])
    info = build_info(source) if source.is_absolute() else None
    return _version(info, cli) if info else '代码路径失效或不可读'


def _control(root, cli):
    wrapper, launcher = root / 'codex-control', root / 'launch-controlled-codex'
    if not any(path.exists() or path.is_symlink() for path in (wrapper, launcher)):
        return '未生成启动器'
    if not _executable(wrapper) or not _executable(launcher):
        return '启动器缺失或不可执行'
    # Recover literal paths from the generated shim without executing it.
    from .control import control_scripts
    script = _read(wrapper)
    lines = script.splitlines()
    python = lines[0][2:]
    with warnings.catch_warnings():
        warnings.simplefilter('error')
        source = ast.literal_eval(lines[2].removeprefix('sys.path.insert(0, ').removesuffix(')'))
        _, binary = ast.literal_eval(lines[4].removeprefix('main'))
    if (script, _read(launcher)) != control_scripts(root, python, source, binary):
        return '启动器已变化，请检查模型同步入口'
    if not _executable(Path(python)) or not _executable(Path(binary)):
        return 'Python 或 Codex 启动路径失效'
    source = Path(source)
    info = build_info(source) if source.is_absolute() and (source / 'qp/control_proxy.py').is_file() else None
    return _version(info, cli) if info else '代码路径失效或不可读'


def _display(path):
    try:
        path = Path('~') / path.relative_to(Path.home().resolve())
    except ValueError:
        pass
    return ''.join(c if c.isprintable() else '?' for c in str(path))


def _setup(config, root):
    """Inspect saved settings only. Never follow login references or open SQLite."""
    lines = ['账号配置    ' + _display(config)]
    try:
        db = default_db_path().resolve()
        lines.append('额度数据库  ' + _display(db) + ('（文件存在）' if db.is_file() else '（未找到文件）'))
    except (OSError, RuntimeError, ValueError):
        lines.append('额度数据库  无法确认，请检查 QPOOL_DB')
    if 'QPOOL_CONFIG' in os.environ and not os.environ.get('QPOOL_DB'):
        lines.append('路径提示    自定义账号配置仍使用默认额度库，请核对 QPOOL_DB。')
    project = Path('.qpool/console/pools.json')
    if project.is_file() and project.resolve() != config:
        lines.append('路径提示    当前目录另有 .qpool/console/pools.json，未加载。请核对 QPOOL_CONFIG 和 QPOOL_DB。')
    codex = shutil.which('codex')
    adapter = shutil.which('CLIProxyAPI') or shutil.which('cliproxyapi')
    lines.append('命令依赖    Codex CLI ' + ('已找到' if codex else '未找到，请检查 PATH')
                 + ' · CLIProxyAPI ' + ('已找到' if adapter else '未找到（订阅账号需要，请检查 PATH）'))
    try:
        if config.exists():
            raw = json.loads(_read(config, 8 * 1024 * 1024))
            if not isinstance(raw, dict):
                raise ValueError
            accounts = profiles.load(raw)['accounts']
        else:
            accounts = {}
        count = sum(a['agent'] in ('codex', 'openai_api') for a in accounts.values())
        lines.append('接入账号    ' + (f'已配置 {count} 个，未检查登录和额度' if count else '尚未配置，请在「账号与模型」中接入'))
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, CollectorError):
        lines.append('接入账号    无法确认，请检查账号配置文件')
    path = root / 'routes.json'
    try:
        routes = json.loads(_read(path, 8 * 1024 * 1024))['routes'] if path.exists() else []
        if not isinstance(routes, list) or not all(isinstance(r, dict) and r.get('id') for r in routes):
            raise ValueError
        lines.append('路由方案    ' + (f'已保存 {len(routes)} 个' if routes else '尚未配置，接入账号后请创建方案'))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        lines.append('路由方案    无法确认，请检查 native/routes.json')
    return lines


def report(port=None):
    try:
        config = profiles.config_path().resolve()
        root = config.parent / 'native'
        setup = _setup(config, root)
    except (OSError, ValueError, RuntimeError):
        return '无法确认配置目录，请检查 QPOOL_CONFIG'
    cli = build_info()
    lines = ['qpool 运行状态', '命令行      ' + _version(cli, cli), *setup]
    path = root / 'desktop.json'
    state = None
    if path.exists() or path.is_symlink():
        try:
            data = json.loads(_read(path))
            if type(data['port']) is not int or not 1 <= data['port'] <= 65535:
                raise ValueError
            state = data
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            lines.append('桌面接入    接入记录不可读或端口无效')
    else:
        lines.append('桌面接入    未发现接入记录')
    if state:
        for title, check in [('桌面接入', lambda: _desktop(state)),
                             ('后台自启', lambda: _startup(root, state, cli)),
                             ('模型同步', lambda: _control(root, cli) if state.get('hot_switch') is True else '不适用')]:
            try:
                result = check()
            except (OSError, ValueError, SyntaxError, KeyError, TypeError, IndexError,
                    AttributeError, RuntimeError, Warning, CollectorError):
                result = '无法确认，请检查配置或启动文件'
            lines.append(title + '    ' + result)
        if port and port != state['port']:
            lines.append(f"指定端口与桌面端口 {state['port']} 不同，以下仅检查指定端口")
    port = port or (state['port'] if state else 8765)
    lines.append(f'检查地址    127.0.0.1:{port}')
    try:
        lines.extend(_gateway(root, port, cli))
    except (OSError, ValueError, RuntimeError):
        lines.append('本地网关    无法核对配置路径，请检查 QPOOL_CONFIG 和 QPOOL_DB')
    lines.append('启动文件只反映下次启动的配置，无法据此确认当前聊天的实际入口。')
    lines.append('如有版本差异，建议等当前任务结束后再处理。')
    return '\n'.join(lines)
