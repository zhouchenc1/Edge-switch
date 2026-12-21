"""Uploaded over SSH stdin; Python 3.8+, no third-party dependencies."""
import hashlib
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import platform
import re
import selectors
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import urllib.parse
import zipfile


PROXIES = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy')


TOOL_PACKAGES = {
    'codex': ('@openai/codex', 'codex'),
    'harness': ('@deepseek-ai/dsh', 'dsh'),
    'claude': ('@anthropic-ai/claude-code', 'claude'),
    'gemini': ('@google/gemini-cli', 'gemini'),
    'opencode': ('opencode-ai', 'opencode'),
}

PUBLIC_PROGRAMS = Path('/opt/edge-switch')

# The standalone remote launcher uses the same resolver as the agent so a newly
# opened CLI follows the public version without rewriting workspace settings.
CODEX_PROGRAM_RESOLVER = r"""
def trusted_program_path(root, path):
    try:
        path = Path(path)
        if not path.is_absolute() or root.resolve() != root:
            return False
        requested = path.relative_to(root)
        if '..' in requested.parts:
            return False
        resolved = path.resolve(strict=True).relative_to(root)
        paths = [root]
        for parts in (requested.parts, resolved.parts):
            paths.extend(root.joinpath(*parts[:index]) for index in range(1, len(parts) + 1))
        return all(info.st_uid == 0 and (stat.S_ISLNK(info.st_mode) or not info.st_mode & 0o022)
                   for info in (item.lstat() for item in paths))
    except (OSError, ValueError, RuntimeError, TypeError):
        return False


def public_codex_program(root):
    marker = root / 'tools/codex/current.json'
    try:
        if not trusted_program_path(root, marker):
            return None
        value = json.loads(marker.read_text(encoding='utf-8'))
        binary = Path(value['binary'])
        runtime = Path(value['runtime'])
        node = runtime / 'bin/node'
        if (trusted_program_path(root, binary) and binary.is_file() and os.access(binary, os.X_OK)
                and trusted_program_path(root, node) and node.is_file() and os.access(node, os.X_OK)):
            return dict(binary=str(binary), runtime=str(runtime), version=str(value.get('version', '?')),
                        source='device_shared')
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def codex_program(workspace, public_root):
    marker = workspace / 'tools/codex/current.json'
    try:
        private = json.loads(marker.read_text(encoding='utf-8'))
    except FileNotFoundError:
        private = None
    if private and private.get('prefer_private') and os.access(private['binary'], os.X_OK):
        return private
    public = public_codex_program(public_root)
    if public:
        return public
    if private is None:
        raise FileNotFoundError('\u672a\u627e\u5230\u5de5\u4f5c\u73af\u5883 Codex\uff0c\u8bf7\u5b89\u88c5\u6216\u63a5\u5165\u5df2\u6709\u5de5\u5177')
    return private


def prepend_codex_runtime(env, program):
    if program.get('runtime'):
        env['PATH'] = str(Path(program['runtime']) / 'bin') + os.pathsep + env.get('PATH', '')
    return env
"""
exec(CODEX_PROGRAM_RESOLVER)


def clean_env(proxy=''):
    env = os.environ.copy()
    for name in PROXIES:
        env.pop(name, None)
    if proxy:
        env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, http_proxy=proxy, https_proxy=proxy)
    env.update(NO_PROXY='localhost,127.0.0.1,::1', no_proxy='localhost,127.0.0.1,::1')
    return env


def private_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + '.tmp')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        stream.write(text)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))


def scope(payload):
    name = payload['scope']
    if not re.fullmatch(r'[a-f0-9]{32}', name):
        raise ValueError('Invalid workspace ID')
    return Path.home() / '.local/share/edge-ssh-ai' / name


def command(args, env=None, timeout=25):
    p = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True, start_new_session=True)
    try:
        output, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGTERM)
        try:
            p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.communicate()
        raise RuntimeError('操作超时；已停止本次任务进程，保留安装阶段目录供排查')
    if p.returncode:
        # Tool installers never receive API keys. Bound output for diagnostics.
        raise RuntimeError(output[-3000:] or 'Command failed')
    return output.strip()


def discover_tools(root):
    """Read executable metadata only; never inspect another environment's credentials."""
    shared = root.parent
    runtime = root / 'runtime'
    if not (runtime / 'bin/node').is_file():
        runtime = next((x for x in sorted(shared.glob('*/runtime'))
                        if (x / 'bin/node').is_file()), None)
    public_codex = public_codex_program(PUBLIC_PROGRAMS)
    if not runtime:
        shared_runtime = public_codex['runtime'] if public_codex else public_node_runtime()
        if shared_runtime:
            runtime = Path(shared_runtime)
    tools = {}
    for tool, (_, executable) in TOOL_PACKAGES.items():
        candidates = [root / 'tools' / tool / 'current.json']
        candidates += sorted(shared.glob('*/tools/' + tool + '/current.json'))
        found = public_codex if tool == 'codex' else None
        for path in dict.fromkeys(candidates):
            try:
                value = json.loads(path.read_text())
                binary = Path(value['binary'])
                if not binary.is_absolute() or not binary.is_file() or not os.access(str(binary), os.X_OK):
                    continue
                if found and (path != candidates[0] or not value.get('prefer_private')):
                    break
                found = dict(binary=str(binary), version=str(value.get('version', '?')),
                             source='current' if path == candidates[0] else 'other_environment')
                break
            except (OSError, ValueError, KeyError, TypeError):
                continue
        if found is None:
            binary = shutil.which(executable)
            if binary:
                found = dict(binary=binary, version='待验证', source='PATH')
        tools[tool] = found
    return dict(runtime=str(runtime) if runtime else '', tools=tools)


def reuse_tools(p):
    """Reference validated program installations, retaining all environment state locally."""
    root = scope(p)
    inventory = discover_tools(root)
    required = p.get('tools', ['codex', 'harness'])
    if p.get('public_codex'):
        if required != ['codex']:
            raise ValueError('请选择公共 Codex')
        public = public_codex_program(PUBLIC_PROGRAMS)
        if not public:
            raise ValueError('板卡尚未安装可用的公共 Codex')
        inventory['tools']['codex'] = public
    if any(t not in TOOL_PACKAGES for t in required):
        raise ValueError('无效的工具名称')
    shared_codex_only = required == ['codex'] and (inventory['tools']['codex'] or {}).get('source') == 'device_shared'
    if not shared_codex_only and not (root / 'runtime/bin/node').is_file():
        if not inventory['runtime']:
            raise ValueError('未发现可复用的受管 Node.js，请先安装运行环境')
        runtime = Path(inventory['runtime']).resolve()
        version = command([str(runtime / 'bin/node'), '--version'])
        if not re.match(r'^v(?:2[4-9]|[3-9]\d)\.', version):
            raise ValueError('已有受管 Node.js 版本不足，请安装运行环境')
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = root / 'runtime'
        if destination.exists() or destination.is_symlink():
            raise ValueError('当前环境运行目录不完整，请检查后重新安装')
        destination.symlink_to(runtime, target_is_directory=True)
    result = {}
    for tool in required:
        found = inventory['tools'][tool]
        if not found:
            raise ValueError('板卡未发现可复用的 ' + tool + '，请在 AI 工具安装')
        env = tool_env(p, root)
        if tool == 'codex':
            prepend_codex_runtime(env, found)
        env.update(CODEX_HOME=str(root / 'codex-home'), DSH_HOME=str(root / 'harness-home'),
                   DSH_TELEMETRY_MODE='DISABLED')
        version = command([found['binary'], '--version'], env=env, timeout=30)
        metadata = root / 'tools' / tool / 'current.json'
        if not metadata.is_file():
            private_write(metadata, json.dumps(dict(version=found['version'], binary=found['binary'],
                                                   reused=True)))
        elif p.get('public_codex'):
            previous = json.loads(metadata.read_text())
            previous.pop('prefer_private', None)
            private_write(metadata, json.dumps(previous))
        result[tool] = dict(version=version, source=found['source'])
    return dict(message='已有程序已验证并接入当前环境；账号和任务未共享', tools=result)


def diagnose(p):
    root = scope(p)
    home = Path.home()
    mem = {}
    if Path('/proc/meminfo').exists():
        for line in Path('/proc/meminfo').read_text().splitlines():
            key, value = line.split(':', 1)
            if key in ('MemTotal', 'MemAvailable'):
                mem[key] = int(value.split()[0]) // 1024
    inventory = discover_tools(root)
    runtime = root / 'runtime/bin/node'
    node = str(runtime) if runtime.exists() else (
        str(Path(inventory['runtime']) / 'bin/node') if inventory['runtime'] else shutil.which('node'))
    version = command([node, '--version']) if node else '未安装'
    return dict(claude=bool(inventory['tools']['claude']), gemini=bool(inventory['tools']['gemini']),
                opencode=bool(inventory['tools']['opencode']), user=command(['id', '-un']), home=str(home), arch=platform.machine(),
                libc=' '.join(platform.libc_ver()), memory_mb=mem,
                disk_free_mb=shutil.disk_usage(str(home)).free // 1024**2,
                node=version, managed_runtime=runtime.exists(),
                codex=bool(inventory['tools']['codex']),
                tool_inventory=inventory, public_codex=public_codex_program(PUBLIC_PROGRAMS),
                public_runtime=public_node_runtime(), public_admin=hasattr(os, 'geteuid') and os.geteuid() == 0,
                scoped_codex=(root / 'tools/codex/current.json').exists(),
                scoped_harness=(root / 'tools/harness/current.json').exists(),
                codex_configured=(root / 'launch.json').exists() and (root / 'codex-home/config.toml').exists(),
                codex_extension=any((home / '.vscode-server/extensions').glob('openai.chatgpt-*/package.json')),
                harness=bool(inventory['tools']['harness']),
                flock=bool(shutil.which('flock')),
                vscode_server=(home / '.vscode-server').exists(),
                inherited_proxy=any(os.environ.get(k) for k in PROXIES),
                shell_proxy_files=[str(x) for x in [home / '.bashrc', home / '.profile']
                                   if x.exists() and '127.0.0.1:7890' in x.read_text(errors='replace')],
                harness_service=service_module().status(root))


def service_module():
    import types
    module = types.ModuleType('edge_harness_service')
    exec(compile(SERVICE_SOURCE, 'harness-service', 'exec'), module.__dict__)
    return module


def harness_start(p):
    if not (scope(p) / 'tools/harness/current.json').is_file():
        reuse_tools(dict(p, tools=['harness']))
    return service_module().start(scope(p), p['project'], p.get('proxy', ''),
                                  p['local_port'], p.get('background', True), SERVICE_SOURCE)


def harness_status(p):
    return service_module().status(scope(p), include_token=p.get('include_token', False))


def harness_stop(p):
    return service_module().stop(scope(p))


def api_test(p):
    if p.get('reuse'):
        p = tool_credentials(p) if p.get('tool', 'codex') != 'codex' else reuse_credentials(p)
    # No environment proxies or redirects; report only bounded, redacted API errors.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    proxy = p.get('proxy', '')
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({'http': proxy, 'https': proxy} if proxy else {}), NoRedirect())
    url = p['base_url'].rstrip('/')
    headers = {'Authorization': 'Bearer ' + p['key'], 'Content-Type': 'application/json',
               'Accept': 'application/json', 'User-Agent': 'EdgeSwitch/1.1.3'}
    protocol = p['protocol']
    if protocol not in ('responses', 'chat', 'anthropic', 'gemini'):
        raise ValueError('不支持的 API 协议')
    if protocol == 'anthropic':
        headers.pop('Authorization')
        headers.update({'x-api-key': p['key'], 'anthropic-version': '2023-06-01'})
        if not url.endswith('/v1'):
            url += '/v1'
    elif protocol == 'gemini':
        headers.pop('Authorization')
        headers['x-goog-api-key'] = p['key']
    data = None
    if p.get('infer'):
        if not str(p.get('model', '')).strip():
            raise ValueError('请填写模型 ID')
        if protocol == 'responses':
            url += '/responses'
            data = dict(model=p['model'], input='Reply with OK.', max_output_tokens=64)
        elif protocol == 'anthropic':
            url += '/messages'
            data = dict(model=p['model'], messages=[dict(role='user', content='Reply with OK.')], max_tokens=64)
        elif protocol == 'gemini':
            model = urllib.parse.quote(re.sub('^models/', '', p['model']), safe='')
            url += '/models/' + model + ':generateContent'
            data = dict(contents=[dict(parts=[dict(text='Reply with OK.')])], generationConfig=dict(maxOutputTokens=64))
        else:
            url += '/chat/completions'
            data = dict(model=p['model'], messages=[dict(role='user', content='Reply with OK.')], max_tokens=64)
        data = json.dumps(data).encode()
    else:
        url += '/models'
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with opener.open(request, timeout=40) as response:
            value = json.loads(response.read(2 * 1024 * 1024))
        if not isinstance(value, dict):
            raise ValueError('响应不是 JSON 对象')
        if p.get('infer'):
            if p['protocol'] == 'responses':
                output = value.get('output', [])
                ok = value.get('status') == 'completed' and isinstance(output, list) and any(
                    isinstance(item, dict) and item.get('type') == 'message' and isinstance(item.get('content'), list) and any(
                        isinstance(part, dict) and part.get('type') == 'output_text' and bool(part.get('text'))
                        for part in item['content'])
                    for item in output)
            elif protocol == 'anthropic':
                ok = any(isinstance(item, dict) and item.get('type') == 'text' and bool(item.get('text'))
                         for item in value.get('content', []))
            elif protocol == 'gemini':
                ok = any(isinstance(item, dict) and any(isinstance(part, dict) and bool(part.get('text'))
                         for part in item.get('content', {}).get('parts', [])) for item in value.get('candidates', []))
            else:
                choices = value.get('choices', [])
                message = choices[0].get('message', {}) if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
                ok = isinstance(message, dict) and isinstance(message.get('content'), str) and bool(message['content'].strip())
            if not ok:
                return dict(ok=False, message='HTTP 成功，但未得到所选协议的完整文本回答；请检查协议或输出额度')
            return dict(ok=True, message='最小推理成功；尚未验证流式响应与工具调用')
        models = value.get('models') if protocol == 'gemini' else value.get('data')
        if not isinstance(models, list):
            return dict(ok=False, message='模型列表格式不兼容；可手填模型并测试推理')
        field = 'name' if protocol == 'gemini' else 'id'
        ids = [re.sub('^models/', '', str(x[field])) for x in models if isinstance(x, dict) and field in x]
        return dict(ok=True, message='模型列表读取成功；尚未验证推理', models=ids[:1000], truncated=len(ids) > 1000)
    except urllib.error.HTTPError as exc:
        meaning = {401: '凭据无效', 403: '访问被拒绝', 404: '地址或接口不存在',
                   429: '请求限流或额度不足'}
        content_type = exc.headers.get('Content-Type', '') if exc.headers else ''
        detail = ''
        if 'json' in content_type.lower():
            try:
                body = json.loads(exc.read(16384))
                error = body.get('error', {}) if isinstance(body, dict) else {}
                if isinstance(error, dict):
                    detail = error.get('message', '')
                elif isinstance(error, str):
                    detail = error
                if isinstance(detail, str):
                    detail = detail.replace(p['key'], '[已隐藏]')
                    detail = re.sub(r'(?i)Bearer\s+\S+|\bsk-[A-Za-z0-9_-]+', '[已隐藏]', detail)
                    detail = re.sub(r'[\x00-\x1f\x7f]', ' ', detail)[:400]
                else:
                    detail = ''
            except (ValueError, OSError):
                detail = ''
        category = 'api'
        if exc.code == 503:
            category = 'provider_unavailable'
            meaning[503] = '供应商服务暂不可用'
            if '无可用渠道' in detail:
                meaning[503] = ('供应商没有可用于此模型的渠道；先核对模型 ID 是否与模型列表完全一致。'
                                '若一致仍失败，请检查供应商分组权限、余额或渠道状态')
        if exc.code == 403 and 'json' not in content_type.lower():
            category = 'gateway'
            meaning[403] = '网关或防护层拒绝请求；不能据此判断 API Key 无效'
        return dict(ok=False, status=exc.code, category=category,
                    route='代理' if proxy else '直连',
                    message='HTTP %s：%s%s' % (exc.code, meaning.get(exc.code, '服务返回错误'),
                                              ('；服务提示：' + detail) if detail else ''))
    except (urllib.error.URLError, OSError):
        return dict(ok=False, message='网络、TLS 或代理连接失败，请先检查线路')


def extract_runtime(archive, stage):
    with tarfile.open(str(archive)) as tar:
        members = tar.getmembers()
        for item in members:
            # Official archive needs files/directories/symlinks only; reject traversal.
            target = (stage / item.name).resolve()
            if os.path.commonpath([str(stage.resolve()), str(target)]) != str(stage.resolve()):
                raise ValueError('Unsafe archive path')
            if not (item.isfile() or item.isdir() or item.issym()):
                raise ValueError('Unsupported archive entry')
            if item.issym():
                link = (target.parent / item.linkname).resolve()
                if os.path.commonpath([str(stage.resolve()), str(link)]) != str(stage.resolve()):
                    raise ValueError('Unsafe archive link')
        tar.extractall(str(stage))
    children = list(stage.iterdir())
    if len(children) != 1:
        raise ValueError('Unexpected runtime layout')
    return children[0]


def public_node_runtime():
    marker = PUBLIC_PROGRAMS / 'runtimes/current.json'
    try:
        if trusted_program_path(PUBLIC_PROGRAMS, marker):
            runtime = Path(json.loads(marker.read_text(encoding='utf-8'))['runtime'])
            node = runtime / 'bin/node'
            if trusted_program_path(PUBLIC_PROGRAMS, node) and node.is_file() and os.access(node, os.X_OK):
                return str(runtime)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    codex = public_codex_program(PUBLIC_PROGRAMS)
    return codex['runtime'] if codex else ''


def public_directory(path):
    for directory in reversed([path, *path.parents]):
        try:
            directory.mkdir(mode=0o755)
            directory.chmod(0o755)
        except FileExistsError:
            pass
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError('公共程序目录必须是实际目录')
        info = directory.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('公共程序目录及其父目录必须由 root 管理')
    return path


@contextmanager
def public_install_lock():
    if not hasattr(os, 'geteuid') or os.geteuid() != 0:
        raise ValueError('请通过板卡的 root SSH 工作环境管理公共程序')
    import fcntl
    directory = public_directory(PUBLIC_PROGRAMS)
    fd = os.open(str(directory / '.edge-switch-programs.lock'),
                 os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'rb+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('板卡正在维护公共程序，请稍后重试') from None
        yield


def write_public_file(path, text, mode=0o644):
    fd, name = tempfile.mkstemp(dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            file.write(text)
            os.fchmod(file.fileno(), mode)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def publish_program(staged, destination):
    # npm launch links may point within a program tree. Refuse external links
    # and normalize permissions before publishing it to other Linux users.
    for path in [staged, *staged.rglob('*')]:
        if path.is_symlink():
            target = Path(os.readlink(path))
            if target.is_absolute() or not trusted_program_path(staged, path):
                raise ValueError('公共程序包含无法安全共享的链接')
        else:
            mode = path.stat().st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise ValueError('公共程序包含不支持的文件')
            path.chmod(0o755 if stat.S_ISDIR(mode) or mode & 0o111 else 0o644)
    staged.rename(destination)


def install_runtime(p):
    root = scope(p)
    archive = root / 'node.tar.xz'
    if hashlib.sha256(archive.read_bytes()).hexdigest() != p['sha256']:
        raise ValueError('Node.js SHA-256 mismatch')
    if p.get('public'):
        with public_install_lock():
            parent = public_directory(PUBLIC_PROGRAMS / 'runtimes')
            with tempfile.TemporaryDirectory(prefix='.node-', dir=parent) as staging:
                program = extract_runtime(archive, Path(staging))
                version = command([str(program / 'bin/node'), '--version'])
                if not re.fullmatch(r'v\d+\.\d+\.\d+', version):
                    raise ValueError('无法识别公共 Node.js 的版本')
                dest = parent / version
                if dest.exists() or dest.is_symlink():
                    node = dest / 'bin/node'
                    if not trusted_program_path(PUBLIC_PROGRAMS, node) or command([str(node), '--version']) != version:
                        raise ValueError('已存在的公共 Node.js 版本无法验证')
                else:
                    publish_program(program, dest)
                write_public_file(parent / 'current.json', json.dumps(dict(runtime=str(dest), version=version)))
            archive.unlink()
            return dict(node=version, path=str(dest), message='已安装或启用板卡公共 Node.js')
    dest = root / 'runtime'
    if dest.exists():
        raise RuntimeError('独立 Node 已存在；不覆盖运行中的版本')
    with tempfile.TemporaryDirectory(prefix='runtime-stage-', dir=root) as staging:
        program = extract_runtime(archive, Path(staging))
        version = command([str(program / 'bin/node'), '--version'])
        program.rename(dest)
    archive.unlink()
    return dict(node=version, path=str(dest))


def tool_env(p, root):
    env = clean_env(p.get('proxy', ''))
    for name in list(env):
        if re.search(r'(API_KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)', name, re.I):
            env.pop(name, None)
    env['PATH'] = str(root / 'runtime/bin') + os.pathsep + env.get('PATH', '')
    # Keep npm user configuration/caches scoped to this workbench.
    env['npm_config_userconfig'] = str(root / 'npmrc')
    env['npm_config_cache'] = str(root / 'npm-cache')
    env['npm_config_registry'] = 'https://registry.npmjs.org/'
    return env


def install_tool(p):
    root = scope(p)
    tool = p['tool']
    package, binary_name = TOOL_PACKAGES[tool]
    version = p['version']
    if not re.fullmatch(r'\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?', version):
        raise ValueError('需要明确的 npm 版本号，例如 1.2.3')
    if p.get('public'):
        if tool != 'codex':
            raise ValueError('公共工具管理当前支持 Codex')
        return install_public_codex(p, root, package, binary_name, version)
    found = discover_tools(root)['tools'][tool]
    if (not (root / 'tools' / tool / 'current.json').is_file() and found
            and found['version'] == version and found['source'] != 'device_shared'):
        return reuse_tools(dict(p, tools=[tool]))
    if not (root / 'runtime/bin/node').exists():
        if not public_node_runtime():
            raise RuntimeError('请先安装独立 Node.js 运行环境')
        reuse_tools(dict(p, tools=[]))
    if shutil.disk_usage(str(Path.home())).free < 1536 * 1024**2:
        raise RuntimeError('可用空间不足 1.5 GB')
    dest = root / 'tools' / tool / version
    env = tool_env(p, root)
    if dest.exists():
        binary = dest / 'node_modules/.bin' / binary_name
        result = command([str(binary), '--version'], env, timeout=60)
        private_write(dest.parent / 'current.json', json.dumps(dict(version=version, binary=str(binary), prefer_private=tool == 'codex')))
        return dict(tool=tool, version=result, message='复用已安装版本')
    stage = dest.with_name(version + '.install-' + str(time.time_ns()))
    stage.mkdir(parents=True, mode=0o700)
    npm = str(root / 'runtime/bin/npm')
    command([npm, 'install', '--prefix', str(stage), '--engine-strict', '--no-audit', '--no-fund',
             '--prefer-offline', '--fetch-retries=1', '--fetch-timeout=60000',
             package + '@' + version], env, timeout=1800)
    binary = stage / 'node_modules/.bin' / binary_name
    result = command([str(binary), '--version'], env, timeout=60)
    stage.rename(dest)
    binary = dest / 'node_modules/.bin' / binary_name
    private_write(dest.parent / 'current.json', json.dumps(dict(version=version, binary=str(binary), prefer_private=tool == 'codex')))
    return dict(tool=tool, version=result)


def install_public_codex(p, root, package, binary_name, version):
    with public_install_lock():
        runtime = public_node_runtime()
        if not runtime:
            raise ValueError('请先安装板卡公共 Node.js')
        parent = public_directory(PUBLIC_PROGRAMS / 'tools/codex')
        dest = parent / version
        env = prepend_codex_runtime(tool_env(p, root), {'runtime': runtime})
        env['npm_config_userconfig'] = os.devnull
        binary = dest / 'node_modules/.bin' / binary_name
        if dest.exists() or dest.is_symlink():
            if not trusted_program_path(PUBLIC_PROGRAMS, binary):
                raise ValueError('已存在的公共 Codex 版本无法验证')
            result = command([str(binary), '--version'], env=env, timeout=60)
        else:
            if shutil.disk_usage(str(parent)).free < 512 * 1024**2:
                raise ValueError('公共程序分区可用空间不足 512 MB')
            with tempfile.TemporaryDirectory(prefix='.codex-', dir=parent) as staging:
                program = Path(staging) / 'program'
                program.mkdir()
                npm = str(Path(runtime) / 'bin/npm')
                command([npm, 'install', '--prefix', str(program), '--engine-strict', '--ignore-scripts',
                         '--no-audit', '--no-fund', '--fetch-retries=1', '--fetch-timeout=60000',
                         package + '@' + version], env=env, timeout=1800)
                result = command([str(program / 'node_modules/.bin' / binary_name), '--version'], env=env, timeout=60)
                publish_program(program, dest)
        entry = public_directory(PUBLIC_PROGRAMS / 'bin') / 'codex'
        if not entry.exists() and not entry.is_symlink():
            write_public_file(entry, with_codex_resolver(PUBLIC_CODEX_ENTRY), mode=0o755)
        write_public_file(parent / 'current.json', json.dumps(dict(version=version, binary=str(binary), runtime=runtime)))
        return dict(tool='codex', version=result, message='板卡公共 Codex 已更新，下次启动时使用新版本')


def codex_history_busy(homes):
    """Migration is offline: do not rewrite files owned by an active app-server."""
    wanted = {str(home.resolve()) for home in homes}
    for process in Path('/proc').glob('[0-9]*'):
        try:
            if process.name == str(os.getpid()):
                continue
            values = (process / 'environ').read_bytes().split(b'\0')
            if any(value.startswith(b'CODEX_HOME=') and str(Path(os.fsdecode(value[11:])).resolve()) in wanted for value in values):
                return True
        except PermissionError:
            # Do not assume a matching but unreadable process is idle.
            try:
                if (process / 'status').stat().st_uid == os.getuid() and 'codex' in (process / 'comm').read_text().lower():
                    return True
            except OSError:
                pass
        except (OSError, ValueError):
            continue
    return False


def _history_fingerprint(path):
    if not path.exists():
        return None
    digest = hashlib.sha256()
    files = sorted(p for p in path.rglob('*') if p.is_file()) if path.is_dir() else [path]
    wal = path.with_name(path.name + '-wal')
    # Merely opening a WAL-mode DB can create an empty/header-only sidecar.
    # Actual frames must participate in drift detection, including uncheckpointed commits.
    if path.suffix == '.sqlite' and wal.exists() and wal.stat().st_size > 32:
        files.append(wal)
    for file in files:
        digest.update(str(file.relative_to(path) if path.is_dir() else file.name).encode())
        with file.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
    return digest.hexdigest()


def _normalize_codex_rollout(content):
    """Normalize indexing metadata, preserving all other rollout bytes."""
    lines = content.splitlines(keepends=True)
    try:
        header = json.loads(lines[0])
        canonical_id = header.get('payload', {}).get('id')
    except (ValueError, AttributeError, IndexError):
        raise ValueError('Codex 历史文件格式无效；未迁移，请保留原记录后排查') from None
    for index, line in enumerate(lines):
        try:
            item = json.loads(line)
        except ValueError:
            # A trailing partial event must remain recoverable, byte for byte.
            continue
        if not isinstance(item, dict) or not isinstance(item.get('payload'), dict):
            continue
        payload = item['payload']
        owner, field = None, None
        if item.get('type') == 'session_meta' and payload.get('id') == canonical_id:
            owner, field = payload, 'model_provider'
        elif item.get('type') == 'event_msg' and payload.get('type') == 'thread_settings_applied':
            # Codex reindexing reads these events regardless of their thread_id.
            owner, field = payload.get('thread_settings'), 'model_provider_id'
        if isinstance(owner, dict) and owner.get(field) == 'openai':
            owner[field] = 'edge'
            ending = line[len(line.rstrip(b'\r\n')):]
            lines[index] = json.dumps(item, ensure_ascii=False).encode() + ending
    return b''.join(lines)


def _upgrade_codex_history_metadata(root, homes, shared, manifest):
    """Repair v1's header-only rewrite offline; keep every attempt's snapshot."""
    if manifest.get('metadata_version', 1) >= 2:
        return
    if codex_history_busy(homes):
        raise ValueError('升级统一历史前，请关闭此工作环境的远程 VS Code 窗口及 Codex 终端，再重新同步；原记录未改动')
    names = {'sessions', 'archived_sessions'} | {path.name for path in shared.glob('state_*.sqlite')}
    fingerprints = {name: _history_fingerprint(shared / name) for name in names}
    backup = root / ('codex-history-backup-v2-' + str(time.time_ns()))
    backup.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix='history-metadata-stage-', dir=str(root)) as directory:
        stage = Path(directory)
        replacements = []
        databases = []
        for name in sorted(names):
            source = shared / name
            if not source.exists():
                continue
            snapshot = backup / name
            if source.is_dir():
                shutil.copytree(source, snapshot)
                for path in sorted(snapshot.rglob('*.jsonl')):
                    content = path.read_bytes()
                    normalized = _normalize_codex_rollout(content)
                    if normalized == content:
                        continue
                    relative = path.relative_to(backup)
                    target = stage / relative
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    target.write_bytes(normalized)
                    target.chmod(0o600)
                    replacements.append(relative)
            else:
                with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as db, closing(sqlite3.connect(snapshot)) as copy:
                    db.backup(copy)
                snapshot.chmod(0o600)
                _merge_codex_history_db([snapshot], stage / name)
                databases.append(name)
        if codex_history_busy(homes) or any(_history_fingerprint(shared / name) != fingerprints[name] for name in names):
            raise ValueError('升级期间 Codex 历史发生变化；原记录未替换，请关闭 Codex 后重试')
        # Complete backup precedes the first replacement. Each file is atomic;
        # an interrupted pass leaves the old marker so a retry repairs the rest.
        for relative in replacements:
            (stage / relative).replace(shared / relative)
        for name in databases:
            # A transaction keeps WAL frames attached to their database even
            # if this process stops; do not swap a live SQLite file/sidecar pair.
            with closing(sqlite3.connect(shared / name)) as db, db:
                _normalize_codex_history_index(db)
        manifest['metadata_version'] = 2
        private_write(shared / 'ready-v1.json', json.dumps(manifest))


def prepare_codex_history(root):
    """Share history, not credentials, inside one managed environment.

    Originals stay in a permanent backup. A staged union is published only
    after validation; reruns can finish linking after an interrupted migration.
    Both configs also set sqlite_home here, so future DB versions share storage.
    """
    import fcntl
    homes = [root / 'codex-home', root / 'codex-chatgpt-home']
    shared = root / 'codex-history'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / 'codex-history.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        marker = shared / 'ready-v1.json'
        if marker.exists():
            manifest = json.loads(marker.read_text())
            names = manifest['entries']
            if all((home / name).is_symlink() and (home / name).resolve() == (shared / name).resolve()
                   for home in homes for name in names):
                _upgrade_codex_history_metadata(root, homes, shared, manifest)
                return
        if codex_history_busy(homes):
            raise ValueError('首次统一 Codex 历史前，请关闭此工作环境的远程 VS Code 窗口及 Codex 终端，再重新同步；原记录未改动')
        backup = root / 'codex-history-backup-v1'
        if not marker.exists():
            # Work only on copies. No auth, config or other environment is read.
            with tempfile.TemporaryDirectory(prefix='history-stage-', dir=str(root)) as directory:
                stage = Path(directory)
                names = {'sessions', 'archived_sessions', 'history.jsonl', 'session_index.jsonl'}
                for home in homes:
                    names.update(path.name for path in home.glob('state_*.sqlite'))
                fingerprints = {home.name: {name: _history_fingerprint(home / name)
                                           for name in names} for home in homes}
                for name in sorted(names):
                    sources = [home / name for home in homes if (home / name).exists()]
                    target = stage / name
                    if name.endswith('.sqlite'):
                        _merge_codex_history_db(sources, target)
                    elif name.endswith('.jsonl'):
                        seen = set()
                        with target.open('wb') as output:
                            for source in sources:
                                for line in source.read_bytes().splitlines():
                                    if line and line not in seen:
                                        output.write(line + b'\n')
                                        seen.add(line)
                    else:
                        target.mkdir(mode=0o700)
                        for source in sources:
                            for path in source.rglob('*'):
                                if not path.is_file():
                                    continue
                                dest = target / path.relative_to(source)
                                content = path.read_bytes()
                                if path.suffix == '.jsonl':
                                    content = _normalize_codex_rollout(content)
                                if dest.exists() and dest.read_bytes() != content:
                                    raise ValueError('两个 Codex 历史目录存在同名不同内容的记录；未覆盖，请先处理冲突')
                                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                                dest.write_bytes(content)
                                dest.chmod(0o600)
                    if target.is_file():
                        target.chmod(0o600)
                # Snapshot even WAL-backed databases using SQLite's backup API.
                for home in homes:
                    for name in names:
                        source = home / name
                        dest = backup / home.name / name
                        if not source.exists() or dest.exists():
                            continue
                        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        if name.endswith('.sqlite'):
                            with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as db, closing(sqlite3.connect(dest)) as copy:
                                db.backup(copy)
                        elif source.is_dir():
                            shutil.copytree(source, dest)
                        else:
                            shutil.copy2(source, dest)
                        if dest.is_file():
                            dest.chmod(0o600)
                # A race or interrupted previous run must never hide new data.
                if codex_history_busy(homes) or any(_history_fingerprint(home / name) != fingerprints[home.name][name]
                                                   for home in homes for name in names):
                    raise ValueError('迁移期间 Codex 历史发生变化；原记录未替换，请关闭 Codex 后重试')
                private_write(stage / 'ready-v1.json', json.dumps(dict(entries=sorted(names), sources=fingerprints, metadata_version=2)))
                stage.rename(shared)
        manifest = json.loads(marker.read_text())
        names = manifest['entries']
        # Validate every unlinked original before moving any of them on retry.
        for home in homes:
            for name in names:
                path = home / name
                if path.is_symlink() and path.resolve() == (shared / name).resolve():
                    continue
                original = backup / 'originals' / home.name / name
                source = path if path.exists() else original
                if _history_fingerprint(source) != manifest['sources'][home.name][name]:
                    raise ValueError('未完成迁移的原历史已变化；未覆盖，请保留 codex-history 与 codex-history-backup-v1 后排查')
        for home in homes:
            home.mkdir(parents=True, exist_ok=True, mode=0o700)
            for name in names:
                path = home / name
                target = shared / name
                if path.is_symlink() and path.resolve() == target.resolve():
                    continue
                if path.exists() or path.is_symlink():
                    # Keep the actual originals as well as the preflight snapshot.
                    original = backup / 'originals' / home.name / name
                    original.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    if original.exists():
                        raise ValueError('历史迁移备份已存在；未覆盖，请检查未完成的迁移')
                    path.rename(original)
                # A stale sidecar must not be attached to the new shared DB.
                if name.endswith('.sqlite'):
                    for suffix in ('-wal', '-shm', '-journal'):
                        sidecar = home / (name + suffix)
                        if sidecar.exists():
                            dest = backup / 'originals' / home.name / sidecar.name
                            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                            sidecar.rename(dest)
                path.symlink_to(target, target_is_directory=target.is_dir())
        _upgrade_codex_history_metadata(root, homes, shared, manifest)


def _merge_codex_history_db(sources, target):
    """Import older compatible indexes into the newest schema without downgrading."""
    def schema(db):
        return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))

    def migrations(db, tables):
        if '_sqlx_migrations' not in tables:
            return []
        return list(db.execute('SELECT version,checksum,success FROM _sqlx_migrations ORDER BY version'))

    def quote(name):
        return '"' + name.replace('"', '""') + '"'

    # The API CLI and the VS Code bundled CLI can legitimately be different
    # releases. Pick the most advanced migration lineage before importing rows.
    inventory = []
    for source in sources:
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as db:
            tables = schema(db)
            versions = migrations(db, tables)
            if any(not row[2] for row in versions):
                raise ValueError('Codex 历史库有未成功完成的数据库升级；原记录未替换')
            inventory.append((source, tables, versions))
    inventory.sort(key=lambda item: (len(item[2]), len(item[1])), reverse=True)
    with closing(sqlite3.connect(target)) as dest:
        baseline = None
        baseline_versions = []
        for source, tables, versions in inventory:
            with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src:
                if src.execute('PRAGMA quick_check').fetchone() != ('ok',):
                    raise ValueError('Codex 历史数据库损坏；未迁移，请先保留原文件后排查')
                if not tables:
                    continue
                if baseline is None:
                    src.backup(dest)
                    baseline = tables
                    baseline_versions = versions
                    continue
                if versions or baseline_versions:
                    # Prefix versions, checksums and success flags must match.
                    # A newer schema may add nullable/default columns and tables.
                    if not versions or versions != baseline_versions[:len(versions)]:
                        raise ValueError('两个 Codex 历史库不属于兼容的数据库升级链；原记录未替换')
                elif tables != baseline:
                    raise ValueError('Codex 历史库结构不同且缺少升级记录，无法确认兼容；原记录未替换')
                # Imports happen in a private stage with foreign_keys off (SQLite
                # default); validate all relationships once every table is merged.
                for table in tables:
                    if table in ('_sqlx_migrations', 'backfill_state', 'rollout_migration_state',
                                 'rollout_migration_skipped_rollouts', 'remote_control_enrollments',
                                 'external_agent_config_imports', 'logs'):
                        # These describe this DB instance's background work or
                        # account enrollment, not conversations. Keep primary
                        # state; each complete source DB remains backed up.
                        continue
                    quoted = quote(table)
                    if table not in ('threads', 'thread_dynamic_tools', 'thread_spawn_edges', 'thread_sections',
                                     'thread_section_appearance', 'projects', 'project_roots', 'project_idempotency_keys',
                                     'thread_attachments', 'thread_artifacts', 'guardian_review_feedback',
                                     'thread_read_receipts', 'stage1_outputs', 'agent_jobs', 'agent_job_items'):
                        if src.execute('SELECT 1 FROM ' + quoted + ' LIMIT 1').fetchone():
                            raise ValueError('Codex 历史数据库包含尚未支持的数据表；未迁移，请保留原记录后更新 Edge Switch')
                        continue
                    info = list(src.execute('PRAGMA table_info(' + quoted + ')'))
                    columns = [row[1] for row in info]
                    primary = [i for i, row in enumerate(info) if row[5]]
                    target_info = list(dest.execute('PRAGMA table_info(' + quoted + ')'))
                    target_columns = {row[1]: row for row in target_info}
                    if any(name not in target_columns for name in columns):
                        raise ValueError('新版 Codex 历史库缺少旧数据字段，无法无损导入；原记录未替换')
                    if any(row[1] not in columns and row[3] and row[4] is None for row in target_info):
                        raise ValueError('新版 Codex 历史库新增必填字段且无默认值；原记录未替换')
                    if any(row[2].upper() != target_columns[row[1]][2].upper() or row[5] != target_columns[row[1]][5]
                           for row in info):
                        raise ValueError('Codex 历史字段类型或主键不兼容；原记录未替换')
                    fields = ','.join(quote(name) for name in columns)
                    for row in src.execute('SELECT ' + fields + ' FROM ' + quoted):
                        predicates = primary or list(range(len(columns)))
                        where = ' AND '.join('"' + columns[i].replace('"', '""') + '" IS ?' for i in predicates)
                        previous = dest.execute('SELECT ' + fields + ' FROM ' + quoted + ' WHERE ' + where,
                                                tuple(row[i] for i in predicates)).fetchone()
                        if previous is not None:
                            if previous != row:
                                raise ValueError('两个 Codex 历史数据库存在同编号不同内容的数据；未覆盖，请先处理冲突')
                        else:
                            try:
                                dest.execute('INSERT INTO ' + quoted + ' (' + fields + ') VALUES (' + ','.join('?' for _ in row) + ')', row)
                            except sqlite3.IntegrityError:
                                raise ValueError('Codex 历史索引存在冲突；未迁移，请保留原数据后排查') from None
        _normalize_codex_history_index(dest)
        if dest.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise ValueError('Codex 历史关联索引不完整；未迁移，请保留原数据后排查')
        dest.commit()
        if dest.execute('PRAGMA quick_check').fetchone() != ('ok',):
            raise ValueError('合并后的 Codex 历史索引检查失败；未替换原记录')


def _normalize_codex_history_index(db):
    columns = {row[1] for row in db.execute('PRAGMA table_info(threads)')}
    if 'model_provider' in columns:
        db.execute("UPDATE threads SET model_provider='edge' WHERE model_provider='openai'")
    # Reindex the united tree, including rollouts missed by the previous home.
    backfill = {row[1] for row in db.execute('PRAGMA table_info(backfill_state)')}
    if {'status', 'last_watermark', 'last_success_at', 'updated_at'} <= backfill:
        db.execute("UPDATE backfill_state SET status='pending',last_watermark=NULL,last_success_at=NULL,updated_at=?", (int(time.time()),))


def codex_model_catalog(codex_home, p):
    # Keep the catalog separate from the generated configuration and bind it to
    # the provider card and endpoint. The official account discovers its own models.
    service_id = p.get('service_id')
    base_url = p.get('base_url')
    if p.get('auth_mode') == 'chatgpt' or not service_id or not base_url:
        return None
    provider = json.dumps([service_id, base_url.rstrip('/')], separators=(',', ':'))
    identity = hashlib.sha256(provider.encode('utf-8')).hexdigest()
    catalog = codex_home / 'model-catalogs' / (identity + '.json')
    return catalog if catalog.is_file() else None


def configure(p):
    if p.get('reuse') and p.get('auth_mode') != 'chatgpt':
        p = reuse_credentials(p)
    root = scope(p)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not Path(p['project']).is_dir():
        raise ValueError('工程目录不存在')
    if not (root / 'tools/codex/current.json').exists() and not public_codex_program(PUBLIC_PROGRAMS):
        reuse_tools(dict(p, tools=['codex']))
    official = p.get('auth_mode') == 'chatgpt'
    if official and (root / 'launch.json').exists() and not (root / 'api-launch.json').exists():
        previous = json.loads((root / 'launch.json').read_text())
        if previous.get('key'):
            private_write(root / 'api-launch.json', json.dumps(previous))
    codex_home = root / ('codex-chatgpt-home' if official else 'codex-home')
    config = ('forced_login_method = "api"\ncli_auth_credentials_store = "file"\nmodel_provider = "edge"\nmodel = ' + json.dumps(p.get('model', '')) +
              '\n[model_providers.edge]\nname = "Edge Workbench"\nbase_url = ' +
              json.dumps(p.get('base_url', '')) + '\nwire_api = "responses"\nenv_key = "OPENAI_API_KEY"\n')
    if official:
        config = ('forced_login_method = "chatgpt"\ncli_auth_credentials_store = "file"\nmodel_provider = "edge"\n'
                  '[model_providers.edge]\nname = "OpenAI"\nrequires_openai_auth = true\nsupports_websockets = true\nwire_api = "responses"\n')
    config = 'sqlite_home = ' + json.dumps(str(root / 'codex-history')) + '\n' + config
    catalog = codex_model_catalog(codex_home, p)
    if catalog is not None:
        config = 'model_catalog_json = ' + json.dumps(str(catalog)) + '\n' + config
    current = codex_program(root, PUBLIC_PROGRAMS)
    # Parse with the installed CLI before committing a profile, without making a model request.
    with tempfile.TemporaryDirectory(prefix='config-check-', dir=str(root)) as directory:
        private_write(Path(directory) / 'config.toml', config)
        env = prepend_codex_runtime(tool_env(p, root), current)
        env.update(CODEX_HOME=directory, OPENAI_API_KEY='configuration-check-only')
        command([current['binary'], 'features', 'list'], env=env, timeout=25)
    prepare_codex_history(root)
    private_write(codex_home / 'config.toml', config)
    if not official:
        private_write(codex_home / 'auth.json', json.dumps({'OPENAI_API_KEY': p['key']}))
    private_write(root / 'launch.json', json.dumps(dict(project=p['project'], key=p.get('key', '') if not official else '', auth_mode='chatgpt' if official else 'api', proxy=p.get('proxy', ''), service_id=p.get('service_id', ''))))
    if not official:
        private_write(root / 'api-launch.json', (root / 'launch.json').read_text())
    private_write(root / 'run-codex.py', with_codex_resolver(CODEX_LAUNCHER))
    return dict(path=str(codex_home), message='仅配置独立 Codex 终端；未更改共享 VS Code 插件配置')


def reuse_credentials(p):
    root = scope(p)
    if p.get('reuse'):
        saved_path = root / 'api-launch.json'
        if not saved_path.exists():
            saved_path = root / 'launch.json'
        if not saved_path.exists():
            raise ValueError('此 API 尚未保存到板卡，请编辑填写 API Key 并勾选加密保存')
        saved = json.loads(saved_path.read_text())
        if p.get('service_id') and saved.get('service_id') != p['service_id']:
            if saved.get('service_id') or not p.get('legacy_service'):
                raise ValueError('此 API 尚未同步密钥；请填写该服务的 API Key，避免复用另一服务的凭据')
        config = (root / 'codex-home/config.toml').read_text()
        def setting(name):
            match = re.search(r'^' + name + r'\s*=\s*("(?:[^"\\]|\\.)*")\s*$', config, re.M)
            if not match:
                raise ValueError('已保存的 Codex 配置不完整，请在模型服务重新填写')
            return json.loads(match.group(1))
        base_url = setting('base_url')
        if p.get('base_url', '').rstrip('/') != base_url.rstrip('/'):
            raise ValueError('API 地址已改变；为避免把旧密钥发给新服务，请重新填写 API Key')
        p = dict(p, key=saved['key'], model=p.get('model') or setting('model'), base_url=base_url)
    return p


def parse_official_auth(raw):
    if not isinstance(raw, str) or len(raw.encode('utf-8')) > 256 * 1024:
        raise ValueError('auth.json 必须为不超过 256 KB 的 JSON 文本')
    try:
        auth = json.loads(raw)
    except (ValueError, TypeError):
        raise ValueError('auth.json JSON 格式错误；未保存凭据') from None
    if not isinstance(auth, dict):
        raise ValueError('auth.json 必须为 JSON 对象')
    if not auth:
        return None
    tokens = auth.get('tokens')
    if not isinstance(tokens, dict) or not isinstance(tokens.get('access_token'), str) or not tokens['access_token'].strip():
        raise ValueError('请导入 ChatGPT OAuth 登录的 auth.json（需含 tokens.access_token），不能使用 API Key 配置')
    if auth.get('auth_mode') not in (None, 'chatgpt') or auth.get('OPENAI_API_KEY'):
        raise ValueError('官方账号卡片只接受 ChatGPT OAuth 凭据，请使用 API 卡片保存 API Key')
    for name in ('access_token', 'refresh_token', 'id_token', 'account_id'):
        value = tokens.get(name)
        if value is not None and (not isinstance(value, str) or any(ord(c) < 32 for c in value)):
            raise ValueError('auth.json 登录字段格式无效')
    return auth


def import_official_auth(p):
    auth = parse_official_auth(p.get('auth_json', ''))
    if auth is None:
        return dict(message='沿用板卡已有登录')
    root = scope(p)
    serialized = json.dumps(auth, sort_keys=True, separators=(',', ':'))
    fingerprint = hashlib.sha256(serialized.encode()).hexdigest()
    marker = root / 'official-import.json'
    # Codex rotates tokens. Never overwrite refreshed remote tokens with the same old import.
    if marker.exists():
        try:
            previous = json.loads(marker.read_text())
        except ValueError:
            previous = {}
        if previous.get('fingerprint') == fingerprint and (root / 'codex-chatgpt-home/auth.json').exists():
            return dict(message='保留板卡当前登录（包括 Codex 已刷新的凭据）')
    private_write(root / 'codex-chatgpt-home/auth.json', serialized)
    private_write(marker, json.dumps(dict(fingerprint=fingerprint)))
    return dict(message='官方账号凭据已同步到此工作环境')


def official_test(p):
    root = scope(p)
    status = codex_auth_status(p)
    if not p.get('infer') or not status['authenticated']:
        return status
    env = tool_env(p, root)
    env['CODEX_HOME'] = str(root / 'codex-chatgpt-home')
    for name in ('OPENAI_API_KEY', 'OPENAI_BASE_URL', 'CODEX_ACCESS_TOKEN'):
        env.pop(name, None)
    program = codex_program(root, PUBLIC_PROGRAMS)
    prepend_codex_runtime(env, program)
    binary = program['binary']
    # An empty temporary project prevents reading the user's source or running project instructions.
    with tempfile.TemporaryDirectory(prefix='official-check-', dir=str(root)) as directory:
        try:
            output = command([binary, 'exec', '--ignore-user-config', '--ignore-rules', '--ephemeral',
                              '--skip-git-repo-check', '--sandbox', 'read-only', '--json', '-C', directory,
                              'Reply only OK. Do not use tools or read any files.'], env=env, timeout=75)
        except RuntimeError as exc:
            error = str(exc).lower()
            if 'unsupported_country_region_territory' in error:
                message = '官方返回地区限制，请检查所选网络线路'
            elif any(word in error for word in ('401', 'unauthorized', 'refresh_token', 'login')):
                message = '官方凭据失效或刷新失败，请重新登录或导入最新 auth.json'
            elif any(word in error for word in ('429', 'quota', 'usage limit', 'rate limit')):
                message = '官方账号额度不足或请求限流，请在 Codex 中查看账号额度'
            elif 'unexpected argument' in error:
                message = '当前 Codex 不支持验证参数，请在 AI 工具升级 Codex'
            else:
                message = '官方推理未完成，请检查网络、账号权限或服务状态；未将凭据及原始 CLI 输出写入日志'
            return dict(status, ok=False, message=message)
    reply = False
    complete = False
    failed = False
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        item = event.get('item', {})
        if event.get('type') == 'item.completed' and isinstance(item, dict) and item.get('type') == 'agent_message':
            reply = reply or bool(item.get('text', '').strip())
        complete = complete or event.get('type') == 'turn.completed'
        failed = failed or event.get('type') in ('turn.failed', 'error')
    ok = reply and complete and not failed
    return dict(status, ok=ok, message='官方账号最小推理成功；尚未验证工具调用' if ok else 'CLI 未返回完整的模型回答，推理尚未通过')


def codex_auth_status(p, binary=None):
    root = scope(p)
    home = root / 'codex-chatgpt-home'
    messages = {
        'verified': '官方账号已通过在线认证检查',
        'missing': '此工作环境尚未登录，请在设置 → 认证中登录 ChatGPT',
        'expired': '官方登录已失效，请在设置 → 认证中重新登录 ChatGPT',
        'unverified': '暂时无法验证官方登录，请检查 Codex 网络线路或 CLI 后重试',
        'region': '官方返回地区限制，请检查 Codex 所用的网络线路',
    }

    def result(state):
        verified = state == 'verified'
        return dict(ok=verified, authenticated=verified, auth_state=state, message=messages[state])

    credential = home / 'auth.json'
    try:
        with credential.open() as stream:
            saved = os.fstat(stream.fileno())
            auth = parse_official_auth(stream.read(256 * 1024 + 1))
    except FileNotFoundError:
        return result('missing')
    except ValueError:
        return result('expired')
    except OSError:
        return result('unverified')
    if auth is None:
        return result('missing')

    env = tool_env(p, root)
    env.update(CODEX_HOME=str(home), RUST_LOG='warn')
    env.pop('OPENAI_BASE_URL', None)
    try:
        try:
            program = codex_program(root, PUBLIC_PROGRAMS)
        except FileNotFoundError:
            if binary is None:
                raise
            program = {}
        prepend_codex_runtime(env, program)
        binary = binary or program['binary']
        state = probe_codex_account(binary, env)
        if state == 'expired':
            current = credential.stat()
            if (current.st_ino, current.st_mtime_ns) != (saved.st_ino, saved.st_mtime_ns):
                # Another Codex process can refresh or replace credentials during the check.
                return result('unverified')
        return result(state)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return result('unverified')


def probe_codex_account(binary, env):
    # Let Codex manage OAuth token rotation. The rate-limit read verifies the
    # account without sending a prompt. Keep diagnostic storage out of history.
    with tempfile.TemporaryDirectory(prefix='edge-codex-auth-') as directory, tempfile.TemporaryFile() as stderr:
        args = [str(binary), '-c', 'cli_auth_credentials_store="file"', '-c', 'model_provider="openai"',
                '-c', 'sqlite_home=' + json.dumps(directory), 'app-server']
        with subprocess.Popen(args, cwd=directory, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=stderr, start_new_session=True) as process, selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + 30
            pending = b''
            request_id = 0

            def send(message):
                process.stdin.write((json.dumps(message) + '\n').encode())
                process.stdin.flush()

            def request(method, **params):
                nonlocal pending, request_id
                request_id += 1
                send(dict(id=request_id, method=method, params=params))
                while time.monotonic() < deadline:
                    line, newline, remainder = pending.partition(b'\n')
                    if newline:
                        pending = remainder
                        reply = json.loads(line)
                        if reply.get('id') == request_id:
                            return reply
                    elif selector.select(max(0, deadline - time.monotonic())):
                        chunk = os.read(process.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        pending += chunk
                    else:
                        break
                raise RuntimeError('Codex account check did not complete')

            def diagnostic(reply):
                end = os.fstat(stderr.fileno()).st_size
                start = max(0, end - 65536)
                log = os.pread(stderr.fileno(), end - start, start).decode(errors='replace')
                return (json.dumps(reply.get('error', {})) + log).lower()

            try:
                if 'result' not in request('initialize', clientInfo=dict(name='edge_switch', version='2.0')):
                    return 'unverified'
                send(dict(method='initialized'))
                return verify_codex_account(request, diagnostic)
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def verify_codex_account(request, diagnostic):
    def failed_state(reply):
        detail = diagnostic(reply)
        if 'unsupported_country_region_territory' in detail:
            return 'region'
        if re.search(r'refresh_token_(?:revoked|reused|expired|invalidated)|invalid_grant|'
                     r'refresh token (?:was revoked|has been revoked|was already used|has expired)', detail):
            return 'expired'
        return 'unverified'

    def unauthorized(reply):
        return '401 unauthorized' in json.dumps(reply.get('error', {})).lower()

    limits = request('account/rateLimits/read')
    if isinstance(limits.get('result', {}).get('rateLimits'), dict):
        return 'verified'
    state = failed_state(limits)
    if state != 'unverified' or not unauthorized(limits):
        return state
    # Some Codex versions only refresh on demand after an HTTP 401.
    refreshed = request('account/read', refreshToken=True)
    account = refreshed.get('result', {}).get('account') or {}
    if account.get('type') != 'chatgpt':
        return failed_state(refreshed)
    limits = request('account/rateLimits/read')
    if isinstance(limits.get('result', {}).get('rateLimits'), dict):
        return 'verified'
    state = failed_state(limits)
    return 'expired' if state == 'unverified' and unauthorized(limits) else state


def vscode_server(p):
    """Prepare a private VS Code agent folder without touching shared running servers."""
    commit = p.get('commit', '')
    if not re.fullmatch('[0-9a-f]{40}', commit):
        raise ValueError('Invalid VS Code commit')
    root = scope(p) / '.vscode-server'
    dest = root / 'bin' / commit
    required = ('node', 'bin/code-server', 'out/server-main.js', 'product.json')
    def complete(path):
        try:
            if not all((path / name).is_file() for name in required):
                return False
            if json.loads((path / 'product.json').read_text()).get('commit') != commit:
                return False
            command([str(path / 'node'), '--version'], env=clean_env(), timeout=10)
            return True
        except (OSError, ValueError, RuntimeError):
            return False
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Serialize this environment only. Never remove VS Code's own installation locks.
    import fcntl
    with (root / 'edge-install.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('此环境正在准备 VS Code Server，请等待本次任务完成')
        proxy = p.get('proxy', '')
        if proxy and not re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}', proxy):
            raise ValueError('Invalid VS Code proxy tunnel')
        setup = '#!/bin/sh\n' + '\n'.join('unset ' + name for name in PROXIES) + '\n'
        if proxy:
            setup += '\n'.join('export %s="%s"' % (name, proxy) for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy')) + '\n'
        private_write(root / 'server-env-setup', setup)
        ready = complete(dest)
        reused = False
        if not ready and not dest.exists() and not dest.is_symlink():
            sources = [Path.home() / '.vscode-server/bin' / commit]
            sources += sorted(root.parent.parent.glob('*/vscode-server/bin/' + commit))
            sources += sorted(root.parent.parent.glob('*/.vscode-server/bin/' + commit))
            for source in sources:
                if source == dest or not complete(source):
                    continue
                stage = Path(tempfile.mkdtemp(prefix='reuse-', dir=str(root)))
                try:
                    # Copy immutable executable files into a private directory.
                    # Do not adopt the source's data, extensions, credentials or locks.
                    shutil.copytree(str(source), str(stage / 'server'),
                                    ignore=shutil.ignore_patterns('vscode-remote-lock.*', '*.tar.gz', '*.done'))
                    if not complete(stage / 'server'):
                        raise RuntimeError('板卡已有服务端复制后校验失败，源目录未修改')
                    (stage / 'server').rename(dest)
                    ready = reused = True
                finally:
                    shutil.rmtree(str(stage))
                break
        if p.get('install') and not ready:
            if not re.fullmatch('[a-f0-9]{32}', p['upload_id']):
                raise ValueError('Invalid upload ID')
            archive = root / (commit + '-' + p['upload_id'] + '.tar.gz')
            digest = hashlib.sha256()
            with archive.open('rb') as source:
                for block in iter(lambda: source.read(1024 * 1024), b''):
                    digest.update(block)
            if digest.hexdigest() != p['sha256']:
                raise RuntimeError('VS Code Server 远程 SHA-256 校验失败')
            if dest.exists() or dest.is_symlink():
                raise RuntimeError('此环境服务端目录不完整；已保留目录，请关闭该环境远程窗口后检查，未覆盖或终止进程')
            stage = Path(tempfile.mkdtemp(prefix='install-', dir=str(root)))
            try:
                with tarfile.open(str(archive)) as tar:
                    members = tar.getmembers()
                    base = stage.resolve()
                    for member in members:
                        target = (stage / member.name).resolve()
                        if (target != base and base not in target.parents) or member.isdev() or member.isfifo():
                            raise ValueError('Unsafe VS Code archive member')
                        if member.issym() or member.islnk():
                            link = (target.parent / member.linkname if member.issym() else stage / member.linkname).resolve()
                            if base not in link.parents:
                                raise ValueError('Unsafe VS Code archive link')
                    tar.extractall(str(stage))
                children = list(stage.iterdir())
                package = stage if (stage / 'node').is_file() else children[0] if len(children) == 1 else stage
                if not complete(package):
                    raise RuntimeError('VS Code Server 内容、版本或 Node 运行检查失败')
                package.rename(dest)
                ready = True
                archive.unlink()
            finally:
                if stage.exists():
                    shutil.rmtree(str(stage))
        return dict(ready=ready, reused=reused, path=str(root), arch=platform.machine(),
                    free_bytes=shutil.disk_usage(str(root)).free,
                    codex_extension=any((root / 'extensions').glob('openai.chatgpt-*/package.json')))


def codex_extension_arch():
    return {'aarch64': 'linux-aarch64', 'x86_64': 'linux-x86_64'}.get(platform.machine())


def codex_extension_version(value):
    return tuple(map(int, value.split('.'))) if isinstance(value, str) and re.fullmatch(r'\d{1,6}\.\d{1,6}\.\d{1,6}', value) else ()


def registered_codex_version(extension_root):
    try:
        entries = json.loads((extension_root / 'extensions.json').read_text(encoding='utf-8'))
        return next(e['version'] for e in entries if e.get('identifier', {}).get('id', '').lower() == 'openai.chatgpt')
    except (OSError, ValueError, TypeError, AttributeError, KeyError, StopIteration):
        return None


def ide_candidates(extension_root):
    """Only accept the actual Codex extension with a matching runnable binary."""
    extension_root = Path(extension_root)
    arch = codex_extension_arch()
    registered = registered_codex_version(extension_root)
    found = []
    for package in extension_root.glob('openai.chatgpt-*'):
        try:
            manifest = json.loads((package / 'package.json').read_text())
            binary = package / 'bin' / arch / 'codex' if arch else None
            if (manifest.get('publisher', '').lower() != 'openai' or
                    manifest.get('name', '').lower() != 'chatgpt' or not binary or
                    not binary.is_file() or not os.access(str(binary), os.X_OK)):
                continue
            version = manifest.get('version', '')
            if codex_extension_version(version):
                found.append((package, binary, version))
        except (OSError, ValueError, TypeError):
            continue
    return sorted(found, key=lambda item: (item[2] == registered, codex_extension_version(item[2])), reverse=True)


def ide_server(root, commit):
    if not re.fullmatch('[a-f0-9]{40}', commit):
        raise ValueError('Invalid VS Code commit')
    server = root / 'bin' / commit / 'bin/code-server'
    if not server.is_file():
        raise RuntimeError('此环境的 VS Code Server 尚未准备好，请先从 Edge Switch 打开 VS Code')
    return server


@contextmanager
def ide_extension_lock(root):
    import fcntl
    with (root / 'edge-extension.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('此环境正在准备 Codex 扩展，请等待本次任务完成') from None
        yield


def ide_extension_status(p):
    workspace = scope(p)
    root = workspace / '.vscode-server'
    server = ide_server(root, p.get('commit', ''))
    product = json.loads((server.parent.parent / 'product.json').read_text(encoding='utf-8'))
    candidates = ide_candidates(root / 'extensions')
    selected = None
    marker = workspace / 'ide-runtime.json'
    if marker.is_file():
        current = json.loads(marker.read_text(encoding='utf-8')).get('binary')
        selected = next((version for _, binary, version in candidates if str(binary) == current), None)
    arch = codex_extension_arch()
    if not arch:
        raise ValueError('远程 Codex 扩展仅支持 ARM64 / x86_64 Linux')
    return dict(installed_version=candidates[0][2] if candidates else None, configured_version=selected,
                server_version=product.get('version'), target_platform='linux-arm64' if arch == 'linux-aarch64' else 'linux-x64')


def update_ide_extension(p):
    workspace = scope(p)
    root = workspace / '.vscode-server'
    server = ide_server(root, p.get('commit', ''))
    previous = p.get('installed_version')
    version = p.get('version')
    upload_id = p.get('upload_id', '')
    if not codex_extension_version(version) or not re.fullmatch(r'[a-f0-9]{32}', upload_id):
        raise ValueError('远程扩展更新参数无效')
    archive = workspace / ('codex-update-' + upload_id + '.vsix')
    if archive.is_symlink() or not archive.is_file():
        raise ValueError('未找到已上传的 Codex 扩展包')
    arch = codex_extension_arch()
    if not arch:
        raise ValueError('远程 Codex 扩展仅支持 ARM64 / x86_64 Linux')
    extensions = root / 'extensions'
    env = clean_env(p.get('proxy', ''))
    env.update(VSCODE_AGENT_FOLDER=str(root))
    args = [str(server), '--extensions-dir', str(extensions), '--user-data-dir', str(root / 'data')]
    try:
        with ide_extension_lock(root):
            current = ide_extension_status(p)['installed_version']
            if current != previous:
                raise RuntimeError('远程扩展版本在更新期间发生变化，请重新检查')
            digest = hashlib.sha256()
            with archive.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
            if digest.hexdigest() != p.get('sha256'):
                raise ValueError('板卡收到的扩展包校验失败')
            with zipfile.ZipFile(archive) as bundle:
                manifest_info = bundle.getinfo('extension/package.json')
                if manifest_info.file_size > 1024 * 1024:
                    raise ValueError('Codex 扩展清单大小异常')
                manifest = json.loads(bundle.read(manifest_info))
                if (manifest.get('publisher', '').lower() != 'openai' or
                        manifest.get('name', '').lower() != 'chatgpt' or manifest.get('version') != version):
                    raise ValueError('扩展包与所选 OpenAI Codex 版本不一致')
                with tempfile.TemporaryDirectory(prefix='codex-extension-check-', dir=workspace) as stage:
                    binary = Path(stage) / 'codex'
                    member = bundle.getinfo('extension/bin/' + arch + '/codex')
                    if not 0 < member.file_size <= 512 * 1024 * 1024:
                        raise ValueError('扩展内的 Codex CLI 大小异常')
                    with bundle.open(member) as source, binary.open('wb') as destination:
                        shutil.copyfileobj(source, destination, 1024 * 1024)
                    binary.chmod(0o700)
                    command([str(binary), '--version'], env=tool_env(p, workspace), timeout=20)
            command(args + ['--install-extension', str(archive), '--force'], env=env, timeout=600)
            listed = command(args + ['--list-extensions', '--show-versions'], env=env, timeout=30)
            installed = next((item for item in ide_candidates(extensions) if item[2] == version), None)
            if not installed or 'openai.chatgpt@' + version not in listed.lower().splitlines():
                raise RuntimeError('新版 Codex 扩展尚未注册并通过架构检查')
            binary = installed[1]
            cli = command([str(binary), '--version'], env=tool_env(p, workspace), timeout=20)
            if (workspace / 'run-ide-codex').is_file():
                private_write(workspace / 'ide-runtime.json', json.dumps({'binary': str(binary)}))
            status = ide_extension_status(p)
            return dict(status, cli_version=cli, restart_required=True,
                        message='板卡 Codex 扩展已更新到 %s。请重载远程 VS Code 窗口以加载新版。' % version)
    finally:
        archive.unlink(missing_ok=True)


def prepare_ide(p):
    """Install/reuse and verify on the board, never via the Windows CLI."""
    commit = p.get('commit', '')
    root = scope(p) / '.vscode-server'
    server = ide_server(root, commit)
    extensions = root / 'extensions'
    extensions.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = clean_env(p.get('proxy', ''))
    env.update(VSCODE_AGENT_FOLDER=str(root))
    args = [str(server), '--extensions-dir', str(extensions), '--user-data-dir', str(root / 'data')]
    with ide_extension_lock(root):
        reused = False
        candidates = ide_candidates(extensions)
        if not candidates:
            sources = [Path.home() / '.vscode-server/extensions']
            sources += sorted(root.parent.parent.glob('*/vscode-server/extensions'))
            sources += sorted(root.parent.parent.glob('*/.vscode-server/extensions'))
            for source in sources:
                if source == extensions:
                    continue
                for package, binary, version in ide_candidates(source):
                    try:
                        command([str(binary), '--version'], env=env, timeout=20)
                    except RuntimeError:
                        continue
                    target = extensions / package.name
                    if target.exists():
                        continue
                    stage = Path(tempfile.mkdtemp(prefix='extension-copy-', dir=str(root)))
                    try:
                        shutil.copytree(str(package), str(stage / package.name))
                        (stage / package.name).rename(target)
                    finally:
                        shutil.rmtree(str(stage))
                    reused = True
                    break
                if reused:
                    break
        # The server CLI performs extension management without starting another
        # server or connecting to a running Windows window.
        try:
            listed = command(args + ['--list-extensions'], env=env, timeout=30)
            registered = 'openai.chatgpt' in [line.strip().lower() for line in listed.splitlines()]
            if not registered or not ide_candidates(extensions):
                command(args + ['--install-extension', 'openai.chatgpt'], env=env, timeout=600)
            listed = command(args + ['--list-extensions'], env=env, timeout=30)
        except RuntimeError as exc:
            detail = str(exc).strip()
            if '操作超时' in detail:
                raise RuntimeError(
                    '板卡 Codex 扩展安装或解压超时（超过 600 秒）；请检查板卡磁盘性能或网络速度后重试。远程窗口尚未作为同步成功处理。'
                ) from None
            summary = next((line.strip() for line in reversed(detail.splitlines()) if line.strip()), '')
            if summary:
                raise RuntimeError(
                    '板卡 Codex 扩展安装或注册验证失败（%s）；请检查该环境代理和扩展市场线路。远程窗口尚未作为同步成功处理。'
                    % summary[:240]
                ) from None
            raise RuntimeError('板卡 Codex 扩展安装或注册验证失败；请检查该环境代理和扩展市场线路。远程窗口尚未作为同步成功处理。') from None
        candidates = ide_candidates(extensions)
        if not candidates or 'openai.chatgpt' not in [line.strip().lower() for line in listed.splitlines()]:
            raise RuntimeError('板卡安装步骤已结束，但未检测到已注册且包含本机架构 CLI 的 Codex 扩展；未声明安装成功')
        package, binary, version = candidates[0]
        try:
            command([str(binary), '--version'], env=env, timeout=20)
        except RuntimeError:
            raise RuntimeError('Codex 扩展已注册，但附带 CLI 无法在此板卡运行，请检查架构和系统依赖') from None
        return dict(ready=True, reused=reused, version=version, binary=str(binary),
                    message=('已复用板卡已有 Codex 扩展' if reused else 'Codex 远程扩展已就绪') +
                            '；VS Code Server 注册与 CLI 运行检查通过')


def configure_ide(p):
    """Use the extension's own app-server binary through a scoped launcher."""
    root = scope(p)
    if p.get('auth_mode') != 'chatgpt':
        p = reuse_credentials(p)
    extension_root = root / '.vscode-server/extensions' if p.get('private_server') else Path.home() / '.vscode-server/extensions'
    candidates = [item[1] for item in ide_candidates(extension_root)]
    if not candidates:
        raise RuntimeError('请先在远程 VS Code 安装 Codex（openai.chatgpt）扩展，再同步配置')
    binary = candidates[0]
    configure(p)
    private_write(root / 'ide-runtime.json', json.dumps({'binary': str(binary)}))
    private_write(root / 'run-ide-codex', with_codex_resolver(IDE_LAUNCHER))
    (root / 'run-ide-codex').chmod(0o700)
    env = tool_env(p, root)
    if p.get('auth_mode') == 'chatgpt':
        return dict(codex_auth_status(p, binary), cli=str(root / 'run-ide-codex'), auth='ChatGPT')
    try:
        status = command([str(root / 'run-ide-codex'), 'login', 'status'], env=env, timeout=25)
    except RuntimeError:
        raise RuntimeError('扩展 CLI 未能读取 API 登录；请检查配置后重新同步') from None
    if 'api key' not in status.lower():
        raise RuntimeError('扩展 CLI 尚未确认 API 登录；未声明同步成功')
    return dict(cli=str(root / 'run-ide-codex'), auth='API Key',
                message='扩展 CLI 已确认 API 登录；请在工作台打开的新 VS Code 窗口使用')


def with_codex_resolver(source):
    header = '#!/usr/bin/env python3\nimport json, os, stat\nfrom pathlib import Path\n'
    public_root = 'PUBLIC_PROGRAMS = Path(' + ascii(str(PUBLIC_PROGRAMS)) + ')\n'
    return header + public_root + CODEX_PROGRAM_RESOLVER + '\n' + source


PUBLIC_CODEX_ENTRY = '''
import sys
program = public_codex_program(PUBLIC_PROGRAMS)
if not program:
    raise SystemExit('板卡尚未安装可用的公共 Codex')
env = prepend_codex_runtime(os.environ.copy(), program)
os.execve(program['binary'], [program['binary']] + sys.argv[1:], env)
'''


IDE_LAUNCHER = '''
import json,os,sys
from pathlib import Path
root=Path(__file__).resolve().parent
p=json.loads((root/'launch.json').read_text())
env=os.environ.copy()
for k in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','http_proxy','https_proxy','all_proxy'):
    env.pop(k,None)
if p['proxy']:
    env.update(HTTP_PROXY=p['proxy'],HTTPS_PROXY=p['proxy'],http_proxy=p['proxy'],https_proxy=p['proxy'])
env.pop('OPENAI_API_KEY',None)
env.pop('OPENAI_BASE_URL',None)
env.pop('CODEX_ACCESS_TOKEN',None)
if p.get('auth_mode') != 'chatgpt':
    env['OPENAI_API_KEY']=p['key']
env.update(CODEX_HOME=str(root/('codex-chatgpt-home' if p.get('auth_mode') == 'chatgpt' else 'codex-home')),
           NO_PROXY='localhost,127.0.0.1,::1',no_proxy='localhost,127.0.0.1,::1')
env['PATH']=str(root/'runtime/bin')+os.pathsep+env.get('PATH','')
try:
    prepend_codex_runtime(env, codex_program(root, PUBLIC_PROGRAMS))
except (OSError, ValueError, KeyError):
    pass
binary=json.loads((root/'ide-runtime.json').read_text())['binary']
if not Path(binary).is_file():
    raise SystemExit('Codex extension updated; sync from Edge Switch again.')
os.execve(binary,[binary]+sys.argv[1:],env)
'''


def harness_prepare(p):
    root = scope(p)
    if not (root / 'tools/harness/current.json').is_file():
        reuse_tools(dict(p, tools=['harness']))
    if not Path(p['project']).is_dir():
        raise ValueError('工程目录不存在')
    if not (root / 'tools/harness/current.json').exists():
        raise ValueError('请先安装 DeepSeek Harness')
    private_write(root / 'harness-launch.json', json.dumps(dict(project=p['project'], proxy=p.get('proxy', ''))))
    private_write(root / 'run-harness.py', HARNESS_LAUNCHER)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    return dict(port=port)


HARNESS_LAUNCHER = '''import json, os, signal, subprocess, sys, threading, time
from pathlib import Path
root = Path(__file__).resolve().parent
p = json.loads((root / 'harness-launch.json').read_text())
env = os.environ.copy()
for k in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','http_proxy','https_proxy','all_proxy'):
    env.pop(k, None)
if p['proxy']:
    env.update(HTTP_PROXY=p['proxy'], HTTPS_PROXY=p['proxy'], http_proxy=p['proxy'], https_proxy=p['proxy'])
env.update(DSH_HOME=str(root / 'harness-home'), DSH_TELEMETRY_MODE='DISABLED',
           NO_PROXY='localhost,127.0.0.1,::1', no_proxy='localhost,127.0.0.1,::1')
env['PATH'] = str(root / 'runtime/bin') + os.pathsep + env.get('PATH','')
os.umask(0o077)
tool = json.loads((root / 'tools/harness/current.json').read_text())
child = subprocess.Popen([tool['binary'], 'web', '--host', '127.0.0.1', '--port', sys.argv[1],
                          '--trusted-host', '127.0.0.1:' + sys.argv[2], '--no-open'],
                         cwd=p['project'], env=env, start_new_session=True)
stop = threading.Event()
def disconnected():
    sys.stdin.buffer.read()
    stop.set()
threading.Thread(target=disconnected, daemon=True).start()
for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
    signal.signal(sig, lambda *args: stop.set())
while child.poll() is None and not stop.wait(0.2):
    pass
if child.poll() is None:
    os.killpg(child.pid, signal.SIGTERM)
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()
sys.exit(child.returncode or 0)
'''


CODEX_LAUNCHER = '''import json, os, sys
from pathlib import Path
root = Path(__file__).resolve().parent
p = json.loads((root / 'launch.json').read_text())
env = os.environ.copy()
for k in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','http_proxy','https_proxy','all_proxy'):
    env.pop(k, None)
if p['proxy']:
    env.update(HTTP_PROXY=p['proxy'], HTTPS_PROXY=p['proxy'], http_proxy=p['proxy'], https_proxy=p['proxy'])
env.pop('OPENAI_API_KEY', None)
env.pop('OPENAI_BASE_URL', None)
env.pop('CODEX_ACCESS_TOKEN', None)
if p.get('auth_mode') != 'chatgpt':
    env['OPENAI_API_KEY'] = p['key']
env.update(CODEX_HOME=str(root / ('codex-chatgpt-home' if p.get('auth_mode') == 'chatgpt' else 'codex-home')),
           NO_PROXY='localhost,127.0.0.1,::1', no_proxy='localhost,127.0.0.1,::1')
env['PATH'] = str(root / 'runtime/bin') + os.pathsep + env.get('PATH','')
tool = codex_program(root, PUBLIC_PROGRAMS)
prepend_codex_runtime(env, tool)
os.chdir(p['project'])
os.execvpe(tool['binary'], [tool['binary']] + sys.argv[1:], env)
'''


def tool_credentials(p):
    """Reuse only this tool's previously synchronized service; never another tool's key."""
    tool = p.get('tool')
    if tool not in ('claude', 'gemini', 'opencode', 'harness'):
        raise ValueError('工具无效')
    path = scope(p) / (tool + '-api.json')
    if not path.is_file():
        raise ValueError('请填写此工具服务的 API Key 后再同步')
    saved = json.loads(path.read_text())
    if not p.get('service_id') or saved.get('service_id') != p['service_id']:
        raise ValueError('此服务尚未同步密钥，不能复用其他服务的凭据')
    if not saved.get('key'):
        raise ValueError('此服务尚未保存密钥')
    return dict(p, key=saved['key'], reuse=False)


def configure_tool(p):
    """Write tool-specific private configuration; no model request or shared-home mutation."""
    tool = p.get('tool')
    if p.get('auth_mode') == 'official':
        if tool not in ('claude', 'gemini', 'opencode'):
            raise ValueError('此工具需要配置 API')
        if not Path(p['project']).is_dir():
            raise ValueError('工程目录不存在')
        root = scope(p)
        (root / (tool + '-official-home')).mkdir(mode=0o700, parents=True, exist_ok=True)
        if not (root / 'tools' / tool / 'current.json').is_file():
            reuse_tools(dict(p, tools=[tool]))
        private_write(root / (tool + '-api.json'), json.dumps(dict(auth_mode='official', project=p['project'], proxy=p.get('proxy', ''))))
        private_write(root / ('run-' + tool + '.py'), TOOL_LAUNCHER.replace('__TOOL__', tool))
        return dict(message='已准备官方登录环境，请在终端完成账号授权', tool=tool)
    protocols = {'claude': ('anthropic',), 'gemini': ('gemini',),
                 'opencode': ('chat', 'responses', 'anthropic', 'gemini'),
                 'harness': ('chat', 'responses', 'anthropic')}
    if tool not in protocols or p.get('protocol') not in protocols[tool]:
        raise ValueError('所选工具不支持此 API 协议')
    if not str(p.get('model', '')).strip():
        raise ValueError('请填写模型 ID')
    parsed = urllib.parse.urlparse(p.get('base_url', ''))
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('API 地址需要不含账号或参数的 HTTPS URL')
    if p.get('reuse'):
        p = tool_credentials(p)
    if not p.get('key') or any(c in p['key'] for c in '\r\n'):
        raise ValueError('请填写有效 API Key')
    if not Path(p['project']).is_dir():
        raise ValueError('工程目录不存在')
    root = scope(p)
    if not (root / 'tools' / tool / 'current.json').is_file():
        reuse_tools(dict(p, tools=[tool]))
    value = {k: p[k] for k in ('service_id', 'base_url', 'model', 'protocol', 'key', 'project')}
    value['proxy'] = p.get('proxy', '')
    path = root / (tool + '-api.json')
    if tool == 'harness' and service_module().status(root).get('running'):
        if path.is_file() and json.loads(path.read_text()) == value:
            return dict(message='Harness 配置未变化，保留当前后台服务')
        raise ValueError('Harness 正在运行；请先停止，再同步新的模型服务，避免中断任务')
    if tool == 'harness':
        current = json.loads((root / 'tools/harness/current.json').read_text())
        installed = current.get('version', '')
        match = re.search(r'(\d+)\.(\d+)\.(\d+)', installed)
        if not match or tuple(map(int, match.groups())) < (0, 2, 2):
            raise ValueError('多供应商配置需要 Harness 0.2.2 或更新版本，请先查询并安装新版')
        api = {'chat': 'openai-completions', 'responses': 'openai-responses',
               'anthropic': 'anthropic-messages', 'gemini': 'google-generative-ai'}[p['protocol']]
        # JSON is valid YAML. This dedicated --patch file preserves the user's home patch/settings.
        patch = [dict(id='llm-pi-ai', config=dict(providers={
            'edge-workbench': dict(apiKeyEnv='EDGE_MODEL_API_KEY', api=api, baseURL=p['base_url'],
                                   models=[dict(id=p['model'])])})),
                 dict(id='agent-default-model', config=dict(provider='edge-workbench', model=p['model']))]
        patch_path = root / 'harness-provider.patch.yml'
        # Validate a staged patch using the actual installed CLI before committing it.
        with tempfile.TemporaryDirectory(prefix='provider-check-', dir=str(root)) as directory:
            staged = Path(directory) / 'provider.yml'
            private_write(staged, json.dumps(patch))
            env = tool_env(p, root)
            env.update(DSH_HOME=str(root / 'harness-home'), DSH_TELEMETRY_DISABLED='1')
            output = command([current['binary'], '--profile', 'web', '--patch', str(staged), '--dump-config'], env=env, timeout=60)
            if 'llm-pi-ai' not in output:
                raise ValueError('此 Harness 安装未包含多供应商适配器，请升级后重试')
        private_write(patch_path, json.dumps(patch))
    elif tool == 'opencode':
        npm = {'chat': '@ai-sdk/openai-compatible', 'responses': '@ai-sdk/openai',
               'anthropic': '@ai-sdk/anthropic', 'gemini': '@ai-sdk/google'}[p['protocol']]
        base = p['base_url'].rstrip('/')
        if p['protocol'] == 'anthropic' and not base.endswith('/v1'):
            base += '/v1'
        config = {'$schema': 'https://opencode.ai/config.json', 'model': 'edge-workbench/' + p['model'],
                  'provider': {'edge-workbench': {'npm': npm, 'name': 'Edge Workbench',
                  'options': {'baseURL': base, 'apiKey': '{env:EDGE_MODEL_API_KEY}'},
                  'models': {p['model']: {'name': p['model']}}}}}
        private_write(root / 'opencode-config.json', json.dumps(config))
    elif tool == 'gemini':
        private_write(root / 'gemini-home/.gemini/settings.json', json.dumps({
            'security': {'auth': {'selectedType': 'gemini-api-key'}}, 'model': {'name': p['model']}}))
    private_write(path, json.dumps(value))
    private_write(root / ('run-' + tool + '.py'), TOOL_LAUNCHER.replace('__TOOL__', tool))
    return dict(message=tool + ' 模型服务已同步到板卡专属目录', tool=tool, model=p['model'])


TOOL_LAUNCHER = '''import json, os, sys
from pathlib import Path
root = Path(__file__).resolve().parent
tool = '__TOOL__'
p = json.loads((root / (tool + '-api.json')).read_text())
env = os.environ.copy()
for name in list(env):
    if name.startswith(('ANTHROPIC_', 'OPENAI_', 'GOOGLE_', 'GEMINI_', 'OPENCODE_', 'CLAUDE_CODE_USE')) or any(x in name.upper() for x in ('API_KEY', 'ACCESS_TOKEN', 'AUTH_TOKEN')) or name in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','http_proxy','https_proxy','all_proxy'):
        env.pop(name, None)
if p['proxy']:
    env.update(HTTP_PROXY=p['proxy'], HTTPS_PROXY=p['proxy'], http_proxy=p['proxy'], https_proxy=p['proxy'])
env.update(NO_PROXY='localhost,127.0.0.1,::1', no_proxy='localhost,127.0.0.1,::1')
env['PATH'] = str(root / 'runtime/bin') + os.pathsep + env.get('PATH', '')
args = []
if p.get('auth_mode') == 'official':
    if tool == 'claude':
        env['CLAUDE_CONFIG_DIR'] = str(root / 'claude-official-home')
    elif tool == 'gemini':
        env['GEMINI_CLI_HOME'] = str(root / 'gemini-official-home')
    elif tool == 'opencode':
        env.update(XDG_CONFIG_HOME=str(root / 'opencode-official-home/config'), XDG_DATA_HOME=str(root / 'opencode-official-home/data'), XDG_CACHE_HOME=str(root / 'opencode-official-home/cache'))
elif tool == 'claude':
    env.update(CLAUDE_CONFIG_DIR=str(root / 'claude-home'), ANTHROPIC_API_KEY=p['key'], ANTHROPIC_BASE_URL=p['base_url'], ANTHROPIC_MODEL=p['model'])
    args = ['--model', p['model']]
elif tool == 'gemini':
    base = p['base_url'].rstrip('/')
    for suffix in ('/v1beta', '/v1'):
        if base.endswith(suffix):
            base = base[:-len(suffix)]
    env.update(GEMINI_CLI_HOME=str(root / 'gemini-home'), GEMINI_API_KEY=p['key'], GOOGLE_GEMINI_BASE_URL=base)
    args = ['--model', p['model']]
elif tool == 'opencode':
    env.update(EDGE_MODEL_API_KEY=p['key'], OPENCODE_CONFIG=str(root / 'opencode-config.json'), OPENCODE_CONFIG_CONTENT=(root / 'opencode-config.json').read_text(), XDG_CONFIG_HOME=str(root / 'opencode-home/config'), XDG_DATA_HOME=str(root / 'opencode-home/data'), XDG_CACHE_HOME=str(root / 'opencode-home/cache'))
    args = ['--model', 'edge-workbench/' + p['model']]
else:
    raise SystemExit('Use the managed Harness web entry.')
binary = json.loads((root / 'tools' / tool / 'current.json').read_text())['binary']
os.umask(0o077)
os.chdir(p['project'])
os.execvpe(binary, [binary] + args + sys.argv[1:], env)
'''


def main():
    p = json.load(sys.stdin)
    action = p['action']
    actions = dict(diagnose=diagnose, vscode_server=vscode_server, prepare_ide=prepare_ide, ide_extension_status=ide_extension_status,
                   update_ide_extension=update_ide_extension, reuse_tools=reuse_tools, api_test=api_test, install_runtime=install_runtime,
                   install_tool=install_tool, configure_tool=configure_tool, configure=configure, configure_ide=configure_ide, codex_auth_status=codex_auth_status, import_official_auth=import_official_auth, official_test=official_test,
                   harness_prepare=harness_prepare, harness_start=harness_start,
                   harness_status=harness_status, harness_stop=harness_stop)
    if action == 'prepare':
        root = scope(p)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        result = dict(path=str(root))
    else:
        result = actions[action](p)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # Payload contains credentials: never print payloads/tracebacks.
        print(json.dumps(dict(error=str(exc)), ensure_ascii=False))
        sys.exit(1)
