#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RiskLens local research server. Python stdlib only; binds loopback by default."""
import argparse
import base64
import concurrent.futures
import contextvars
import datetime as dt
import errno
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
import webbrowser
import html
import sys
import tempfile
import struct
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TZ = dt.timezone(dt.timedelta(hours=8))
ROOT = Path(__file__).resolve().parent.parent
ASSETS = [
    ('002281', '光迅科技', None), ('601869', '长飞光纤', None),
    ('688825', '长鑫科技', '2026-07-27'), ('688981', '中芯国际', None),
    ('300033', '同花顺', None), ('300390', '天华新能', None),
    ('515980', '人工智能ETF华富', None), ('588080', '科创50ETF易方达', None),
    ('510300', '沪深300ETF华泰柏瑞', None), ('159338', '中证A500ETF国泰', None),
    ('510500', '中证500ETF南方', None), ('512100', '中证1000ETF南方', None),
    ('159915', '创业板ETF易方达', None),
    ('510050', '上证50ETF华夏', None), ('159919', '沪深300ETF嘉实', None),
    ('588000', '科创50ETF华夏', None), ('159901', '深证100ETF易方达', None),
    ('159922', '中证500ETF嘉实', None),
]
SYMBOLS = {c: ('sh' if c.startswith(('5', '6')) else 'sz') + c for c, _, _ in ASSETS}
SHANGHAI_INDEX_ASSET = ('000001', '上证指数', None)
SHANGHAI_INDEX_SYMBOL = 'sh000001'
SYMBOLS[SHANGHAI_INDEX_ASSET[0]] = SHANGHAI_INDEX_SYMBOL
SECTOR_ASSETS = [('512480', '半导体ETF国联安', None), ('515880', '通信ETF国泰', None)]
SYMBOLS.update({c: 'sh' + c for c, _, _ in SECTOR_ASSETS})
SINA = 'https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData'
TENCENT = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'
QUOTE = 'https://qt.gtimg.cn/q='
SINA_QUOTE = 'https://hq.sinajs.cn/list='
IFIND_ENDPOINT = 'https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-{}-mcp'
MASSIVE_API = 'https://api.massive.com'
FUTU_API = 'https://webapi.futunn.com/api/v1.0/quote'
PINGAN_QUOTE = 'https://ai.stock.pingan.com/restapi/hangqing/adapter/hangQing/stockDynamic'
PINGAN_KLINE = 'https://ai.stock.pingan.com/restapi/hangqing/adapter/hangQing/klineData'
TENCENT_US_KLINE = 'https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get'
EASTMONEY_QUOTE = 'https://push2.eastmoney.com/api/qt/stock/get'
EASTMONEY_KLINE = 'https://push2his.eastmoney.com/api/qt/stock/kline/get'
EASTMONEY_SEARCH = 'https://searchapi.eastmoney.com/api/suggest/get'
QUOTE_PRIORITIES = {
    'CN': ('腾讯', '东方财富', '平安证券', '同花顺 iFinD', '富途', '新浪'),
    'FOREIGN': ('富途', 'Yahoo Finance', '腾讯', '东方财富', '同花顺 iFinD', '新浪'),
}
MARKET_KEY_SETTINGS = {
    'futu': ('富途', 'FUTU_API_KEY'),
    'massive': ('Massive', 'MASSIVE_API_KEY'),
    'pingan': ('平安证券', 'PINGAN_SKILL_APIKEY'),
}
MARKET_KEY_TEST_PATHS = {'/api/ifind/test': 'ifind', '/api/market-keys/massive/test': 'massive',
                         '/api/market-keys/pingan/test': 'pingan', '/api/market-keys/futu/test': 'futu'}
TOKEN = secrets.token_urlsafe(24)
NETWORK_LIMIT = threading.BoundedSemaphore(8)
DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PROXY_MODE = 'auto'
EXTERNAL_SYMBOLS = ['usSOXX', 'usQQQ', 'usNVDA', 'usMU', 'usTSM', 'usAVGO', 'hkHSTECH', 'usVIX']
QUOTE_TRACE = contextvars.ContextVar('quote_trace', default=None)
QUOTE_READ_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError)


class QuoteUnavailable(ValueError):
    pass


def trace_quote(provider, status, detail='', *, elapsed=None):
    scope = QUOTE_TRACE.get()
    if scope is not None:
        record, stage, target = scope
        record({'stage': stage, 'target': target, 'provider': provider, 'status': status,
                'at': now(), 'detail': detail[:300], 'elapsed_ms': elapsed})


def traced_quote_call(record, stage, target, load, *args, **kwargs):
    token = QUOTE_TRACE.set((record, stage, target))
    try:
        return load(*args, **kwargs)
    finally:
        QUOTE_TRACE.reset(token)


def first_quote_source(routes, errors, *, date_of=None, not_before=None):
    for provider, load in routes:
        started = time.monotonic()
        prior_errors = len(errors)
        try:
            result = load()
            if not result:
                raise ValueError('未返回可用数据')
            if not_before and (day := date_of(result)) < not_before:
                raise ValueError(f'最近日线 {day} 早于缓存日期 {not_before}')
        except QUOTE_READ_ERRORS as exc:
            status = 'skipped' if isinstance(exc, QuoteUnavailable) else 'failed'
            message = str(exc) or type(exc).__name__
            errors.append(f'{provider}：{message}')
            trace_quote(provider, status, '；'.join(errors[prior_errors:-1] + [message]),
                        elapsed=round((time.monotonic()-started)*1000))
        else:
            trace_quote(provider, 'ok', '；'.join(errors[prior_errors:]),
                        elapsed=round((time.monotonic()-started)*1000))
            return provider, result
    raise ValueError('；'.join(errors))


def unsupported_quote(reason):
    raise QuoteUnavailable(reason)


def quote_routes(market, loaders):
    order = QUOTE_PRIORITIES['CN' if market == 'CN' else 'FOREIGN']
    return tuple((provider, loaders.get(provider) or
                  (lambda p=provider: unsupported_quote(p + '暂无该品种的已核验适配'))) for provider in order)


def quote_source_label(provider, suffix):
    return provider + (' ' if provider == '同花顺 iFinD' else '') + suffix


class NoMarketRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


IFIND_OPENER = urllib.request.build_opener(NoMarketRedirect())
IFIND_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoMarketRedirect())
IFIND_LOCK = threading.Lock()
IFIND_SETTINGS_LOCK = threading.Lock()
MARKET_KEY_LOCKS = {provider: threading.Lock() for provider in MARKET_KEY_SETTINGS}
IFIND_NEXT_CALL = 0


def now():
    return dt.datetime.now(TZ).isoformat(timespec='seconds')


def local_proxy_address(host, scheme):
    proxy = urllib.request.getproxies().get(scheme)
    if not proxy or urllib.request.proxy_bypass(host):
        return None
    try:
        address = urllib.parse.urlsplit(proxy if '://' in proxy else '//' + proxy)
        name = address.hostname or ''
        if name.lower() != 'localhost' and not ipaddress.ip_address(name).is_loopback:
            return None
        port = address.port or (443 if address.scheme == 'https' else 80)
        return f'[{name}]:{port}' if ':' in name else f'{name}:{port}'
    except ValueError:
        return None


def connection_refused(exc):
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(reason, ConnectionRefusedError) or getattr(reason, 'errno', None) in (errno.ECONNREFUSED, 61, 10061)


def fetch(url, *, user_agent=None):
    target = urllib.parse.urlsplit(url)
    host = target.hostname or ''
    referer = 'https://www.sse.com.cn/' if host == 'query.sse.com.cn' else 'https://fundf10.eastmoney.com/' if host.startswith(('fund', 'fundf10')) else 'https://quote.eastmoney.com/' if host.endswith('eastmoney.com') else 'https://finance.sina.com.cn/'
    headers = {
        'User-Agent': user_agent or 'Mozilla/5.0 RiskLensLocal/0.9.0',
        'Referer': referer,
    }
    def read(open_url):
        # ProxyHandler mutates the request. Each route needs a fresh request.
        req = urllib.request.Request(url, headers=headers)
        with open_url(req, timeout=12) as response:
            return response.read(8 * 1024 * 1024 + 1)
    with NETWORK_LIMIT:
        direct = PROXY_MODE == 'direct'
        try:
            body = read(DIRECT_OPENER.open if direct else urllib.request.urlopen)
        except OSError as exc:
            if not connection_refused(exc):
                raise
            proxy = None if direct else local_proxy_address(target.netloc, target.scheme)
            if not proxy:
                raise ConnectionError(f'{host}：行情连接被拒绝，请检查网络或代理设置') from exc
            message = f'{host}：本机代理 {proxy} 拒绝连接'
            if PROXY_MODE == 'system':
                raise ConnectionError(message + '；请启动代理或修正系统代理设置') from exc
            try:
                body = read(DIRECT_OPENER.open)
            except OSError as direct_error:
                detail = '连接被拒绝' if connection_refused(direct_error) else str(direct_error)
                raise ConnectionError(f'{message}；直连也失败：{detail}。请启动代理或检查网络') from direct_error
    if len(body) > 8 * 1024 * 1024:
        raise ValueError('行情响应超过8MB')
    return body


def parse_quotes(raw):
    output = {}
    for sym, payload in re.findall(r'v_(\w+)="([^"]*)"', raw.decode('gb18030')):
        fields = payload.split('~')
        if len(fields) <= 30 or not re.fullmatch(r'\d{14}', fields[30]):
            continue
        price = number(fields[3])
        if price is None or price <= 0:
            continue
        try:
            stamp = dt.datetime.strptime(fields[30], '%Y%m%d%H%M%S').replace(tzinfo=TZ)
        except ValueError:
            continue
        def value(index):
            try:
                n = float(fields[index])
                return n if math.isfinite(n) else None
            except (ValueError, IndexError):
                return None
        raw_volume = value(6)
        amount_parts = fields[35].split('/') if len(fields) > 35 else []
        amount = number(amount_parts[-1]) if len(amount_parts) == 3 else None
        factor = 1 if fields[2].startswith(('688', '689')) else 100
        output[sym] = {'name': fields[1].strip(), 'code': fields[2], 'price': price,
                       'timestamp': stamp.isoformat(), 'date': stamp.date().isoformat(),
                       'open': value(5), 'high': value(33), 'low': value(34),
                       'volume': raw_volume * factor if raw_volume is not None else None,
                       'amount': amount, 'turnover': value(38),
                       'previous_close': value(4), 'source': '腾讯公开行情',
                       'volume_basis': '科创板原股数' if factor == 1 else '手×100股/份'}
    return output


def parse_sina_quotes(raw):
    output = {}
    for symbol, payload in re.findall(r'\bhq_str_((?:sh|sz|bj)\d{6})="([^"]*)"', raw.decode('gb18030')):
        fields = payload.split(',')
        if len(fields) < 32 or not fields[0].strip():
            continue
        try:
            stamp = dt.datetime.fromisoformat(fields[30] + 'T' + fields[31]).replace(tzinfo=TZ)
        except ValueError:
            continue
        price = number(fields[3])
        if price is None or price <= 0 or stamp > dt.datetime.now(TZ):
            continue
        output[symbol] = {'name': fields[0].strip(), 'code': symbol[2:], 'price': price,
                          'timestamp': stamp.isoformat(), 'date': stamp.date().isoformat(),
                          'open': number(fields[1]), 'high': number(fields[4]), 'low': number(fields[5]),
                          'volume': number(fields[8]), 'amount': number(fields[9]), 'turnover': None,
                          'previous_close': number(fields[2]), 'source': '新浪公开行情', 'volume_basis': '股/份'}
    return output


def ifind_settings_path():
    return Path.home() / '.risklens' / 'ifind.json'


def validate_ifind_token(value):
    token = value.strip() if isinstance(value, str) else ''
    if not re.fullmatch(r'[!-~]{1,2048}', token):
        raise ValueError('iFinD 密钥格式无效')
    return token


def read_ifind_settings(path, optional=False):
    try:
        with path.open(encoding='utf-8') as handle:
            return validate_ifind_token(json.loads(handle.read(4096))['auth_token'])
    except FileNotFoundError:
        if optional:
            return None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise ValueError('无法读取本地 iFinD 密钥配置（需要有效的 auth_token）')


def ifind_token():
    saved = read_ifind_settings(ifind_settings_path(), optional=True)
    if saved:
        return saved
    token = os.environ.get('IFIND_MCP_TOKEN', '').strip()
    if token and token != 'your ifind-mcp key':
        return validate_ifind_token(token)
    config = os.environ.get('IFIND_MCP_CONFIG')
    if config:
        return read_ifind_settings(Path(config).expanduser())
    raise QuoteUnavailable('未配置本地 iFinD 密钥，请在「数据与方法」配置')


def save_ifind_settings(token):
    save_private_settings(ifind_settings_path(), {'auth_token': token})


def save_private_settings(path, settings):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix=f'.{path.stem}-', suffix='.tmp', delete=False) as handle:
            temp = Path(handle.name)
            json.dump(settings, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def ifind_connection_status():
    try:
        ifind_token()
        return {'configured': True}
    except ValueError as exc:
        return {'configured': False, 'message': str(exc)}


def market_key_path(provider):
    return Path.home() / '.risklens' / f'{provider}.json'


def validate_market_key(provider, value):
    label, _ = MARKET_KEY_SETTINGS[provider]
    key = value.strip() if isinstance(value, str) else ''
    if not re.fullmatch(r'[!-~]{1,2048}', key):
        raise ValueError(f'{label} 密钥格式无效')
    return key


def read_market_settings(provider):
    try:
        with market_key_path(provider).open(encoding='utf-8') as handle:
            settings = json.loads(handle.read(16384))
            if not isinstance(settings, dict) or 'api_key' not in settings:
                raise ValueError('密钥配置结构无效')
            return settings
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        label = MARKET_KEY_SETTINGS[provider][0]
        raise ValueError(f'无法读取本地 {label} 密钥配置') from None


def market_key(provider):
    label, env = MARKET_KEY_SETTINGS[provider]
    settings = read_market_settings(provider)
    if settings is not None:
        return validate_market_key(provider, settings['api_key'])
    token = os.environ.get(env) or (os.environ.get('FUTU_ACCESS_TOKEN') if provider == 'futu' else None)
    if token:
        return validate_market_key(provider, token)
    raise QuoteUnavailable(f'未配置 {label} 密钥，请在「数据与方法 → 行情密钥专区」配置')


def market_key_status(provider):
    try:
        if provider == 'futu':
            return {'configured': True, 'auth_mode': futu_credentials()['mode']}
        market_key(provider)
        return {'configured': True}
    except ValueError as exc:
        return {'configured': False, 'message': str(exc)}


def authenticated_market_json(label, url, headers, data=None, *, unauthorized_hint='请检查密钥是否有效'):
    def read(opener):
        request = urllib.request.Request(url, data=data, headers=headers)
        with opener.open(request, timeout=10) as response:
            body = response.read(2 * 1024 * 1024 + 1)
        if len(body) > 2 * 1024 * 1024:
            raise ValueError(f'{label} 响应超过大小上限')
        return json.loads(body)

    try:
        with NETWORK_LIMIT:
            try:
                payload = read(IFIND_DIRECT if PROXY_MODE == 'direct' else IFIND_OPENER)
            except OSError as exc:
                host = urllib.parse.urlsplit(url).netloc
                if PROXY_MODE != 'auto' or not connection_refused(exc) or not local_proxy_address(host, 'https'):
                    raise
                payload = read(IFIND_DIRECT)
    except urllib.error.HTTPError as exc:
        exc.close()
        hints = {401: unauthorized_hint, 403: '请检查密钥及该市场或接口的订阅权限',
                 429: '已达到请求额度，请稍后重试'}
        raise ValueError(f'{label} HTTP {exc.code}：{hints.get(exc.code, "行情接口请求失败")}') from None
    except OSError as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        code = getattr(reason, 'errno', None)
        if isinstance(reason, TimeoutError):
            hint = '连接超时'
        elif isinstance(reason, ConnectionRefusedError):
            hint = '连接被拒绝，请检查网络或代理'
        elif isinstance(reason, socket.gaierror):
            hint = '域名解析失败，请检查 DNS 或代理'
        else:
            hint = '网络连接失败，请检查网络或代理'
        if isinstance(code, int):
            hint += f'（Errno {code}）'
        raise ValueError(f'{label}：{hint}') from None
    except (json.JSONDecodeError, UnicodeError):
        raise ValueError(f'{label} 返回了无效 JSON') from None
    if not isinstance(payload, dict):
        raise ValueError(f'{label} 返回了无效数据结构')
    return payload


def massive_json(url, key=None):
    payload = authenticated_market_json('Massive', url, {
        'Authorization': 'Bearer ' + (key if key is not None else market_key('massive')),
        'Accept': 'application/json',
    })
    status = payload.get('status')
    if status not in ('OK', 'DELAYED'):
        hint = '请检查密钥及该市场的订阅权限' if status in ('NOT_AUTHORIZED', 'UNAUTHORIZED') else '接口未返回成功状态'
        raise ValueError(f'Massive：{hint}')
    return payload


def validate_futu_credentials(settings):
    mode, key = settings.get('mode'), settings.get('api_key')
    if isinstance(key, str) and '-----BEGIN ' in key:
        raise ValueError('请选 AppKey 签名模式，将私钥填入 PEM 栏，并填写对应的 AppKey ID')
    key = validate_market_key('futu', key)
    if mode == 'oauth':
        return {'mode': 'oauth', 'api_key': key}
    if mode != 'appkey':
        raise ValueError('请选择富途认证方式')
    pem = settings.get('private_key')
    pem = pem.strip().replace('\r\n', '\n') if isinstance(pem, str) else ''
    if len(pem) > 8192 or not re.fullmatch(r'-----BEGIN (PRIVATE KEY|RSA PRIVATE KEY)-----\n[\w+/=\n]+\n-----END \1-----', pem, re.ASCII):
        raise ValueError('请粘贴完整的无口令 PEM 私钥，包含 BEGIN 和 END 两行')
    algorithm = settings.get('algorithm')
    if algorithm not in ('RSA-SHA256', 'Ed25519'):
        raise ValueError('富途签名算法应为 RSA-SHA256 或 Ed25519')
    return {'mode': mode, 'api_key': key, 'algorithm': algorithm, 'private_key': pem + '\n'}


def futu_credentials(token=None):
    settings = read_market_settings('futu') if token is None else None
    if settings is not None and 'mode' in settings:
        return validate_futu_credentials(settings)
    signing_file = os.environ.get('FUTU_SIGNING_KEY_FILE')
    if token is None:
        if settings is not None:
            token = settings['api_key']
        else:
            token = os.environ.get('FUTU_API_KEY')
            if not token:
                token = os.environ.get('FUTU_ACCESS_TOKEN')
                signing_file = None
        if not token:
            raise QuoteUnavailable('未配置富途密钥，请在「数据与方法 → 行情密钥专区」配置')
    key = validate_market_key('futu', token)
    if signing_file:
        return {'mode': 'appkey', 'api_key': key, 'signing_file': signing_file,
                'algorithm': os.environ.get('FUTU_SIGNING_ALGORITHM', 'RSA-SHA256')}
    return {'mode': 'oauth', 'api_key': key}


def futu_openssl():
    """Find a supported signer even when macOS launchers omit Homebrew from PATH."""
    override = os.environ.get('FUTU_OPENSSL_PATH')
    candidates = [str(Path(override).expanduser())] if override else [shutil.which('openssl')]
    if not override and sys.platform == 'darwin':
        prefix = os.environ.get('HOMEBREW_PREFIX')
        if prefix:
            candidates.append(str(Path(prefix) / 'opt/openssl@3/bin/openssl'))
        candidates.extend(['/opt/homebrew/opt/openssl@3/bin/openssl',
                           '/usr/local/opt/openssl@3/bin/openssl'])
    for executable in dict.fromkeys(candidate for candidate in candidates if candidate):
        try:
            result = subprocess.run([executable, 'version'], capture_output=True, check=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        version = re.match(rb'OpenSSL\s+(\d+)\.', result.stdout)
        if version and int(version[1]) >= 3:
            return executable
    hint = ('FUTU_OPENSSL_PATH 未指向可运行的 OpenSSL 3 或更新版本，请修正后重启服务'
            if override else '未找到可运行的 OpenSSL 3 或更新版本；Mac 请运行 brew install openssl@3 后重启服务')
    raise QuoteUnavailable('富途本机签名环境不可用：' + hint)


def futu_private_key_algorithm(executable, path):
    # Inspect only the public SPKI; never include OpenSSL stderr or key contents in errors.
    try:
        public = subprocess.run([executable, 'pkey', '-in', path, '-passin', 'pass:',
                                 '-pubout', '-outform', 'DER'],
                                capture_output=True, check=True, timeout=5).stdout
    except subprocess.CalledProcessError as exc:
        error = (exc.stderr or b'').lower()
        if b'permission denied' in error:
            raise QuoteUnavailable('富途私钥文件无读取权限，请检查运行服务的账户权限') from None
        if b'no such file' in error:
            raise QuoteUnavailable('富途私钥文件不存在，请检查 FUTU_SIGNING_KEY_FILE') from None
        raise QuoteUnavailable('富途 PEM 私钥无法解析：请粘贴完整、无口令的私钥；不要粘贴公钥或字面的 \\n') from None
    if len(public) == 44 and public.startswith(bytes.fromhex('302a300506032b6570032100')):
        return 'Ed25519'
    if bytes.fromhex('06092a864886f70d010101') in public[:32]:
        return 'RSA-SHA256'
    raise QuoteUnavailable('富途私钥类型不支持：请使用 Ed25519 或普通 RSA 私钥')


def futu_headers(url, credentials, body):
    key = credentials['api_key']
    if credentials['mode'] == 'oauth':
        return {'Authorization': 'Bearer ' + key}
    algorithm = credentials['algorithm']
    if algorithm not in ('RSA-SHA256', 'Ed25519'):
        raise QuoteUnavailable('富途签名算法应为 RSA-SHA256 或 Ed25519')
    executable = futu_openssl()
    timestamp = str(time.time_ns() // 1_000_000)
    target = urllib.parse.urlsplit(url)
    digest = hashlib.sha256(body).hexdigest() if body is not None else ''
    payload = '\n'.join((timestamp, 'POST' if body is not None else 'GET', target.path, target.query, digest)).encode()
    try:
        with tempfile.TemporaryDirectory() as folder:
            if 'private_key' in credentials:
                with tempfile.NamedTemporaryFile(mode='w', encoding='ascii', dir=folder, delete=False) as handle:
                    handle.write(credentials['private_key'])
                    path = handle.name
            else:
                path = str(Path(credentials['signing_file']).expanduser().resolve())
            actual_algorithm = futu_private_key_algorithm(executable, path)
            if algorithm != actual_algorithm:
                raise QuoteUnavailable(f'富途签名算法不匹配：私钥是 {actual_algorithm}，当前选择 {algorithm}；'
                                       f'请在页面与富途 AppKey 控制台均选择 {actual_algorithm}')
            if algorithm == 'RSA-SHA256':
                command = [executable, 'dgst', '-sha256', '-sign', path, '-passin', 'pass:']
            elif algorithm == 'Ed25519':
                message = Path(folder) / 'request'
                message.write_bytes(payload)
                command = [executable, 'pkeyutl', '-sign', '-rawin', '-inkey', path, '-passin', 'pass:', '-in', str(message)]
            signature = subprocess.run(command, input=payload if algorithm == 'RSA-SHA256' else None,
                                       capture_output=True, check=True, timeout=5).stdout
    except subprocess.TimeoutExpired:
        raise QuoteUnavailable('富途本机签名超时，请检查 OpenSSL 是否能正常运行') from None
    except subprocess.CalledProcessError:
        raise QuoteUnavailable(f'富途本机 {algorithm} 签名执行失败：请检查 OpenSSL 的算法提供程序配置') from None
    except OSError:
        raise QuoteUnavailable('富途本机签名文件无法读写或 OpenSSL 无法启动，请检查临时目录与程序权限') from None
    return {'X-Api-Key': key, 'Authorization': base64.b64encode(signature).decode('ascii'),
            'X-Timestamp': timestamp, 'X-Nonce': secrets.token_hex(16)}


def futu_json(url, key=None, data=None):
    body = json.dumps(data, separators=(',', ':')).encode() if data is not None else None
    credentials = futu_credentials() if key is None else key
    headers = futu_headers(url, credentials, body)
    hint = ('请检查 AppKey ID 是否已启用，控制台公钥是否与私钥匹配，以及服务端时钟'
            if credentials['mode'] == 'appkey' else '请检查 OAuth 访问令牌是否有效或过期。AppKey 请用签名模式')
    payload = authenticated_market_json('富途', url, {**headers, 'Accept': 'application/json',
                                                       'Content-Type': 'application/json'}, body, unauthorized_hint=hint)
    code = payload.get('ret_code')
    if code not in (0, '0'):
        reason = {'-7': '标的未识别', '-8': '接口不支持此市场或品种', '-9': '行情权限不足',
                  '-10': '无数据', '-11': '触发限频', '-12': '历史行情额度不足',
                  '-12006': '请求时间偏差过大，请校准部署端时钟',
                  '-12102': '访问令牌已过期'}.get(str(code), '行情接口返回业务错误')
        safe_code = str(code) if re.fullmatch(r'-?\d{1,9}', str(code)) else '未知'
        raise ValueError(f'富途 {safe_code}：{reason}')
    return payload


def pingan_json(url, data, key=None):
    request_id = str(uuid.uuid4())
    payload = authenticated_market_json('平安证券', url, {
        'X-API-Key': key if key is not None else market_key('pingan'),
        'X-Skill-ID': 'market-query', 'X-Request-ID': request_id,
        'channelId': 'c_lite_adapgaty_a_skill', 'requestId': request_id,
        'Content-Type': 'application/json', 'Accept': 'application/json',
    }, json.dumps(data, separators=(',', ':')).encode())
    if payload.get('code') not in (0, '0'):
        raise ValueError('平安证券行情接口拒绝请求，请检查密钥、权限及额度')
    data = payload.get('data')
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        raise ValueError('平安证券返回了无效行情数据结构')
    return data


def pingan_test_quote(key):
    data = pingan_json(PINGAN_QUOTE, {'codes': ['SH600519']}, key)
    items = data.get('items') if isinstance(data, dict) else None
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get('code') == 'SH600519':
            price = number(item.get('price'))
            if price is not None and price > 0:
                return {'price': price}
    raise ValueError('平安证券未返回可核验的样例报价')


def load_pingan_quotes(symbols, failures):
    quotes = {}
    for start in range(0, len(symbols), 5):
        batch = symbols[start:start+5]
        try:
            data = pingan_json(PINGAN_QUOTE, {'codes': [s.upper() for s in batch]})
        except QuoteUnavailable:
            raise
        except (OSError, ValueError) as exc:
            failures.append(str(exc)[:160])
            continue
        for item in data.get('items') or []:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get('code', '')).lower()
            if symbol not in batch:
                continue
            # The skill's documented price schema has no guaranteed trading time.
            # A request time is never substituted for a missing quotation timestamp.
            stamp = next((item.get(k) for k in ('timestamp', 'datetime', 'trade_time', 'update_time', 'time')
                          if item.get(k) is not None), None)
            stamp = stamp if stamp is not None else data.get('timestamp') or data.get('update_time')
            if isinstance(stamp, str) and re.fullmatch(r'\d{2}:\d{2}:\d{2}', stamp):
                stamp = str(item.get('date') or data.get('date') or '') + 'T' + stamp
            try:
                if isinstance(stamp, (int, float)):
                    instant = dt.datetime.fromtimestamp(stamp / 1000 if stamp >= 10**12 else stamp, TZ)
                elif isinstance(stamp, str) and len(stamp) >= 16:
                    instant = dt.datetime.fromisoformat(stamp.replace('Z', '+00:00'))
                    instant = instant.astimezone(TZ) if instant.tzinfo else instant.replace(tzinfo=TZ)
                else:
                    raise ValueError()
            except (ValueError, TypeError, OSError, OverflowError):
                failures.append(f'{symbol} 报价缺少可核验的行情时间')
                continue
            price = number(item.get('price'))
            if price is None or price <= 0:
                continue
            quotes[symbol] = {'code': symbol[2:], 'name': item.get('name'), 'price': price,
                              'date': instant.date().isoformat(), 'timestamp': instant.isoformat(),
                              'open': number(item.get('open')), 'high': number(item.get('high')),
                              'low': number(item.get('low')), 'volume': number(item.get('volume')),
                              'amount': number(item.get('amount')), 'previous_close': number(item.get('prev_close')),
                              'turnover': number(item.get('turnover_pct')), 'source': '平安证券行情',
                              'volume_basis': '股/份', 'qualified_code': symbol.upper()}
    return quotes


def pingan_daily(symbol):
    data = pingan_json(PINGAN_KLINE, {'code': symbol.upper(), 'last_n': 640})
    item = next((item for item in data.get('items', []) if isinstance(item, dict) and item.get('code') == symbol.upper()
                 and item.get('period') == 'day'), None)
    if not item:
        raise ValueError('平安证券未返回同一标的的日线')
    adjustment = {'qfq': 'qfq', '前复权': 'qfq', 'none': 'none', '不复权': 'none', '未复权': 'none',
                  'hfq': 'hfq', '后复权': 'hfq'}.get(item.get('adjust'))
    if adjustment not in ('qfq', 'none'):
        raise ValueError('平安证券日线缺少可核验的复权口径或返回后复权数据')
    rows = [{'date': row['date'], **{k: number(row.get(k)) for k in ('open', 'high', 'low', 'close')},
             'vol': number(row.get('volume')), 'intradayAverage': intraday_average(
                 row.get('amount') or row.get('turnover'), row.get('volume'), row.get('low'), row.get('high')),
             'netFlow': None} for row in item.get('bars') or []]
    return rows, PINGAN_KLINE, adjustment, '股/份'


def ifind_post(service, token, method, request_id=None, params=None, session=None, version=None):
    url = IFIND_ENDPOINT.format(service)
    data = {'jsonrpc': '2.0', 'method': method}
    if request_id is not None:
        data.update(id=request_id, params=params)
    headers = {'Authorization': token, 'Content-Type': 'application/json',
               'Accept': 'application/json, text/event-stream'}
    if session:
        headers['Mcp-Session-Id'] = session
    if version:
        headers['MCP-Protocol-Version'] = version

    def read(opener):
        req = urllib.request.Request(url, json.dumps(data, ensure_ascii=False).encode('utf-8'), headers)
        with opener.open(req, timeout=6) as response:
            response_session = response.headers.get('Mcp-Session-Id')
            if request_id is None:
                return {}, response_session
            if response.headers.get_content_type() != 'text/event-stream':
                payload = response.read(1024 * 1024 + 1)
                if len(payload) > 1024 * 1024:
                    raise ValueError('iFinD 响应超过大小上限')
                return json.loads(payload), response_session
            lines, size = [], 0
            while True:
                line = response.readline(1024 * 1024 + 1)
                size += len(line)
                if size > 1024 * 1024 or not line:
                    raise ValueError('iFinD 事件流未返回完整响应')
                if line.startswith(b'data:'):
                    lines.append(line[5:].strip())
                if not line.strip() and lines:
                    payload = json.loads(b'\n'.join(lines))
                    if isinstance(payload, dict) and payload.get('id') == request_id:
                        return payload, response_session
                    lines.clear()

    with NETWORK_LIMIT:
        try:
            response, response_session = read(IFIND_DIRECT if PROXY_MODE == 'direct' else IFIND_OPENER)
        except OSError as exc:
            host = urllib.parse.urlsplit(url).netloc
            if PROXY_MODE != 'auto' or not connection_refused(exc) or not local_proxy_address(host, 'https'):
                raise
            response, response_session = read(IFIND_DIRECT)
    if request_id is None:
        return {}, response_session
    if not isinstance(response, dict) or response.get('id') != request_id:
        raise ValueError('iFinD 返回了无法匹配的 MCP 响应')
    if 'error' in response:
        error = response['error']
        code = error.get('code') if isinstance(error, dict) else None
        raise ValueError(f'iFinD MCP {method} 失败（错误码 {code if isinstance(code, int) else "未知"}）')
    result = response.get('result')
    if not isinstance(result, dict) or result.get('isError'):
        raise ValueError(f'iFinD MCP {method} 未成功（请检查工具权限、额度或返回格式）')
    return result, response_session


def parse_ifind_quotes(result, symbols):
    # MCP can wrap structured output in text containing JSON. Ignore free-form
    # prose rather than guessing a symbol, trading timestamp or volume unit.
    wanted = {s[2:] + '.' + s[:2].upper(): s for s in symbols}
    rows = result.get('structuredContent') or result.get('content') or result
    quotes = {}

    def visit(node):
        if isinstance(node, list):
            for item in node:
                visit(item)
        if not isinstance(node, dict):
            return
        if node.get('type') == 'text' and isinstance(node.get('text'), str):
            try:
                raw = node['text'].strip()
                fenced = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', raw, re.S | re.I)
                visit(json.loads(fenced[1] if fenced else raw))
            except (ValueError, RecursionError):
                pass
            return
        tables = node.get('tables')
        if isinstance(tables, list) and tables and isinstance(tables[0], list):
            columns = tables[0]
            # The live iFinD quote tools return a header row followed by value rows.
            if (all(isinstance(column, str) for column in columns)
                    and {'证券代码', '最新价'} <= set(columns) and len(columns) == len(set(columns))):
                for values in tables[1:]:
                    if isinstance(values, list) and len(values) == len(columns):
                        visit(dict(zip(columns, values)))
        else:
            visit(tables)
        for key in ('data', 'rows', 'quotes'):
            if isinstance(node.get(key), (list, dict)):
                visit(node[key])

        values = {**node, **node['table']} if isinstance(node.get('table'), dict) else node

        def field(*keys):
            for key in keys:
                value = values.get(key)
                if isinstance(value, list) and len(value) == 1:
                    value = value[0]
                if value is not None:
                    return value
            return None

        code = str(field('thscode', 'thsCode', 'symbol', 'code', '证券代码', '同花顺代码') or '').strip().upper()
        exact_symbol = wanted.get(code)
        symbol = exact_symbol or next((s for s in symbols if s[2:] == code), None)
        name = field('name', 'security_name', 'securityName', '证券简称', '证券名称')
        stamp = field('timestamp', 'datetime', 'tradeTime', '行情时间', '更新时间', '时间', 'time')
        day = field('date', '交易日期', '日期')
        if isinstance(day, str) and isinstance(stamp, str) and re.fullmatch(r'\d{2}:\d{2}(?::\d{2})?', stamp):
            stamp = day + 'T' + stamp
        if not symbol:
            return
        try:
            if isinstance(stamp, str) and len(stamp) >= 16:
                timestamp = dt.datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            elif isinstance(stamp, int) and 10 <= len(str(stamp)) <= 13:
                timestamp = dt.datetime.fromtimestamp(stamp / 1000 if stamp >= 10**12 else stamp, TZ)
            else:
                return
        except (ValueError, OverflowError, OSError):
            return
        timestamp = timestamp.astimezone(TZ) if timestamp.tzinfo else timestamp.replace(tzinfo=TZ)
        price = number(field('最新价', 'price', 'latest', 'latest_price', 'latestPrice'))
        volume = number(field('成交量(股)', '成交量（股）', '成交量(份)', '成交量（份）'))
        unit = field('volume_unit', '成交量单位')
        if volume is None and unit in ('股', '份', '股/份', 'shares'):
            volume = number(field('成交量', 'volume'))
        if price is None or price <= 0 or timestamp > dt.datetime.now(TZ):
            return
        quote = {'name': name.strip() if isinstance(name, str) else None, 'code': symbol[2:], 'price': price,
                 'timestamp': timestamp.isoformat(), 'date': timestamp.date().isoformat(),
                 'open': number(field('开盘价', 'open', 'openPrice')), 'high': number(field('最高价', 'high', 'highPrice')),
                 'low': number(field('最低价', 'low', 'lowPrice')), 'volume': volume, 'amount': None,
                 'turnover': None, 'previous_close': None, 'source': '同花顺 iFinD Level 1',
                 'volume_basis': '股/份' if volume is not None else None, 'qualified_code': code if exact_symbol else None}
        if quote['timestamp'] >= quotes.get(symbol, {}).get('timestamp', ''):
            quotes[symbol] = quote

    visit(rows)
    return quotes


def load_ifind_quotes(symbols, failures, token=None):
    global IFIND_NEXT_CALL
    token = ifind_token() if token is None else token
    quotes = {}
    for service in ('stock', 'fund'):
        group = [s for s in symbols if (s[2:].startswith(('15', '16', '5'))) == (service == 'fund')]
        if not group:
            continue
        try:
            result, session = ifind_post(service, token, 'initialize', 1, {
                'protocolVersion': '2025-03-26', 'capabilities': {},
                'clientInfo': {'name': 'LanCloudRisk', 'version': '0.9.0'},
            })
            version = result.get('protocolVersion') or '2025-03-26'
            ifind_post(service, token, 'notifications/initialized', session=session, version=version)
            for i in range(0, len(group), 10):
                batch = group[i:i+10]
                with IFIND_LOCK:
                    time.sleep(max(0, IFIND_NEXT_CALL - time.monotonic()))
                    IFIND_NEXT_CALL = time.monotonic() + 0.5
                    result, _ = ifind_post(service, token, 'tools/call', 2+i, {
                        'name': service + '_highfreq_quotes',
                        'arguments': {'symbols': ','.join(s[2:] + '.' + s[:2].upper() for s in batch),
                                      'indicators': '最新价,开盘价,最高价,最低价,成交量', 'data_mode': 'real_time'},
                    }, session=session, version=version)
                quotes.update(parse_ifind_quotes(result, batch))
        except urllib.error.HTTPError as exc:
            hint = {401: '密钥未获授权', 403: '访问被拒绝，请检查密钥与工具权限',
                    429: '请求受限，请检查额度与调用频率'}.get(exc.code)
            failures.append(f'{service} HTTP {exc.code}' + (f'（{hint}）' if hint else ''))
        except OSError as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            failures.append(f'{service} 连接失败（{type(reason).__name__}，{str(reason).replace(token, "[已隐藏]")[:100]}）')
        except (ValueError, RecursionError) as exc:
            failures.append(f'{service}：{str(exc).replace(token, "[已隐藏]")[:130]}')
    return quotes


def test_ifind_connection(payload):
    has_new_key = 'token' in payload
    token = validate_ifind_token(payload['token']) if has_new_key else ifind_token()
    if not IFIND_SETTINGS_LOCK.acquire(blocking=False):
        raise RuntimeError('已有 iFinD 连接测试，请稍后重试')
    try:
        checks = []
        for label, symbol in (('A 股', 'sh600519'), ('场内 ETF', 'sh510300')):
            failures = []
            quote = load_ifind_quotes([symbol], failures, token=token).get(symbol)
            checks.append({'market': label, 'symbol': symbol[2:], 'ok': bool(quote),
                           **({'timestamp': quote['timestamp'], 'price': quote['price']} if quote else
                              {'error': '；'.join(failures) or '未返回可核验的证券代码、报价时间或价格'})})
        passed = sum(check['ok'] for check in checks)
        saved = False
        save_error = None
        if passed and has_new_key:
            try:
                save_ifind_settings(token)
                saved = True
            except OSError:
                save_error = '报价测试通过，但本机无法写入密钥设置，请检查权限后重试'
        return {'result': ('ok' if passed == len(checks) else 'partial') if passed else 'failed',
                'checked_at': now(), 'checks': checks, 'saved': saved, 'save_error': save_error,
                **ifind_connection_status()}
    finally:
        IFIND_SETTINGS_LOCK.release()


def test_market_key(provider, payload):
    has_new_key = 'token' in payload or (provider == 'futu' and 'mode' in payload)
    settings = None
    if provider == 'futu':
        if has_new_key and 'mode' in payload:
            settings = validate_futu_credentials({**payload, 'api_key': payload.get('token')})
            key = settings
        elif has_new_key:
            token = validate_futu_credentials({'mode': 'oauth', 'api_key': payload.get('token')})['api_key']
            key = futu_credentials(token)
            settings = {'api_key': token}
        else:
            key = futu_credentials()
    else:
        key = validate_market_key(provider, payload['token']) if has_new_key else market_key(provider)
        settings = {'api_key': key}
    lock = MARKET_KEY_LOCKS[provider]
    if not lock.acquire(blocking=False):
        raise RuntimeError(f'{MARKET_KEY_SETTINGS[provider][0]} 正在测试，请稍后重试')
    try:
        if provider == 'futu':
            probes = [(label, ticker, lambda ticker=ticker: futu_test_quote(ticker, key))
                      for label, ticker in (('美股', 'US.AAPL'), ('港股', 'HK.00700'))]
        elif provider == 'massive':
            probes = [(label, ticker, lambda ticker=ticker: massive_test_quote(ticker, key))
                      for label, ticker in (('美股', 'AAPL'), ('费城半导体指数', 'I:SOX'), ('比特币', 'X:BTCUSD'))]
        else:
            probes = [('A 股', '600519', lambda: pingan_test_quote(key))]
        checks = []
        for label, symbol, probe in probes:
            check = {'market': label, 'symbol': symbol}
            try:
                check.update(ok=True, **probe())
            except ValueError as exc:
                check.update(ok=False, error=str(exc))
            checks.append(check)
        passed = sum(check['ok'] for check in checks)
        saved, save_error = False, None
        if passed and has_new_key:
            try:
                save_private_settings(market_key_path(provider), settings)
                if provider in ('futu', 'massive'):
                    with SEARCH_LOCK:
                        SEARCH_CACHE.clear()
                saved = True
            except OSError:
                save_error = '报价测试通过，但本机无法写入密钥设置，请检查权限后重试'
        return {'result': ('ok' if passed == len(checks) else 'partial') if passed else 'failed',
                'checked_at': now(), 'checks': checks, 'saved': saved, 'save_error': save_error,
                **market_key_status(provider)}
    finally:
        lock.release()


def canonical_quote_name(quote, expected):
    name = quote.get('name')
    if not expected or name == expected:
        return quote
    marker = re.fullmatch(r'(?:XD|XR|DR)\s*(.+)', name or '')
    if marker:
        short = marker[1]
        # On ex-dates the prefix can occupy two bytes of the vendor name field.
        if short == expected or (re.fullmatch(r'[\u3400-\u9fff]{3}', short) and expected.startswith(short)):
            return {**quote, 'name': expected, 'provider_name': name}
    if quote.get('qualified_code'):
        return {**quote, 'name': expected, 'provider_name': name}
    return quote


def ifind_tool(service, tool, arguments):
    global IFIND_NEXT_CALL
    token = ifind_token()
    result, session = ifind_post(service, token, 'initialize', 1, {
        'protocolVersion': '2025-03-26', 'capabilities': {},
        'clientInfo': {'name': 'LanCloudRisk', 'version': '0.9.0'}})
    version = result.get('protocolVersion') or '2025-03-26'
    ifind_post(service, token, 'notifications/initialized', session=session, version=version)
    with IFIND_LOCK:
        time.sleep(max(0, IFIND_NEXT_CALL - time.monotonic()))
        IFIND_NEXT_CALL = time.monotonic() + 0.5
        result, _ = ifind_post(service, token, 'tools/call', 2, {'name': tool, 'arguments': arguments},
                               session=session, version=version)
    if result.get('isError'):
        raise ValueError('同花顺工具返回错误，请检查工具权限或查询范围')
    return result


def ifind_rows(result):
    """Only consume structured JSON, including MCP JSON text and tabular columns."""
    output = []
    def visit(node, inherited=None):
        inherited = inherited or {}
        if isinstance(node, list):
            if (node and isinstance(node[0], list) and all(isinstance(k, str) for k in node[0])
                    and len(set(node[0])) == len(node[0])):
                for row in node[1:]:
                    if isinstance(row, list) and len(row) == len(node[0]):
                        visit(dict(zip(node[0], row)), inherited)
            else:
                for row in node:
                    visit(row, inherited)
        elif isinstance(node, dict):
            if node.get('type') == 'text':
                try:
                    raw = node.get('text', '').strip()
                    fenced = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', raw, re.S | re.I)
                    visit(json.loads(fenced[1] if fenced else raw), inherited)
                except (ValueError, RecursionError):
                    pass
                return
            fields = {**inherited, **{k: v for k, v in node.items() if not isinstance(v, (dict, list))}}
            arrays = {k: v for k, v in node.items() if isinstance(v, list) and v
                      and all(not isinstance(x, (dict, list)) for x in v)}
            if arrays and len({len(v) for v in arrays.values()}) == 1:
                for i in range(len(next(iter(arrays.values())))):
                    output.append({**fields, **{k: v[i] for k, v in arrays.items()}})
            else:
                output.append(fields)
            for value in node.values():
                if isinstance(value, (dict, list)):
                    visit(value, fields)
    visit(result)
    return output


def field_value(row, *names):
    return next((row[name] for name in names if row.get(name) is not None), None)


def ifind_matches(row, symbol, market):
    code = str(field_value(row, 'thscode', 'thsCode', 'code', 'symbol', '证券代码', '同花顺代码') or '').upper()
    if market == 'CN':
        return code in (symbol[2:], symbol[2:] + '.' + symbol[:2].upper())
    if market == 'HK':
        return bool(re.fullmatch(r'\d{1,5}\.HK', code) and code.split('.')[0].zfill(5) == symbol.zfill(5))
    expected = symbol.replace('-', '.').upper()
    # A qualified US ticker is required to avoid matching a Chinese/HK namesake.
    candidates = (expected + '.US', expected + '.O', expected + '.OQ', expected + '.N',
                  expected + '.A', expected + '.P', 'US.' + expected)
    return code in candidates or (code == expected and row.get('market') == 'US')


def ifind_daily(symbol, market='CN'):
    fund = market == 'CN' and is_cn_etf(symbol)
    service = ('fund' if fund else 'stock') if market == 'CN' else 'global_stock'
    tool = ('get_fund_market_performance' if fund else 'get_stock_performance') if market == 'CN' else 'global_stock_quotes'
    subject = symbol[2:] + '.' + symbol[:2].upper() if market == 'CN' else ('港股 ' if market=='HK' else '美股 ') + symbol
    query = f'{subject} 最近640个交易日的每日开盘价、最高价、最低价、收盘价、成交量（股/份）和成交额，不复权；返回证券代码、交易日期、成交量单位和复权方式的结构化表格，不要净值或累计净值。'
    result = ifind_tool(service, tool, {'query': query})
    bars, adjustments = {}, set()
    today = quote_day(dt.datetime.now(dt.timezone.utc), 'Asia/Shanghai' if market in ('CN','HK') else 'America/New_York')
    for row in ifind_rows(result):
        if not ifind_matches(row, symbol, market):
            continue
        day = str(field_value(row, 'date', 'time', '交易日期', '日期', '时间') or '')[:10]
        try:
            date = dt.date.fromisoformat(day)
        except ValueError:
            continue
        if date > today:
            continue
        adjustment = {'none': 'none', '不复权': 'none', '未复权': 'none', 'qfq': 'qfq', '前复权': 'qfq'}.get(
            field_value(row, 'adjust', 'adjustment', '复权方式'))
        # Do not silently relabel unspecified prices, NAVs, or lot volumes as raw OHLCV.
        if not adjustment:
            continue
        prices = {k: number(field_value(row, k, label)) for k, label in
                  [('open', '开盘价'), ('high', '最高价'), ('low', '最低价'), ('close', '收盘价')]}
        volume = number(field_value(row, '成交量(股)', '成交量（股）', '成交量(份)', '成交量（份）'))
        if volume is None and field_value(row, 'volume_unit', '成交量单位') in ('股', '份', '股/份', 'shares'):
            volume = number(field_value(row, 'volume', '成交量'))
        if any(value is None for value in prices.values()) or volume is None:
            continue
        amount = number(field_value(row, 'amount', 'turnover', '成交额', '成交金额'))
        bars[day] = {'date': day, **prices, 'vol': volume,
                     'intradayAverage': intraday_average(amount, volume, prices['low'], prices['high']),
                     'netFlow': None, 'completed': date < today}
        adjustments.add(adjustment)
    if not bars or len(adjustments) != 1:
        raise ValueError('同花顺未返回同一标的、同一复权口径和明确股/份单位的 OHLCV 日线')
    return [bars[day] for day in sorted(bars)], IFIND_ENDPOINT.format(service), adjustments.pop(), '股/份'


def eastmoney_search_rows(query):
    url = EASTMONEY_SEARCH + '?' + urllib.parse.urlencode({'input': query, 'type': 14, 'count': 20})
    table = (json.loads(fetch(url)).get('QuotationCodeTable') or {})
    rows = table.get('Data')
    if table.get('Status') not in (None, 0) or not isinstance(rows, list):
        raise ValueError('东方财富证券搜索未返回有效列表')
    return rows


def eastmoney_security(row):
    symbol, name = row.get('Code'), row.get('Name')
    secid = str(row.get('QuoteID') or '')
    if not isinstance(symbol, str) or not isinstance(name, str) or not name.strip() or re.search(r'[<>\x00-\x1f]', name):
        return None
    if not re.fullmatch(r'\d{1,3}\.[A-Za-z0-9.-]{1,20}', secid) or secid.split('.', 1)[1].upper() != symbol.upper():
        return None
    category, kind = row.get('Classify'), str(row.get('SecurityType'))
    if category in ('AStock', 'Fund') and re.fullmatch(r'\d{6}', symbol) and secid.split('.')[0] in ('0', '1'):
        provider_symbol = cn_provider_symbol(symbol)
        if secid.split('.')[0] != ('1' if provider_symbol.startswith('sh') else '0'):
            return None
        return {'code': symbol, 'symbol': symbol, 'name': name[:100], 'market': 'CN', 'currency': 'CNY',
                'type': 'etf' if category == 'Fund' else 'stock', 'provider_symbol': provider_symbol,
                'eastmoney_secid': secid, 'search_source': '东方财富', 'watch': False, 'benchmark': False}
    if category == 'HK' and secid.startswith('116.') and kind in ('19', '6'):
        market, security_type = 'HK', 'etf' if kind == '6' else 'stock'
    elif category == 'UsStock' and secid.split('.')[0] in ('105', '106', '107') and kind in ('7', '20'):
        security_type = 'etf' if 'ETF' in name.upper() else 'stock'
        if security_type == 'stock' and re.search(r'\b(notes?|bonds?|warrants?|rights?)\b|债券|认股权', name, re.I):
            return None
        market = 'US'
    else:
        return None
    meta = foreign_security(market, symbol, name, security_type, '东方财富')
    return {**meta, 'eastmoney_secid': secid} if meta else None


def search_eastmoney_securities(query, market):
    return [meta for row in eastmoney_search_rows(query) if isinstance(row, dict)
            and (meta := eastmoney_security(row)) and (meta['market']==market or market=='ALL' and meta['market']!='CN')]


def resolve_eastmoney_security(market, symbol, code):
    meta = next((row for row in search_eastmoney_securities(symbol, market) if row['code'] == code), None)
    if not meta:
        raise ValueError('东方财富未核验同一市场的股票或 ETF')
    return meta


def eastmoney_secid(meta):
    if meta['market'] == 'CN':
        symbol = meta['provider_symbol']
        if not re.fullmatch(r'(?:sh|sz|bj)\d{6}', symbol):
            raise ValueError('东方财富 A股证券标识无效')
        return ('1.' if symbol.startswith('sh') else '0.') + symbol[2:]
    secid = meta.get('eastmoney_secid')
    if secid:
        expected = meta['symbol'].replace('-', '.').upper()
        prefix, _, code = str(secid).partition('.')
        if prefix not in (('116',) if meta['market']=='HK' else ('105', '106', '107')) or code.upper() != expected:
            raise ValueError('东方财富证券标识与市场或代码不匹配')
        return secid
    return resolve_eastmoney_security(meta['market'], meta['symbol'], meta['code'])['eastmoney_secid']


def eastmoney_quote(symbol):
    secid = eastmoney_secid({'market': 'CN', 'provider_symbol': symbol})
    url = EASTMONEY_QUOTE + '?' + urllib.parse.urlencode({'secid': secid, 'fltt': 2, 'invt': 2,
        'fields': 'f13,f43,f44,f45,f46,f47,f48,f57,f58,f59,f60,f86,f168'})
    payload = json.loads(fetch(url))
    row = payload.get('data')
    if payload.get('rc') != 0 or not isinstance(row, dict) or row.get('f57') != symbol[2:]:
        raise ValueError('东方财富未返回同一 A股证券的报价')
    if row.get('f13') is not None and str(row['f13']) != secid.split('.')[0]:
        raise ValueError('东方财富报价市场身份不匹配')
    instant = public_time(row.get('f86'))
    price = number(row.get('f43'))
    if instant is None or price is None or price <= 0:
        raise ValueError('东方财富报价缺少有效价格或行情时间')
    volume = number(row.get('f47'))
    # fltt=2 already returns decimal prices. CN volume is reported in lots of 100 shares/units.
    return {'code': symbol[2:], 'name': row.get('f58'), 'price': price, 'open': number(row.get('f46')),
            'high': number(row.get('f44')), 'low': number(row.get('f45')), 'volume': volume*100 if volume is not None else None,
            'amount': number(row.get('f48')), 'previous_close': number(row.get('f60')), 'turnover': number(row.get('f168')),
            'timestamp': instant.isoformat(), 'date': instant.date().isoformat(), 'source': '东方财富行情',
            'volume_basis': '手×100股/份', 'qualified_code': symbol.upper()}


def load_eastmoney_quotes(symbols, failures):
    quotes = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {pool.submit(eastmoney_quote, symbol): symbol for symbol in symbols}
        for future in concurrent.futures.as_completed(jobs):
            symbol = jobs[future]
            try:
                quotes[symbol] = future.result()
            except QUOTE_READ_ERRORS as exc:
                failures.append(symbol + '：' + str(exc)[:130])
    return quotes


def eastmoney_daily(secid, timezone, *, cn=False, close_only=False):
    url = EASTMONEY_KLINE + '?' + urllib.parse.urlencode({'secid': secid, 'klt': 101, 'fqt': 0,
        'lmt': 640, 'end': dt.datetime.now(TZ).strftime('%Y%m%d'), 'fields1': 'f1,f2,f3,f4,f5,f6',
        'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61'})
    payload = json.loads(fetch(url))
    data = payload.get('data')
    prefix, _, code = secid.partition('.')
    if (payload.get('rc') != 0 or not isinstance(data, dict) or str(data.get('code', '')).upper() != code.upper()
            or str(data.get('market')) != prefix or not isinstance(data.get('klines'), list)):
        raise ValueError('东方财富未返回同一市场标的的日线')
    today, rows = quote_day(dt.datetime.now(dt.timezone.utc), timezone), {}
    for line in data['klines']:
        if not isinstance(line, str):
            continue
        cells = line.split(',')
        try:
            day = dt.date.fromisoformat(cells[0])
            o, c, h, l, v = map(number, cells[1:6])
        except (ValueError, IndexError, TypeError):
            continue
        if None in (o, c, h, l) or (v is None and not close_only) or day>today or min(o,c)<=0 or not 0<l<=min(o,c) or h<max(o,c) or (v is not None and v<0):
            continue
        volume = v*100 if cn and v is not None else v
        amount = number(cells[6]) if len(cells)>6 else None
        rows[day] = {'date': day.isoformat(), 'open': o, 'high': h, 'low': l, 'close': c,
                     'vol': volume, 'intradayAverage': intraday_average(amount, volume, l, h),
                     'netFlow': None, 'completed': day<today}
    if not rows:
        raise ValueError('东方财富未返回经过校验的 OHLCV 日线')
    return [rows[day] for day in sorted(rows)], url


def eastmoney_cn_daily(symbol):
    rows, url = eastmoney_daily(eastmoney_secid({'market': 'CN', 'provider_symbol': symbol}), 'Asia/Shanghai', cn=True)
    return rows, url, 'none', '股/份'


def load_eastmoney_stock(meta):
    timezone = 'Asia/Hong_Kong' if meta['market']=='HK' else 'America/New_York'
    rows, url = eastmoney_daily(eastmoney_secid(meta), timezone)
    record = daily_stock_record(meta, rows, url, timezone, '东方财富', '东方财富日线（未复权）', 'none',
                                '东方财富交易所当地日频价格；当日日线未确认，成交量保留供应商原始单位。')
    record['volume_unit'] = '供应商原始单位（仅计算量比）'
    return record


def load_eastmoney_global(asset):
    symbol, name, ticker, _, kind, _ = asset
    if symbol.startswith('us') and kind == 'equity':
        meta = {'market': 'US', 'symbol': ticker, 'code': 'US.'+ticker}
        secid, timezone = eastmoney_secid(meta), 'America/New_York'
    else:
        aliases = {
            'A50': ('富时中国A50', '富时中国A50指数'), 'CNH': ('美元兑离岸人民币', '美元/离岸人民币'),
            'DXY': ('美元指数',), 'DJI': ('道琼斯工业指数', '道琼斯工业平均指数'),
            'IXIC': ('纳斯达克综合指数', '纳斯达克综指'), 'SOX': ('费城半导体指数',),
            'N225': ('日经225', '日经225指数'), 'KOSPI': ('韩国综合指数',),
            'hkHSTECH': ('恒生科技', '恒生科技指数'), 'usVIX': ('VIX波动率指数', '恐慌指数'),
        }
        if symbol not in aliases:
            return unsupported_quote('东方财富暂无该品种已核验的同一价格口径映射')
        candidates = []
        for row in eastmoney_search_rows('USDCNH' if symbol=='CNH' else aliases[symbol][0]):
            if not isinstance(row, dict) or row.get('Name') not in aliases[symbol]:
                continue
            if symbol=='CNH':
                valid = row.get('Classify')=='FOREX' and row.get('Code')=='USDCNH'
            else:
                valid = row.get('SecurityTypeName')=='指数' and row.get('Classify') in ('UniversalIndex', 'Index')
            secid = str(row.get('QuoteID') or '')
            if valid and re.fullmatch(r'\d{1,3}\.[A-Za-z0-9.-]{1,20}', secid):
                candidates.append(secid)
        if len(set(candidates)) != 1:
            return unsupported_quote('东方财富未唯一核验同一标的，拒绝使用 ETF、期货、其他指数或反向汇率替代')
        secid = candidates[0]
        timezone = {'CNH':'Asia/Shanghai','A50':'Asia/Shanghai','N225':'Asia/Tokyo',
                    'KOSPI':'Asia/Seoul','hkHSTECH':'Asia/Hong_Kong'}.get(symbol,'America/New_York')
    daily, url = eastmoney_daily(secid, timezone, close_only=True)
    return {'history':[{'date':row['date'],'close':row['close']} for row in daily], 'timestamp':daily[-1]['date'],
            'timezone':timezone, 'provisional':not daily[-1]['completed']}, url


def load_futu_cn_quotes(symbols, failures):
    quotes = {}
    for start in range(0, len(symbols), 20):
        batch = symbols[start:start+20]
        try:
            data = futu_json(FUTU_API+'/snapshot', data={'code_list': [s[:2].upper()+'.'+s[2:] for s in batch]}).get('data') or {}
        except QuoteUnavailable:
            raise
        except QUOTE_READ_ERRORS as exc:
            failures.append(str(exc)[:140])
            continue
        for row in data.get('snapshot_list') or []:
            if not isinstance(row, dict):
                continue
            ticker = str(row.get('code', ''))
            symbol = ticker.replace('.', '').lower()
            if symbol not in batch:
                continue
            stamp = row.get('update_time') or row.get('update_timestamp')
            if isinstance(stamp,str) and len(stamp)<16 and not re.fullmatch(r'\d{10,13}',stamp):
                continue
            instant = public_time(stamp)
            price = number(row.get('last_price'))
            if instant is None or price is None or price<=0:
                continue
            volume = number(row.get('volume'))
            precision = row.get('volume_precision', data.get('volume_precision', 0))
            volume = volume/10**precision if volume is not None and type(precision) is int and 0<=precision<=12 else None
            quotes[symbol] = {'code': symbol[2:], 'name': row.get('sc_name') or row.get('name'), 'price': price,
                              'open': number(row.get('open_price')), 'high': number(row.get('high_price')), 'low': number(row.get('low_price')),
                              'volume': volume, 'amount': number(row.get('turnover')), 'previous_close': number(row.get('prev_close_price')),
                              'turnover': number(row.get('turnover_rate')), 'timestamp': instant.isoformat(), 'date': instant.date().isoformat(),
                              'source': '富途行情', 'volume_basis': '股/份', 'qualified_code': ticker}
    return quotes


def futu_cn_daily(symbol):
    rows, url = futu_daily(symbol[:2].upper()+'.'+symbol[2:], 'Asia/Shanghai', adjusted=False)
    return rows, url, 'none', '股/份'


def is_cn_etf(symbol, meta=None):
    # Include on-exchange fund families so new ETF codes inherit the same policy.
    return (meta or {}).get('type') == 'etf' or symbol.startswith(('sh5', 'sz15', 'sz16'))


def load_cn_quotes(symbols, *, issues=None, minimum=None, require_bar=False):
    sources = quote_routes('CN', {
        '腾讯': lambda pending, _: parse_quotes(fetch(QUOTE + ','.join(pending))),
        '东方财富': load_eastmoney_quotes, '平安证券': load_pingan_quotes, '同花顺 iFinD': load_ifind_quotes,
        '富途': load_futu_cn_quotes,
        '新浪': lambda pending, _: parse_sina_quotes(fetch(SINA_QUOTE + ','.join(pending))),
    })
    return load_cn_quote_group(symbols, [(quote_source_label(p, '报价'), load) for p, load in sources],
                               issues=issues, minimum=minimum, require_bar=require_bar)


def load_cn_quote_group(symbols, sources, *, issues=None, minimum=None, require_bar=False):
    remaining = dict.fromkeys(symbols)
    minimum = minimum or {}
    quotes, errors, price_only = {}, {}, {}
    for name, load in sources:
        if not remaining:
            break
        started = time.monotonic()
        requested = len(remaining)
        failures = []
        unavailable = False
        invalid_identity = invalid_time = 0
        try:
            result = load(list(remaining), failures)
            for symbol in list(remaining):
                quote = result.get(symbol)
                floor = minimum.get(symbol, {})
                stamp = quote.get('timestamp', '') if quote else ''
                if not quote:
                    continue
                quote = canonical_quote_name(quote, floor.get('name'))
                if (quote.get('code') != symbol[2:] or not quote.get('name')
                        or floor.get('name') and quote['name'] != floor['name']):
                    invalid_identity += 1
                    continue
                if not stamp or stamp < (floor.get('timestamp') or '') or stamp > now():
                    invalid_time += 1
                    continue
                if require_bar and quote_bar_error(quote):
                    if stamp >= price_only.get(symbol, {}).get('timestamp', ''):
                        price_only[symbol] = quote
                    continue
                quotes[symbol] = quote
                remaining.pop(symbol)
            if remaining:
                missing = '、'.join(list(remaining)[:10])
                kind = '完整累计 OHLC/成交量' if require_bar else '有效报价'
                failures.append(f'{len(remaining)} 个标的缺少{kind}（{missing}）')
            if invalid_identity:
                failures.append(f'{invalid_identity} 个标的证券身份不匹配')
            if invalid_time:
                failures.append(f'{invalid_time} 个标的报价时间缺失、过旧或晚于当前时间')
        except QUOTE_READ_ERRORS as exc:
            failures.append(str(exc)[:165])
            unavailable = isinstance(exc, QuoteUnavailable)
        accepted = requested - len(remaining)
        status = 'skipped' if unavailable else 'partial' if accepted and failures else 'ok' if accepted else 'failed'
        trace_quote(name, status, f'有效标的 {accepted}/{requested}' + ('；' + '；'.join(failures) if failures else ''),
                    elapsed=round((time.monotonic()-started)*1000))
        if failures:
            errors[name] = '；'.join(failures)
    if issues is not None:
        issues.update(errors)
    quotes.update({s: price_only[s] for s in remaining if s in price_only})
    if not quotes and remaining:
        raise ConnectionError('；'.join(f'{name}：{error}' for name, error in errors.items()))
    return quotes


def parse_sina(raw):
    text = raw.decode('utf-8')
    match = re.search(r'=\s*\((\[.*\])\)\s*;?\s*$', text, re.S)
    if not match:
        raise ValueError('新浪未返回日线数组')
    rows = json.loads(match.group(1))
    if not rows:
        raise ValueError('新浪日线为空')
    return [{'date': r['day'][:10], **{k: float(r[k]) for k in ['open', 'high', 'low', 'close']},
             'vol': float(r['volume']), 'netFlow': None} for r in rows]


def parse_tencent(raw, symbol):
    record = json.loads(raw)['data'][symbol]
    # Request raw day explicitly. Never label fallback day data as qfq.
    rows = record.get('day')
    if not rows:
        raise ValueError('腾讯未返回未复权day数据')
    return [{'date': r[0], 'open': float(r[1]), 'close': float(r[2]),
             'high': float(r[3]), 'low': float(r[4]), 'vol': float(r[5]),
             'intradayAverage': intraday_average(r[6] if len(r)>6 else None, r[5], r[4], r[3]),
             'netFlow': None}
            for r in rows]


def clean_bars(rows, listed, quote):
    output, skipped = [], 0
    current = dt.datetime.now(TZ)
    quote_time = dt.datetime.fromisoformat(quote['timestamp'])
    for row in rows:
        day = dt.date.fromisoformat(row['date']).isoformat()
        if day > quote['date'] or (listed and day < listed):
            skipped += 1
            continue
        values = [row[k] for k in ['open', 'high', 'low', 'close', 'vol']]
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in values):
            raise ValueError('存在非有限OHLC或成交量')
        if min(values[:4]) <= 0:
            skipped += 1  # Known zero-filled prelisting provider placeholders.
            continue
        if row['vol'] < 0 or row['low'] > min(row['open'], row['close']) or row['high'] < max(row['open'], row['close']):
            raise ValueError('OHLC/成交量关系无效')
        row = dict(row)
        row['completed'] = day < quote['date'] or (quote_time.hour >= 15 and current >= quote_time)
        row['observed_at'] = quote['timestamp'] if day == quote['date'] else now()
        output.append(row)
    output.sort(key=lambda r: r['date'])
    if len({r['date'] for r in output}) != len(output):
        raise ValueError('日线日期重复')
    if not output:
        raise ValueError('没有经过校验的收盘日线')
    return output, skipped


def enrich_intraday_averages(symbol, bars, adjustment, primary=None):
    """Fill a signal-day average from independently verified A-share daily turnover.

    Price history keeps its original provider.  Only the derived average is merged,
    date by date, after the candidate close and average agree with the target bar.
    """
    if len(bars) < 61:
        return bars, {}, []
    loaders = [
        ('东方财富', lambda: eastmoney_cn_daily(symbol)),
        ('同花顺 iFinD', lambda: ifind_daily(symbol)),
        ('平安证券', lambda: pingan_daily(symbol)),
    ]
    seeds = {}
    if primary:
        primary_name, primary_rows, primary_adjustment = primary
        seeds[primary_name] = (primary_rows, '', primary_adjustment, '股/份')
    errors, used = [], {}
    targets = {row['date']: row for row in bars}
    for provider, loader in loaders:
        if provider != '东方财富' and all(row.get('intradayAverageSource') in
                                          ('东方财富', '同花顺 iFinD', '平安证券') for row in targets.values()):
            break
        started = time.monotonic()
        try:
            rows, _, candidate_adjustment, _ = seeds.get(provider) or loader()
            by_date = {row.get('date'): row for row in rows if isinstance(row, dict)}
            accepted = 0
            for day, target in targets.items():
                candidate = by_date.get(day)
                if not candidate:
                    continue
                average = number(candidate.get('intradayAverage'))
                close = number(candidate.get('close'))
                if (average is None or close is None or not target['low'] * .999 <= average <= target['high'] * 1.001
                        or abs(close / target['close'] - 1) > .005):
                    continue
                # The provider priority is the loop order, so an earlier accepted
                # value is never replaced by a lower-priority source.
                if target.get('intradayAverageSource') in used:
                    continue
                target['intradayAverage'] = average
                target['intradayAverageSource'] = provider
                used[provider] = used.get(provider, 0) + 1
                accepted += 1
            trace_quote(provider + '分时均价', 'ok' if accepted else 'partial',
                        f'逐日核验并补齐 {accepted} 根；复权口径 {candidate_adjustment}',
                        elapsed=round((time.monotonic()-started)*1000))
        except Exception as exc:
            errors.append(provider + ': ' + str(exc)[:160])
            trace_quote(provider + '分时均价', 'skipped' if isinstance(exc, QuoteUnavailable) else 'failed', str(exc),
                        elapsed=round((time.monotonic()-started)*1000))
    for target in bars:
        if number(target.get('intradayAverage')) is not None and not target.get('intradayAverageSource'):
            target['intradayAverageSource'] = '原日线来源'
            used['原日线来源'] = used.get('原日线来源', 0) + 1
    return bars, used, errors


def load_asset(asset, quotes, previous=None):
    code, expected, listed = asset
    symbol = SYMBOLS[code]
    quote = quotes.get(symbol)
    if not quote or quote['code'] != code or quote['name'] != expected:
        raise ValueError('行情名称或代码未通过核验，停止该标的取数')
    errors = []
    def public_daily(provider):
        url = (SINA + '?' + urllib.parse.urlencode({'symbol': symbol, 'scale': 240, 'ma': 'no', 'datalen': 640})
               if provider == '新浪日线' else TENCENT + '?' + urllib.parse.urlencode({'param': symbol + ',day,,,640,'}))
        raw = fetch(url)
        rows = parse_sina(raw) if provider == '新浪日线' else parse_tencent(raw, symbol)
        return rows, url, 'none', '股/份' if provider == '新浪日线' else '供应商原始单位（仅计算量比）'
    sources = [(quote_source_label(p, '日线'), load) for p, load in quote_routes('CN', {
        '腾讯': lambda: public_daily('腾讯日线'), '东方财富': lambda: eastmoney_cn_daily(symbol),
        '平安证券': lambda: pingan_daily(symbol), '同花顺 iFinD': lambda: ifind_daily(symbol),
        '富途': lambda: futu_cn_daily(symbol), '新浪': lambda: public_daily('新浪日线'),
    })]
    for provider, load in sources:
        started = time.monotonic()
        try:
            rows, url, adjustment, unit = load()
            bars, skipped = clean_bars(rows, listed, quote)
            if (previous or {}).get('as_of', '') > bars[-1]['date']:
                raise ValueError('新日线早于缓存日期')
            required = min(640, len((previous or {}).get('bars', [])))
            if len(bars) < required:
                raise ValueError(f'仅返回 {len(bars)} 根日线，少于已有研究样本所需 {required} 根，继续下一来源')
            primary_average_provider = {'东方财富日线': '东方财富', '同花顺 iFinD日线': '同花顺 iFinD',
                                        '平安证券日线': '平安证券'}.get(provider)
            bars, average_sources, average_errors = enrich_intraday_averages(
                symbol, bars, adjustment,
                (primary_average_provider, bars, adjustment) if primary_average_provider else None)
            # Tencent native K-line volume has board-specific units. Keep them explicit;
            # only ratios use this field. No absolute share-volume calculations are exposed.
            quote_source = quote.get('source', '腾讯公开行情')
            basis = '前复权' if adjustment == 'qfq' else '未复权'
            trace_quote(provider, 'ok', f'{len(bars)} 根有效日线，最新 {bars[-1]["date"]}',
                        elapsed=round((time.monotonic()-started)*1000))
            return code, {'source': f'{provider}（{basis}）+ {quote_source}名称核验', 'as_of': bars[-1]['date'],
                          'adjustment': adjustment, 'completed': bars[-1]['completed'], 'bars': bars,
                          'fundamentals': None, 'fetched_at': now(), 'latest_quote': quote,
                          'volume_unit': unit, 'provider_url': url, 'skipped_rows': skipped,
                          'history_checked_at': now(), 'history_provider': provider.removesuffix('日线').strip(),
                          'fallback_errors': errors, 'intraday_average_sources': average_sources,
                          'intraday_average_errors': average_errors,
                          'intraday_average_coverage': sum(1 for row in bars if number(row.get('intradayAverage')) is not None)}
        except Exception as exc:
            errors.append(provider + ': ' + str(exc)[:160])
            trace_quote(provider, 'skipped' if isinstance(exc, QuoteUnavailable) else 'failed', str(exc),
                        elapsed=round((time.monotonic()-started)*1000))
    raise ValueError('；'.join(errors))


def quote_bar_error(quote):
    stamp = dt.datetime.fromisoformat(quote['timestamp'])
    if stamp.time() < dt.time(9, 30) and not all((quote.get(k) or 0) > 0 for k in ('open', 'high', 'low')):
        return '开盘前尚未形成有效日K，未采用竞价指示价'
    keys = ['open', 'high', 'low', 'price', 'volume']
    if not all(isinstance(quote.get(k), (int, float)) and math.isfinite(quote[k]) for k in keys):
        return '最新报价缺少完整OHLC/累计量'
    if min(quote[k] for k in keys[:4]) <= 0 or quote['volume'] < 0 or quote['low'] > min(quote['open'], quote['price']) or quote['high'] < max(quote['open'], quote['price']):
        return '最新报价OHLC不一致'
    return None


def patch_quote(record, quote):
    """Apply the current cumulative OHLC only after history has been refreshed."""
    issue = quote_bar_error(quote)
    if issue:
        raise ValueError(quote.get('source', '报价源') + '：' + issue)
    stamp = dt.datetime.fromisoformat(quote['timestamp'])
    initial = record['latest_quote']
    if (quote['code'], quote.get('name')) != (initial['code'], initial['name']):
        raise ValueError('二次报价名称或代码未通过核验')
    if quote['date'] < record['bars'][-1]['date'] or quote['timestamp'] < initial.get('timestamp', ''):
        raise ValueError('二次报价早于已取得的行情')
    completed = stamp.hour >= 15 and dt.datetime.now(TZ) >= stamp
    live = {'date': quote['date'], 'open': quote['open'], 'high': quote['high'], 'low': quote['low'],
            'close': quote['price'], 'vol': quote['volume'],
            'intradayAverage': intraday_average(quote.get('amount'), quote.get('volume'), quote.get('low'), quote.get('high')),
            'intradayAverageSource': quote.get('source', '实时累计报价'),
            'netFlow': None, 'completed': completed,
            'observed_at': quote['timestamp'], 'bar_source': quote.get('source', '腾讯公开行情') + '累计报价组装日K'}
    # Only combine homogeneous share/lot units; Sina uses shares. Tencent fallback
    # K-lines on the main board use lots, whereas STAR-board bars already use shares.
    if record['volume_unit'] != '股/份':
        factor = 1 if quote['code'].startswith(('688', '689')) else 100
        for b in record['bars']:
            b['vol'] *= factor
        record['volume_unit'] = '股/份'
    record['bars'] = [b for b in record['bars'] if b['date'] != live['date']] + [live]
    record.update(as_of=live['date'], completed=completed, latest_quote=quote, fetched_at=now(),
                  closed_as_of=max((b['date'] for b in record['bars'] if b.get('completed')), default=None))


def retain_valid_history(record, reason, quote=None):
    last = record['bars'][-1]
    record['live_error'] = str(reason)[:200]
    record['latest_quote'] = {'code': record['latest_quote']['code'], 'name': record['latest_quote']['name'],
                              'price': last['close'], 'date': last['date'], 'timestamp': last['date'],
                              'source': '最新有效历史日线；实时补丁未采用', 'turnover': None}
    if (quote and quote.get('source') == '同花顺 iFinD Level 1' and quote.get('date', '') >= last['date']
            and (quote['code'], quote['name']) == (record['latest_quote']['code'], record['latest_quote']['name'])):
        record['latest_quote'] = {**quote, 'quote_only': True}
    record['closed_as_of'] = max((b['date'] for b in record['bars'] if b.get('completed')), default=None)


def verify_previous(record, previous, target):
    if previous and any(previous.get(k) != record.get(k) for k in ('history_provider', 'adjustment', 'volume_unit')):
        previous = None
    fresh = next((b for b in record['bars'] if b['date'] == target), None)
    old = next((b for b in (previous or {}).get('bars', []) if b['date'] == target), None)
    changed = bool(fresh and old and any(fresh[k] != old[k] for k in ['open', 'high', 'low', 'close', 'vol']))
    status = 'missing' if not fresh else 'repaired' if changed or (old and old.get('completed') is False) else 'verified'
    record['previous_close_check'] = {'date': target, 'status': status, 'checked_at': record['history_checked_at'],
                                      'source': record['source'], 'changed': changed,
                                      'old_close': old.get('close') if old else None,
                                      'new_close': fresh.get('close') if fresh else None}
    if fresh:
        fresh['completed'] = True
        fresh['finality_basis'] = '本次重新获取历史日线；已越过该交易日'


def json_get(url):
    return json.loads(fetch(url).decode('utf-8'))


def report_rows(code, name, count=16):
    base = 'https://datacenter.eastmoney.com/securities/api/data/v1/get' if name == 'RPT_F10_FINANCE_MAINFINADATA' else 'https://datacenter-web.eastmoney.com/api/data/v1/get'
    url = base + '?' + urllib.parse.urlencode({'reportName': name, 'columns': 'ALL',
          'filter': '(SECURITY_CODE="' + code + '")', 'pageSize': count, 'sortColumns': 'REPORT_DATE', 'sortTypes': -1})
    data = json_get(url)
    rows = (data.get('result') or {}).get('data') or []
    today = dt.datetime.now(TZ).date().isoformat()
    valid = [r for r in rows if r.get('SECURITY_CODE') == code and r.get('NOTICE_DATE') and r['NOTICE_DATE'][:10] <= today and r['REPORT_DATE'][:10] <= today]
    if not valid:
        raise ValueError(name + '未返回已公开报告')
    return valid, url


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def intraday_average(amount, volume, low, high):
    """Calculate a session VWAP only when the provider's volume unit can be verified."""
    amount, volume, low, high = map(number, (amount, volume, low, high))
    if None in (amount, volume, low, high) or amount <= 0 or volume <= 0:
        return None
    for unit in (1, 100):
        value = amount / (volume * unit)
        if low * .999 <= value <= high * 1.001:
            return value
    return None


def ratio(a, b):
    a, b = number(a), number(b)
    return a / b if a is not None and b is not None and b != 0 else None


def ttm(rows, key, period):
    by_date = {r['REPORT_DATE'][:10]: r for r in rows}
    latest = by_date.get(period, {})
    if period.endswith('12-31'):
        return number(latest.get(key))
    year = int(period[:4])
    values = [number(latest.get(key)), number(by_date.get(str(year - 1) + '-12-31', {}).get(key)),
              number(by_date.get(str(year - 1) + period[4:], {}).get(key))]
    return values[0] + values[1] - values[2] if all(v is not None for v in values) else None


def load_financials(code, expected, quote):
    rows, url = report_rows(code, 'RPT_F10_FINANCE_MAINFINADATA')
    r = rows[0]
    if r.get('SECURITY_NAME_ABBR') != expected or r.get('CURRENCY') != 'CNY':
        raise ValueError('财务主体名称/人民币口径未通过核验')
    period = r['REPORT_DATE'][:10]
    f = {'source': '东方财富财务指标（公司披露汇编）', 'source_url': url, 'period': period,
         'notice_date': r['NOTICE_DATE'][:10], 'currency': 'CNY', 'fetched_at': now(),
         'revenue': number(r.get('TOTALOPERATEREVE')), 'profit': number(r.get('PARENTNETPROFIT')),
         'deductProfit': number(r.get('KCFJCXSYJLR')), 'revenueGrowth': number(r.get('TOTALOPERATEREVETZ')),
         'profitGrowth': number(r.get('PARENTNETPROFITTZ')), 'roe': number(r.get('ROEJQ')),
         'roic': number(r.get('ROIC')), 'grossMargin': number(r.get('XSMLL')), 'netMargin': number(r.get('XSJLL')),
         'operatingCash': number(r.get('NETCASH_OPERATE_PK')), 'debtRatio': number(r.get('ZCFZL')),
         'debt': ratio(r.get('INTEREST_DEBT_RATIO'), 100), 'assets': number(r.get('TOTAL_ASSETS_PK')),
         'inventoryDays': number(r.get('CHZZTS')), 'receivableDays': number(r.get('YSZKZZTS')),
         'currentRatio': number(r.get('LD')), 'rdCapitalization': number(r.get('RCAPITAL_RATIO')),
         'shares': number(r.get('TOTAL_SHARE')), 'floatShares': number(r.get('A_FREE_SHARE')), 'bps': number(r.get('BPS')),
         'sbcRevenue': None, 'conceptRevenue': None, 'epsRevision': None, 'forwardRevenue': None}
    f['cashRatio'] = ratio(f['operatingCash'], f['profit']) if (f['profit'] or 0) > 0 else None
    f['profitTTM'] = ttm(rows, 'PARENTNETPROFIT', period)
    f['revenueTTM'] = ttm(rows, 'TOTALOPERATEREVE', period)
    cap = quote['price'] * f['shares'] if f['shares'] else None
    f.update(marketCap=ratio(cap, 1e8), pe=ratio(cap, f['profitTTM']) if (f['profitTTM'] or 0) > 0 else None,
             pb=ratio(quote['price'], f['bps']) if (f['bps'] or 0) > 0 else None,
             ps=ratio(cap, f['revenueTTM']) if (f['revenueTTM'] or 0) > 0 else None,
             valuation_date=quote['timestamp'], valuation_basis='最新报价×最近披露总股本；PB=报价/BPS；PE/PS按TTM重建')
    year = int(period[:4])
    annual = {v['REPORT_DATE'][:10]: v for v in rows if v['REPORT_DATE'][5:10] == '12-31'}
    end = str(year - 1) + '-12-31'
    begin = str(year - 4) + '-12-31'
    for key, out in [('TOTALOPERATEREVE', 'revenueCagr'), ('PARENTNETPROFIT', 'profitCagr')]:
        a, b = annual.get(begin, {}).get(key), annual.get(end, {}).get(key)
        f[out] = ((b / a) ** (1 / 3) - 1) * 100 if number(a) is not None and number(b) is not None and a > 0 and b > 0 else None
    a, b = annual.get(begin, {}).get('XSJLL'), annual.get(end, {}).get('XSJLL')
    f['marginDelta'] = b - a if number(a) is not None and number(b) is not None else None
    growths = [v['PARENTNETPROFITTZ'] / 100 for v in annual.values() if number(v.get('PARENTNETPROFITTZ')) is not None]
    f['epsStd'] = (sum((g - sum(growths) / len(growths)) ** 2 for g in growths) / len(growths)) ** .5 if len(growths) >= 3 else None
    # Parent-profit growth dispersion is distinct from EPS growth dispersion.
    # Keep the exact model field unavailable rather than substitute another metric.
    f['profitGrowthStd'] = f.pop('epsStd')
    annual_eps = sorted((k, v.get('EPSJB')) for k, v in annual.items() if number(v.get('EPSJB')) is not None)
    eps_growths = [b[1] / a[1] - 1 for a, b in zip(annual_eps, annual_eps[1:]) if a[1] > 0 and b[1] > 0 and int(b[0][:4]) - int(a[0][:4]) == 1]
    f['epsStd'] = (sum((g - sum(eps_growths) / len(eps_growths)) ** 2 for g in eps_growths) / len(eps_growths)) ** .5 if len(eps_growths) >= 3 else None
    history = [{k: v.get(k) for k in ['REPORT_DATE', 'NOTICE_DATE', 'TOTALOPERATEREVE', 'PARENTNETPROFIT',
                'TOTALOPERATEREVETZ', 'PARENTNETPROFITTZ', 'ROEJQ', 'XSMLL', 'NETCASH_OPERATE_PK', 'ZCFZL']}
               for v in rows[:12]]
    try:
        cash, cash_url = report_rows(code, 'RPT_DMSK_FN_CASHFLOW')
        match = next((v for v in cash if v['REPORT_DATE'][:10] == period), None)
        capex = number(match.get('CONSTRUCT_LONG_ASSET')) if match else None
        f['capex'] = capex
        f['freeCashFlow'] = f['operatingCash'] - capex if f['operatingCash'] is not None and capex is not None else None
        ocf_ttm, capex_ttm = ttm(cash, 'NETCASH_OPERATE', period), ttm(cash, 'CONSTRUCT_LONG_ASSET', period)
        f['freeCashFlowTTM'] = ocf_ttm - capex_ttm if ocf_ttm is not None and capex_ttm is not None else None
        f['cash_source_url'] = cash_url
    except Exception as exc:
        f['cash_error'] = str(exc)[:160]
    return f, history


def load_announcements(code):
    url = 'https://np-anotice-stock.eastmoney.com/api/security/ann?' + urllib.parse.urlencode({
        'sr': -1, 'page_size': 8, 'page_index': 1, 'ann_type': 'F' if code.startswith(('5', '15')) else 'A', 'stock_list': code})
    data = json_get(url)
    output = []
    for r in (data.get('data') or {}).get('list', []):
        if not any(c.get('stock_code') == code for c in r.get('codes', [])):
            continue
        day = r.get('notice_date', '')[:10]
        if day > dt.datetime.now(TZ).date().isoformat():
            continue
        output.append({'date': day, 'title': r['title'], 'categories': [v.get('column_name') for v in r.get('columns', [])],
                       'url': 'https://data.eastmoney.com/notices/detail/' + code + '/' + r['art_code'] + '.html',
                       'source': '公司公告（东方财富索引）'})
    return output


def load_flows(code):
    symbol = SYMBOLS[code]
    url = 'https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_qsfx_lscjfb?' + urllib.parse.urlencode({
        'page': 1, 'num': 170, 'sort': 'opendate', 'asc': 0, 'daima': symbol})
    rows = json_get(url)
    if not isinstance(rows, list):
        raise ValueError('新浪资金流未返回数组')
    output = []
    for r in rows:
        if not r.get('opendate'):
            continue
        jumbo, large = number(r.get('r0_net')), number(r.get('r1_net'))
        output.append({'date': r['opendate'][:10], 'netFlow': jumbo + large if jumbo is not None and large is not None else None,
                       'totalNetFlow': number(r.get('netamount')), 'source': '新浪超大单+大单净额（交易分类，非机构身份）'})
    if not any(row['netFlow'] is not None and math.isfinite(row['netFlow']) for row in output):
        raise ValueError('新浪未返回有效的大单资金净额，保留已有资金历史')
    return output


MAIN_CAPITAL_FLOW_URL = 'https://stq.niuguwang.com/taoquant/CapitalFlows/Index?s=_test&version=6.9.5&packtype=1&night=0'


def load_main_capital_flow_direction():
    """Load the public market/main-flow snapshot without inventing missing rows."""
    payload = json_get(MAIN_CAPITAL_FLOW_URL)
    data = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ValueError('牛股王主力资金接口未返回 data 对象')
    today = data.get('todaylines') if isinstance(data.get('todaylines'), dict) else {}

    def pick(row, fields):
        if not isinstance(row, dict):
            return None
        return {key: row.get(key) for key in fields if row.get(key) is not None}

    lines = [pick(row, ('netinflow', 'shindex', 'time')) for row in today.get('lines', [])]
    daily = [pick(row, ('date', 'mainnetinflow', 'superlarge', 'large', 'middle', 'small'))
             for row in data.get('dailystatistics', [])]
    stocks = [pick(row, ('stockname', 'stockcode', 'netinflow', 'netinrate', 'periodupdownrate',
                         'nowv', 'innercode', 'market')) for row in data.get('stocks', [])]
    plates = [pick(row, ('platename', 'platecode', 'platetype', 'netinflow', 'netinrate',
                         'periodupdownrate', 'nowv', 'innercode', 'market')) for row in data.get('plates', [])]
    lines, daily, stocks, plates = ([row for row in rows if row] for rows in (lines, daily, stocks, plates))
    current = pick(today, ('netinflow', 'shprice', 'precloseprice')) or {}
    if not current and not daily and not stocks and not plates:
        raise ValueError('牛股王主力资金接口当前暂无数据')
    return {'method': 'main-capital-flow-direction-v1', 'source': '牛股王', 'source_url': MAIN_CAPITAL_FLOW_URL,
            'fetched_at': now(), 'as_of': str((daily[0] if daily else {}).get('date') or
                                              (lines[-1] if lines else {}).get('time') or '')[:19] or None,
            'market': current, 'intraday': lines[-120:], 'daily': daily[:30],
            'stocks': stocks, 'plates': plates,
            'coverage_note': '个股仅展示接口实际返回的榜单行；未出现不等于净流入为零。金额字段保留供应商原始单位。'}


def load_holdings(code):
    current = dt.datetime.now(TZ)
    url = 'https://fundf10.eastmoney.com/FundArchivesDatas.aspx?' + urllib.parse.urlencode({
        'type': 'jjcc', 'code': code, 'topline': 10, 'year': current.year, 'month': ((current.month - 1) // 3) * 3,
        'rt': .5})
    text = fetch(url).decode('utf-8')
    stamp = re.search(r'截止至：.*?(\d{4}-\d{2}-\d{2})', text)
    tbody = re.search(r'<tbody>(.*?)</tbody>', text, re.S)
    if not stamp or not tbody:
        raise ValueError('未返回可解析的ETF季报前十大持股')
    holdings = []
    for tr in re.findall(r'<tr>(.*?)</tr>', tbody.group(1), re.S):
        cells = [html.unescape(re.sub(r'<[^>]*>', '', td)).strip() for td in re.findall(r'<td[^>]*>(.*?)</td>', tr, re.S)]
        if len(cells) < 9 or not re.fullmatch(r'\d{6}', cells[1]):
            continue
        holdings.append({'code': cells[1], 'name': cells[2], 'weight': float(cells[6].replace('%', ''))})
    if not holdings:
        raise ValueError('ETF持仓列表为空')
    return {'period': stamp.group(1), 'holdings': holdings, 'top10_weight': sum(r['weight'] for r in holdings[:10]),
            'source': '基金季报（天天基金汇编）', 'url': url, 'fetched_at': now()}


def load_nav_history(code):
    url = 'https://fund.eastmoney.com/pingzhongdata/' + code + '.js?v=' + dt.datetime.now(TZ).strftime('%Y%m%d')
    text = fetch(url).decode('utf-8')
    match = re.search(r'var\s+Data_netWorthTrend\s*=\s*(\[.*?\]);', text, re.S)
    if not match:
        raise ValueError('基金净值数组不可用')
    rows = {dt.datetime.fromtimestamp(r['x'] / 1000, TZ).date().isoformat(): number(r['y'])
            for r in json.loads(match.group(1)) if (number(r.get('y')) or 0) > 0}
    if not rows:
        raise ValueError('基金净值为空')
    return rows, url


def load_nav(code):
    rows, url = load_nav_history(code)
    latest = max(rows)
    return {'date': latest, 'value': rows[latest], 'source': '天天基金历史单位净值', 'url': url, 'fetched_at': now()}


ETF_FLOW_SOURCE = '上交所清算后ETF份额变化 × 天天基金前一交易日单位净值（估算）'
ETF_FLOW_LIMIT = 60


def load_sse_etf_shares(day):
    url = 'https://query.sse.com.cn/commonQuery.do?' + urllib.parse.urlencode({
        'sqlId': 'COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L', 'STAT_DATE': day, 'isPagination': 'false'})
    data = json_get(url)
    rows = data.get('result') or (data.get('pageHelp') or {}).get('data') or []
    shares = {}
    for r in rows:
        code, value = r.get('SEC_CODE', ''), number(r.get('TOT_VOL'))
        if r.get('STAT_DATE') == day and re.fullmatch(r'5\d{5}', code) and value is not None and value >= 0:
            shares[code] = round(value * 10000)
    return shares


def estimate_etf_flow(dates, navs, shares):
    points = []
    for prev, day in zip(dates, dates[1:]):
        before, after, nav = shares.get(prev), shares.get(day), navs.get(prev)
        amount = round((after - before) * nav, 2) if before is not None and after is not None and nav is not None else None
        points.append({'date': day, 'previous_date': prev, 'shares': after, 'previous_shares': before,
                       'previous_nav': nav, 'netFlow': amount})
    return points


def refresh_etf_flows(records, previous, codes):
    """Fetch each exchange date once, then estimate each ETF on its own closed trading dates."""
    plans, wanted = {}, set()
    for code in codes:
        if not re.fullmatch(r'5\d{5}', code) or code not in records:
            continue
        record = records[code]
        old = previous.get(code, {}).get('etf_flow') or {}
        if old.get('rows'):
            record['etf_flow'] = old
        dates = sorted({b['date'] for b in record.get('bars', []) if b.get('completed') is True})[-(ETF_FLOW_LIMIT + 1):]
        if len(dates) < 2:
            continue
        cached = {}
        for row in old.get('rows', []):
            for date_key, value_key in [('date', 'shares'), ('previous_date', 'previous_shares')]:
                value = number(row.get(value_key))
                if row.get(date_key) and value is not None and value >= 0:
                    cached[row[date_key]] = value
        wanted.update(day for day in dates if day not in cached)
        wanted.update(dates[-2:])
        plans[code] = (dates, cached)
    if not plans:
        return

    def read_shares(day):
        try:
            return day, load_sse_etf_shares(day)
        except Exception:
            return day, {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        daily = dict(pool.map(read_shares, sorted(wanted, reverse=True)))
        nav_jobs = {code: pool.submit(load_nav_history, code) for code in plans}
        for code, (dates, cached) in plans.items():
            record = records[code]
            issues = record.setdefault('research_errors', {})
            try:
                navs, nav_url = nav_jobs[code].result()
                shares = {**cached, **{day: data[code] for day, data in daily.items() if code in data}}
                rows = estimate_etf_flow(dates, navs, shares)
                if not any(r['netFlow'] is not None for r in rows):
                    raise ValueError('份额与净值未能按相邻交易日对齐')
                record['etf_flow'] = {'source': ETF_FLOW_SOURCE, 'kind': 'share_nav_estimate', 'currency': 'CNY',
                                      'nav_url': nav_url, 'rows': rows}
                issues.pop('etf_flow', None)
            except Exception as exc:
                issues['etf_flow'] = str(exc)[:180]


# The score model lives in the browser; this layer preserves dated source evidence.
GLOBAL_ASSETS = [
    ('DXY', '美元指数', 'DX-Y.NYB', '点', 'macro', 6),
    ('CNH', '美元/离岸人民币', 'CNH=X', 'CNH/USD', 'macro', 5),
    ('US10Y', '10年期美债收益率', '^TNX', '%', 'yield', 4),
    ('DJI', '道琼斯工业指数', '^DJI', '点', 'equity', 2),
    ('IXIC', '纳斯达克综合指数', '^IXIC', '点', 'equity', 8),
    ('N225', '日经225指数', '^N225', '点', 'equity', 2),
    ('KOSPI', '韩国综合指数', '^KS11', '点', 'equity', 2),
    ('SOX', '费城半导体指数 · SOX', '^SOX', '点', 'equity', 12),
    ('usSOXX', 'iShares半导体ETF · SOXX', 'SOXX', 'USD', 'equity', 10),
    ('usQQQ', 'Invesco纳指100ETF · QQQ', 'QQQ', 'USD', 'equity', 14),
    ('hkHSTECH', '恒生科技指数', 'HSTECH.HK', '点', 'equity', 5),
    ('A50', '富时中国A50指数', 'XIN9.FGI', '点', 'equity', 3),
    ('GOLD', '黄金 · COMEX连续期货代理', 'GC=F', 'USD/盎司', 'metal', 2),
    ('SILVER', '白银 · COMEX连续期货代理', 'SI=F', 'USD/盎司', 'metal', 1),
    ('BTC', '比特币 / 美元', 'BTC-USD', 'USD', 'crypto', 4),
    ('usNVDA', '英伟达', 'NVDA', 'USD', 'equity', 0),
    ('usMU', '美光科技', 'MU', 'USD', 'equity', 0),
    ('usTSM', '台积电ADR', 'TSM', 'USD', 'equity', 0),
    ('usAVGO', '博通', 'AVGO', 'USD', 'equity', 0),
    ('usVIX', 'VIX波动率指数', '^VIX', '点', 'volatility', 0),
]


# Explicit provider symbols preserve the underlying instrument and quotation basis.
FUTU_EXTERNAL = {
    'hkHSTECH': ('HK.800700', 'Asia/Hong_Kong'), 'N225': ('JP.N225', 'Asia/Tokyo'),
    'BTC': ('CC.BTCUSD', 'UTC'), 'usVIX': ('US.VIX', 'America/New_York'),
    'DJI': ('US..DJI', 'America/New_York'), 'IXIC': ('US..IXIC', 'America/New_York'),
    'SOX': ('US..SOX', 'America/New_York'),
}
MASSIVE_EXTERNAL = {
    'SOX': 'I:SOX', 'BTC': 'X:BTCUSD', 'CNH': 'C:USDCNH',
    'DJI': 'I:DJI', 'IXIC': 'I:COMP', 'usVIX': 'I:VIX',
}
YAHOO_CHART_HOSTS = ('query1.finance.yahoo.com', 'query2.finance.yahoo.com')


def quote_day(instant, timezone):
    try:
        from zoneinfo import ZoneInfo
        return instant.astimezone(ZoneInfo(timezone)).date()
    except (ImportError, KeyError):
        fixed_hours = {'UTC': 0, 'Asia/Hong_Kong': 8, 'Asia/Shanghai': 8, 'Asia/Tokyo': 9, 'Asia/Seoul': 9}
        if timezone in fixed_hours:
            return instant.astimezone(dt.timezone(dt.timedelta(hours=fixed_hours[timezone]))).date()
        # Standalone Python on Windows may lack IANA data. The recent US window is post-2007.
        year = instant.astimezone(dt.timezone.utc).year
        march = dt.datetime(year, 3, 8, 7, tzinfo=dt.timezone.utc)
        november = dt.datetime(year, 11, 1, 6, tzinfo=dt.timezone.utc)
        start = march + dt.timedelta(days=(6 - march.weekday()) % 7)
        end = november + dt.timedelta(days=(6 - november.weekday()) % 7)
        return instant.astimezone(dt.timezone(dt.timedelta(hours=-4 if start <= instant < end else -5))).date()


def massive_daily(ticker, key=None, days=720, current=None):
    timezone = 'UTC' if ticker.startswith('X:') else 'America/New_York'
    current = current or dt.datetime.now(dt.timezone.utc)
    today = quote_day(current, timezone)
    start = today - dt.timedelta(days=days)
    url = f'{MASSIVE_API}/v2/aggs/ticker/{urllib.parse.quote(ticker, safe=":")}/range/1/day/{start}/{today}'
    url += '?adjusted=true&sort=asc&limit=5000'
    payload = massive_json(url, key)
    if payload.get('ticker') != ticker:
        raise ValueError('Massive 日线标的身份不匹配')
    rows = {}
    results = payload.get('results')
    for item in results if isinstance(results, list) else []:
        if not isinstance(item, dict) or type(item.get('t')) is not int:
            continue
        try:
            day = quote_day(dt.datetime.fromtimestamp(item['t'] / 1000, dt.timezone.utc), timezone)
        except (OverflowError, OSError, ValueError):
            continue
        prices = {field: number(item.get(key)) for field, key in (
            ('open', 'o'), ('high', 'h'), ('low', 'l'), ('close', 'c'))}
        if start <= day <= today and prices['close'] is not None and prices['close'] > 0:
            rows[day] = {'date': day.isoformat(), **prices, 'vol': number(item.get('v')),
                         'completed': day < today}
    if not rows:
        raise ValueError('Massive 未返回可核验的日线')
    return [rows[day] for day in sorted(rows)], url, timezone, payload['status'] == 'DELAYED'


def futu_daily(ticker, timezone, *, key=None, days=720, adjusted=True, current=None):
    current = current or dt.datetime.now(dt.timezone.utc)
    today = quote_day(current, timezone)
    start = today - dt.timedelta(days=days)
    endpoint = f'{FUTU_API}/{urllib.parse.quote(ticker, safe="")}/history-kline'
    query = {'start': start, 'end': today, 'ktype': 2, 'autype': int(adjusted), 'num': 370, 'extended_time': 0}
    cursor, rows = {}, {}
    for _ in range(2):
        response = futu_json(endpoint + '?' + urllib.parse.urlencode({**query, **cursor}), key)
        data = response.get('data') or {}
        items = data.get('kline_list')
        precision = data.get('volume_precision', 0)
        scale = 10**precision if type(precision) is int and 0 <= precision <= 12 else None
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or item.get('code', ticker) != ticker:
                continue
            try:
                date = str(item.get('date', ''))
                if re.fullmatch(r'\d{8}', date):
                    day = dt.date(int(date[:4]), int(date[4:6]), int(date[6:]))
                else:
                    instant = dt.datetime.fromtimestamp(int(item['time_key']) / 1000, dt.timezone.utc)
                    day = quote_day(instant, timezone)
            except (TypeError, ValueError, OverflowError, OSError, KeyError):
                continue
            prices = {field: number(item.get(field)) for field in ('open', 'high', 'low', 'close')}
            if start <= day <= today and prices['close'] is not None and prices['close'] > 0:
                volume = number(item.get('volume'))
                normalized_volume = volume / scale if scale and volume is not None else None
                rows[day] = {'date': day.isoformat(), **prices,
                             'vol': normalized_volume,
                             'intradayAverage': intraday_average(
                                 item.get('turnover') or item.get('turnover_value') or item.get('amount'),
                                 normalized_volume, prices['low'], prices['high']),
                             'completed': day < today}
        pagination = response.get('pagination') or {}
        if not pagination.get('has_more') or days <= 10:
            break
        page_token = pagination.get('next_page_token')
        next_time = data.get('next_time')
        if page_token:
            query.pop('end', None)
        cursor = {'page_token': page_token} if page_token else {'next_time': next_time}
        if not page_token and not next_time:
            break
    if not rows:
        raise ValueError('富途未返回可核验的日线')
    return [rows[day] for day in sorted(rows)], endpoint


def futu_test_quote(ticker, key):
    timezone = 'Asia/Hong_Kong' if ticker.startswith('HK.') else 'America/New_York'
    rows, _ = futu_daily(ticker, timezone, key=key, days=10)
    return {'price': rows[-1]['close'], 'timestamp': rows[-1]['date'], 'detail': '日线数据'}


def massive_test_quote(ticker, key):
    rows, _, _, delayed = massive_daily(ticker, key=key, days=10)
    return {'price': rows[-1]['close'], 'timestamp': rows[-1]['date'],
            'detail': '延迟数据' if delayed else '日线数据'}


def load_massive_global(ticker):
    rows, url, timezone, delayed = massive_daily(ticker)
    last = rows[-1]
    return {'history': [{'date': b['date'], 'close': b['close']} for b in rows],
            'timestamp': last['date'], 'timezone': timezone, 'provisional': not last['completed'],
            'delayed': delayed}, url


def read_yahoo_chart(ticker, query, parse, errors):
    failures = []
    for host in YAHOO_CHART_HOSTS:
        url = f'https://{host}/v8/finance/chart/{urllib.parse.quote(ticker, safe="")}?{query}'
        try:
            result = json.loads(fetch(url))['chart']['result'][0]
            if result['meta']['symbol'].upper() != ticker.upper():
                raise ValueError('标的身份不匹配')
            parsed = parse(result)
            errors.extend(failures)
            return parsed, url
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as exc:
            failures.append(f'{host.split(".")[0]}：{str(exc)[:130]}')
    raise ValueError('；'.join(failures))


def external_changes(history, kind):
    """N intervals require N+1 valid dated observations; yields use bp, not returns."""
    out = {}
    for n in (5, 20, 60, 250):
        if len(history) > n:
            a, b = history[-1]['close'], history[-n-1]['close']
            out[str(n)] = {'value': (a-b)*100 if kind == 'yield' else (a/b-1)*100,
                           'unit': 'bp' if kind == 'yield' else '%',
                           'start': history[-n-1]['date'], 'end': history[-1]['date']}
        else:
            out[str(n)] = {'value': None, 'unit': 'bp' if kind == 'yield' else '%',
                           'reason': '需要' + str(n+1) + '条有效日频观察值'}
    return out


def global_history(points, today):
    values = {}
    for date, raw in points:
        try:
            date = dt.date.fromisoformat(date).isoformat()
        except (TypeError, ValueError):
            continue
        close = number(raw)
        if close is not None and close > 0 and date <= today:
            values[date] = close
    history = [{'date': d, 'close': c} for d, c in sorted(values.items())][-756:]
    if not history:
        raise ValueError('缺少有效日线')
    return history


def parse_yahoo_global(result, kind):
    meta = result['meta']
    offset = dt.timezone(dt.timedelta(seconds=meta.get('gmtoffset', 0)))
    zone = market_timezone(meta) if meta.get('exchangeTimezoneName') else offset
    current = dt.datetime.now(zone)
    points = ((dt.datetime.fromtimestamp(stamp, zone).date().isoformat(), close)
              for stamp, close in zip(result.get('timestamp') or [], result['indicators']['quote'][0].get('close') or []))
    history = global_history(points, current.date().isoformat())
    last = history[-1]['date']
    stamp = meta.get('regularMarketTime')
    stamp = dt.datetime.fromtimestamp(stamp, zone) if stamp else None
    session = meta.get('currentTradingPeriod', {}).get('regular', {})
    return {'history': history, 'timestamp': stamp.isoformat() if stamp and stamp.date().isoformat() == last else last,
            'timezone': meta.get('exchangeTimezoneName'), 'provisional': last == current.date().isoformat()
            and (kind == 'crypto' or session.get('start', 1e20) <= current.timestamp() < session.get('end', 0))}


def load_futu_global(symbol, ticker, stock):
    mapping = (futu_exact_external(symbol) if symbol in ('A50', 'CNH') else
               ('US.' + ticker, 'America/New_York') if stock else FUTU_EXTERNAL.get(symbol))
    if mapping is None:
        return unsupported_quote('富途暂无可核验的同一标的代码')
    qualified, timezone = mapping
    rows, url = futu_daily(qualified, timezone, adjusted=stock)
    last = rows[-1]
    return {'history': [{'date': b['date'], 'close': b['close']} for b in rows],
            'timestamp': last['date'], 'timezone': timezone, 'provisional': not last['completed']}, url


def futu_exact_external(symbol):
    keyword = '富时中国A50指数' if symbol == 'A50' else 'USDCNH'
    response = futu_json(FUTU_API + '/search-quote?' + urllib.parse.urlencode({'keyword': keyword, 'page_size': 30}))
    matches = set()
    for row in (response.get('data') or {}).get('items') or []:
        code = row.get('code', '')
        name = re.sub(r'\s+', '', str(row.get('sc_name') or row.get('name') or '')).upper()
        kind = str(row.get('stock_type') or row.get('sec_type') or '').upper()
        if not re.fullmatch(r'[A-Za-z0-9_.-]{3,64}', code):
            continue
        if symbol == 'A50':
            valid = name in ('富时中国A50指数'.upper(), '富時中國A50指數'.upper(), 'FTSECHINAA50INDEX', 'FTSECHINAA50')
            valid = valid and kind == 'IDX'
        else:
            valid = (code.upper().split('.')[-1] == 'USDCNH'
                     and name in ('美元/离岸人民币', '美元/離岸人民幣', 'USD/CNH', 'USDCNH')
                     and kind == 'FOREX')
        if valid:
            matches.add(code)
    if len(matches) != 1:
        raise QuoteUnavailable(f'富途搜索未唯一核验 {keyword} 的同一标的代码，不采用期货、ETF或其他汇率替代')
    return matches.pop(), 'Asia/Shanghai'


def load_global_asset(asset, not_before=None):
    symbol, name, ticker, unit, kind, weight = asset
    yahoo_link = 'https://finance.yahoo.com/quote/' + urllib.parse.quote(ticker, safe='') + '/'
    stock = symbol.startswith('us') and kind == 'equity'
    row = {'symbol': symbol, 'name': name, 'ticker': ticker, 'unit': unit, 'kind': kind, 'weight': RISK_WEIGHTS.get(symbol, weight),
           'url': yahoo_link, 'fetched_at': now()}
    errors = []
    routes = quote_routes('FOREIGN', {
        '富途': lambda: load_futu_global(symbol, ticker, stock),
        'Yahoo Finance': lambda: read_yahoo_chart(ticker, 'range=2y&interval=1d', lambda data: parse_yahoo_global(data, kind), errors),
        '腾讯': lambda: load_tencent_global(symbol, ticker, stock),
        '东方财富': lambda: load_eastmoney_global(asset),
        '同花顺 iFinD': lambda: load_ifind_global(symbol, ticker, stock),
        '新浪': lambda: load_sina_global(symbol, ticker, stock),
    })
    try:
        provider, (record, url) = first_quote_source(
            routes, errors, date_of=lambda result: result[0]['history'][-1]['date'], not_before=not_before)
    except ValueError as exc:
        return {**row, 'error': str(exc), 'price': None, 'history': [], 'returns': external_changes([], kind), 'stale': True}
    history = record['history']
    last = history[-1]['date']
    basis = ' 日频收益率' if kind == 'yield' else ' 日频价格（非总回报）'
    if record.get('delayed'):
        basis += ' · 延迟'
    return {**row, **record, 'provider': provider, 'source': provider + basis,
            'url': yahoo_link if provider == 'Yahoo Finance' else url, 'provider_url': url, 'history_url': url,
            'history_source': provider + '日线', 'history_as_of': last, 'price': history[-1]['close'],
            'change': (history[-1]['close'] / history[-2]['close'] - 1) * 100 if len(history) > 1 and kind != 'yield' else None,
            'observation_basis': '日频观察值；比特币含周末' if kind == 'crypto' else '供应商有效日线；不插值',
            'returns': external_changes(history, kind), 'fallback_errors': errors,
            'stale': (dt.datetime.now(TZ).date() - dt.date.fromisoformat(last)).days > (2 if kind == 'crypto' else 7)}


def merge_external(previous, current):
    prior = {r['symbol']: r for r in previous}
    output = []
    for row in current:
        old = prior.get(row['symbol'], {})
        older = bool(old.get('history_as_of') and row.get('history_as_of')
                     and row['history_as_of'] < old['history_as_of'])
        if old and (row.get('error') or older):
            error = row.get('error') or '新取得的日线早于缓存日期'
            output.append({**old, 'error': error, 'retained': True})
            continue
        old_provider = old.get('provider')
        if not old_provider and not old.get('history_source') and str(old.get('source', '')).startswith('Yahoo Finance'):
            old_provider = 'Yahoo Finance'
        if (old_provider == row.get('provider') and old.get('ticker') == row.get('ticker')
                and len(old.get('history', [])) > len(row.get('history', []))
                and row.get('history') and old['history'][-1]['date'] <= row['history'][-1]['date']):
            values = {r['date']: r['close'] for r in old['history']}
            values.update({r['date']: r['close'] for r in row['history']})
            history = [{'date': d, 'close': c} for d, c in sorted(values.items())][-756:]
            row = {**row, 'history': history, 'returns': external_changes(history, row['kind']),
                   'retained_history': True, 'history_source': old.get('history_source', old.get('source')),
                   'history_url': old.get('history_url', old.get('url'))}
        output.append(row)
    return output


def load_external(previous=()):
    scope = QUOTE_TRACE.get()
    dates = {row['symbol']: row.get('history_as_of') for row in previous}

    def load(asset):
        if scope is None:
            return load_global_asset(asset, dates.get(asset[0]))
        record, stage, _ = scope
        return traced_quote_call(record, stage, asset[0], load_global_asset, asset, dates.get(asset[0]))

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(load, GLOBAL_ASSETS))


QUOTE_PROVIDER_NAMES = {'腾讯公开行情': '腾讯', '新浪公开行情': '新浪', '同花顺 iFinD Level 1': '同花顺 iFinD',
                        '平安证券行情': '平安证券', '东方财富行情': '东方财富', '富途行情': '富途'}


GPR_URL = 'https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.dta'


def parse_gpr_stata(raw):
    """Bounded Stata 118 fixed-width reader; no optional scientific dependencies."""
    def section(tag):
        start = raw.find(b'<' + tag + b'>')
        end = raw.find(b'</' + tag + b'>', start)
        if start < 0 or end < 0:
            raise ValueError('GPR文件缺少字段 ' + tag.decode())
        return raw[start+len(tag)+2:end]
    if section(b'release') != b'118' or section(b'byteorder') != b'LSF':
        raise ValueError('GPR仅支持Stata118小端格式')
    k, n = int.from_bytes(section(b'K'), 'little'), int.from_bytes(section(b'N'), 'little')
    if not (1 <= k <= 100 and 1 <= n <= 100000):
        raise ValueError('GPR行列数越界')
    types = struct.unpack('<' + 'H'*k, section(b'variable_types'))
    names = section(b'varnames')
    if len(names) != 129*k:
        raise ValueError('GPR变量名长度错误')
    fields, offset = {}, 0
    formats = {65526: ('d', 8), 65527: ('f', 4), 65528: ('i', 4), 65529: ('h', 2), 65530: ('b', 1)}
    for i, t in enumerate(types):
        name = names[i*129:(i+1)*129].split(b'\0')[0].decode('utf-8')
        fmt, size = (None, t) if 1 <= t <= 2045 else formats.get(t, (None, 0))
        if not size:
            raise ValueError('GPR变量类型不支持')
        fields[name] = (offset, fmt, size)
        offset += size
    required = ['DAY', 'GPRD', 'GPRD_ACT', 'GPRD_THREAT']
    if not all(x in fields for x in required):
        raise ValueError('GPR列名变更')
    body = section(b'data')
    if len(body) != offset*n:
        raise ValueError('GPR记录长度错误')
    rows = []
    for i in range(max(0, n-1500), n):
        row = {}
        for name in required:
            pos, fmt, size = fields[name]
            block = body[i*offset+pos:i*offset+pos+size]
            value = struct.unpack('<'+fmt, block)[0] if fmt else block.split(b'\0')[0].decode('utf-8')
            row[name] = value if isinstance(value, str) or math.isfinite(value) and abs(value)<1e30 else None
        day = dt.datetime.strptime(row['DAY'], '%Y%m%d').date().isoformat()
        if day <= dt.datetime.now(TZ).date().isoformat():
            rows.append({'date': day, **{name: row[name] for name in required[1:]}})
    return rows


def load_gpr_history():
    rows = parse_gpr_stata(fetch(GPR_URL))
    output = {'source': 'Caldara / Iacoviello GPR · 每周更新的日频新闻指数', 'url': 'https://www.matteoiacoviello.com/gpr.htm',
              'provider_url': GPR_URL, 'fetched_at': now(), 'as_of': rows[-1]['date'], 'sample_count': len(rows), 'items': []}
    for key, name, kind in [('GPRD_THREAT', '政治 / 地缘威胁代理', 'politics'), ('GPRD_ACT', '战争 / 冲突行动代理', 'war')]:
        means = []
        for i in range(29, len(rows)):
            window = [r[key] for r in rows[i-29:i+1]]
            if all(v is not None for v in window):
                means.append((rows[i]['date'], sum(window)/30))
        baseline = [v for d, v in means if d >= (dt.date.fromisoformat(rows[-1]['date'])-dt.timedelta(days=1095)).isoformat()]
        latest = means[-1][1] if means and means[-1][0] == rows[-1]['date'] else None
        percentile = sum(v <= latest for v in baseline)/len(baseline)*100 if latest is not None and len(baseline)>=252 else None
        output['items'].append({'kind': kind, 'name': name, 'field': key, 'value30': latest, 'score': percentile,
                                'baseline_count': len(baseline), 'weight': 10})
    output['stale'] = (dt.datetime.now(TZ).date()-dt.date.fromisoformat(output['as_of'])).days > 14
    return output


def clean_public_text(value, limit=1200):
    text = str(value or '')
    text = re.sub(r'\\u([0-9a-fA-F]{4})', lambda m: chr(int(m[1], 16)), text)
    for _ in range(2):
        text = html.unescape(text)
    text = re.sub(r'<(script|style)\b[^>]*>.*?</\1>', '', text, flags=re.S | re.I)
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', text)).strip()[:limit]


def public_source_url(value):
    value = str(value or '').replace('\\u0026', '&')
    try:
        parts = urllib.parse.urlsplit(value)
        if parts.scheme in ('http', 'https') and parts.hostname and not parts.username and not parts.password:
            return value
    except ValueError:
        pass
    return None


def public_time(value):
    try:
        if isinstance(value, (int, float)) or isinstance(value, str) and re.fullmatch(r'\d{10,13}', value):
            stamp = float(value)
            instant = dt.datetime.fromtimestamp(stamp / 1000 if stamp >= 10**12 else stamp, TZ)
        else:
            instant = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
            instant = instant.astimezone(TZ) if instant.tzinfo else instant.replace(tzinfo=TZ)
        return instant if instant <= dt.datetime.now(TZ) else None
    except (ValueError, TypeError, OSError, OverflowError):
        return None


BRIEFING_TOPICS = {
    'politics': r'出口|关税|制裁|监管|禁令|政策|许可|贸易|export|tariff|sanction|ban|regulat',
    'war': r'战争|冲突|空袭|导弹|停火|红海|航运|封锁|袭击|战事|war\b|conflict|strike|ceasefire|red sea|blockade',
}
BRIEFING_WEIGHTS = {'news': 40, 'community': 25, 'gap': 35}


def futu_public_items(endpoint, keyword, size, max_age):
    params = {'keyword': keyword, 'size': size}
    news = endpoint == 'news_search'
    if news:
        params.update(news_type=1, lang='zh-CN', sort_type=2)
    url = 'https://ai-news-search.futunn.com/' + endpoint + '?' + urllib.parse.urlencode(params)
    payload = json.loads(fetch(url, user_agent=('futunn-news-search/0.0.2 (Skill)' if news else
                                               'futu-comment-sentiment/0.0.2 (Skill)')))
    if not isinstance(payload, dict) or payload.get('code') not in (0, '0'):
        raise ValueError('富途公开资讯服务返回错误，未取得可用样本')
    rows = payload.get('data')
    if not isinstance(rows, list):
        raise ValueError('富途公开资讯返回格式不匹配')
    output = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        instant = public_time(row.get('publish_time'))
        if instant is None or (dt.datetime.now(TZ) - instant).total_seconds() > max_age * 86400:
            continue
        title, body = clean_public_text(row.get('title'), 250), clean_public_text(row.get('desc'))
        link = public_source_url(row.get('url'))
        if not title and not body or news and not link:
            continue
        output.append({'title': title, 'text': body, 'url': link, 'published_at': instant.isoformat(),
                       'symbol': keyword, 'source': '富途新闻' if news else '富途社区'})
    return sorted(output, key=lambda row: row['published_at'], reverse=True)


FINANCIAL_NEWS_SCOPES = {
    'external': ('外围风险', ('美联储 美股 汇率 国际 财经', '全球 市场 原油 黄金 债券')),
    'domestic': ('A股指数风险', ('A股 央行 财政 监管 重大财经', '中国 房地产 消费 制造业 金融市场')),
    'watch': ('自选风险', ('A股 半导体 算力 通信 科技 财经',)),
}


def financial_news_interpretation(row, scope):
    text = (row.get('title') or '') + ' ' + (row.get('text') or '')
    if re.search(r'美联储|利率|通胀|就业|美元|国债|汇率', text, re.I):
        topic, impact = '利率与汇率', '重点核对利率预期、美元与风险资产是否同向变化；标题本身不能证明政策路径。'
    elif re.search(r'央行|财政|监管|房地产|地产|消费|制造业|PMI', text, re.I):
        topic, impact = '国内政策与宏观', '可能通过流动性、盈利预期和风险偏好影响A股；需核对政策原文、执行范围与高频数据。'
    elif re.search(r'半导体|芯片|算力|AI|人工智能|通信|出口|关税|制裁', text, re.I):
        topic, impact = '科技产业链', '可能影响订单、供应链和估值预期；需用公司公告、收入确认与现金回款验证。'
    elif re.search(r'原油|黄金|航运|战争|冲突|停火', text, re.I):
        topic, impact = '大宗与地缘', '可能经成本、通胀与风险偏好传导；需区分短期价格冲击和持续经营影响。'
    else:
        topic, impact = '综合财经', '作为近三日事件线索，需结合原文、价格反应与对应经营数据再判断影响。'
    return {'topic': topic, 'interpretation': impact,
            'limitation': '新闻标题与摘要为线索，不等于事件已独立核验，也不直接构成风险分。', 'scope': scope}


def load_daily_financial_news():
    """Build a three-day, deduplicated news brief for each Risk Overview layer."""
    output, all_errors = {}, []
    for scope, (label, queries) in FINANCIAL_NEWS_SCOPES.items():
        rows, errors, seen = [], [], []
        for query in queries:
            try:
                candidates = futu_public_items('news_search', query, 15, 3)
            except QUOTE_READ_ERRORS as exc:
                errors.append(query + '：' + str(exc)[:160])
                continue
            for row in candidates:
                normalized = re.sub(r'[^\w\u4e00-\u9fff]', '', row.get('title', '')).casefold()
                if not normalized:
                    continue
                grams = {normalized[i:i+3] for i in range(max(1, len(normalized)-2))}
                if any(grams and old and len(grams & old) / max(1, min(len(grams), len(old))) >= .8 for old in seen):
                    continue
                seen.append(grams)
                rows.append({**row, **financial_news_interpretation(row, scope)})
        rows.sort(key=lambda item: item['published_at'], reverse=True)
        output[scope] = {'label': label, 'items': rows[:8], 'errors': errors,
                         'as_of': rows[0]['published_at'] if rows else None}
        all_errors.extend(label + ' · ' + error for error in errors)
    if not any(group['items'] for group in output.values()):
        raise ValueError('近三日重大财经新闻来源均未返回可用条目' + ('；' + '；'.join(all_errors) if all_errors else ''))
    return {'method': 'daily-financial-news-v1', 'source': '富途新闻公开检索', 'window_days': 3,
            'fetched_at': now(), 'groups': output, 'errors': all_errors,
            'method_note': '按近三日检索、标题去重、主题归类和传导路径生成；未取得的来源保持缺失。'}


def news_cue(item, kind):
    text = item['title'] + ' ' + item['text']
    if not re.search(BRIEFING_TOPICS[kind], text, re.I):
        return None
    if re.search(r'辟谣|假消息|未经证实|否认.*(?:袭击|制裁|封锁)|未发生|并无', text):
        return None
    easing = (r'解除制裁|取消关税|放宽出口限制|出口许可获批' if kind == 'politics' else
              r'达成停火|停火协议生效|宣布停火|恢复通航|解除封锁')
    escalation = (r'新增制裁|扩大制裁|实施.*禁令|禁止.*出口|上调.*关税|吊销.*许可' if kind == 'politics' else
                  r'发动.*袭击|遭到.*袭击|导弹袭击|空袭|实施封锁|关闭.*海峡|停火.*破裂')
    if re.search(easing, text, re.I) and not re.search(escalation, text, re.I):
        return 25, '缓和线索'
    for match in re.finditer(escalation, text, re.I):
        if not re.search(r'未|否认|不会|没有|避免|取消|解除', text[max(0, match.start()-8):match.start()]):
            return 80, '升级措辞线索'
    return 45, '政策议题线索' if kind == 'politics' else '冲突议题线索'


def briefing_news(kind):
    queries = ['NVDA 出口管制', '半导体 关税 制裁'] if kind == 'politics' else ['原油 航运 冲突', 'ZIM 红海']
    rows, errors, seen = [], [], set()
    for query in queries:
        try:
            result = futu_public_items('news_search', query, 10, 7)
        except QUOTE_READ_ERRORS as exc:
            errors.append(str(exc)[:150])
            continue
        for row in result:
            cue = news_cue(row, kind)
            key = re.sub(r'\W', '', row['title']).casefold()
            if cue is not None and key and key not in seen:
                seen.add(key)
                rows.append({**row, 'cue_score': cue[0], 'cue': cue[1]})
    rows.sort(key=lambda row: row['published_at'], reverse=True)
    rows = rows[:10]
    # Headline clues have at most half coverage. Counts affect sample adequacy, not event severity.
    coverage = min(1, len(rows)/3) * .5
    return {'items': rows, 'score': sum(r['cue_score'] for r in rows)/len(rows) if rows else None,
            'coverage': coverage, 'as_of': min((row['published_at'][:10] for row in rows), default=None),
            'reason': '仅按文本显式措辞标记线索：缓和25、议题45、升级80；新闻标题或摘要未独立核验，最多计半权重。非事件真伪或严重程度鉴定。',
            'errors': errors}


def comment_label(text):
    not_bull = re.search(r'不看好|不看多|不会上涨|not bullish', text, re.I)
    not_bear = re.search(r'不看空|不会下跌|没有风险|not bearish', text, re.I)
    text = re.sub(r'不看好|不看多|不会上涨|not bullish|不看空|不会下跌|没有风险|not bearish', '', text, flags=re.I)
    positive = re.search(r'看好|看多|上涨|反弹|突破|增长|订单改善|利好|bullish|rebound|upside', text, re.I)
    negative = re.search(r'看空|下跌|暴跌|恶化|风险|利空|恐慌|需求下滑|bearish|downside|weak demand', text, re.I)
    positive, negative = bool(positive or not_bear), bool(negative or not_bull)
    return 'bullish' if positive and not negative else 'bearish' if negative and not positive else 'neutral'


def briefing_community(kind):
    symbols = ['NVDA', 'SOXX'] if kind == 'politics' else ['XLE', 'ZIM']
    output, all_posts, seen, errors = [], [], set(), []
    windows = []
    for symbol in symbols:
        try:
            raw = futu_public_items('stock_feed', symbol, 30, 3)
        except QUOTE_READ_ERRORS as exc:
            errors.append(symbol + '：' + str(exc)[:140])
            output.append({'symbol': symbol, 'status': 'error', 'post_count': 0})
            continue
        windows.extend(row['published_at'] for row in raw)
        posts = []
        for row in raw:
            text = (row['title'] + ' ' + row['text']).strip()
            text = row['title'] if row['title'] == row['text'] else text
            key = re.sub(r'\W', '', text).casefold()
            if (len(key) < 16 or key in seen or re.search(r'加群|邀请码|返佣|私信.*领取|免费荐股', text)
                    or not re.search(BRIEFING_TOPICS[kind], text, re.I)):
                continue
            seen.add(key)
            posts.append({**row, 'opinion': text[:180], 'label': comment_label(text)})
        counts = {label: sum(r['label'] == label for r in posts) for label in ('bullish', 'bearish', 'neutral')}
        output.append({'symbol': symbol, 'status': 'ok' if posts else 'empty', 'evidence_limited': len(posts)<5, 'post_count': len(posts),
                       **{label + '_pct': count/len(posts)*100 if posts else None for label, count in counts.items()}})
        all_posts.extend(posts)
    counts = {label: sum(r['label'] == label for r in all_posts) for label in ('bullish', 'bearish', 'neutral')}
    directional = counts['bullish'] + counts['bearish']
    enough = len(all_posts) >= 5 and directional >= 3
    as_of = min((r['published_at'][:10] for r in all_posts), default=None)
    pct = {key: counts[key]/len(all_posts)*100 if all_posts else None for key in counts}
    label = ('mixed' if all_posts and min(pct['bullish'],pct['bearish'])>=25 and abs(pct['bullish']-pct['bearish'])<15 else
             'bullish' if counts['bullish']>max(counts['bearish'],counts['neutral']) else
             'bearish' if counts['bearish']>max(counts['bullish'],counts['neutral']) else 'neutral')
    group = {'label': label, 'post_count': len(all_posts), **{key+'_pct': f'{v:.1f}%' if v is not None else None for key,v in pct.items()},
             'summary': '有效主题样本不足，不能推断整体共识' if not enough else
                        '有效主题样本中，看多、看空与中性分别为 '+ ' / '.join(f'{pct[k]:.1f}%' for k in ('bullish','bearish','neutral'))}
    return {'request': {'symbol_list': symbols, 'lang': 'zh-CN', 'size_per_symbol': 30}, 'generated_at': now(), 'mode': 'multi',
            'group': group, 'symbols': output, 'post_count': len(all_posts),
            'top_opinions': sorted(all_posts, key=lambda r:r['published_at'], reverse=True)[:3],
            'counts': counts, 'time_range': {'earliest': min(windows), 'latest': max(windows)} if windows else None,
            'score': counts['bearish']/len(all_posts)*100 if enough else None,
            'coverage': min(1, len(all_posts)/10) if enough else 0, 'as_of': as_of,
            'reason': '主题相关讨论去重、去广告后，按公开词规则分类；至少5条有效样本且3条有方向。看空占全部有效样本的比例是情绪压力，不是冲突概率。',
            'errors': errors}


def briefing_gap(instruments, catalog):
    today = dt.datetime.now(TZ).date()
    def closed(record):
        return sorted((row for row in record.get('bars', []) if row.get('completed') is True
                       and row.get('date', '') <= today.isoformat() and (number(row.get('close')) or 0) > 0), key=lambda row: row['date'])
    benchmark = closed(instruments.get('510300', {}))
    rows, eligible = [], 0
    scope = [m for m in catalog if m.get('market') == 'CN' and m.get('type') == 'stock' and m.get('watch')]
    for meta in scope:
        record = instruments.get(meta['code'], {})
        bars = closed(record)
        if len(bars) < 121 or (today - dt.date.fromisoformat(bars[-1]['date'])).days > 7:
            continue
        eligible += 1
        ret120 = (bars[-1]['close']/bars[-121]['close']-1)*100
        ret20 = (bars[-1]['close']/bars[-21]['close']-1)*100
        relative = (ret20 - (benchmark[-1]['close']/benchmark[-21]['close']-1)*100
                    if len(benchmark)>=21 and benchmark[-1]['date']==bars[-1]['date'] else None)
        pressure = ret120 <= -20 or relative is not None and relative <= -20
        f = record.get('fundamentals') or {}
        published = public_time(str(f.get('notice_date') or f.get('period') or ''))
        fresh = published is not None and (dt.datetime.now(TZ)-published).days<=220
        fields = ('profit', 'deductProfit', 'operatingCash', 'revenueGrowth')
        complete = fresh and all(number(f.get(k)) is not None for k in fields)
        health = complete and all(f[k]>0 for k in fields)
        label = ('价格与经营分化，问题性质待核实' if pressure and health else
                 '价格与经营同时承压，不能认定错杀' if pressure and complete else
                 '价格承压，经营证据不足' if pressure else '未触发价格压力筛查')
        rows.append({'code': meta['code'], 'name': meta['name'], 'ret120': ret120, 'relative20': relative,
                     'pressure': pressure, 'financial_health': health if complete else None, 'classification': label,
                     'date': bars[-1]['date'], 'financial_date': f.get('notice_date') or f.get('period')})
    return {'items': rows, 'sample_count': eligible, 'scope_count': len(scope),
            'score': sum(r['pressure'] for r in rows)/eligible*100 if eligible>=3 else None,
            'coverage': eligible/len(scope) if eligible>=3 and scope else 0, 'as_of': min((r['date'] for r in rows), default=None),
            'reason': '120日跌幅≥20%或20日落后沪深300 ETF≥20个百分点，压力样本占比映射关注分；财务仅作反证，缺一致预期、审计及竞争力证据，不输出错杀概率或完整偏差总分。'}


def load_geopolitics(instruments=None, catalog=None):
    gap = briefing_gap(instruments or {}, catalog or [])
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {pool.submit(load, kind): (kind, source) for kind in ('politics', 'war')
                for source, load in [('news', briefing_news), ('community', briefing_community)]}
        for future in concurrent.futures.as_completed(jobs):
            kind, source = jobs[future]
            try:
                results[kind, source] = future.result()
            except QUOTE_READ_ERRORS as exc:
                results[kind, source] = {'score': None, 'coverage': 0, 'as_of': None, 'reason': str(exc)[:160], 'errors': [type(exc).__name__]}
    output = {'schema_version': 2, 'method': 'public-evidence-v2', 'as_of': dt.datetime.now(TZ).date().isoformat(),
              'fetched_at': now(), 'source': '富途新闻 + 富途社区情绪 + 市场情绪偏离筛查', 'items': []}
    labels = {'news': '富途新闻', 'community': '富途社区情绪', 'gap': '市场情绪偏离筛查'}
    for kind, name in [('politics', '政治 / 地缘风险'), ('war', '战争 / 冲突风险')]:
        sources = {'news': results[kind, 'news'], 'community': results[kind, 'community'], 'gap': gap}
        parts = [{'id': key, 'name': labels[key], 'weight': weight, 'score': sources[key]['score'],
                  'coverage': sources[key]['coverage'], 'as_of': sources[key]['as_of'],
                  'max_age_days': 3 if key=='community' else 7, 'reason': sources[key].get('reason', ''),
                  'errors': sources[key].get('errors', [])} for key, weight in BRIEFING_WEIGHTS.items()]
        known = sum(p['weight']*p['coverage'] for p in parts if p['score'] is not None)
        weighted = sum(p['weight']*p['coverage']*p['score'] for p in parts if p['score'] is not None)
        points = []
        news, community = sources['news'], sources['community']
        headlines = news.get('items', [])
        points.append(f'本轮近7日取得 {len(headlines)} 条相关新闻线索；标题措辞用于关注筛查，政策适用范围或战况仍需核对原文。')
        if headlines:
            latest = headlines[0]
            points.append(f'最新新闻线索：{latest["title"]}（{latest["published_at"][:10]}，{latest["cue"]}）；该条报道不等于事件已获独立确认。')
        points.append(f'近3日主题相关社区有效样本 {community.get("post_count",0)} 条；看多、看空与中性分布反映讨论样本，不代表全市场。')
        if community.get('post_count'):
            counts = community['counts']
            points.append(f'有效讨论中看多 {counts["bullish"]} 条、看空 {counts["bearish"]} 条、中性或分歧 {counts["neutral"]} 条；观点须结合具体理由核实。')
        points.append(f'价格与基本面对照覆盖 {gap["sample_count"]}/{gap["scope_count"]} 只A股股票，{sum(r["pressure"] for r in gap["items"])} 只触发压力筛查；不把下跌归因于单一政策或冲突。')
        divergent = [r['name'] for r in gap['items'] if r['pressure'] and r['financial_health'] is True]
        if divergent:
            points.append('价格与经营分化样本：' + '、'.join(divergent[:5]) + '；仍需排除结构性问题并等待催化剂验证。')
        score = weighted/known if known else None
        conclusion = ('证据覆盖不足，暂不输出点分；先核对新闻与真实经营影响' if known<60 else
                      '多项文本与市场线索提示高关注，优先核对升级范围与传导证据' if score>=60 else
                      '当前有效样本的压力相对有限，仍需持续验证政策或冲突变化')
        output['items'].append({'kind': kind, 'name': name, 'weight': 10, 'score': score, 'coverage': known/100,
                                'low': weighted/100, 'high': weighted/100+100-known, 'as_of': output['as_of'],
                                'conclusion': conclusion, 'core_points': points, 'components': parts,
                                'news': headlines, 'community': community, 'gap': gap,
                                'transmission': ('出口许可 → 海外收入 / 订单 → 盈利与估值；逐项核对实际适用范围' if kind=='politics' else
                                                 '能源 / 航运 / 保险 → 成本与交付 → 现金流；需核对运价、路线与经营披露'),
                                'counterpoints': ['新闻与社区文本不是官方确认，关键词分类可能误读否定、讽刺和语境。',
                                                  '缓和线索、经营现金流改善与实际订单兑现可构成反证；证据不足时问题性质保持不确定。',
                                                  '一致预期、审计与竞争力证据未齐全，不能把财务筛查通过等同于错杀或必然修复。']})
    return output


# Market-qualified IDs prevent collisions such as HK.00700 versus US.00700.
BENCHMARK_CODES = {'510300', '159338', '510500', '512100', '159915', '588080'}
OPTION_UNDERLYING_CODES = ('510050', '510300', '159919', '510500', '588000', '588080', '159901', '159915', '159922')
BASE_WATCH_CODES = {'002281', '601869', '688825', '688981', '300033', '300390', '515980'} | BENCHMARK_CODES | set(OPTION_UNDERLYING_CODES)
WATCHLIST_DEFAULTS_VERSION = 2
RISK_WEIGHTS = {'DXY': 6, 'CNH': 5, 'US10Y': 4, 'DJI': 2, 'IXIC': 8, 'N225': 2, 'KOSPI': 2,
                'SOX': 12, 'usSOXX': 10, 'usQQQ': 14, 'hkHSTECH': 5, 'A50': 3, 'GOLD': 2, 'SILVER': 1, 'BTC': 4}
SEARCH_CACHE, SEARCH_LOCK = {}, threading.Lock()


def base_catalog():
    return {code: {'code': code, 'symbol': code, 'name': name, 'market': 'CN', 'currency': 'CNY',
                   'type': 'etf' if code.startswith(('5', '15')) else 'stock', 'listed': listed,
                   'watch': code in BASE_WATCH_CODES, 'benchmark': code in BENCHMARK_CODES,
                   'provider_symbol': SYMBOLS[code]}
            for code, name, listed in ASSETS}


def asset_id(market, symbol):
    market = str(market).upper()
    symbol = str(symbol).strip().upper()
    if market == 'CN' and re.fullmatch(r'\d{6}', symbol):
        return symbol
    if market == 'HK' and re.fullmatch(r'\d{1,5}(?:\.HK)?', symbol):
        return 'HK.' + symbol.split('.')[0].zfill(5)
    if market == 'US' and re.fullmatch(r'[A-Z][A-Z0-9.-]{0,14}', symbol):
        return 'US.' + symbol
    raise ValueError('市场或证券代码格式无效')


def yahoo_symbol(meta):
    if meta['market'] == 'HK':
        return str(int(meta['symbol'])).zfill(4) + '.HK'
    return meta['symbol']


def parse_security_search(raw, market='ALL'):
    match = re.search(r'v_hint\s*=\s*("(?:\\.|[^"\\])*")', raw.decode('gb18030'))
    if not match:
        raise ValueError('搜索源未返回证券列表')
    text = json.loads(match.group(1))
    rows, seen = [], set()
    for entry in text.split('^'):
        cells = entry.split('~')
        if len(cells) < 5:
            continue
        exchange, raw_symbol, name, _, kind = cells[:5]
        try:
            if exchange in ('sh', 'sz', 'bj') and kind in ('GP-A', 'ETF', 'LOF'):
                m, symbol = 'CN', raw_symbol
            elif exchange == 'hk' and kind in ('GP', 'ETF'):
                m, symbol = 'HK', raw_symbol.zfill(5)
            elif exchange == 'us' and kind in ('GP', 'ETF'):
                m = 'US'
                symbol = re.sub(r'\.(?:oq|n|a|ps|o|p)$', '', raw_symbol, flags=re.I).replace('.', '-').upper()
            else:
                continue
            code = asset_id(m, symbol)
        except ValueError:
            continue
        if code in seen or market not in ('ALL', m):
            continue
        seen.add(code)
        rows.append({'code': code, 'symbol': symbol, 'name': name[:100], 'market': m,
                     'type': 'etf' if kind in ('ETF', 'LOF') else 'stock',
                     'currency': {'CN': 'CNY', 'HK': 'HKD', 'US': 'USD'}[m],
                     'provider_symbol': exchange + raw_symbol if m != 'US' else symbol,
                     'search_source': '腾讯证券搜索', 'watch': False, 'benchmark': False,
                     **({'tencent_symbol': 'us' + raw_symbol.upper()} if m == 'US' else {})})
    return rows


def search_tencent_securities(query, market):
    if market == 'US' and re.fullmatch(r'[A-Za-z][A-Za-z0-9-]{0,14}', query):
        query = query.replace('-', '.')
    url = 'https://smartbox.gtimg.cn/s3/?' + urllib.parse.urlencode({'q': query, 't': 'all'})
    return [row for row in parse_security_search(fetch(url), market) if market!='ALL' or row['market']!='CN']


def ifind_security(row):
    code = str(field_value(row, 'thscode', 'thsCode', 'code', 'symbol', '证券代码', '同花顺代码') or '').upper()
    if re.fullmatch(r'\d{1,5}\.HK', code):
        symbol, market = code.split('.')[0].zfill(5), 'HK'
    elif code.startswith('US.'):
        symbol = code[3:]
        market = 'US'
    elif re.search(r'\.(?:US|OQ|O|N|A|P)$', code):
        symbol = code.rsplit('.', 1)[0]
        market = 'US'
    elif row.get('market') == 'US':
        symbol = code
        market = 'US'
    else:
        return None
    kind = str(field_value(row, 'type', 'security_type', '证券类型') or '').upper()
    kind = {'STOCK': 'stock', 'EQUITY': 'stock', '股票': 'stock', 'ETF': 'etf'}.get(kind)
    currency = field_value(row, 'currency', '币种', '交易币种')
    if currency not in (('HKD','港元','港币') if market=='HK' else ('USD', '美元')):
        return None
    return foreign_security(market, symbol, field_value(row, 'name', '证券简称', '证券名称'), kind, '同花顺 iFinD')


def search_ifind_securities(query, market='US'):
    if market=='CN':
        if not re.fullmatch(r'\d{6}', query):
            return unsupported_quote('同花顺 A股证券核验当前支持精确六位代码')
        symbol = cn_provider_symbol(query)
        failures = []
        quote = load_ifind_quotes([symbol], failures).get(symbol)
        if not quote or not quote.get('name'):
            raise ValueError('同花顺未返回同一 A股证券身份；'+'；'.join(failures))
        return [cn_security_meta(symbol, quote['name'], '同花顺 iFinD')]
    result = ifind_tool('global_stock', 'global_stock_profile', {
        'query': f'{"港股" if market=="HK" else "港美股" if market=="ALL" else "美股"} {query} 的证券代码、证券简称、证券类型（股票或ETF）和交易币种，返回结构化表格。'})
    return [meta for row in ifind_rows(result) if (meta := ifind_security(row)) and market in ('ALL',meta['market'])]


def cn_provider_symbol(code):
    if not re.fullmatch(r'\d{6}', code):
        raise ValueError('需要六位 A股证券代码')
    return ('bj' if code.startswith(('4','8','92')) else 'sh' if code.startswith(('5','6')) else 'sz')+code


def cn_security_meta(symbol, name, provider):
    return {'code':symbol[2:], 'symbol':symbol[2:], 'name':name, 'market':'CN', 'currency':'CNY',
            'type':'etf' if is_cn_etf(symbol) else 'stock', 'provider_symbol':symbol,
            'search_source':provider, 'watch':False, 'benchmark':False}


def search_pingan_securities(query):
    if not re.fullmatch(r'\d{6}', query):
        return unsupported_quote('平安证券行情接口仅支持精确证券代码核验')
    symbol = cn_provider_symbol(query)
    data = pingan_json(PINGAN_QUOTE, {'codes':[symbol.upper()]})
    for row in data['items']:
        if isinstance(row,dict) and row.get('code')==symbol.upper() and row.get('name') and (number(row.get('price')) or 0)>0:
            return [cn_security_meta(symbol,row['name'],'平安证券')]
    raise ValueError('平安证券未返回同一股票或 ETF 的有效身份')


def resolve_tencent_security(market, symbol, code):
    rows = search_tencent_securities(symbol, market)
    meta = next((row for row in rows if row['code'] == code), None)
    if meta is None:
        raise ValueError('腾讯未核验该股票或 ETF')
    return meta


def resolve_ifind_security(symbol, code, market='US'):
    meta = next((row for row in search_ifind_securities(symbol, market) if row['code'] == code), None)
    if meta is None:
        raise ValueError('同花顺未核验该美股或 ETF')
    return meta


def foreign_security(market, symbol, name, kind, provider):
    if market not in ('US', 'HK') or kind not in ('stock', 'etf') or not isinstance(symbol, str):
        return None
    if not isinstance(name, str) or not name.strip() or re.search(r'[<>\x00-\x1f]', name):
        return None
    try:
        code = asset_id(market, symbol.replace('.', '-') if market == 'US' else symbol)
    except ValueError:
        return None
    return {'code': code, 'symbol': code.split('.', 1)[1], 'name': name.strip()[:100],
            'market': market, 'type': kind, 'currency': 'HKD' if market == 'HK' else 'USD',
            'timezone': 'Asia/Hong_Kong' if market == 'HK' else 'America/New_York',
            'provider_symbol': symbol, 'search_source': provider, 'watch': False, 'benchmark': False}


def futu_security(row):
    ticker = row.get('code')
    if not isinstance(ticker, str) or '.' not in ticker or row.get('state') in ('DELISTED', 'EXPIRED'):
        return None
    market, symbol = ticker.split('.', 1)
    kind = {'STOCK': 'stock', 'ETF': 'etf'}.get(str(row.get('stock_type', row.get('sec_type'))).upper())
    if market in ('SH','SZ','BJ') and re.fullmatch(r'\d{6}',symbol) and kind:
        name = row.get('sc_name') or row.get('name')
        if not isinstance(name,str) or not name.strip() or re.search(r'[<>\x00-\x1f]',name):
            return None
        return {**cn_security_meta(market.lower()+symbol,name.strip(),'富途'),'type':kind}
    return foreign_security(market, symbol, row.get('sc_name') or row.get('name'), kind, '富途')


def futu_basic_info(codes):
    result = futu_json(FUTU_API + '/stock-basicinfo', data={'code_list': codes})
    return (result.get('data') or {}).get('basic_list') or []


def search_futu_securities(query, market):
    query = urllib.parse.urlencode({'keyword': query, 'page_size': 30})
    result = futu_json(FUTU_API + '/search-quote?' + query)
    candidates = (result.get('data') or {}).get('items') or []
    parsed, unknown = {}, []
    for row in candidates:
        code = row.get('code')
        if not isinstance(code, str) or code.split('.', 1)[0] not in ('US', 'HK', 'SH', 'SZ', 'BJ'):
            continue
        row_market = 'CN' if code.split('.',1)[0] in ('SH','SZ','BJ') else code.split('.',1)[0]
        if market == 'ALL' and row_market == 'CN':
            continue
        if market != 'ALL' and market != row_market:
            continue
        meta = futu_security(row)
        if meta:
            parsed[meta['code']] = meta
        elif type(row.get('sec_type')) is int:
            unknown.append(code)
    if unknown:
        for row in futu_basic_info(unknown):
            meta = futu_security(row)
            if meta and row.get('code') in unknown:
                parsed[meta['code']] = meta
    return list(parsed.values())


YAHOO_US_EXCHANGES = {'NMS', 'NGM', 'NCM', 'NAS', 'NYQ', 'ASE', 'PCX', 'BTS', 'BATS', 'PNK', 'OQB', 'OQX'}


def search_yahoo_securities(query, market, errors):
    params = urllib.parse.urlencode({'q': query, 'quotesCount': 25, 'newsCount': 0})
    failures = []
    for host in YAHOO_CHART_HOSTS:
        try:
            response = json_get(f'https://{host}/v1/finance/search?{params}')
            results = {}
            for row in response.get('quotes', []):
                ticker, exchange = row.get('symbol', ''), row.get('exchange')
                row_market = 'HK' if exchange == 'HKG' and re.fullmatch(r'\d{1,5}\.HK', ticker) else None
                if exchange in YAHOO_US_EXCHANGES and re.fullmatch(r'[A-Z][A-Z0-9.-]{0,14}', ticker):
                    row_market = 'US'
                if row_market is None or market not in ('ALL', row_market):
                    continue
                kind = {'EQUITY': 'stock', 'ETF': 'etf'}.get(row.get('quoteType'))
                symbol = ticker.split('.')[0] if row_market == 'HK' else ticker
                meta = foreign_security(row_market, symbol, row.get('longname') or row.get('shortname'), kind, 'Yahoo Finance')
                if meta:
                    meta['provider_symbol'] = ticker
                    results[meta['code']] = meta
            if results:
                errors.extend(failures)
                return list(results.values())
            failures.append(f'{host.split(".")[0]} 未找到匹配的股票或 ETF')
        except QUOTE_READ_ERRORS as exc:
            failures.append(f'{host.split(".")[0]}：{str(exc)[:130]}')
    raise ValueError('；'.join(failures))


def search_securities(query, market='ALL'):
    if market not in ('ALL', 'CN', 'HK', 'US'):
        raise ValueError('不支持的市场')
    query = str(query).strip()
    if not 1 <= len(query) <= 50 or any(ord(c) < 32 for c in query):
        raise ValueError('请输入1至50个字符的名称或证券代码')
    key = (market, query.casefold())
    with SEARCH_LOCK:
        cached = SEARCH_CACHE.get(key)
        if cached and time.monotonic() - cached[0] < 180:
            return [dict(x) for x in cached[1]]
    rows, errors = [], []
    if market in ('ALL', 'CN'):
        try:
            _, rows = first_quote_source(quote_routes('CN', {
                '腾讯': lambda: search_tencent_securities(query, 'CN'),
                '东方财富': lambda: search_eastmoney_securities(query, 'CN'),
                '平安证券': lambda: search_pingan_securities(query),
                '同花顺 iFinD': lambda: search_ifind_securities(query, 'CN'),
                '富途': lambda: search_futu_securities(query, 'CN'),
                '新浪': lambda: search_sina_securities(query, 'CN'),
            }), errors)
        except ValueError:
            if market == 'CN':
                raise
    if market != 'CN':
        overseas_market = 'HK' if market == 'ALL' and re.fullmatch(r'\d{1,5}(?:\.HK)?', query, re.I) else market
        if not (market == 'ALL' and re.fullmatch(r'\d{6}', query)):
            try:
                _, overseas = first_quote_source(quote_routes('FOREIGN', {
                    '富途': lambda: search_futu_securities(query, overseas_market),
                    'Yahoo Finance': lambda: search_yahoo_securities(query, overseas_market, errors),
                    '腾讯': lambda: search_tencent_securities(query, overseas_market),
                    '东方财富': lambda: search_eastmoney_securities(query, overseas_market),
                    '同花顺 iFinD': lambda: search_ifind_securities(query, overseas_market),
                    '新浪': lambda: search_sina_securities(query, overseas_market),
                }), errors)
                rows.extend(overseas)
            except ValueError:
                if not rows:
                    raise
    if not rows and errors:
        raise ValueError('；'.join(errors))
    if rows:
        with SEARCH_LOCK:
            if len(SEARCH_CACHE) > 200:
                SEARCH_CACHE.clear()
            SEARCH_CACHE[key] = (time.monotonic(), rows)
    return rows


def massive_security(row):
    if not isinstance(row, dict):
        return None
    ticker, name = row.get('ticker'), row.get('name')
    if (row.get('market') != 'stocks' or row.get('locale') != 'us' or row.get('active') is not True
            or str(row.get('currency_name', '')).lower() != 'usd'
            or row.get('type') not in ('CS', 'ETF', 'ADRC', 'ADRP', 'ADRR', 'REIT')
            or not isinstance(ticker, str) or not re.fullmatch(r'[A-Z][A-Z0-9.-]{0,14}', ticker)
            or not isinstance(name, str) or not name.strip() or re.search(r'[<>\x00-\x1f]', name)):
        return None
    # Preserve the watchlist ID previously used for share classes, e.g. US.BRK-B.
    symbol = ticker.replace('.', '-')
    return {'code': asset_id('US', symbol), 'symbol': symbol, 'name': name.strip()[:100],
            'market': 'US', 'type': 'etf' if row['type'] == 'ETF' else 'stock', 'currency': 'USD',
            'provider_symbol': ticker, 'timezone': 'America/New_York', 'search_source': 'Massive',
            'watch': False, 'benchmark': False}


def search_massive_securities(query):
    if re.fullmatch(r'[A-Za-z][A-Za-z0-9.-]{0,14}', query):
        query = query.replace('-', '.')
    params = {'market': 'stocks', 'locale': 'us', 'active': 'true', 'search': query, 'limit': 30}
    payload = massive_json(f'{MASSIVE_API}/v3/reference/tickers?' + urllib.parse.urlencode(params))
    results = payload.get('results', [])
    if not isinstance(results, list):
        raise ValueError('Massive 未返回有效的证券列表')
    rows = {meta['code']: meta for row in results if (meta := massive_security(row))}
    return sorted(rows.values(), key=lambda meta: meta['provider_symbol'] != query.upper())


def resolve_futu_security(market, symbol, code):
    ticker = f'{market}.{symbol}'
    codes = [ticker]
    if market == 'US' and '-' in symbol:
        codes.append(ticker.replace('-', '.'))
    for row in futu_basic_info(codes):
        meta = futu_security(row)
        if meta and meta['code'] == code and row.get('code') in codes:
            return meta
    raise ValueError('富途未核验该股票或 ETF')


def resolve_yahoo_security(market, symbol, errors):
    ticker = yahoo_symbol({'market': market, 'symbol': symbol})

    def verify(row):
        meta = row['meta']
        currency = 'HKD' if market == 'HK' else 'USD'
        kind = {'EQUITY': 'stock', 'ETF': 'etf'}.get(meta.get('instrumentType'))
        exchanges = {'HKG'} if market == 'HK' else YAHOO_US_EXCHANGES
        if meta.get('currency') != currency or meta.get('exchangeName') not in exchanges:
            raise ValueError('标的市场或币种不匹配')
        name = meta.get('longName') or meta.get('shortName')
        result = foreign_security(market, symbol, name, kind, 'Yahoo Finance')
        if not result:
            raise ValueError('Yahoo 未核验该股票或 ETF')
        result['provider_symbol'] = ticker
        return result

    result, _ = read_yahoo_chart(ticker, 'range=5d&interval=1d', verify, errors)
    return result


def resolve_massive_security(market, symbol, code):
    if market != 'US':
        return unsupported_quote('Massive 股票接口不覆盖港股')
    ticker = symbol.replace('-', '.')
    url = f'{MASSIVE_API}/v3/reference/tickers/{urllib.parse.quote(ticker, safe="")}'
    meta = massive_security(massive_json(url).get('results'))
    if not meta or meta['code'] != code or meta['provider_symbol'] != ticker:
        raise ValueError('Massive 未核验该股票或 ETF')
    return meta


def resolve_security(market, symbol):
    market = str(market).upper()
    if market == 'US':
        symbol = str(symbol).replace('.', '-')
    code = asset_id(market, symbol)
    if market == 'CN':
        candidates = search_securities(code, market)
        meta = next((dict(row) for row in candidates if row['code'] == code), None)
        if not meta:
            raise ValueError('证券搜索源未确认该标的；请从搜索结果添加')
        quote = load_cn_quotes([meta['provider_symbol']]).get(meta['provider_symbol'])
        if not quote or quote['code'] != code or quote['name'] != meta['name']:
            raise ValueError('证券名称与报价源核验不一致')
    else:
        symbol = code.split('.', 1)[1]
        errors = []
        routes = quote_routes('FOREIGN', {
            '富途': lambda: resolve_futu_security(market, symbol, code),
            'Yahoo Finance': lambda: resolve_yahoo_security(market, symbol, errors),
            '腾讯': lambda: resolve_tencent_security(market, symbol, code),
            '东方财富': lambda: resolve_eastmoney_security(market, symbol, code),
            '同花顺 iFinD': lambda: resolve_ifind_security(symbol, code, market),
            '新浪': lambda: resolve_sina_security(market, symbol, code),
        })
        _, meta = first_quote_source(routes, errors)
        meta['verified_name'] = meta['name']
    meta.update(watch=True, verified_at=now(), benchmark=code in BENCHMARK_CODES if market == 'CN' else False)
    return meta


def market_timezone(meta):
    name = meta.get('exchangeTimezoneName') or ('Asia/Hong_Kong' if str(meta.get('symbol', '')).endswith('.HK') else 'America/New_York')
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except (ImportError, KeyError):
        return dt.timezone(dt.timedelta(seconds=meta.get('gmtoffset', 0)))


def parse_international_chart(result, identity, current=None):
    meta = result['meta']
    ticker = yahoo_symbol(identity)
    if meta.get('symbol', '').upper() != ticker.upper():
        raise ValueError('海外历史数据标的身份不匹配')
    zone = market_timezone(meta)
    current = current or dt.datetime.now(dt.timezone.utc)
    today = current.astimezone(zone).date().isoformat()
    regular = meta.get('currentTradingPeriod', {}).get('regular', {})
    regular_date = dt.datetime.fromtimestamp(regular['start'], zone).date().isoformat() if regular.get('start') else None
    # HK close auction can finish after 16:00; use a conservative 10-minute buffer.
    buffer = 600 if identity['market'] == 'HK' else 120
    session_closed = bool(regular.get('end') and current.timestamp() >= regular['end'] + buffer)
    quote = result['indicators']['quote'][0]
    rows = {}
    for i, stamp in enumerate(result.get('timestamp') or []):
        day = dt.datetime.fromtimestamp(stamp, zone).date().isoformat()
        if day > today:
            continue
        values = {key: (quote.get(key) or [])[i] if i < len(quote.get(key) or []) else None for key in ('open', 'high', 'low', 'close', 'volume')}
        if not all(isinstance(x, (int, float)) and math.isfinite(x) for x in values.values()):
            continue
        if min(values[k] for k in ('open', 'high', 'low', 'close')) <= 0 or values['volume'] < 0:
            continue
        if values['low'] > min(values['open'], values['close']) or values['high'] < max(values['open'], values['close']):
            continue
        rows[day] = {'date': day, **{k: float(values[k]) for k in ('open', 'high', 'low', 'close')},
                     'vol': float(values['volume']), 'netFlow': None,
                     'completed': day < today or (day == regular_date and session_closed),
                     'observed_at': now(), 'bar_source': 'Yahoo日频OHLC（不含盘前盘后）'}
    bars = [r for _, r in sorted(rows.items())][-1000:]
    if not bars:
        raise ValueError('海外来源未返回经过校验的OHLC日线')
    last = bars[-1]
    stamp = meta.get('regularMarketTime')
    return {'source': 'Yahoo Finance日线（供应商价格口径）', 'as_of': last['date'],
            'closed_as_of': max((b['date'] for b in bars if b['completed']), default=None),
            'adjustment': 'provider', 'completed': last['completed'], 'bars': bars, 'volume_unit': '股/份',
            'market': identity['market'], 'currency': meta.get('currency') or identity['currency'],
            'timezone': meta.get('exchangeTimezoneName'), 'fetched_at': now(), 'history_checked_at': now(),
            'fundamentals': None, 'latest_quote': {'price': last['close'], 'code': identity['code'], 'name': identity['name'],
                'timestamp': dt.datetime.fromtimestamp(stamp, zone).isoformat() if stamp else last['observed_at'],
                'date': last['date'], 'source': 'Yahoo常规交易时段日线'},
            'international_method': '本币日线研究；不换算人民币。不模拟盘前盘后、港股每手数量及完整税费。'}


def load_international_asset(meta, previous=None):
    errors = []

    def yahoo():
        record, url = read_yahoo_chart(yahoo_symbol(meta), 'range=5y&interval=1d&includePrePost=false',
                                       lambda result: parse_international_chart(result, meta), errors)
        return {**record, 'provider_url': url, 'history_provider': 'Yahoo Finance'}

    routes = quote_routes('FOREIGN', {
        '富途': lambda: load_futu_stock(meta), 'Yahoo Finance': yahoo,
        '腾讯': lambda: load_tencent_stock(meta), '东方财富': lambda: load_eastmoney_stock(meta),
        '同花顺 iFinD': lambda: load_ifind_stock(meta), '新浪': lambda: load_sina_stock(meta),
    })
    _, record = first_quote_source(routes, errors, date_of=lambda result: result['as_of'],
                                   not_before=(previous or {}).get('as_of'))
    record['fallback_errors'] = errors
    prior_dates = [b['date'] for b in record['bars'] if b['completed']]
    comparable = previous if (previous or {}).get('history_provider') == record['history_provider'] else None
    # Re-fetching all daily bars repairs the last previously-provisional trading session.
    target = max((b['date'] for b in (comparable or {}).get('bars', []) if b.get('completed') is False and any(x['date'] == b['date'] and x['completed'] for x in record['bars'])), default=None)
    if not target:
        target = prior_dates[-2] if record['completed'] and len(prior_dates)>1 else prior_dates[-1] if prior_dates else None
    if target:
        verify_previous(record, comparable, target)
    record['research_errors'] = {'flows': '该海外数据源未提供与A股可比的历史大单净额',
                                 'announcements': '海外公告原文索引尚未接入，不把缺失视为无风险'}
    for key in ('fundamentals', 'financial_history'):
        if (previous or {}).get(key):
            record[key] = previous[key]
    record['research_fetched_at'] = now()
    return meta['code'], record


def daily_stock_record(meta, daily, url, timezone, provider, source, adjustment, method):
    checked_at = now()
    bars = []
    for row in daily:
        o, h, l, c, v = (row[key] for key in ('open', 'high', 'low', 'close', 'vol'))
        if None in (o, h, l, v) or min(o, c) <= 0 or not 0 < l <= min(o, c) or h < max(o, c) or v < 0:
            continue
        bars.append({**row, 'observed_at': checked_at, 'bar_source': source, 'netFlow': None})
    if not bars:
        raise ValueError(f'{provider} 未返回可核验的 OHLCV 日线')
    last = bars[-1]
    return {'source': source, 'provider_url': url, 'history_provider': provider, 'as_of': last['date'],
            'closed_as_of': max((b['date'] for b in bars if b['completed']), default=None),
            'adjustment': adjustment, 'completed': last['completed'], 'bars': bars, 'volume_unit': '股/份',
            'market': meta['market'], 'currency': meta['currency'], 'timezone': timezone, 'fetched_at': checked_at,
            'history_checked_at': checked_at, 'fundamentals': None,
            'latest_quote': {'price': last['close'], 'code': meta['code'], 'name': meta['name'],
                             'timestamp': last['date'], 'date': last['date'], 'source': source},
            'international_method': method}


def tencent_us_daily(meta=None, index=None):
    if index:
        symbol = {'DJI': 'us.DJI', 'IXIC': 'us.IXIC', 'SOX': 'us.SOX', 'usVIX': 'us.VIX'}[index]
    else:
        symbol = meta.get('tencent_symbol')
        if not symbol:
            symbol = resolve_tencent_security('US', meta['symbol'], meta['code'])['tencent_symbol']
        symbol = 'us' + symbol[2:].upper()
        if not re.fullmatch(r'us[A-Za-z0-9.-]{1,30}', symbol):
            raise ValueError('腾讯美股证券代码无效')
    url = TENCENT_US_KLINE + '?' + urllib.parse.urlencode({'param': symbol + ',day,,,640,qfq'})
    payload = json.loads(fetch(url))
    record = (payload.get('data') or {}).get(symbol) or {}
    quote = (record.get('qt') or {}).get(symbol) or []
    if len(quote) < 36 or quote[35] != 'USD':
        raise ValueError('腾讯缺少可核验的美元证券报价身份')
    normalize = lambda value: re.sub(r'\.(?:oq|n|a|ps|o|p)$', '', value, flags=re.I).replace('.', '-').upper()
    if index:
        expected = symbol[2:]
        matched = str(quote[2]).upper() == expected.upper()
    else:
        matched = normalize(str(quote[2])) == meta['symbol'].upper()
    if not matched:
        raise ValueError('腾讯日线标的身份不匹配')
    adjusted = bool(record.get('qfqday'))
    today = quote_day(dt.datetime.now(dt.timezone.utc), 'America/New_York')
    rows = {}
    for row in record.get('qfqday') or record.get('day') or []:
        try:
            date = dt.date.fromisoformat(row[0])
            o, c, h, l, v = map(number, row[1:6])
        except (ValueError, TypeError, IndexError):
            continue
        if date > today or None in (o, c, h, l, v):
            continue
        if min(o, c) <= 0 or not 0 < l <= min(o, c) or h < max(o, c) or v < 0:
            continue
        rows[date] = {'date': date.isoformat(), 'open': o, 'high': h, 'low': l, 'close': c,
                      'vol': v, 'completed': date < today}
    if not rows:
        raise ValueError('腾讯未返回同一美股标的的有效日线')
    if (today - max(rows)).days > 7:
        raise ValueError('腾讯最近日线距今超过7天，继续尝试下一来源')
    return [rows[d] for d in sorted(rows)], url, 'qfq' if adjusted else 'none', quote[0] == 'delay'


def load_tencent_stock(meta):
    hk = meta['market']=='HK'
    daily, url, adjustment, delayed = tencent_hk_daily(meta) if hk else tencent_us_daily(meta)
    source = ('腾讯港股日线（' if hk else '腾讯美股日线（') + ('前复权' if adjustment == 'qfq' else '未复权') + '）' + (' · 延迟' if delayed else '')
    record = daily_stock_record(meta, daily, url, 'Asia/Hong_Kong' if hk else 'America/New_York', '腾讯', source, adjustment,
                                '腾讯本币常规时段日线，不含盘前盘后；交易所当地当日日线未确认。')
    if hk:
        record['volume_unit'] = '供应商原始单位（仅计算量比）'
    return record


def tencent_hk_daily(meta):
    if not re.fullmatch(r'\d{5}',meta['symbol']):
        raise ValueError('腾讯港股需要五位股票或 ETF 代码')
    symbol = 'hk'+meta['symbol']
    url = TENCENT+'?'+urllib.parse.urlencode({'param':symbol+',day,,,640,qfq'})
    record = (json.loads(fetch(url)).get('data') or {}).get(symbol) or {}
    quote = (record.get('qt') or {}).get(symbol) or []
    if len(quote)<3 or quote[2]!=meta['symbol']:
        raise ValueError('腾讯港股日线缺少同一标的报价身份')
    today = quote_day(dt.datetime.now(dt.timezone.utc),'Asia/Hong_Kong')
    rows = {}
    for row in record.get('qfqday') or record.get('day') or []:
        try:
            date = dt.date.fromisoformat(row[0])
            o,c,h,l,v = map(number,row[1:6])
        except (ValueError,IndexError,TypeError):
            continue
        if date<=today and None not in (o,c,h,l,v) and 0<l<=min(o,c)<=max(o,c)<=h and v>=0:
            rows[date] = {'date':date.isoformat(),'open':o,'close':c,'high':h,'low':l,'vol':v,'completed':date<today}
    if not rows:
        raise ValueError('腾讯未返回有效的港股 OHLCV 日线')
    return [rows[date] for date in sorted(rows)],url,'qfq' if record.get('qfqday') else 'none',quote[0]=='delay'


def load_tencent_global(symbol, ticker, stock):
    if not stock and symbol not in ('DJI','IXIC','SOX','usVIX'):
        return unsupported_quote('腾讯暂无该非股票品种已核验的同一标的日线适配')
    meta = {'code': 'US.' + ticker, 'symbol': ticker} if stock else None
    daily, url, _, delayed = tencent_us_daily(meta, None if stock else symbol)
    return {'history': [{'date': row['date'], 'close': row['close']} for row in daily],
            'timestamp': daily[-1]['date'], 'timezone': 'America/New_York',
            'provisional': not daily[-1]['completed'], 'delayed': delayed}, url


def load_ifind_stock(meta):
    daily, url, adjustment, _ = ifind_daily(meta['symbol'], meta['market'])
    hk = meta['market']=='HK'
    source = ('同花顺 iFinD 港股日线（' if hk else '同花顺 iFinD 美股日线（') + ('前复权' if adjustment == 'qfq' else '未复权') + '）'
    return daily_stock_record(meta, daily, url, 'Asia/Hong_Kong' if hk else 'America/New_York', '同花顺 iFinD', source, adjustment,
                              '同花顺本币日频行情；交易所当地当日数据未确认，不视为实时Level 1。')


def load_ifind_global(symbol, ticker, stock):
    if not stock and symbol not in ('DJI','IXIC','SOX','usVIX'):
        return unsupported_quote('同花顺暂无该非股票品种已核验的同一标的日线适配')
    if not stock:
        names = {
            'DJI': ('道琼斯工业指数', '道琼斯工业平均指数', 'DOWJONESINDUSTRIALAVERAGE'),
            'IXIC': ('纳斯达克综合指数', 'NASDAQCOMPOSITE'),
            'SOX': ('费城半导体指数', 'PHLXSEMICONDUCTORSECTORINDEX'),
            'usVIX': ('VIX波动率指数', 'CBOEVOLATILITYINDEX'),
        }[symbol]
        result = ifind_tool('index', 'index_data', {'query':
            f'美国 {names[0]}（{ticker}）最近640个交易日的每日收盘点数，返回指数名称、指数代码和交易日期的结构化表格；不要ETF或期货代理。'})
        today = quote_day(dt.datetime.now(dt.timezone.utc), 'America/New_York')
        history = {}
        for row in ifind_rows(result):
            name = re.sub(r'\s+', '', str(field_value(row, 'name', '指数名称', '证券简称') or '')).upper()
            if name not in names or str(field_value(row, 'type', '证券类型') or '').upper() in ('ETF', 'FUTURE'):
                continue
            day = str(field_value(row, 'date', 'time', '交易日期', '日期', '时间') or '')[:10]
            try:
                date = dt.date.fromisoformat(day)
            except ValueError:
                continue
            close = number(field_value(row, 'close', '收盘价', '收盘点数'))
            if date <= today and close is not None and close > 0:
                history[day] = {'date': day, 'close': close}
        if not history:
            raise ValueError('同花顺未返回可核验的同一美国指数日线')
        last = max(history)
        return {'history': [history[d] for d in sorted(history)], 'timestamp': last,
                'timezone': 'America/New_York', 'provisional': last == today.isoformat()}, IFIND_ENDPOINT.format('index')
    record = load_ifind_stock({'code': 'US.' + ticker, 'symbol': ticker, 'name': ticker,
                               'market': 'US', 'currency': 'USD'})
    return {'history': [{'date': row['date'], 'close': row['close']} for row in record['bars']],
            'timestamp': record['as_of'], 'timezone': 'America/New_York', 'provisional': not record['completed']}, record['provider_url']


def sina_jsonp(raw):
    text = raw.decode('utf-8')
    match = re.search(r'\bvar\s*=?\s*\((.*)\)\s*;?\s*$', text, re.S)
    if not match:
        raise ValueError('新浪未返回可解析的行情 JSONP')
    result = json.loads(match[1])
    if isinstance(result, dict) and result.get('__ERROR'):
        raise ValueError('新浪该行情接口不支持请求的品种或服务')
    return result


def sina_us_daily(ticker):
    if not re.fullmatch(r'[A-Za-z.][A-Za-z0-9.-]{0,20}', ticker):
        raise ValueError('新浪美股代码无效')
    ticker = ticker.lower().replace('-', '.')
    identity = fetch(SINA_QUOTE + 'gb_' + ticker).decode('gb18030')
    matched = re.search(r'\bhq_str_gb_' + re.escape(ticker) + r'="([^"]*)"', identity)
    cells = matched[1].split(',') if matched else []
    if len(cells) < 26 or not cells[0] or (number(cells[1]) or 0) <= 0:
        raise ValueError('新浪未返回同一美元证券的有效报价身份')
    url = 'https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var/US_MinKService.getDailyK?' + urllib.parse.urlencode({'symbol': ticker})
    items = sina_jsonp(fetch(url))
    if not isinstance(items, list):
        raise ValueError('新浪美股日线为空或格式错误')
    today = quote_day(dt.datetime.now(dt.timezone.utc), 'America/New_York')
    bars = {}
    for row in items:
        if not isinstance(row, dict):
            continue
        try:
            date = dt.date.fromisoformat(str(row.get('d', '')))
        except ValueError:
            continue
        values = {k: number(row.get(key)) for k, key in [('open', 'o'), ('high', 'h'), ('low', 'l'), ('close', 'c'), ('vol', 'v')]}
        if date <= today and all(v is not None for v in values.values()):
            bars[date] = {'date': date.isoformat(), **values, 'completed': date < today}
    if not bars:
        raise ValueError('新浪未返回有效的美股日线')
    return [bars[d] for d in sorted(bars)][-1000:], url


def load_sina_stock(meta):
    if meta['market'] != 'US':
        return unsupported_quote('新浪港股暂无已核验的历史日线适配器，保留已有快照')
    daily, url = sina_us_daily(meta['symbol'])
    return daily_stock_record(meta, daily, url, 'America/New_York', '新浪', '新浪美股日线（供应商价格口径）', 'provider',
                              '新浪美元日频行情；未确认分红与拆股调整口径，不与其他来源拼接。纽约当地当日未确认。')


def load_sina_global(symbol, ticker, stock):
    if stock or symbol in ('DJI', 'IXIC', 'SOX', 'usVIX'):
        daily, url = sina_us_daily(ticker if stock else {'DJI': 'dji', 'IXIC': 'ixic', 'SOX': 'sox', 'usVIX': 'vix'}[symbol])
        # Global close-only cards still require a valid OHLC envelope from Sina.
        valid = [row for row in daily if min(row['open'], row['close']) > 0
                 and 0 < row['low'] <= min(row['open'], row['close'])
                 and row['high'] >= max(row['open'], row['close']) and row['vol'] >= 0]
        timezone = 'America/New_York'
    elif symbol == 'CNH':
        url = 'https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var/NewForexService.getDayKLine?symbol=fx_susdcnh'
        payload = sina_jsonp(fetch(url))
        if not isinstance(payload, str):
            raise ValueError('新浪 USDCNH 日线格式不匹配')
        valid = []
        today = dt.datetime.now(TZ).date()
        for line in payload.split('|'):
            parts = line.split(',')
            try:
                date = dt.date.fromisoformat(parts[0])
                o, l, h, c = map(float, parts[1:5])
            except (ValueError, IndexError):
                continue
            if date <= today and all(math.isfinite(v) for v in (o, l, h, c)) and 0 < l <= min(o, c) <= max(o, c) <= h:
                valid.append({'date': date.isoformat(), 'close': c, 'completed': date < today})
        timezone = 'Asia/Shanghai'
    elif symbol in ('GOLD', 'SILVER'):
        code = 'GC' if symbol == 'GOLD' else 'SI'
        url = 'https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var=/GlobalFuturesService.getGlobalFuturesDailyKLine?' + urllib.parse.urlencode({'symbol': code})
        payload = sina_jsonp(fetch(url))
        if not isinstance(payload, list):
            raise ValueError('新浪贵金属连续期货日线格式不匹配')
        today = quote_day(dt.datetime.now(dt.timezone.utc), 'America/New_York')
        valid = []
        for row in payload:
            try:
                date = dt.date.fromisoformat(row['date'])
            except (ValueError, TypeError, KeyError):
                continue
            close = number(row.get('close'))
            if date <= today and close is not None and close > 0:
                valid.append({'date': date.isoformat(), 'close': close, 'completed': date < today})
        timezone = 'America/New_York'
    else:
        return unsupported_quote('新浪暂无已核验的同一标的日线映射；不以其他指数、ETF、期货或汇率替代')
    if not valid:
        raise ValueError('新浪未返回经过校验的同一标的日线')
    if len({row['date'] for row in valid}) != len(valid):
        raise ValueError('新浪日线日期重复，保留已有快照')
    valid.sort(key=lambda row: row['date'])
    return {'history': [{'date': row['date'], 'close': row['close']} for row in valid][-1000:],
            'timestamp': valid[-1]['date'], 'timezone': timezone, 'provisional': not valid[-1]['completed']}, url


def search_sina_securities(query, market):
    url = 'https://suggest3.sinajs.cn/suggest/key=' + urllib.parse.quote(query, safe='') + '&name=var'
    raw = fetch(url).decode('gb18030')
    match = re.search(r'\bvar\s+var\s*=\s*("(?:\\.|[^"\\])*")', raw)
    if not match:
        raise ValueError('新浪证券搜索格式不匹配')
    output = []
    for entry in json.loads(match[1]).split(';'):
        fields = entry.split(',')
        if len(fields) < 5:
            continue
        category, symbol, name = fields[1:3] + [fields[4]]
        m = {'41': 'US', '31': 'HK', '11': 'CN', '203': 'CN'}.get(category)
        if not m or market not in ('ALL', m) or market=='ALL' and m=='CN':
            continue
        if m == 'CN':
            if not re.fullmatch(r'(?:sh|sz|bj)\d{6}', fields[3]):
                continue
            output.append({'code': symbol, 'symbol': symbol, 'name': name[:100], 'market': 'CN', 'currency': 'CNY',
                           'type': 'etf' if is_cn_etf(fields[3]) else 'stock', 'provider_symbol': fields[3],
                           'search_source': '新浪', 'watch': False, 'benchmark': False})
        else:
            # Categories 31/41 exclude warrant/OTC categories; reject foreign exchange suffixes.
            if m == 'US' and '.' in symbol and not re.fullmatch(r'[A-Za-z]+\.[ABab]', symbol):
                continue
            kind = 'etf' if 'ETF' in name.upper() else 'stock'
            meta = foreign_security(m, symbol, name, kind, '新浪')
            if meta:
                output.append(meta)
    return output


def resolve_sina_security(market, symbol, code):
    meta = next((r for r in search_sina_securities(symbol, market) if r['code'] == code), None)
    if not meta:
        raise ValueError('新浪未核验同一股票或 ETF')
    return meta


def load_futu_stock(meta):
    market, symbol = meta['market'], meta['symbol']
    timezone = 'Asia/Hong_Kong' if market == 'HK' else 'America/New_York'
    ticker = meta['provider_symbol'] if meta.get('search_source') == '富途' else symbol.replace('-', '.')
    daily, url = futu_daily(f'{market}.{ticker}', timezone)
    return daily_stock_record(meta, daily, url, timezone, '富途', '富途日线（前复权）', 'qfq',
                              '富途本币前复权日线，交易所当地当日的日线暂不进入确认回测。')


def load_massive_stock(meta):
    ticker = meta['symbol'].replace('-', '.')
    daily, url, timezone, delayed = massive_daily(ticker)
    source = 'Massive 日线（拆股调整）' + (' · 延迟' if delayed else '')
    return daily_stock_record(meta, daily, url, timezone, 'Massive', source, 'provider',
                              'Massive 美元日线按拆股调整，非总回报。纽约当地当日的日线暂不进入确认回测。')


def load_watch_record(meta, previous=None, quotes=None):
    if meta.get('market', 'CN') != 'CN':
        return load_international_asset(meta, previous)
    symbol = meta['provider_symbol']
    SYMBOLS[meta['code']] = symbol
    quotes = quotes if quotes is not None else load_cn_quotes([symbol], minimum={symbol: meta})
    code, record = load_asset((meta['code'], meta['name'], meta.get('listed')), quotes, previous)
    target = max((b['date'] for b in record['bars'] if b['date'] < quotes[symbol]['date']), default=None)
    if target:
        verify_previous(record, previous, target)
    fresh_quote = None
    try:
        fresh_quote = load_cn_quotes([symbol], minimum=quotes, require_bar=True)[symbol]
        patch_quote(record, fresh_quote)
    except Exception as exc:
        # Bad or unavailable live OHLC must not erase independently validated daily history.
        retain_valid_history(record, exc, fresh_quote)
    record.update(market='CN', currency='CNY')
    return code, record


# Independent research evidence: never changes prices, historical factors or order signals.
STOCK_RESEARCH_SOURCES = {'pingan': '平安证券资金查询', 'futu_capital': '富途资金异动',
                          'ifind': '同花顺经营与披露', 'futu_news': '富途新闻'}
STOCK_RESEARCH_FIELDS = {
    '行业': ('industry', 'text'), '主营业务': ('business', 'text'), '主要产品': ('products', 'text'),
    '主营构成': ('segments', 'text'), '主营业务收入占比': ('business_share', 'percent'),
    '营收同比': ('revenue_growth', 'percent'), '归母净利同比': ('profit_growth', 'percent'),
    '毛利率': ('gross_margin', 'percent'), '经营活动现金流净额': ('operating_cash', 'amount'),
    '资本开支': ('capex', 'amount'), 'ROIC': ('roic', 'percent'),
    '研发资本化比例': ('rd_capitalization', 'percent'), '股份支付费用': ('sbc', 'amount'),
}


def research_symbol(meta):
    if meta['market'] == 'CN':
        symbol = meta.get('provider_symbol') or cn_provider_symbol(meta['code'])
        if not re.fullmatch(r'(?:sh|sz|bj)\d{6}', symbol):
            raise ValueError('研究证券代码无效')
        return symbol[:2].upper()+'.'+symbol[2:]
    return asset_id(meta['market'], meta['symbol'])


def research_error(exc):
    # Errors must not leak a CLI credential, a response body or a local private-key path.
    if isinstance(exc, QuoteUnavailable):
        return str(exc)[:220]
    if isinstance(exc, urllib.error.HTTPError):
        return 'HTTP '+str(exc.code)+'：行情服务请求失败'
    if isinstance(exc, (OSError, subprocess.TimeoutExpired)):
        return '网络或本机调用失败：'+type(exc).__name__
    code = re.search(r'HTTP\s+\d{3}|错误码\s+-?\d+', str(exc))
    return ('服务调用失败（'+code[0]+'）') if code else '数据校验或服务调用失败：'+type(exc).__name__


def stock_pingan_evidence(meta):
    if meta['market'] != 'CN':
        raise QuoteUnavailable('平安证券资金接口仅用于 A 股股票')
    symbol = research_symbol(meta).replace('.', '')
    url = PINGAN_QUOTE.rsplit('/', 1)[0]+'/capitalFlow'
    data = pingan_json(url, {'codes': [symbol]})
    row = next((r for r in data['items'] if isinstance(r, dict) and r.get('code') == symbol), None)
    if row is None or number(row.get('main_net_inflow')) is None:
        raise ValueError('未返回同一证券的有效资金统计')
    instant = public_time(field_value(row, 'timestamp', 'quote_time', 'time', 'update_time'))
    # This endpoint may omit observation time. Keep that omission, never stamp it as today's flow.
    return {'source': '平安证券', 'url': url, 'as_of': instant.isoformat() if instant else None,
            'currency': 'CNY', 'time_missing': instant is None,
            'metrics': {key: number(row.get(key)) for key in ('main_net_inflow', 'super_large_net_inflow',
                'large_net_inflow', 'main_net_inflow_pct', 'amount')},
            'basis': '供应商超大单+大单分类统计，不代表机构身份；金额单位元。'}


def futu_cli_path():
    executable = shutil.which('futu')
    candidates = [Path.home()/'.futu/bin/futu', Path(os.getenv('LOCALAPPDATA') or str(Path.home()))/'FutuCLI/bin/futu.exe']
    return executable or next((str(p) for p in candidates if p.is_file() and os.access(p, os.X_OK)), None)


def futu_cli_auth_ready(executable):
    try:
        result = subprocess.run([executable,'auth','status','--format','json'],capture_output=True,
                                text=True,encoding='utf-8',timeout=10)
        payload = json.loads(result.stdout) if result.returncode==0 else {}
    except (ValueError,subprocess.TimeoutExpired):
        raise QuoteUnavailable('无法核验富途 CLI 授权状态；请在服务电脑运行 futu auth status --format json') from None
    if not isinstance(payload,dict) or (payload.get('token') or {}).get('status') not in ('logged in','expired'):
        raise QuoteUnavailable('富途 CLI 尚未完成 OAuth 授权；请在服务电脑运行 futu auth login')
    # Discard the status payload. It can contain account metadata and is never cached or returned.


def stock_futu_capital(meta):
    executable = futu_cli_path()
    if not executable:
        raise QuoteUnavailable('未安装富途 CLI；资金异动需新版 futu CLI 及独立 OAuth 登录，网页 AppKey 不替代 CLI 授权')
    futu_cli_auth_ready(executable)
    symbol = research_symbol(meta)
    command = [executable, 'unusual', 'capital-flows', symbol, '--time-range', '7', '--language-id', '0', '--format', 'json']
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', timeout=40)
    except subprocess.TimeoutExpired:
        raise QuoteUnavailable('富途资金异动请求超时（40 秒）') from None
    if result.returncode:
        output = (result.stderr or '').lower()
        if any(cue in output for cue in ('unknown command', 'unknown flag')):
            raise QuoteUnavailable('富途 CLI 版本不支持资金异动，请升级 CLI')
        if any(cue in output for cue in ('auth', 'login', '401', '403', 'permission')):
            raise QuoteUnavailable('富途 CLI 未登录或资金异动权限不足；请在服务电脑运行 futu auth login')
        raise ValueError('富途 CLI 执行失败')
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict) or payload.get('retType') != 0 or payload.get('errCode') != 0 or payload.get('stock_symbol') != symbol:
        raise ValueError('富途资金异动返回错误或证券不匹配')
    raw_content = payload.get('content')
    content = '\n'.join(clean_public_text(line, 2000) for line in raw_content.splitlines())[:12000] if isinstance(raw_content,str) else ''
    if not content:
        raise ValueError('富途资金异动未返回内容；不能视为没有异动')
    today = dt.datetime.now(TZ).date()
    return {'source':'富途资金异动', 'symbol':symbol, 'content':content,
            'time_range':clean_public_text(payload.get('time_range'), 100),
            'requested_range': {'start':(today-dt.timedelta(days=6)).isoformat(),'end':today.isoformat()},
            'basis':'保留供应商资金分布/经纪商、资金流向与卖空原文；没有异动与未取得数据分别展示。'}


def stock_item_relevant(meta, title, text=''):
    content = title+' '+text
    name = str(meta.get('name') or '').strip()
    if len(name) >= 3 and name.casefold() in content.casefold():
        return True
    symbol = meta.get('symbol') or meta['code']
    return bool(re.search(r'(?<![A-Za-z0-9])'+re.escape(symbol)+r'(?![A-Za-z0-9])',content,re.I))


def stock_futu_news(meta):
    keyword = meta['name'] if meta['market']=='CN' else meta.get('symbol') or meta['name']
    rows = futu_public_items('news_search', keyword, 15, 30)
    seen, items = set(), []
    for row in rows:
        key = re.sub(r'\W','',row['title']).casefold()
        if key and key not in seen and stock_item_relevant(meta,row['title'],row['text']):
            seen.add(key); items.append(row)
    if not items:
        raise ValueError('未返回近30日可核验关联的公司新闻')
    return {'source':'富途新闻', 'items':items[:10], 'as_of':items[0]['published_at'],
            'basis':'标题与摘要线索，不等于公告全文；同一事件的重复标题合并，观点由页面规则归纳。'}


def stock_ifind_evidence(meta):
    cn = meta['market']=='CN'
    symbol = (meta.get('provider_symbol') or cn_provider_symbol(meta['code'])) if cn else meta['symbol']
    target = (symbol[2:]+'.'+symbol[:2].upper()) if cn else ('港股 ' if meta['market']=='HK' else '美股 ')+symbol
    subject = target+' '+meta['name']
    service = 'stock' if cn else 'global_stock'
    operations = [('业务', service, 'get_stock_info' if cn else 'global_stock_profile',
                   '行业、主营业务、主要产品、主营构成、主营业务收入占比'),
                  ('增长与现金', service, 'get_stock_financials' if cn else 'global_stock_financial',
                   '营收同比、归母净利同比、毛利率、经营活动现金流净额、资本开支'),
                  ('资本效率', service, 'get_stock_financials' if cn else 'global_stock_financial',
                   'ROIC、研发资本化比例、股份支付费用')]
    facts, notices, errors, seen = [], [], {}, set()
    for label, server_type, tool, fields in operations:
        try:
            result = ifind_tool(server_type, tool, {'query':subject+' 最新已披露报告的'+fields+
                '；仅此证券，返回证券代码、报告期、披露日期、原文链接、币种、金额单位和百分比单位的结构化表格。缺失留空，不估计。'})
            for row in ifind_rows(result):
                if not ifind_matches(row,symbol,meta['market']):
                    continue
                period = str(field_value(row,'period','report_date','报告期') or '')[:10]
                try:
                    if dt.date.fromisoformat(period)>dt.datetime.now(TZ).date():
                        continue
                except ValueError:
                    continue
                notice_date = str(field_value(row,'notice_date','披露日期') or '')[:10]
                try:
                    if dt.date.fromisoformat(notice_date)>dt.datetime.now(TZ).date():
                        continue
                except ValueError:
                    notice_date = None
                url = public_source_url(field_value(row,'url','source_url','原文链接'))
                for field,(key,kind) in STOCK_RESEARCH_FIELDS.items():
                    value = field_value(row,field,key)
                    if value is None or isinstance(value,(dict,list)) or isinstance(value,bool):
                        continue
                    value = clean_public_text(str(value),1400 if kind=='text' else 120)
                    if not value or value in ('--','—','None','null','暂无'):
                        continue
                    if kind!='text' and number(value.replace(',','').removesuffix('%')) is None:
                        continue
                    unit = '文本' if kind=='text' else str(field_value(row,field+'单位','unit','单位',
                            '金额单位' if kind=='amount' else '百分比单位') or ('%' if '%' in value else ''))
                    currency = field_value(row,'currency','币种')
                    if kind=='amount' and (not unit or currency not in ('CNY','USD','HKD','人民币','美元','港元')):
                        continue
                    if kind=='percent' and unit not in ('%','百分比','百分点'):
                        continue
                    identity = (key,period,value)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    facts.append({'key':key,'label':field,'value':value,'unit':unit,'currency':currency,
                                  'period':period,'notice_date':notice_date,'url':url,'source':'同花顺 iFinD','kind':kind})
            if not any(f['label'] in fields for f in facts):
                errors[label]='未返回代码、报告期和单位均可核验的结构化字段'
        except QUOTE_READ_ERRORS as exc:
            if isinstance(exc,QuoteUnavailable) and not facts:
                raise
            errors[label]=research_error(exc)
    try:
        today=dt.datetime.now(TZ).date()
        result=ifind_tool('news','search_notice',{'query':subject+' 产品交付、订单收入、研发资本化、股份支付及解禁减持公告',
            'time_start':(today-dt.timedelta(days=180)).isoformat(),'time_end':today.isoformat(),'size':8})
        for row in ifind_rows(result):
            title=clean_public_text(field_value(row,'title','标题','公告标题'),250)
            link=public_source_url(field_value(row,'url','原文链接','链接'))
            instant=public_time(field_value(row,'published_at','publish_time','发布时间','公告日期','日期'))
            if title and link and instant and instant.date()>=today-dt.timedelta(days=180) and stock_item_relevant(meta,title):
                notices.append({'title':title,'url':link,'published_at':instant.isoformat(),'source':'同花顺公告检索'})
    except QUOTE_READ_ERRORS as exc:
        errors['公告检索']=research_error(exc)
    if not facts and not notices:
        raise ValueError('同花顺未返回可核验的公司证据')
    return {'source':'同花顺 iFinD','facts':facts[:60],'notices':notices[:8],'errors':errors,
            'as_of':max([f['notice_date'] or f['period'] for f in facts]+[n['published_at'] for n in notices]),
            'basis':'只展示返回的结构化字段；报告期、币种与单位逐项保留，不覆盖原财务口径。'}


def enrich_stock_research(meta, record, previous=None, *, force=False):
    if meta.get('type')!='stock':
        return record
    old=(previous or record).get('research_evidence') or {}
    if old.get('symbol') != research_symbol(meta):
        old={}
    try:
        age=(dt.datetime.now(TZ)-dt.datetime.fromisoformat(old['checked_at'])).total_seconds()
    except (KeyError,ValueError,TypeError):
        age=1e9
    if not force and 0<=age<21600:
        record['research_evidence']=old
        return record
    providers={}
    operations={'pingan':stock_pingan_evidence,'futu_capital':stock_futu_capital,
                'ifind':stock_ifind_evidence,'futu_news':stock_futu_news}
    def load(entry):
        key,operation=entry
        started=time.monotonic()
        checked=now()
        try:
            payload=operation(meta)
            return key,{'status':'partial' if payload.get('errors') else 'ok','checked_at':checked,'data':payload,
                        'elapsed_ms':round((time.monotonic()-started)*1000)}
        except (OSError,ValueError,TypeError,KeyError,IndexError,AttributeError,subprocess.TimeoutExpired) as exc:
            retained=(old.get('providers') or {}).get(key,{}).get('data')
            return key,{'status':'retained' if retained else 'skipped' if isinstance(exc,QuoteUnavailable) else 'failed',
                        'checked_at':checked,'data':retained,'error':research_error(exc),
                        'data_checked_at':((old.get('providers') or {}).get(key) or {}).get('data_checked_at') or
                            ((old.get('providers') or {}).get(key) or {}).get('checked_at') if retained else None,
                        'elapsed_ms':round((time.monotonic()-started)*1000)}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        providers.update(pool.map(load,operations.items()))
    record['research_evidence']={'version':1,'symbol':research_symbol(meta),'checked_at':now(),'providers':providers}
    return record


def enrich_added_cn(meta, record):
    issues = {}
    operations = [('financials', lambda: load_financials(meta['code'], meta['name'], record['latest_quote'])),
                  ('announcements', lambda: load_announcements(meta['code'])), ('flows', lambda: load_flows(meta['code']))]
    if meta['type'] == 'etf':
        operations = [('etf', lambda: load_holdings(meta['code'])), ('nav', lambda: load_nav(meta['code'])), ('announcements', lambda: load_announcements(meta['code']))]
    for key, operation in operations:
        try:
            value = operation()
            if key == 'financials':
                record['fundamentals'], record['financial_history'] = value
            else:
                record[key] = value
        except Exception as exc:
            issues[key] = str(exc)[:180]
    flows = {r['date']: r['netFlow'] for r in record.get('flows', [])}
    for bar in record['bars']:
        bar['netFlow'] = flows.get(bar['date'])
    record.update(research_errors=issues, research_fetched_at=now())
    return record


def load_international_financials(meta):
    # Annual statements only: never label annual figures as TTM or recent-quarter results.
    fields = ['annualTotalRevenue', 'annualNetIncome', 'annualNetIncomeCommonStockholders',
              'annualOperatingCashFlow', 'annualCapitalExpenditure', 'annualTotalAssets',
              'annualTotalLiabilitiesNetMinorityInterest', 'annualGrossProfit']
    url = 'https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/' + urllib.parse.quote(yahoo_symbol(meta), safe='') + '?' + urllib.parse.urlencode({
        'type': ','.join(fields), 'period1': int(time.time()-5*366*86400), 'period2': int(time.time())})
    result = json_get(url)['timeseries'].get('result') or []
    values, currencies = {}, {}
    for group in result:
        for key in fields:
            for row in group.get(key) or []:
                date = row.get('asOfDate')
                raw = row.get('reportedValue', {}).get('raw')
                if (row.get('periodType') == '12M' and isinstance(date, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', date)
                        and date <= dt.datetime.now(TZ).date().isoformat() and isinstance(raw, (int, float)) and math.isfinite(raw)):
                    values.setdefault(date, {})[key] = float(raw)
                    if row.get('currencyCode'):
                        currencies.setdefault(date, set()).add(row['currencyCode'])
    periods = sorted(d for d, v in values.items() if 'annualTotalRevenue' in v and ('annualNetIncome' in v or 'annualNetIncomeCommonStockholders' in v))
    if not periods:
        raise ValueError('来源未返回同一年度的营收和净利润；财务保持缺失')
    period, current = periods[-1], values[periods[-1]]
    if len(currencies.get(period, set())) != 1:
        raise ValueError('年度财报币种缺失或不一致')
    currency = next(iter(currencies[period]))
    previous = next((d for d in reversed(periods[:-1]) if 320 <= (dt.date.fromisoformat(period)-dt.date.fromisoformat(d)).days <= 410 and currencies.get(d) == {currency}), None)
    profit = lambda v: v.get('annualNetIncomeCommonStockholders', v.get('annualNetIncome'))
    old = values.get(previous, {})
    revenue, income, ocf = current.get('annualTotalRevenue'), profit(current), current.get('annualOperatingCashFlow')
    f = {'period': period, 'period_basis': '年度累计，非TTM或最近季度', 'notice_date': None,
         'currency': currency, 'revenue': revenue, 'profit': income, 'deductProfit': None,
         'revenueGrowth': (revenue/old['annualTotalRevenue']-1)*100 if old.get('annualTotalRevenue', 0)>0 else None,
         'profitGrowth': (income/profit(old)-1)*100 if profit(old) and profit(old)>0 else None,
         'operatingCash': ocf, 'cashRatio': ocf/income if ocf is not None and income and income>0 else None,
         'freeCashFlow': ocf-abs(current['annualCapitalExpenditure']) if ocf is not None and 'annualCapitalExpenditure' in current else None,
         'debtRatio': current['annualTotalLiabilitiesNetMinorityInterest']/current['annualTotalAssets']*100 if current.get('annualTotalAssets', 0)>0 and 'annualTotalLiabilitiesNetMinorityInterest' in current else None,
         'grossMargin': current['annualGrossProfit']/revenue*100 if revenue and 'annualGrossProfit' in current else None,
         'source': 'Yahoo年度财务披露汇编 · ' + currency, 'source_url': url, 'cash_source_url': url,
         'fetched_at': now(), 'publication_date_note': '未返回公告披露日；不将最新财务回填历史回测'}
    history = [{'REPORT_DATE': d, 'TOTALOPERATEREVE': values[d].get('annualTotalRevenue'),
                'PARENTNETPROFIT': profit(values[d]), 'NETCASH_OPERATE_PK': values[d].get('annualOperatingCashFlow'),
                'currency': currency} for d in reversed(periods) if currencies.get(d) == {currency}]
    return f, history


def screening_member(holding):
    code = holding.get('code', '')
    if not isinstance(code, str) or not re.fullmatch(r'(?:00|30|60|68|43|83|87|92)\d{4}', code):
        return None
    symbol = ('sh' if code.startswith('6') else 'bj' if code.startswith(('4', '8', '92')) else 'sz') + code
    return {'code': code, 'symbol': code, 'market': 'CN', 'currency': 'CNY', 'type': 'stock',
            'name': str(holding.get('name') or code)[:100], 'provider_symbol': symbol, 'watch': False, 'benchmark': False}


def load_screening_record(meta, previous=None):
    meta = dict(meta)
    if meta['market'] == 'CN':
        quote = load_cn_quotes([meta['provider_symbol']]).get(meta['provider_symbol'])
        if not quote or quote.get('code') != meta['code']:
            raise ValueError('披露持股代码与报价身份不一致')
        meta['name'] = quote['name']
    _, record = load_watch_record(meta, previous)
    if meta['market'] == 'CN':
        try:
            record['fundamentals'], record['financial_history'] = load_financials(meta['code'], meta['name'], record['latest_quote'])
            f = record['fundamentals']
            denominator = (f.get('floatShares') or f.get('shares')) if record.get('volume_unit') == '股/份' else None
            turnovers = [100*b['vol']/denominator for b in record['bars'][-60:] if b.get('completed')] if denominator else []
            f['turnover3m'] = sum(turnovers)/len(turnovers) if len(turnovers)>=40 else None
        except Exception as exc:
            record.setdefault('research_errors', {})['financials'] = str(exc)[:200]
    else:
        try:
            record['fundamentals'], record['financial_history'] = load_international_financials(meta)
        except Exception as exc:
            record.setdefault('research_errors', {})['financials'] = str(exc)[:200]
    if record.get('live_error'):
        record.setdefault('research_errors', {})['live_quote'] = record['live_error'] + '；保留已校验历史日线'
    return meta, record


def cache_locations(requested):
    """Keep the existing cache, with writable per-user alternatives."""
    home = Path.home()
    app_data = (home / 'Library' / 'Application Support' / 'RiskLens' if sys.platform == 'darwin'
                else home / '.local' / 'share' / 'risklens')
    user = str(os.getuid()) if hasattr(os, 'getuid') else os.environ.get('USERNAME', 'local')
    candidates = [Path(requested).expanduser(), app_data / 'market-cache.json']
    try:
        candidates.append(Path(tempfile.gettempdir()) / ('risklens-' + user) / 'market-cache.json')
    except OSError:
        pass
    return list(dict.fromkeys(candidates))


class DataStore:
    def __init__(self, cache):
        self.requested_cache = Path(cache).expanduser()
        self.cache = self.requested_cache
        self.lock = threading.Lock()
        self.commit_lock = threading.RLock()
        self.watch_operation_lock = threading.Lock()
        self.asset_jobs, self.job_versions = {}, {}
        self.research_jobs = {}
        self.screen_jobs, self.screening_cache = {}, {}
        self.catalog = base_catalog()
        self.watchlist_revision = 0
        self.registry_activated = False
        self.data_revision = 0
        self.state = {'busy': False, 'done': 0, 'total': len(ASSETS), 'stage': 'idle', 'errors': {}, 'last_refresh': None,
                      'price_result': None, 'quote_sources': {}, 'successful_quote_sources': [],
                      'quote_attempts': [],
                      'cache_path': str(self.cache), 'cache_warning': None, 'cache_persisted': False}
        self.snapshot = {'data_kind': 'local', 'instruments': {}, 'as_of': None}
        # A previous run may have switched directories. Resume its newest valid cache.
        for candidate in cache_locations(self.requested_cache):
            try:
                obj = json.loads(candidate.read_text(encoding='utf-8'))
                if (isinstance(obj, dict) and obj.get('data_kind') == 'local' and isinstance(obj.get('instruments'), dict)
                        and (not self.snapshot.get('fetched_at') or str(obj.get('fetched_at') or '') > self.snapshot['fetched_at'])):
                    self.snapshot, self.cache = obj, candidate
                    self.state.update(last_refresh=obj.get('fetched_at'), cache_path=str(candidate), cache_persisted=True)
            except (OSError, ValueError, TypeError):
                continue
        if self.cache != self.requested_cache:
            self.state['cache_warning'] = '已使用备用缓存目录：' + str(self.cache.parent)

        cached_catalog = self.snapshot.get('catalog')
        restored_watch_codes = set()
        if isinstance(cached_catalog, list) and len(cached_catalog) <= 200:
            for item in cached_catalog:
                try:
                    market = item['market']
                    if asset_id(market, item['symbol']) != item['code'] or item.get('type') not in ('stock', 'etf'):
                        continue
                    safe = {k: item[k] for k in ['code', 'symbol', 'market', 'type', 'name', 'currency', 'provider_symbol', 'listed', 'timezone', 'verified_name', 'verified_at', 'tencent_symbol', 'eastmoney_secid', 'search_source'] if k in item}
                    if not isinstance(safe.get('name'), str) or len(safe['name']) > 100:
                        continue
                    if market == 'CN' and not re.fullmatch(r'(?:sh|sz|bj)\d{6}', safe.get('provider_symbol', '')):
                        continue
                    safe.update(watch=item.get('watch') is True, benchmark=item['code'] in BENCHMARK_CODES if market == 'CN' else False)
                    self.catalog[item['code']] = safe
                    if safe['watch']:
                        restored_watch_codes.add(item['code'])
                    if market == 'CN':
                        SYMBOLS[item['code']] = safe['provider_symbol']
                except (KeyError, TypeError, ValueError):
                    continue
            self.watchlist_revision = max(0, int(self.snapshot.get('watchlist_revision') or 0))
            self.registry_activated = True
        self.data_revision = max(0, int(self.snapshot.get('data_revision') or 0))
        cached = self.snapshot.get('screening_cache')
        if isinstance(cached, dict):
            self.screening_cache = {k:v for k,v in list(cached.items())[-200:] if isinstance(v, dict)}
        version = self.snapshot.get('watchlist_defaults_version')
        version = version if type(version) is int and version >= 0 else 0
        if self.registry_activated and version < WATCHLIST_DEFAULTS_VERSION:
            if version < 1:
                for code in BENCHMARK_CODES:
                    self.catalog[code]['watch'] = True
            if version < 2:
                for code in OPTION_UNDERLYING_CODES:
                    self.catalog[code]['watch'] = True
            active = {code for code, meta in self.catalog.items() if meta.get('watch')}
            if active != restored_watch_codes:
                self.watchlist_revision += 1
            self.commit_snapshot(self.snapshot)

    def catalog_view(self):
        return [dict(x) for x in self.catalog.values()]

    def active_metadata(self):
        with self.lock:
            return [dict(m) for m in self.catalog.values() if m.get('watch') or m.get('benchmark')]

    def check_revision(self, expected):
        if type(expected) is not int or expected != self.watchlist_revision:
            raise RuntimeError('自选列表已在其他页面更新，请同步后重试')

    def save_registry(self):
        with self.lock:
            snapshot = json.loads(json.dumps(self.snapshot))
            snapshot.update(catalog=self.catalog_view(), watchlist_revision=self.watchlist_revision, fetched_at=now())
        self.commit_snapshot(snapshot)

    def add_watch(self, market, symbol, expected_revision):
        market = str(market).upper()
        if market == 'US':
            symbol = str(symbol).replace('.', '-')
        code = asset_id(market, symbol)
        with self.watch_operation_lock:
            with self.lock:
                self.check_revision(expected_revision)
                if self.catalog.get(code, {}).get('watch'):
                    raise RuntimeError('该证券已在自选中')
                if sum(bool(m.get('watch')) for m in self.catalog.values()) >= 50:
                    raise ValueError('当前最多支持50只自选')
            meta = resolve_security(market, symbol)
            with self.lock:
                self.catalog[code] = {**self.catalog.get(code, {}), **meta, 'watch': True}
                self.watchlist_revision += 1
                if market == 'CN':
                    SYMBOLS[code] = meta['provider_symbol']
            self.save_registry()
            self.start_asset(code)
        return meta

    def remove_watch(self, code, expected_revision):
        with self.watch_operation_lock:
            with self.lock:
                self.check_revision(expected_revision)
                if code not in self.catalog or not self.catalog[code].get('watch'):
                    raise ValueError('该证券不在自选中')
                self.catalog[code]['watch'] = False
                self.watchlist_revision += 1
                self.job_versions[code] = secrets.token_hex(8)
                self.asset_jobs.pop(code, None)
                self.research_jobs.pop(code, None)
            self.save_registry()

    def start_asset(self, code):
        with self.lock:
            meta = self.catalog.get(code)
            if not meta or not (meta.get('watch') or meta.get('benchmark')):
                raise ValueError('该证券不在当前自选或观察池中')
            if self.asset_jobs.get(code, {}).get('status') == 'loading':
                return False
            version = secrets.token_hex(8)
            self.job_versions[code] = version
            self.asset_jobs[code] = {'status': 'loading', 'stage': '重新获取日线', 'started_at': now()}
        threading.Thread(target=self.refresh_asset, args=(code, version), daemon=True).start()
        return True

    def refresh_asset(self, code, version):
        try:
            with self.lock:
                meta = dict(self.catalog[code])
                previous = json.loads(json.dumps(self.snapshot.get('instruments', {}).get(code, {})))
            _, record = load_watch_record(meta, previous)
            if meta['market'] == 'CN' and meta['type'] == 'etf' and previous.get('etf_flow'):
                record['etf_flow'] = previous['etf_flow']
            if meta['market'] == 'CN' and meta['type'] == 'stock' and previous.get('flows'):
                # Price refresh can finish before the independent money-flow feed.
                record['flows'] = previous['flows']
            with self.lock:
                if self.job_versions.get(code) != version or not self.catalog[code].get('watch') and not self.catalog[code].get('benchmark'):
                    return
                snapshot = {**self.snapshot, 'instruments': {**self.snapshot.get('instruments', {}), code: json.loads(json.dumps(record))}, 'fetched_at': now(), 'catalog': self.catalog_view()}
                self.asset_jobs[code]['stage'] = '补充研究数据'
            self.commit_snapshot(snapshot)
            if meta['market'] == 'CN':
                record = enrich_added_cn(meta, record)
                if meta['type'] == 'etf' and meta.get('watch'):
                    refresh_etf_flows({code: record}, {code: previous}, [code])
            else:
                try:
                    record['fundamentals'], record['financial_history'] = load_international_financials(meta)
                except Exception as exc:
                    record.setdefault('research_errors', {})['financials'] = str(exc)[:200]
            record = enrich_stock_research(meta, record, previous)
            with self.lock:
                if self.job_versions.get(code) != version or not self.catalog[code].get('watch') and not self.catalog[code].get('benchmark'):
                    return
                snapshot = {**self.snapshot, 'instruments': {**self.snapshot.get('instruments', {}), code: record}, 'fetched_at': now(), 'catalog': self.catalog_view()}
            self.commit_snapshot(snapshot)
            with self.lock:
                if self.job_versions.get(code) == version:
                    self.asset_jobs[code] = {'status': 'ready', 'stage': '完成', 'finished_at': now(),
                                             'research_gaps': record.get('research_errors', {})}
        except Exception as exc:
            with self.lock:
                if self.job_versions.get(code) == version:
                    self.asset_jobs[code] = {'status': 'error', 'error': str(exc)[:300], 'finished_at': now()}

    def start_research(self, code):
        with self.lock:
            meta = self.catalog.get(code)
            if not meta or meta.get('type') != 'stock' or not (meta.get('watch') or meta.get('benchmark')):
                raise ValueError('请选择当前自选中的股票；ETF 请使用成分穿透研究')
            if code not in self.snapshot.get('instruments', {}):
                raise ValueError('请先取得该股票的一份有效行情快照，再补充独立研究')
            if self.research_jobs.get(code, {}).get('status') == 'loading':
                return False
            job_id = secrets.token_hex(8)
            self.research_jobs[code] = {'status':'loading','id':job_id,'started_at':now(),'stage':'读取公司研究证据'}
        threading.Thread(target=self.refresh_research, args=(code,job_id), daemon=True).start()
        return True

    def refresh_research(self, code, job_id):
        try:
            with self.lock:
                meta = dict(self.catalog[code])
                previous = json.loads(json.dumps(self.snapshot['instruments'][code]))
            result = enrich_stock_research(meta, {}, previous, force=True)['research_evidence']
            # Merge research into the latest price record while holding the same commit lock.
            with self.commit_lock:
                with self.lock:
                    current = self.catalog.get(code, {})
                    if (self.research_jobs.get(code, {}).get('id') != job_id or not current.get('watch')):
                        return
                    records = dict(self.snapshot.get('instruments', {}))
                    if code not in records:
                        return
                    records[code] = {**records[code], 'research_evidence':result}
                    snapshot = {**self.snapshot,'instruments':records}
                self.commit_snapshot(snapshot)
            with self.lock:
                states=[p['status'] for p in result['providers'].values()]
                self.research_jobs[code] = {'status':'ready','finished_at':now(),
                    'result':'ok' if all(x=='ok' for x in states) else 'partial' if any(x in ('ok','partial','retained') for x in states) else 'failed'}
        except Exception as exc:
            with self.lock:
                self.research_jobs[code] = {'status':'error','finished_at':now(),'error':research_error(exc)}

    def start_screening(self, payload):
        source, codes, market = payload.get('source'), payload.get('codes'), payload.get('market', 'CN')
        if source not in ('watch', 'etf') or market not in ('CN', 'HK', 'US'):
            raise ValueError('请选择股票池与市场')
        if not isinstance(codes, list) or not 1 <= len(codes) <= (50 if source == 'watch' else 3) or any(not isinstance(c, str) for c in codes) or len(set(codes)) != len(codes):
            raise ValueError('请选择1至50只股票，或1至3只自选ETF')
        with self.lock:
            if any(j.get('status') == 'loading' for j in self.screen_jobs.values()):
                raise RuntimeError('已有筛选任务正在补充数据，请完成后重试')
            selected = []
            for code in codes:
                meta = self.catalog.get(code)
                if not meta or not meta.get('watch') or meta.get('type') != ('stock' if source == 'watch' else 'etf'):
                    raise ValueError('仅可从当前自选股票或自选ETF中选择')
                if meta['market'] != market or source == 'etf' and market != 'CN':
                    raise ValueError('单次筛选限同一市场；ETF披露持股当前支持A股ETF')
                selected.append(dict(meta))
            job_id = secrets.token_hex(12)
            # Bound in-memory results; an in-progress job is never evicted.
            self.screen_jobs = dict(list(self.screen_jobs.items())[-2:])
            self.screen_jobs[job_id] = {'status': 'loading', 'stage': '核验股票池', 'done': 0, 'total': 0, 'started_at': now()}
        threading.Thread(target=self.prepare_screening, args=(job_id, source, selected, payload.get('refresh') is True), daemon=True).start()
        return job_id

    def prepare_screening(self, job_id, source, selected, refresh):
        try:
            with self.lock:
                snapshot = json.loads(json.dumps(self.snapshot))
                cache = json.loads(json.dumps(self.screening_cache))
            members, origins, disclosures, issues = {}, {}, [], {}
            if source == 'watch':
                members = {m['code']: m for m in selected}
            else:
                for etf in selected:
                    disclosure = snapshot.get('instruments', {}).get(etf['code'], {}).get('etf') or {}
                    try:
                        age = (dt.datetime.now(TZ).date() - dt.date.fromisoformat(disclosure.get('period', ''))).days
                    except (ValueError, TypeError):
                        age = 9999
                    if refresh or not disclosure.get('holdings') or not 0 <= age <= 220:
                        disclosure = load_holdings(etf['code'])
                    if not disclosure.get('holdings'):
                        raise ValueError(etf['name'] + '未返回披露持股，不能构建股票池')
                    disclosures.append({'code': etf['code'], 'name': etf['name'], 'period': disclosure.get('period'),
                                        'source': disclosure.get('source'), 'url': disclosure.get('url'), 'count': len(disclosure['holdings'])})
                    for holding in disclosure['holdings']:
                        meta = screening_member(holding)
                        if not meta:
                            issues[etf['code'] + ':' + str(holding.get('code'))] = '不属于当前可核验A股股票范围，已排除'
                            continue
                        members.setdefault(meta['code'], meta)
                        origins.setdefault(meta['code'], []).append({'etf': etf['code'], 'name': etf['name'], 'weight': holding.get('weight'), 'period': disclosure.get('period')})
            if not members or len(members) > 100:
                raise ValueError('去重股票池为空或超过100只；请减少ETF数量')
            records, errors = {}, {}
            with self.lock:
                self.screen_jobs[job_id].update(total=len(members), stage='补充行情与财务')
            def prepare(meta):
                code = meta['code']
                old = snapshot.get('instruments', {}).get(code) or cache.get(code, {}).get('record') or {}
                try:
                    day = dt.date.fromisoformat(old.get('as_of', ''))
                    fresh = 0 <= (dt.datetime.now(TZ).date() - day).days <= 7
                except (ValueError, TypeError):
                    fresh = False
                if not refresh and fresh and old.get('bars') and old.get('fundamentals'):
                    return meta, old, '复用带日期的公开快照'
                try:
                    verified, record = load_screening_record(meta, old)
                    return verified, record, '本次重新获取'
                except Exception as exc:
                    if old.get('bars'):
                        retained = json.loads(json.dumps(old))
                        retained.setdefault('research_errors', {})['refresh'] = str(exc)[:200]
                        return meta, retained, '本次更新失败，保留带日期的旧快照'
                    raise
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(prepare, m): m['code'] for m in members.values()}
                for future in concurrent.futures.as_completed(futures):
                    code = futures[future]
                    try:
                        meta, record, origin = future.result()
                        members[code], records[code] = meta, record
                        members[code]['data_origin'] = origin
                        if record.get('research_errors'):
                            errors[code] = record['research_errors']
                    except Exception as exc:
                        errors[code] = {'provider': str(exc)[:250]}
                    with self.lock:
                        self.screen_jobs[job_id]['done'] += 1
            # Screening records never join WATCH_CODES or the main risk/backtest universe.
            with self.lock:
                for code, record in records.items():
                    self.screening_cache[code] = {'meta': members[code], 'record': record}
                self.screening_cache = dict(list(self.screening_cache.items())[-200:])
                saved = {**self.snapshot, 'screening_cache': self.screening_cache}
            self.commit_snapshot(saved)
            result = {'catalog': list(members.values()), 'instruments': records,
                      'benchmark_instruments': {c:r for c,r in snapshot.get('instruments', {}).items() if c in BENCHMARK_CODES},
                      'external': snapshot.get('external', []), 'origins': origins, 'disclosures': disclosures,
                      'errors': errors, 'pool_issues': issues, 'source': source, 'fetched_at': now()}
            with self.lock:
                self.screen_jobs[job_id].update(status='ready', stage='数据准备完成', result=result, finished_at=now())
        except Exception as exc:
            with self.lock:
                self.screen_jobs[job_id].update(status='error', error=str(exc)[:300], finished_at=now())

    def start(self):
        with self.lock:
            if self.state['busy']:
                return False
            self.state.update(busy=True, done=0, total=1+sum(bool(m.get('watch') or m.get('benchmark')) for m in self.catalog.values()),
                              errors={}, quote_sources={}, successful_quote_sources=[], price_result=None,
                              quote_attempts=[], stage='准备刷新', started_at=now())
        try:
            threading.Thread(target=self.refresh, daemon=True).start()
        except RuntimeError:
            with self.lock:
                self.state.update(busy=False, stage='刷新任务未启动', price_result='failed',
                                  errors={'刷新服务': '无法启动后台刷新任务'}, last_refresh=now())
            raise
        return True

    def refresh(self):
        instruments, errors, quote_only, quote_sources = {}, {}, {}, {}
        successful_sources = set()
        attempts = []
        prices_published = False

        def record_attempt(entry):
            with self.lock:
                attempts.append(entry)

        def read_quotes(stage, target, load, *args, **kwargs):
            return traced_quote_call(record_attempt, stage, target, load, *args, **kwargs)

        try:
            with self.lock:
                self.state['quote_attempts'] = attempts
                previous = json.loads(json.dumps(self.snapshot))
                self.state['stage'] = '复核前一交易日收盘K线'
            active = self.active_metadata()
            cn_active = [m for m in active if m['market'] == 'CN']
            cn_assets = [(m['code'], m['name'], m.get('listed')) for m in cn_active]
            quote_symbols = [m['provider_symbol'] for m in cn_active] + [SYMBOLS[a[0]] for a in SECTOR_ASSETS] + [SHANGHAI_INDEX_SYMBOL]
            quote_minimum = {m['provider_symbol']: {
                'name': m['name'], 'type': m['type'],
                'timestamp': previous.get('instruments', {}).get(m['code'], {}).get('latest_quote', {}).get('timestamp'),
            } for m in cn_active}
            quote_minimum[SHANGHAI_INDEX_SYMBOL] = {
                'name': SHANGHAI_INDEX_ASSET[1],
                'timestamp': previous.get('shanghai_index', {}).get('latest_quote', {}).get('timestamp'),
            }
            quote_sources['初始报价'] = {}
            try:
                quotes = read_quotes('初始报价', 'A 股', load_cn_quotes, quote_symbols,
                                     issues=quote_sources['初始报价'], minimum=quote_minimum)
            except OSError as exc:
                errors['A股初始报价'] = str(exc)
                quotes = {}
            # The index must not disappear merely because a multi-symbol provider omitted it.
            # Retry it as a single, identity-checked symbol through the same source priority.
            if SHANGHAI_INDEX_SYMBOL not in quotes:
                quote_sources['上证指数独立报价'] = {}
                try:
                    index_quotes = read_quotes('上证指数独立报价', 'SH.000001', load_cn_quotes,
                                               [SHANGHAI_INDEX_SYMBOL],
                                               issues=quote_sources['上证指数独立报价'],
                                               minimum={SHANGHAI_INDEX_SYMBOL: quote_minimum[SHANGHAI_INDEX_SYMBOL]})
                    quotes.update(index_quotes)
                except OSError as exc:
                    errors['上证指数独立报价'] = str(exc)[:400]
            with self.lock:
                self.state.update(errors=dict(errors), quote_sources={phase: dict(issues) for phase, issues in quote_sources.items()})
            shanghai_index = None
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(read_quotes, 'A 股日线', a[0], load_asset, a, quotes,
                                       previous.get('instruments', {}).get(a[0])): a[0]
                           for a in cn_assets} if quotes else {}
                if quotes.get(SHANGHAI_INDEX_SYMBOL):
                    futures[pool.submit(read_quotes, 'A 股指数日线', 'SH.000001', load_asset,
                                        SHANGHAI_INDEX_ASSET, quotes, previous.get('shanghai_index'))] = 'SH.000001'
                futures.update({pool.submit(read_quotes, '自选日线', m['code'], load_international_asset, m,
                                            previous.get('instruments', {}).get(m['code'])): m['code']
                                for m in active if m['market'] != 'CN'})
                for future in concurrent.futures.as_completed(futures):
                    code = futures[future]
                    try:
                        key, record = future.result()
                        if code == 'SH.000001':
                            shanghai_index = record
                        else:
                            instruments[key] = record
                    except Exception as exc:
                        errors[code] = str(exc)[:400]
                        old = previous.get('shanghai_index', {}) if code == 'SH.000001' else previous.get('instruments', {}).get(code, {})
                        quote = quotes.get(SHANGHAI_INDEX_SYMBOL if code == 'SH.000001' else SYMBOLS.get(code))
                        expected_name = SHANGHAI_INDEX_ASSET[1] if code == 'SH.000001' else self.catalog[code]['name']
                        if (old.get('bars') and quote and quote.get('name') == expected_name
                                and quote['timestamp'] > (old.get('latest_quote', {}).get('timestamp') or '')
                                and quote['date'] >= old.get('as_of', '')):
                            retained = {**old, 'latest_quote': {**quote, 'quote_only': True}, 'live_error': errors[code]}
                            if code == 'SH.000001':
                                shanghai_index = retained
                            else:
                                quote_only[code] = retained
                    with self.lock:
                        self.state['done'] += 1
            shanghai_index = shanghai_index or previous.get('shanghai_index')
            reference = instruments.get('510300') or next((instruments[a[0]] for a in cn_assets if a[0] in instruments), None)
            reference_day = max((q['date'] for q in quotes.values()), default=dt.datetime.now(TZ).date().isoformat())
            target = max((b['date'] for b in (reference or {}).get('bars', []) if b['date'] < reference_day), default=None)
            previous_session = max(filter(None, (target, previous.get('previous_session'))), default=None)
            for code, record in instruments.items():
                if target and self.catalog[code]['market'] == 'CN':
                    verify_previous(record, previous.get('instruments', {}).get(code), target)
            if target and shanghai_index:
                verify_previous(shanghai_index, previous.get('shanghai_index'), target)
            with self.lock:
                self.state['stage'] = '更新当天实时日K'
            fresh_quotes, live_error = {}, None
            if quotes:
                quote_sources['二次报价'] = {}
                try:
                    fresh_quotes = read_quotes('二次报价', 'A 股', load_cn_quotes, quote_symbols,
                                               issues=quote_sources['二次报价'],
                                               minimum={**quote_minimum, **quotes}, require_bar=True)
                except OSError as exc:
                    live_error = str(exc)
                    errors['A股二次报价'] = live_error
            with self.lock:
                self.state.update(errors=dict(errors), quote_sources={phase: dict(issues) for phase, issues in quote_sources.items()})
            for code, record in instruments.items():
                if self.catalog[code]['market'] != 'CN':
                    continue
                quote = fresh_quotes.get(SYMBOLS[code])
                try:
                    if live_error:
                        raise ConnectionError(live_error)
                    if not quote:
                        raise ValueError('全部报价源均未返回该标的有效报价，详见行情源尝试')
                    patch_quote(record, quote)
                except Exception as exc:
                    retain_valid_history(record, exc, quote)
                    if not live_error:
                        errors[code + ':live'] = str(exc)[:200]
                old = previous.get('instruments', {}).get(code, {})
                for key in ['fundamentals', 'financial_history', 'announcements', 'etf', 'nav', 'flows', 'etf_flow', 'research_errors', 'research_fetched_at', 'research_evidence']:
                    if key in old:
                        record[key] = old[key]
            if shanghai_index:
                index_quote = fresh_quotes.get(SHANGHAI_INDEX_SYMBOL)
                try:
                    if live_error:
                        raise ConnectionError(live_error)
                    if not index_quote:
                        raise ValueError('全部报价源均未返回上证指数有效报价，详见行情源尝试')
                    patch_quote(shanghai_index, index_quote)
                except Exception as exc:
                    retain_valid_history(shanghai_index, exc, index_quote)
                    errors['SH.000001:live'] = str(exc)[:200]
            # Publish a detached price snapshot before slower research requests finish.
            # Charts can update immediately while all research keeps its own timestamps.
            price_records = {**instruments, **quote_only}
            if price_records:
                interim = {'schema_version': 4, 'data_kind': 'local', 'as_of': max(r['as_of'] for r in price_records.values()),
                           'closed_as_of': min(r.get('closed_as_of') or r['as_of'] for r in price_records.values()),
                           'previous_session': previous_session, 'fetched_at': now(), 'instruments': price_records, 'catalog': self.catalog_view(),
                           'shanghai_index': shanghai_index, 'external': previous.get('external', []),
                           'geopolitics': previous.get('geopolitics', {}),
                           'capital_flow_direction': previous.get('capital_flow_direction', {}),
                           'financial_news': previous.get('financial_news', {}),
                           'sectors': previous.get('sectors', []), 'errors': errors}
                self.commit_snapshot(json.loads(json.dumps(interim)))
                prices_published = True
                successful_sources.update(QUOTE_PROVIDER_NAMES.get(quote.get('source'))
                                          for quote in (*quotes.values(), *fresh_quotes.values()))
                successful_sources.update(record.get('history_provider') for record in instruments.values())
                successful_sources.discard(None)
            with self.lock:
                self.state.update(stage='可用行情已更新，正在补充研究数据' if prices_published else '补充财务、公告与产业证据',
                                  errors=dict(errors), successful_quote_sources=sorted(successful_sources))

            def research(asset):
                code, expected, _ = asset
                if code not in instruments:
                    return
                rec = instruments[code]
                old = previous.get('instruments', {}).get(code, {})
                age = 1e9
                try:
                    age = (dt.datetime.now(TZ) - dt.datetime.fromisoformat(old['research_fetched_at'])).total_seconds()
                except (KeyError, ValueError, TypeError):
                    pass
                if age < 21600 and not old.get('research_errors'):
                    for key in ['fundamentals', 'financial_history', 'announcements', 'etf', 'nav', 'flows', 'etf_flow', 'research_errors', 'research_fetched_at', 'research_evidence']:
                        if key in old:
                            rec[key] = old[key]
                else:
                    issues = {}
                    if self.catalog.get(code, {}).get('type') == 'etf':
                        try:
                            rec['etf'] = load_holdings(code)
                        except Exception as exc:
                            issues['holdings'] = str(exc)[:180]
                        try:
                            rec['announcements'] = load_announcements(code)
                        except Exception as exc:
                            issues['announcements'] = str(exc)[:180]
                        try:
                            rec['nav'] = load_nav(code)
                        except Exception as exc:
                            issues['nav'] = str(exc)[:180]
                    else:
                        for key, operation in [('financials', lambda: load_financials(code, expected, rec['latest_quote'])),
                                               ('announcements', lambda: load_announcements(code)), ('flows', lambda: load_flows(code))]:
                            try:
                                value = operation()
                                if key == 'financials':
                                    rec['fundamentals'], rec['financial_history'] = value
                                else:
                                    rec[key] = value
                            except Exception as exc:
                                issues[key] = str(exc)[:180]
                                # Preserve research with its original timestamps on a partial outage.
                                for old_key in {'financials': ['fundamentals', 'financial_history'], 'announcements': ['announcements'], 'flows': ['flows']}[key]:
                                    if old_key in old:
                                        rec[old_key] = old[old_key]
                    rec['research_errors'] = issues
                    rec['research_fetched_at'] = now()
                if self.catalog.get(code, {}).get('type') != 'etf' and age < 21600:
                    try:
                        rec['flows'] = load_flows(code)
                    except Exception as exc:
                        rec.setdefault('research_errors', {})['flows'] = str(exc)[:180]
                flow_map = {r['date']: r['netFlow'] for r in rec.get('flows', [])}
                for bar in rec['bars']:
                    bar['netFlow'] = flow_map.get(bar['date'])
                f = rec.get('fundamentals')
                if f and f.get('shares'):
                    cap = rec['latest_quote']['price'] * f['shares']
                    f.update(marketCap=cap / 1e8, pe=ratio(cap, f.get('profitTTM')) if (f.get('profitTTM') or 0) > 0 else None,
                             ps=ratio(cap, f.get('revenueTTM')) if (f.get('revenueTTM') or 0) > 0 else None,
                             pb=ratio(rec['latest_quote']['price'], f.get('bps')) if (f.get('bps') or 0) > 0 else None,
                             valuation_date=rec['latest_quote']['timestamp'])
                    denominator = f.get('floatShares') or f['shares']
                    turnovers = [100 * b['vol'] / denominator for b in rec['bars'][-60:] if b.get('completed')]
                    f['turnover3m'] = sum(turnovers) / len(turnovers) if len(turnovers) >= 40 else None
                    f['turnover_basis'] = '成交股数/最近披露流通A股本' if f.get('floatShares') else '成交股数/最近披露总股本'

            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                for _ in pool.map(research, cn_assets):
                    pass
            etf_codes = [m['code'] for m in active if m['market'] == 'CN' and m['type'] == 'etf' and m.get('watch')]
            with self.lock:
                self.state['stage'] = '更新自选ETF净申赎估算'
            refresh_etf_flows(instruments, previous.get('instruments', {}), etf_codes)
            for meta in active:
                if meta['market'] != 'CN' and meta['code'] in instruments:
                    try:
                        instruments[meta['code']]['fundamentals'], instruments[meta['code']]['financial_history'] = load_international_financials(meta)
                    except Exception as exc:
                        instruments[meta['code']].setdefault('research_errors', {})['financials'] = str(exc)[:180]
            stock_meta = [m for m in active if m['type']=='stock' and m['code'] in instruments]
            def supplement(meta):
                code=meta['code']
                enrich_stock_research(meta,instruments[code],previous.get('instruments',{}).get(code))
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(supplement,stock_meta))
            has_external_update = False
            try:
                prior_external = previous.get('external', [])
                external = merge_external(prior_external, read_quotes('外围日线', '', load_external, prior_external))
                fresh_external = [r for r in external if r.get('price') is not None and not r.get('error') and not r.get('retained')]
                has_external_update = bool(fresh_external)
                successful_sources.update(r['provider'] for r in fresh_external if r.get('provider'))
                for row in external:
                    if row.get('error'):
                        errors['外围:' + row['symbol']] = row['error']
            except Exception as exc:
                external = previous.get('external', [])
                errors['外围行情'] = str(exc)[:180]
            try:
                geopolitics = load_geopolitics({**previous.get('instruments', {}), **price_records}, active)
            except Exception as exc:
                geopolitics = {**previous.get('geopolitics', {}), 'error': str(exc)[:180]}
                errors['geopolitics'] = str(exc)[:180]
            try:
                capital_flow_direction = load_main_capital_flow_direction()
            except Exception as exc:
                capital_flow_direction = {**previous.get('capital_flow_direction', {}),
                                          'error': str(exc)[:180], 'retained': bool(previous.get('capital_flow_direction'))}
                errors['主力资金方向'] = str(exc)[:180]
            flow_by_code = {}
            for row in capital_flow_direction.get('stocks', []):
                match = re.search(r'\d{6}', str(row.get('stockcode') or row.get('innercode') or ''))
                if match:
                    flow_by_code[match.group()] = row
            for meta in active:
                if meta['market'] == 'CN' and meta['type'] == 'stock' and meta['code'] in instruments:
                    instruments[meta['code']]['main_capital_flow'] = flow_by_code.get(meta['code']) or {
                        'status': 'not_returned',
                        'reason': '本次接口未返回该股榜单行，不等于净流入为零',
                        'as_of': capital_flow_direction.get('as_of')}
            try:
                financial_news = load_daily_financial_news()
            except Exception as exc:
                financial_news = {**previous.get('financial_news', {}),
                                  'error': str(exc)[:180], 'retained': bool(previous.get('financial_news'))}
                errors['近三日财经新闻'] = str(exc)[:180]
            sectors = {s['code']: s for s in previous.get('sectors', [])}
            for a in SECTOR_ASSETS if fresh_quotes else []:
                try:
                    _, sector = read_quotes('板块日线', a[0], load_asset, a, fresh_quotes)
                    patch_quote(sector, fresh_quotes[SYMBOLS[a[0]]])
                    if sector['as_of'] >= sectors.get(a[0], {}).get('as_of', ''):
                        sectors[a[0]] = {'code': a[0], 'name': a[1], **sector}
                        if sector.get('history_provider'):
                            successful_sources.add(sector['history_provider'])
                except Exception as exc:
                    errors['sector:' + a[0]] = str(exc)[:180]
            snapshot = {'schema_version': 4, 'data_kind': 'local',
                        'as_of': max((r['as_of'] for r in instruments.values()), default=None),
                        'closed_as_of': min((r.get('closed_as_of') or r['as_of'] for r in instruments.values()), default=None),
                        'fetched_at': now(), 'previous_session': previous_session, 'shanghai_index': shanghai_index,
                        'external': external, 'geopolitics': geopolitics,
                        'capital_flow_direction': capital_flow_direction, 'financial_news': financial_news,
                        'sectors': list(sectors.values()),
                        'instruments': price_records, 'catalog': self.catalog_view(), 'errors': errors}
            # Keep the previous snapshot timestamp when no price observations were retrieved.
            if price_records or has_external_update:
                self.commit_snapshot(snapshot)
                prices_published = True
            elif ((geopolitics.get('method') == 'public-evidence-v2' and any(
                    row.get('news') or row.get('community', {}).get('post_count') or row.get('gap', {}).get('items')
                    for row in geopolitics.get('items', []))) or financial_news.get('method') == 'daily-financial-news-v1'
                    or capital_flow_direction.get('method') == 'main-capital-flow-direction-v1'):
                # News research can refresh independently. Preserve the price snapshot's original time.
                self.commit_snapshot({**previous, 'geopolitics': geopolitics,
                                      'capital_flow_direction': capital_flow_direction,
                                      'financial_news': financial_news, 'catalog': self.catalog_view()})
        except Exception as exc:
            errors['刷新任务'] = f'{type(exc).__name__}：{str(exc)[:380]}'
        finally:
            with self.lock:
                if not prices_published and not errors:
                    errors['刷新任务'] = '各行情源未返回可发布的价格'
                price_errors = any(key not in ('geopolitics', '主力资金方向', '近三日财经新闻') for key in errors)
                result = ('partial' if price_errors else 'ok') if prices_published else 'failed'
                finished_at = now()
                self.state.update(busy=False, stage='完成', errors=errors, quote_sources=quote_sources,
                                  successful_quote_sources=sorted(successful_sources) if prices_published else [],
                                  price_result=result, last_refresh=finished_at)

    def commit_snapshot(self, snapshot):
        with self.commit_lock:
            # Fresh market data remains usable even when local persistence is unavailable.
            with self.lock:
                if self.registry_activated or 'catalog' in snapshot:
                    self.registry_activated = True
                    enabled = {m['code'] for m in self.catalog.values() if m.get('watch') or m.get('benchmark')}
                    records = {c: r for c, r in self.snapshot.get('instruments', {}).items() if c in enabled}
                    for code, record in snapshot.get('instruments', {}).items():
                        if code not in enabled:
                            continue
                        old = records.get(code, {})
                        old_research=old.get('research_evidence')
                        if old_research and str(old_research.get('checked_at') or '')>str((record.get('research_evidence') or {}).get('checked_at') or ''):
                            record={**record,'research_evidence':old_research}
                        if record.get('latest_quote', {}).get('quote_only') and (
                                str(record['latest_quote'].get('timestamp') or '') <
                                str(old.get('latest_quote', {}).get('timestamp') or '')):
                            continue
                        if old.get('as_of') == record.get('as_of') and old.get('bars') and record.get('bars'):
                            old_bar, new_bar = old['bars'][-1], record['bars'][-1]
                            if ((old_bar.get('completed') is True and new_bar.get('completed') is False)
                                    or (old_bar.get('completed') == new_bar.get('completed')
                                        and str(old_bar.get('observed_at') or '') > str(new_bar.get('observed_at') or ''))):
                                continue
                        if (str(record.get('as_of') or '') >= str(old.get('as_of') or '')
                                and str(record.get('history_checked_at') or '') >= str(old.get('history_checked_at') or '')):
                            records[code] = record
                    self.data_revision += 1
                    snapshot = {**snapshot, 'instruments': records, 'catalog': self.catalog_view(), 'watchlist_revision': self.watchlist_revision,
                                'watchlist_defaults_version': WATCHLIST_DEFAULTS_VERSION, 'data_revision': self.data_revision}
                    snapshot['screening_cache'] = self.screening_cache
                    snapshot['as_of'] = max((r.get('as_of') for r in records.values() if r.get('as_of')), default=None)
                self.snapshot = snapshot
            payload = json.dumps(snapshot, ensure_ascii=False)
            candidates = list(dict.fromkeys([self.cache] + cache_locations(self.requested_cache)))
            failure = None
            for candidate in candidates:
                temp = None
                try:
                    candidate.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    # A unique 0600 file avoids stale/root-owned market-cache.tmp files
                    # and collisions between two local processes. Replace atomically.
                    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                                     prefix='.market-cache-', suffix='.tmp',
                                                     dir=candidate.parent, delete=False) as handle:
                        temp = Path(handle.name)
                        handle.write(payload)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temp, candidate)
                    self.cache = candidate
                    warning = ('已自动使用备用缓存目录：' + str(candidate.parent)
                               if candidate != self.requested_cache else None)
                    with self.lock:
                        self.state.update(cache_path=str(candidate), cache_warning=warning, cache_persisted=True)
                    return
                except OSError as exc:
                    failure = exc
                finally:
                    if temp is not None:
                        try:
                            temp.unlink(missing_ok=True)
                        except OSError:
                            pass
            warning = '行情已更新，但缓存无法写入；当前数据保留在内存，重启后需重新获取。' + str(failure)
            with self.lock:
                self.state.update(cache_path=None, cache_warning=warning, cache_persisted=False)


# Private, on-demand account reads. Never merge this response into DataStore or disk caches.
ACCOUNT_READ_LIMIT = threading.BoundedSemaphore(2)
ACCOUNT_MARKETS = {1:('HK','港股','Asia/Hong_Kong'),2:('US','美股','America/New_York'),
                   4:('HKCC','沪深股通','Asia/Shanghai'),6:('SG','新加坡','Asia/Singapore'),
                   8:('AU','澳大利亚','Australia/Sydney'),11:('MY','马来西亚','Asia/Kuala_Lumpur'),
                   12:('CA','加拿大','America/Toronto'),15:('JP','日本','Asia/Tokyo'),
                   18:('KR','韩国','Asia/Seoul')}
PENDING_ACCOUNT_ORDER_STATUSES = frozenset(('WAITING_SUBMIT','SUBMITTING','SUBMITTED','FILLED_PART',
                                           'CANCELLING_PART','CANCELLING_ALL'))
ACCOUNT_CURRENCIES = frozenset(('HKD','USD','CNY','SGD','JPY','AUD','CAD','MYR','KRW'))


class AccountReadError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def account_read_error(output):
    text = str(output).upper()
    if 'PERMISSION_DENIED' in text or '403' in text:
        return AccountReadError('permission_denied','富途拒绝账户读取权限（PERMISSION_DENIED / 403）；请核对授权账户及读取权限，行情 AppKey 通过测试不代表账户有权限')
    if any(key in text for key in ('UNAUTHORIZED','NOT LOGGED IN','401','TOKEN EXPIRED','LOGIN REQUIRED')):
        return AccountReadError('login_required','富途 CLI 账户会话不可用，请在运行服务的电脑执行 futu auth login')
    if 'UNKNOWN COMMAND' in text or 'UNKNOWN FLAG' in text:
        return AccountReadError('cli_outdated','当前富途 CLI 不支持账户读取命令，请更新官方 CLI')
    return AccountReadError('provider_failed','富途账户读取失败，请检查 CLI 连接与账户状态后重试；原始命令输出不回传页面')


def futu_account_command(executable, action, *, account=None, currency=None, market=None):
    # Fixed read-only commands. No user-supplied command, flag or executable is accepted.
    routes={'version':['version'],'auth':['auth','status'],'list':['account','list'],
            'funds':['account','funds'],'positions':['position'],'orders':['order','list']}
    if action not in routes:
        raise AccountReadError('invalid_action','不支持的账户读取操作')
    args=[executable,*routes[action]]
    if action in ('funds','positions','orders'):
        if not isinstance(account,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}',account):
            raise AccountReadError('invalid_account','账户标识无效')
        args+=['--account',account]
    if action=='funds':
        if currency not in ACCOUNT_CURRENCIES:
            raise AccountReadError('invalid_currency','不支持的资金展示币种')
        args+=['--currency',currency]
    if action=='orders':
        if market not in {entry[0] for entry in ACCOUNT_MARKETS.values()}:
            raise AccountReadError('invalid_market','不支持的订单市场')
        args+=['--market',market]
    args+=['--format','json','--source','skill']
    try:
        result=subprocess.run(args,capture_output=True,text=True,encoding='utf-8',timeout=35)
    except subprocess.TimeoutExpired:
        raise AccountReadError('timeout','富途账户读取超时（35 秒），请稍后重试') from None
    except OSError:
        raise AccountReadError('cli_unavailable','无法运行富途 CLI，请检查本机安装') from None
    if result.returncode:
        raise account_read_error(result.stderr or result.stdout)
    if action=='version':
        return None
    try:
        return json.loads(result.stdout)
    except (ValueError,TypeError):
        raise AccountReadError('invalid_response','富途账户接口未返回有效 JSON') from None


def futu_account_connection():
    executable=futu_cli_path()
    if not executable:
        raise AccountReadError('cli_missing','此电脑尚未安装富途 CLI。请按账户页指引安装，并运行 futu auth login 完成账户授权')
    futu_account_command(executable,'version')
    auth=futu_account_command(executable,'auth')
    if not isinstance(auth,dict) or not isinstance(auth.get('token'),dict) or auth['token'].get('status')!='logged in':
        raise AccountReadError('login_required','富途 CLI 尚未登录或会话已过期，请在运行服务的电脑执行 futu auth login')
    # Discard auth/account metadata; only business reads below are returned.
    return executable


def account_decimal(value):
    from decimal import Decimal, InvalidOperation
    if isinstance(value,bool) or value is None:
        return None
    try:
        number=Decimal(str(value))
        return format(number,'f') if number.is_finite() else None
    except (InvalidOperation,ValueError):
        return None


def normalize_futu_accounts(raw):
    if raw is None:
        raw=[]  # Official CLI prints a nil result slice as JSON null on a successful read.
    if not isinstance(raw,list) or any(not isinstance(r,dict) for r in raw):
        raise AccountReadError('invalid_response','富途账户清单格式无效')
    output,seen=[],set()
    for row in raw:
        account=str(row.get('account_id') or '')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}',account) or account in seen:
            continue
        seen.add(account)
        markets=row.get('enable_market') or []
        markets=[v for v in markets if type(v) is int] if isinstance(markets,list) else []
        output.append({'account_id':account,'display_id':'••••'+account[-4:],
            'type':clean_public_text(row.get('acc_type'),60),'name':clean_public_text(row.get('name'),100),
            'security_firm':clean_public_text(row.get('security_firm'),80),'markets':markets,
            'market_names':[ACCOUNT_MARKETS[v][1] if v in ACCOUNT_MARKETS else '未接入市场 '+str(v) for v in markets]})
    if raw and not output:
        raise AccountReadError('invalid_response','富途未返回可核验的账户标识')
    return output


def normalize_account_funds(raw,currency):
    if not isinstance(raw,dict) or raw.get('currency')!=currency:
        raise AccountReadError('invalid_response','资金响应缺少同一展示币种，未采用该数据')
    fields=('available_funds','cash','frozen_cash','power','max_withdrawal','total_assets','market_val')
    metrics={key:account_decimal(raw.get(key)) for key in fields}
    if not any(value is not None for value in metrics.values()):
        raise AccountReadError('invalid_response','富途未返回可用资金字段')
    return {'currency':currency,**metrics}


def normalize_account_positions(raw):
    if raw is None:
        raw=[]
    if not isinstance(raw,list) or any(not isinstance(r,dict) for r in raw):
        raise AccountReadError('invalid_response','富途持仓响应格式无效')
    output,skipped=[],0
    for row in raw:
        code=row.get('code')
        qty=account_decimal(row.get('qty'))
        if not isinstance(code,str) or not re.fullmatch(r'[A-Z]{2,8}\.[A-Za-z0-9_.-]{1,80}',code) or qty is None:
            skipped+=1;continue
        from decimal import Decimal
        if Decimal(qty)==0:
            continue
        item={'code':code,'name':clean_public_text(row.get('stock_name'),150),
              'currency':str(row.get('currency') or '未返回')[:10],
              'side':clean_public_text(row.get('position_side'),30),'qty':qty}
        for key in ('can_sell_qty','nominal_price','market_val','today_pl_val'):
            item[key]=account_decimal(row.get(key))
        for key in ('cost_price','pl_val','pl_ratio'):
            item[key]=account_decimal(row.get(key)) if row.get(key+'_valid') is True else None
        output.append(item)
    return {'items':output,'skipped':skipped}


def account_order_time(value):
    # Official create_time can use seconds, milliseconds, microseconds or nanoseconds.
    try:
        if isinstance(value,bool) or value is None:
            return None
        if isinstance(value,(int,float)) or isinstance(value,str) and re.fullmatch(r'\d{10,19}',value):
            from decimal import Decimal
            stamp=Decimal(str(value))
            if not stamp.is_finite() or stamp<=0:
                return None
            while stamp>=10**11:
                stamp/=1000
            whole=int(stamp)
            return dt.datetime.fromtimestamp(whole,dt.timezone.utc)+dt.timedelta(microseconds=int((stamp-whole)*1000000))
        instant=dt.datetime.fromisoformat(str(value).replace('Z','+00:00'))
        return instant if instant.tzinfo else None  # Never guess a timezone for a naive timestamp.
    except (ValueError,TypeError,OSError,OverflowError):
        return None


def account_market_day(instant,market):
    zone=next(entry[2] for entry in ACCOUNT_MARKETS.values() if entry[0]==market)
    if market in ('HK','US','HKCC','CA'):
        return quote_day(instant,'America/New_York' if market=='CA' else zone).isoformat()
    if market in ('SG','MY'):
        return instant.astimezone(TZ).date().isoformat()
    if market in ('JP','KR'):
        return instant.astimezone(dt.timezone(dt.timedelta(hours=9))).date().isoformat()
    try:
        from zoneinfo import ZoneInfo
        return instant.astimezone(ZoneInfo(zone)).date().isoformat()
    except (ImportError,KeyError):
        raise AccountReadError('timezone_unavailable','此电脑缺少澳大利亚时区信息，无法判断当日订单；可安装 Python tzdata') from None


def normalize_pending_orders(raw,market,*,current=None):
    current=current or dt.datetime.now(dt.timezone.utc)
    day=account_market_day(current,market)
    if raw is None:
        raw=[]
    if not isinstance(raw,list) or any(not isinstance(r,dict) for r in raw):
        raise AccountReadError('invalid_response','富途当前订单响应格式无效')
    items,unclassified,seen=[],0,set()
    for row in raw:
        status=row.get('status') or row.get('order_status')
        if status not in PENDING_ACCOUNT_ORDER_STATUSES:
            if status not in ('FILLED_ALL','CANCELLED_PART','CANCELLED_ALL','FAILED','DISABLED','DELETED'):
                unclassified+=1
            continue
        instant=account_order_time(row.get('create_time'))
        if instant is None or instant>current:
            unclassified+=1;continue
        if account_market_day(instant,market)!=day:
            continue
        symbol=row.get('symbol') or row.get('code')
        order=str(row.get('order_id') or '')
        qty=account_decimal(row.get('qty'))
        filled=account_decimal(row.get('filled_qty',row.get('dealt_qty')))
        if (not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',order) or not isinstance(symbol,str)
                or not re.fullmatch(r'[A-Z]{2,8}\.[A-Za-z0-9_.-]{1,80}',symbol) or qty is None):
            unclassified+=1;continue
        from decimal import Decimal
        if Decimal(qty)<=0 or filled is not None and (Decimal(filled)<0 or Decimal(filled)>=Decimal(qty)):
            continue
        prefix=symbol.split('.')[0]
        if prefix not in ({'SH','SZ','BJ','HKCC'} if market=='HKCC' else {market}):
            unclassified+=1;continue
        identity=(market,order)
        if identity in seen:
            continue
        seen.add(identity)
        items.append({'order_id':order,'symbol':symbol,'name':clean_public_text(row.get('stock_name'),150),
            'market':market,'side':clean_public_text(row.get('side') or row.get('trd_side'),30),
            'type':clean_public_text(row.get('type') or row.get('order_type'),40),'status':status,
            'price':account_decimal(row.get('price')),'qty':qty,'filled_qty':filled,
            'remaining_qty':format(Decimal(qty)-Decimal(filled),'f') if filled is not None else None,
            'created_at':instant.isoformat(),'local_date':day})
    return {'items':sorted(items,key=lambda r:r['created_at'],reverse=True),'unclassified':unclassified,
            'market':market,'local_date':day,'timezone':next(e[2] for e in ACCOUNT_MARKETS.values() if e[0]==market)}


def read_futu_account(payload):
    action=payload.get('action','list')
    if action not in ('list','snapshot'):
        raise AccountReadError('invalid_action','仅支持账户清单与账户概览读取')
    if not ACCOUNT_READ_LIMIT.acquire(blocking=False):
        raise AccountReadError('busy','账户读取正在进行，请稍后重试')
    try:
        executable=futu_account_connection()
        accounts=normalize_futu_accounts(futu_account_command(executable,'list'))
        if action=='list':
            return {'accounts':accounts,'checked_at':now(),'source':'富途官方 CLI / OAuth'}
        account=payload.get('account_id')
        selected=next((a for a in accounts if a['account_id']==account),None)
        if selected is None:
            raise AccountReadError('invalid_account','该账户不在当前富途授权清单中，请重新读取账户')
        currency=payload.get('currency','HKD')
        if currency not in ACCOUNT_CURRENCIES:
            raise AccountReadError('invalid_currency','不支持的资金展示币种')
        sections={}
        def load(key,action,**kwargs):
            started=now()
            try:
                raw=futu_account_command(executable,action,account=account,**kwargs)
                value=normalize_account_funds(raw,currency) if action=='funds' else normalize_account_positions(raw) if action=='positions' else normalize_pending_orders(raw,kwargs['market'])
                return key,{'ok':True,'data':value,'checked_at':now(),'requested_at':started}
            except AccountReadError as exc:
                return key,{'ok':False,'error':str(exc),'code':exc.code,'checked_at':now()}
        operations=[('funds','funds',{'currency':currency}),('positions','positions',{})]
        operations += [('orders:'+ACCOUNT_MARKETS[v][0],'orders',{'market':ACCOUNT_MARKETS[v][0]}) for v in dict.fromkeys(selected['markets']) if v in ACCOUNT_MARKETS]
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            tasks=[pool.submit(load,key,operation,**kwargs) for key,operation,kwargs in operations]
            sections.update(task.result() for task in tasks)
        unsupported=[v for v in selected['markets'] if v not in ACCOUNT_MARKETS]
        return {'account':selected,'currency':currency,'sections':sections,'checked_at':now(),
                'source':'富途官方 CLI / OAuth','order_date_basis':'按各市场交易所当地日期筛选今日新建、仍在途或部分成交的订单',
                'unsupported_order_markets':unsupported,'order_markets_missing':not bool(selected['markets'])}
    finally:
        ACCOUNT_READ_LIMIT.release()


class LocalHTTPServer(ThreadingHTTPServer):
    def __init__(self, address, handler):
        host, _ = address
        if ':' in host:
            self.address_family = socket.AF_INET6
        self.listen_host = host
        super().__init__(address, handler)

    def local_url(self):
        host = {'': '127.0.0.1', '0.0.0.0': '127.0.0.1', '::': '::1'}.get(self.listen_host, self.listen_host)
        if ':' in host:
            host = f'[{host}]'
        return f'http://{host}:{self.server_port}/'


class Handler(BaseHTTPRequestHandler):
    server_version = 'RiskLensLocal/0.9.0'

    def log_message(self, format, *args):
        if self.path not in ['/api/status', '/api/snapshot']:
            super().log_message(format, *args)

    def send(self, payload, kind='application/json; charset=utf-8', status=200):
        body = json.dumps(payload, ensure_ascii=False).encode() if isinstance(payload, dict) else payload
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(body)

    def is_page_request(self):
        site = self.headers.get('Sec-Fetch-Site')
        if site not in (None, 'same-origin'):
            return False
        origin = self.headers.get('Origin')
        if origin is None:
            return True
        try:
            url = urllib.parse.urlsplit(origin)
            if (url.scheme not in ('http', 'https') or not url.hostname or url.username is not None
                    or url.path or url.query or url.fragment):
                return False
        except ValueError:
            return False
        # Reverse proxies can forward the public host when they rewrite Host.
        return site == 'same-origin' or url.netloc.lower() in (
            self.headers.get('Host', '').lower(), self.headers.get('X-Forwarded-Host', '').strip().lower())

    def market_key_statuses(self):
        statuses = {'ifind': {'available': True, **ifind_connection_status()}}
        statuses.update({provider: {'available': True, **market_key_status(provider)}
                         for provider in MARKET_KEY_SETTINGS})
        return statuses

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == '/api/session':
            if not self.is_page_request():
                return self.send({'error': '仅允许当前页面发起操作'}, status=403)
            return self.send({'token': TOKEN})
        if path == '/api/screening':
            job_id = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('id', [''])[0]
            with self.server.store.lock:
                job = json.loads(json.dumps(self.server.store.screen_jobs.get(job_id)))
            return self.send(job if job else {'error': '筛选任务不存在或已过期'}, status=200 if job else 404)
        if path == '/api/search':
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                rows = search_securities(params.get('q', [''])[0], params.get('market', ['ALL'])[0])
                return self.send({'results': rows, 'source': ' / '.join(sorted({r['search_source'] for r in rows})),
                                  'fetched_at': now()})
            except ValueError as exc:
                return self.send({'error': str(exc)}, status=400)
            except Exception as exc:
                return self.send({'error': str(exc)[:250]}, status=502)
        if path == '/api/status':
            with self.server.store.lock:
                index_ready = bool(self.server.store.snapshot.get('shanghai_index', {}).get('bars'))
                result = {**self.server.store.state, 'coverage': len(self.server.store.snapshot['instruments']) + int(index_ready),
                          'total': 1 + sum(bool(m.get('watch') or m.get('benchmark')) for m in self.server.store.catalog.values()),
                          'as_of': self.server.store.snapshot.get('as_of'),
                          'closed_as_of': self.server.store.snapshot.get('closed_as_of'),
                          'fetched_at': self.server.store.snapshot.get('fetched_at'), 'environment': 'local-server', 'data_revision': self.server.store.data_revision, 'watchlist_revision': self.server.store.watchlist_revision, 'asset_jobs': dict(self.server.store.asset_jobs), 'research_jobs': dict(self.server.store.research_jobs)}
                result['quote_attempts'] = list(result.get('quote_attempts', []))
            result['market_keys'] = self.market_key_statuses()
            result['ifind'] = result['market_keys']['ifind']
            return self.send(result)
        if path == '/api/snapshot':
            with self.server.store.lock:
                result = {**{k:v for k,v in self.server.store.snapshot.items() if k != 'screening_cache'}, 'catalog': self.server.store.catalog_view(), 'watchlist_revision': self.server.store.watchlist_revision, 'data_revision': self.server.store.data_revision}
                result['external'] = [{**r, 'weight': RISK_WEIGHTS.get(r.get('symbol'), 0), 'returns': external_changes(r.get('history', []), r.get('kind'))} for r in result.get('external', [])]
            return self.send(result)
        # Deliberate static allowlist: never serve source, cache, credentials or .git.
        name = 'index.html' if path == '/' else path.lstrip('/')
        if name not in ['index.html', 'styles.css', 'workbench.css', 'data.js', 'engine.js', 'app.js',
                        'views.js', 'research-views.js', 'strategy-views.js', 'local-connector.js', 'bootstrap.js',
                        'lightweight-charts.js', 'lightweight-charts.LICENSE.txt', 'interactive-chart.js', 'evidence-views.js',
                        'user-state.js', 'record-ui.js', 'themes.css', 'watchlist-manager.js', 'watchlist-manager.css', 'factor-screening.js', 'factor-screening.css', 'risk-engine.js', 'risk-views.js', 'risk.css', 'market-cards.js', 'market-cards.css', 'wyckoff-engine.js', 'wyckoff-views.js', 'wyckoff.css', 'stock-research.js', 'stock-research.css', 'futu-account.js', 'futu-account.css', 'install_futu_cli.py']:
            return self.send({'error': 'Not found'}, status=404)
        embedded = globals().get('EMBEDDED_ASSETS', {})
        if name in embedded:
            text = embedded[name]
        else:
            text = (ROOT / ('tools' if name == 'install_futu_cli.py' else 'dist') / name).read_text(encoding='utf-8')
        if name == 'index.html':
            text = text.replace('</head>', '<script>window.RISKLENS_LOCAL=true;window.RISKLENS_TOKEN=' + json.dumps(TOKEN) + ';</script></head>')
        if name == 'install_futu_cli.py':
            return self.send(text.encode('utf-8'), 'application/octet-stream')
        kind = 'text/html' if name.endswith('.html') else 'text/css' if name.endswith('.css') else 'text/plain' if name.endswith('.txt') else 'application/javascript'
        self.send(text.encode(), kind + '; charset=utf-8')

    def do_POST(self):
        key_provider = MARKET_KEY_TEST_PATHS.get(self.path)
        if not key_provider and self.path not in ('/api/refresh', '/api/watchlist/add', '/api/watchlist/remove', '/api/watchlist/refresh', '/api/screening/start', '/api/research/refresh', '/api/account/read'):
            return self.send({'error': 'Not found'}, status=404)
        if not self.is_page_request():
            return self.send({'error': '仅允许当前页面发起操作'}, status=403)
        if not secrets.compare_digest(self.headers.get('X-RiskLens-Token', '').encode('utf-8'), TOKEN.encode('ascii')):
            return self.send({'error': '页面会话已失效，请刷新页面后重试', 'code': 'stale_session'}, status=403)
        if self.path == '/api/refresh':
            try:
                started = self.server.store.start()
            except RuntimeError:
                return self.send({'error': '本地服务无法启动后台刷新任务，请重启后重试'}, status=503)
            return self.send({'started': started}, status=202 if started else 200)
        try:
            length = int(self.headers.get('Content-Length', 0))
            if not 0 < length <= (16384 if key_provider == 'futu' else 4096):
                raise ValueError('请求体长度无效')
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError('需要JSON对象')
            if key_provider:
                result = test_ifind_connection(payload) if key_provider == 'ifind' else test_market_key(key_provider, payload)
                result['market_keys'] = self.market_key_statuses()
                return self.send(result)
            store = self.server.store
            if self.path == '/api/account/read':
                try:
                    return self.send(read_futu_account(payload))
                except AccountReadError as exc:
                    return self.send({'error':str(exc),'code':exc.code},status=409 if exc.code=='busy' else 400 if exc.code.startswith('invalid_') else 502)
            if self.path == '/api/research/refresh':
                started = store.start_research(payload.get('code'))
                return self.send({'started':started},status=202 if started else 200)
            if self.path == '/api/screening/start':
                return self.send({'id': store.start_screening(payload)}, status=202)
            if self.path == '/api/watchlist/add':
                asset = store.add_watch(payload.get('market'), payload.get('symbol'), payload.get('expected_revision'))
                return self.send({'asset': asset, 'revision': store.watchlist_revision, 'started': True}, status=202)
            if self.path == '/api/watchlist/remove':
                store.remove_watch(payload.get('code'), payload.get('expected_revision'))
                return self.send({'removed': payload['code'], 'revision': store.watchlist_revision})
            started = store.start_asset(payload.get('code'))
            return self.send({'started': started}, status=202 if started else 200)
        except RuntimeError as exc:
            return self.send({'error': str(exc)}, status=409)
        except (ValueError, TypeError, KeyError) as exc:
            return self.send({'error': str(exc)}, status=400)
        except Exception as exc:
            if key_provider:
                label = 'iFinD' if key_provider == 'ifind' else MARKET_KEY_SETTINGS[key_provider][0]
                return self.send({'error': f'{label} 测试未完成，请检查本机连接后重试'}, status=502)
            return self.send({'error': str(exc)[:300]}, status=502)


def main():
    global PROXY_MODE
    parser = argparse.ArgumentParser(description='观澜本地研究环境（行情、公司研究与富途账户查询）')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--cache', default=str(Path.home() / '.risklens' / 'market-cache.json'))
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--no-refresh', action='store_true')
    parser.add_argument('--proxy-mode', choices=('auto', 'system', 'direct'), default='auto',
                        help='auto：本机代理拒绝连接时重试直连；system：只按系统设置；direct：始终直连')
    parser.add_argument('--strictPort', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    PROXY_MODE = args.proxy_mode
    store = DataStore(args.cache)
    server = LocalHTTPServer((args.host, args.port), Handler)
    server.store = store
    if not args.no_refresh:
        store.start()
    url = server.local_url()
    print('观澜本地研究环境：' + url, flush=True)
    print('先复核前日收盘，再刷新当天K线；财务、资金、公告及ETF证据按来源更新。Ctrl+C停止。', flush=True)
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()




EMBEDDED_ASSETS = json.loads('{"index.html": "<!doctype html>\\n<html lang=\\"zh-CN\\">\\n<head>\\n  <meta charset=\\"UTF-8\\">\\n  <meta name=\\"viewport\\" content=\\"width=device-width,initial-scale=1\\">\\n  <meta name=\\"theme-color\\" content=\\"#087f74\\">\\n  <meta name=\\"description\\" content=\\"观澜 A股市场、个股、情绪、估值与多因子研究工作台。含可导入数据快照的笑哭脸研究回测。\\">\\n  <title>观澜 · A股研究与风控工作台</title>\\n  <script src=\\"user-state.js\\"></script>\\n  <link rel=\\"stylesheet\\" href=\\"styles.css\\"><link rel=\\"stylesheet\\" href=\\"workbench.css\\"><link rel=\\"stylesheet\\" href=\\"themes.css\\"><link rel=\\"stylesheet\\" href=\\"risk.css\\"><link rel=\\"stylesheet\\" href=\\"market-cards.css\\"><link rel=\\"stylesheet\\" href=\\"watchlist-manager.css\\"><link rel=\\"stylesheet\\" href=\\"factor-screening.css\\"><link rel=\\"stylesheet\\" href=\\"wyckoff.css\\"><link rel=\\"stylesheet\\" href=\\"stock-research.css\\"><link rel=\\"stylesheet\\" href=\\"futu-account.css\\">\\n</head>\\n<body>\\n  <aside id=\\"sidebar\\" class=\\"sidebar\\"></aside>\\n  <div class=\\"app\\">\\n    <header class=\\"topbar\\">\\n      <button class=\\"icon-button mobile-menu\\" aria-label=\\"展开导航\\" onclick=\\"document.body.classList.toggle(\'menu-open\')\\">☰</button>\\n      <div class=\\"breadcrumb\\">工作台 <span>/</span> <strong id=\\"crumb\\">风险总览</strong></div>\\n      <div class=\\"top-tools\\"><label class=\\"search-box\\"><span id=\\"search-icon\\"></span><input id=\\"global-search\\" placeholder=\\"搜索股票 / 代码 / 行业\\" aria-label=\\"搜索股票\\"></label><span id=\\"data-status\\" class=\\"demo-tag\\"><i></i>合成演示数据</span><button class=\\"btn small\\" id=\\"mode-toggle\\" onclick=\\"switchMode()\\">切换快照模式</button><button class=\\"btn small\\" id=\\"local-refresh\\" hidden onclick=\\"refreshLocalData()\\">刷新行情</button><label class=\\"theme-select\\"><span>风格</span><select id=\\"theme-select\\" aria-label=\\"网站风格\\" onchange=\\"setWebsiteTheme(this.value)\\"><option value=\\"light\\">明亮</option><option value=\\"polymarket\\">Polymarket 深色</option></select></label><span class=\\"avatar\\">AL</span></div>\\n    </header>\\n    <main id=\\"main\\" tabindex=\\"-1\\"></main>\\n    <footer>观澜 RISK LENS <span>研究工作台 v0.9.0 · 市场 / 自选 / 情绪 / 估值 / 因子 / 信号 · 数据模式与来源请以页内标注为准</span></footer>\\n  </div>\\n  <div id=\\"toast\\" class=\\"toast\\" role=\\"status\\" aria-live=\\"polite\\"></div>\\n  <dialog id=\\"dialog\\"></dialog>\\n  <script src=\\"data.js\\"></script><script src=\\"engine.js\\"></script><script src=\\"lightweight-charts.js\\"></script><script src=\\"interactive-chart.js\\"></script><script src=\\"app.js\\"></script><script src=\\"views.js\\"></script><script src=\\"local-connector.js\\"></script><script src=\\"research-views.js\\"></script><script src=\\"strategy-views.js\\"></script><script src=\\"record-ui.js\\"></script><script src=\\"evidence-views.js\\"></script><script src=\\"stock-research.js\\"></script><script src=\\"futu-account.js\\"></script><script src=\\"risk-engine.js\\"></script><script src=\\"risk-views.js\\"></script><script src=\\"market-cards.js\\"></script><script src=\\"watchlist-manager.js\\"></script><script src=\\"factor-screening.js\\"></script><script src=\\"wyckoff-engine.js\\"></script><script src=\\"wyckoff-views.js\\"></script><script src=\\"bootstrap.js\\"></script>\\n</body>\\n</html>\\n", "styles.css": ":root{--bg:#f5f7fa;--surface:#fff;--text:#15243d;--muted:#728096;--line:#e7edf1;--teal:#087f74;--teal-soft:#e9f5f2;--red:#df554e;--red-soft:#fff0ee;--orange:#bf791e;--orange-soft:#fff6e8;--green:#168775;--blue:#557ba4;--sidebar:206px}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font-family:Inter,-apple-system,BlinkMacSystemFont,\\"Segoe UI\\",\\"PingFang SC\\",\\"Microsoft YaHei\\",sans-serif;font-size:14px;line-height:1.6;-webkit-font-smoothing:antialiased}button,input,select,textarea{font:inherit;color:inherit}button{cursor:pointer}button,a,input,select,textarea{outline-offset:4px}button:focus-visible,a:focus-visible{outline:2px solid var(--teal)}a{color:var(--teal);text-decoration:none}button{border:0;background:none}svg{vertical-align:middle}h1,h2,h3,p{margin:0}h1{font-size:28px;letter-spacing:-.8px;font-weight:700;line-height:1.35}h2{font-size:16px;letter-spacing:-.2px}h3{font-size:14px}small,.small{font-size:12px}strong{font-weight:600}.muted{color:var(--muted)}.positive{color:var(--red)}.negative{color:var(--green)}.teal{color:var(--teal)}.orange{color:var(--orange)}.red{color:var(--red)}.num{font-variant-numeric:tabular-nums;letter-spacing:-.4px}.sidebar{width:var(--sidebar);height:100vh;position:fixed;inset:0 auto 0 0;background:#fff;border-right:1px solid var(--line);z-index:30;display:flex;flex-direction:column}.brand{display:flex;gap:11px;align-items:center;padding:27px 25px 34px}.brand-mark{width:36px;height:38px;color:var(--teal)}.brand-name{font-size:25px;font-weight:750;line-height:1.1;letter-spacing:3px}.brand-sub{font-size:9px;letter-spacing:2px;margin-top:5px;color:#6d7d8f}.nav-label{font-size:10px;color:#9aa7b4;letter-spacing:1.3px;padding:0 27px 11px}.nav-item{display:flex;align-items:center;gap:13px;width:calc(100% - 20px);padding:13px 17px;margin:3px 10px;border-radius:6px;text-align:left;color:#58667c;font-size:14px}.nav-item svg{width:19px;height:19px}.nav-item:hover{background:#f5f8fa}.nav-item.active{background:var(--teal-soft);color:var(--teal);font-weight:650;position:relative}.nav-item.active:before{content:\\"\\";position:absolute;left:-10px;top:9px;bottom:9px;width:3px;background:var(--teal)}.sidebar-bottom{margin-top:auto;padding:20px 23px;border-top:1px solid var(--line)}.sidebar-bottom .mini-dot{margin-right:6px}.sidebar-bottom p{font-size:11px;color:var(--muted);margin-top:6px}.app{margin-left:var(--sidebar);min-height:100vh}.topbar{height:64px;display:flex;align-items:center;justify-content:space-between;padding:0 28px;background:#fff;border-bottom:1px solid var(--line);gap:16px}.breadcrumb{font-size:12px;color:var(--muted);white-space:nowrap}.breadcrumb span{padding:0 13px;color:#b4bfca}.breadcrumb strong{color:var(--text)}.top-tools{display:flex;gap:20px;align-items:center}.search-box{display:flex;align-items:center;gap:9px;background:#f8fafb;border:1px solid var(--line);border-radius:6px;padding:7px 11px}.search-box input{background:none;border:0;width:215px;font-size:12px;outline:none}.search-box svg{width:15px;height:15px;color:var(--muted)}.demo-tag{font-size:11px;color:var(--orange);white-space:nowrap}.demo-tag i,.mini-dot{display:inline-block;width:6px;height:6px;border-radius:50%;background:currentColor}.avatar{background:#f0f3f6;border:1px solid var(--line);width:29px;height:29px;display:grid;place-items:center;font-size:10px;color:#698094;border-radius:50%}main{padding:20px 28px 30px;min-height:calc(100vh - 110px)}.market-strip{display:grid;grid-template-columns:repeat(5,1fr);background:#fff;border:1px solid var(--line);border-radius:8px;margin-bottom:25px;overflow:hidden}.market-tile{padding:12px 15px;border-right:1px solid var(--line);display:flex;justify-content:space-between;gap:10px;align-items:center}.market-tile:last-child{border:0}.market-tile strong{font-size:12px}.market-tile .value{font-size:12px;white-space:nowrap}.market-tile .mini-spark{width:40px;height:22px}.page-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:22px;gap:16px}.page-head p{color:var(--muted);font-size:13px;margin-top:6px}.head-actions,.actions{display:flex;align-items:center;gap:9px;flex-wrap:wrap}.btn{display:inline-flex;align-items:center;justify-content:center;gap:7px;padding:8px 13px;font-size:12px;font-weight:550;border:1px solid #dce5e9;background:#fff;border-radius:6px;white-space:nowrap;min-height:35px}.btn svg{width:15px;height:15px}.btn:hover{background:#f6f9f9;border-color:#b4cdc8}.btn.primary{background:var(--teal);border-color:var(--teal);color:#fff}.btn.primary:hover{background:#056c62}.btn.soft{background:var(--teal-soft);border-color:transparent;color:var(--teal)}.btn.danger{color:var(--red)}.btn:disabled{opacity:.5;cursor:not-allowed}.btn.small{padding:5px 9px;min-height:28px;font-size:11px}.text-button{color:var(--teal);font-size:12px;display:inline-flex;align-items:center;gap:4px}.text-button svg{width:13px;height:13px}.metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:18px}.metric{background:#fff;border:1px solid var(--line);border-radius:8px;padding:18px 19px;position:relative;overflow:hidden;min-height:128px}.metric-label{font-size:12px;color:#627088;display:flex;gap:7px;align-items:center}.metric-value{font-size:29px;font-weight:660;line-height:1.3;margin:9px 0 8px;letter-spacing:-1px;white-space:nowrap}.metric-foot{font-size:11px;color:var(--muted)}.metric-foot b{font-weight:550}.metric-spark{position:absolute;right:16px;top:42px;opacity:.8}.metric .status-word{font-size:27px;color:var(--orange)}.panel{border:1px solid var(--line);border-radius:9px;background:#fff;overflow:hidden}.panel-head{padding:17px 20px;display:flex;justify-content:space-between;align-items:center;gap:12px;border-bottom:1px solid var(--line)}.panel-head.no-line{border:0;padding-bottom:5px}.panel-body{padding:19px 20px}.panel-note{font-size:11px;color:var(--muted);padding:0 20px 14px}.grid-main{display:grid;grid-template-columns:minmax(0,2.1fr) minmax(280px,1fr);gap:18px;margin-bottom:18px}.grid-two{display:grid;grid-template-columns:1fr 1fr;gap:18px;margin-bottom:18px}.grid-three{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin-bottom:18px}.span-all{grid-column:1/-1}.tabs{display:flex;align-items:center;gap:20px;border-bottom:1px solid var(--line);padding:0 20px;overflow:auto}.tab{padding:13px 0;color:var(--muted);font-size:12px;border-bottom:2px solid transparent;white-space:nowrap}.tab.active{color:var(--teal);border-color:var(--teal);font-weight:650}.segmented{display:flex;gap:3px;align-items:center;flex-wrap:wrap}.segmented button{font-size:11px;padding:5px 9px;color:var(--muted);border-radius:4px}.segmented button.active{color:var(--teal);background:var(--teal-soft);font-weight:600}.chart-wrap{padding:9px 17px 3px}.chart{width:100%;display:block;overflow:visible}.chart text{font-family:inherit;font-size:10px;fill:#8a96a6}.chart .grid{stroke:#edf1f4;stroke-width:1}.chart-tip{fill:#fff;stroke:#dce8e4}.legend{display:flex;align-items:center;gap:19px;padding:10px 21px 2px;font-size:11px;color:var(--muted);flex-wrap:wrap}.legend i{display:inline-block;width:17px;height:3px;background:var(--teal);margin-right:6px;vertical-align:middle}.legend .dashed{height:0;border-top:2px dashed #9daabb;background:none}.alert-row{padding:15px 18px;border-bottom:1px solid var(--line);display:flex;align-items:flex-start;gap:11px;text-align:left;width:100%}.alert-row:last-child{border:0}.alert-row:hover{background:#fbfcfd}.alert-mark{width:3px;align-self:stretch;border-radius:3px;background:var(--orange)}.alert-content{flex:1;min-width:0}.alert-content p{font-size:11px;color:var(--muted);margin-top:5px}.alert-content strong{font-size:12px}.alert-content small{float:right;color:#95a0ad;font-size:10px}.pill{display:inline-flex;align-items:center;gap:4px;padding:3px 7px;border-radius:4px;font-size:10px;font-weight:550;line-height:1.5;white-space:nowrap}.pill.warn{color:#a76b1e;background:var(--orange-soft)}.pill.danger{color:#c54e49;background:var(--red-soft)}.pill.good{color:var(--teal);background:var(--teal-soft)}.pill.neutral{color:#77859a;background:#f0f3f6}.table-wrap{overflow:auto}table{width:100%;border-collapse:collapse;white-space:nowrap;font-size:12px}th{text-align:left;background:#f8fafc;color:#7c8a9c;font-weight:500;font-size:10px;padding:11px 18px;border-bottom:1px solid var(--line)}td{padding:13px 18px;border-bottom:1px solid #eef2f5}tbody tr:last-child td{border-bottom:0}tbody tr:hover{background:#fafcfc}.stock-name{font-size:12px;font-weight:650;color:var(--text)}.stock-code{font-size:10px;color:var(--muted);margin-left:7px}.stock-link{text-align:left;padding:0}.stock-link:hover .stock-name{color:var(--teal)}.strength-bars{display:inline-flex;gap:3px;align-items:center}.strength-bars i{width:4px;height:12px;border-radius:1px;background:#e3e9ed}.strength-bars i.on{background:var(--teal)}.strength-bars i:nth-child(2){height:15px}.strength-bars i:nth-child(4){height:16px}.face{display:inline-flex;align-items:center;gap:5px;font-size:11px}.face svg{width:18px;height:18px}.toolbar{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:16px;flex-wrap:wrap}.filter-tabs{display:flex;gap:8px;flex-wrap:wrap}.filter-chip{border:1px solid var(--line);background:#fff;color:var(--muted);padding:6px 12px;font-size:12px;border-radius:5px}.filter-chip.active{border-color:#badad2;color:var(--teal);background:var(--teal-soft)}input,select,textarea{border:1px solid #dfe6eb;border-radius:5px;padding:8px 10px;background:#fff;font-size:12px;min-width:0}select{cursor:pointer}.field{display:flex;flex-direction:column;gap:7px;margin-bottom:16px}.field label{font-size:11px;color:var(--muted)}.field input,.field select,.field textarea{width:100%}.field textarea{resize:vertical;min-height:80px}.fields-two{display:grid;grid-template-columns:1fr 1fr;gap:14px}.notice{display:flex;gap:9px;align-items:flex-start;background:var(--orange-soft);color:#9a702f;padding:11px 15px;border:1px solid #f1e5cf;border-radius:6px;font-size:11px;margin-bottom:18px}.notice.info{background:#f0f6fa;color:#5b7892;border-color:#deebf3}.notice.good{background:var(--teal-soft);color:var(--teal);border-color:#d7ece6}.notice svg{width:16px;flex-shrink:0;margin-top:1px}.stock-header{display:flex;align-items:center;gap:15px}.stock-emblem{height:47px;width:47px;border-radius:10px;background:var(--teal-soft);color:var(--teal);display:grid;place-items:center;font-weight:700;font-size:19px}.stock-meta{margin-top:6px;display:flex;gap:10px;align-items:center;font-size:11px;color:var(--muted)}.stock-price{font-size:28px;font-weight:650}.research-layout{display:grid;grid-template-columns:270px minmax(0,1fr);gap:18px;align-items:start}.radar{max-width:270px;width:100%;display:block;margin:auto}.dimension-list{list-style:none;margin:0;padding:6px 0}.dimension-list button{width:100%;display:flex;align-items:center;justify-content:space-between;font-size:12px;padding:13px 18px;text-align:left;border-left:3px solid transparent}.dimension-list button.active{background:var(--teal-soft);border-left-color:var(--teal);color:var(--teal)}.dimension-list .score{font-size:11px}.dimension-summary{padding:19px 20px 17px;background:#fcfdfd;border-bottom:1px solid var(--line)}.dimension-summary h2{margin-bottom:7px}.dimension-summary p{font-size:12px;color:#65758a}.evidence-row{padding:15px 20px;display:grid;grid-template-columns:140px 1fr 80px;gap:14px;border-bottom:1px solid var(--line);align-items:start}.evidence-row .label{font-size:12px;font-weight:550}.evidence-row p{font-size:12px;color:#64748a}.evidence-row .source{font-size:10px;color:var(--muted);margin-top:5px}.evidence-status{font-size:11px;text-align:right}.conclusion{padding:18px 20px}.conclusion h3{font-size:12px;margin-bottom:7px}.conclusion p{font-size:12px;color:#69798b}.three-states{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:18px}.state-block{border:1px solid var(--line);background:white;border-radius:7px;padding:14px 16px;border-top:3px solid var(--teal)}.state-block.warn{border-top-color:#d19746}.state-block.danger{border-top-color:#df6c63}.state-block small{font-size:10px;color:var(--muted)}.state-block strong{display:block;font-size:13px;margin:5px 0}.state-block p{font-size:11px;color:var(--muted)}.backtest-layout{display:grid;grid-template-columns:245px minmax(0,1fr);gap:18px}.form-panel .panel-body{padding:16px}.range-label{display:flex;justify-content:space-between;font-size:11px;color:var(--muted);margin:6px 0}.range-label strong{color:var(--teal)}input[type=range]{padding:0;accent-color:var(--teal);width:100%;border:0}.check-row{display:flex;align-items:flex-start;gap:8px;font-size:11px;margin:13px 0}.check-row input{margin:3px 0 0;accent-color:var(--teal)}.submetrics{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:16px}.submetric{background:#fff;border:1px solid var(--line);border-radius:7px;padding:13px 15px}.submetric label{font-size:10px;color:var(--muted)}.submetric strong{display:block;font-size:23px;margin:5px 0}.submetric small{font-size:10px;color:var(--muted)}.progress{height:5px;border-radius:3px;background:#edf1f4;overflow:hidden;margin-top:9px}.progress i{display:block;height:100%;border-radius:3px;background:var(--teal)}.definition-row{display:flex;justify-content:space-between;gap:15px;padding:11px 0;border-bottom:1px solid var(--line);font-size:12px}.definition-row:last-child{border:0}.definition-row span{color:var(--muted)}.timeline{padding:4px 0}.timeline-item{display:grid;grid-template-columns:62px 1fr;gap:15px;padding:16px 0;border-bottom:1px solid var(--line)}.timeline-item:last-child{border:0}.timeline-date{font-size:11px;color:var(--muted)}.timeline-item p{font-size:12px;color:#65758a;margin:5px 0}.timeline-item h3{font-size:12px}.checklist{display:flex;flex-direction:column;gap:13px;padding:6px 0}.checklist label{display:flex;gap:9px;align-items:flex-start;font-size:12px}.checklist input{accent-color:var(--teal);margin-top:4px}.score-large{font-size:47px;font-weight:650;line-height:1.3;letter-spacing:-2px}.rule-row{display:flex;justify-content:space-between;gap:15px;align-items:center;padding:14px 0;border-bottom:1px solid var(--line)}.rule-row:last-child{border:0}.rule-row p{font-size:11px;color:var(--muted);margin-top:3px}.rule-row strong{font-size:12px}.empty{padding:35px;text-align:center;color:var(--muted);font-size:12px}.mini-chart{width:100%;height:100px;display:block}.panel-space{margin-bottom:18px}footer{padding:14px 28px;border-top:1px solid var(--line);display:flex;justify-content:space-between;font-size:9px;letter-spacing:1px;color:#91a0ad;gap:20px}footer span{letter-spacing:0}.toast{position:fixed;bottom:28px;left:calc(50% + 100px);transform:translateX(-50%) translateY(20px);padding:11px 19px;background:#203a39;color:#fff;border-radius:7px;font-size:12px;opacity:0;pointer-events:none;transition:.2s;z-index:100}.toast.show{opacity:1;transform:translateX(-50%) translateY(0)}dialog{border:1px solid var(--line);border-radius:12px;padding:0;width:490px;max-width:calc(100vw - 30px);box-shadow:0 20px 90px #172a3b30}dialog::backdrop{background:#13283b55;backdrop-filter:blur(2px)}.dialog-body{padding:20px}.dialog-head{padding:17px 20px;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between}.dialog-head h2{font-size:16px}.icon-button{color:var(--muted);padding:5px;display:inline-grid;place-items:center}.icon-button svg{width:19px;height:19px}.mobile-menu{display:none}.mobile-only{display:none}.skeleton-bar{height:5px;border-radius:3px;background:#eef2f4}.hover-tip{position:fixed;background:#fff;border:1px solid var(--line);box-shadow:0 5px 20px #12243a12;border-radius:6px;padding:10px 13px;pointer-events:none;z-index:60;font-size:11px}.section-heading{display:flex;align-items:center;justify-content:space-between;margin:0 0 14px}.section-heading h2{font-size:15px}.bar-chart{padding:8px 0}.bar-row{display:grid;grid-template-columns:90px 1fr 60px;gap:13px;align-items:center;font-size:11px;padding:9px 0}.bar-row .bar{background:#f0f3f6;height:8px;border-radius:3px;overflow:hidden}.bar-row .bar i{display:block;height:100%;background:var(--teal);border-radius:3px}.chip-line{display:flex;gap:7px;flex-wrap:wrap;margin-top:10px}.loading-free{animation:fade-in .2s ease}@keyframes fade-in{from{opacity:.4;transform:translateY(4px)}to{opacity:1;transform:none}}@media(min-width:1600px){main{max-width:1600px;margin:auto}}@media(max-width:1200px){:root{--sidebar:180px}.brand{padding-left:20px}.nav-item{font-size:13px;gap:9px}.topbar{padding:0 20px}.search-box input{width:155px}.top-tools{gap:12px}main{padding:18px 20px}.market-tile{padding:12px 11px}.market-tile .mini-spark{display:none}.metric{padding:16px 14px}.metric-value{font-size:26px}.metric-spark{display:none}.grid-main{grid-template-columns:minmax(0,1.75fr) 280px}.research-layout{grid-template-columns:230px minmax(0,1fr)}.backtest-layout{grid-template-columns:220px minmax(0,1fr)}td{padding:12px}.submetric{padding:12px}.submetric strong{font-size:20px}}@media(max-width:980px){:root{--sidebar:165px}.brand-name{font-size:22px}.brand-mark{width:29px}.brand{gap:8px}.nav-item{font-size:12px}.search-box{display:none}.grid-main{grid-template-columns:1fr}.alert-row{padding:12px 18px}.metrics{gap:10px}.metric-label{font-size:11px}.metric-value{font-size:23px}.metric-foot{font-size:10px}.market-tile{flex-direction:column;gap:2px;align-items:flex-start}.backtest-layout{grid-template-columns:1fr}.form-panel .panel-body{display:grid;grid-template-columns:repeat(3,1fr);gap:0 18px}.form-panel .panel-body>.btn,.form-panel .panel-body>.small{grid-column:1/-1}.evidence-row{grid-template-columns:100px 1fr 60px}.grid-three{grid-template-columns:1fr}.three-states{gap:8px}.state-block{padding:12px}}@media(max-width:720px){:root{--sidebar:0px}.sidebar{width:225px;transform:translateX(-100%);transition:.2s}.menu-open .sidebar{transform:translateX(0);box-shadow:0 0 0 100vmax #142b3c60}.app{margin-left:0}.mobile-menu{display:grid}.topbar{height:58px;padding:0 15px}.breadcrumb{margin-right:auto}.top-tools{gap:10px}.avatar{display:none}.demo-tag{font-size:10px}.top-tools .search-box{display:none}main{padding:15px}.market-strip{overflow:auto;display:flex;margin-bottom:20px}.market-tile{min-width:120px;padding:9px 12px}.page-head{align-items:flex-start;margin-bottom:18px}.page-head p{font-size:11px}h1{font-size:24px}.head-actions{justify-content:flex-end}.head-actions .btn{padding:7px 9px;font-size:11px}.metrics{grid-template-columns:1fr 1fr;gap:10px}.metric{padding:14px;min-height:115px}.metric-value{font-size:26px}.metric-label{font-size:11px}.metric .status-word{font-size:24px}.metric-foot{font-size:10px}.panel-head{padding:14px 15px}.panel-head h2{font-size:14px}.panel-body{padding:16px}.panel-head .segmented button{padding:4px 7px;font-size:10px}.grid-two{grid-template-columns:1fr}.research-layout{grid-template-columns:1fr}.research-layout>.panel:first-child{display:grid;grid-template-columns:135px 1fr}.research-layout>.panel:first-child>.panel-head{display:none}.research-layout .radar{align-self:center;width:135px}.dimension-list{display:flex;flex-wrap:wrap;gap:2px;padding:12px 7px}.dimension-list li{width:calc(50% - 2px)}.dimension-list button{padding:7px;font-size:10px;border-left:0;border-radius:4px}.dimension-list .score{font-size:10px}.stock-header{gap:10px}.stock-emblem{height:39px;width:39px;font-size:16px}.stock-price{font-size:23px}.stock-meta{flex-wrap:wrap;gap:5px}.three-states{grid-template-columns:1fr}.state-block{padding:10px 13px;border-top:0;border-left:3px solid var(--teal)}.state-block.warn{border-left-color:#d19746}.state-block.danger{border-left-color:#df6c63}.state-block strong{margin:2px 0}.state-block small{float:right}.evidence-row{grid-template-columns:1fr 65px;padding:14px 16px;gap:6px}.evidence-row>div:nth-child(2){grid-column:1/-1;grid-row:2}.evidence-status{grid-column:2;grid-row:1}.form-panel .panel-body{grid-template-columns:1fr 1fr;gap:0 15px}.submetrics{grid-template-columns:1fr 1fr}.panel-note{font-size:10px}.fields-two{gap:10px}.legend{gap:13px;font-size:10px}.notice{font-size:10px}.tabs{gap:17px;padding:0 15px}.tab{font-size:11px}footer{padding:14px 15px;flex-direction:column;gap:3px}.toast{left:50%;max-width:90vw;width:max-content}.stock-header h1{font-size:21px}.head-actions .hide-mobile{display:none}.grid-main{gap:14px}.chart-wrap{padding:7px 10px}.btn{font-size:11px}.toolbar{align-items:flex-start}.mobile-only{display:block}}@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important;scroll-behavior:auto!important}}\\n\\n/* Explicit intrinsic sizes keep inline icons and charts stable across browsers. */\\nsvg{width:18px;height:18px}.chart{width:100%;height:auto}.radar{width:100%;height:auto}.brand-mark{width:36px;height:38px}.mini-spark{width:64px;height:25px}.market-tile .mini-spark{width:40px;height:22px}.metric-spark svg{width:48px;height:48px}.alert-row>svg{width:13px;height:13px;flex-shrink:0;color:#8996a5;margin-top:5px}.dimension-list .score{white-space:nowrap}.dimension-list .score svg{width:11px;height:11px}.mini-chart{width:100%;height:100px}@media(max-width:720px){.research-layout .radar{width:135px}}\\n\\n@media(max-width:720px){.page-head{flex-direction:column;align-items:stretch;gap:12px}.head-actions{width:100%;justify-content:flex-start}.head-actions select{flex:1}.research-layout>.panel:first-child .panel-note{grid-column:1/-1}.dimension-list li{width:100%}.dimension-list button{padding:5px 8px;font-size:11px}.stock-header+div{min-width:92px}.stock-header+div .small{font-size:10px;white-space:nowrap}.stock-header h1{line-height:1.4}}\\n", "workbench.css": ".brand{padding-bottom:24px}.nav-item{padding:10px 16px;margin-top:1px;margin-bottom:1px;font-size:13px}.sidebar{overflow:auto}.sidebar-bottom{padding-top:14px;padding-bottom:14px}.top-tools{gap:12px}.search-box input{width:175px}.data-ribbon{display:flex;justify-content:space-between;align-items:center;gap:16px;font-size:11px;margin-bottom:16px;color:#8d733e;background:#fff9ed;border:1px solid #f0e7d6;padding:9px 13px;border-radius:5px}.data-ribbon button{display:flex;gap:4px;align-items:center;font-size:11px;color:#8d733e;white-space:nowrap}.data-ribbon svg{width:12px;height:12px}.market-strip.six{grid-template-columns:repeat(6,1fr)}.market-strip.six .value span{margin-left:5px}.market-strip.six .market-tile{padding:11px 12px;text-align:left}.market-strip.six .value{font-size:11px;margin-top:5px}.table-sub{font-size:10px;color:var(--muted);margin-top:5px}.skill-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}.skill-tile{background:#fff;border:1px solid var(--line);border-radius:8px;padding:20px;text-align:left}.skill-tile:hover{border-color:#b0d7ce}.skill-index{font-size:11px;color:var(--teal);display:block;margin-bottom:12px}.skill-tile h3{font-size:14px}.skill-tile p{font-size:11px;color:var(--muted);line-height:1.8;margin:10px 0 17px}.performance-row{display:grid;grid-template-columns:145px 1fr 85px;gap:15px;align-items:center;width:100%;padding:13px 0;border-bottom:1px solid var(--line);text-align:left}.performance-row:last-child{border:0}.performance-row strong{display:block;font-size:12px}.performance-row small{color:var(--muted);font-size:10px}.performance-row>.num{text-align:right;font-size:12px}.center-bar{height:10px;background:#f5f7f9;position:relative;border-radius:3px}.center-bar:before{content:\\"\\";position:absolute;left:50%;top:-4px;bottom:-4px;width:1px;background:#c5d0da}.center-bar i{position:absolute;display:block;height:10px;border-radius:2px}.etf-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:15px;margin-bottom:19px}.etf-tile{padding:18px 19px;background:#fff;border:1px solid var(--line);border-radius:8px;text-align:left}.etf-tile.selected{border-color:#6cafa2;box-shadow:0 0 0 1px #6cafa222}.etf-title{display:flex;justify-content:space-between;align-items:center;gap:9px}.etf-title strong{font-size:14px}.etf-price{font-size:26px;font-weight:650;margin:15px 0 4px}.etf-price small{font-size:12px;font-weight:500;margin-left:10px}.inline-spark{width:100%;height:45px;display:block;margin:9px 0}.etf-foot{display:flex;justify-content:space-between;font-size:10px;color:var(--muted);margin-top:12px}.skill-attribution{padding:10px 14px;background:var(--teal-soft);border:1px solid #dceee8;display:flex;gap:12px;font-size:11px;align-items:center;margin-bottom:18px;border-radius:5px;color:#50756b}.skill-attribution strong{color:var(--teal);white-space:nowrap}.skill-attribution>span:last-child{line-height:1.7}.stock-summary{display:flex;align-items:center;justify-content:space-between;gap:15px}.research-questions{padding-left:16px;font-size:12px;color:#60758a;line-height:2}.dimension-summary .chip-line{margin-top:0}.wrap-table{white-space:normal}.wrap-table td{line-height:1.8}.wrap-table td:first-child{min-width:105px}.wrap-table th:last-child{min-width:80px}.scenario-result{display:flex;align-items:center;justify-content:space-between;padding:17px;background:#f4f8f8;border-radius:6px;font-size:12px;color:#6d8091;gap:15px}.scenario-result strong{font-size:26px}.factor-layout{display:grid;grid-template-columns:215px minmax(0,1fr);gap:18px;align-items:start}.factor-cell{text-align:center;min-width:58px}.factor-defs{display:grid;grid-template-columns:1fr 1fr;gap:18px}.factor-defs h3{font-size:12px;margin-bottom:5px}.factor-defs p{font-size:11px;color:var(--muted);line-height:1.9}.method-row{display:grid;grid-template-columns:95px 1fr;gap:18px;border-bottom:1px solid var(--line);padding:13px 0;font-size:12px}.method-row:last-child{border:0}.method-row p{color:var(--muted);line-height:1.9}.code-sample{font:11px/1.7 ui-monospace,SFMono-Regular,Consolas,monospace;max-height:220px;overflow:auto;background:#f5f8fa;border-radius:5px;padding:13px;margin:0 0 13px;color:#537486}.source-links{display:flex;gap:18px;font-size:11px;flex-wrap:wrap}.timeline-date{overflow-wrap:anywhere}.timeline-item{grid-template-columns:100px 1fr}.backtest-layout .form-panel .panel-body>.fields-two{grid-column:1/-1}.backtest-layout .fields-two{margin-bottom:0}.form-panel .check-row{line-height:1.8}.submetric strong{white-space:nowrap}.metric-value{font-size:27px}.metrics .metric:nth-child(3) .metric-value{font-size:25px}.metric-foot{line-height:1.8}.factor-layout .panel-head{padding:15px}.factor-layout .field{margin-bottom:19px}input[hidden]{display:none}nav{flex:1}.dimension-list button>svg{width:12px;height:12px;flex-shrink:0}@media(max-width:1200px){.search-box{display:none}.skill-grid{grid-template-columns:1fr 1fr}.market-strip.six .market-tile{padding:10px}.market-strip.six .market-tile strong{font-size:11px}.market-strip.six .value{font-size:10px}.performance-row{grid-template-columns:125px 1fr 75px;gap:10px}}@media(max-width:980px){.factor-layout{grid-template-columns:1fr}.factor-layout>aside .panel-body{display:grid;grid-template-columns:repeat(3,1fr);gap:0 18px}.factor-layout>aside .panel-body>p{grid-column:1/-1}.etf-grid{grid-template-columns:repeat(2,1fr)}.skill-attribution{align-items:flex-start;flex-wrap:wrap;gap:5px 10px}.skill-attribution>span:last-child{flex-basis:100%}.market-strip.six .market-tile{align-items:flex-start}.metrics .metric-value{font-size:24px}.stock-summary>.stock-header+div{flex-shrink:0}}@media(max-width:720px){.market-strip.six{display:flex}.market-strip.six .market-tile{min-width:121px;padding:10px 12px}.market-strip.six .market-tile strong{font-size:12px}.market-strip.six .value{font-size:11px}.data-ribbon{font-size:10px;align-items:flex-start;gap:10px}.data-ribbon button{font-size:10px}.etf-grid{gap:10px}.etf-tile{padding:13px}.etf-title{flex-direction:column;align-items:flex-start;gap:6px}.etf-title strong{font-size:12px}.etf-price{font-size:23px}.etf-price small{display:block;margin-left:0}.etf-foot{flex-direction:column;gap:4px}.skill-grid{grid-template-columns:1fr 1fr;gap:10px}.skill-tile{padding:14px}.skill-tile h3{font-size:12px}.skill-tile p{font-size:10px}.performance-row{grid-template-columns:98px 1fr 70px;gap:8px}.performance-row strong{font-size:11px}.performance-row small{font-size:9px}.performance-row>.num{font-size:11px}.factor-layout>aside .panel-body{grid-template-columns:repeat(2,1fr)}.factor-defs{grid-template-columns:1fr}.method-row{grid-template-columns:1fr;gap:4px}.top-tools{gap:7px}.topbar .demo-tag{display:none}.topbar .btn.small{font-size:10px;min-height:28px}.scenario-result{flex-direction:column;align-items:flex-start}.research-layout>.panel:first-child{grid-template-columns:125px 1fr}.research-layout .radar{width:125px}.metric-value{font-size:25px}.stock-summary{padding:15px}.stock-header h2{font-size:18px!important}.source-links{gap:10px}.timeline-item{grid-template-columns:1fr;gap:5px}.timeline-date{font-size:10px}.backtest-layout .form-panel .panel-body{grid-template-columns:1fr 1fr}.backtest-layout .form-panel .panel-body>.check-row{grid-column:1/-1}.backtest-layout .form-panel .panel-body>.small{grid-column:1/-1}.dimension-list button{font-size:10px}.sidebar-bottom{flex-shrink:0}.sidebar .brand{padding-top:20px;padding-bottom:20px}}\\n\\n.dimension-readings{display:flex;flex-wrap:wrap;gap:18px 40px;padding:18px 24px;background:#f8fbfc;border-bottom:1px solid var(--line)}.dimension-readings small{display:block;color:var(--muted);margin-bottom:6px}.dimension-readings strong{font-size:18px}.dimension-readings p{font-size:11px;color:var(--muted);width:100%;margin:0}\\n\\nbutton[hidden]{display:none}.live-data{background:#edf8f3;border-color:#d3eade;color:#286e58}\\n\\n.html5-chart{height:410px;width:100%;min-width:0}.chart-controls{display:flex;gap:12px;justify-content:space-between;align-items:center;flex-wrap:wrap;padding:10px 4px}.chart-toggles{display:flex;gap:12px;flex-wrap:wrap;font-size:10px;color:var(--muted)}.chart-toggles label{display:flex;gap:4px;align-items:center}.chart-toggles input{accent-color:var(--teal)}.chart-readout{font-size:11px;color:#546a7c;background:#f5f9fa;min-height:54px;padding:10px 12px;font-variant-numeric:tabular-nums}.chart-window{font-size:10px;color:var(--muted);padding:6px 4px}.chart-footer{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;font-size:10px;padding:7px 4px;color:var(--muted)}.chart-data-table{font-size:11px;color:var(--muted);padding:8px 4px}.chart-data-table .table-wrap{max-height:250px}.chart-data-table summary{cursor:pointer}@media(max-width:720px){.html5-chart{height:410px}.chart-readout{min-height:68px}.chart-toggles{gap:8px}.chart-controls{gap:8px}}\\n\\n.coverage-summary{padding:24px;text-align:center}.coverage-summary strong{font-size:42px;color:var(--teal)}.coverage-summary strong small{font-size:17px;color:var(--muted);margin-left:6px}.coverage-summary p{font-size:10px;color:var(--muted)}.provenance{font-size:10px;line-height:1.9;color:var(--muted);padding:14px 18px;overflow-wrap:anywhere}.evidence-metrics{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:15px 20px;padding:20px;background:#f8fbfc;border-bottom:1px solid var(--line)}.evidence-metrics small{font-size:10px;display:block;color:var(--muted)}.evidence-metrics strong{font-size:16px;display:block;margin-top:6px;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}.finding{padding:14px 15px;border:1px solid var(--line);border-left:3px solid #87a1ac;border-radius:5px;margin-bottom:12px;background:#fff}.finding:last-child{margin-bottom:0}.finding.warn{border-left-color:#c48a34;background:#fffcf5}.finding.good{border-left-color:var(--teal);background:#f7fbf9}.finding h3{font-size:12px;margin-bottom:7px}.finding p{font-size:12px;color:#4e657b;line-height:1.9}.finding small{font-size:10px;display:block;margin-top:8px;color:var(--muted);line-height:1.8}.analysis-grid{display:grid;grid-template-columns:1fr 1fr;gap:15px}.analysis-grid .finding{margin:0}.event-list article{padding:12px 0;border-bottom:1px solid var(--line)}.event-list article:last-child{border:0}.event-list article small{font-size:10px;color:var(--muted)}.event-list article p{font-size:12px;line-height:1.8;margin-top:5px}.event-list a{overflow-wrap:anywhere}@media(max-width:720px){.analysis-grid{grid-template-columns:1fr}.evidence-metrics{padding:15px;gap:14px 12px}.evidence-metrics strong{font-size:14px}.coverage-summary{padding:16px;align-self:center}.coverage-summary strong{font-size:35px}.research-layout .provenance{grid-column:1/-1;padding:12px}.research-layout .dimension-list{align-content:center}.research-layout .dimension-list li{width:100%}.research-layout .dimension-list button{font-size:10px;padding:5px}.research-layout .dimension-list .pill{font-size:8px;padding:2px 3px}.metrics .metric-value{white-space:normal}}\\n\\n.bt-orders tfoot td{background:#edf6f4;border-top:2px solid #bfd8d2;padding-top:16px;padding-bottom:16px}.bt-orders .return-explain{white-space:normal;min-width:230px;max-width:360px}.bt-orders .table-sub{font-size:11px;line-height:1.65;margin-top:4px}\\n.bt-orders-note{margin-top:12px}\\n\\n.market-key-panel,.market-key-form{display:grid;gap:12px}\\n.market-key-panel>h3,.market-key-panel p{margin:0}\\n.market-key-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}\\n.market-key-card{display:grid;align-content:start;gap:10px;min-width:0;padding:14px;border:1px solid var(--line);border-radius:8px;background:var(--surface-alt);overflow-wrap:anywhere}\\n.market-key-card-head{display:flex;justify-content:space-between;align-items:baseline;gap:8px}\\n.market-key-card-head h4{margin:0;font-size:14px}\\n.market-key-card-head strong{flex-shrink:0;font-size:12px;color:var(--muted)}\\n.market-key-panel .actions,.market-key-form .actions{align-items:center;flex-wrap:wrap}\\n.market-key-checks{display:grid;gap:4px;margin-top:6px}\\ndialog[data-kind=\\"quote-refresh\\"]{margin:auto;width:920px;max-width:calc(100vw - 24px);max-height:calc(100dvh - 24px);background:var(--surface);color:var(--text);overflow:hidden}\\ndialog[data-kind=\\"quote-refresh\\"][open]{display:flex;flex-direction:column}\\ndialog[data-kind=\\"quote-refresh\\"] .dialog-body{min-height:0;overflow:auto}\\n.quote-attempt-table{margin-top:8px;max-height:55dvh;overflow:auto}\\n.quote-attempt-table th{position:sticky;top:0;z-index:1;background:var(--surface-alt)}\\n.quote-attempt-table td:last-child{white-space:normal;min-width:180px;overflow-wrap:anywhere}\\n.quote-refresh-errors{padding-inline-start:20px;line-height:1.7;overflow-wrap:anywhere}\\n.market-key-form input,.market-key-form select,.market-key-form textarea{width:100%;padding:9px 12px;border:1px solid var(--line);border-radius:6px;background:var(--surface);color:var(--text)}\\n.market-key-form textarea{resize:vertical;-webkit-text-security:disc}\\n.market-key-signing{min-width:0;margin:0;padding:0;border:0;display:grid;gap:10px}\\n.market-key-signing[hidden]{display:none}\\n.market-key-form [data-market-key-error]{white-space:pre-line}\\n@media(max-width:680px){.market-key-grid{grid-template-columns:minmax(0,1fr)}}\\n\\n.market-source-success{display:block;margin-top:3px;color:inherit;font-size:inherit}\\n", "data.js": "\'use strict\';\\n// Identity is source-checked; every financial/price observation below is synthetic.\\nconst IDENTITY_SOURCES={\\n cxmt:\'https://www.sse.com.cn/disclosure/announcement/listing/ipo/c/c_20260724_10826610.shtml\',\\n a500:\'https://e.gtfund.com/Etrade/Jijin/etflist\',\\n n1000:\'https://www.nffund.com/main/nffund/personal-financing/detail.shtml?fundCode=512100\',\\n efund:\'https://cdn.efunds.com.cn/owch/data/bulletin/20260323/%E6%98%93%E6%96%B9%E8%BE%BE%E6%81%92%E7%94%9F%E7%A7%91%E6%8A%80%E4%BA%A4%E6%98%93%E5%9E%8B%E5%BC%80%E6%94%BE%E5%BC%8F%E6%8C%87%E6%95%B0%E8%AF%81%E5%88%B8%E6%8A%95%E8%B5%84%E5%9F%BA%E9%87%91%E8%81%94%E6%8E%A5%E5%9F%BA%E9%87%91%EF%BC%88QDII%EF%BC%89%E5%9F%BA%E9%87%91%E7%BB%8F%E7%90%86%E5%8F%98%E6%9B%B4%E5%85%AC%E5%91%8A.pdf?from=person\',\\n ai:\'https://data.eastmoney.com/notices/detail/515980/AN202608131827948058.html\'\\n};\\nconst CATALOG=[\\n {code:\'002281\',name:\'光迅科技\',type:\'stock\',industry:\'光通信\',watch:true,base:141,topic:\'AI互联 / 光通信\',questions:[\'订单与产品交付能否转化为收入？\',\'新产品毛利率与客户集中度如何变化？\',\'资本开支预期是否已被估值透支？\']},\\n {code:\'601869\',name:\'长飞光纤\',type:\'stock\',industry:\'光纤光缆\',watch:true,base:328,topic:\'光纤光缆 / 通信基础设施\',questions:[\'光纤价格与产能利用率是否改善？\',\'海外收入与回款质量能否同步验证？\',\'新业务投入与主业盈利如何拆分？\']},\\n {code:\'688825\',name:\'长鑫科技\',type:\'stock\',industry:\'存储芯片\',watch:true,base:48,topic:\'存储 / DRAM\',listed:\'2026-07-27\',shortHistory:true,source:IDENTITY_SOURCES.cxmt,questions:[\'存储价格与产品组合如何影响利润？\',\'扩产折旧、利用率与现金支出是否匹配？\',\'上市历史不足时，哪些指标应保持空缺？\']},\\n {code:\'688981\',name:\'中芯国际\',type:\'stock\',industry:\'晶圆制造\',watch:true,base:98,topic:\'晶圆制造 / 产能周期\',questions:[\'产能利用率与晶圆价格是否同步修复？\',\'资本开支与折旧压力如何影响现金流？\',\'工艺结构变化能否支撑盈利预期？\']},\\n {code:\'300033\',name:\'同花顺\',type:\'stock\',industry:\'金融信息服务\',watch:true,base:199,topic:\'金融信息 / 市场活跃度\',questions:[\'市场活跃度能否转化为持续付费？\',\'产品收入与营销投入的关系如何？\',\'现金创造与高增长预期是否匹配？\']},\\n {code:\'300390\',name:\'天华新能\',type:\'stock\',industry:\'锂电材料\',watch:true,base:22.8,topic:\'锂电材料 / 资源周期\',questions:[\'锂价与库存周期是否企稳？\',\'经营现金流与盈利改善是否一致？\',\'周期低基数是否放大表观增速？\']},\\n {code:\'515980\',name:\'人工智能ETF华富\',type:\'etf\',industry:\'人工智能主题\',watch:true,base:.866,topic:\'人工智能\',source:IDENTITY_SOURCES.ai,questions:[\'成分集中度与行业交叉暴露如何？\',\'成分盈利与主题估值是否匹配？\',\'份额申赎、折溢价与跟踪误差如何？\']},\\n {code:\'588080\',name:\'科创50ETF易方达\',shortName:\'科创50ETF\',type:\'etf\',industry:\'科创宽基\',watch:true,benchmark:true,base:1.414,topic:\'科创50\',manager:\'易方达\',source:IDENTITY_SOURCES.efund,questions:[\'成分结构与盈利质量如何变化？\',\'成分估值和行业集中度是否上升？\',\'份额变化与价格走势是否一致？\']},\\n {code:\'510300\',name:\'沪深300ETF华泰柏瑞\',shortName:\'沪深300ETF\',type:\'etf\',industry:\'大盘宽基\',watch:true,benchmark:true,base:4.25,topic:\'沪深300\',manager:\'华泰柏瑞\'},\\n {code:\'159338\',name:\'中证A500ETF国泰\',shortName:\'A500ETF\',type:\'etf\',industry:\'全市场宽基\',watch:true,benchmark:true,base:1.12,topic:\'中证A500\',manager:\'国泰\',source:IDENTITY_SOURCES.a500},\\n {code:\'510500\',name:\'中证500ETF南方\',shortName:\'中证500ETF\',type:\'etf\',industry:\'中盘宽基\',watch:true,benchmark:true,base:6.8,topic:\'中证500\',manager:\'南方\'},\\n {code:\'512100\',name:\'中证1000ETF南方\',shortName:\'中证1000ETF\',type:\'etf\',industry:\'小盘宽基\',watch:true,benchmark:true,base:2.34,topic:\'中证1000\',manager:\'南方\',source:IDENTITY_SOURCES.n1000},\\n {code:\'159915\',name:\'创业板ETF易方达\',shortName:\'创业板ETF\',type:\'etf\',industry:\'成长宽基\',watch:true,benchmark:true,base:2.55,topic:\'创业板\',manager:\'易方达\',source:IDENTITY_SOURCES.efund},\\n // base is only an anchor for the labeled synthetic dataset; real prices come from providers.\\n {code:\'510050\',name:\'上证50ETF华夏\',shortName:\'50ETF\',type:\'etf\',industry:\'上证50宽基\',watch:true,base:1,topic:\'上证50\',manager:\'华夏\'},\\n {code:\'159919\',name:\'沪深300ETF嘉实\',shortName:\'沪深300ETF嘉实\',type:\'etf\',industry:\'大盘宽基\',watch:true,base:1,topic:\'沪深300\',manager:\'嘉实\'},\\n {code:\'588000\',name:\'科创50ETF华夏\',shortName:\'科创50\',type:\'etf\',industry:\'科创宽基\',watch:true,base:1,topic:\'科创50\',manager:\'华夏\'},\\n {code:\'159901\',name:\'深证100ETF易方达\',shortName:\'深证100ETF\',type:\'etf\',industry:\'深证100宽基\',watch:true,base:1,topic:\'深证100\',manager:\'易方达\'},\\n {code:\'159922\',name:\'中证500ETF嘉实\',shortName:\'中证500ETF嘉实\',type:\'etf\',industry:\'中盘宽基\',watch:true,base:1,topic:\'中证500\',manager:\'嘉实\'}\\n];\\nconst BENCH_CODES=[\'510300\',\'159338\',\'510500\',\'512100\',\'159915\',\'588080\'];\\nconst WATCH_CODES=CATALOG.filter(asset=>asset.watch).map(asset=>asset.code);\\nconst SKILL_MAP=[\\n {name:\'富途新闻搜索\',id:\'futu-news-search\',version:\'0.0.4\',pages:\'风险总览 B1 / B2\',detail:\'本轮相关报道、发布时间、原文链接与文本线索；不把标题等同官方确认。\',url:\'https://chatgpt.com/skills?skill_id=6af3e104147481918a1cda851a5521d9\'},\\n {name:\'富途社区情绪\',id:\'futu-comment-sentiment\',version:\'0.0.4\',pages:\'风险总览 B1 / B2\',detail:\'主题相关讨论去重、去广告后统计多空分布，展示样本窗口与代表观点。\',url:\'https://chatgpt.com/skills?skill_id=6af3e0e48ac08191893917050683d9de\'},\\n {name:\'市场情绪偏离分析\',id:\'market-sentiment-gap\',version:\'安装版\',pages:\'情绪偏离 / 七维情绪\',detail:\'负面情绪、财务健康、竞争力、问题性质、催化剂与反证。\',url:\'https://chatgpt.com/skills?skill_id=6ae415e62d6481919824b65893ebcd7c\'},\\n {name:\'科技炒作与基本面\',id:\'tech-hype-fundamentals\',version:\'安装版\',pages:\'估值与基本面 / 七维估值\',detail:\'企业阶段、估值口径、盈利质量、现金流、研发与概念收入兑现。\',url:\'https://chatgpt.com/skills?skill_id=6ae416045a888191ae42d64503e3fc4a\'},\\n {name:\'量化因子选股\',id:\'ashare-factor-screening\',version:\'安装版\',pages:\'多因子筛选 / 个股画像\',detail:\'价值、动量、质量、低波动、规模、成长；子指标截面排名与权重。\',url:\'https://chatgpt.com/skills?skill_id=6ae41617f7408191a84fa00a9b1ba249\'},\\n {name:\'笑哭脸K线信号\',id:\'smile-cry-limit-v2\',version:\'v2.2\',pages:\'信号实验室 / 市场监控\',detail:\'三重EMA、SHORTL/MIDL、买卖双参数、信号分级与三因子增强。\',url:\'https://chatgpt.com/skills?skill_id=6adc8e9e6924819195111b6592d986cf\'}\\n];\\nconst DIMENSIONS=[\\n {name:\'市场与行业\',title:\'把公司放回行业周期\',fields:[[\'相对市场强弱\',\'与沪深300ETF在相同区间对照。\'],[\'行业景气证据\',\'订单、价格、利用率与资本开支。\'],[\'外围传导\',\'从海外事件映射到产品、客户和收入。\']],invalidate:\'板块持续跑输、景气证据下修，或核心需求发生结构性变化。\',page:\'market\'},\\n {name:\'基本面与盈利\',title:\'增长是否转化为现金\',fields:[[\'收入与盈利\',\'区分主营、非经常性损益和低基数。\'],[\'现金与偿债\',\'经营现金流、库存、应收与有息负债。\'],[\'竞争力\',\'客户、产品、毛利率与研发投入。\']],invalidate:\'经营现金流与盈利持续背离，或者核心竞争优势实质削弱。\',page:\'valuation\'},\\n {name:\'估值与预期\',title:\'价格隐含了什么增长\',fields:[[\'估值适配\',\'盈利企业看PE，亏损或早期企业补充PS/EV口径。\'],[\'预期敏感性\',\'对盈利与估值倍数分别设情景，不编造目标价概率。\'],[\'可比样本\',\'公司阶段、业务与会计口径需要匹配。\']],invalidate:\'盈利预期下修，而估值仍依赖更高的增长假设。\',page:\'valuation\'},\\n {name:\'资金与筹码\',title:\'区分交易分类与真实持仓\',fields:[[\'资金统计\',\'供应商大单分类不是机构身份。\'],[\'杠杆与换手\',\'融资余额、净买入与换手分位交叉验证。\'],[\'ETF份额\',\'份额变化、估算申赎与成交额分别显示。\']],invalidate:\'价格、资金与杠杆观察同时走弱；数据缺失时先核实。\',page:\'market\'},\\n {name:\'技术与量价\',title:\'信号形成与成交分开记录\',fields:[[\'趋势与波动\',\'MA10/20/60、回撤、量比与波动。\'],[\'笑哭脸\',\'买入N=3/3、卖出N=5/5，保留信号解释。\'],[\'历史检验\',\'统一费用、时序和未成交口径后比较。\']],invalidate:\'触发原定失效条件，不等待某一种技术信号。\',page:\'backtest\'},\\n {name:\'情绪与热度\',title:\'下跌是情绪，还是基本面变化\',fields:[[\'情绪负面度\',\'六个月表现、盈利修正、杠杆与舆情。\'],[\'现实对照\',\'用财务与行业证据核实市场叙事。\'],[\'问题分类\',\'暂时性、结构性、不确定，必须保留反证。\']],invalidate:\'把“跌得多”当作低估证据，或者无法排除结构性问题。\',page:\'sentiment\'},\\n {name:\'事件与治理\',title:\'每个事件保留日期与适用范围\',fields:[[\'公司披露\',\'财报、业绩预告、减持解禁、审计与问询。\'],[\'供应链变化\',\'限制条款、客户变化与替代路线。\'],[\'治理与兑现\',\'回购、激励、关联交易与承诺执行。\']],invalidate:\'财务真实性、治理或核心业务可持续性受到重大影响。\',page:\'review\'}\\n];\\nconst FACTOR_DEFS=[\\n {id:\'value\',name:\'价值\',parts:[[\'ebitEv\',.3,1,\'EBIT / EV\'],[\'invPb\',.2,1,\'PB倒数\'],[\'fcfEv\',.3,1,\'FCF / EV\'],[\'ebitdaEv\',.2,1,\'EBITDA / EV\']]},\\n {id:\'momentum\',name:\'动量\',parts:[[\'momentum12\',.5,1,\'12–1月价格动量\'],[\'epsRevision\',.3,1,\'3月EPS修正\'],[\'turnover3m\',.2,-1,\'3月平均换手\']]},\\n {id:\'quality\',name:\'质量\',parts:[[\'roe\',.3,1,\'ROE\'],[\'epsStd\',.2,-1,\'EPS增长波动\'],[\'debt\',.25,-1,\'有息负债 / 资产\'],[\'cashRatio\',.25,1,\'经营现金流 / 净利润\']]},\\n {id:\'lowvol\',name:\'低波\',parts:[[\'vol252\',.4,-1,\'一年实现波动率\'],[\'beta104\',.3,-1,\'两年周频Beta\'],[\'downside\',.3,-1,\'下行偏差\']]},\\n {id:\'size\',name:\'规模\',parts:[[\'marketCap\',1,-1,\'总市值\']]},\\n {id:\'growth\',name:\'成长\',parts:[[\'revenueCagr\',.3,1,\'三年收入CAGR\'],[\'profitCagr\',.3,1,\'三年利润CAGR\'],[\'marginDelta\',.2,1,\'三年利润率变化\'],[\'forwardRevenue\',.2,1,\'预测收入增速\']]}\\n];\\nconst OVERSEAS=[[\'SOX / 纳指100\',\'全球半导体与科技风险偏好\',\'观察趋势、波动和相对强弱，不把隔夜涨跌机械映射为A股收益。\'],[\'VIX / 美债实际收益率\',\'海外压力与估值环境\',\'区分预期波动、利率水平和变化速度，均需注明时点。\'],[\'USD/CNH / 恒生科技\',\'汇率与亚洲时段反馈\',\'关注变化速度、跨市场背离与具体公司传导路径。\'],[\'台积电 / 美光 / 云厂商指引\',\'制造、存储与算力需求\',\'按产品和客户映射资本开支、库存、价格、交付与盈利。\']];\\n\\nCATALOG.forEach(a=>{a.questions??=[\\"成分结构与行业集中度如何变化？\\",\\"整体盈利与当前估值是否匹配？\\",\\"份额、跟踪误差与流动性是否稳定？\\"]});\\n", "engine.js": "\'use strict\';\\nconst RiskEngine=(()=>{\\n const mean=a=>a.reduce((s,v)=>s+v,0)/a.length;\\n const std=a=>a.length?Math.sqrt(mean(a.map(v=>(v-mean(a))**2))):null;\\n const valid=v=>typeof v===\'number\'&&Number.isFinite(v);\\n const validDate=s=>typeof s===\'string\'&&/^\\\\d{4}-\\\\d{2}-\\\\d{2}$/.test(s)&&Number.isFinite(Date.parse(s+\'T00:00:00Z\'))&&new Date(s+\'T00:00:00Z\').toISOString().slice(0,10)===s;\\n const ema=(a,n)=>{let e=a[0];return a.map(v=>(e=v*2/(n+1)+e*(1-2/(n+1))))};\\n const ma=(a,n)=>a.map((_,i)=>mean(a.slice(Math.max(0,i-n+1),i+1)));\\n const clone=x=>JSON.parse(JSON.stringify(x));\\n function synthetic(asset){let seed=Number(asset.code)+19,p=asset.base*.72;const dates=[];let day=new Date(\'2026-10-29T00:00:00Z\');while(dates.length<(asset.shortHistory?69:asset.code===\'159338\'?330:560)){if(day.getUTCDay()!==0&&day.getUTCDay()!==6)dates.unshift(day.toISOString().slice(0,10));day.setUTCDate(day.getUTCDate()-1)}const b=dates.map((date,i)=>{seed=(seed*1664525+1013904223)>>>0;const r=seed/4294967296;let open=p*(1+(r-.5)*.014),close=open*(1+Math.sin(i*.13+Number(asset.code)%7)*.008+(r-.47)*.025+.0006),high=Math.max(open,close)*(1.004+r*.014),low=Math.min(open,close)*(.996-r*.014);p=close;return {date,open,close,high,low,intradayAverage:(open+high+low+close)/4,vol:1000000+r*2500000,netFlow:asset.type===\'stock\'?(r-.52)*5e8:null}});const ratio=asset.base/b.at(-1).close;b.forEach(x=>[\'open\',\'close\',\'high\',\'low\',\'intradayAverage\'].forEach(k=>x[k]*=ratio));return b}\\n function demoFundamentals(a){if(a.type===\'etf\')return null;const j=WATCH_CODES.indexOf(a.code);return {pe:[52,39,28,68,43,17][j],pb:[5.6,3.1,4.1,4.8,9.2,1.7][j],ps:[7.1,4.2,4.9,6.1,14.2,1.8][j],revenueGrowth:[28,13,46,18,35,-9][j],profitGrowth:[32,18,57,24,41,-18][j],roe:[13.2,10.6,15.8,6.1,26.3,8.8][j],cashRatio:[.92,1.08,.83,1.2,1.35,.72][j],debt:[.18,.22,.37,.28,.07,.26][j],marketCap:[1200,2200,18000,9000,1300,260][j],epsStd:.2+j*.045,revenueCagr:[22,11,38,15,26,8][j],profitCagr:[26,14,42,17,31,-4][j],marginDelta:[2,1,4,1.2,3,-2][j],forwardRevenue:[25,16,36,21,32,5][j],epsRevision:[5,-2,8,3,6,-5][j],turnover3m:[3,2.2,5.1,1.8,4.2,2.5][j],ebitEv:[.045,.052,.065,.03,.07,.036][j],fcfEv:[.02,.031,-.012,.006,.046,.013][j],ebitdaEv:[.065,.078,.112,.082,.09,.074][j],grossMargin:[28,24,38,21,80,18][j],rdCapitalization:[8,12,6,10,3,0][j],sbcRevenue:[2,1,3,1.5,4,.5][j],conceptRevenue:null,source:\'合成财务示例（非公司披露）\',period:\'演示会计期间\'} }\\n const demo={as_of:\'2026-10-29\',data_kind:\'synthetic\',instruments:Object.fromEntries(CATALOG.map(a=>[a.code,{source:\'确定性合成示例 · 非真实行情/财报\',as_of:\'2026-10-29\',adjustment:\'synthetic\',completed:true,bars:synthetic(a),fundamentals:demoFundamentals(a)}]))};\\n function series(data,code,{includeLive=false}={}){const r=data.instruments?.[code];if(!r?.bars)return [];if(includeLive)return r.bars;return r.bars.filter((b,i)=>typeof b.completed===\'boolean\'?b.completed:r.completed===true||i<r.bars.length-1)}\\n function metrics(b){if(b.length<2)return null;const closes=b.map(x=>x.close),last=b.at(-1),ret=n=>{const base=b.at(-1-n)?.close;return valid(base)&&base>0&&valid(last.close)&&last.close>0?(last.close/base-1)*100:null};const returns=closes.slice(1).map((c,i)=>c/closes[i]-1);const look=closes.slice(-60),hi=Math.max(...look);return {price:last.close,change:(last.close/b.at(-2).close-1)*100,ma10:b.length>=10?mean(closes.slice(-10)):null,ma20:b.length>=20?mean(closes.slice(-20)):null,ma60:b.length>=60?mean(closes.slice(-60)):null,ret3:ret(3),ret5:ret(5),ret10:ret(10),ret20:ret(20),ret60:ret(60),ret120:ret(120),ret220:ret(220),drawdown:(last.close/hi-1)*100,vol20:returns.length>=20?std(returns.slice(-20))*Math.sqrt(252)*100:null,vol252:returns.length>=252?std(returns.slice(-252))*Math.sqrt(252)*100:null,momentum12:closes.length>=253?(closes.at(-22)/closes.at(-253)-1)*100:null,downside:returns.length>=252?Math.sqrt(mean(returns.slice(-252).map(r=>Math.min(r,0)**2)))*Math.sqrt(252)*100:null,vr:b.length>=6?last.vol/mean(b.slice(-6,-1).map(x=>x.vol)):null} }\\n function beta(b,benchmark){const common=new Map(benchmark.map(x=>[x.date,x.close]));const weeks=[];let prevWeek=\'\';for(const x of b){const d=new Date(x.date+\'T00:00:00Z\');const week=Math.floor((d.getTime()/864e5+3)/7);if(common.has(x.date)){if(week===prevWeek)weeks[weeks.length-1]=[x.close,common.get(x.date)];else weeks.push([x.close,common.get(x.date)]);prevWeek=week}}if(weeks.length<105)return null;const seg=weeks.slice(-105),a=[],m=[];for(let i=1;i<seg.length;i++){a.push(seg[i][0]/seg[i-1][0]-1);m.push(seg[i][1]/seg[i-1][1]-1)}const ma=mean(a),mm=mean(m),den=m.reduce((s,v)=>s+(v-mm)**2,0);return den?a.reduce((s,v,i)=>s+(v-ma)*(m[i]-mm),0)/den:null}\\n function indicator(b,n=3,n1=3){const c=b.map(x=>x.close),e=ema(ema(ema(c,n),n),n),short=e.map((v,i)=>2*v-(i?e[i-1]:v)),mid=ma(short,n1),ma20=ma(c,20),ma60=ma(c,60);return b.map((x,i)=>{const seg=c.slice(Math.max(0,i-19),i+1),vols=b.slice(Math.max(0,i-5),i).map(v=>v.vol),rng=x.high-x.low;return {...x,short:short[i],mid:mid[i],ma20:ma20[i],ma60:ma60[i],width:ma20[i]?4*std(seg)/ma20[i]:0,vr:vols.length&&mean(vols)>0?x.vol/mean(vols):null,pos:rng>0?(x.close-x.low)/rng:.5}})}\\n function signals(b,{enhanced=false}={}){if(b.length<61)return [];const fast=indicator(b,3,3),slow=indicator(b,5,5),out=[];for(let i=60;i<b.length;i++){const x=fast[i],prev=fast[i-1],s=slow[i],ps=slow[i-1],cross=x.short>x.mid&&prev.short<=prev.mid,death=x.short<x.mid&&prev.short>=prev.mid,death5=s.short<s.mid&&ps.short>=ps.mid;const flow=valid(x.netFlow)?x.netFlow/1e8:null,mf=flow===null?null:Math.max(-2,Math.min(2,flow/5));const flow3=b.slice(i-2,i+1).map(row=>row.netFlow),flowTrend=flow3.every(valid)&&flow3.every(value=>value>0)&&flow3[1]>flow3[0]&&flow3[2]>flow3[1]?\'inflow\':flow3.every(valid)&&flow3.every(value=>value<0)&&flow3[1]<flow3[0]&&flow3[2]<flow3[1]?\'outflow\':null;const pc=x.close/b[i-5].close-1,vc=x.vol/b[i-5].vol-1,vpd=pc>0&&vc<0?-1:pc<0&&vc<0?1:pc>0&&vc>0?.5:0,avg=mean(fast.slice(i-20,i).map(v=>v.width)),exp=avg?x.width/avg:1,baseScore=mf===null?null:.4*mf+.3*vpd+.3*(exp-1)*2,score=baseScore===null?null:baseScore+(flowTrend===\'inflow\'?.6:flowTrend===\'outflow\'?-.6:0);let type=null,grade=null,reason=\'\',filtered=false,upgrade=null;\\n if(cross){type=\'buy\';grade=x.pos<.5?\'C\':x.pos>=.8&&x.vr>=1.2&&x.close>x.ma60?\'A\':\'B\';reason=\'N3 SHORTL上穿MIDL\';if(flowTrend===\'inflow\'&&grade===\'C\'){grade=\'B\';reason+=\'；连续3日主力净流入为正且逐日递增，C级提高为B级\'}else if(flowTrend===\'inflow\'&&grade===\'B\')reason+=\'；连续3日主力净流入为正且逐日递增，提高B级权重\';if(enhanced&&score!==null&&grade===\'A\'&&score<-.5){filtered=true;reason+=\'；三因子低于−0.5，过滤\'}}\\n else if(enhanced&&flow!==null&&flow>2&&x.short<x.mid&&x.pos>=.8&&x.vr>=1&&Math.abs(x.short-x.mid)<6){type=\'buy\';grade=\'B\';reason=\'资金增强候选（绝对阈值沿用skill，未校准）\'}\\n if(type===\'buy\'&&grade===\'B\'&&i>=120){const priorHigh=Math.max(...b.slice(i-120,i).map(row=>row.close)),decline=(1-x.close/priorHigh)*100,priorBullish=b[i-1].close>b[i-1].open&&b[i-2].close>b[i-2].open;if(decline>40&&priorBullish){grade=\'A\';upgrade={from:\'B\',prior120High:priorHigh,decline120:decline,priorBullishDays:2};reason+=`；B级升级A级：较前120日最高收盘回落${decline.toFixed(1)}%，且前2日均收阳`}}\\n if(!type&&((enhanced&&death&&flow!==null&&flow< -3)||(flowTrend===\'outflow\'&&death)||death5)){type=\'sell\';grade=x.pos<=.4||x.vr>=1.5||(enhanced&&death&&flow!==null&&flow< -3)||flowTrend===\'outflow\'?\'strong\':\'normal\';if(enhanced&&vpd<0&&mf!==null&&mf<0)grade=\'strong\';reason=death5?\'N5 SHORTL下穿MIDL\':\'N3死叉与资金流出确认\';if(flowTrend===\'outflow\')reason+=\'；连续3日主力净流出为负且逐日扩大，提高哭脸卖出权重\'}\\n if(type)out.push({i,date:x.date,type,grade,reason,filtered,price:x.close,vr:x.vr,pos:x.pos,score,baseScore,mf,vpd,exp,flowTrend,flowTrendValues:flowTrend?flow3:null,...(upgrade?{upgradedFrom:\'B\',upgrade}:{}),provisional:x.completed===false,observed_at:x.observed_at||null,enhancedApplied:enhanced&&mf!==null})}return out}\\n function factorRows(data,weights,selectedAssets=null){const assets=selectedAssets===null?CATALOG.filter(x=>x.type===\'stock\'&&x.watch&&(x.market||\'CN\')===\'CN\'):selectedAssets.filter(x=>x.type===\'stock\'),all=assets.map(a=>{const f=data.instruments?.[a.code]?.fundamentals||{},m=metrics(series(data,a.code));return {asset:a,raw:{...f,invPb:valid(f.pb)&&f.pb>0?1/f.pb:null,momentum12:m?.momentum12??null,vol252:m?.vol252??null,downside:m?.downside??null,beta104:beta(series(data,a.code),(a.market||\'CN\')===\'CN\'?series(data,\'510300\'):(data.external||[]).find(r=>r.symbol===(a.market===\'US\'?\'usQQQ\':\'hkHSTECH\'))?.history||[])},scores:{},missing:[]}});const pct=(vals,v,d)=>{if(vals.length<3||!valid(v))return null;const sorted=[...vals].sort((a,b)=>a-b),q=p=>sorted[Math.floor((sorted.length-1)*p)],lo=q(.025),hi=q(.975),x=Math.max(lo,Math.min(hi,v)),clipped=vals.map(v=>Math.max(lo,Math.min(hi,v))),less=clipped.filter(v=>d*v<d*x).length,equal=clipped.filter(v=>v===x).length;return (less+(equal+1)/2)/vals.length*100};\\n for(const def of FACTOR_DEFS){for(const row of all){let sum=0,complete=true;for(const [key,w,dir,label] of def.parts){const vals=all.filter(r=>(r.asset.market||\'CN\')===(row.asset.market||\'CN\')).filter(r=>!(def.id===\'value\'&&!(r.raw.pe>0&&r.raw.pb>0))).map(r=>r.raw[key]).filter(valid);const val=def.id===\'value\'&&!(row.raw.pe>0&&row.raw.pb>0)?null:row.raw[key];const score=pct(vals,val,dir);if(score===null){complete=false;row.missing.push(label)}else sum+=score*w}row.scores[def.id]=complete?sum:null}}\\n const total=weights.reduce((a,b)=>a+b,0);for(const row of all){row.coverage=total?FACTOR_DEFS.reduce((s,d,i)=>s+(row.scores[d.id]!==null?weights[i]:0),0)/total:0;row.total=total&&weights.every((w,i)=>!w||row.scores[FACTOR_DEFS[i].id]!==null)?FACTOR_DEFS.reduce((s,d,i)=>s+(row.scores[d.id]??0)*weights[i],0)/total:null}return all.sort((a,b)=>(b.total??-1)-(a.total??-1))}\\n function validateCatalog(items){\\n  if(!Array.isArray(items)||items.length>200)throw Error(\'证券目录最多200条\');\\n  const seen=new Set();\\n  return items.map(item=>{\\n   if(!item||![\'CN\',\'HK\',\'US\'].includes(item.market)||![\'stock\',\'etf\'].includes(item.type))throw Error(\'证券目录市场或类型无效\');\\n   const symbol=String(item.symbol||\'\'),id=item.market===\'CN\'?symbol:item.market+\'.\'+symbol;\\n   if(item.code!==id||!({CN:/^\\\\d{6}$/,HK:/^\\\\d{5}$/,US:/^[A-Z][A-Z0-9.-]{0,14}$/}[item.market]).test(symbol)||seen.has(id))throw Error(\'证券标识无效或重复\');\\n   if(typeof item.name!==\'string\'||!item.name.trim()||item.name.length>100||/[<>\\\\x00-\\\\x1f]/.test(item.name))throw Error(\'证券名称无效\');\\n   const currency=/^[A-Z]{3}$/.test(item.currency||\'\')?item.currency:({CN:\'CNY\',HK:\'HKD\',US:\'USD\'})[item.market];seen.add(id);\\n   return {code:id,symbol,name:item.name,market:item.market,type:item.type,currency,watch:item.watch===true,benchmark:BENCH_CODES.includes(id),listed:validDate(item.listed)?item.listed:null,...(typeof item.verified_name===\'string\'?{verified_name:item.verified_name.slice(0,100)}:{})};\\n  });\\n }\\n function validateSnapshot(obj){if(!obj||typeof obj!==\'object\'||!obj.instruments||typeof obj.instruments!==\'object\'||Array.isArray(obj.instruments))throw Error(\'需要 instruments 对象\');const declared=obj.catalog?validateCatalog(obj.catalog):null,registry=declared||CATALOG;const clean={data_kind:\'uploaded\',as_of:obj.as_of||null,instruments:{},...(declared?{catalog:declared,watchlist_revision:obj.watchlist_revision||0}:{})};for(const [code,r] of Object.entries(obj.instruments)){if(!registry.some(a=>a.code===code))throw Error(\'不在当前标的清单：\'+code);if(!r||!r.source||typeof r.source!==\'string\'||r.source.length>250)throw Error(code+\' 缺少来源\');if(!validDate(r.as_of)||r.as_of>new Intl.DateTimeFormat(\'sv-SE\',{timeZone:\'Asia/Shanghai\'}).format(new Date()))throw Error(code+\' 数据日期无效\');if(!Array.isArray(r.bars)||r.bars.length>2000)throw Error(code+\' bars最多2000条\');if(![\'qfq\',\'hfq\',\'none\',\'provider\'].includes(r.adjustment))throw Error(code+\' 需声明复权口径 qfq/hfq/none\');let prev=\'\';const asset=registry.find(a=>a.code===code);const bars=r.bars.map(x=>{if(!validDate(x.date)||x.date<=prev||x.date>r.as_of)throw Error(code+\' 日期须升序、无重复且不晚于快照日期\');if(asset.listed&&x.date<asset.listed)throw Error(code+\' 含上市前价格\');prev=x.date;for(const k of [\'open\',\'high\',\'low\',\'close\',\'vol\'])if(!valid(x[k])||(k===\'vol\'?x[k]<0:x[k]<=0))throw Error(code+\' OHLC/成交量无效\');if(x.low>Math.min(x.open,x.close)||x.high<Math.max(x.open,x.close))throw Error(code+\' OHLC关系不一致\');const average=valid(x.intradayAverage)&&x.intradayAverage>=x.low&&x.intradayAverage<=x.high?x.intradayAverage:null;return {date:x.date,open:x.open,high:x.high,low:x.low,close:x.close,vol:x.vol,netFlow:valid(x.netFlow)?x.netFlow:null,intradayAverage:average,intradayAverageSource:average&&typeof x.intradayAverageSource===\'string\'?x.intradayAverageSource.slice(0,100):null,...(typeof x.completed===\'boolean\'?{completed:x.completed}:{}),observed_at:typeof x.observed_at===\'string\'?x.observed_at:null,bar_source:typeof x.bar_source===\'string\'?x.bar_source:null}});const fundamentals={};if(r.fundamentals){for(const [key,val] of Object.entries(r.fundamentals)){if(typeof val===\'string\')fundamentals[key]=val.slice(0,key.endsWith(\'_url\')?2000:250);else if(val===null||valid(val))fundamentals[key]=val}}clean.instruments[code]={source:r.source,as_of:r.as_of,adjustment:r.adjustment,completed:r.completed===true,bars,fundamentals,...(r.research_evidence&&typeof r.research_evidence===\'object\'?{research_evidence:JSON.parse(JSON.stringify(r.research_evidence))}:{})};}return clean}\\n function summarizeOrders(input){let units=0,basis=0,buyCount=0,realizedProfit=0,fillCount=0,firstTradeDate=null;const orders=input.map(order=>{const o={...order,cycleReturn:null,cycleBuyCount:null,cycleBuyCost:null,cycleNetProceeds:null,cycleProfit:null};if(o.status!==\'模拟成交\'||!valid(o.price)||o.price<=0||!valid(o.qty)||o.qty<=0)return o;const cost=valid(o.cost)?o.cost:0;if(o.type===\'buy\'){units+=o.qty;basis+=o.qty*o.price+cost;buyCount++}else if(o.type===\'sell\'&&units>0&&o.qty<=units){const allocated=basis*o.qty/units,received=o.qty*o.price-cost,profit=received-allocated;o.cycleBuyCount=buyCount;o.cycleBuyCost=allocated;o.cycleNetProceeds=received;o.cycleProfit=profit;o.cycleReturn=allocated>0?profit/allocated*100:null;realizedProfit+=profit;units-=o.qty;basis-=allocated;if(units===0){basis=0;buyCount=0}}else return o;fillCount++;firstTradeDate??=o.date;return o});return {orders,realizedProfit,openCost:basis,openUnits:units,fillCount,firstTradeDate}}\\n function signalPlan(data,code,p){\\n  const raw=series(data,code).filter(b=>!p.end||b.date<=p.end),baseline=signals(raw,{enhanced:p.enhanced});\\n  if(!p.wyckoff)return {raw,signals:baseline,wyckoff:null};\\n  const result=WyckoffEngine.integrate(raw,baseline);return {raw,signals:result.signals,wyckoff:{...result,rows:result.rows.filter(x=>x.date>=p.start&&x.date<=p.end)}};\\n }\\n function backtest(data,code,p){\\n const {raw,signals:all,wyckoff}=signalPlan(data,code,p);\\n const inRange=x=>x.date>=p.start&&x.date<=p.end;\\n const bars=raw.filter(inRange),confirmedByDate=new Set(raw.map(b=>b.date));\\n const chartBars=series(data,code,{includeLive:true});\\n const confirmedSignals=all.filter(inRange);\\n const provisionalSignals=chartBars.some(b=>inRange(b)&&!confirmedByDate.has(b.date))\\n  ?signals(chartBars.filter(b=>b.date<=p.end).map(b=>({...b,completed:confirmedByDate.has(b.date)})),{enhanced:p.enhanced}).filter(s=>s.provisional&&inRange(s)):[];\\n const marketByCode=new Map(CATALOG.map(a=>[a.code,a.market||\'CN\']));\\n const market=marketByCode.get(code)||\'CN\';\\n // Use observed dates in the same market, so a missing or provisional bar never rolls an order forward.\\n const ownDates=new Set(chartBars.map(b=>b.date)),sessionDates=new Set(ownDates);\\n for(const [other,record] of Object.entries(data.instruments||{})){\\n  if(other!==code&&marketByCode.get(other)!==market)continue;\\n  if(other!==code)for(const b of series(data,other,{includeLive:true}))sessionDates.add(b.date);\\n  const quote=record?.latest_quote;\\n  if(validDate(quote?.date)&&valid(quote.open)&&quote.open>0)sessionDates.add(quote.date);\\n }\\n const sessions=[...sessionDates].sort(),nextSession=new Map(sessions.map((date,i)=>[date,sessions[i+1]??null]));\\n const benchMaps=p.marketGate&&market===\'CN\'\\n  ?BENCH_CODES.map(c=>new Map(series(data,c).map((b,i,arr)=>[b.date,i>=9?{close:b.close,ma10:mean(arr.slice(i-9,i+1).map(x=>x.close))}:null]))):null;\\n const orders=[],scheduled=new Map();\\n const shownSignals=[...confirmedSignals,...provisionalSignals].sort((a,b)=>a.date.localeCompare(b.date));\\n for(const s of shownSignals){\\n  const executionMode=s.type===\'buy\'&&s.grade===\'A\'?(p.aExecution===\'signal_open\'?\'signal_open\':\'next_open\'):p.execution;\\n  const date=s.provisional?null:(executionMode===\'vwap\'||executionMode===\'signal_open\')?s.date:nextSession.get(s.date)??null;\\n  const order={signal:s.date,date,type:s.type,grade:s.grade,executionMode,status:\'未成交/跳过\',reason:\'\',price:null,qty:0,cost:null,positionPct:null};\\n  orders.push(order);\\n  if(s.provisional){order.status=\'待信号确认\';order.reason=\'盘中信号会随刷新变化；收盘确认后才进入历史回测\';continue;}\\n  if(s.filtered)order.reason=s.filterReason||\'三因子过滤\';\\n  else if(s.grade===\'C\')order.reason=\'C级默认跳过\';\\n  else if(s.type===\'buy\'&&benchMaps){\\n   const benchmarks=benchMaps.map(m=>m.get(s.date));\\n   if(benchmarks.some(x=>!x))order.reason=\'六ETF历史不足，暂停该笔新增模拟\';\\n   else if(benchmarks.filter(x=>x.close<x.ma10).length>=4)order.reason=\'六ETF中至少4只低于MA10，过滤买入\';\\n  }\\n  if(order.reason)continue;\\n  if(date&&date>p.end){order.status=\'区间外\';order.reason=(executionMode===\'vwap\'||executionMode===\'signal_open\'?\'信号日\':\'下一交易日\')+\'超出当前回测结束日\';}\\n  else if(!date||!confirmedByDate.has(date)){\\n   const historicalGap=date&&sessions.at(-1)>date;\\n   order.status=historicalGap?\'未成交/跳过\':(executionMode===\'vwap\'||executionMode===\'signal_open\'?\'待执行日线\':\'待次日日线\');\\n   order.reason=!date?\'等待执行日的收盘日线\'\\n    :ownDates.has(date)?\'执行日日线尚未确认收盘\':\'当前快照缺少执行日的本标的日线\';\\n   if(historicalGap)order.reason+=\'，订单未顺延\';\\n  }else scheduled.set(date,{s,order,executionMode});\\n }\\n if(!bars.length)return {error:\'所选区间没有已确认收盘日线\',bars,signals:confirmedSignals,provisionalSignals,orders,wyckoff};\\n const fee=p.fee/10000,slip=p.slip/10000;\\n let cash=p.capital,units=0,peak=cash,dd=0;\\n const net=[],hold=[];\\n for(const b of bars){\\n  const execution=scheduled.get(b.date);\\n  if(execution){\\n   const {s,order,executionMode}=execution;\\n   const buy=s.type===\'buy\';\\n   let reason=\'\',price=null,qty=0,cost=null,positionPct=null;\\n   if(!buy&&!units)reason=\'空仓，无可卖模拟单位\';\\n   if(!reason&&buy&&cash<=0)reason=\'已满仓（100%），跳过买入\';\\n   if(!reason&&buy&&p.position===100&&units>0)reason=\'已按100%研究仓位建仓，跳过买入\';\\n   if(!reason){\\n    if(b.vol<=0||b.high===b.low)reason=\'无量或单一价格，保守不成交\';\\n    else if(executionMode===\'vwap\'){\\n     if(!valid(b.intradayAverage)||b.intradayAverage<b.low||b.intradayAverage>b.high)reason=\'信号当日缺少可核验成交额/成交量，无法计算分时均价\';\\n     else price=b.intradayAverage*(buy?1+slip:1-slip);\\n    }else if([\'open\',\'next_open\',\'signal_open\'].includes(executionMode))price=b.open*(buy?1+slip:1-slip);\\n    else{\\n     const limit=s.price*(buy?1-p.limit/100:1+p.limit/100);\\n     if(buy)price=b.open<=limit?Math.min(b.open*(1+slip),limit):b.low<limit?limit:null;\\n     else price=b.open>=limit?Math.max(b.open*(1-slip),limit):b.high>limit?limit:null;\\n     if(price===null)reason=\'次日未穿越限价，保留未成交\';\\n    }\\n   }\\n   if(price!==null){\\n    if(buy){\\n     const lotCost=price*p.lot*(1+fee);\\n     const budget=Math.min(cash,(cash+units*price)*(p.position/100));\\n     qty=Math.floor(budget/lotCost)*p.lot;\\n     if(qty<=0){\\n      reason=cash<lotCost?\'剩余现金不足一个研究交易单位（含费用）\':\'单次研究仓位不足一个交易单位（含费用）\';\\n      price=null;\\n     }\\n    }else qty=units;\\n    if(price!==null){\\n     const gross=qty*price;\\n     cost=gross*fee;\\n     if(buy){cash=Math.max(0,cash-(gross+cost));units+=qty;}\\n     else {cash+=gross-cost;units=0;}\\n     const value=units*price;\\n     positionPct=100*value/(cash+value);\\n    }\\n   }\\n   const executionReason=executionMode===\'vwap\'?`研究成交假设（分时均价来源：${b.intradayAverageSource||\'日线成交额/成交量\'}）`:executionMode===\'signal_open\'?\'研究对照情景（信号日开盘，包含前视偏差）\':\'研究成交假设\';\\n   Object.assign(order,{status:price===null?\'未成交/跳过\':\'模拟成交\',reason:reason||executionReason,price,qty,cost,positionPct});\\n  }\\n  const equity=cash+units*b.close;\\n  peak=Math.max(peak,equity);dd=Math.max(dd,(peak-equity)/peak*100);\\n  net.push((equity/p.capital-1)*100);hold.push((b.close/bars[0].open-1)*100);\\n }\\n const summary=summarizeOrders(orders),last=bars.at(-1);\\n const trades=summary.orders.filter(o=>o.status===\'模拟成交\').map(({signal,date,type,grade,price,qty,cost,cycleReturn})=>\\n  ({signal,date,type,grade,price,qty,cost,pnl:cycleReturn}));\\n const completed=trades.filter(t=>t.pnl!==null);\\n const openValue=summary.openUnits*last.close,openProfit=openValue-summary.openCost;\\n const openPosition=summary.openUnits>0&&summary.openCost>0?{units:summary.openUnits,cost:summary.openCost,value:openValue,profit:openProfit,return:openProfit/summary.openCost*100,price:last.close,date:last.date,buyDate:trades.findLast(t=>t.type===\'buy\')?.date}:null;\\n return {bars,wyckoff,signals:confirmedSignals,provisionalSignals,net,hold,trades,...summary,openPosition,cash,units,capital:p.capital,ret:net.at(-1),dd,completed:completed.length,win:completed.length?completed.filter(t=>t.pnl>0).length/completed.length*100:null,lastEquity:cash+units*last.close}}\\n return {mean,std,valid,ema,ma,clone,demo,series,metrics,indicator,signals,factorRows,validateCatalog,validateSnapshot,summarizeOrders,signalPlan,backtest};\\n})();\\nif(typeof module!==\'undefined\')module.exports=RiskEngine;\\n", "app.js": "\'use strict\';\\n// All market, account, event and research data in this prototype is synthetic.\\nconst $=s=>document.querySelector(s);\\nconst icons={wallet:\'M3 5h16v4H5a2 2 0 0 1 0-4ZM3 7v13h18V9H5M16 12h5v5h-5Z\',home:\'M3 10 12 3l9 7v11h-6v-7H9v7H3Z\',chart:\'M4 20V13h3v7M10 20V8h3v12M16 20V3h3v17\',folder:\'M3 6h7l2 3h9v12H3Z\',nodes:\'M12 8v5m-6 4 6-4 6 4M15 5a3 3 0 1 1-6 0 3 3 0 0 1 6 0ZM8 19a3 3 0 1 1-6 0 3 3 0 0 1 6 0Zm14 0a3 3 0 1 1-6 0 3 3 0 0 1 6 0Z\',smile:\'M8 14q4 5 8 0M8 9h.01M16 9h.01M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0Z\',plan:\'M8 3H4v19h16V3h-4M8 1h8v5H8ZM8 11h8M8 15h8M8 19h4\',clock:\'M12 7v6l4 2M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0Z\',search:\'m21 21-5-5M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0Z\',arrow:\'m9 5 7 7-7 7\',plus:\'M12 5v14M5 12h14\',close:\'m6 6 12 12M6 18 18 6\',info:\'M12 11v6M12 7h.01M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0Z\',download:\'M12 3v12m-5-5 5 5 5-5M4 17v4h16v-4\',check:\'m5 12 4 4L19 6\',shield:\'M12 2 3 6v6q1 7 9 10 8-3 9-10V6ZM8 12l3 3 5-6\',settings:\'M4 6h16M4 12h16M4 18h16M8 3v6m8 0v6m-6 0v6\',refresh:\'M20 8a8 8 0 1 0 0 9M20 3v5h-5\'};\\nfunction icon(n){return `<svg viewBox=\\"0 0 24 24\\" fill=\\"none\\" stroke=\\"currentColor\\" stroke-width=\\"1.7\\" stroke-linecap=\\"round\\" stroke-linejoin=\\"round\\" aria-hidden=\\"true\\"><path d=\\"${icons[n]||icons.chart}\\"/></svg>`}\\nfunction lineChart(data,{color=\'var(--teal)\',height=255,reference=null,min=null,max=null,labels=[\'07-29\',\'08-14\',\'09-01\',\'09-17\',\'10-12\',\'10-28\'],second=null,unit=\'\',dates=null}={}){const w=800,h=height,left=53,right=13,top=24,bottom=33;let lo=min??Math.min(...data,...(second||[]),...(reference?[reference.value]:[]));let hi=max??Math.max(...data,...(second||[]),...(reference?[reference.value]:[]));const pad=(hi-lo)*.12||1;lo-=pad;hi+=pad;const x=i=>left+i/(data.length-1)*(w-left-right),y=v=>top+(hi-v)/(hi-lo)*(h-top-bottom);const pts=data.map((v,i)=>`${x(i).toFixed(2)},${y(v).toFixed(2)}`).join(\' \');const area=`M${x(0)} ${h-bottom}L${pts.replaceAll(\' \',\'L\')}L${x(data.length-1)} ${h-bottom}Z`;return `<svg class=\\"chart\\" viewBox=\\"0 0 ${w} ${h}\\" role=\\"img\\" aria-label=\\"趋势图，数据模式见页面标注\\"><defs><linearGradient id=\\"fill${height}\\" x1=\\"0\\" y1=\\"0\\" x2=\\"0\\" y2=\\"1\\"><stop offset=\\"0%\\" stop-color=\\"${color}\\" stop-opacity=\\".13\\"/><stop offset=\\"100%\\" stop-color=\\"${color}\\" stop-opacity=\\".015\\"/></linearGradient></defs>${[0,1,2,3,4].map(i=>{const v=lo+(hi-lo)*i/4;return `<line class=\\"grid\\" x1=\\"${left}\\" y1=\\"${y(v)}\\" x2=\\"${w-right}\\" y2=\\"${y(v)}\\"/><text x=\\"${left-10}\\" y=\\"${y(v)+3}\\" text-anchor=\\"end\\">${unit===\'%\'?v.toFixed(0)+\'%\':currency(v,0)}</text>`}).join(\'\')}${labels.map((l,i)=>`<text x=\\"${left+i/(labels.length-1)*(w-left-right)}\\" y=\\"${h-9}\\" text-anchor=\\"${i===0?\'start\':i===labels.length-1?\'end\':\'middle\'}\\">${l}</text>`).join(\'\')}<path d=\\"${area}\\" fill=\\"url(#fill${height})\\"/>${reference?`<line x1=\\"${left}\\" y1=\\"${y(reference.value)}\\" x2=\\"${w-right}\\" y2=\\"${y(reference.value)}\\" stroke=\\"#a9b6c5\\" stroke-dasharray=\\"5 5\\"/><text x=\\"${w-right-4}\\" y=\\"${y(reference.value)-8}\\" text-anchor=\\"end\\">${reference.label}</text>`:\'\'}${second?`<polyline points=\\"${second.map((v,i)=>`${left+i/(second.length-1)*(w-left-right)},${y(v)}`).join(\' \')}\\" fill=\\"none\\" stroke=\\"#a3afbf\\" stroke-width=\\"1.6\\" stroke-dasharray=\\"4 4\\"/>`:\'\'}<polyline points=\\"${pts}\\" fill=\\"none\\" stroke=\\"${color}\\" stroke-width=\\"2.3\\" stroke-linejoin=\\"round\\"/><circle cx=\\"${x(data.length-1)}\\" cy=\\"${y(data.at(-1))}\\" r=\\"4\\" fill=\\"${color}\\" stroke=\\"white\\" stroke-width=\\"2\\"/>${data.map((v,i)=>`<circle cx=\\"${x(i)}\\" cy=\\"${y(v)}\\" r=\\"8\\" fill=\\"transparent\\"><title>${dates?.[i]||\'观察 \'+(i+1)} · 数值 ${currency(v,2)}${unit}</title></circle>`).join(\'\')}</svg>`}\\n", "lightweight-charts.js": "/*!\\n * @license\\n * TradingView Lightweight Charts™ v5.1.0\\n * Copyright (c) 2025 TradingView, Inc.\\n * Licensed under Apache License 2.0 https://www.apache.org/licenses/LICENSE-2.0\\n */\\n!function(){\\"use strict\\";const t={title:\\"\\",visible:!0,lastValueVisible:!0,priceLineVisible:!0,priceLineSource:0,priceLineWidth:1,priceLineColor:\\"\\",priceLineStyle:2,baseLineVisible:!0,baseLineWidth:1,baseLineColor:\\"#B2B5BE\\",baseLineStyle:0,priceFormat:{type:\\"price\\",precision:2,minMove:.01}};var i,n;function s(t,i){const n={0:[],1:[t.lineWidth,t.lineWidth],2:[2*t.lineWidth,2*t.lineWidth],3:[6*t.lineWidth,6*t.lineWidth],4:[t.lineWidth,4*t.lineWidth]}[i];t.setLineDash(n)}function e(t,i,n,s){t.beginPath();const e=t.lineWidth%2?.5:0;t.moveTo(n,i+e),t.lineTo(s,i+e),t.stroke()}function r(t,i){if(!t)throw new Error(\\"Assertion failed\\"+(i?\\": \\"+i:\\"\\"))}function h(t){if(void 0===t)throw new Error(\\"Value is undefined\\");return t}function a(t){if(null===t)throw new Error(\\"Value is null\\");return t}function l(t){return a(h(t))}!function(t){t[t.Simple=0]=\\"Simple\\",t[t.WithSteps=1]=\\"WithSteps\\",t[t.Curved=2]=\\"Curved\\"}(i||(i={})),function(t){t[t.Solid=0]=\\"Solid\\",t[t.Dotted=1]=\\"Dotted\\",t[t.Dashed=2]=\\"Dashed\\",t[t.LargeDashed=3]=\\"LargeDashed\\",t[t.SparseDotted=4]=\\"SparseDotted\\"}(n||(n={}));class o{constructor(){this.t=[]}i(t,i,n){const s={h:t,l:i,o:!0===n};this.t.push(s)}_(t){const i=this.t.findIndex((i=>t===i.h));i>-1&&this.t.splice(i,1)}u(t){this.t=this.t.filter((i=>i.l!==t))}p(t,i,n){const s=[...this.t];this.t=this.t.filter((t=>!t.o)),s.forEach((s=>s.h(t,i,n)))}v(){return this.t.length>0}m(){this.t=[]}}function _(t,...i){for(const n of i)for(const i in n)void 0!==n[i]&&Object.prototype.hasOwnProperty.call(n,i)&&![\\"__proto__\\",\\"constructor\\",\\"prototype\\"].includes(i)&&(\\"object\\"!=typeof n[i]||void 0===t[i]||Array.isArray(n[i])?t[i]=n[i]:_(t[i],n[i]));return t}function u(t){return\\"number\\"==typeof t&&isFinite(t)}function c(t){return\\"number\\"==typeof t&&t%1==0}function d(t){return\\"string\\"==typeof t}function f(t){return\\"boolean\\"==typeof t}function p(t){const i=t;if(!i||\\"object\\"!=typeof i)return i;let n,s,e;for(s in n=Array.isArray(i)?[]:{},i)i.hasOwnProperty(s)&&(e=i[s],n[s]=e&&\\"object\\"==typeof e?p(e):e);return n}function v(t){return null!==t}function m(t){return null===t?void 0:t}const w=\\"-apple-system, BlinkMacSystemFont, \'Trebuchet MS\', Roboto, Ubuntu, sans-serif\\";function g(t,i,n){return void 0===i&&(i=w),`${n=void 0!==n?`${n} `:\\"\\"}${t}px ${i}`}class M{constructor(t){this.M={S:1,C:5,P:NaN,k:\\"\\",T:\\"\\",R:\\"\\",D:\\"\\",I:0,V:0,B:0,A:0,L:0},this.O=t}N(){const t=this.M,i=this.F(),n=this.W();return t.P===i&&t.T===n||(t.P=i,t.T=n,t.k=g(i,n),t.A=2.5/12*i,t.I=t.A,t.V=i/12*t.C,t.B=i/12*t.C,t.L=0),t.R=this.H(),t.D=this.U(),this.M}H(){return this.O.N().layout.textColor}U(){return this.O.$()}F(){return this.O.N().layout.fontSize}W(){return this.O.N().layout.fontFamily}}function b(t){return t<0?0:t>255?255:Math.round(t)||0}function x(t){return.199*t[0]+.687*t[1]+.114*t[2]}class S{constructor(t,i){this.j=new Map,this.q=t,i&&(this.j=i)}Y(t,i){if(\\"transparent\\"===t)return t;const n=this.K(t),s=n[3];return`rgba(${n[0]}, ${n[1]}, ${n[2]}, ${i*s})`}Z(t){const i=this.K(t);return{G:`rgb(${i[0]}, ${i[1]}, ${i[2]})`,X:x(i)>160?\\"black\\":\\"white\\"}}J(t){return x(this.K(t))}tt(t,i,n){const[s,e,r,h]=this.K(t),[a,l,o,_]=this.K(i),u=[b(s+n*(a-s)),b(e+n*(l-e)),b(r+n*(o-r)),(c=h+n*(_-h),c<=0||c>1?Math.min(Math.max(c,0),1):Math.round(1e4*c)/1e4)];var c;return`rgba(${u[0]}, ${u[1]}, ${u[2]}, ${u[3]})`}K(t){const i=this.j.get(t);if(i)return i;const n=function(t){const i=document.createElement(\\"div\\");i.style.display=\\"none\\",document.body.appendChild(i),i.style.color=t;const n=window.getComputedStyle(i).color;return document.body.removeChild(i),n}(t),s=n.match(/^rgba?\\\\s*\\\\((\\\\d+),\\\\s*(\\\\d+),\\\\s*(\\\\d+)(?:,\\\\s*(\\\\d*\\\\.?\\\\d+))?\\\\)$/);if(!s){if(this.q.length)for(const i of this.q){const n=i(t);if(n)return this.j.set(t,n),n}throw new Error(`Failed to parse color: ${t}`)}const e=[parseInt(s[1],10),parseInt(s[2],10),parseInt(s[3],10),s[4]?parseFloat(s[4]):1];return this.j.set(t,e),e}}class C{constructor(){this.it=[]}nt(t){this.it=t}st(t,i,n){this.it.forEach((s=>{s.st(t,i,n)}))}}class y{st(t,i,n){t.useBitmapCoordinateSpace((t=>this.et(t,i,n)))}}class P extends y{constructor(){super(...arguments),this.rt=null}ht(t){this.rt=t}et({context:t,horizontalPixelRatio:i,verticalPixelRatio:n}){if(null===this.rt||null===this.rt.lt)return;const s=this.rt.lt,e=this.rt,r=Math.max(1,Math.floor(i))%2/2,h=h=>{t.beginPath();for(let a=s.to-1;a>=s.from;--a){const s=e.ot[a],l=Math.round(s._t*i)+r,o=s.ut*n,_=h*n+r;t.moveTo(l,o),t.arc(l,o,_,0,2*Math.PI)}t.fill()};e.ct>0&&(t.fillStyle=e.dt,h(e.ft+e.ct)),t.fillStyle=e.vt,h(e.ft)}}function k(){return{ot:[{_t:0,ut:0,wt:0,gt:0}],vt:\\"\\",dt:\\"\\",ft:0,ct:0,lt:null}}const T={from:0,to:1};class R{constructor(t,i,n){this.Mt=new C,this.bt=[],this.xt=[],this.St=!0,this.O=t,this.Ct=i,this.yt=n,this.Mt.nt(this.bt)}Pt(t){this.kt(),this.St=!0}Tt(){return this.St&&(this.Rt(),this.St=!1),this.Mt}kt(){const t=this.yt.Dt();t.length!==this.bt.length&&(this.xt=t.map(k),this.bt=this.xt.map((t=>{const i=new P;return i.ht(t),i})),this.Mt.nt(this.bt))}Rt(){const t=2===this.Ct.N().mode||!this.Ct.It(),i=this.yt.Et(),n=this.Ct.Vt(),s=this.O.Bt();this.kt(),i.forEach(((i,e)=>{const r=this.xt[e],h=i.At(n),a=i.zt();!t&&null!==h&&i.It()&&null!==a?(r.vt=h.Lt,r.ft=h.ft,r.ct=h.Ot,r.ot[0].gt=h.gt,r.ot[0].ut=i.Ft().Nt(h.gt,a.Wt),r.dt=h.Ht??this.O.Ut(r.ot[0].ut/i.Ft().$t()),r.ot[0].wt=n,r.ot[0]._t=s.jt(n),r.lt=T):r.lt=null}))}}class D extends y{constructor(t){super(),this.qt=t}et({context:t,bitmapSize:i,horizontalPixelRatio:n,verticalPixelRatio:r}){if(null===this.qt)return;const h=this.qt.Yt.It,a=this.qt.Kt.It;if(!h&&!a)return;const l=Math.round(this.qt._t*n),o=Math.round(this.qt.ut*r);t.lineCap=\\"butt\\",h&&l>=0&&(t.lineWidth=Math.floor(this.qt.Yt.ct*n),t.strokeStyle=this.qt.Yt.R,t.fillStyle=this.qt.Yt.R,s(t,this.qt.Yt.Zt),function(t,i,n,s){t.beginPath();const e=t.lineWidth%2?.5:0;t.moveTo(i+e,n),t.lineTo(i+e,s),t.stroke()}(t,l,0,i.height)),a&&o>=0&&(t.lineWidth=Math.floor(this.qt.Kt.ct*r),t.strokeStyle=this.qt.Kt.R,t.fillStyle=this.qt.Kt.R,s(t,this.qt.Kt.Zt),e(t,o,0,i.width))}}class I{constructor(t,i){this.St=!0,this.Gt={Yt:{ct:1,Zt:0,R:\\"\\",It:!1},Kt:{ct:1,Zt:0,R:\\"\\",It:!1},_t:0,ut:0},this.Xt=new D(this.Gt),this.Jt=t,this.yt=i}Pt(){this.St=!0}Tt(t){return this.St&&(this.Rt(),this.St=!1),this.Xt}Rt(){const t=this.Jt.It(),i=this.yt.Qt().N().crosshair,n=this.Gt;if(2===i.mode)return n.Kt.It=!1,void(n.Yt.It=!1);n.Kt.It=t&&this.Jt.ti(this.yt),n.Yt.It=t&&this.Jt.ii(),n.Kt.ct=i.horzLine.width,n.Kt.Zt=i.horzLine.style,n.Kt.R=i.horzLine.color,n.Yt.ct=i.vertLine.width,n.Yt.Zt=i.vertLine.style,n.Yt.R=i.vertLine.color,n._t=this.Jt.ni(),n.ut=this.Jt.si()}}function E(t,i,n,s,e,r){t.fillRect(i+r,n,s-2*r,r),t.fillRect(i+r,n+e-r,s-2*r,r),t.fillRect(i,n,r,e),t.fillRect(i+s-r,n,r,e)}function V(t,i,n,s,e,r){t.save(),t.globalCompositeOperation=\\"copy\\",t.fillStyle=r,t.fillRect(i,n,s,e),t.restore()}function B(t,i,n,s,e,r){t.beginPath(),t.roundRect?t.roundRect(i,n,s,e,r):(t.lineTo(i+s-r[1],n),0!==r[1]&&t.arcTo(i+s,n,i+s,n+r[1],r[1]),t.lineTo(i+s,n+e-r[2]),0!==r[2]&&t.arcTo(i+s,n+e,i+s-r[2],n+e,r[2]),t.lineTo(i+r[3],n+e),0!==r[3]&&t.arcTo(i,n+e,i,n+e-r[3],r[3]),t.lineTo(i,n+r[0]),0!==r[0]&&t.arcTo(i,n,i+r[0],n,r[0]))}function A(t,i,n,s,e,r,h=0,a=[0,0,0,0],l=\\"\\"){if(t.save(),!h||!l||l===r)return B(t,i,n,s,e,a),t.fillStyle=r,t.fill(),void t.restore();const o=h/2;var _;B(t,i+o,n+o,s-h,e-h,(_=-o,a.map((t=>0===t?t:t+_)))),\\"transparent\\"!==r&&(t.fillStyle=r,t.fill()),\\"transparent\\"!==l&&(t.lineWidth=h,t.strokeStyle=l,t.closePath(),t.stroke()),t.restore()}function z(t,i,n,s,e,r,h){t.save(),t.globalCompositeOperation=\\"copy\\";const a=t.createLinearGradient(0,0,0,e);a.addColorStop(0,r),a.addColorStop(1,h),t.fillStyle=a,t.fillRect(i,n,s,e),t.restore()}class L{constructor(t,i){this.ht(t,i)}ht(t,i){this.qt=t,this.ei=i}$t(t,i){return this.qt.It?t.P+t.A+t.I:0}st(t,i,n,s){if(!this.qt.It||0===this.qt.ri.length)return;const e=this.qt.R,r=this.ei.G,h=t.useBitmapCoordinateSpace((t=>{const h=t.context;h.font=i.k;const a=this.hi(t,i,n,s),l=a.ai;return a.li?A(h,l.oi,l._i,l.ui,l.ci,r,l.di,[l.ft,0,0,l.ft],r):A(h,l.fi,l._i,l.ui,l.ci,r,l.di,[0,l.ft,l.ft,0],r),this.qt.pi&&(h.fillStyle=e,h.fillRect(l.fi,l.mi,l.wi-l.fi,l.gi)),this.qt.Mi&&(h.fillStyle=i.D,h.fillRect(a.li?l.bi-l.di:0,l._i,l.di,l.xi-l._i)),a}));t.useMediaCoordinateSpace((({context:t})=>{const n=h.Si;t.font=i.k,t.textAlign=h.li?\\"right\\":\\"left\\",t.textBaseline=\\"middle\\",t.fillStyle=e,t.fillText(this.qt.ri,n.Ci,(n._i+n.xi)/2+n.yi)}))}hi(t,i,n,s){const{context:e,bitmapSize:r,mediaSize:h,horizontalPixelRatio:a,verticalPixelRatio:l}=t,o=this.qt.pi||!this.qt.Pi?i.C:0,_=this.qt.ki?i.S:0,u=i.A+this.ei.Ti,c=i.I+this.ei.Ri,d=i.V,f=i.B,p=this.qt.ri,v=i.P,m=n.Di(e,p),w=Math.ceil(n.Ii(e,p)),g=v+u+c,M=i.S+d+f+w+o,b=Math.max(1,Math.floor(l));let x=Math.round(g*l);x%2!=b%2&&(x+=1);const S=_>0?Math.max(1,Math.floor(_*a)):0,C=Math.round(M*a),y=Math.round(o*a),P=this.ei.Ei??this.ei.Vi??this.ei.Bi,k=Math.round(P*l)-Math.floor(.5*l),T=Math.floor(k+b/2-x/2),R=T+x,D=\\"right\\"===s,I=D?h.width-_:_,E=D?r.width-S:S;let V,B,A;return D?(V=E-C,B=E-y,A=I-o-d-_):(V=E+C,B=E+y,A=I+o+d),{li:D,ai:{_i:T,mi:k,xi:R,ui:C,ci:x,ft:2*a,di:S,oi:V,fi:E,wi:B,gi:b,bi:r.width},Si:{_i:T/l,xi:R/l,Ci:A,yi:m}}}}class O{constructor(t){this.Ai={Bi:0,G:\\"#000\\",Ri:0,Ti:0},this.zi={ri:\\"\\",It:!1,pi:!0,Pi:!1,Ht:\\"\\",R:\\"#FFF\\",Mi:!1,ki:!1},this.Li={ri:\\"\\",It:!1,pi:!1,Pi:!0,Ht:\\"\\",R:\\"#FFF\\",Mi:!0,ki:!0},this.St=!0,this.Oi=new(t||L)(this.zi,this.Ai),this.Ni=new(t||L)(this.Li,this.Ai)}ri(){return this.Fi(),this.zi.ri}Bi(){return this.Fi(),this.Ai.Bi}Pt(){this.St=!0}$t(t,i=!1){return Math.max(this.Oi.$t(t,i),this.Ni.$t(t,i))}Wi(){return this.Ai.Ei??null}Hi(){return this.Ai.Ei??this.Ai.Vi??this.Bi()}Ui(t){this.Ai.Vi=t??void 0}$i(){return this.Fi(),this.zi.It||this.Li.It}ji(){return this.Fi(),this.zi.It}Tt(t){return this.Fi(),this.zi.pi=this.zi.pi&&t.N().ticksVisible,this.Li.pi=this.Li.pi&&t.N().ticksVisible,this.Oi.ht(this.zi,this.Ai),this.Ni.ht(this.Li,this.Ai),this.Oi}qi(){return this.Fi(),this.Oi.ht(this.zi,this.Ai),this.Ni.ht(this.Li,this.Ai),this.Ni}Fi(){this.St&&(this.zi.pi=!0,this.Li.pi=!1,this.Yi(this.zi,this.Li,this.Ai))}}class N extends O{constructor(t,i,n){super(),this.Jt=t,this.Ki=i,this.Zi=n}Yi(t,i,n){if(t.It=!1,2===this.Jt.N().mode)return;const s=this.Jt.N().horzLine;if(!s.labelVisible)return;const e=this.Ki.zt();if(!this.Jt.It()||this.Ki.Gi()||null===e)return;const r=this.Ki.Xi().Z(s.labelBackgroundColor);n.G=r.G,t.R=r.X;const h=2/12*this.Ki.P();n.Ti=h,n.Ri=h;const a=this.Zi(this.Ki);n.Bi=a.Bi,t.ri=this.Ki.Ji(a.gt,e),t.It=!0}}const F=/[1-9]/g;class W{constructor(){this.qt=null}ht(t){this.qt=t}st(t,i){if(null===this.qt||!1===this.qt.It||0===this.qt.ri.length)return;const n=t.useMediaCoordinateSpace((({context:t})=>(t.font=i.k,Math.round(i.Qi.Ii(t,a(this.qt).ri,F)))));if(n<=0)return;const s=i.tn,e=n+2*s,r=e/2,h=this.qt.nn;let l=this.qt.Bi,o=Math.floor(l-r)+.5;o<0?(l+=Math.abs(0-o),o=Math.floor(l-r)+.5):o+e>h&&(l-=Math.abs(h-(o+e)),o=Math.floor(l-r)+.5);const _=o+e,u=Math.ceil(0+i.S+i.C+i.A+i.P+i.I);t.useBitmapCoordinateSpace((({context:t,horizontalPixelRatio:n,verticalPixelRatio:s})=>{const e=a(this.qt);t.fillStyle=e.G;const r=Math.round(o*n),h=Math.round(0*s),l=Math.round(_*n),c=Math.round(u*s),d=Math.round(2*n);if(t.beginPath(),t.moveTo(r,h),t.lineTo(r,c-d),t.arcTo(r,c,r+d,c,d),t.lineTo(l-d,c),t.arcTo(l,c,l,c-d,d),t.lineTo(l,h),t.fill(),e.pi){const r=Math.round(e.Bi*n),a=h,l=Math.round((a+i.C)*s);t.fillStyle=e.R;const o=Math.max(1,Math.floor(n)),_=Math.floor(.5*n);t.fillRect(r-_,a,o,l-a)}})),t.useMediaCoordinateSpace((({context:t})=>{const n=a(this.qt),e=0+i.S+i.C+i.A+i.P/2;t.font=i.k,t.textAlign=\\"left\\",t.textBaseline=\\"middle\\",t.fillStyle=n.R;const r=i.Qi.Di(t,\\"Apr0\\");t.translate(o+s,e+r),t.fillText(n.ri,0,0)}))}}class H{constructor(t,i,n){this.St=!0,this.Xt=new W,this.Gt={It:!1,G:\\"#4c525e\\",R:\\"white\\",ri:\\"\\",nn:0,Bi:NaN,pi:!0},this.Ct=t,this.sn=i,this.Zi=n}Pt(){this.St=!0}Tt(){return this.St&&(this.Rt(),this.St=!1),this.Xt.ht(this.Gt),this.Xt}Rt(){const t=this.Gt;if(t.It=!1,2===this.Ct.N().mode)return;const i=this.Ct.N().vertLine;if(!i.labelVisible)return;const n=this.sn.Bt();if(n.Gi())return;t.nn=n.nn();const s=this.Zi();if(null===s)return;t.Bi=s.Bi;const e=n.en(this.Ct.Vt());t.ri=n.rn(a(e)),t.It=!0;const r=this.sn.Xi().Z(i.labelBackgroundColor);t.G=r.G,t.R=r.X,t.pi=n.N().ticksVisible}}class U{constructor(){this.hn=null,this.an=0}ln(){return this.an}_n(t){this.an=t}Ft(){return this.hn}un(t){this.hn=t}cn(t){return[]}dn(){return[]}It(){return!0}}var $;!function(t){t[t.Normal=0]=\\"Normal\\",t[t.Magnet=1]=\\"Magnet\\",t[t.Hidden=2]=\\"Hidden\\",t[t.MagnetOHLC=3]=\\"MagnetOHLC\\"}($||($={}));class j extends U{constructor(t,i){super(),this.yt=null,this.fn=NaN,this.pn=0,this.vn=!1,this.mn=new Map,this.wn=!1,this.gn=new WeakMap,this.Mn=new WeakMap,this.bn=NaN,this.xn=NaN,this.Sn=NaN,this.Cn=NaN,this.sn=t,this.yn=i;this.Pn=((t,i)=>n=>{const s=i(),e=t();if(n===a(this.yt).kn())return{gt:e,Bi:s};{const t=a(n.zt());return{gt:n.Tn(s,t),Bi:s}}})((()=>this.fn),(()=>this.xn));const n=((t,i)=>()=>{const n=this.sn.Bt().Rn(t()),s=i();return n&&Number.isFinite(s)?{wt:n,Bi:s}:null})((()=>this.pn),(()=>this.ni()));this.Dn=new H(this,t,n)}N(){return this.yn}In(t,i){this.Sn=t,this.Cn=i}En(){this.Sn=NaN,this.Cn=NaN}Vn(){return this.Sn}Bn(){return this.Cn}An(t,i,n){this.wn||(this.wn=!0),this.vn=!0,this.zn(t,i,n)}Vt(){return this.pn}ni(){return this.bn}si(){return this.xn}It(){return this.vn}Ln(){this.vn=!1,this.On(),this.fn=NaN,this.bn=NaN,this.xn=NaN,this.yt=null,this.En(),this.Nn()}Fn(t){if(!this.yn.doNotSnapToHiddenSeriesIndices)return t;const i=this.sn,n=i.Bt();let s=null,e=null;for(const n of i.Wn()){const i=n.Un().Hn(t,-1);if(i){if(i.$n===t)return t;(null===s||i.$n>s)&&(s=i.$n)}const r=n.Un().Hn(t,1);if(r){if(r.$n===t)return t;(null===e||r.$n<e)&&(e=r.$n)}}const r=[s,e].filter(v);if(0===r.length)return t;const h=n.jt(t),a=r.map((t=>Math.abs(h-n.jt(t))));return r[a.indexOf(Math.min(...a))]}jn(t){let i=this.gn.get(t);i||(i=new I(this,t),this.gn.set(t,i));let n=this.Mn.get(t);return n||(n=new R(this.sn,this,t),this.Mn.set(t,n)),[i,n]}ti(t){return t===this.yt&&this.yn.horzLine.visible}ii(){return this.yn.vertLine.visible}qn(t,i){this.vn&&this.yt===t||this.mn.clear();const n=[];return this.yt===t&&n.push(this.Yn(this.mn,i,this.Pn)),n}dn(){return this.vn?[this.Dn]:[]}Kn(){return this.yt}Nn(){this.sn.Zn().forEach((t=>{this.gn.get(t)?.Pt(),this.Mn.get(t)?.Pt()})),this.mn.forEach((t=>t.Pt())),this.Dn.Pt()}Gn(t){return t&&!t.kn().Gi()?t.kn():null}zn(t,i,n){this.Xn(t,i,n)&&this.Nn()}Xn(t,i,n){const s=this.bn,e=this.xn,r=this.fn,h=this.pn,a=this.yt,l=this.Gn(n);this.pn=t,this.bn=isNaN(t)?NaN:this.sn.Bt().jt(t),this.yt=n;const o=null!==l?l.zt():null;return null!==l&&null!==o?(this.fn=i,this.xn=l.Nt(i,o)):(this.fn=NaN,this.xn=NaN),s!==this.bn||e!==this.xn||h!==this.pn||r!==this.fn||a!==this.yt}On(){const t=this.sn.Jn().map((t=>t.Un().Qn())).filter(v),i=0===t.length?null:Math.max(...t);this.pn=null!==i?i:NaN}Yn(t,i,n){let s=t.get(i);return void 0===s&&(s=new N(this,i,n),t.set(i,s)),s}}function q(t){return\\"left\\"===t||\\"right\\"===t}class Y{constructor(t){this.ts=new Map,this.ns=[],this.ss=t}es(t,i){const n=function(t,i){return void 0===t?i:{rs:Math.max(t.rs,i.rs),hs:t.hs||i.hs}}(this.ts.get(t),i);this.ts.set(t,n)}ls(){return this.ss}_s(t){const i=this.ts.get(t);return void 0===i?{rs:this.ss}:{rs:Math.max(this.ss,i.rs),hs:i.hs}}us(){this.cs(),this.ns=[{ds:0}]}fs(t){this.cs(),this.ns=[{ds:1,Wt:t}]}ps(t){this.vs(),this.ns.push({ds:5,Wt:t})}cs(){this.vs(),this.ns.push({ds:6})}ws(){this.cs(),this.ns=[{ds:4}]}gs(t){this.cs(),this.ns.push({ds:2,Wt:t})}Ms(t){this.cs(),this.ns.push({ds:3,Wt:t})}bs(){return this.ns}xs(t){for(const i of t.ns)this.Ss(i);this.ss=Math.max(this.ss,t.ss),t.ts.forEach(((t,i)=>{this.es(i,t)}))}static Cs(){return new Y(2)}static ys(){return new Y(3)}Ss(t){switch(t.ds){case 0:this.us();break;case 1:this.fs(t.Wt);break;case 2:this.gs(t.Wt);break;case 3:this.Ms(t.Wt);break;case 4:this.ws();break;case 5:this.ps(t.Wt);break;case 6:this.vs()}}vs(){const t=this.ns.findIndex((t=>5===t.ds));-1!==t&&this.ns.splice(t,1)}}class K{formatTickmarks(t){return t.map((t=>this.format(t)))}}const Z=\\".\\";function G(t,i){if(!u(t))return\\"n/a\\";if(!c(i))throw new TypeError(\\"invalid length\\");if(i<0||i>16)throw new TypeError(\\"invalid length\\");if(0===i)return t.toString();return(\\"0000000000000000\\"+t.toString()).slice(-i)}class X extends K{constructor(t,i){if(super(),i||(i=1),u(t)&&c(t)||(t=100),t<0)throw new TypeError(\\"invalid base\\");this.Ki=t,this.Ps=i,this.ks()}format(t){const i=t<0?\\"−\\":\\"\\";return t=Math.abs(t),i+this.Ts(t)}ks(){if(this.Rs=0,this.Ki>0&&this.Ps>0){let t=this.Ki;for(;t>1;)t/=10,this.Rs++}}Ts(t){const i=this.Ki/this.Ps;let n=Math.floor(t),s=\\"\\";const e=void 0!==this.Rs?this.Rs:NaN;if(i>1){let r=+(Math.round(t*i)-n*i).toFixed(this.Rs);r>=i&&(r-=i,n+=1),s=Z+G(+r.toFixed(this.Rs)*this.Ps,e)}else n=Math.round(n*i)/i,e>0&&(s=Z+G(0,e));return n.toFixed(0)+s}}class J extends X{constructor(t=100){super(t)}format(t){return`${super.format(t)}%`}}class Q extends K{constructor(t){super(),this.Ds=t}format(t){let i=\\"\\";return t<0&&(i=\\"-\\",t=-t),t<995?i+this.Is(t):t<999995?i+this.Is(t/1e3)+\\"K\\":t<999999995?(t=1e3*Math.round(t/1e3),i+this.Is(t/1e6)+\\"M\\"):(t=1e6*Math.round(t/1e6),i+this.Is(t/1e9)+\\"B\\")}Is(t){let i;const n=Math.pow(10,this.Ds);return i=(t=Math.round(t*n)/n)>=1e-15&&t<1?t.toFixed(this.Ds).replace(/\\\\.?0+$/,\\"\\"):String(t),i.replace(/(\\\\.[1-9]*)0+$/,((t,i)=>i))}}const tt=/[2-9]/g;class it{constructor(t=50){this.Es=0,this.Vs=1,this.Bs=1,this.As={},this.zs=new Map,this.Ls=t}Os(){this.Es=0,this.zs.clear(),this.Vs=1,this.Bs=1,this.As={}}Ii(t,i,n){return this.Ns(t,i,n).width}Di(t,i,n){const s=this.Ns(t,i,n);return((s.actualBoundingBoxAscent||0)-(s.actualBoundingBoxDescent||0))/2}Ns(t,i,n){const s=n||tt,e=String(i).replace(s,\\"0\\");if(this.zs.has(e))return h(this.zs.get(e)).Fs;if(this.Es===this.Ls){const t=this.As[this.Bs];delete this.As[this.Bs],this.zs.delete(t),this.Bs++,this.Es--}t.save(),t.textBaseline=\\"middle\\";const r=t.measureText(e);return t.restore(),0===r.width&&i.length||(this.zs.set(e,{Fs:r,Ws:this.Vs}),this.As[this.Vs]=e,this.Es++,this.Vs++),r}}class nt{constructor(t){this.Hs=null,this.M=null,this.Us=\\"right\\",this.$s=t}js(t,i,n){this.Hs=t,this.M=i,this.Us=n}st(t){null!==this.M&&null!==this.Hs&&this.Hs.st(t,this.M,this.$s,this.Us)}}class st{constructor(t,i,n){this.qs=t,this.$s=new it(50),this.Ys=i,this.O=n,this.F=-1,this.Xt=new nt(this.$s)}Tt(){const t=this.O.Ks(this.Ys);if(null===t)return null;const i=t.Zs(this.Ys)?t.Gs():this.Ys.Ft();if(null===i)return null;const n=t.Xs(i);if(\\"overlay\\"===n)return null;const s=this.O.Js();return s.P!==this.F&&(this.F=s.P,this.$s.Os()),this.Xt.js(this.qs.qi(),s,n),this.Xt}}class et extends y{constructor(){super(...arguments),this.qt=null}ht(t){this.qt=t}Qs(t,i){if(!this.qt?.It)return null;const{ut:n,ct:s,te:e}=this.qt;return i>=n-s-7&&i<=n+s+7?{ie:this.qt,te:e}:null}et({context:t,bitmapSize:i,horizontalPixelRatio:n,verticalPixelRatio:r}){if(null===this.qt)return;if(!1===this.qt.It)return;const h=Math.round(this.qt.ut*r);h<0||h>i.height||(t.lineCap=\\"butt\\",t.strokeStyle=this.qt.R,t.lineWidth=Math.floor(this.qt.ct*n),s(t,this.qt.Zt),e(t,h,0,i.width))}}class rt{constructor(t){this.ne={ut:0,R:\\"rgba(0, 0, 0, 0)\\",ct:1,Zt:0,It:!1},this.se=new et,this.St=!0,this.ee=t,this.re=t.Qt(),this.se.ht(this.ne)}Pt(){this.St=!0}Tt(){return this.ee.It()?(this.St&&(this.he(),this.St=!1),this.se):null}}class ht extends rt{constructor(t){super(t)}he(){this.ne.It=!1;const t=this.ee.Ft(),i=t.ae().ae;if(2!==i&&3!==i)return;const n=this.ee.N();if(!n.baseLineVisible||!this.ee.It())return;const s=this.ee.zt();null!==s&&(this.ne.It=!0,this.ne.ut=t.Nt(s.Wt,s.Wt),this.ne.R=n.baseLineColor,this.ne.ct=n.baseLineWidth,this.ne.Zt=n.baseLineStyle)}}class at extends y{constructor(){super(...arguments),this.qt=null}ht(t){this.qt=t}le(){return this.qt}et({context:t,horizontalPixelRatio:i,verticalPixelRatio:n}){const s=this.qt;if(null===s)return;const e=Math.max(1,Math.floor(i)),r=e%2/2,h=Math.round(s.oe.x*i)+r,a=s.oe.y*n;t.fillStyle=s._e,t.beginPath();const l=Math.max(2,1.5*s.ue)*i;t.arc(h,a,l,0,2*Math.PI,!1),t.fill(),t.fillStyle=s.ce,t.beginPath(),t.arc(h,a,s.ft*i,0,2*Math.PI,!1),t.fill(),t.lineWidth=e,t.strokeStyle=s.de,t.beginPath(),t.arc(h,a,s.ft*i+e/2,0,2*Math.PI,!1),t.stroke()}}const lt=[{fe:0,pe:.25,ve:4,me:10,we:.25,ge:0,Me:.4,be:.8},{fe:.25,pe:.525,ve:10,me:14,we:0,ge:0,Me:.8,be:0},{fe:.525,pe:1,ve:14,me:14,we:0,ge:0,Me:0,be:0}];class ot{constructor(t){this.Xt=new at,this.St=!0,this.xe=!0,this.Se=performance.now(),this.Ce=this.Se-1,this.ye=t}Pe(){this.Ce=this.Se-1,this.Pt()}ke(){if(this.Pt(),2===this.ye.N().lastPriceAnimation){const t=performance.now(),i=this.Ce-t;if(i>0)return void(i<650&&(this.Ce+=2600));this.Se=t,this.Ce=t+2600}}Pt(){this.St=!0}Te(){this.xe=!0}It(){return 0!==this.ye.N().lastPriceAnimation}Re(){switch(this.ye.N().lastPriceAnimation){case 0:return!1;case 1:return!0;case 2:return performance.now()<=this.Ce}}Tt(){return this.St?(this.Rt(),this.St=!1,this.xe=!1):this.xe&&(this.De(),this.xe=!1),this.Xt}Rt(){this.Xt.ht(null);const t=this.ye.Qt().Bt(),i=t.Ie(),n=this.ye.zt();if(null===i||null===n)return;const s=this.ye.Ee(!0);if(s.Ve||!i.Be(s.$n))return;const e={x:t.jt(s.$n),y:this.ye.Ft().Nt(s.gt,n.Wt)},r=s.R,h=this.ye.N().lineWidth,a=this.Ae(this.ze(),r);this.Xt.ht({_e:r,ue:h,ce:a.ce,de:a.de,ft:a.ft,oe:e})}De(){const t=this.Xt.le();if(null!==t){const i=this.Ae(this.ze(),t._e);t.ce=i.ce,t.de=i.de,t.ft=i.ft}}ze(){return this.Re()?performance.now()-this.Se:2599}Le(t,i,n,s){const e=n+(s-n)*i;return this.ye.Qt().Xi().Y(t,e)}Ae(t,i){const n=t%2600/2600;let s;for(const t of lt)if(n>=t.fe&&n<=t.pe){s=t;break}r(void 0!==s,\\"Last price animation internal logic error\\");const e=(n-s.fe)/(s.pe-s.fe);return{ce:this.Le(i,e,s.we,s.ge),de:this.Le(i,e,s.Me,s.be),ft:(h=e,a=s.ve,l=s.me,a+(l-a)*h)};var h,a,l}}class _t extends rt{constructor(t){super(t)}he(){const t=this.ne;t.It=!1;const i=this.ee.N();if(!i.priceLineVisible||!this.ee.It())return;const n=this.ee.Ee(0===i.priceLineSource);n.Ve||(t.It=!0,t.ut=n.Bi,t.R=this.ee.Oe(n.R),t.ct=i.priceLineWidth,t.Zt=i.priceLineStyle)}}class ut extends O{constructor(t){super(),this.Jt=t}Yi(t,i,n){t.It=!1,i.It=!1;const s=this.Jt;if(!s.It())return;const e=s.N(),r=e.lastValueVisible,h=\\"\\"!==s.Ne(),a=0===e.seriesLastValueMode,l=s.Ee(!1);if(l.Ve)return;r&&(t.ri=this.Fe(l,r,a),t.It=0!==t.ri.length),(h||a)&&(i.ri=this.We(l,r,h,a),i.It=i.ri.length>0);const o=s.Oe(l.R),_=this.Jt.Qt().Xi().Z(o);n.G=_.G,n.Bi=l.Bi,i.Ht=s.Qt().Ut(l.Bi/s.Ft().$t()),t.Ht=o,t.R=_.X,i.R=_.X}We(t,i,n,s){let e=\\"\\";const r=this.Jt.Ne();return n&&0!==r.length&&(e+=`${r} `),i&&s&&(e+=this.Jt.Ft().He()?t.Ue:t.$e),e.trim()}Fe(t,i,n){return i?n?this.Jt.Ft().He()?t.$e:t.Ue:t.ri:\\"\\"}}function ct(t,i,n,s){const e=Number.isFinite(i),r=Number.isFinite(n);return e&&r?t(i,n):e||r?e?i:n:s}class dt{constructor(t,i){this.je=t,this.qe=i}Ye(t){return null!==t&&(this.je===t.je&&this.qe===t.qe)}Ke(){return new dt(this.je,this.qe)}Ze(){return this.je}Ge(){return this.qe}Xe(){return this.qe-this.je}Gi(){return this.qe===this.je||Number.isNaN(this.qe)||Number.isNaN(this.je)}xs(t){return null===t?this:new dt(ct(Math.min,this.Ze(),t.Ze(),-1/0),ct(Math.max,this.Ge(),t.Ge(),1/0))}Je(t){if(!u(t))return;if(0===this.qe-this.je)return;const i=.5*(this.qe+this.je);let n=this.qe-i,s=this.je-i;n*=t,s*=t,this.qe=i+n,this.je=i+s}Qe(t){u(t)&&(this.qe+=t,this.je+=t)}tr(){return{minValue:this.je,maxValue:this.qe}}static ir(t){return null===t?null:new dt(t.minValue,t.maxValue)}}class ft{constructor(t,i){this.nr=t,this.sr=i||null}er(){return this.nr}rr(){return this.sr}tr(){return{priceRange:null===this.nr?null:this.nr.tr(),margins:this.sr||void 0}}static ir(t){return null===t?null:new ft(dt.ir(t.priceRange),t.margins)}}const pt=[2,4,8,16,32,64,128,256,512],vt=\\"Custom series with conflation reducer must have a priceValueBuilder method\\";class mt extends rt{constructor(t,i){super(t),this.hr=i}he(){const t=this.ne;t.It=!1;const i=this.hr.N();if(!this.ee.It()||!i.lineVisible)return;const n=this.hr.ar();null!==n&&(t.It=!0,t.ut=n,t.R=i.color,t.ct=i.lineWidth,t.Zt=i.lineStyle,t.te=this.hr.N().id)}}class wt extends O{constructor(t,i){super(),this.ye=t,this.hr=i}Yi(t,i,n){t.It=!1,i.It=!1;const s=this.hr.N(),e=s.axisLabelVisible,r=\\"\\"!==s.title,h=this.ye;if(!e||!h.It())return;const a=this.hr.ar();if(null===a)return;r&&(i.ri=s.title,i.It=!0),i.Ht=h.Qt().Ut(a/h.Ft().$t()),t.ri=this.lr(s.price),t.It=!0;const l=this.ye.Qt().Xi().Z(s.axisLabelColor||s.color);n.G=l.G;const o=s.axisLabelTextColor||l.X;t.R=o,i.R=o,n.Bi=a}lr(t){const i=this.ye.zt();return null===i?\\"\\":this.ye.Ft().Ji(t,i.Wt)}}class gt{constructor(t,i){this.ye=t,this.yn=i,this._r=new mt(t,this),this.qs=new wt(t,this),this.ur=new st(this.qs,t,t.Qt())}cr(t){_(this.yn,t),this.Pt(),this.ye.Qt().dr()}N(){return this.yn}pr(){return this._r}vr(){return this.ur}mr(){return this.qs}Pt(){this._r.Pt(),this.qs.Pt()}ar(){const t=this.ye,i=t.Ft();if(t.Qt().Bt().Gi()||i.Gi())return null;const n=t.zt();return null===n?null:i.Nt(this.yn.price,n.Wt)}}class Mt{constructor(){this.wr=new WeakMap}gr(t,i,n){const s=1/i*n;if(t>=s)return 1;const e=s/t,r=Math.pow(2,Math.floor(Math.log2(e)));return Math.min(r,512)}Mr(t,i,n,s=!1,e){if(0===t.length||i<=1)return t;const r=this.br(i);if(r<=1)return t;const h=this.Sr(t);let a=h.Cr.get(r);return void 0!==a||(a=this.yr(t,r,n,s,e,h.Cr),h.Cr.set(r,a)),a}Pr(t,i,n,s,e=!1,r){if(n<1||0===t.length)return t;const h=this.Sr(t),a=h.Cr.get(n);if(!a)return this.Mr(t,n,s,e,r);const l=this.kr(t,i,n,a,e,s,r);return h.Cr.set(n,l),l}br(t){if(t<=2)return 2;for(const i of pt)if(t<=i)return i;return 512}Tr(t){if(0===t.length)return 0;const i=t[0],n=t[t.length-1];return 31*t.length+17*i.$n+13*n.$n}yr(t,i,n,s=!1,e,r=new Map){if(2===i)return this.Rr(t,2,n,s,e);const h=i/2;let a=r.get(h);return a||(a=this.yr(t,h,n,s,e,r),r.set(h,a)),this.Dr(a,n,s,e)}Rr(t,i,n,s=!1,e){const r=this.Ir(t,i,n,s,e);return this.Er(r,s)}Dr(t,i,n=!1,s){const e=this.Ir(t,2,i,n,s);return this.Er(e,n)}Ir(t,i,n,s=!1,e){const r=[];for(let h=0;h<t.length;h+=i){if(t.length-h>=i){const i=this.Vr(t[h],t[h+1],n,s,e);i.Br=!1,r.push(i)}else if(0===r.length)r.push(this.Ar(t[h],!0));else{const i=r[r.length-1];r[r.length-1]=this.zr(i,t[h],n,s,e)}}return r}Lr(t,i){return(t??1)+(i??1)}Vr(t,i,n,s=!1,e){if(!s||!n||!e){const n=t.Wt[1]>i.Wt[1]?t.Wt[1]:i.Wt[1],s=t.Wt[2]<i.Wt[2]?t.Wt[2]:i.Wt[2];return{Or:t.$n,Nr:i.$n,Fr:t.wt,Wr:i.wt,Hr:t.Wt[0],Ur:n,$r:s,jr:i.Wt[3],qr:this.Lr(t.qr,i.qr),Yr:void 0,Br:!1}}const r=n(this.Kr(t,e),this.Kr(i,e)),h=e(r),a=h.length?h[h.length-1]:0;return{Or:t.$n,Nr:i.$n,Fr:t.wt,Wr:i.wt,Hr:t.Wt[0],Ur:Math.max(t.Wt[1],a),$r:Math.min(t.Wt[2],a),jr:a,qr:this.Lr(t.qr,i.qr),Yr:r,Br:!1}}zr(t,i,n,s=!1,e){if(!s||!n||!e)return{Or:t.Or,Nr:i.$n,Fr:t.Fr,Wr:i.wt,Hr:t.Hr,Ur:t.Ur>i.Wt[1]?t.Ur:i.Wt[1],$r:t.$r<i.Wt[2]?t.$r:i.Wt[2],jr:i.Wt[3],qr:t.qr+(i.qr??1),Yr:t.Yr,Br:!1};const r=t.Yr,h=this.Kr(i,e),a=r?{data:r,index:t.Or,originalTime:t.Fr,time:t.Fr,priceValues:e(r)}:null,l=a?n(a,h):h.data,o=a?e(l):h.priceValues,_=o.length?o[o.length-1]:0;return{Or:t.Or,Nr:i.$n,Fr:t.Fr,Wr:i.wt,Hr:t.Hr,Ur:Math.max(t.Ur,_),$r:Math.min(t.$r,_),jr:_,qr:t.qr+(i.qr??1),Yr:l,Br:!1}}Zr(t,i,n,s,e,r,h=!1,a){const l=i===s?e:t[i];if(n-i==1)return this.Ar(l,!0);const o=i+1===s?e:t[i+1];let _=this.Vr(l,o,r,h,a);for(let l=i+2;l<n;l++){const i=l===s?e:t[l];_=this.zr(_,i,r,h,a)}return _}Kr(t,i){const n=t.le??{};return{data:t.le,index:t.$n,originalTime:t.Gr,time:t.wt,priceValues:i(n)}}Xr(t,i=!1){const n=!0===i,s=!!t.Yr;return{...{$n:t.Or,wt:t.Fr,Gr:t.Fr,Wt:[n?t.jr:t.Hr,t.Ur,t.$r,t.jr],qr:t.qr},le:n?s?t.Yr:{wt:t.Fr}:void 0}}Er(t,i=!1){return t.map((t=>this.Xr(t,i)))}kr(t,i,n,s,e=!1,r,h){if(0===s.length)return s;const a=t.length-1,l=Math.floor(a/n)*n;if(Math.min(l+n,t.length)-l<n&&t.length>n){const s=t.slice();return s[s.length-1]=i,this.Mr(s,n,r,e,h)}if(Math.floor((a-1)/n)===Math.floor(a/n)||1===s.length){const o=Math.min(l+n,t.length),_=o-l;if(_<=0)return s;const u=1===_?this.Ar(l===a?i:t[l],!0):this.Zr(t,l,o,a,i,r,e,h);return s[s.length-1]=this.Xr(u,e),s}{const s=t.slice();return s[s.length-1]=i,this.Mr(s,n,r,e,h)}}Ar(t,i=!1){return{Or:t.$n,Nr:t.$n,Fr:t.wt,Wr:t.wt,Hr:t.Wt[0],Ur:t.Wt[1],$r:t.Wt[2],jr:t.Wt[3],qr:t.qr??1,Yr:t.le,Br:i}}Sr(t){const i=this.Jr(t),n=this.Tr(t);return i.Qr!==n&&(i.Cr.clear(),i.Qr=n),i}Jr(t){let i=this.wr.get(t);return void 0===i&&(i={Qr:this.Tr(t),Cr:new Map},this.wr.set(t,i)),i}}class bt extends U{constructor(t){super(),this.sn=t}Qt(){return this.sn}}const xt={Bar:(t,i,n,s)=>{const e=i.upColor,r=i.downColor,h=a(t(n,s)),o=l(h.Wt[0])<=l(h.Wt[3]);return{th:h.R??(o?e:r)}},Candlestick:(t,i,n,s)=>{const e=i.upColor,r=i.downColor,h=i.borderUpColor,o=i.borderDownColor,_=i.wickUpColor,u=i.wickDownColor,c=a(t(n,s)),d=l(c.Wt[0])<=l(c.Wt[3]);return{th:c.R??(d?e:r),ih:c.Ht??(d?h:o),nh:c.sh??(d?_:u)}},Custom:(t,i,n,s)=>({th:a(t(n,s)).R??i.color}),Area:(t,i,n,s)=>{const e=a(t(n,s));return{th:e.vt??i.lineColor,vt:e.vt??i.lineColor,eh:e.eh??i.topColor,rh:e.rh??i.bottomColor}},Baseline:(t,i,n,s)=>{const e=a(t(n,s));return{th:e.Wt[3]>=i.baseValue.price?i.topLineColor:i.bottomLineColor,hh:e.hh??i.topLineColor,ah:e.ah??i.bottomLineColor,oh:e.oh??i.topFillColor1,_h:e._h??i.topFillColor2,uh:e.uh??i.bottomFillColor1,dh:e.dh??i.bottomFillColor2}},Line:(t,i,n,s)=>{const e=a(t(n,s));return{th:e.R??i.color,vt:e.R??i.color}},Histogram:(t,i,n,s)=>({th:a(t(n,s)).R??i.color})};class St{constructor(t){this.fh=(t,i)=>void 0!==i?i.Wt:this.ye.Un().ph(t),this.ye=t,this.mh=xt[t.wh()]}gh(t,i){return this.mh(this.fh,this.ye.N(),t,i)}}function Ct(t,i,n,s,e=0,r=i.length){let h=r-e;for(;0<h;){const r=h>>1,a=e+r;s(i[a],n)===t?(e=a+1,h-=r+1):h=r}return e}const yt=Ct.bind(null,!0),Pt=Ct.bind(null,!1);var kt;!function(t){t[t.NearestLeft=-1]=\\"NearestLeft\\",t[t.None=0]=\\"None\\",t[t.NearestRight=1]=\\"NearestRight\\"}(kt||(kt={}));const Tt=30;class Rt{constructor(){this.Mh=[],this.bh=new Map,this.xh=new Map,this.Sh=[]}Ch(){return this.yh()>0?this.Mh[this.Mh.length-1]:null}Ph(){return this.yh()>0?this.kh(0):null}Qn(){return this.yh()>0?this.kh(this.Mh.length-1):null}yh(){return this.Mh.length}Gi(){return 0===this.yh()}Be(t){return null!==this.Th(t,0)}ph(t){return this.Hn(t)}Hn(t,i=0){const n=this.Th(t,i);return null===n?null:{...this.Rh(n),$n:this.kh(n)}}Dh(){return this.Mh}Ih(t,i,n){if(this.Gi())return null;let s=null;for(const e of n){s=Dt(s,this.Eh(t,i,e))}return s}ht(t){this.xh.clear(),this.bh.clear(),this.Mh=t,this.Sh=t.map((t=>t.$n))}Vh(){return this.Sh}kh(t){return this.Mh[t].$n}Rh(t){return this.Mh[t]}Th(t,i){const n=this.Bh(t);if(null===n&&0!==i)switch(i){case-1:return this.Ah(t);case 1:return this.zh(t);default:throw new TypeError(\\"Unknown search mode\\")}return n}Ah(t){let i=this.Lh(t);return i>0&&(i-=1),i!==this.Mh.length&&this.kh(i)<t?i:null}zh(t){const i=this.Oh(t);return i!==this.Mh.length&&t<this.kh(i)?i:null}Bh(t){const i=this.Lh(t);return i===this.Mh.length||t<this.Mh[i].$n?null:i}Lh(t){return yt(this.Mh,t,((t,i)=>t.$n<i))}Oh(t){return Pt(this.Mh,t,((t,i)=>t.$n>i))}Nh(t,i,n){let s=null;for(let e=t;e<i;e++){const t=this.Mh[e].Wt[n];Number.isNaN(t)||(null===s?s={Fh:t,Wh:t}:(t<s.Fh&&(s.Fh=t),t>s.Wh&&(s.Wh=t)))}return s}Eh(t,i,n){if(this.Gi())return null;let s=null;const e=a(this.Ph()),r=a(this.Qn()),h=Math.max(t,e),l=Math.min(i,r),o=Math.ceil(h/Tt)*Tt,_=Math.max(o,Math.floor(l/Tt)*Tt);{const t=this.Lh(h),e=this.Oh(Math.min(l,o,i));s=Dt(s,this.Nh(t,e,n))}let u=this.bh.get(n);void 0===u&&(u=new Map,this.bh.set(n,u));for(let t=Math.max(o+1,h);t<_;t+=Tt){const i=Math.floor(t/Tt);let e=u.get(i);if(void 0===e){const t=this.Lh(i*Tt),s=this.Oh((i+1)*Tt-1);e=this.Nh(t,s,n),u.set(i,e)}s=Dt(s,e)}{const t=this.Lh(_),i=this.Oh(l);s=Dt(s,this.Nh(t,i,n))}return s}}function Dt(t,i){if(null===t)return i;if(null===i)return t;return{Fh:Math.min(t.Fh,i.Fh),Wh:Math.max(t.Wh,i.Wh)}}function It(){return new Rt}const Et={setLineStyle:s};class Vt{constructor(t){this.Hh=t}st(t,i,n){this.Hh.draw(t,Et)}Uh(t,i,n){this.Hh.drawBackground?.(t,Et)}}class Bt{constructor(t){this.zs=null,this.$h=t}Tt(){const t=this.$h.renderer();if(null===t)return null;if(this.zs?.jh===t)return this.zs.qh;const i=new Vt(t);return this.zs={jh:t,qh:i},i}Yh(){return this.$h.zOrder?.()??\\"normal\\"}}class At{constructor(t){this.Kh=null,this.Zh=t}Gh(){return this.Zh}Nn(){this.Zh.updateAllViews?.()}jn(){const t=this.Zh.paneViews?.()??[];if(this.Kh?.jh===t)return this.Kh.qh;const i=t.map((t=>new Bt(t)));return this.Kh={jh:t,qh:i},i}Qs(t,i){return this.Zh.hitTest?.(t,i)??null}}let zt=class extends At{cn(){return[]}};class Lt{constructor(t){this.Hh=t}st(t,i,n){this.Hh.draw(t,Et)}Uh(t,i,n){this.Hh.drawBackground?.(t,Et)}}class Ot{constructor(t){this.zs=null,this.$h=t}Tt(){const t=this.$h.renderer();if(null===t)return null;if(this.zs?.jh===t)return this.zs.qh;const i=new Lt(t);return this.zs={jh:t,qh:i},i}Yh(){return this.$h.zOrder?.()??\\"normal\\"}}function Nt(t){return{ri:t.text(),Bi:t.coordinate(),Ei:t.fixedCoordinate?.(),R:t.textColor(),G:t.backColor(),It:t.visible?.()??!0,pi:t.tickVisible?.()??!0}}class Ft{constructor(t,i){this.Xt=new W,this.Xh=t,this.Jh=i}Tt(){return this.Xt.ht({nn:this.Jh.nn(),...Nt(this.Xh)}),this.Xt}}class Wt extends O{constructor(t,i){super(),this.Xh=t,this.Ki=i}Yi(t,i,n){const s=Nt(this.Xh);n.G=s.G,t.R=s.R;const e=2/12*this.Ki.P();n.Ti=e,n.Ri=e,n.Bi=s.Bi,n.Ei=s.Ei,t.ri=s.ri,t.It=s.It,t.pi=s.pi}}class Ht extends At{constructor(t,i){super(t),this.Qh=null,this.ta=null,this.ia=null,this.na=null,this.ye=i}dn(){const t=this.Zh.timeAxisViews?.()??[];if(this.Qh?.jh===t)return this.Qh.qh;const i=this.ye.Qt().Bt(),n=t.map((t=>new Ft(t,i)));return this.Qh={jh:t,qh:n},n}qn(){const t=this.Zh.priceAxisViews?.()??[];if(this.ta?.jh===t)return this.ta.qh;const i=this.ye.Ft(),n=t.map((t=>new Wt(t,i)));return this.ta={jh:t,qh:n},n}sa(){const t=this.Zh.priceAxisPaneViews?.()??[];if(this.ia?.jh===t)return this.ia.qh;const i=t.map((t=>new Ot(t)));return this.ia={jh:t,qh:i},i}ea(){const t=this.Zh.timeAxisPaneViews?.()??[];if(this.na?.jh===t)return this.na.qh;const i=t.map((t=>new Ot(t)));return this.na={jh:t,qh:i},i}ra(t,i){return this.Zh.autoscaleInfo?.(t,i)??null}}function Ut(t,i,n,s){t.forEach((t=>{i(t).forEach((t=>{t.Yh()===n&&s.push(t)}))}))}function $t(t){return t.jn()}function jt(t){return t.sa()}function qt(t){return t.ea()}const Yt=[\\"Area\\",\\"Line\\",\\"Baseline\\"];class Kt extends bt{constructor(t,i,n,s,e){super(t),this.qt=It(),this._r=new _t(this),this.ha=[],this.aa=new ht(this),this.la=null,this.oa=null,this._a=null,this.ua=[],this.ca=new Mt,this.da=new Map,this.fa=null,this.yn=n,this.pa=i;const r=new ut(this);if(this.mn=[r],this.ur=new st(r,this,t),Yt.includes(this.pa)&&(this.la=new ot(this)),this.va(),this.$h=s(this,this.Qt(),e),\\"Custom\\"===this.pa){const t=this.$h;t.ma&&this.wa(t.ma)}}m(){null!==this._a&&clearTimeout(this._a)}Oe(t){return this.yn.priceLineColor||t}Ee(t){const i={Ve:!0},n=this.Ft();if(this.Qt().Bt().Gi()||n.Gi()||this.qt.Gi())return i;const s=this.Qt().Bt().Ie(),e=this.zt();if(null===s||null===e)return i;let r,h;if(t){const t=this.qt.Ch();if(null===t)return i;r=t,h=t.$n}else{const t=this.qt.Hn(s.bi(),-1);if(null===t)return i;if(r=this.qt.ph(t.$n),null===r)return i;h=t.$n}const a=r.Wt[3],l=this.ga().gh(h,{Wt:r}),o=n.Nt(a,e.Wt);return{Ve:!1,gt:a,ri:n.Ji(a,e.Wt),Ue:n.Ma(a),$e:n.ba(a,e.Wt),R:l.th,Bi:o,$n:h}}ga(){return null!==this.oa||(this.oa=new St(this)),this.oa}N(){return this.yn}cr(t){const i=this.Qt(),{priceScaleId:n,visible:s,priceFormat:e}=t;void 0!==n&&n!==this.yn.priceScaleId&&i.xa(this,n),void 0!==s&&s!==this.yn.visible&&i.Sa();const r=void 0!==t.conflationThresholdFactor;_(this.yn,t),r&&(this.da.clear(),this.Qt().dr()),void 0!==e&&(this.va(),i.Ca()),i.ya(this),i.Pa(),this.$h.Pt(\\"options\\")}ht(t,i){this.qt.ht(t),this.da.clear();const n=this.Qt().Bt().N();n.enableConflation&&n.precomputeConflationOnInit&&this.ka(n.precomputeConflationPriority),this.$h.Pt(\\"data\\"),null!==this.la&&(i&&i.Ta?this.la.ke():0===t.length&&this.la.Pe());const s=this.Qt().Ks(this);this.Qt().Ra(s),this.Qt().ya(this),this.Qt().Pa(),this.Qt().dr()}Da(t){const i=new gt(this,t);return this.ha.push(i),this.Qt().ya(this),i}Ia(t){const i=this.ha.indexOf(t);-1!==i&&this.ha.splice(i,1),this.Qt().ya(this)}Ea(){return this.ha}wh(){return this.pa}zt(){const t=this.Va();return null===t?null:{Wt:t.Wt[3],Ba:t.wt}}Va(){const t=this.Qt().Bt().Ie();if(null===t)return null;const i=t.Aa();return this.qt.Hn(i,1)}Un(){return this.qt}wa(t){this.fa=t,this.da.clear()}za(){return!!this.Qt().Bt().N().enableConflation&&this.La()>1}Pr(t){if(!this.za())return;const i=this.La();if(!this.da.has(i))return;const n=\\"Custom\\"===this.pa,s=n&&this.fa||void 0,e=n&&this.$h.Oa?t=>{const i=t,n=this.$h.Oa(i);return Array.isArray(n)?n:[\\"number\\"==typeof n?n:0]}:void 0,r=this.ca.Pr(this.qt.Dh(),t,i,s,n,e),h=It();h.ht(r),this.da.set(i,h)}Na(){const t=this.Qt().Bt().N().enableConflation;if(\\"Custom\\"===this.pa&&null===this.fa)return this.qt;if(!t)return this.qt;const i=this.La(),n=this.da.get(i);if(n)return n;this.Fa(i);return this.da.get(i)??this.qt}Wa(t){const i=this.qt.ph(t);return null===i?null:\\"Bar\\"===this.pa||\\"Candlestick\\"===this.pa||\\"Custom\\"===this.pa?{Hr:i.Wt[0],Ur:i.Wt[1],$r:i.Wt[2],jr:i.Wt[3]}:i.Wt[3]}Ha(t){const i=[];Ut(this.ua,$t,\\"top\\",i);const n=this.la;return null!==n&&n.It()?(null===this._a&&n.Re()&&(this._a=setTimeout((()=>{this._a=null,this.Qt().Ua()}),0)),n.Te(),i.unshift(n),i):i}jn(){const t=[];this.$a()||t.push(this.aa),t.push(this.$h,this._r);const i=this.ha.map((t=>t.pr()));return t.push(...i),Ut(this.ua,$t,\\"normal\\",t),t}ja(){return this.qa($t,\\"bottom\\")}Ya(t){return this.qa(jt,t)}Ka(t){return this.qa(qt,t)}Za(t,i){return this.ua.map((n=>n.Qs(t,i))).filter((t=>null!==t))}cn(){return[this.ur,...this.ha.map((t=>t.vr()))]}qn(t,i){if(i!==this.hn&&!this.$a())return[];const n=[...this.mn];for(const t of this.ha)n.push(t.mr());return this.ua.forEach((t=>{n.push(...t.qn())})),n}dn(){const t=[];return this.ua.forEach((i=>{t.push(...i.dn())})),t}ra(t,i){if(void 0!==this.yn.autoscaleInfoProvider){const n=this.yn.autoscaleInfoProvider((()=>{const n=this.Ga(t,i);return null===n?null:n.tr()}));return ft.ir(n)}return this.Ga(t,i)}jh(){const t=this.yn.priceFormat;return t.base??1/t.minMove}Xa(){return this.Ja}Nn(){this.$h.Pt();for(const t of this.mn)t.Pt();for(const t of this.ha)t.Pt();this._r.Pt(),this.aa.Pt(),this.la?.Pt(),this.ua.forEach((t=>t.Nn()))}Ft(){return a(super.Ft())}At(t){if(!((\\"Line\\"===this.pa||\\"Area\\"===this.pa||\\"Baseline\\"===this.pa)&&this.yn.crosshairMarkerVisible))return null;const i=this.qt.ph(t);if(null===i)return null;return{gt:i.Wt[3],ft:this.Qa(),Ht:this.tl(),Ot:this.il(),Lt:this.nl(t)}}Ne(){return this.yn.title}It(){return this.yn.visible}sl(t){this.ua.push(new Ht(t,this))}el(t){this.ua=this.ua.filter((i=>i.Gh()!==t))}rl(){if(\\"Custom\\"===this.pa)return t=>this.$h.Oa(t)}hl(){if(\\"Custom\\"===this.pa)return t=>this.$h.al(t)}ll(){return this.qt.Vh()}$a(){return!q(this.Ft().ol())}Ga(t,i){if(!c(t)||!c(i)||this.qt.Gi())return null;const n=\\"Line\\"===this.pa||\\"Area\\"===this.pa||\\"Baseline\\"===this.pa||\\"Histogram\\"===this.pa?[3]:[2,1],s=this.qt.Ih(t,i,n);let e=null!==s?new dt(s.Fh,s.Wh):null,r=null;if(\\"Histogram\\"===this.wh()){const t=this.yn.base,i=new dt(t,t);e=null!==e?e.xs(i):i}return this.ua.forEach((n=>{const s=n.ra(t,i);if(s?.priceRange){const t=new dt(s.priceRange.minValue,s.priceRange.maxValue);e=null!==e?e.xs(t):t}s?.margins&&(r=s.margins)})),new ft(e,r)}Qa(){switch(this.pa){case\\"Line\\":case\\"Area\\":case\\"Baseline\\":return this.yn.crosshairMarkerRadius}return 0}tl(){switch(this.pa){case\\"Line\\":case\\"Area\\":case\\"Baseline\\":{const t=this.yn.crosshairMarkerBorderColor;if(0!==t.length)return t}}return null}il(){switch(this.pa){case\\"Line\\":case\\"Area\\":case\\"Baseline\\":return this.yn.crosshairMarkerBorderWidth}return 0}nl(t){switch(this.pa){case\\"Line\\":case\\"Area\\":case\\"Baseline\\":{const t=this.yn.crosshairMarkerBackgroundColor;if(0!==t.length)return t}}return this.ga().gh(t).th}va(){switch(this.yn.priceFormat.type){case\\"custom\\":{const t=this.yn.priceFormat.formatter;this.Ja={format:t,formatTickmarks:this.yn.priceFormat.tickmarksFormatter??(i=>i.map(t))};break}case\\"volume\\":this.Ja=new Q(this.yn.priceFormat.precision);break;case\\"percent\\":this.Ja=new J(this.yn.priceFormat.precision);break;default:{const t=Math.pow(10,this.yn.priceFormat.precision);this.Ja=new X(t,this.yn.priceFormat.minMove*t)}}null!==this.hn&&this.hn._l()}qa(t,i){const n=[];return Ut(this.ua,t,i,n),n}La(){const{ul:t,cl:i,dl:n}=this.fl();return this.ca.gr(t,i,n)}fl(){const t=this.Qt().Bt(),i=t.ul(),n=window.devicePixelRatio||1,s=t.N().conflationThresholdFactor;return{ul:i,cl:n,dl:this.yn.conflationThresholdFactor??s??1}}pl(t){const i=this.qt.Dh();let n;if(\\"Custom\\"===this.pa&&null!==this.fa){const s=this.rl();if(!s)throw new Error(vt);n=this.ca.Mr(i,t,this.fa,!0,(t=>s(t)))}else n=this.ca.Mr(i,t);const s=It();return s.ht(n),s}Fa(t){const i=this.pl(t);this.da.set(t,i)}ka(t){if(\\"Custom\\"===this.pa&&(null===this.fa||!this.rl()))return;this.da.clear();const i=this.Qt().Bt().vl();for(const n of i){const i=()=>{this.ml(n)},s=\\"object\\"==typeof window&&window||\\"object\\"==typeof self&&self;s?.gl?.wl?s.gl.wl((()=>{i()}),{Ml:t}):Promise.resolve().then((()=>i()))}}ml(t){if(this.da.has(t))return;if(0===this.qt.Dh().length)return;const i=this.pl(t);this.da.set(t,i)}}const Zt=[3],Gt=[0,1,2,3];class Xt{constructor(t){this.yn=t}bl(t,i,n){let s=t;if(0===this.yn.mode)return s;const e=n.kn(),r=e.zt();if(null===r)return s;const h=e.Nt(t,r),a=n.xl().filter((t=>t instanceof Kt)).reduce(((t,s)=>{if(n.Zs(s)||!s.It())return t;const e=s.Ft(),r=s.Un();if(e.Gi()||!r.Be(i))return t;const h=r.ph(i);if(null===h)return t;const a=l(s.zt()),o=3===this.yn.mode?Gt:Zt;return t.concat(o.map((t=>e.Nt(h.Wt[t],a.Wt))))}),[]);if(0===a.length)return s;a.sort(((t,i)=>Math.abs(t-h)-Math.abs(i-h)));const o=a[0];return s=e.Tn(o,r),s}}function Jt(t,i,n){return Math.min(Math.max(t,i),n)}function Qt(t,i,n){return i-t<=n}function ti(t){const i=Math.ceil(t);return i%2==0?i-1:i}class ii extends y{constructor(){super(...arguments),this.qt=null}ht(t){this.qt=t}et({context:t,bitmapSize:i,horizontalPixelRatio:n,verticalPixelRatio:e}){if(null===this.qt)return;const r=Math.max(1,Math.floor(n));t.lineWidth=r,function(t,i){t.save(),t.lineWidth%2&&t.translate(.5,.5),i(),t.restore()}(t,(()=>{const h=a(this.qt);if(h.Sl){t.strokeStyle=h.Cl,s(t,h.yl),t.beginPath();for(const s of h.Pl){const e=Math.round(s.kl*n);t.moveTo(e,-r),t.lineTo(e,i.height+r)}t.stroke()}if(h.Tl){t.strokeStyle=h.Rl,s(t,h.Dl),t.beginPath();for(const n of h.Il){const s=Math.round(n.kl*e);t.moveTo(-r,s),t.lineTo(i.width+r,s)}t.stroke()}}))}}class ni{constructor(t){this.Xt=new ii,this.St=!0,this.yt=t}Pt(){this.St=!0}Tt(){if(this.St){const t=this.yt.Qt().N().grid,i={Tl:t.horzLines.visible,Sl:t.vertLines.visible,Rl:t.horzLines.color,Cl:t.vertLines.color,Dl:t.horzLines.style,yl:t.vertLines.style,Il:this.yt.kn().El(),Pl:(this.yt.Qt().Bt().El()||[]).map((t=>({kl:t.coord})))};this.Xt.ht(i),this.St=!1}return this.Xt}}class si{constructor(t){this.$h=new ni(t)}pr(){return this.$h}}const ei={Vl:4,Bl:1e-4};function ri(t,i){const n=100*(t-i)/i;return i<0?-n:n}function hi(t,i){const n=ri(t.Ze(),i),s=ri(t.Ge(),i);return new dt(n,s)}function ai(t,i){const n=100*(t-i)/i+100;return i<0?-n:n}function li(t,i){const n=ai(t.Ze(),i),s=ai(t.Ge(),i);return new dt(n,s)}function oi(t,i){const n=Math.abs(t);if(n<1e-15)return 0;const s=Math.log10(n+i.Bl)+i.Vl;return t<0?-s:s}function _i(t,i){const n=Math.abs(t);if(n<1e-15)return 0;const s=Math.pow(10,n-i.Vl)-i.Bl;return t<0?-s:s}function ui(t,i){if(null===t)return null;const n=oi(t.Ze(),i),s=oi(t.Ge(),i);return new dt(n,s)}function ci(t,i){if(null===t)return null;const n=_i(t.Ze(),i),s=_i(t.Ge(),i);return new dt(n,s)}function di(t){if(null===t)return ei;const i=Math.abs(t.Ge()-t.Ze());if(i>=1||i<1e-15)return ei;const n=Math.ceil(Math.abs(Math.log10(i))),s=ei.Vl+n;return{Vl:s,Bl:1/Math.pow(10,s)}}class fi{constructor(t,i){if(this.Al=t,this.zl=i,function(t){if(t<0)return!1;if(t>1e18)return!0;for(let i=t;i>1;i/=10)if(i%10!=0)return!1;return!0}(this.Al))this.Ll=[2,2.5,2];else{this.Ll=[];for(let t=this.Al;1!==t;){if(t%2==0)this.Ll.push(2),t/=2;else{if(t%5!=0)throw new Error(\\"unexpected base\\");this.Ll.push(2,2.5),t/=5}if(this.Ll.length>100)throw new Error(\\"something wrong with base\\")}}}Ol(t,i,n){const s=0===this.Al?0:1/this.Al;let e=Math.pow(10,Math.max(0,Math.ceil(Math.log10(t-i)))),r=0,h=this.zl[0];for(;;){const t=Qt(e,s,1e-14)&&e>s+1e-14,i=Qt(e,n*h,1e-14),a=Qt(e,1,1e-14);if(!(t&&i&&a))break;e/=h,h=this.zl[++r%this.zl.length]}if(e<=s+1e-14&&(e=s),e=Math.max(1,e),this.Ll.length>0&&(a=e,l=1,o=1e-14,Math.abs(a-l)<o))for(r=0,h=this.Ll[0];Qt(e,n*h,1e-14)&&e>s+1e-14;)e/=h,h=this.Ll[++r%this.Ll.length];var a,l,o;return e}}class pi{constructor(t,i,n,s){this.Nl=[],this.Ki=t,this.Al=i,this.Fl=n,this.Wl=s}Ol(t,i){if(t<i)throw new Error(\\"high < low\\");const n=this.Ki.$t(),s=(t-i)*this.Hl()/n,e=new fi(this.Al,[2,2.5,2]),r=new fi(this.Al,[2,2,2.5]),h=new fi(this.Al,[2.5,2,2]),a=[];return a.push(e.Ol(t,i,s),r.Ol(t,i,s),h.Ol(t,i,s)),function(t){if(t.length<1)throw Error(\\"array is empty\\");let i=t[0];for(let n=1;n<t.length;++n)t[n]<i&&(i=t[n]);return i}(a)}Ul(){const t=this.Ki,i=t.zt();if(null===i)return void(this.Nl=[]);const n=t.$t(),s=this.Fl(n-1,i),e=this.Fl(0,i),r=this.Ki.N().entireTextOnly?this.$l()/2:0,h=r,a=n-1-r,l=Math.max(s,e),o=Math.min(s,e);if(l===o)return void(this.Nl=[]);const _=this.Ol(l,o);if(this.jl(i,_,l,o,h,a),t.ql()&&this.Yl(_,o,l)){const t=this.Ki.Kl();this.Zl(i,_,h,a,t,2*t)}const u=this.Nl.map((t=>t.Gl)),c=this.Ki.Xl(u);for(let t=0;t<this.Nl.length;t++)this.Nl[t].Jl=c[t]}El(){return this.Nl}$l(){return this.Ki.P()}Hl(){return Math.ceil(2.5*this.$l())}jl(t,i,n,s,e,r){const h=this.Nl,a=this.Ki;let l=n%i;l+=l<0?i:0;const o=n>=s?1:-1;let _=null,u=0;for(let c=n-l;c>s;c-=i){const n=this.Wl(c,t,!0);null!==_&&Math.abs(n-_)<this.Hl()||(n<e||n>r||(u<h.length?(h[u].kl=n,h[u].Jl=a.Ql(c),h[u].Gl=c):h.push({kl:n,Jl:a.Ql(c),Gl:c}),u++,_=n,a.io()&&(i=this.Ol(c*o,s))))}h.length=u}Zl(t,i,n,s,e,r){const h=this.Nl,a=this.no(t,n,e,r),l=this.no(t,s,-r,-e),o=this.Wl(0,t,!0)-this.Wl(i,t,!0);h.length>0&&h[0].kl-a.kl<o/2&&h.shift(),h.length>0&&l.kl-h[h.length-1].kl<o/2&&h.pop(),h.unshift(a),h.push(l)}no(t,i,n,s){const e=(n+s)/2,r=this.Fl(i+n,t),h=this.Fl(i+s,t),a=Math.min(r,h),l=Math.max(r,h),o=Math.max(.1,this.Ol(l,a)),_=this.Fl(i+e,t),u=_-_%o,c=this.Wl(u,t,!0);return{Jl:this.Ki.Ql(u),kl:c,Gl:u}}Yl(t,i,n){let s=l(this.Ki.er());return this.Ki.io()&&(s=ci(s,this.Ki.so())),s.Ze()-i<t&&n-s.Ge()<t}}function vi(t){return t.slice().sort(((t,i)=>a(t.ln())-a(i.ln())))}var mi;!function(t){t[t.Normal=0]=\\"Normal\\",t[t.Logarithmic=1]=\\"Logarithmic\\",t[t.Percentage=2]=\\"Percentage\\",t[t.IndexedTo100=3]=\\"IndexedTo100\\"}(mi||(mi={}));const wi=new J,gi=new X(100,1);class Mi{constructor(t,i,n,s,e){this.eo=0,this.ro=null,this.nr=null,this.ho=null,this.ao={lo:!1,oo:null},this._o=!1,this.uo=0,this.co=0,this.do=new o,this.fo=new o,this.po=[],this.vo=null,this.mo=null,this.wo=null,this.Mo=null,this.bo=null,this.Ja=gi,this.xo=di(null),this.So=t,this.yn=i,this.Co=n,this.yo=s,this.Po=e,this.ko=new pi(this,100,this.To.bind(this),this.Ro.bind(this))}ol(){return this.So}N(){return this.yn}cr(t){if(_(this.yn,t),this._l(),void 0!==t.mode&&this.Do({ae:t.mode}),void 0!==t.scaleMargins){const i=h(t.scaleMargins.top),n=h(t.scaleMargins.bottom);if(i<0||i>1)throw new Error(`Invalid top margin - expect value between 0 and 1, given=${i}`);if(n<0||n>1)throw new Error(`Invalid bottom margin - expect value between 0 and 1, given=${n}`);if(i+n>1)throw new Error(`Invalid margins - sum of margins must be less than 1, given=${i+n}`);this.Io(),this.wo=null}}Eo(){return this.yn.autoScale}Vo(){return this._o}io(){return 1===this.yn.mode}He(){return 2===this.yn.mode}Bo(){return 3===this.yn.mode}so(){return this.xo}ae(){return{hs:this.yn.autoScale,Ao:this.yn.invertScale,ae:this.yn.mode}}Do(t){const i=this.ae();let n=null;void 0!==t.hs&&(this.yn.autoScale=t.hs),void 0!==t.ae&&(this.yn.mode=t.ae,2!==t.ae&&3!==t.ae||(this.yn.autoScale=!0),this.ao.lo=!1),1===i.ae&&t.ae!==i.ae&&(!function(t,i){if(null===t)return!1;const n=_i(t.Ze(),i),s=_i(t.Ge(),i);return isFinite(n)&&isFinite(s)}(this.nr,this.xo)?this.yn.autoScale=!0:(n=ci(this.nr,this.xo),null!==n&&this.zo(n))),1===t.ae&&t.ae!==i.ae&&(n=ui(this.nr,this.xo),null!==n&&this.zo(n));const s=i.ae!==this.yn.mode;s&&(2===i.ae||this.He())&&this._l(),s&&(3===i.ae||this.Bo())&&this._l(),void 0!==t.Ao&&i.Ao!==t.Ao&&(this.yn.invertScale=t.Ao,this.Lo()),this.fo.p(i,this.ae())}Oo(){return this.fo}P(){return this.Co.fontSize}$t(){return this.eo}No(t){this.eo!==t&&(this.eo=t,this.Io(),this.wo=null)}Fo(){if(this.ro)return this.ro;const t=this.$t()-this.Wo()-this.Ho();return this.ro=t,t}er(){return this.Uo(),this.nr}zo(t,i){const n=this.nr;(i||null===n&&null!==t||null!==n&&!n.Ye(t))&&(this.wo=null,this.nr=t)}$o(t){this.zo(t),this.jo(null!==t)}Gi(){return this.Uo(),0===this.eo||!this.nr||this.nr.Gi()}qo(t){return this.Ao()?t:this.$t()-1-t}Nt(t,i){return this.He()?t=ri(t,i):this.Bo()&&(t=ai(t,i)),this.Ro(t,i)}Yo(t,i,n){this.Uo();const s=this.Ho(),e=a(this.er()),r=e.Ze(),h=e.Ge(),l=this.Fo()-1,o=this.Ao(),_=l/(h-r),u=void 0===n?0:n.from,c=void 0===n?t.length:n.to,d=this.Ko();for(let n=u;n<c;n++){const e=t[n],h=e.gt;if(isNaN(h))continue;let a=h;null!==d&&(a=d(e.gt,i));const l=s+_*(a-r),u=o?l:this.eo-1-l;e.ut=u}}Zo(t,i,n){this.Uo();const s=this.Ho(),e=a(this.er()),r=e.Ze(),h=e.Ge(),l=this.Fo()-1,o=this.Ao(),_=l/(h-r),u=void 0===n?0:n.from,c=void 0===n?t.length:n.to,d=this.Ko();for(let n=u;n<c;n++){const e=t[n];let h=e.Hr,a=e.Ur,l=e.$r,u=e.jr;null!==d&&(h=d(e.Hr,i),a=d(e.Ur,i),l=d(e.$r,i),u=d(e.jr,i));let c=s+_*(h-r),f=o?c:this.eo-1-c;e.Go=f,c=s+_*(a-r),f=o?c:this.eo-1-c,e.Xo=f,c=s+_*(l-r),f=o?c:this.eo-1-c,e.Jo=f,c=s+_*(u-r),f=o?c:this.eo-1-c,e.Qo=f}}Tn(t,i){const n=this.To(t,i);return this.t_(n,i)}t_(t,i){let n=t;return this.He()?n=function(t,i){return i<0&&(t=-t),t/100*i+i}(n,i):this.Bo()&&(n=function(t,i){return t-=100,i<0&&(t=-t),t/100*i+i}(n,i)),n}xl(){return this.po}Dt(){return this.mo||(this.mo=vi(this.po)),this.mo}i_(t){-1===this.po.indexOf(t)&&(this.po.push(t),this._l(),this.n_())}s_(t){const i=this.po.indexOf(t);if(-1===i)throw new Error(\\"source is not attached to scale\\");this.po.splice(i,1),0===this.po.length&&(this.Do({hs:!0}),this.zo(null)),this._l(),this.n_()}zt(){let t=null;for(const i of this.po){const n=i.zt();null!==n&&((null===t||n.Ba<t.Ba)&&(t=n))}return null===t?null:t.Wt}Ao(){return this.yn.invertScale}El(){const t=null===this.zt();if(null!==this.wo&&(t||this.wo.e_===t))return this.wo.El;this.ko.Ul();const i=this.ko.El();return this.wo={El:i,e_:t},this.do.p(),i}r_(){return this.do}h_(t){this.He()||this.Bo()||null===this.Mo&&null===this.ho&&(this.Gi()||(this.Mo=this.eo-t,this.ho=a(this.er()).Ke()))}a_(t){if(this.He()||this.Bo())return;if(null===this.Mo)return;this.Do({hs:!1}),(t=this.eo-t)<0&&(t=0);let i=(this.Mo+.2*(this.eo-1))/(t+.2*(this.eo-1));const n=a(this.ho).Ke();i=Math.max(i,.1),n.Je(i),this.zo(n)}l_(){this.He()||this.Bo()||(this.Mo=null,this.ho=null)}o_(t){this.Eo()||null===this.bo&&null===this.ho&&(this.Gi()||(this.bo=t,this.ho=a(this.er()).Ke()))}__(t){if(this.Eo())return;if(null===this.bo)return;const i=a(this.er()).Xe()/(this.Fo()-1);let n=t-this.bo;this.Ao()&&(n*=-1);const s=n*i,e=a(this.ho).Ke();e.Qe(s),this.zo(e,!0),this.wo=null}u_(){this.Eo()||null!==this.bo&&(this.bo=null,this.ho=null)}Xa(){return this.Ja||this._l(),this.Ja}Ji(t,i){switch(this.yn.mode){case 2:return this.c_(ri(t,i));case 3:return this.Xa().format(ai(t,i));default:return this.lr(t)}}Ql(t){switch(this.yn.mode){case 2:return this.c_(t);case 3:return this.Xa().format(t);default:return this.lr(t)}}Xl(t){switch(this.yn.mode){case 2:return this.d_(t);case 3:return this.Xa().formatTickmarks(t);default:return this.f_(t)}}Ma(t){return this.lr(t,a(this.vo).Xa())}ba(t,i){return t=ri(t,i),this.c_(t,wi)}p_(){return this.po}v_(t){this.ao={oo:t,lo:!1}}Nn(){this.po.forEach((t=>t.Nn()))}ql(){return this.yn.ensureEdgeTickMarksVisible&&this.Eo()}Kl(){return this.P()/2}_l(){this.wo=null;let t=1/0;this.vo=null;for(const i of this.po)i.ln()<t&&(t=i.ln(),this.vo=i);let i=100;null!==this.vo&&(i=Math.round(this.vo.jh())),this.Ja=gi,this.He()?(this.Ja=wi,i=100):this.Bo()?(this.Ja=new X(100,1),i=100):null!==this.vo&&(this.Ja=this.vo.Xa()),this.ko=new pi(this,i,this.To.bind(this),this.Ro.bind(this)),this.ko.Ul()}n_(){this.mo=null}m_(){return null===this.vo||this.He()||this.Bo()?1:1/this.vo.jh()}Xi(){return this.Po}jo(t){this._o=t}Wo(){return this.Ao()?this.yn.scaleMargins.bottom*this.$t()+this.co:this.yn.scaleMargins.top*this.$t()+this.uo}Ho(){return this.Ao()?this.yn.scaleMargins.top*this.$t()+this.uo:this.yn.scaleMargins.bottom*this.$t()+this.co}Uo(){this.ao.lo||(this.ao.lo=!0,this.w_())}Io(){this.ro=null}Ro(t,i){if(this.Uo(),this.Gi())return 0;t=this.io()&&t?oi(t,this.xo):t;const n=a(this.er()),s=this.Ho()+(this.Fo()-1)*(t-n.Ze())/n.Xe();return this.qo(s)}To(t,i){if(this.Uo(),this.Gi())return 0;const n=this.qo(t),s=a(this.er()),e=s.Ze()+s.Xe()*((n-this.Ho())/(this.Fo()-1));return this.io()?_i(e,this.xo):e}Lo(){this.wo=null,this.ko.Ul()}w_(){if(this.Vo()&&!this.Eo())return;const t=this.ao.oo;if(null===t)return;let i=null;const n=this.p_();let s=0,e=0;for(const r of n){if(!r.It())continue;const n=r.zt();if(null===n)continue;const h=r.ra(t.Aa(),t.bi());let l=h&&h.er();if(null!==l){switch(this.yn.mode){case 1:l=ui(l,this.xo);break;case 2:l=hi(l,n.Wt);break;case 3:l=li(l,n.Wt)}if(i=null===i?l:i.xs(a(l)),null!==h){const t=h.rr();null!==t&&(s=Math.max(s,t.above),e=Math.max(e,t.below))}}}if(this.ql()&&(s=Math.max(s,this.Kl()),e=Math.max(e,this.Kl())),s===this.uo&&e===this.co||(this.uo=s,this.co=e,this.wo=null,this.Io()),null!==i){if(i.Ze()===i.Ge()){const t=5*this.m_();this.io()&&(i=ci(i,this.xo)),i=new dt(i.Ze()-t,i.Ge()+t),this.io()&&(i=ui(i,this.xo))}if(this.io()){const t=ci(i,this.xo),n=di(t);if(r=n,h=this.xo,r.Vl!==h.Vl||r.Bl!==h.Bl){const s=null!==this.ho?ci(this.ho,this.xo):null;this.xo=n,i=ui(t,n),null!==s&&(this.ho=ui(s,n))}}this.zo(i)}else null===this.nr&&(this.zo(new dt(-.5,.5)),this.xo=di(null));var r,h}Ko(){return this.He()?ri:this.Bo()?ai:this.io()?t=>oi(t,this.xo):null}g_(t,i,n){return void 0===i?(void 0===n&&(n=this.Xa()),n.format(t)):i(t)}M_(t,i,n){return void 0===i?(void 0===n&&(n=this.Xa()),n.formatTickmarks(t)):i(t)}lr(t,i){return this.g_(t,this.yo.priceFormatter,i)}f_(t,i){const n=this.yo.priceFormatter;return this.M_(t,this.yo.tickmarksPriceFormatter??(n?t=>t.map(n):void 0),i)}c_(t,i){return this.g_(t,this.yo.percentageFormatter,i)}d_(t,i){const n=this.yo.percentageFormatter;return this.M_(t,this.yo.tickmarksPercentageFormatter??(n?t=>t.map(n):void 0),i)}}function bi(t){return t instanceof Kt}class xi{constructor(t,i){this.po=[],this.b_=new Map,this.eo=0,this.x_=0,this.S_=1,this.mo=null,this.C_=!1,this.y_=new o,this.ua=[],this.Jh=t,this.sn=i,this.P_=new si(this);const n=i.N();this.k_=this.T_(\\"left\\",n.leftPriceScale),this.R_=this.T_(\\"right\\",n.rightPriceScale),this.k_.Oo().i(this.D_.bind(this,this.k_),this),this.R_.Oo().i(this.D_.bind(this,this.R_),this),this.I_(n)}I_(t){if(t.leftPriceScale&&this.k_.cr(t.leftPriceScale),t.rightPriceScale&&this.R_.cr(t.rightPriceScale),t.localization&&(this.k_._l(),this.R_._l()),t.overlayPriceScales){const i=Array.from(this.b_.values());for(const n of i){const i=a(n[0].Ft());i.cr(t.overlayPriceScales),t.localization&&i._l()}}}E_(t){switch(t){case\\"left\\":return this.k_;case\\"right\\":return this.R_}return this.b_.has(t)?h(this.b_.get(t))[0].Ft():null}m(){this.Qt().V_().u(this),this.k_.Oo().u(this),this.R_.Oo().u(this),this.po.forEach((t=>{t.m&&t.m()})),this.ua=this.ua.filter((t=>{const i=t.Gh();return i.detached&&i.detached(),!1})),this.y_.p()}B_(){return this.S_}A_(t){this.S_=t}Qt(){return this.sn}nn(){return this.x_}$t(){return this.eo}z_(t){this.x_=t,this.L_()}No(t){this.eo=t,this.k_.No(t),this.R_.No(t),this.po.forEach((i=>{if(this.Zs(i)){const n=i.Ft();null!==n&&n.No(t)}})),this.L_()}O_(t){this.C_=t}N_(){return this.C_}F_(){return this.po.filter(bi)}xl(){return this.po}Zs(t){const i=t.Ft();return null===i||this.k_!==i&&this.R_!==i}i_(t,i,n){this.W_(t,i,n?t.ln():this.po.length)}s_(t,i){const n=this.po.indexOf(t);r(-1!==n,\\"removeDataSource: invalid data source\\"),this.po.splice(n,1),i||this.po.forEach(((t,i)=>t._n(i)));const s=a(t.Ft()).ol();if(this.b_.has(s)){const i=h(this.b_.get(s)),n=i.indexOf(t);-1!==n&&(i.splice(n,1),0===i.length&&this.b_.delete(s))}const e=t.Ft();e&&e.xl().indexOf(t)>=0&&(e.s_(t),this.H_(e)),this.mo=null}Xs(t){return t===this.k_?\\"left\\":t===this.R_?\\"right\\":\\"overlay\\"}U_(){return this.k_}j_(){return this.R_}q_(t,i){t.h_(i)}Y_(t,i){t.a_(i),this.L_()}K_(t){t.l_()}Z_(t,i){t.o_(i)}G_(t,i){t.__(i),this.L_()}X_(t){t.u_()}L_(){this.po.forEach((t=>{t.Nn()}))}kn(){let t=null;return this.sn.N().rightPriceScale.visible&&0!==this.R_.xl().length?t=this.R_:this.sn.N().leftPriceScale.visible&&0!==this.k_.xl().length?t=this.k_:0!==this.po.length&&(t=this.po[0].Ft()),null===t&&(t=this.R_),t}Gs(){let t=null;return this.sn.N().rightPriceScale.visible?t=this.R_:this.sn.N().leftPriceScale.visible&&(t=this.k_),t}H_(t){null!==t&&t.Eo()&&this.J_(t)}Q_(t){const i=this.Jh.Ie();t.Do({hs:!0}),null!==i&&t.v_(i),this.L_()}tu(){this.J_(this.k_),this.J_(this.R_)}iu(){this.H_(this.k_),this.H_(this.R_),this.po.forEach((t=>{this.Zs(t)&&this.H_(t.Ft())})),this.L_(),this.sn.dr()}Dt(){return null===this.mo&&(this.mo=vi(this.po)),this.mo}nu(t,i){i=Jt(i,0,this.po.length-1);const n=this.po.indexOf(t);r(-1!==n,\\"setSeriesOrder: invalid data source\\"),this.po.splice(n,1),this.po.splice(i,0,t),this.po.forEach(((t,i)=>t._n(i))),this.mo=null;for(const t of[this.k_,this.R_])t.n_(),t._l();this.sn.dr()}Et(){return this.Dt().filter(bi)}su(){return this.y_}eu(){return this.P_}sl(t){this.ua.push(new zt(t))}el(t){this.ua=this.ua.filter((i=>i.Gh()!==t)),t.detached&&t.detached(),this.sn.dr()}ru(){return this.ua}Za(t,i){return this.ua.map((n=>n.Qs(t,i))).filter((t=>null!==t))}J_(t){const i=t.p_();if(i&&i.length>0&&!this.Jh.Gi()){const i=this.Jh.Ie();null!==i&&t.v_(i)}t.Nn()}W_(t,i,n){let s=this.E_(i);if(null===s&&(s=this.T_(i,this.sn.N().overlayPriceScales)),this.po.splice(n,0,t),!q(i)){const n=this.b_.get(i)||[];n.push(t),this.b_.set(i,n)}t._n(n),s.i_(t),t.un(s),this.H_(s),this.mo=null}D_(t,i,n){i.ae!==n.ae&&this.J_(t)}T_(t,i){const n={visible:!0,autoScale:!0,...p(i)},s=new Mi(t,n,this.sn.N().layout,this.sn.N().localization,this.sn.Xi());return s.No(this.$t()),s}}function Si(t){return{hu:t.hu,au:{te:t.lu.externalId},ou:t.lu.cursorStyle}}function Ci(t,i,n,s){for(const e of t){const t=e.Tt(s);if(null!==t&&t.Qs){const s=t.Qs(i,n);if(null!==s)return{_u:e,au:s}}}return null}function yi(t){return void 0!==t.jn}function Pi(t,i,n){const s=[t,...t.Dt()],e=function(t,i,n){let s,e;for(const a of t){const t=a.Za?.(i,n)??[];for(const i of t)r=i.zOrder,h=s?.zOrder,(!h||\\"top\\"===r&&\\"top\\"!==h||\\"normal\\"===r&&\\"bottom\\"===h)&&(s=i,e=a)}var r,h;return s&&e?{lu:s,hu:e}:null}(s,i,n);if(\\"top\\"===e?.lu.zOrder)return Si(e);for(const r of s){if(e&&e.hu===r&&\\"bottom\\"!==e.lu.zOrder&&!e.lu.isBackground)return Si(e);if(yi(r)){const s=Ci(r.jn(t),i,n,t);if(null!==s)return{hu:r,_u:s._u,au:s.au}}if(e&&e.hu===r&&\\"bottom\\"!==e.lu.zOrder&&e.lu.isBackground)return Si(e)}return e?.lu?Si(e):null}class ki{constructor(t,i,n=50){this.Es=0,this.Vs=1,this.Bs=1,this.zs=new Map,this.As=new Map,this.uu=t,this.cu=i,this.Ls=n}du(t){const i=t.time,n=this.cu.cacheKey(i),s=this.zs.get(n);if(void 0!==s)return s.fu;if(this.Es===this.Ls){const t=this.As.get(this.Bs);this.As.delete(this.Bs),this.zs.delete(h(t)),this.Bs++,this.Es--}const e=this.uu(t);return this.zs.set(n,{fu:e,Ws:this.Vs}),this.As.set(this.Vs,n),this.Es++,this.Vs++,e}}class Ti{constructor(t,i){r(t<=i,\\"right should be >= left\\"),this.pu=t,this.vu=i}Aa(){return this.pu}bi(){return this.vu}mu(){return this.vu-this.pu+1}Be(t){return this.pu<=t&&t<=this.vu}Ye(t){return this.pu===t.Aa()&&this.vu===t.bi()}}function Ri(t,i){return null===t||null===i?t===i:t.Ye(i)}class Di{constructor(){this.wu=new Map,this.zs=null,this.gu=!1}Mu(t){this.gu=t,this.zs=null}bu(t,i){this.xu(i),this.zs=null;for(let n=i;n<t.length;++n){const i=t[n];let s=this.wu.get(i.timeWeight);void 0===s&&(s=[],this.wu.set(i.timeWeight,s)),s.push({index:n,time:i.time,weight:i.timeWeight,originalTime:i.originalTime})}}Su(t,i,n,s,e){const r=Math.ceil(i/t);return null!==this.zs&&this.zs.Cu===r&&e===this.zs.yu&&n===this.zs.Pu||(this.zs={yu:e,Pu:n,El:this.ku(r,n,s),Cu:r}),this.zs.El}xu(t){if(0===t)return void this.wu.clear();const i=[];this.wu.forEach(((n,s)=>{t<=n[0].index?i.push(s):n.splice(yt(n,t,(i=>i.index<t)),1/0)}));for(const t of i)this.wu.delete(t)}ku(t,i,n){let s=[];const e=t=>!i||n.has(t.index);for(const i of Array.from(this.wu.keys()).sort(((t,i)=>i-t))){if(!this.wu.get(i))continue;const n=s;s=[];const r=n.length;let a=0;const l=h(this.wu.get(i)),o=l.length;let _=1/0,u=-1/0;for(let i=0;i<o;i++){const h=l[i],o=h.index;for(;a<r;){const t=n[a],i=t.index;if(!(i<o&&e(t))){_=i;break}a++,s.push(t),u=i,_=1/0}if(_-o>=t&&o-u>=t&&e(h))s.push(h),u=o;else if(this.gu)return n}for(;a<r;a++)e(n[a])&&s.push(n[a])}return s}}class Ii{constructor(t){this.Tu=t}Ru(){return null===this.Tu?null:new Ti(Math.floor(this.Tu.Aa()),Math.ceil(this.Tu.bi()))}Du(){return this.Tu}static Iu(){return new Ii(null)}}function Ei(t,i){return t.weight>i.weight?t:i}class Vi{constructor(t,i,n,s){this.x_=0,this.Eu=null,this.Vu=[],this.bo=null,this.Mo=null,this.Bu=new Di,this.Au=new Map,this.zu=Ii.Iu(),this.Lu=!0,this.Ou=new o,this.Nu=new o,this.Fu=new o,this.Wu=null,this.Hu=null,this.Uu=new Map,this.$u=-1,this.ju=[],this.qu=1,this.yn=i,this.yo=n,this.Yu=i.rightOffset,this.Ku=i.barSpacing,this.sn=t,this.Zu(i),this.cu=s,this.Gu(),this.Bu.Mu(i.uniformDistribution),this.Xu(),this.Ju()}N(){return this.yn}Qu(t){_(this.yo,t),this.tc(),this.Gu()}cr(t,i){_(this.yn,t),this.yn.fixLeftEdge&&this.nc(),this.yn.fixRightEdge&&this.sc(),void 0!==t.barSpacing&&this.sn.gs(t.barSpacing),void 0!==t.rightOffset&&this.sn.Ms(t.rightOffset),this.Zu(t),void 0===t.minBarSpacing&&void 0===t.maxBarSpacing||this.sn.gs(t.barSpacing??this.Ku),void 0!==t.ignoreWhitespaceIndices&&t.ignoreWhitespaceIndices!==this.yn.ignoreWhitespaceIndices&&this.Ju(),this.tc(),this.Gu(),void 0===t.enableConflation&&void 0===t.conflationThresholdFactor||this.Xu(),this.Fu.p()}Rn(t){return this.Vu[t]?.time??null}en(t){return this.Vu[t]??null}ec(t,i){if(this.Vu.length<1)return null;if(this.cu.key(t)>this.cu.key(this.Vu[this.Vu.length-1].time))return i?this.Vu.length-1:null;const n=yt(this.Vu,this.cu.key(t),((t,i)=>this.cu.key(t.time)<i));return this.cu.key(t)<this.cu.key(this.Vu[n].time)?i?n:null:n}Gi(){return 0===this.x_||0===this.Vu.length||null===this.Eu}rc(){return this.Vu.length>0}Ie(){return this.hc(),this.zu.Ru()}ac(){return this.hc(),this.zu.Du()}lc(){const t=this.Ie();if(null===t)return null;const i={from:t.Aa(),to:t.bi()};return this.oc(i)}oc(t){const i=Math.round(t.from),n=Math.round(t.to),s=a(this._c()),e=a(this.uc());return{from:a(this.en(Math.max(s,i))),to:a(this.en(Math.min(e,n)))}}cc(t){return{from:a(this.ec(t.from,!0)),to:a(this.ec(t.to,!0))}}nn(){return this.x_}z_(t){if(!isFinite(t)||t<=0)return;if(this.x_===t)return;const i=this.ac(),n=this.x_;if(this.x_=t,this.Lu=!0,this.yn.lockVisibleTimeRangeOnResize&&0!==n){const i=this.Ku*t/n;this.Ku=i}if(this.yn.fixLeftEdge&&null!==i&&i.Aa()<=0){const i=n-t;this.Yu-=Math.round(i/this.Ku)+1,this.Lu=!0}this.dc(),this.fc()}jt(t){if(this.Gi()||!c(t))return 0;const i=this.vc()+this.Yu-t;return this.x_-(i+.5)*this.Ku-1}mc(t,i){const n=this.vc(),s=void 0===i?0:i.from,e=void 0===i?t.length:i.to;for(let i=s;i<e;i++){const s=t[i].wt,e=n+this.Yu-s,r=this.x_-(e+.5)*this.Ku-1;t[i]._t=r}}wc(t,i){const n=Math.ceil(this.gc(t));return i&&this.yn.ignoreWhitespaceIndices&&!this.Mc(n)?this.bc(n):n}Ms(t){this.Lu=!0,this.Yu=t,this.fc(),this.sn.xc(),this.sn.dr()}ul(){return this.Ku}gs(t){const i=this.Ku;if(this.Sc(t),void 0!==this.yn.rightOffsetPixels&&0!==i){const t=this.Yu*i/this.Ku;this.Yu=t}this.fc(),this.sn.xc(),this.sn.dr()}Cc(){return this.Yu}El(){if(this.Gi())return null;if(null!==this.Hu)return this.Hu;const t=this.Ku,i=5*(this.sn.N().layout.fontSize+4)/8*(this.yn.tickMarkMaxCharacterLength||8),n=Math.round(i/t),s=a(this.Ie()),e=Math.max(s.Aa(),s.Aa()-n),r=Math.max(s.bi(),s.bi()-n),h=this.Bu.Su(t,i,this.yn.ignoreWhitespaceIndices,this.Uu,this.$u),l=this._c()+n,o=this.uc()-n,_=this.yc(),u=this.yn.fixLeftEdge||_,c=this.yn.fixRightEdge||_;let d=0;for(const t of h){if(!(e<=t.index&&t.index<=r))continue;let n;d<this.ju.length?(n=this.ju[d],n.coord=this.jt(t.index),n.label=this.Pc(t),n.weight=t.weight):(n={needAlignCoordinate:!1,coord:this.jt(t.index),label:this.Pc(t),weight:t.weight},this.ju.push(n)),this.Ku>i/2&&!_?n.needAlignCoordinate=!1:n.needAlignCoordinate=u&&t.index<=l||c&&t.index>=o,d++}return this.ju.length=d,this.Hu=this.ju,this.ju}kc(){let t;this.Lu=!0,this.gs(this.yn.barSpacing),t=void 0!==this.yn.rightOffsetPixels?this.yn.rightOffsetPixels/this.ul():this.yn.rightOffset,this.Ms(t)}Tc(t){this.Lu=!0,this.Eu=t,this.fc(),this.nc()}Rc(t,i){const n=this.gc(t),s=this.ul(),e=s+i*(s/10);this.gs(e),this.yn.rightBarStaysOnScroll||this.Ms(this.Cc()+(n-this.gc(t)))}h_(t){this.bo&&this.u_(),null===this.Mo&&null===this.Wu&&(this.Gi()||(this.Mo=t,this.Dc()))}a_(t){if(null===this.Wu)return;const i=Jt(this.x_-t,0,this.x_),n=Jt(this.x_-a(this.Mo),0,this.x_);0!==i&&0!==n&&this.gs(this.Wu.ul*i/n)}l_(){null!==this.Mo&&(this.Mo=null,this.Ic())}o_(t){null===this.bo&&null===this.Wu&&(this.Gi()||(this.bo=t,this.Dc()))}__(t){if(null===this.bo)return;const i=(this.bo-t)/this.ul();this.Yu=a(this.Wu).Cc+i,this.Lu=!0,this.fc()}u_(){null!==this.bo&&(this.bo=null,this.Ic())}Ec(){this.Vc(this.yn.rightOffset)}Vc(t,i=400){if(!isFinite(t))throw new RangeError(\\"offset is required and must be finite number\\");if(!isFinite(i)||i<=0)throw new RangeError(\\"animationDuration (optional) must be finite positive number\\");const n=this.Yu,s=performance.now();this.sn.ps({Bc:t=>(t-s)/i>=1,Ac:e=>{const r=(e-s)/i;return r>=1?t:n+(t-n)*r}})}Pt(t,i){this.Lu=!0,this.Vu=t,this.Bu.bu(t,i),this.fc()}zc(){return this.Ou}Lc(){return this.Nu}Oc(){return this.Fu}vc(){return this.Eu||0}Nc(t,i){const n=t.mu(),s=i&&this.yn.rightOffsetPixels||0;this.Sc((this.x_-s)/n),this.Yu=t.bi()-this.vc(),i&&(this.Yu=s?s/this.ul():this.yn.rightOffset),this.fc(),this.Lu=!0,this.sn.xc(),this.sn.dr()}Fc(){const t=this._c(),i=this.uc();if(null===t||null===i)return;const n=!this.yn.rightOffsetPixels&&this.yn.rightOffset||0;this.Nc(new Ti(t,i+n),!0)}Wc(t){const i=new Ti(t.from,t.to);this.Nc(i)}rn(t){return void 0!==this.yo.timeFormatter?this.yo.timeFormatter(t.originalTime):this.cu.formatHorzItem(t.time)}Ju(){if(!this.yn.ignoreWhitespaceIndices)return;this.Uu.clear();const t=this.sn.Jn();for(const i of t)for(const t of i.ll())this.Uu.set(t,!0);this.$u++}Hc(){return this.qu}vl(){const t=1/(window.devicePixelRatio||1),i=this.yn.minBarSpacing;if(i>=t)return[1];const n=[1];let s=2;for(;s<=512;){i<t/s&&n.push(s),s*=2}return n}yc(){const t=this.sn.N().handleScroll,i=this.sn.N().handleScale;return!(t.horzTouchDrag||t.mouseWheel||t.pressedMouseMove||t.vertTouchDrag||i.axisDoubleClickReset.time||i.axisPressedMouseMove.time||i.mouseWheel||i.pinch)}_c(){return 0===this.Vu.length?null:0}uc(){return 0===this.Vu.length?null:this.Vu.length-1}Uc(t){return(this.x_-1-t)/this.Ku}gc(t){const i=this.Uc(t),n=this.vc()+this.Yu-i;return Math.round(1e6*n)/1e6}Sc(t){const i=this.Ku;this.Ku=t,this.dc(),i!==this.Ku&&(this.Lu=!0,this.$c(),this.Xu())}hc(){if(!this.Lu)return;if(this.Lu=!1,this.Gi())return void this.jc(Ii.Iu());const t=this.vc(),i=this.x_/this.Ku,n=this.Yu+t,s=new Ti(n-i+1,n);this.jc(new Ii(s))}dc(){const t=Jt(this.Ku,this.qc(),this.Yc());this.Ku!==t&&(this.Ku=t,this.Lu=!0)}Yc(){return this.yn.maxBarSpacing>0?this.yn.maxBarSpacing:.5*this.x_}qc(){return this.yn.fixLeftEdge&&this.yn.fixRightEdge&&0!==this.Vu.length?this.x_/this.Vu.length:this.yn.minBarSpacing}Xu(){if(!this.yn.enableConflation)return void(this.qu=1);const t=1/(window.devicePixelRatio||1)*(this.yn.conflationThresholdFactor??1);if(this.Ku>=t)return void(this.qu=1);const i=t/this.Ku,n=Math.pow(2,Math.floor(Math.log2(i)));this.qu=Math.min(n,512)}fc(){const t=this.Kc();null!==t&&this.Yu<t&&(this.Yu=t,this.Lu=!0);const i=this.Zc();this.Yu>i&&(this.Yu=i,this.Lu=!0)}Kc(){const t=this._c(),i=this.Eu;if(null===t||null===i)return null;return t-i-1+(this.yn.fixLeftEdge?this.x_/this.Ku:Math.min(2,this.Vu.length))}Zc(){return this.yn.fixRightEdge?0:this.x_/this.Ku-Math.min(2,this.Vu.length)}Dc(){this.Wu={ul:this.ul(),Cc:this.Cc()}}Ic(){this.Wu=null}Pc(t){let i=this.Au.get(t.weight);return void 0===i&&(i=new ki((t=>this.Gc(t)),this.cu),this.Au.set(t.weight,i)),i.du(t)}Gc(t){return this.cu.formatTickmark(t,this.yo)}jc(t){const i=this.zu;this.zu=t,Ri(i.Ru(),this.zu.Ru())||this.Ou.p(),Ri(i.Du(),this.zu.Du())||this.Nu.p(),this.$c()}$c(){this.Hu=null}tc(){this.$c(),this.Au.clear()}Gu(){this.cu.updateFormatter(this.yo)}nc(){if(!this.yn.fixLeftEdge)return;const t=this._c();if(null===t)return;const i=this.Ie();if(null===i)return;const n=i.Aa()-t;if(n<0){const t=this.Yu-n-1;this.Ms(t)}this.dc()}sc(){this.fc(),this.dc()}Mc(t){return!this.yn.ignoreWhitespaceIndices||(this.Uu.get(t)||!1)}bc(t){const i=function*(t){const i=Math.round(t),n=i<t;let s=1;for(;;)n?(yield i+s,yield i-s):(yield i-s,yield i+s),s++}(t),n=this.uc();for(;n;){const t=i.next().value;if(this.Uu.get(t))return t;if(t<0||t>n)break}return t}Zu(t){if(void 0!==t.rightOffsetPixels){const i=t.rightOffsetPixels/(t.barSpacing||this.Ku);this.sn.Ms(i)}}}var Bi,Ai,zi,Li,Oi;!function(t){t[t.OnTouchEnd=0]=\\"OnTouchEnd\\",t[t.OnNextTap=1]=\\"OnNextTap\\"}(Bi||(Bi={}));class Ni{constructor(t,i,n){this.Xc=[],this.Jc=[],this.Qc=null,this.x_=0,this.td=null,this.nd=new o,this.sd=new o,this.ed=null,this.rd=t,this.yn=i,this.cu=n,this.Po=new S(this.yn.layout.colorParsers),this.hd=new M(this),this.Jh=new Vi(this,i.timeScale,this.yn.localization,n),this.Ct=new j(this,i.crosshair),this.ad=new Xt(i.crosshair),i.addDefaultPane&&(this.ld(0),this.Xc[0].A_(2)),this.od=this._d(0),this.ud=this._d(1)}Ca(){this.dd(Y.ys())}dr(){this.dd(Y.Cs())}Ua(){this.dd(new Y(1))}ya(t){const i=this.fd(t);this.dd(i)}pd(){return this.td}vd(t){if(this.td?.hu===t?.hu&&this.td?.au?.te===t?.au?.te)return;const i=this.td;this.td=t,null!==i&&this.ya(i.hu),null!==t&&t.hu!==i?.hu&&this.ya(t.hu)}N(){return this.yn}cr(t){_(this.yn,t),this.Xc.forEach((i=>i.I_(t))),void 0!==t.timeScale&&this.Jh.cr(t.timeScale),void 0!==t.localization&&this.Jh.Qu(t.localization),(t.leftPriceScale||t.rightPriceScale)&&this.nd.p(),this.od=this._d(0),this.ud=this._d(1),this.Ca()}md(t,i,n=0){const s=this.Xc[n];if(void 0===s)return;if(\\"left\\"===t)return _(this.yn,{leftPriceScale:i}),s.I_({leftPriceScale:i}),this.nd.p(),void this.Ca();if(\\"right\\"===t)return _(this.yn,{rightPriceScale:i}),s.I_({rightPriceScale:i}),this.nd.p(),void this.Ca();const e=this.wd(t,n);null!==e&&(e.Ft.cr(i),this.nd.p())}wd(t,i){const n=this.Xc[i];if(void 0===n)return null;const s=n.E_(t);return null!==s?{Kn:n,Ft:s}:null}Bt(){return this.Jh}Zn(){return this.Xc}gd(){return this.Ct}Md(){return this.sd}bd(t,i){t.No(i),this.xc()}z_(t){this.x_=t,this.Jh.z_(this.x_),this.Xc.forEach((i=>i.z_(t))),this.xc()}xd(t){1!==this.Xc.length&&(r(t>=0&&t<this.Xc.length,\\"Invalid pane index\\"),this.Xc.splice(t,1),this.Ca())}Sd(t,i){if(this.Xc.length<2)return;r(t>=0&&t<this.Xc.length,\\"Invalid pane index\\");const n=this.Xc[t],s=this.Xc.reduce(((t,i)=>t+i.B_()),0),e=this.Xc.reduce(((t,i)=>t+i.$t()),0),h=e-30*(this.Xc.length-1);i=Math.min(h,Math.max(30,i));const a=s/e,l=n.$t();n.A_(i*a);let o=i-l,_=this.Xc.length-1;for(const t of this.Xc)if(t!==n){const i=Math.min(h,Math.max(30,t.$t()-o/_));o-=t.$t()-i,_-=1;const n=i*a;t.A_(n)}this.Ca()}Cd(t,i){r(t>=0&&t<this.Xc.length&&i>=0&&i<this.Xc.length,\\"Invalid pane index\\");const n=this.Xc[t],s=this.Xc[i];this.Xc[t]=s,this.Xc[i]=n,this.Ca()}yd(t,i){if(r(t>=0&&t<this.Xc.length&&i>=0&&i<this.Xc.length,\\"Invalid pane index\\"),t===i)return;const[n]=this.Xc.splice(t,1);this.Xc.splice(i,0,n),this.Ca()}q_(t,i,n){t.q_(i,n)}Y_(t,i,n){t.Y_(i,n),this.Pa(),this.dd(this.Pd(t,2))}K_(t,i){t.K_(i),this.dd(this.Pd(t,2))}Z_(t,i,n){i.Eo()||t.Z_(i,n)}G_(t,i,n){i.Eo()||(t.G_(i,n),this.Pa(),this.dd(this.Pd(t,2)))}X_(t,i){i.Eo()||(t.X_(i),this.dd(this.Pd(t,2)))}Q_(t,i){t.Q_(i),this.dd(this.Pd(t,2))}kd(t){this.Jh.h_(t)}Td(t,i){const n=this.Bt();if(n.Gi()||0===i)return;const s=n.nn();t=Math.max(1,Math.min(t,s)),n.Rc(t,i),this.xc()}Rd(t){this.Dd(0),this.Id(t),this.Ed()}Vd(t){this.Jh.a_(t),this.xc()}Bd(){this.Jh.l_(),this.dr()}Dd(t){this.Jh.o_(t)}Id(t){this.Jh.__(t),this.xc()}Ed(){this.Jh.u_(),this.dr()}Jn(){return this.Jc}Wn(){return null===this.Qc&&(this.Qc=this.Jc.filter((t=>t.It()))),this.Qc}Sa(){this.Qc=null}Ad(t,i,n,s,e){this.Ct.In(t,i);let r=NaN,h=this.Jh.wc(t,!0);const a=this.Jh.Ie();null!==a&&(h=Math.min(Math.max(a.Aa(),h),a.bi())),h=this.Ct.Fn(h);const l=s.kn(),o=l.zt();if(null!==o&&(r=l.Tn(i,o)),r=this.ad.bl(r,h,s),this.Ct.An(h,r,s),this.Ua(),!e){const e=Pi(s,t,i);this.vd(e&&{hu:e.hu,au:e.au,ou:e.ou||null}),this.sd.p(this.Ct.Vt(),{x:t,y:i},n)}}zd(t,i,n){const s=n.kn(),e=s.zt(),r=s.Nt(t,a(e)),h=this.Jh.ec(i,!0),l=this.Jh.jt(a(h));this.Ad(l,r,null,n,!0)}Ld(t){this.gd().Ln(),this.Ua(),t||this.sd.p(null,null,null)}Pa(){const t=this.Ct.Kn();if(null!==t){const i=this.Ct.Vn(),n=this.Ct.Bn();this.Ad(i,n,null,t)}this.Ct.Nn()}Od(t,i,n){const s=this.Jh.Rn(0);void 0!==i&&void 0!==n&&this.Jh.Pt(i,n);const e=this.Jh.Rn(0),r=this.Jh.vc(),h=this.Jh.Ie();if(null!==h&&null!==s&&null!==e){const i=h.Be(r),a=this.cu.key(s)>this.cu.key(e),l=null!==t&&t>r&&!a,o=this.Jh.N().allowShiftVisibleRangeOnWhitespaceReplacement,_=i&&(!(void 0===n)||o)&&this.Jh.N().shiftVisibleRangeOnNewBar;if(l&&!_){const i=t-r;this.Jh.Ms(this.Jh.Cc()-i)}}this.Jh.Tc(t)}Ra(t){null!==t&&t.iu()}Ks(t){if(function(t){return t instanceof xi}(t))return t;const i=this.Xc.find((i=>i.Dt().includes(t)));return void 0===i?null:i}xc(){this.Xc.forEach((t=>t.iu())),this.Pa()}m(){this.Xc.forEach((t=>t.m())),this.Xc.length=0,this.yn.localization.priceFormatter=void 0,this.yn.localization.percentageFormatter=void 0,this.yn.localization.timeFormatter=void 0}Nd(){return this.hd}Js(){return this.hd.N()}V_(){return this.nd}Fd(t,i){const n=this.ld(i);this.Wd(t,n),this.Jc.push(t),this.Sa(),1===this.Jc.length?this.Ca():this.dr()}Hd(t){const i=this.Ks(t),n=this.Jc.indexOf(t);r(-1!==n,\\"Series not found\\");const s=a(i);this.Jc.splice(n,1),s.s_(t),t.m&&t.m(),this.Sa(),this.Jh.Ju(),this.Ud(s)}xa(t,i){const n=a(this.Ks(t));n.s_(t,!0),n.i_(t,i,!0)}Fc(){const t=Y.Cs();t.us(),this.dd(t)}$d(t){const i=Y.Cs();i.fs(t),this.dd(i)}ws(){const t=Y.Cs();t.ws(),this.dd(t)}gs(t){const i=Y.Cs();i.gs(t),this.dd(i)}Ms(t){const i=Y.Cs();i.Ms(t),this.dd(i)}ps(t){const i=Y.Cs();i.ps(t),this.dd(i)}cs(){const t=Y.Cs();t.cs(),this.dd(t)}jd(){return this.yn.rightPriceScale.visible?\\"right\\":\\"left\\"}qd(t,i){r(i>=0,\\"Index should be greater or equal to 0\\");if(i===this.Yd(t))return;const n=a(this.Ks(t));n.s_(t);const s=this.ld(i);this.Wd(t,s),0===n.xl().length&&this.Ud(n),this.Ca()}Kd(){return this.ud}$(){return this.od}Ut(t){const i=this.ud,n=this.od;if(i===n)return i;if(t=Math.max(0,Math.min(100,Math.round(100*t))),null===this.ed||this.ed.eh!==n||this.ed.rh!==i)this.ed={eh:n,rh:i,Zd:new Map};else{const i=this.ed.Zd.get(t);if(void 0!==i)return i}const s=this.Po.tt(n,i,t/100);return this.ed.Zd.set(t,s),s}Gd(t){return this.Xc.indexOf(t)}Xi(){return this.Po}Xd(){return this.Jd()}Jd(t){const i=new xi(this.Jh,this);this.Xc.push(i);const n=t??this.Xc.length-1,s=Y.ys();return s.es(n,{rs:0,hs:!0}),this.dd(s),i}ld(t){return r(t>=0,\\"Index should be greater or equal to 0\\"),(t=Math.min(this.Xc.length,t))<this.Xc.length?this.Xc[t]:this.Jd(t)}Yd(t){return this.Xc.findIndex((i=>i.F_().includes(t)))}Pd(t,i){const n=new Y(i);if(null!==t){const s=this.Xc.indexOf(t);n.es(s,{rs:i})}return n}fd(t,i){return void 0===i&&(i=2),this.Pd(this.Ks(t),i)}dd(t){this.rd&&this.rd(t),this.Xc.forEach((t=>t.eu().pr().Pt()))}Wd(t,i){const n=t.N().priceScaleId,s=void 0!==n?n:this.jd();i.i_(t,s),q(s)||t.cr(t.N())}_d(t){const i=this.yn.layout;return\\"gradient\\"===i.background.type?0===t?i.background.topColor:i.background.bottomColor:i.background.color}Ud(t){!t.N_()&&0===t.xl().length&&this.Xc.length>1&&this.Xc.splice(this.Gd(t),1)}}function Fi(t){if(t>=1)return 0;let i=0;for(;i<8;i++){const n=Math.round(t);if(Math.abs(n-t)<1e-8)return i;t*=10}return i}function Wi(t){return!u(t)&&!d(t)}function Hi(t){return u(t)}!function(t){t[t.Disabled=0]=\\"Disabled\\",t[t.Continuous=1]=\\"Continuous\\",t[t.OnDataUpdate=2]=\\"OnDataUpdate\\"}(Ai||(Ai={})),function(t){t[t.LastBar=0]=\\"LastBar\\",t[t.LastVisible=1]=\\"LastVisible\\"}(zi||(zi={})),function(t){t.Solid=\\"solid\\",t.VerticalGradient=\\"gradient\\"}(Li||(Li={})),function(t){t[t.Year=0]=\\"Year\\",t[t.Month=1]=\\"Month\\",t[t.DayOfMonth=2]=\\"DayOfMonth\\",t[t.Time=3]=\\"Time\\",t[t.TimeWithSeconds=4]=\\"TimeWithSeconds\\"}(Oi||(Oi={}));const Ui=t=>t.getUTCFullYear();function $i(t,i,n){return i.replace(/yyyy/g,(t=>G(Ui(t),4))(t)).replace(/yy/g,(t=>G(Ui(t)%100,2))(t)).replace(/MMMM/g,((t,i)=>new Date(t.getUTCFullYear(),t.getUTCMonth(),1).toLocaleString(i,{month:\\"long\\"}))(t,n)).replace(/MMM/g,((t,i)=>new Date(t.getUTCFullYear(),t.getUTCMonth(),1).toLocaleString(i,{month:\\"short\\"}))(t,n)).replace(/MM/g,(t=>G((t=>t.getUTCMonth()+1)(t),2))(t)).replace(/dd/g,(t=>G((t=>t.getUTCDate())(t),2))(t))}class ji{constructor(t=\\"yyyy-MM-dd\\",i=\\"default\\"){this.Qd=t,this.tf=i}du(t){return $i(t,this.Qd,this.tf)}}class qi{constructor(t){this.if=t||\\"%h:%m:%s\\"}du(t){return this.if.replace(\\"%h\\",G(t.getUTCHours(),2)).replace(\\"%m\\",G(t.getUTCMinutes(),2)).replace(\\"%s\\",G(t.getUTCSeconds(),2))}}const Yi={nf:\\"yyyy-MM-dd\\",sf:\\"%h:%m:%s\\",ef:\\" \\",rf:\\"default\\"};class Ki{constructor(t={}){const i={...Yi,...t};this.hf=new ji(i.nf,i.rf),this.af=new qi(i.sf),this.lf=i.ef}du(t){return`${this.hf.du(t)}${this.lf}${this.af.du(t)}`}}function Zi(t){return 60*t*60*1e3}function Gi(t){return 60*t*1e3}const Xi=[{_f:(Ji=1,1e3*Ji),uf:10},{_f:Gi(1),uf:20},{_f:Gi(5),uf:21},{_f:Gi(30),uf:22},{_f:Zi(1),uf:30},{_f:Zi(3),uf:31},{_f:Zi(6),uf:32},{_f:Zi(12),uf:33}];var Ji;function Qi(t,i){if(t.getUTCFullYear()!==i.getUTCFullYear())return 70;if(t.getUTCMonth()!==i.getUTCMonth())return 60;if(t.getUTCDate()!==i.getUTCDate())return 50;for(let n=Xi.length-1;n>=0;--n)if(Math.floor(i.getTime()/Xi[n]._f)!==Math.floor(t.getTime()/Xi[n]._f))return Xi[n].uf;return 0}function tn(t){let i=t;if(d(t)&&(i=sn(t)),!Wi(i))throw new Error(\\"time must be of type BusinessDay\\");const n=new Date(Date.UTC(i.year,i.month-1,i.day,0,0,0,0));return{cf:Math.round(n.getTime()/1e3),df:i}}function nn(t){if(!Hi(t))throw new Error(\\"time must be of type isUTCTimestamp\\");return{cf:t}}function sn(t){const i=new Date(t);if(isNaN(i.getTime()))throw new Error(`Invalid date string=${t}, expected format=yyyy-mm-dd`);return{day:i.getUTCDate(),month:i.getUTCMonth()+1,year:i.getUTCFullYear()}}function en(t){d(t.time)&&(t.time=sn(t.time))}class rn{options(){return this.yn}setOptions(t){this.yn=t,this.updateFormatter(t.localization)}preprocessData(t){Array.isArray(t)?function(t){t.forEach(en)}(t):en(t)}createConverterToInternalObj(t){return a(function(t){return 0===t.length?null:Wi(t[0].time)||d(t[0].time)?tn:nn}(t))}key(t){return\\"object\\"==typeof t&&\\"cf\\"in t?t.cf:this.key(this.convertHorzItemToInternal(t))}cacheKey(t){const i=t;return void 0===i.df?new Date(1e3*i.cf).getTime():new Date(Date.UTC(i.df.year,i.df.month-1,i.df.day)).getTime()}convertHorzItemToInternal(t){return Hi(i=t)?nn(i):Wi(i)?tn(i):tn(sn(i));var i}updateFormatter(t){if(!this.yn)return;const i=t.dateFormat;this.yn.timeScale.timeVisible?this.ff=new Ki({nf:i,sf:this.yn.timeScale.secondsVisible?\\"%h:%m:%s\\":\\"%h:%m\\",ef:\\"   \\",rf:t.locale}):this.ff=new ji(i,t.locale)}formatHorzItem(t){const i=t;return this.ff.du(new Date(1e3*i.cf))}formatTickmark(t,i){const n=function(t,i,n){switch(t){case 0:case 10:return i?n?4:3:2;case 20:case 21:case 22:case 30:case 31:case 32:case 33:return i?3:2;case 50:return 2;case 60:return 1;case 70:return 0}}(t.weight,this.yn.timeScale.timeVisible,this.yn.timeScale.secondsVisible),s=this.yn.timeScale;if(void 0!==s.tickMarkFormatter){const e=s.tickMarkFormatter(t.originalTime,n,i.locale);if(null!==e)return e}return function(t,i,n){const s={};switch(i){case 0:s.year=\\"numeric\\";break;case 1:s.month=\\"short\\";break;case 2:s.day=\\"numeric\\";break;case 3:s.hour12=!1,s.hour=\\"2-digit\\",s.minute=\\"2-digit\\";break;case 4:s.hour12=!1,s.hour=\\"2-digit\\",s.minute=\\"2-digit\\",s.second=\\"2-digit\\"}const e=void 0===t.df?new Date(1e3*t.cf):new Date(Date.UTC(t.df.year,t.df.month-1,t.df.day));return new Date(e.getUTCFullYear(),e.getUTCMonth(),e.getUTCDate(),e.getUTCHours(),e.getUTCMinutes(),e.getUTCSeconds(),e.getUTCMilliseconds()).toLocaleString(n,s)}(t.time,n,i.locale)}maxTickMarkWeight(t){let i=t.reduce(Ei,t[0]).weight;return i>30&&i<50&&(i=30),i}fillWeightsForPoints(t,i){!function(t,i=0){if(0===t.length)return;let n=0===i?null:t[i-1].time.cf,s=null!==n?new Date(1e3*n):null,e=0;for(let r=i;r<t.length;++r){const i=t[r],h=new Date(1e3*i.time.cf);null!==s&&(i.timeWeight=Qi(h,s)),e+=i.time.cf-(n||i.time.cf),n=i.time.cf,s=h}if(0===i&&t.length>1){const i=Math.ceil(e/(t.length-1)),n=new Date(1e3*(t[0].time.cf-i));t[0].timeWeight=Qi(new Date(1e3*t[0].time.cf),n)}}(t,i)}static pf(t){return _({localization:{dateFormat:\\"dd MMM \'yy\\"}},t??{})}}function hn(t){var i=t.width,n=t.height;if(i<0)throw new Error(\\"Negative width is not allowed for Size\\");if(n<0)throw new Error(\\"Negative height is not allowed for Size\\");return{width:i,height:n}}function an(t,i){return t.width===i.width&&t.height===i.height}var ln=function(){function t(t){var i=this;this._resolutionListener=function(){return i._onResolutionChanged()},this._resolutionMediaQueryList=null,this._observers=[],this._window=t,this._installResolutionListener()}return t.prototype.dispose=function(){this._uninstallResolutionListener(),this._window=null},Object.defineProperty(t.prototype,\\"value\\",{get:function(){return this._window.devicePixelRatio},enumerable:!1,configurable:!0}),t.prototype.subscribe=function(t){var i=this,n={next:t};return this._observers.push(n),{unsubscribe:function(){i._observers=i._observers.filter((function(t){return t!==n}))}}},t.prototype._installResolutionListener=function(){if(null!==this._resolutionMediaQueryList)throw new Error(\\"Resolution listener is already installed\\");var t=this._window.devicePixelRatio;this._resolutionMediaQueryList=this._window.matchMedia(\\"all and (resolution: \\".concat(t,\\"dppx)\\")),this._resolutionMediaQueryList.addListener(this._resolutionListener)},t.prototype._uninstallResolutionListener=function(){null!==this._resolutionMediaQueryList&&(this._resolutionMediaQueryList.removeListener(this._resolutionListener),this._resolutionMediaQueryList=null)},t.prototype._reinstallResolutionListener=function(){this._uninstallResolutionListener(),this._installResolutionListener()},t.prototype._onResolutionChanged=function(){var t=this;this._observers.forEach((function(i){return i.next(t._window.devicePixelRatio)})),this._reinstallResolutionListener()},t}();var on=function(){function t(t,i,n){var s;this._canvasElement=null,this._bitmapSizeChangedListeners=[],this._suggestedBitmapSize=null,this._suggestedBitmapSizeChangedListeners=[],this._devicePixelRatioObservable=null,this._canvasElementResizeObserver=null,this._canvasElement=t,this._canvasElementClientSize=hn({width:this._canvasElement.clientWidth,height:this._canvasElement.clientHeight}),this._transformBitmapSize=null!=i?i:function(t){return t},this._allowResizeObserver=null===(s=null==n?void 0:n.allowResizeObserver)||void 0===s||s,this._chooseAndInitObserver()}return t.prototype.dispose=function(){var t,i;if(null===this._canvasElement)throw new Error(\\"Object is disposed\\");null===(t=this._canvasElementResizeObserver)||void 0===t||t.disconnect(),this._canvasElementResizeObserver=null,null===(i=this._devicePixelRatioObservable)||void 0===i||i.dispose(),this._devicePixelRatioObservable=null,this._suggestedBitmapSizeChangedListeners.length=0,this._bitmapSizeChangedListeners.length=0,this._canvasElement=null},Object.defineProperty(t.prototype,\\"canvasElement\\",{get:function(){if(null===this._canvasElement)throw new Error(\\"Object is disposed\\");return this._canvasElement},enumerable:!1,configurable:!0}),Object.defineProperty(t.prototype,\\"canvasElementClientSize\\",{get:function(){return this._canvasElementClientSize},enumerable:!1,configurable:!0}),Object.defineProperty(t.prototype,\\"bitmapSize\\",{get:function(){return hn({width:this.canvasElement.width,height:this.canvasElement.height})},enumerable:!1,configurable:!0}),t.prototype.resizeCanvasElement=function(t){this._canvasElementClientSize=hn(t),this.canvasElement.style.width=\\"\\".concat(this._canvasElementClientSize.width,\\"px\\"),this.canvasElement.style.height=\\"\\".concat(this._canvasElementClientSize.height,\\"px\\"),this._invalidateBitmapSize()},t.prototype.subscribeBitmapSizeChanged=function(t){this._bitmapSizeChangedListeners.push(t)},t.prototype.unsubscribeBitmapSizeChanged=function(t){this._bitmapSizeChangedListeners=this._bitmapSizeChangedListeners.filter((function(i){return i!==t}))},Object.defineProperty(t.prototype,\\"suggestedBitmapSize\\",{get:function(){return this._suggestedBitmapSize},enumerable:!1,configurable:!0}),t.prototype.subscribeSuggestedBitmapSizeChanged=function(t){this._suggestedBitmapSizeChangedListeners.push(t)},t.prototype.unsubscribeSuggestedBitmapSizeChanged=function(t){this._suggestedBitmapSizeChangedListeners=this._suggestedBitmapSizeChangedListeners.filter((function(i){return i!==t}))},t.prototype.applySuggestedBitmapSize=function(){if(null!==this._suggestedBitmapSize){var t=this._suggestedBitmapSize;this._suggestedBitmapSize=null,this._resizeBitmap(t),this._emitSuggestedBitmapSizeChanged(t,this._suggestedBitmapSize)}},t.prototype._resizeBitmap=function(t){var i=this.bitmapSize;an(i,t)||(this.canvasElement.width=t.width,this.canvasElement.height=t.height,this._emitBitmapSizeChanged(i,t))},t.prototype._emitBitmapSizeChanged=function(t,i){var n=this;this._bitmapSizeChangedListeners.forEach((function(s){return s.call(n,t,i)}))},t.prototype._suggestNewBitmapSize=function(t){var i=this._suggestedBitmapSize,n=hn(this._transformBitmapSize(t,this._canvasElementClientSize)),s=an(this.bitmapSize,n)?null:n;null===i&&null===s||null!==i&&null!==s&&an(i,s)||(this._suggestedBitmapSize=s,this._emitSuggestedBitmapSizeChanged(i,s))},t.prototype._emitSuggestedBitmapSizeChanged=function(t,i){var n=this;this._suggestedBitmapSizeChangedListeners.forEach((function(s){return s.call(n,t,i)}))},t.prototype._chooseAndInitObserver=function(){var t=this;this._allowResizeObserver?new Promise((function(t){var i=new ResizeObserver((function(n){t(n.every((function(t){return\\"devicePixelContentBoxSize\\"in t}))),i.disconnect()}));i.observe(document.body,{box:\\"device-pixel-content-box\\"})})).catch((function(){return!1})).then((function(i){return i?t._initResizeObserver():t._initDevicePixelRatioObservable()})):this._initDevicePixelRatioObservable()},t.prototype._initDevicePixelRatioObservable=function(){var t=this;if(null!==this._canvasElement){var i=_n(this._canvasElement);if(null===i)throw new Error(\\"No window is associated with the canvas\\");this._devicePixelRatioObservable=function(t){return new ln(t)}(i),this._devicePixelRatioObservable.subscribe((function(){return t._invalidateBitmapSize()})),this._invalidateBitmapSize()}},t.prototype._invalidateBitmapSize=function(){var t,i;if(null!==this._canvasElement){var n=_n(this._canvasElement);if(null!==n){var s=null!==(i=null===(t=this._devicePixelRatioObservable)||void 0===t?void 0:t.value)&&void 0!==i?i:n.devicePixelRatio,e=this._canvasElement.getClientRects(),r=void 0!==e[0]?function(t,i){return hn({width:Math.round(t.left*i+t.width*i)-Math.round(t.left*i),height:Math.round(t.top*i+t.height*i)-Math.round(t.top*i)})}(e[0],s):hn({width:this._canvasElementClientSize.width*s,height:this._canvasElementClientSize.height*s});this._suggestNewBitmapSize(r)}}},t.prototype._initResizeObserver=function(){var t=this;null!==this._canvasElement&&(this._canvasElementResizeObserver=new ResizeObserver((function(i){var n=i.find((function(i){return i.target===t._canvasElement}));if(n&&n.devicePixelContentBoxSize&&n.devicePixelContentBoxSize[0]){var s=n.devicePixelContentBoxSize[0],e=hn({width:s.inlineSize,height:s.blockSize});t._suggestNewBitmapSize(e)}})),this._canvasElementResizeObserver.observe(this._canvasElement,{box:\\"device-pixel-content-box\\"}))},t}();function _n(t){return t.ownerDocument.defaultView}var un=function(){function t(t,i,n){if(0===i.width||0===i.height)throw new TypeError(\\"Rendering target could only be created on a media with positive width and height\\");if(this._mediaSize=i,0===n.width||0===n.height)throw new TypeError(\\"Rendering target could only be created using a bitmap with positive integer width and height\\");this._bitmapSize=n,this._context=t}return t.prototype.useMediaCoordinateSpace=function(t){try{return this._context.save(),this._context.setTransform(1,0,0,1,0,0),this._context.scale(this._horizontalPixelRatio,this._verticalPixelRatio),t({context:this._context,mediaSize:this._mediaSize})}finally{this._context.restore()}},t.prototype.useBitmapCoordinateSpace=function(t){try{return this._context.save(),this._context.setTransform(1,0,0,1,0,0),t({context:this._context,mediaSize:this._mediaSize,bitmapSize:this._bitmapSize,horizontalPixelRatio:this._horizontalPixelRatio,verticalPixelRatio:this._verticalPixelRatio})}finally{this._context.restore()}},Object.defineProperty(t.prototype,\\"_horizontalPixelRatio\\",{get:function(){return this._bitmapSize.width/this._mediaSize.width},enumerable:!1,configurable:!0}),Object.defineProperty(t.prototype,\\"_verticalPixelRatio\\",{get:function(){return this._bitmapSize.height/this._mediaSize.height},enumerable:!1,configurable:!0}),t}();function cn(t,i){var n=t.canvasElementClientSize;if(0===n.width||0===n.height)return null;var s=t.bitmapSize;if(0===s.width||0===s.height)return null;var e=t.canvasElement.getContext(\\"2d\\",i);return null===e?null:new un(e,n,s)}const dn=\\"undefined\\"!=typeof window;function fn(){return!!dn&&window.navigator.userAgent.toLowerCase().indexOf(\\"firefox\\")>-1}function pn(){return!!dn&&/iPhone|iPad|iPod/.test(window.navigator.platform)}function vn(t){return t+t%2}function mn(t){dn&&void 0!==window.chrome&&t.addEventListener(\\"mousedown\\",(t=>{if(1===t.button)return t.preventDefault(),!1}))}class wn{constructor(t,i,n){this.vf=0,this.mf=null,this.wf={_t:Number.NEGATIVE_INFINITY,ut:Number.POSITIVE_INFINITY},this.gf=0,this.Mf=null,this.bf={_t:Number.NEGATIVE_INFINITY,ut:Number.POSITIVE_INFINITY},this.xf=null,this.Sf=!1,this.Cf=null,this.yf=null,this.Pf=!1,this.kf=!1,this.Tf=!1,this.Rf=null,this.Df=null,this.If=null,this.Ef=null,this.Vf=null,this.Bf=null,this.Af=null,this.zf=0,this.Lf=!1,this.Of=!1,this.Nf=!1,this.Ff=0,this.Wf=null,this.Hf=!pn(),this.Uf=t=>{this.$f(t)},this.jf=t=>{if(this.qf(t)){const i=this.Yf(t);if(++this.gf,this.Mf&&this.gf>1){const{Kf:n}=this.Zf(bn(t),this.bf);n<30&&!this.Tf&&this.Gf(i,this.Jf.Xf),this.Qf()}}else{const i=this.Yf(t);if(++this.vf,this.mf&&this.vf>1){const{Kf:n}=this.Zf(bn(t),this.wf);n<5&&!this.kf&&this.tp(i,this.Jf.ip),this.np()}}},this.sp=t,this.Jf=i,this.yn=n,this.ep()}m(){null!==this.Rf&&(this.Rf(),this.Rf=null),null!==this.Df&&(this.Df(),this.Df=null),null!==this.Ef&&(this.Ef(),this.Ef=null),null!==this.Vf&&(this.Vf(),this.Vf=null),null!==this.Bf&&(this.Bf(),this.Bf=null),null!==this.If&&(this.If(),this.If=null),this.rp(),this.np()}hp(t){this.Ef&&this.Ef();const i=this.ap.bind(this);if(this.Ef=()=>{this.sp.removeEventListener(\\"mousemove\\",i)},this.sp.addEventListener(\\"mousemove\\",i),this.qf(t))return;const n=this.Yf(t);this.tp(n,this.Jf.lp),this.Hf=!0}np(){null!==this.mf&&clearTimeout(this.mf),this.vf=0,this.mf=null,this.wf={_t:Number.NEGATIVE_INFINITY,ut:Number.POSITIVE_INFINITY}}Qf(){null!==this.Mf&&clearTimeout(this.Mf),this.gf=0,this.Mf=null,this.bf={_t:Number.NEGATIVE_INFINITY,ut:Number.POSITIVE_INFINITY}}ap(t){if(this.Nf||null!==this.yf)return;if(this.qf(t))return;const i=this.Yf(t);this.tp(i,this.Jf.op),this.Hf=!0}_p(t){const i=Sn(t.changedTouches,a(this.Wf));if(null===i)return;if(this.Ff=xn(t),null!==this.Af)return;if(this.Of)return;this.Lf=!0;const n=this.Zf(bn(i),a(this.yf)),{up:s,cp:e,Kf:r}=n;if(this.Pf||!(r<5)){if(!this.Pf){const t=.5*s,i=e>=t&&!this.yn.dp(),n=t>e&&!this.yn.fp();i||n||(this.Of=!0),this.Pf=!0,this.Tf=!0,this.rp(),this.Qf()}if(!this.Of){const n=this.Yf(t,i);this.Gf(n,this.Jf.pp),Mn(t)}}}vp(t){if(0!==t.button)return;const i=this.Zf(bn(t),a(this.Cf)),{Kf:n}=i;if(n>=5&&(this.kf=!0,this.np()),this.kf){const i=this.Yf(t);this.tp(i,this.Jf.mp)}}Zf(t,i){const n=Math.abs(i._t-t._t),s=Math.abs(i.ut-t.ut);return{up:n,cp:s,Kf:n+s}}wp(t){let i=Sn(t.changedTouches,a(this.Wf));if(null===i&&0===t.touches.length&&(i=t.changedTouches[0]),null===i)return;this.Wf=null,this.Ff=xn(t),this.rp(),this.yf=null,this.Bf&&(this.Bf(),this.Bf=null);const n=this.Yf(t,i);if(this.Gf(n,this.Jf.gp),++this.gf,this.Mf&&this.gf>1){const{Kf:t}=this.Zf(bn(i),this.bf);t<30&&!this.Tf&&this.Gf(n,this.Jf.Xf),this.Qf()}else this.Tf||(this.Gf(n,this.Jf.Mp),this.Jf.Mp&&Mn(t));0===this.gf&&Mn(t),0===t.touches.length&&this.Sf&&(this.Sf=!1,Mn(t))}$f(t){if(0!==t.button)return;const i=this.Yf(t);if(this.Cf=null,this.Nf=!1,this.Vf&&(this.Vf(),this.Vf=null),fn()){this.sp.ownerDocument.documentElement.removeEventListener(\\"mouseleave\\",this.Uf)}if(!this.qf(t))if(this.tp(i,this.Jf.bp),++this.vf,this.mf&&this.vf>1){const{Kf:n}=this.Zf(bn(t),this.wf);n<5&&!this.kf&&this.tp(i,this.Jf.ip),this.np()}else this.kf||this.tp(i,this.Jf.xp)}rp(){null!==this.xf&&(clearTimeout(this.xf),this.xf=null)}Sp(t){if(null!==this.Wf)return;const i=t.changedTouches[0];this.Wf=i.identifier,this.Ff=xn(t);const n=this.sp.ownerDocument.documentElement;this.Tf=!1,this.Pf=!1,this.Of=!1,this.yf=bn(i),this.Bf&&(this.Bf(),this.Bf=null);{const i=this._p.bind(this),s=this.wp.bind(this);this.Bf=()=>{n.removeEventListener(\\"touchmove\\",i),n.removeEventListener(\\"touchend\\",s)},n.addEventListener(\\"touchmove\\",i,{passive:!1}),n.addEventListener(\\"touchend\\",s,{passive:!1}),this.rp(),this.xf=setTimeout(this.Cp.bind(this,t),240)}const s=this.Yf(t,i);this.Gf(s,this.Jf.yp),this.Mf||(this.gf=0,this.Mf=setTimeout(this.Qf.bind(this),500),this.bf=bn(i))}Pp(t){if(0!==t.button)return;const i=this.sp.ownerDocument.documentElement;fn()&&i.addEventListener(\\"mouseleave\\",this.Uf),this.kf=!1,this.Cf=bn(t),this.Vf&&(this.Vf(),this.Vf=null);{const t=this.vp.bind(this),n=this.$f.bind(this);this.Vf=()=>{i.removeEventListener(\\"mousemove\\",t),i.removeEventListener(\\"mouseup\\",n)},i.addEventListener(\\"mousemove\\",t),i.addEventListener(\\"mouseup\\",n)}if(this.Nf=!0,this.qf(t))return;const n=this.Yf(t);this.tp(n,this.Jf.kp),this.mf||(this.vf=0,this.mf=setTimeout(this.np.bind(this),500),this.wf=bn(t))}ep(){this.sp.addEventListener(\\"mouseenter\\",this.hp.bind(this)),this.sp.addEventListener(\\"touchcancel\\",this.rp.bind(this));{const t=this.sp.ownerDocument,i=t=>{this.Jf.Tp&&(t.composed&&this.sp.contains(t.composedPath()[0])||t.target&&this.sp.contains(t.target)||this.Jf.Tp())};this.Df=()=>{t.removeEventListener(\\"touchstart\\",i)},this.Rf=()=>{t.removeEventListener(\\"mousedown\\",i)},t.addEventListener(\\"mousedown\\",i),t.addEventListener(\\"touchstart\\",i,{passive:!0})}pn()&&(this.If=()=>{this.sp.removeEventListener(\\"dblclick\\",this.jf)},this.sp.addEventListener(\\"dblclick\\",this.jf)),this.sp.addEventListener(\\"mouseleave\\",this.Rp.bind(this)),this.sp.addEventListener(\\"touchstart\\",this.Sp.bind(this),{passive:!0}),mn(this.sp),this.sp.addEventListener(\\"mousedown\\",this.Pp.bind(this)),this.Dp(),this.sp.addEventListener(\\"touchmove\\",(()=>{}),{passive:!1})}Dp(){void 0===this.Jf.Ip&&void 0===this.Jf.Ep&&void 0===this.Jf.Vp||(this.sp.addEventListener(\\"touchstart\\",(t=>this.Bp(t.touches)),{passive:!0}),this.sp.addEventListener(\\"touchmove\\",(t=>{if(2===t.touches.length&&null!==this.Af&&void 0!==this.Jf.Ep){const i=gn(t.touches[0],t.touches[1])/this.zf;this.Jf.Ep(this.Af,i),Mn(t)}}),{passive:!1}),this.sp.addEventListener(\\"touchend\\",(t=>{this.Bp(t.touches)})))}Bp(t){1===t.length&&(this.Lf=!1),2!==t.length||this.Lf||this.Sf?this.Ap():this.zp(t)}zp(t){const i=this.sp.getBoundingClientRect()||{left:0,top:0};this.Af={_t:(t[0].clientX-i.left+(t[1].clientX-i.left))/2,ut:(t[0].clientY-i.top+(t[1].clientY-i.top))/2},this.zf=gn(t[0],t[1]),void 0!==this.Jf.Ip&&this.Jf.Ip(),this.rp()}Ap(){null!==this.Af&&(this.Af=null,void 0!==this.Jf.Vp&&this.Jf.Vp())}Rp(t){if(this.Ef&&this.Ef(),this.qf(t))return;if(!this.Hf)return;const i=this.Yf(t);this.tp(i,this.Jf.Lp),this.Hf=!pn()}Cp(t){const i=Sn(t.touches,a(this.Wf));if(null===i)return;const n=this.Yf(t,i);this.Gf(n,this.Jf.Op),this.Tf=!0,this.Sf=!0}qf(t){return t.sourceCapabilities&&void 0!==t.sourceCapabilities.firesTouchEvents?t.sourceCapabilities.firesTouchEvents:xn(t)<this.Ff+500}Gf(t,i){i&&i.call(this.Jf,t)}tp(t,i){i&&i.call(this.Jf,t)}Yf(t,i){const n=i||t,s=this.sp.getBoundingClientRect()||{left:0,top:0};return{clientX:n.clientX,clientY:n.clientY,pageX:n.pageX,pageY:n.pageY,screenX:n.screenX,screenY:n.screenY,localX:n.clientX-s.left,localY:n.clientY-s.top,ctrlKey:t.ctrlKey,altKey:t.altKey,shiftKey:t.shiftKey,metaKey:t.metaKey,Np:!t.type.startsWith(\\"mouse\\")&&\\"contextmenu\\"!==t.type&&\\"click\\"!==t.type,Fp:t.type,Wp:n.target,_u:t.view,Hp:()=>{\\"touchstart\\"!==t.type&&Mn(t)}}}}function gn(t,i){const n=t.clientX-i.clientX,s=t.clientY-i.clientY;return Math.sqrt(n*n+s*s)}function Mn(t){t.cancelable&&t.preventDefault()}function bn(t){return{_t:t.pageX,ut:t.pageY}}function xn(t){return t.timeStamp||performance.now()}function Sn(t,i){for(let n=0;n<t.length;++n)if(t[n].identifier===i)return t[n];return null}class Cn{constructor(t,i,n){this.Up=null,this.$p=null,this.jp=!0,this.qp=null,this.Yp=t,this.Kp=t.Zp()[i],this.Gp=t.Zp()[n],this.Xp=document.createElement(\\"tr\\"),this.Xp.style.height=\\"1px\\",this.Jp=document.createElement(\\"td\\"),this.Jp.style.position=\\"relative\\",this.Jp.style.padding=\\"0\\",this.Jp.style.margin=\\"0\\",this.Jp.setAttribute(\\"colspan\\",\\"3\\"),this.Qp(),this.Xp.appendChild(this.Jp),this.jp=this.Yp.N().layout.panes.enableResize,this.jp?this.tv():(this.Up=null,this.$p=null)}m(){null!==this.$p&&this.$p.m()}iv(){return this.Xp}nv(){return hn({width:this.Kp.nv().width,height:1})}sv(){return hn({width:this.Kp.sv().width,height:1*window.devicePixelRatio})}ev(t,i,n){const s=this.sv();t.fillStyle=this.Yp.N().layout.panes.separatorColor,t.fillRect(i,n,s.width,s.height)}Pt(){this.Qp(),this.Yp.N().layout.panes.enableResize!==this.jp&&(this.jp=this.Yp.N().layout.panes.enableResize,this.jp?this.tv():(null!==this.Up&&(this.Jp.removeChild(this.Up.rv),this.Jp.removeChild(this.Up.hv),this.Up=null),null!==this.$p&&(this.$p.m(),this.$p=null)))}tv(){const t=document.createElement(\\"div\\"),i=t.style;i.position=\\"fixed\\",i.display=\\"none\\",i.zIndex=\\"49\\",i.top=\\"0\\",i.left=\\"0\\",i.width=\\"100%\\",i.height=\\"100%\\",i.cursor=\\"row-resize\\",this.Jp.appendChild(t);const n=document.createElement(\\"div\\"),s=n.style;s.position=\\"absolute\\",s.zIndex=\\"50\\",s.top=\\"-4px\\",s.height=\\"9px\\",s.width=\\"100%\\",s.backgroundColor=\\"\\",s.cursor=\\"row-resize\\",this.Jp.appendChild(n);const e={lp:this.av.bind(this),Lp:this.lv.bind(this),kp:this.ov.bind(this),yp:this.ov.bind(this),mp:this._v.bind(this),pp:this._v.bind(this),bp:this.uv.bind(this),gp:this.uv.bind(this)};this.$p=new wn(n,e,{dp:()=>!1,fp:()=>!0}),this.Up={hv:n,rv:t}}Qp(){this.Jp.style.background=this.Yp.N().layout.panes.separatorColor}av(t){null!==this.Up&&(this.Up.hv.style.backgroundColor=this.Yp.N().layout.panes.separatorHoverColor)}lv(t){null!==this.Up&&null===this.qp&&(this.Up.hv.style.backgroundColor=\\"\\")}ov(t){if(null===this.Up)return;const i=this.Kp.cv().B_()+this.Gp.cv().B_(),n=i/(this.Kp.nv().height+this.Gp.nv().height),s=30*n;i<=2*s||(this.qp={dv:t.pageY,fv:this.Kp.cv().B_(),pv:i-s,vv:i,mv:n,wv:s},this.Up.rv.style.display=\\"block\\")}_v(t){const i=this.qp;if(null===i)return;const n=(t.pageY-i.dv)*i.mv,s=Jt(i.fv+n,i.wv,i.pv);this.Kp.cv().A_(s),this.Gp.cv().A_(i.vv-s),this.Yp.Qt().Ca()}uv(t){null!==this.qp&&null!==this.Up&&(this.qp=null,this.Up.rv.style.display=\\"none\\")}}function yn(t,i){return t.gv-i.gv}function Pn(t,i,n){const s=(t.gv-i.gv)/(t.wt-i.wt);return Math.sign(s)*Math.min(Math.abs(s),n)}class kn{constructor(t,i,n,s){this.Mv=null,this.bv=null,this.xv=null,this.Sv=null,this.Cv=null,this.yv=0,this.Pv=0,this.kv=t,this.Tv=i,this.Rv=n,this.Ps=s}Dv(t,i){if(null!==this.Mv){if(this.Mv.wt===i)return void(this.Mv.gv=t);if(Math.abs(this.Mv.gv-t)<this.Ps)return}this.Sv=this.xv,this.xv=this.bv,this.bv=this.Mv,this.Mv={wt:i,gv:t}}fe(t,i){if(null===this.Mv||null===this.bv)return;if(i-this.Mv.wt>50)return;let n=0;const s=Pn(this.Mv,this.bv,this.Tv),e=yn(this.Mv,this.bv),r=[s],h=[e];if(n+=e,null!==this.xv){const t=Pn(this.bv,this.xv,this.Tv);if(Math.sign(t)===Math.sign(s)){const i=yn(this.bv,this.xv);if(r.push(t),h.push(i),n+=i,null!==this.Sv){const t=Pn(this.xv,this.Sv,this.Tv);if(Math.sign(t)===Math.sign(s)){const i=yn(this.xv,this.Sv);r.push(t),h.push(i),n+=i}}}}let a=0;for(let t=0;t<r.length;++t)a+=h[t]/n*r[t];Math.abs(a)<this.kv||(this.Cv={gv:t,wt:i},this.Pv=a,this.yv=function(t,i){const n=Math.log(i);return Math.log(1*n/-t)/n}(Math.abs(a),this.Rv))}Ac(t){const i=a(this.Cv),n=t-i.wt;return i.gv+this.Pv*(Math.pow(this.Rv,n)-1)/Math.log(this.Rv)}Bc(t){return null===this.Cv||this.Iv(t)===this.yv}Iv(t){const i=t-a(this.Cv).wt;return Math.min(i,this.yv)}}class Tn{constructor(t,i){this.Ev=void 0,this.Vv=void 0,this.Bv=void 0,this.vn=!1,this.Av=t,this.zv=i,this.Lv()}Pt(){this.Lv()}Ov(){this.Ev&&this.Av.removeChild(this.Ev),this.Vv&&this.Av.removeChild(this.Vv),this.Ev=void 0,this.Vv=void 0}Nv(){return this.vn!==this.Fv()||this.Bv!==this.Wv()}Wv(){return this.zv.Qt().Xi().J(this.zv.N().layout.textColor)>160?\\"dark\\":\\"light\\"}Fv(){return this.zv.N().layout.attributionLogo}Hv(){const t=new URL(location.href);return t.hostname?\\"&utm_source=\\"+t.hostname+t.pathname:\\"\\"}Lv(){this.Nv()&&(this.Ov(),this.vn=this.Fv(),this.vn&&(this.Bv=this.Wv(),this.Vv=document.createElement(\\"style\\"),this.Vv.innerText=\\"a#tv-attr-logo{--fill:#131722;--stroke:#fff;position:absolute;left:10px;bottom:10px;height:19px;width:35px;margin:0;padding:0;border:0;z-index:3;}a#tv-attr-logo[data-dark]{--fill:#D1D4DC;--stroke:#131722;}\\",this.Ev=document.createElement(\\"a\\"),this.Ev.href=`https://www.tradingview.com/?utm_medium=lwc-link&utm_campaign=lwc-chart${this.Hv()}`,this.Ev.title=\\"Charting by TradingView\\",this.Ev.id=\\"tv-attr-logo\\",this.Ev.target=\\"_blank\\",this.Ev.innerHTML=\'<svg xmlns=\\"http://www.w3.org/2000/svg\\" width=\\"35\\" height=\\"19\\" fill=\\"none\\"><g fill-rule=\\"evenodd\\" clip-path=\\"url(#a)\\" clip-rule=\\"evenodd\\"><path fill=\\"var(--stroke)\\" d=\\"M2 0H0v10h6v9h21.4l.5-1.3 6-15 1-2.7H23.7l-.5 1.3-.2.6a5 5 0 0 0-7-.9V0H2Zm20 17h4l5.2-13 .8-2h-7l-1 2.5-.2.5-1.5 3.8-.3.7V17Zm-.8-10a3 3 0 0 0 .7-2.7A3 3 0 1 0 16.8 7h4.4ZM14 7V2H2v6h6v9h4V7h2Z\\"/><path fill=\\"var(--fill)\\" d=\\"M14 2H2v6h6v9h6V2Zm12 15h-7l6-15h7l-6 15Zm-7-9a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z\\"/></g><defs><clipPath id=\\"a\\"><path fill=\\"var(--stroke)\\" d=\\"M0 0h35v19H0z\\"/></clipPath></defs></svg>\',this.Ev.toggleAttribute(\\"data-dark\\",\\"dark\\"===this.Bv),this.Av.appendChild(this.Vv),this.Av.appendChild(this.Ev)))}}function Rn(t,i){const n=a(t.ownerDocument).createElement(\\"canvas\\");t.appendChild(n);const s=new on(n,(e={options:{allowResizeObserver:!0},transform:(t,i)=>({width:Math.max(t.width,i.width),height:Math.max(t.height,i.height)})}).transform,e.options);var e;return s.resizeCanvasElement(i),s}function Dn(t){t.width=1,t.height=1,t.getContext(\\"2d\\")?.clearRect(0,0,1,1)}function In(t,i,n,s){t.Uh&&t.Uh(i,n,s)}function En(t,i,n,s){t.st(i,n,s)}function Vn(t,i,n,s){const e=t(n,s);for(const t of e){const n=t.Tt(s);null!==n&&i(n)}}function Bn(t,i){return n=>{if(!function(t){return void 0!==t.Ft}(n))return[];return(n.Ft()?.ol()??\\"\\")!==i?[]:n.Ya?.(t)??[]}}function An(t,i,n,s){if(!t.length)return;let e=0;const r=t[0].$t(s,!0);let h=1===i?n/2-(t[0].Hi()-r/2):t[0].Hi()-r/2-n/2;h=Math.max(0,h);for(let r=1;r<t.length;r++){const a=t[r],l=t[r-1],o=l.$t(s,!1),_=a.Hi(),u=l.Hi();if(1===i?_>u-o:_<u+o){const s=u-o*i;a.Ui(s);const r=s-i*o/2;if((1===i?r<0:r>n)&&h>0){const s=1===i?-1-r:r-n,a=Math.min(s,h);for(let n=e;n<t.length;n++)t[n].Ui(t[n].Hi()+i*a);h-=a}}else e=r,h=1===i?u-o-_:_-(u+o)}}class zn{constructor(t,i,n,s){this.Ki=null,this.Uv=null,this.$v=!1,this.jv=new it(200),this.qv=null,this.Yv=0,this.Kv=!1,this.Zv=()=>{this.Kv||this.yt.Gv().Qt().dr()},this.Xv=()=>{this.Kv||this.yt.Gv().Qt().dr()},this.yt=t,this.yn=i,this.Co=i.layout,this.hd=n,this.Jv=\\"left\\"===s,this.Qv=Bn(\\"normal\\",s),this.tm=Bn(\\"top\\",s),this.im=Bn(\\"bottom\\",s),this.Jp=document.createElement(\\"div\\"),this.Jp.style.height=\\"100%\\",this.Jp.style.overflow=\\"hidden\\",this.Jp.style.width=\\"25px\\",this.Jp.style.left=\\"0\\",this.Jp.style.position=\\"relative\\",this.nm=Rn(this.Jp,hn({width:16,height:16})),this.nm.subscribeSuggestedBitmapSizeChanged(this.Zv);const e=this.nm.canvasElement;e.style.position=\\"absolute\\",e.style.zIndex=\\"1\\",e.style.left=\\"0\\",e.style.top=\\"0\\",this.sm=Rn(this.Jp,hn({width:16,height:16})),this.sm.subscribeSuggestedBitmapSizeChanged(this.Xv);const r=this.sm.canvasElement;r.style.position=\\"absolute\\",r.style.zIndex=\\"2\\",r.style.left=\\"0\\",r.style.top=\\"0\\";const h={kp:this.ov.bind(this),yp:this.ov.bind(this),mp:this._v.bind(this),pp:this._v.bind(this),Tp:this.rm.bind(this),bp:this.uv.bind(this),gp:this.uv.bind(this),ip:this.hm.bind(this),Xf:this.hm.bind(this),lp:this.am.bind(this),Lp:this.lv.bind(this)};this.$p=new wn(this.sm.canvasElement,h,{dp:()=>!this.yn.handleScroll.vertTouchDrag,fp:()=>!0})}m(){this.$p.m(),this.sm.unsubscribeSuggestedBitmapSizeChanged(this.Xv),Dn(this.sm.canvasElement),this.sm.dispose(),this.nm.unsubscribeSuggestedBitmapSizeChanged(this.Zv),Dn(this.nm.canvasElement),this.nm.dispose(),null!==this.Ki&&this.Ki.r_().u(this),this.Ki=null}iv(){return this.Jp}P(){return this.Co.fontSize}lm(){const t=this.hd.N();return this.qv!==t.k&&(this.jv.Os(),this.qv=t.k),t}om(){if(null===this.Ki)return 0;let t=0;const i=this.lm(),n=a(this.nm.canvasElement.getContext(\\"2d\\",{colorSpace:this.yt.Gv().N().layout.colorSpace}));n.save();const s=this.Ki.El();n.font=this._m(),s.length>0&&(t=Math.max(this.jv.Ii(n,s[0].Jl),this.jv.Ii(n,s[s.length-1].Jl)));const e=this.um();for(let i=e.length;i--;){const s=this.jv.Ii(n,e[i].ri());s>t&&(t=s)}const r=this.Ki.zt();if(null!==r&&null!==this.Uv&&(2!==(h=this.yn.crosshair).mode&&h.horzLine.visible&&h.horzLine.labelVisible)){const i=this.Ki.Tn(1,r),s=this.Ki.Tn(this.Uv.height-2,r);t=Math.max(t,this.jv.Ii(n,this.Ki.Ji(Math.floor(Math.min(i,s))+.11111111111111,r)),this.jv.Ii(n,this.Ki.Ji(Math.ceil(Math.max(i,s))-.11111111111111,r)))}var h;n.restore();const l=t||34;return vn(Math.ceil(i.S+i.C+i.V+i.B+5+l))}dm(t){null!==this.Uv&&an(this.Uv,t)||(this.Uv=t,this.Kv=!0,this.nm.resizeCanvasElement(t),this.sm.resizeCanvasElement(t),this.Kv=!1,this.Jp.style.width=`${t.width}px`,this.Jp.style.height=`${t.height}px`)}fm(){return a(this.Uv).width}un(t){this.Ki!==t&&(null!==this.Ki&&this.Ki.r_().u(this),this.Ki=t,t.r_().i(this.do.bind(this),this))}Ft(){return this.Ki}Os(){const t=this.yt.cv();this.yt.Gv().Qt().Q_(t,a(this.Ft()))}pm(t){if(null===this.Uv)return;const i={colorSpace:this.yt.Gv().N().layout.colorSpace};if(1!==t){this.vm(),this.nm.applySuggestedBitmapSize();const t=cn(this.nm,i);null!==t&&(t.useBitmapCoordinateSpace((t=>{this.wm(t),this.gm(t)})),this.yt.Mm(t,this.im),this.bm(t),this.yt.Mm(t,this.Qv),this.xm(t))}this.sm.applySuggestedBitmapSize();const n=cn(this.sm,i);null!==n&&(n.useBitmapCoordinateSpace((({context:t,bitmapSize:i})=>{t.clearRect(0,0,i.width,i.height)})),this.Sm(n),this.yt.Mm(n,this.tm))}sv(){return this.nm.bitmapSize}ev(t,i,n,s){const e=this.sv();if(e.width>0&&e.height>0&&(t.drawImage(this.nm.canvasElement,i,n),s)){const s=this.sm.canvasElement;t.drawImage(s,i,n)}}Pt(){this.Ki?.El()}ov(t){if(null===this.Ki||this.Ki.Gi()||!this.yn.handleScale.axisPressedMouseMove.price)return;const i=this.yt.Gv().Qt(),n=this.yt.cv();this.$v=!0,i.q_(n,this.Ki,t.localY)}_v(t){if(null===this.Ki||!this.yn.handleScale.axisPressedMouseMove.price)return;const i=this.yt.Gv().Qt(),n=this.yt.cv(),s=this.Ki;i.Y_(n,s,t.localY)}rm(){if(null===this.Ki||!this.yn.handleScale.axisPressedMouseMove.price)return;const t=this.yt.Gv().Qt(),i=this.yt.cv(),n=this.Ki;this.$v&&(this.$v=!1,t.K_(i,n))}uv(t){if(null===this.Ki||!this.yn.handleScale.axisPressedMouseMove.price)return;const i=this.yt.Gv().Qt(),n=this.yt.cv();this.$v=!1,i.K_(n,this.Ki)}hm(t){this.yn.handleScale.axisDoubleClickReset.price&&this.Os()}am(t){if(null===this.Ki)return;!this.yt.Gv().Qt().N().handleScale.axisPressedMouseMove.price||this.Ki.He()||this.Ki.Bo()||this.Cm(1)}lv(t){this.Cm(0)}um(){const t=[],i=null===this.Ki?void 0:this.Ki;return(n=>{for(let s=0;s<n.length;++s){const e=n[s].qn(this.yt.cv(),i);for(let i=0;i<e.length;i++)t.push(e[i])}})(this.yt.cv().Dt()),t}wm({context:t,bitmapSize:i}){const{width:n,height:s}=i,e=this.yt.cv().Qt(),r=e.$(),h=e.Kd();r===h?V(t,0,0,n,s,r):z(t,0,0,n,s,r,h)}gm({context:t,bitmapSize:i,horizontalPixelRatio:n}){if(null===this.Uv||null===this.Ki||!this.Ki.N().borderVisible)return;t.fillStyle=this.Ki.N().borderColor;const s=Math.max(1,Math.floor(this.lm().S*n));let e;e=this.Jv?i.width-s:0,t.fillRect(e,0,s,i.height)}bm(t){if(null===this.Uv||null===this.Ki)return;const i=this.Ki.El(),n=this.Ki.N(),s=this.lm(),e=this.Jv?this.Uv.width-s.C:0;n.borderVisible&&n.ticksVisible&&t.useBitmapCoordinateSpace((({context:t,horizontalPixelRatio:r,verticalPixelRatio:h})=>{t.fillStyle=n.borderColor;const a=Math.max(1,Math.floor(h)),l=Math.floor(.5*h),o=Math.round(s.C*r);t.beginPath();for(const n of i)t.rect(Math.floor(e*r),Math.round(n.kl*h)-l,o,a);t.fill()})),t.useMediaCoordinateSpace((({context:t})=>{t.font=this._m(),t.fillStyle=n.textColor??this.Co.textColor,t.textAlign=this.Jv?\\"right\\":\\"left\\",t.textBaseline=\\"middle\\";const r=this.Jv?Math.round(e-s.V):Math.round(e+s.C+s.V),h=i.map((i=>this.jv.Di(t,i.Jl)));for(let n=i.length;n--;){const s=i[n];t.fillText(s.Jl,r,s.kl+h[n])}}))}vm(){if(null===this.Uv||null===this.Ki)return;let t=this.Uv.height/2;const i=[],n=this.Ki.Dt().slice(),s=this.yt.cv(),e=this.lm();this.Ki===s.Gs()&&this.yt.cv().Dt().forEach((t=>{s.Zs(t)&&n.push(t)}));const r=this.Ki.xl()[0],h=this.Ki;n.forEach((n=>{const e=n.qn(s,h);e.forEach((t=>{t.$i()&&null===t.Wi()&&(t.Ui(null),i.push(t))})),r===n&&e.length>0&&(t=e[0].Bi())}));this.Ki.N().alignLabels&&this.ym(i,e,t)}ym(t,i,n){if(null===this.Uv)return;const s=t.filter((t=>t.Bi()<=n)),e=t.filter((t=>t.Bi()>n));s.sort(((t,i)=>i.Bi()-t.Bi())),s.length&&e.length&&e.push(s[0]),e.sort(((t,i)=>t.Bi()-i.Bi()));for(const n of t){const t=Math.floor(n.$t(i)/2),s=n.Bi();s>-t&&s<t&&n.Ui(t),s>this.Uv.height-t&&s<this.Uv.height+t&&n.Ui(this.Uv.height-t)}An(s,1,this.Uv.height,i),An(e,-1,this.Uv.height,i)}xm(t){if(null===this.Uv)return;const i=this.um(),n=this.lm(),s=this.Jv?\\"right\\":\\"left\\";i.forEach((i=>{if(i.ji()){i.Tt(a(this.Ki)).st(t,n,this.jv,s)}}))}Sm(t){if(null===this.Uv||null===this.Ki)return;const i=this.yt.Gv().Qt(),n=[],s=this.yt.cv(),e=i.gd().qn(s,this.Ki);e.length&&n.push(e);const r=this.lm(),h=this.Jv?\\"right\\":\\"left\\";n.forEach((i=>{i.forEach((i=>{i.Tt(a(this.Ki)).st(t,r,this.jv,h)}))}))}Cm(t){this.Jp.style.cursor=1===t?\\"ns-resize\\":\\"default\\"}do(){const t=this.om();this.Yv<t&&this.yt.Gv().Qt().Ca(),this.Yv=t}_m(){return g(this.Co.fontSize,this.Co.fontFamily)}}function Ln(t,i){return t.ja?.(i)??[]}function On(t,i){return t.jn?.(i)??[]}function Nn(t,i){return t.cn?.(i)??[]}function Fn(t,i){return t.Ha?.(i)??[]}class Wn{constructor(t,i){this.Uv=hn({width:0,height:0}),this.Pm=null,this.km=null,this.Tm=null,this.Rm=null,this.Dm=!1,this.Im=new o,this.Em=new o,this.Vm=0,this.Bm=!1,this.Am=null,this.zm=!1,this.Lm=null,this.Om=null,this.Kv=!1,this.Zv=()=>{this.Kv||null===this.Nm||this.sn().dr()},this.Xv=()=>{this.Kv||null===this.Nm||this.sn().dr()},this.zv=t,this.Nm=i,this.Nm.su().i(this.Fm.bind(this),this,!0),this.Wm=document.createElement(\\"td\\"),this.Wm.style.padding=\\"0\\",this.Wm.style.position=\\"relative\\";const n=document.createElement(\\"div\\");n.style.width=\\"100%\\",n.style.height=\\"100%\\",n.style.position=\\"relative\\",n.style.overflow=\\"hidden\\",this.Hm=document.createElement(\\"td\\"),this.Hm.style.padding=\\"0\\",this.Um=document.createElement(\\"td\\"),this.Um.style.padding=\\"0\\",this.Wm.appendChild(n),this.nm=Rn(n,hn({width:16,height:16})),this.nm.subscribeSuggestedBitmapSizeChanged(this.Zv);const s=this.nm.canvasElement;s.style.position=\\"absolute\\",s.style.zIndex=\\"1\\",s.style.left=\\"0\\",s.style.top=\\"0\\",this.sm=Rn(n,hn({width:16,height:16})),this.sm.subscribeSuggestedBitmapSizeChanged(this.Xv);const e=this.sm.canvasElement;e.style.position=\\"absolute\\",e.style.zIndex=\\"2\\",e.style.left=\\"0\\",e.style.top=\\"0\\",this.Xp=document.createElement(\\"tr\\"),this.Xp.appendChild(this.Hm),this.Xp.appendChild(this.Wm),this.Xp.appendChild(this.Um),this.$m(),this.$p=new wn(this.sm.canvasElement,this,{dp:()=>null===this.Am&&!this.zv.N().handleScroll.vertTouchDrag,fp:()=>null===this.Am&&!this.zv.N().handleScroll.horzTouchDrag})}m(){null!==this.Pm&&this.Pm.m(),null!==this.km&&this.km.m(),this.Tm=null,this.sm.unsubscribeSuggestedBitmapSizeChanged(this.Xv),Dn(this.sm.canvasElement),this.sm.dispose(),this.nm.unsubscribeSuggestedBitmapSizeChanged(this.Zv),Dn(this.nm.canvasElement),this.nm.dispose(),null!==this.Nm&&(this.Nm.su().u(this),this.Nm.m()),this.$p.m()}cv(){return a(this.Nm)}jm(t){null!==this.Nm&&this.Nm.su().u(this),this.Nm=t,null!==this.Nm&&this.Nm.su().i(Wn.prototype.Fm.bind(this),this,!0),this.$m(),this.zv.Zp().indexOf(this)===this.zv.Zp().length-1?(this.Tm=this.Tm??new Tn(this.Wm,this.zv),this.Tm.Pt()):(this.Tm?.Ov(),this.Tm=null)}Gv(){return this.zv}iv(){return this.Xp}$m(){if(null!==this.Nm&&(this.qm(),0!==this.sn().Jn().length)){if(null!==this.Pm){const t=this.Nm.U_();this.Pm.un(a(t))}if(null!==this.km){const t=this.Nm.j_();this.km.un(a(t))}}}Ym(){null!==this.Pm&&this.Pm.Pt(),null!==this.km&&this.km.Pt()}B_(){return null!==this.Nm?this.Nm.B_():0}A_(t){this.Nm&&this.Nm.A_(t)}lp(t){if(!this.Nm)return;this.Km();const i=t.localX,n=t.localY;this.Zm(i,n,t)}kp(t){this.Km(),this.Gm(),this.Zm(t.localX,t.localY,t)}op(t){if(!this.Nm)return;this.Km();const i=t.localX,n=t.localY;this.Zm(i,n,t)}xp(t){null!==this.Nm&&(this.Km(),this.Xm(t))}ip(t){null!==this.Nm&&this.Jm(this.Em,t)}Xf(t){this.ip(t)}mp(t){this.Km(),this.Qm(t),this.Zm(t.localX,t.localY,t)}bp(t){null!==this.Nm&&(this.Km(),this.Bm=!1,this.tw(t))}Mp(t){null!==this.Nm&&this.Xm(t)}Op(t){if(this.Bm=!0,null===this.Am){const i={x:t.localX,y:t.localY};this.iw(i,i,t)}}Lp(t){null!==this.Nm&&(this.Km(),this.Nm.Qt().vd(null),this.nw())}sw(){return this.Im}ew(){return this.Em}Ip(){this.Vm=1,this.sn().cs()}Ep(t,i){if(!this.zv.N().handleScale.pinch)return;const n=5*(i-this.Vm);this.Vm=i,this.sn().Td(t._t,n)}yp(t){this.Bm=!1,this.zm=null!==this.Am,this.Gm();const i=this.sn().gd();null!==this.Am&&i.It()&&(this.Lm={x:i.ni(),y:i.si()},this.Am={x:t.localX,y:t.localY})}pp(t){if(null===this.Nm)return;const i=t.localX,n=t.localY;if(null===this.Am)this.Qm(t);else{this.zm=!1;const s=a(this.Lm),e=s.x+(i-this.Am.x),r=s.y+(n-this.Am.y);this.Zm(e,r,t)}}gp(t){0===this.Gv().N().trackingMode.exitMode&&(this.zm=!0),this.rw(),this.tw(t)}Qs(t,i){const n=this.Nm;return null===n?null:Pi(n,t,i)}hw(t,i){a(\\"left\\"===i?this.Pm:this.km).dm(hn({width:t,height:this.Uv.height}))}nv(){return this.Uv}dm(t){an(this.Uv,t)||(this.Uv=t,this.Kv=!0,this.nm.resizeCanvasElement(t),this.sm.resizeCanvasElement(t),this.Kv=!1,this.Wm.style.width=t.width+\\"px\\",this.Wm.style.height=t.height+\\"px\\")}aw(){const t=a(this.Nm);t.H_(t.U_()),t.H_(t.j_());for(const i of t.xl())if(t.Zs(i)){const n=i.Ft();null!==n&&t.H_(n),i.Nn()}for(const i of t.ru())i.Nn()}sv(){return this.nm.bitmapSize}ev(t,i,n,s){const e=this.sv();if(e.width>0&&e.height>0&&(t.drawImage(this.nm.canvasElement,i,n),s)){const s=this.sm.canvasElement;null!==t&&t.drawImage(s,i,n)}}pm(t){if(0===t)return;if(null===this.Nm)return;t>1&&this.aw(),null!==this.Pm&&this.Pm.pm(t),null!==this.km&&this.km.pm(t);const i={colorSpace:this.zv.N().layout.colorSpace};if(1!==t){this.nm.applySuggestedBitmapSize();const t=cn(this.nm,i);null!==t&&(t.useBitmapCoordinateSpace((t=>{this.wm(t)})),this.Nm&&(this.lw(t,Ln),this.ow(t),this.lw(t,On),this.lw(t,Nn)))}this.sm.applySuggestedBitmapSize();const n=cn(this.sm,i);null!==n&&(n.useBitmapCoordinateSpace((({context:t,bitmapSize:i})=>{t.clearRect(0,0,i.width,i.height)})),this._w(n),this.lw(n,Fn),this.lw(n,Nn))}uw(){return this.Pm}cw(){return this.km}Mm(t,i){this.lw(t,i)}Fm(){null!==this.Nm&&this.Nm.su().u(this),this.Nm=null}Xm(t){this.Jm(this.Im,t)}Jm(t,i){const n=i.localX,s=i.localY;t.v()&&t.p(this.sn().Bt().wc(n),{x:n,y:s},i)}wm({context:t,bitmapSize:i}){const{width:n,height:s}=i,e=this.sn(),r=e.$(),h=e.Kd();r===h?V(t,0,0,n,s,h):z(t,0,0,n,s,r,h)}ow(t){const i=a(this.Nm),n=i.eu().pr().Tt(i);null!==n&&n.st(t,!1)}_w(t){this.dw(t,On,En,this.sn().gd())}lw(t,i){const n=a(this.Nm),s=n.Dt(),e=n.ru();for(const n of e)this.dw(t,i,In,n);for(const n of s)this.dw(t,i,In,n);for(const n of e)this.dw(t,i,En,n);for(const n of s)this.dw(t,i,En,n)}dw(t,i,n,s){const e=a(this.Nm),r=e.Qt().pd(),h=null!==r&&r.hu===s,l=null!==r&&h&&void 0!==r.au?r.au.ie:void 0;Vn(i,(i=>n(i,t,h,l)),s,e)}qm(){if(null===this.Nm)return;const t=this.zv,i=this.Nm.U_().N().visible,n=this.Nm.j_().N().visible;i||null===this.Pm||(this.Hm.removeChild(this.Pm.iv()),this.Pm.m(),this.Pm=null),n||null===this.km||(this.Um.removeChild(this.km.iv()),this.km.m(),this.km=null);const s=t.Qt().Nd();i&&null===this.Pm&&(this.Pm=new zn(this,t.N(),s,\\"left\\"),this.Hm.appendChild(this.Pm.iv())),n&&null===this.km&&(this.km=new zn(this,t.N(),s,\\"right\\"),this.Um.appendChild(this.km.iv()))}fw(t){return t.Np&&this.Bm||null!==this.Am}Zm(t,i,n){t=Math.max(0,Math.min(t,this.Uv.width-1)),i=Math.max(0,Math.min(i,this.Uv.height-1)),this.sn().Ad(t,i,n,a(this.Nm))}nw(){this.sn().Ld()}rw(){this.zm&&(this.Am=null,this.nw())}iw(t,i,n){this.Am=t,this.zm=!1,this.Zm(i.x,i.y,n);const s=this.sn().gd();this.Lm={x:s.ni(),y:s.si()}}sn(){return this.zv.Qt()}tw(t){if(!this.Dm)return;const i=this.sn(),n=this.cv();if(i.X_(n,n.kn()),this.Rm=null,this.Dm=!1,i.Ed(),null!==this.Om){const t=performance.now(),n=i.Bt();this.Om.fe(n.Cc(),t),this.Om.Bc(t)||i.ps(this.Om)}}Km(){this.Am=null}Gm(){if(!this.Nm)return;if(this.sn().cs(),document.activeElement!==document.body&&document.activeElement!==document.documentElement)a(document.activeElement).blur();else{const t=document.getSelection();null!==t&&t.removeAllRanges()}!this.Nm.kn().Gi()&&this.sn().Bt().Gi()}Qm(t){if(null===this.Nm)return;const i=this.sn(),n=i.Bt();if(n.Gi())return;const s=this.zv.N(),e=s.handleScroll,r=s.kineticScroll;if((!e.pressedMouseMove||t.Np)&&(!e.horzTouchDrag&&!e.vertTouchDrag||!t.Np))return;const h=this.Nm.kn(),a=performance.now();if(null!==this.Rm||this.fw(t)||(this.Rm={x:t.clientX,y:t.clientY,cf:a,pw:t.localX,mw:t.localY}),null!==this.Rm&&!this.Dm&&(this.Rm.x!==t.clientX||this.Rm.y!==t.clientY)){if(t.Np&&r.touch||!t.Np&&r.mouse){const t=n.ul();this.Om=new kn(.2/t,7/t,.997,15/t),this.Om.Dv(n.Cc(),this.Rm.cf)}else this.Om=null;h.Gi()||i.Z_(this.Nm,h,t.localY),i.Dd(t.localX),this.Dm=!0}this.Dm&&(h.Gi()||i.G_(this.Nm,h,t.localY),i.Id(t.localX),null!==this.Om&&this.Om.Dv(n.Cc(),a))}}class Hn{constructor(t,i,n,s,e){this.St=!0,this.Uv=hn({width:0,height:0}),this.Zv=()=>this.pm(3),this.Jv=\\"left\\"===t,this.hd=n.Nd,this.yn=i,this.ww=s,this.gw=e,this.Jp=document.createElement(\\"div\\"),this.Jp.style.width=\\"25px\\",this.Jp.style.height=\\"100%\\",this.Jp.style.overflow=\\"hidden\\",this.nm=Rn(this.Jp,hn({width:16,height:16})),this.nm.subscribeSuggestedBitmapSizeChanged(this.Zv)}m(){this.nm.unsubscribeSuggestedBitmapSizeChanged(this.Zv),Dn(this.nm.canvasElement),this.nm.dispose()}iv(){return this.Jp}nv(){return this.Uv}dm(t){an(this.Uv,t)||(this.Uv=t,this.nm.resizeCanvasElement(t),this.Jp.style.width=`${t.width}px`,this.Jp.style.height=`${t.height}px`,this.St=!0)}pm(t){if(t<3&&!this.St)return;if(0===this.Uv.width||0===this.Uv.height)return;this.St=!1,this.nm.applySuggestedBitmapSize();const i=cn(this.nm,{colorSpace:this.yn.layout.colorSpace});null!==i&&i.useBitmapCoordinateSpace((t=>{this.wm(t),this.gm(t)}))}sv(){return this.nm.bitmapSize}ev(t,i,n){const s=this.sv();s.width>0&&s.height>0&&t.drawImage(this.nm.canvasElement,i,n)}gm({context:t,bitmapSize:i,horizontalPixelRatio:n,verticalPixelRatio:s}){if(!this.ww())return;t.fillStyle=this.yn.timeScale.borderColor;const e=Math.floor(this.hd.N().S*n),r=Math.floor(this.hd.N().S*s),h=this.Jv?i.width-e:0;t.fillRect(h,0,e,r)}wm({context:t,bitmapSize:i}){V(t,0,0,i.width,i.height,this.gw())}}function Un(t){return i=>i.Ka?.(t)??[]}const $n=Un(\\"normal\\"),jn=Un(\\"top\\"),qn=Un(\\"bottom\\");class Yn{constructor(t,i){this.Mw=null,this.bw=null,this.M=null,this.xw=!1,this.Uv=hn({width:0,height:0}),this.Sw=new o,this.jv=new it(5),this.Kv=!1,this.Zv=()=>{this.Kv||this.zv.Qt().dr()},this.Xv=()=>{this.Kv||this.zv.Qt().dr()},this.zv=t,this.cu=i,this.yn=t.N().layout,this.Ev=document.createElement(\\"tr\\"),this.Cw=document.createElement(\\"td\\"),this.Cw.style.padding=\\"0\\",this.yw=document.createElement(\\"td\\"),this.yw.style.padding=\\"0\\",this.Jp=document.createElement(\\"td\\"),this.Jp.style.height=\\"25px\\",this.Jp.style.padding=\\"0\\",this.Pw=document.createElement(\\"div\\"),this.Pw.style.width=\\"100%\\",this.Pw.style.height=\\"100%\\",this.Pw.style.position=\\"relative\\",this.Pw.style.overflow=\\"hidden\\",this.Jp.appendChild(this.Pw),this.nm=Rn(this.Pw,hn({width:16,height:16})),this.nm.subscribeSuggestedBitmapSizeChanged(this.Zv);const n=this.nm.canvasElement;n.style.position=\\"absolute\\",n.style.zIndex=\\"1\\",n.style.left=\\"0\\",n.style.top=\\"0\\",this.sm=Rn(this.Pw,hn({width:16,height:16})),this.sm.subscribeSuggestedBitmapSizeChanged(this.Xv);const s=this.sm.canvasElement;s.style.position=\\"absolute\\",s.style.zIndex=\\"2\\",s.style.left=\\"0\\",s.style.top=\\"0\\",this.Ev.appendChild(this.Cw),this.Ev.appendChild(this.Jp),this.Ev.appendChild(this.yw),this.kw(),this.zv.Qt().V_().i(this.kw.bind(this),this),this.$p=new wn(this.sm.canvasElement,this,{dp:()=>!0,fp:()=>!this.zv.N().handleScroll.horzTouchDrag})}m(){this.$p.m(),null!==this.Mw&&this.Mw.m(),null!==this.bw&&this.bw.m(),this.sm.unsubscribeSuggestedBitmapSizeChanged(this.Xv),Dn(this.sm.canvasElement),this.sm.dispose(),this.nm.unsubscribeSuggestedBitmapSizeChanged(this.Zv),Dn(this.nm.canvasElement),this.nm.dispose()}iv(){return this.Ev}Tw(){return this.Mw}Rw(){return this.bw}kp(t){if(this.xw)return;this.xw=!0;const i=this.zv.Qt();!i.Bt().Gi()&&this.zv.N().handleScale.axisPressedMouseMove.time&&i.kd(t.localX)}yp(t){this.kp(t)}Tp(){const t=this.zv.Qt();!t.Bt().Gi()&&this.xw&&(this.xw=!1,this.zv.N().handleScale.axisPressedMouseMove.time&&t.Bd())}mp(t){const i=this.zv.Qt();!i.Bt().Gi()&&this.zv.N().handleScale.axisPressedMouseMove.time&&i.Vd(t.localX)}pp(t){this.mp(t)}bp(){this.xw=!1;const t=this.zv.Qt();t.Bt().Gi()&&!this.zv.N().handleScale.axisPressedMouseMove.time||t.Bd()}gp(){this.bp()}ip(){this.zv.N().handleScale.axisDoubleClickReset.time&&this.zv.Qt().ws()}Xf(){this.ip()}lp(){this.zv.Qt().N().handleScale.axisPressedMouseMove.time&&this.Cm(1)}Lp(){this.Cm(0)}nv(){return this.Uv}Dw(){return this.Sw}Iw(t,i,n){an(this.Uv,t)||(this.Uv=t,this.Kv=!0,this.nm.resizeCanvasElement(t),this.sm.resizeCanvasElement(t),this.Kv=!1,this.Jp.style.width=`${t.width}px`,this.Jp.style.height=`${t.height}px`,this.Sw.p(t)),null!==this.Mw&&this.Mw.dm(hn({width:i,height:t.height})),null!==this.bw&&this.bw.dm(hn({width:n,height:t.height}))}Ew(){const t=this.Vw();return Math.ceil(t.S+t.C+t.P+t.A+t.I+t.Bw)}Pt(){this.zv.Qt().Bt().El()}sv(){return this.nm.bitmapSize}ev(t,i,n,s){const e=this.sv();if(e.width>0&&e.height>0&&(t.drawImage(this.nm.canvasElement,i,n),s)){const s=this.sm.canvasElement;t.drawImage(s,i,n)}}pm(t){if(0===t)return;const i={colorSpace:this.yn.colorSpace};if(1!==t){this.nm.applySuggestedBitmapSize();const n=cn(this.nm,i);null!==n&&(n.useBitmapCoordinateSpace((t=>{this.wm(t),this.gm(t),this.Aw(n,qn)})),this.bm(n),this.Aw(n,$n)),null!==this.Mw&&this.Mw.pm(t),null!==this.bw&&this.bw.pm(t)}this.sm.applySuggestedBitmapSize();const n=cn(this.sm,i);null!==n&&(n.useBitmapCoordinateSpace((({context:t,bitmapSize:i})=>{t.clearRect(0,0,i.width,i.height)})),this.zw([...this.zv.Qt().Jn(),this.zv.Qt().gd()],n),this.Aw(n,jn))}Aw(t,i){const n=this.zv.Qt().Jn();for(const s of n)Vn(i,(i=>In(i,t,!1,void 0)),s,void 0);for(const s of n)Vn(i,(i=>En(i,t,!1,void 0)),s,void 0)}wm({context:t,bitmapSize:i}){V(t,0,0,i.width,i.height,this.zv.Qt().Kd())}gm({context:t,bitmapSize:i,verticalPixelRatio:n}){if(this.zv.N().timeScale.borderVisible){t.fillStyle=this.Lw();const s=Math.max(1,Math.floor(this.Vw().S*n));t.fillRect(0,0,i.width,s)}}bm(t){const i=this.zv.Qt().Bt(),n=i.El();if(!n||0===n.length)return;const s=this.cu.maxTickMarkWeight(n),e=this.Vw(),r=i.N();r.borderVisible&&r.ticksVisible&&t.useBitmapCoordinateSpace((({context:t,horizontalPixelRatio:i,verticalPixelRatio:s})=>{t.strokeStyle=this.Lw(),t.fillStyle=this.Lw();const r=Math.max(1,Math.floor(i)),h=Math.floor(.5*i);t.beginPath();const a=Math.round(e.C*s);for(let s=n.length;s--;){const e=Math.round(n[s].coord*i);t.rect(e-h,0,r,a)}t.fill()})),t.useMediaCoordinateSpace((({context:t})=>{const i=e.S+e.C+e.A+e.P/2;t.textAlign=\\"center\\",t.textBaseline=\\"middle\\",t.fillStyle=this.H(),t.font=this._m();for(const e of n)if(e.weight<s){const n=e.needAlignCoordinate?this.Ow(t,e.coord,e.label):e.coord;t.fillText(e.label,n,i)}this.zv.N().timeScale.allowBoldLabels&&(t.font=this.Nw());for(const e of n)if(e.weight>=s){const n=e.needAlignCoordinate?this.Ow(t,e.coord,e.label):e.coord;t.fillText(e.label,n,i)}}))}Ow(t,i,n){const s=this.jv.Ii(t,n),e=s/2,r=Math.floor(i-e)+.5;return r<0?i+=Math.abs(0-r):r+s>this.Uv.width&&(i-=Math.abs(this.Uv.width-(r+s))),i}zw(t,i){const n=this.Vw();for(const s of t)for(const t of s.dn())t.Tt().st(i,n)}Lw(){return this.zv.N().timeScale.borderColor}H(){return this.yn.textColor}F(){return this.yn.fontSize}_m(){return g(this.F(),this.yn.fontFamily)}Nw(){return g(this.F(),this.yn.fontFamily,\\"bold\\")}Vw(){null===this.M&&(this.M={S:1,L:NaN,A:NaN,I:NaN,tn:NaN,C:5,P:NaN,k:\\"\\",Qi:new it,Bw:0});const t=this.M,i=this._m();if(t.k!==i){const n=this.F();t.P=n,t.k=i,t.A=3*n/12,t.I=3*n/12,t.tn=9*n/12,t.L=0,t.Bw=4*n/12,t.Qi.Os()}return this.M}Cm(t){this.Jp.style.cursor=1===t?\\"ew-resize\\":\\"default\\"}kw(){const t=this.zv.Qt(),i=t.N();i.leftPriceScale.visible||null===this.Mw||(this.Cw.removeChild(this.Mw.iv()),this.Mw.m(),this.Mw=null),i.rightPriceScale.visible||null===this.bw||(this.yw.removeChild(this.bw.iv()),this.bw.m(),this.bw=null);const n={Nd:this.zv.Qt().Nd()},s=()=>i.leftPriceScale.borderVisible&&t.Bt().N().borderVisible,e=()=>t.Kd();i.leftPriceScale.visible&&null===this.Mw&&(this.Mw=new Hn(\\"left\\",i,n,s,e),this.Cw.appendChild(this.Mw.iv())),i.rightPriceScale.visible&&null===this.bw&&(this.bw=new Hn(\\"right\\",i,n,s,e),this.yw.appendChild(this.bw.iv()))}}const Kn=!!dn&&!!navigator.userAgentData&&navigator.userAgentData.brands.some((t=>t.brand.includes(\\"Chromium\\")))&&!!dn&&(navigator?.userAgentData?.platform?\\"Windows\\"===navigator.userAgentData.platform:navigator.userAgent.toLowerCase().indexOf(\\"win\\")>=0);class Zn{constructor(t,i,n){var s;this.Fw=[],this.Ww=[],this.Hw=0,this.eo=0,this.x_=0,this.Uw=0,this.$w=0,this.jw=null,this.qw=!1,this.Im=new o,this.Em=new o,this.sd=new o,this.Yw=null,this.Kw=null,this.Av=t,this.yn=i,this.cu=n,this.Ev=document.createElement(\\"div\\"),this.Ev.classList.add(\\"tv-lightweight-charts\\"),this.Ev.style.overflow=\\"hidden\\",this.Ev.style.direction=\\"ltr\\",this.Ev.style.width=\\"100%\\",this.Ev.style.height=\\"100%\\",(s=this.Ev).style.userSelect=\\"none\\",s.style.webkitUserSelect=\\"none\\",s.style.msUserSelect=\\"none\\",s.style.MozUserSelect=\\"none\\",s.style.webkitTapHighlightColor=\\"transparent\\",this.Zw=document.createElement(\\"table\\"),this.Zw.setAttribute(\\"cellspacing\\",\\"0\\"),this.Ev.appendChild(this.Zw),this.Gw=this.Xw.bind(this),Gn(this.yn)&&this.Jw(!0),this.sn=new Ni(this.rd.bind(this),this.yn,n),this.Qt().Md().i(this.Qw.bind(this),this),this.tg=new Yn(this,this.cu),this.Zw.appendChild(this.tg.iv());const e=i.autoSize&&this.ig();let r=this.yn.width,h=this.yn.height;if(e||0===r||0===h){const i=t.getBoundingClientRect();r=r||i.width,h=h||i.height}this.ng(r,h),this.sg(),t.appendChild(this.Ev),this.eg(),this.sn.Bt().Oc().i(this.sn.Ca.bind(this.sn),this),this.sn.V_().i(this.sn.Ca.bind(this.sn),this)}Qt(){return this.sn}N(){return this.yn}Zp(){return this.Fw}rg(){return this.tg}m(){this.Jw(!1),0!==this.Hw&&window.cancelAnimationFrame(this.Hw),this.sn.Md().u(this),this.sn.Bt().Oc().u(this),this.sn.V_().u(this),this.sn.m();for(const t of this.Fw)this.Zw.removeChild(t.iv()),t.sw().u(this),t.ew().u(this),t.m();this.Fw=[];for(const t of this.Ww)this.hg(t);this.Ww=[],a(this.tg).m(),null!==this.Ev.parentElement&&this.Ev.parentElement.removeChild(this.Ev),this.sd.m(),this.Im.m(),this.Em.m(),this.ag()}ng(t,i,n=!1){if(this.eo===i&&this.x_===t)return;const s=function(t){const i=Math.floor(t.width),n=Math.floor(t.height);return hn({width:i-i%2,height:n-n%2})}(hn({width:t,height:i}));this.eo=s.height,this.x_=s.width;const e=this.eo+\\"px\\",r=this.x_+\\"px\\";a(this.Ev).style.height=e,a(this.Ev).style.width=r,this.Zw.style.height=e,this.Zw.style.width=r,n?this.lg(Y.ys(),performance.now()):this.sn.Ca()}pm(t){void 0===t&&(t=Y.ys());for(let i=0;i<this.Fw.length;i++)this.Fw[i].pm(t._s(i).rs);this.yn.timeScale.visible&&this.tg.pm(t.ls())}cr(t){const i=Gn(this.yn);this.sn.cr(t);const n=Gn(this.yn);n!==i&&this.Jw(n),t.layout?.panes&&this.og(),this.eg(),this._g(t)}sw(){return this.Im}ew(){return this.Em}Md(){return this.sd}ug(t=!1){null!==this.jw&&(this.lg(this.jw,performance.now()),this.jw=null);const i=this.cg(null),n=document.createElement(\\"canvas\\");n.width=i.width,n.height=i.height;const s=a(n.getContext(\\"2d\\"));return this.cg(s,t),n}dg(t){if(\\"left\\"===t&&!this.fg())return 0;if(\\"right\\"===t&&!this.pg())return 0;if(0===this.Fw.length)return 0;return a(\\"left\\"===t?this.Fw[0].uw():this.Fw[0].cw()).fm()}vg(){return this.yn.autoSize&&null!==this.Yw}hv(){return this.Ev}mg(t){this.Kw=t,this.Kw?this.hv().style.setProperty(\\"cursor\\",t):this.hv().style.removeProperty(\\"cursor\\")}wg(){return this.Kw}gg(t){return h(this.Fw[t]).nv()}og(){this.Ww.forEach((t=>{t.Pt()}))}_g(t){(void 0!==t.autoSize||!this.Yw||void 0===t.width&&void 0===t.height)&&(t.autoSize&&!this.Yw&&this.ig(),!1===t.autoSize&&null!==this.Yw&&this.ag(),t.autoSize||void 0===t.width&&void 0===t.height||this.ng(t.width||this.x_,t.height||this.eo))}cg(t,i){let n=0,s=0;const e=this.Fw[0],r=(n,s)=>{let e=0;for(let r=0;r<this.Fw.length;r++){const h=this.Fw[r],l=a(\\"left\\"===n?h.uw():h.cw()),o=l.sv();if(null!==t&&l.ev(t,s,e,i),e+=o.height,r<this.Fw.length-1){const i=this.Ww[r],n=i.sv();null!==t&&i.ev(t,s,e),e+=n.height}}};if(this.fg()){r(\\"left\\",0);n+=a(e.uw()).sv().width}for(let e=0;e<this.Fw.length;e++){const r=this.Fw[e],h=r.sv();if(null!==t&&r.ev(t,n,s,i),s+=h.height,e<this.Fw.length-1){const i=this.Ww[e],r=i.sv();null!==t&&i.ev(t,n,s),s+=r.height}}if(n+=e.sv().width,this.pg()){r(\\"right\\",n);n+=a(e.cw()).sv().width}const h=(i,n,s)=>{a(\\"left\\"===i?this.tg.Tw():this.tg.Rw()).ev(a(t),n,s)};if(this.yn.timeScale.visible){const n=this.tg.sv();if(null!==t){let r=0;this.fg()&&(h(\\"left\\",r,s),r=a(e.uw()).sv().width),this.tg.ev(t,r,s,i),r+=n.width,this.pg()&&h(\\"right\\",r,s)}s+=n.height}return hn({width:n,height:s})}Mg(){let t=0,i=0,n=0;for(const s of this.Fw)this.fg()&&(i=Math.max(i,a(s.uw()).om(),this.yn.leftPriceScale.minimumWidth)),this.pg()&&(n=Math.max(n,a(s.cw()).om(),this.yn.rightPriceScale.minimumWidth)),t+=s.B_();i=vn(i),n=vn(n);const s=this.x_,e=this.eo,r=Math.max(s-i-n,0),h=1*this.Ww.length,l=this.yn.timeScale.visible;let o=l?Math.max(this.tg.Ew(),this.yn.timeScale.minimumHeight):0;var _;o=(_=o)+_%2;const u=h+o,c=e<u?0:e-u,d=c/t;let f=0;const p=window.devicePixelRatio||1;for(let t=0;t<this.Fw.length;++t){const s=this.Fw[t];s.jm(this.sn.Zn()[t]);let e=0,h=0;h=t===this.Fw.length-1?Math.ceil((c-f)*p)/p:Math.round(s.B_()*d*p)/p,e=Math.max(h,2),f+=e,s.dm(hn({width:r,height:e})),this.fg()&&s.hw(i,\\"left\\"),this.pg()&&s.hw(n,\\"right\\"),s.cv()&&this.sn.bd(s.cv(),e)}this.tg.Iw(hn({width:l?r:0,height:o}),l?i:0,l?n:0),this.sn.z_(r),this.Uw!==i&&(this.Uw=i),this.$w!==n&&(this.$w=n)}Jw(t){t?this.Ev.addEventListener(\\"wheel\\",this.Gw,{passive:!1}):this.Ev.removeEventListener(\\"wheel\\",this.Gw)}bg(t){switch(t.deltaMode){case t.DOM_DELTA_PAGE:return 120;case t.DOM_DELTA_LINE:return 32}return Kn?1/window.devicePixelRatio:1}Xw(t){if(!(0!==t.deltaX&&this.yn.handleScroll.mouseWheel||0!==t.deltaY&&this.yn.handleScale.mouseWheel))return;const i=this.bg(t),n=i*t.deltaX/100,s=-i*t.deltaY/100;if(t.cancelable&&t.preventDefault(),0!==s&&this.yn.handleScale.mouseWheel){const i=Math.sign(s)*Math.min(1,Math.abs(s)),n=t.clientX-this.Ev.getBoundingClientRect().left;this.Qt().Td(n,i)}0!==n&&this.yn.handleScroll.mouseWheel&&this.Qt().Rd(-80*n)}lg(t,i){const n=t.ls();3===n&&this.xg(),3!==n&&2!==n||(this.Sg(t),this.Cg(t,i),this.tg.Pt(),this.Fw.forEach((t=>{t.Ym()})),3===this.jw?.ls()&&(this.jw.xs(t),this.xg(),this.Sg(this.jw),this.Cg(this.jw,i),t=this.jw,this.jw=null)),this.pm(t)}Cg(t,i){for(const n of t.bs())this.Ss(n,i)}Sg(t){const i=this.sn.Zn();for(let n=0;n<i.length;n++)t._s(n).hs&&i[n].tu()}Ss(t,i){const n=this.sn.Bt();switch(t.ds){case 0:n.Fc();break;case 1:n.Wc(t.Wt);break;case 2:n.gs(t.Wt);break;case 3:n.Ms(t.Wt);break;case 4:n.kc();break;case 5:t.Wt.Bc(i)||n.Ms(t.Wt.Ac(i))}}rd(t){null!==this.jw?this.jw.xs(t):this.jw=t,this.qw||(this.qw=!0,this.Hw=window.requestAnimationFrame((t=>{if(this.qw=!1,this.Hw=0,null!==this.jw){const i=this.jw;this.jw=null,this.lg(i,t);for(const n of i.bs())if(5===n.ds&&!n.Wt.Bc(t)){this.Qt().ps(n.Wt);break}}})))}xg(){this.sg()}hg(t){this.Zw.removeChild(t.iv()),t.m()}sg(){const t=this.sn.Zn(),i=t.length,n=this.Fw.length;for(let t=i;t<n;t++){const t=h(this.Fw.pop());this.Zw.removeChild(t.iv()),t.sw().u(this),t.ew().u(this),t.m();const i=this.Ww.pop();void 0!==i&&this.hg(i)}for(let s=n;s<i;s++){const i=new Wn(this,t[s]);if(i.sw().i(this.yg.bind(this,i),this),i.ew().i(this.Pg.bind(this,i),this),this.Fw.push(i),s>0){const t=new Cn(this,s-1,s);this.Ww.push(t),this.Zw.insertBefore(t.iv(),this.tg.iv())}this.Zw.insertBefore(i.iv(),this.tg.iv())}for(let n=0;n<i;n++){const i=t[n],s=this.Fw[n];s.cv()!==i?s.jm(i):s.$m()}this.eg(),this.Mg()}kg(t,i,n,s){const e=new Map;if(null!==t){this.sn.Jn().forEach((i=>{const n=i.Un().Hn(t);null!==n&&e.set(i,n)}))}let r;if(null!==t){const i=this.sn.Bt().en(t)?.originalTime;void 0!==i&&(r=i)}const h=this.Qt().pd(),a=null!==h&&h.hu instanceof Kt?h.hu:void 0,l=null!==h&&void 0!==h.au?h.au.te:void 0,o=this.Tg(s);return{Gr:r,$n:t??void 0,Rg:i??void 0,Dg:-1!==o?o:void 0,Ig:a,Eg:e,Vg:l,Bg:n??void 0}}Tg(t){let i=-1;if(t)i=this.Fw.indexOf(t);else{const t=this.Qt().gd().Kn();null!==t&&(i=this.Qt().Zn().indexOf(t))}return i}yg(t,i,n,s){this.Im.p((()=>this.kg(i,n,s,t)))}Pg(t,i,n,s){this.Em.p((()=>this.kg(i,n,s,t)))}Qw(t,i,n){this.mg(this.Qt().pd()?.ou??null),this.sd.p((()=>this.kg(t,i,n)))}eg(){const t=this.yn.timeScale.visible?\\"\\":\\"none\\";this.tg.iv().style.display=t}fg(){return this.Fw[0].cv().U_().N().visible}pg(){return this.Fw[0].cv().j_().N().visible}ig(){return\\"ResizeObserver\\"in window&&(this.Yw=new ResizeObserver((t=>{const i=t[t.length-1];i&&this.ng(i.contentRect.width,i.contentRect.height)})),this.Yw.observe(this.Av,{box:\\"border-box\\"}),!0)}ag(){null!==this.Yw&&this.Yw.disconnect(),this.Yw=null}}function Gn(t){return Boolean(t.handleScroll.mouseWheel||t.handleScale.mouseWheel)}function Xn(t){return void 0===t.open&&void 0===t.value}function Jn(t){return function(t){return void 0!==t.open}(t)||function(t){return void 0!==t.value}(t)}function Qn(t,i,n,s){const e=n.value,r={$n:i,wt:t,Wt:[e,e,e,e],Gr:s};return void 0!==n.color&&(r.R=n.color),r}function ts(t,i,n,s){const e=n.value,r={$n:i,wt:t,Wt:[e,e,e,e],Gr:s};return void 0!==n.lineColor&&(r.vt=n.lineColor),void 0!==n.topColor&&(r.eh=n.topColor),void 0!==n.bottomColor&&(r.rh=n.bottomColor),r}function is(t,i,n,s){const e=n.value,r={$n:i,wt:t,Wt:[e,e,e,e],Gr:s};return void 0!==n.topLineColor&&(r.hh=n.topLineColor),void 0!==n.bottomLineColor&&(r.ah=n.bottomLineColor),void 0!==n.topFillColor1&&(r.oh=n.topFillColor1),void 0!==n.topFillColor2&&(r._h=n.topFillColor2),void 0!==n.bottomFillColor1&&(r.uh=n.bottomFillColor1),void 0!==n.bottomFillColor2&&(r.dh=n.bottomFillColor2),r}function ns(t,i,n,s){const e={$n:i,wt:t,Wt:[n.open,n.high,n.low,n.close],Gr:s};return void 0!==n.color&&(e.R=n.color),e}function ss(t,i,n,s){const e={$n:i,wt:t,Wt:[n.open,n.high,n.low,n.close],Gr:s};return void 0!==n.color&&(e.R=n.color),void 0!==n.borderColor&&(e.Ht=n.borderColor),void 0!==n.wickColor&&(e.sh=n.wickColor),e}function es(t,i,n,s,e){const r=h(e)(n),a=Math.max(...r),l=Math.min(...r),o=r[r.length-1],_=[o,a,l,o],{time:u,color:c,...d}=n;return{$n:i,wt:t,Wt:_,Gr:s,le:d,R:c}}function rs(t){return void 0!==t.Wt}function hs(t,i){return void 0!==i.customValues&&(t.Ag=i.customValues),t}function as(t){return(i,n,s,e,r,h)=>function(t,i){return i?i(t):Xn(t)}(s,h)?hs({wt:i,$n:n,Gr:e},s):hs(t(i,n,s,e,r),s)}function ls(t){return{Candlestick:as(ss),Bar:as(ns),Area:as(ts),Baseline:as(is),Histogram:as(Qn),Line:as(Qn),Custom:as(es)}[t]}function os(t){return{$n:0,zg:new Map,Ba:t}}function _s(t,i){if(void 0!==t&&0!==t.length)return{Lg:i.key(t[0].wt),Og:i.key(t[t.length-1].wt)}}function us(t){let i;return t.forEach((t=>{void 0===i&&(i=t.Gr)})),h(i)}class cs{constructor(t){this.Ng=new Map,this.Fg=new Map,this.Wg=new Map,this.Hg=[],this.cu=t}m(){this.Ng.clear(),this.Fg.clear(),this.Wg.clear(),this.Hg=[]}Ug(t,i){let n=0!==this.Ng.size,s=!1;const e=this.Fg.get(t);if(void 0!==e)if(1===this.Fg.size)n=!1,s=!0,this.Ng.clear();else for(const i of this.Hg)i.pointData.zg.delete(t)&&(s=!0);let r=[];if(0!==i.length){const n=i.map((t=>t.time)),e=this.cu.createConverterToInternalObj(i),h=ls(t.wh()),a=t.rl(),l=t.hl();r=i.map(((i,r)=>{const o=e(i.time),_=this.cu.key(o);let u=this.Ng.get(_);void 0===u&&(u=os(o),this.Ng.set(_,u),s=!0);const c=h(o,u.$n,i,n[r],a,l);return u.zg.set(t,c),c}))}n&&this.$g(),this.jg(t,r);let h=-1;if(s){const t=[];this.Ng.forEach((i=>{t.push({timeWeight:0,time:i.Ba,pointData:i,originalTime:us(i.zg)})})),t.sort(((t,i)=>this.cu.key(t.time)-this.cu.key(i.time))),h=this.qg(t)}return this.Yg(t,h,function(t,i,n){const s=_s(t,n),e=_s(i,n);if(void 0!==s&&void 0!==e)return{Kg:!1,Ta:s.Og>=e.Og&&s.Lg>=e.Lg}}(this.Fg.get(t),e,this.cu))}Hd(t){return this.Ug(t,[])}Zg(t,i,n){if(n&&t.za())throw new Error(\\"Historical updates are not supported when conflation is enabled. Conflation requires data to be processed in order.\\");const s=i;!function(t){void 0===t.Gr&&(t.Gr=t.time)}(s),this.cu.preprocessData(i);const e=this.cu.createConverterToInternalObj([i])(i.time),r=this.Wg.get(t);if(!n&&void 0!==r&&this.cu.key(e)<this.cu.key(r))throw new Error(`Cannot update oldest data, last time=${r}, new time=${e}`);let h=this.Ng.get(this.cu.key(e));if(n&&void 0===h)throw new Error(\\"Cannot update non-existing data point when historicalUpdate is true\\");const a=void 0===h;void 0===h&&(h=os(e),this.Ng.set(this.cu.key(e),h));const l=ls(t.wh()),o=t.rl(),_=t.hl(),u=l(e,h.$n,i,s.Gr,o,_),c=!n&&!a&&void 0!==r&&this.cu.key(e)===this.cu.key(r);h.zg.set(t,u),n?this.Gg(t,u,h.$n):c&&t.za()&&rs(u)?(t.Pr(u),this.Xg(t,u)):this.Xg(t,u);const d={Ta:rs(u),Kg:n};if(!a)return this.Yg(t,-1,d);const f={timeWeight:0,time:h.Ba,pointData:h,originalTime:us(h.zg)},p=yt(this.Hg,this.cu.key(f.time),((t,i)=>this.cu.key(t.time)<i));this.Hg.splice(p,0,f);for(let t=p;t<this.Hg.length;++t)ds(this.Hg[t].pointData,t);return this.cu.fillWeightsForPoints(this.Hg,p),this.Yg(t,p,d)}Jg(t,i){const n=this.Fg.get(t);if(void 0===n||i<=0)return[[],this.Qg()];i=Math.min(i,n.length);const s=n.splice(-i).reverse();0===n.length?this.Wg.delete(t):this.Wg.set(t,n[n.length-1].wt);for(const i of s){const n=this.Ng.get(this.cu.key(i.wt));if(n&&(n.zg.delete(t),0===n.zg.size)){this.Ng.delete(this.cu.key(n.Ba)),this.Hg.splice(n.$n,1);for(let t=n.$n;t<this.Hg.length;++t)ds(this.Hg[t].pointData,t)}}return[s,this.Yg(t,this.Hg.length-1,{Kg:!1,Ta:!1})]}Xg(t,i){let n=this.Fg.get(t);void 0===n&&(n=[],this.Fg.set(t,n));const s=0!==n.length?n[n.length-1]:null;null===s||this.cu.key(i.wt)>this.cu.key(s.wt)?rs(i)&&n.push(i):rs(i)?n[n.length-1]=i:n.splice(-1,1),this.Wg.set(t,i.wt)}Gg(t,i,n){const s=this.Fg.get(t);if(void 0===s)return;const e=yt(s,n,((t,i)=>t.$n<i));rs(i)?s[e]=i:s.splice(e,1)}jg(t,i){0!==i.length?(this.Fg.set(t,i.filter(rs)),this.Wg.set(t,i[i.length-1].wt)):(this.Fg.delete(t),this.Wg.delete(t))}$g(){for(const t of this.Hg)0===t.pointData.zg.size&&this.Ng.delete(this.cu.key(t.time))}qg(t){let i=-1;for(let n=0;n<this.Hg.length&&n<t.length;++n){const s=this.Hg[n],e=t[n];if(this.cu.key(s.time)!==this.cu.key(e.time)){i=n;break}e.timeWeight=s.timeWeight,ds(e.pointData,n)}if(-1===i&&this.Hg.length!==t.length&&(i=Math.min(this.Hg.length,t.length)),-1===i)return-1;for(let n=i;n<t.length;++n)ds(t[n].pointData,n);return this.cu.fillWeightsForPoints(t,i),this.Hg=t,i}tM(){if(0===this.Fg.size)return null;let t=0;return this.Fg.forEach((i=>{0!==i.length&&(t=Math.max(t,i[i.length-1].$n))})),t}Yg(t,i,n){const s=this.Qg();if(-1!==i)this.Fg.forEach(((i,e)=>{s.F_.set(e,{le:i,iM:e===t?n:void 0})})),this.Fg.has(t)||s.F_.set(t,{le:[],iM:n}),s.Bt.nM=this.Hg,s.Bt.sM=i;else{const i=this.Fg.get(t);s.F_.set(t,{le:i||[],iM:n})}return s}Qg(){return{F_:new Map,Bt:{vc:this.tM()}}}}function ds(t,i){t.$n=i,t.zg.forEach((t=>{t.$n=i}))}function fs(t,i){return t.wt<i}function ps(t,i){return i<t.wt}function vs(t,i,n){const s=i.Aa(),e=i.bi(),r=yt(t,s,fs),h=Pt(t,e,ps);if(!n)return{from:r,to:h};let a=r,l=h;return r>0&&r<t.length&&t[r].wt>=s&&(a=r-1),h>0&&h<t.length&&t[h-1].wt<=e&&(l=h+1),{from:a,to:l}}class ms{constructor(t,i,n){this.eM=!0,this.rM=!0,this.hM=!0,this.aM=[],this.lM=null,this.oM=-1,this.ee=t,this.re=i,this._M=n}Pt(t){this.eM=!0,\\"data\\"===t&&(this.rM=!0),\\"options\\"===t&&(this.hM=!0)}Tt(){return this.ee.It()?(this.uM(),null===this.lM?null:this.cM):null}dM(){this.aM=this.aM.map((t=>({...t,...this.ee.ga().gh(t.wt)})))}fM(){this.lM=null}uM(){const t=this.re.Bt(),i=t.N().enableConflation?t.Hc():0;i!==this.oM&&(this.rM=!0,this.oM=i),this.rM&&(this.pM(),this.rM=!1),this.hM&&(this.dM(),this.hM=!1),this.eM&&(this.vM(),this.eM=!1)}vM(){const t=this.ee.Ft(),i=this.re.Bt();if(this.fM(),i.Gi()||t.Gi())return;const n=i.Ie();if(null===n)return;if(0===this.ee.Un().yh())return;const s=this.ee.zt();null!==s&&(this.lM=vs(this.aM,n,this._M),this.mM(t,i,s.Wt),this.wM())}}class ws{constructor(t,i){this.gM=t,this.Ki=i}st(t,i,n){this.gM.draw(t,this.Ki,i,n)}}class gs extends ms{constructor(t,i,n){super(t,i,!1),this.$h=n,this.cM=new ws(this.$h.renderer(),(i=>{const n=t.zt();return null===n?null:t.Ft().Nt(i,n.Wt)}))}get ma(){return this.$h.conflationReducer}Oa(t){return this.$h.priceValueBuilder(t)}al(t){return this.$h.isWhitespace(t)}pM(){const t=this.ee.ga();this.aM=this.ee.Na().Dh().map((i=>({wt:i.$n,_t:NaN,...t.gh(i.$n),MM:i.le})))}mM(t,i){i.mc(this.aM,m(this.lM))}wM(){this.$h.update({bars:this.aM.map(Ms),barSpacing:this.re.Bt().ul(),visibleRange:this.lM,conflationFactor:this.re.Bt().Hc()},this.ee.N())}}function Ms(t){return{x:t._t,time:t.wt,originalData:t.MM,barColor:t.th}}const bs={color:\\"#2196f3\\"},xs=(t,i,n)=>{const s=l(n);return new gs(t,i,s)};function Ss(t){const i={value:t.Wt[3],time:t.Gr};return void 0!==t.Ag&&(i.customValues=t.Ag),i}function Cs(t){const i=Ss(t);return void 0!==t.R&&(i.color=t.R),i}function ys(t){const i=Ss(t);return void 0!==t.vt&&(i.lineColor=t.vt),void 0!==t.eh&&(i.topColor=t.eh),void 0!==t.rh&&(i.bottomColor=t.rh),i}function Ps(t){const i=Ss(t);return void 0!==t.hh&&(i.topLineColor=t.hh),void 0!==t.ah&&(i.bottomLineColor=t.ah),void 0!==t.oh&&(i.topFillColor1=t.oh),void 0!==t._h&&(i.topFillColor2=t._h),void 0!==t.uh&&(i.bottomFillColor1=t.uh),void 0!==t.dh&&(i.bottomFillColor2=t.dh),i}function ks(t){const i={open:t.Wt[0],high:t.Wt[1],low:t.Wt[2],close:t.Wt[3],time:t.Gr};return void 0!==t.Ag&&(i.customValues=t.Ag),i}function Ts(t){const i=ks(t);return void 0!==t.R&&(i.color=t.R),i}function Rs(t){const i=ks(t),{R:n,Ht:s,sh:e}=t;return void 0!==n&&(i.color=n),void 0!==s&&(i.borderColor=s),void 0!==e&&(i.wickColor=e),i}function Ds(t){return{Area:ys,Line:Cs,Baseline:Ps,Histogram:Cs,Bar:Ts,Candlestick:Rs,Custom:Is}[t]}function Is(t){const i=t.Gr;return{...t.le,time:i}}const Es={vertLine:{color:\\"#9598A1\\",width:1,style:3,visible:!0,labelVisible:!0,labelBackgroundColor:\\"#131722\\"},horzLine:{color:\\"#9598A1\\",width:1,style:3,visible:!0,labelVisible:!0,labelBackgroundColor:\\"#131722\\"},mode:1,doNotSnapToHiddenSeriesIndices:!1},Vs={vertLines:{color:\\"#D6DCDE\\",style:0,visible:!0},horzLines:{color:\\"#D6DCDE\\",style:0,visible:!0}},Bs={background:{type:\\"solid\\",color:\\"#FFFFFF\\"},textColor:\\"#191919\\",fontSize:12,fontFamily:w,panes:{enableResize:!0,separatorColor:\\"#E0E3EB\\",separatorHoverColor:\\"rgba(178, 181, 189, 0.2)\\"},attributionLogo:!0,colorSpace:\\"srgb\\",colorParsers:[]},As={autoScale:!0,mode:0,invertScale:!1,alignLabels:!0,borderVisible:!0,borderColor:\\"#2B2B43\\",entireTextOnly:!1,visible:!1,ticksVisible:!1,scaleMargins:{bottom:.1,top:.2},minimumWidth:0,ensureEdgeTickMarksVisible:!1},zs={rightOffset:0,barSpacing:6,minBarSpacing:.5,maxBarSpacing:0,fixLeftEdge:!1,fixRightEdge:!1,lockVisibleTimeRangeOnResize:!1,rightBarStaysOnScroll:!1,borderVisible:!0,borderColor:\\"#2B2B43\\",visible:!0,timeVisible:!1,secondsVisible:!0,shiftVisibleRangeOnNewBar:!0,allowShiftVisibleRangeOnWhitespaceReplacement:!1,ticksVisible:!1,uniformDistribution:!1,minimumHeight:0,allowBoldLabels:!0,ignoreWhitespaceIndices:!1,enableConflation:!1,conflationThresholdFactor:1,precomputeConflationOnInit:!1,precomputeConflationPriority:\\"background\\"};function Ls(){return{addDefaultPane:!0,width:0,height:0,autoSize:!1,layout:Bs,crosshair:Es,grid:Vs,overlayPriceScales:{...As},leftPriceScale:{...As,visible:!1},rightPriceScale:{...As,visible:!0},timeScale:zs,localization:{locale:dn?navigator.language:\\"\\",dateFormat:\\"dd MMM \'yy\\"},handleScroll:{mouseWheel:!0,pressedMouseMove:!0,horzTouchDrag:!0,vertTouchDrag:!0},handleScale:{axisPressedMouseMove:{time:!0,price:!0},axisDoubleClickReset:{time:!0,price:!0},mouseWheel:!0,pinch:!0},kineticScroll:{mouse:!1,touch:!0},trackingMode:{exitMode:1}}}class Os{constructor(t,i,n){this.Yp=t,this.bM=i,this.xM=n??0}applyOptions(t){this.Yp.Qt().md(this.bM,t,this.xM)}options(){return this.Ki().N()}width(){return q(this.bM)?this.Yp.dg(this.bM):0}setVisibleRange(t){this.setAutoScale(!1),this.Ki().$o(new dt(t.from,t.to))}getVisibleRange(){let t,i,n=this.Ki().er();if(null===n)return null;if(this.Ki().io()){const s=this.Ki().m_(),e=Fi(s);n=ci(n,this.Ki().so()),t=Number((Math.round(n.Ze()/s)*s).toFixed(e)),i=Number((Math.round(n.Ge()/s)*s).toFixed(e))}else t=n.Ze(),i=n.Ge();return{from:t,to:i}}setAutoScale(t){this.applyOptions({autoScale:t})}Ki(){return a(this.Yp.Qt().wd(this.bM,this.xM)).Ft}}class Ns{constructor(t,i,n,s){this.Yp=t,this.yt=n,this.SM=i,this.CM=s}getHeight(){return this.yt.$t()}setHeight(t){const i=this.Yp.Qt(),n=i.Gd(this.yt);i.Sd(n,t)}getStretchFactor(){return this.yt.B_()}setStretchFactor(t){this.yt.A_(t),this.Yp.Qt().Ca()}paneIndex(){return this.Yp.Qt().Gd(this.yt)}moveTo(t){const i=this.paneIndex();i!==t&&(r(t>=0&&t<this.Yp.Zp().length,\\"Invalid pane index\\"),this.Yp.Qt().yd(i,t))}getSeries(){return this.yt.F_().map((t=>this.SM(t)))??[]}getHTMLElement(){const t=this.Yp.Zp();return t&&0!==t.length&&t[this.paneIndex()]?t[this.paneIndex()].iv():null}attachPrimitive(t){this.yt.sl(t),t.attached&&t.attached({chart:this.CM,requestUpdate:()=>this.yt.Qt().Ca()})}detachPrimitive(t){this.yt.el(t)}priceScale(t){if(null===this.yt.E_(t))throw new Error(`Cannot find price scale with id: ${t}`);return new Os(this.Yp,t,this.paneIndex())}setPreserveEmptyPane(t){this.yt.O_(t)}preserveEmptyPane(){return this.yt.N_()}addCustomSeries(t,i={},n=0){return this.CM.addCustomSeries(t,i,n)}addSeries(t,i={}){return this.CM.addSeries(t,i,this.paneIndex())}}const Fs={color:\\"#FF0000\\",price:0,lineStyle:2,lineWidth:1,lineVisible:!0,axisLabelVisible:!0,title:\\"\\",axisLabelColor:\\"\\",axisLabelTextColor:\\"\\"};class Ws{constructor(t){this.hr=t}applyOptions(t){this.hr.cr(t)}options(){return this.hr.N()}yM(){return this.hr}}class Hs{constructor(t,i,n,s,e,r){this.PM=new o,this.ee=t,this.kM=i,this.TM=n,this.cu=e,this.CM=s,this.RM=r}m(){this.PM.m()}priceFormatter(){return this.ee.Xa()}priceToCoordinate(t){const i=this.ee.zt();return null===i?null:this.ee.Ft().Nt(t,i.Wt)}coordinateToPrice(t){const i=this.ee.zt();return null===i?null:this.ee.Ft().Tn(t,i.Wt)}barsInLogicalRange(t){if(null===t)return null;const i=new Ii(new Ti(t.from,t.to)).Ru(),n=this.ee.Un();if(n.Gi())return null;const s=n.Hn(i.Aa(),1),e=n.Hn(i.bi(),-1),r=a(n.Ph()),h=a(n.Qn());if(null!==s&&null!==e&&s.$n>e.$n)return{barsBefore:t.from-r,barsAfter:h-t.to};const l={barsBefore:null===s||s.$n===r?t.from-r:s.$n-r,barsAfter:null===e||e.$n===h?h-t.to:h-e.$n};return null!==s&&null!==e&&(l.from=s.Gr,l.to=e.Gr),l}setData(t){this.cu,this.ee.wh(),this.kM.DM(this.ee,t),this.IM(\\"full\\")}update(t,i=!1){this.ee.wh(),this.kM.EM(this.ee,t,i),this.IM(\\"update\\")}pop(t=1){const i=this.kM.VM(this.ee,t);0!==i.length&&this.IM(\\"update\\");const n=Ds(this.seriesType());return i.map((t=>n(t)))}dataByIndex(t,i){const n=this.ee.Un().Hn(t,i);if(null===n)return null;return Ds(this.seriesType())(n)}data(){const t=Ds(this.seriesType());return this.ee.Un().Dh().map((i=>t(i)))}subscribeDataChanged(t){this.PM.i(t)}unsubscribeDataChanged(t){this.PM._(t)}applyOptions(t){this.ee.cr(t)}options(){return p(this.ee.N())}priceScale(){return this.TM.priceScale(this.ee.Ft().ol(),this.getPane().paneIndex())}createPriceLine(t){const i=_(p(Fs),t),n=this.ee.Da(i);return new Ws(n)}removePriceLine(t){this.ee.Ia(t.yM())}priceLines(){return this.ee.Ea().map((t=>new Ws(t)))}seriesType(){return this.ee.wh()}lastValueData(t){const i=this.ee.Ee(t);return i.Ve?{noData:!0}:{noData:!1,price:i.gt,color:i.R}}attachPrimitive(t){this.ee.sl(t),t.attached&&t.attached({chart:this.CM,series:this,requestUpdate:()=>this.ee.Qt().Ca(),horzScaleBehavior:this.cu})}detachPrimitive(t){this.ee.el(t),t.detached&&t.detached(),this.ee.Qt().Ca()}getPane(){const t=this.ee,i=a(this.ee.Qt().Ks(t));return this.RM(i)}moveToPane(t){this.ee.Qt().qd(this.ee,t)}seriesOrder(){const t=this.ee.Qt().Ks(this.ee);return null===t?-1:t.F_().indexOf(this.ee)}setSeriesOrder(t){const i=this.ee.Qt().Ks(this.ee);null!==i&&i.nu(this.ee,t)}IM(t){this.PM.v()&&this.PM.p(t)}}class Us{constructor(t,i,n){this.BM=new o,this.Nu=new o,this.Sw=new o,this.sn=t,this.Jh=t.Bt(),this.tg=i,this.Jh.zc().i(this.AM.bind(this)),this.Jh.Lc().i(this.zM.bind(this)),this.tg.Dw().i(this.LM.bind(this)),this.cu=n}m(){this.Jh.zc().u(this),this.Jh.Lc().u(this),this.tg.Dw().u(this),this.BM.m(),this.Nu.m(),this.Sw.m()}scrollPosition(){return this.Jh.Cc()}scrollToPosition(t,i){i?this.Jh.Vc(t,1e3):this.sn.Ms(t)}scrollToRealTime(){this.Jh.Ec()}getVisibleRange(){const t=this.Jh.lc();return null===t?null:{from:t.from.originalTime,to:t.to.originalTime}}setVisibleRange(t){const i={from:this.cu.convertHorzItemToInternal(t.from),to:this.cu.convertHorzItemToInternal(t.to)},n=this.Jh.cc(i);this.sn.$d(n)}getVisibleLogicalRange(){const t=this.Jh.ac();return null===t?null:{from:t.Aa(),to:t.bi()}}setVisibleLogicalRange(t){r(t.from<=t.to,\\"The from index cannot be after the to index.\\"),this.sn.$d(t)}resetTimeScale(){this.sn.ws()}fitContent(){this.sn.Fc()}logicalToCoordinate(t){const i=this.sn.Bt();return i.Gi()?null:i.jt(t)}coordinateToLogical(t){return this.Jh.Gi()?null:this.Jh.wc(t)}timeToIndex(t,i){const n=this.cu.convertHorzItemToInternal(t);return this.Jh.ec(n,i)}timeToCoordinate(t){const i=this.timeToIndex(t,!1);return null===i?null:this.Jh.jt(i)}coordinateToTime(t){const i=this.sn.Bt(),n=i.wc(t),s=i.en(n);return null===s?null:s.originalTime}width(){return this.tg.nv().width}height(){return this.tg.nv().height}subscribeVisibleTimeRangeChange(t){this.BM.i(t)}unsubscribeVisibleTimeRangeChange(t){this.BM._(t)}subscribeVisibleLogicalRangeChange(t){this.Nu.i(t)}unsubscribeVisibleLogicalRangeChange(t){this.Nu._(t)}subscribeSizeChange(t){this.Sw.i(t)}unsubscribeSizeChange(t){this.Sw._(t)}applyOptions(t){this.Jh.cr(t)}options(){return{...p(this.Jh.N()),barSpacing:this.Jh.ul()}}AM(){this.BM.v()&&this.BM.p(this.getVisibleRange())}zM(){this.Nu.v()&&this.Nu.p(this.getVisibleLogicalRange())}LM(t){this.Sw.p(t.width,t.height)}}function $s(t){return function(t){if(f(t.handleScale)){const i=t.handleScale;t.handleScale={axisDoubleClickReset:{time:i,price:i},axisPressedMouseMove:{time:i,price:i},mouseWheel:i,pinch:i}}else if(void 0!==t.handleScale){const{axisPressedMouseMove:i,axisDoubleClickReset:n}=t.handleScale;f(i)&&(t.handleScale.axisPressedMouseMove={time:i,price:i}),f(n)&&(t.handleScale.axisDoubleClickReset={time:n,price:n})}const i=t.handleScroll;f(i)&&(t.handleScroll={horzTouchDrag:i,vertTouchDrag:i,mouseWheel:i,pressedMouseMove:i})}(t),t}class js{constructor(t,i,n){this.OM=new Map,this.NM=new Map,this.FM=new o,this.WM=new o,this.HM=new o,this.Xc=new WeakMap,this.UM=new cs(i);const s=void 0===n?p(Ls()):_(p(Ls()),$s(n));this.$M=i,this.Yp=new Zn(t,s,i),this.Yp.sw().i((t=>{this.FM.v()&&this.FM.p(this.jM(t()))}),this),this.Yp.ew().i((t=>{this.WM.v()&&this.WM.p(this.jM(t()))}),this),this.Yp.Md().i((t=>{this.HM.v()&&this.HM.p(this.jM(t()))}),this);const e=this.Yp.Qt();this.qM=new Us(e,this.Yp.rg(),this.$M)}remove(){this.Yp.sw().u(this),this.Yp.ew().u(this),this.Yp.Md().u(this),this.qM.m(),this.Yp.m(),this.OM.clear(),this.NM.clear(),this.FM.m(),this.WM.m(),this.HM.m(),this.UM.m()}resize(t,i,n){this.autoSizeActive()||this.Yp.ng(t,i,n)}addCustomSeries(t,i={},n=0){const s=(t=>({type:\\"Custom\\",isBuiltIn:!1,defaultOptions:{...bs,...t.defaultOptions()},YM:xs,KM:t}))(l(t));return this.ZM(s,i,n)}addSeries(t,i={},n=0){return this.ZM(t,i,n)}removeSeries(t){const i=h(this.OM.get(t)),n=this.UM.Hd(i);this.Yp.Qt().Hd(i),this.GM(n),this.OM.delete(t),this.NM.delete(i)}DM(t,i){this.GM(this.UM.Ug(t,i))}EM(t,i,n){this.GM(this.UM.Zg(t,i,n))}VM(t,i){const[n,s]=this.UM.Jg(t,i);return 0!==n.length&&this.GM(s),n}subscribeClick(t){this.FM.i(t)}unsubscribeClick(t){this.FM._(t)}subscribeCrosshairMove(t){this.HM.i(t)}unsubscribeCrosshairMove(t){this.HM._(t)}subscribeDblClick(t){this.WM.i(t)}unsubscribeDblClick(t){this.WM._(t)}priceScale(t,i=0){return new Os(this.Yp,t,i)}timeScale(){return this.qM}applyOptions(t){this.Yp.cr($s(t))}options(){return this.Yp.N()}takeScreenshot(t=!1,i=!1){let n,s;try{i||(n=this.Yp.Qt().N().crosshair.mode,this.Yp.cr({crosshair:{mode:2}})),s=this.Yp.ug(t)}finally{i||void 0===n||this.Yp.Qt().cr({crosshair:{mode:n}})}return s}addPane(t=!1){const i=this.Yp.Qt().Xd();return i.O_(t),this.XM(i)}removePane(t){this.Yp.Qt().xd(t)}swapPanes(t,i){this.Yp.Qt().Cd(t,i)}autoSizeActive(){return this.Yp.vg()}chartElement(){return this.Yp.hv()}panes(){return this.Yp.Qt().Zn().map((t=>this.XM(t)))}paneSize(t=0){const i=this.Yp.gg(t);return{height:i.height,width:i.width}}setCrosshairPosition(t,i,n){const s=this.OM.get(n);if(void 0===s)return;const e=this.Yp.Qt().Ks(s);null!==e&&this.Yp.Qt().zd(t,i,e)}clearCrosshairPosition(){this.Yp.Qt().Ld(!0)}horzBehaviour(){return this.$M}ZM(i,n={},s=0){r(void 0!==i.YM),function(t){if(void 0===t||\\"custom\\"===t.type)return;const i=t;void 0!==i.minMove&&void 0===i.precision&&(i.precision=Fi(i.minMove))}(n.priceFormat),\\"Candlestick\\"===i.type&&function(t){void 0!==t.borderColor&&(t.borderUpColor=t.borderColor,t.borderDownColor=t.borderColor),void 0!==t.wickColor&&(t.wickUpColor=t.wickColor,t.wickDownColor=t.wickColor)}(n);const e=_(p(t),p(i.defaultOptions),n),h=i.YM,a=new Kt(this.Yp.Qt(),i.type,e,h,i.KM);this.Yp.Qt().Fd(a,s);const l=new Hs(a,this,this,this,this.$M,(t=>this.XM(t)));return this.OM.set(l,a),this.NM.set(a,l),l}GM(t){const i=this.Yp.Qt();i.Od(t.Bt.vc,t.Bt.nM,t.Bt.sM),t.F_.forEach(((t,i)=>i.ht(t.le,t.iM))),i.Bt().Ju(),i.xc()}JM(t){return h(this.NM.get(t))}jM(t){const i=new Map;t.Eg.forEach(((t,n)=>{const s=n.wh(),e=Ds(s)(t);if(\\"Custom\\"!==s)r(Jn(e));else{const t=n.hl();r(!t||!1===t(e))}i.set(this.JM(n),e)}));const n=void 0!==t.Ig&&this.NM.has(t.Ig)?this.JM(t.Ig):void 0;return{time:t.Gr,logical:t.$n,point:t.Rg,paneIndex:t.Dg,hoveredSeries:n,hoveredObjectId:t.Vg,seriesData:i,sourceEvent:t.Bg}}XM(t){let i=this.Xc.get(t);return i||(i=new Ns(this.Yp,(t=>this.JM(t)),t,this),this.Xc.set(t,i)),i}}function qs(t){if(d(t)){const i=document.getElementById(t);return r(null!==i,`Cannot find element in DOM with id=${t}`),i}return t}function Ys(t,i,n){const s=qs(t),e=new js(s,i,n);return i.setOptions(e.options()),e}class Ks extends ms{constructor(t,i){super(t,i,!0)}mM(t,i,n){i.mc(this.aM,m(this.lM)),t.Yo(this.aM,n,m(this.lM))}QM(t,i){return{wt:t,gt:i,_t:NaN,ut:NaN}}pM(){const t=this.ee.ga();this.aM=this.ee.Na().Dh().map((i=>{let n;if((i.qr??1)>1){const t=i.Wt[1],s=i.Wt[2],e=i.Wt[3];n=Math.abs(t-e)>Math.abs(s-e)?t:s}else n=i.Wt[3];return this.tb(i.$n,n,t)}))}}function Zs(t,i,n,s,e,r,h){if(0===i.length||s.from>=i.length||s.to<=0)return;const{context:a,horizontalPixelRatio:l,verticalPixelRatio:o}=t,_=i[s.from];let u=r(t,_),c=_;if(s.to-s.from<2){const i=e/2;a.beginPath();const n={_t:_._t-i,ut:_.ut},s={_t:_._t+i,ut:_.ut};a.moveTo(n._t*l,n.ut*o),a.lineTo(s._t*l,s.ut*o),h(t,u,n,s)}else{const e=(i,n)=>{h(t,u,c,n),a.beginPath(),u=i,c=n};let d=c;a.beginPath(),a.moveTo(_._t*l,_.ut*o);for(let h=s.from+1;h<s.to;++h){d=i[h];const s=r(t,d);switch(n){case 0:a.lineTo(d._t*l,d.ut*o);break;case 1:a.lineTo(d._t*l,i[h-1].ut*o),s!==u&&(e(s,d),a.lineTo(d._t*l,i[h-1].ut*o)),a.lineTo(d._t*l,d.ut*o);break;case 2:{const[t,n]=Qs(i,h-1,h);a.bezierCurveTo(t._t*l,t.ut*o,n._t*l,n.ut*o,d._t*l,d.ut*o);break}}1!==n&&s!==u&&(e(s,d),a.moveTo(d._t*l,d.ut*o))}(c!==d||c===d&&1===n)&&h(t,u,c,d)}}const Gs=6;function Xs(t,i){return{_t:t._t-i._t,ut:t.ut-i.ut}}function Js(t,i){return{_t:t._t/i,ut:t.ut/i}}function Qs(t,i,n){const s=Math.max(0,i-1),e=Math.min(t.length-1,n+1);var r,h;return[(r=t[i],h=Js(Xs(t[n],t[s]),Gs),{_t:r._t+h._t,ut:r.ut+h.ut}),Xs(t[n],Js(Xs(t[e],t[i]),Gs))]}function te(t,i){const n=t.context;n.strokeStyle=i,n.stroke()}class ie extends y{constructor(){super(...arguments),this.rt=null}ht(t){this.rt=t}et(t){if(null===this.rt)return;const{ot:i,lt:n,ib:e,nb:r,ct:h,Zt:a,sb:l}=this.rt;if(null===n)return;const o=t.context;o.lineCap=\\"butt\\",o.lineWidth=h*t.verticalPixelRatio,s(o,a),o.lineJoin=\\"round\\";const _=this.eb.bind(this);void 0!==r&&Zs(t,i,r,n,e,_,te),l&&function(t,i,n,s,e){if(s.to-s.from<=0)return;const{horizontalPixelRatio:r,verticalPixelRatio:h,context:a}=t;let l=null;const o=Math.max(1,Math.floor(r))%2/2,_=n*h+o;for(let n=s.to-1;n>=s.from;--n){const s=i[n];if(s){const i=e(t,s);i!==l&&(a.beginPath(),null!==l&&a.fill(),a.fillStyle=i,l=i);const n=Math.round(s._t*r)+o,u=s.ut*h;a.moveTo(n,u),a.arc(n,u,_,0,2*Math.PI)}}a.fill()}(t,i,l,n,_)}}class ne extends ie{eb(t,i){return i.vt}}class se extends Ks{constructor(){super(...arguments),this.cM=new ne}tb(t,i,n){return{...this.QM(t,i),...n.gh(t)}}wM(){const t=this.ee.N(),i={ot:this.aM,Zt:t.lineStyle,nb:t.lineVisible?t.lineType:void 0,ct:t.lineWidth,sb:t.pointMarkersVisible?t.pointMarkersRadius||t.lineWidth/2+2:void 0,lt:this.lM,ib:this.re.Bt().ul()};this.cM.ht(i)}}const ee={type:\\"Line\\",isBuiltIn:!0,defaultOptions:{color:\\"#2196f3\\",lineStyle:0,lineWidth:3,lineType:0,lineVisible:!0,crosshairMarkerVisible:!0,crosshairMarkerRadius:4,crosshairMarkerBorderColor:\\"\\",crosshairMarkerBorderWidth:2,crosshairMarkerBackgroundColor:\\"\\",lastPriceAnimation:0,pointMarkersVisible:!1},YM:(t,i)=>new se(t,i)};function re(t,i){return t.weight>i.weight?t:i}class he{constructor(){this.rb=new o,this.hb=function(t){let i=!1;return function(...n){i||(i=!0,queueMicrotask((()=>{t(...n),i=!1})))}}((()=>this.rb.p(this.ab))),this.ab=0}lb(){return this.rb}m(){this.rb.m()}options(){return this.yn}setOptions(t){this.yn=t}preprocessData(t){}updateFormatter(t){this.yn&&(this.yn.localization=t)}createConverterToInternalObj(t){return this.hb(),t=>(t>this.ab&&(this.ab=t),t)}key(t){return t}cacheKey(t){return t}convertHorzItemToInternal(t){return t}formatHorzItem(t){return this.ob(t)}formatTickmark(t){return this.ob(t.time)}maxTickMarkWeight(t){return t.reduce(re,t[0]).weight}fillWeightsForPoints(t,i){for(let s=i;s<t.length;++s)t[s].timeWeight=(n=t[s].time)%120==0?10:n%60==0?9:n%36==0?8:n%12==0?7:n%6==0?6:n%3==0?5:n%1==0?4:0;var n;this.ab=t[t.length-1].time,this.hb()}ob(t){if(this.yn.localization?.timeFormatter)return this.yn.localization.timeFormatter(t);if(t<12)return`${t}M`;const i=Math.floor(t/12),n=t%12;return 0===n?`${i}Y`:`${i}Y${n}M`}}const ae={yieldCurve:{baseResolution:1,minimumTimeRange:120,startTimeRange:0},timeScale:{ignoreWhitespaceIndices:!0},leftPriceScale:{visible:!0},rightPriceScale:{visible:!1},localization:{priceFormatter:t=>t.toFixed(3)+\\"%\\"}},le={lastValueVisible:!1,priceLineVisible:!1};class oe extends js{constructor(t,i){const n=_(ae,i||{}),s=new he;super(t,s,n),s.setOptions(this.options()),this._initWhitespaceSeries()}addSeries(t,i={},n=0){if(t.isBuiltIn&&!1===[\\"Area\\",\\"Line\\"].includes(t.type))throw new Error(\\"Yield curve only support Area and Line series\\");const s={...le,...i};return super.addSeries(t,s,n)}_initWhitespaceSeries(){const t=this.horzBehaviour(),i=this.addSeries(ee);let n;function s(s){const e=function(t,i){return{fe:Math.max(0,t.startTimeRange),pe:Math.max(0,t.minimumTimeRange,i||0),_b:Math.max(1,t.baseResolution)}}(t.options().yieldCurve,s),r=(({fe:t,pe:i,_b:n})=>`${t}~${i}~${n}`)(e);r!==n&&(n=r,i.setData(function({fe:t,pe:i,_b:n}){return Array.from({length:Math.floor((i-t)/n)+1},((i,s)=>({time:t+s*n})))}(e)))}s(0),t.lb().i(s)}}function _e(t,i){return t.weight>i.weight?t:i}class ue{options(){return this.yn}setOptions(t){this.yn=t}preprocessData(t){}updateFormatter(t){this.yn&&(this.yn.localization=t)}createConverterToInternalObj(t){return t=>t}key(t){return t}cacheKey(t){return t}convertHorzItemToInternal(t){return t}formatHorzItem(t){return t.toFixed(this.Ds())}formatTickmark(t,i){return t.time.toFixed(this.Ds())}maxTickMarkWeight(t){return t.reduce(_e,t[0]).weight}fillWeightsForPoints(t,i){for(let s=i;s<t.length;++s)t[s].timeWeight=(n=t[s].time)===100*Math.ceil(n/100)?8:n===50*Math.ceil(n/50)?7:n===25*Math.ceil(n/25)?6:n===10*Math.ceil(n/10)?5:n===5*Math.ceil(n/5)?4:n===Math.ceil(n)?3:2*n===Math.ceil(2*n)?1:0;var n}Ds(){return this.yn.localization.precision}}function ce(t,i,n,s,e){const{context:r,horizontalPixelRatio:h,verticalPixelRatio:a}=i;r.lineTo(e._t*h,t*a),r.lineTo(s._t*h,t*a),r.closePath(),r.fillStyle=n,r.fill()}class de extends y{constructor(){super(...arguments),this.rt=null}ht(t){this.rt=t}et(t){if(null===this.rt)return;const{ot:i,lt:n,ib:e,ct:r,Zt:h,nb:a}=this.rt,l=this.rt.ub??(this.rt.cb?0:t.mediaSize.height);if(null===n)return;const o=t.context;o.lineCap=\\"butt\\",o.lineJoin=\\"round\\",o.lineWidth=r,s(o,h),o.lineWidth=1,Zs(t,i,a,n,e,this.fb.bind(this),ce.bind(null,l))}}class fe{pb(t,i){const n=this.mb,{wb:s,gb:e,Mb:r,bb:h,ub:a,xb:l,Sb:o}=i;if(void 0===this.Cb||void 0===n||n.wb!==s||n.gb!==e||n.Mb!==r||n.bb!==h||n.ub!==a||n.xb!==l||n.Sb!==o){const{verticalPixelRatio:n}=t,_=a||l>0?n:1,u=l*_,c=o===t.bitmapSize.height?o:o*_,d=(a??0)*_,f=t.context.createLinearGradient(0,u,0,c);if(f.addColorStop(0,s),null!=a){const t=Jt((d-u)/(c-u),0,1);f.addColorStop(t,e),f.addColorStop(t,r)}f.addColorStop(1,h),this.Cb=f,this.mb=i}return this.Cb}}class pe extends de{constructor(){super(...arguments),this.yb=new fe}fb(t,i){const n=this.rt;return this.yb.pb(t,{wb:i.oh,gb:i._h,Mb:i.uh,bb:i.dh,ub:n.ub,xb:n.xb??0,Sb:n.Sb??t.bitmapSize.height})}}class ve extends ie{constructor(){super(...arguments),this.Pb=new fe}eb(t,i){const n=this.rt;return this.Pb.pb(t,{wb:i.hh,gb:i.hh,Mb:i.ah,bb:i.ah,ub:n.ub,xb:n.xb??0,Sb:n.Sb??t.bitmapSize.height})}}class me extends Ks{constructor(t,i){super(t,i),this.cM=new C,this.kb=new pe,this.Tb=new ve,this.cM.nt([this.kb,this.Tb])}tb(t,i,n){return{...this.QM(t,i),...n.gh(t)}}wM(){const t=this.ee.zt();if(null===t)return;const i=this.ee.N(),n=this.ee.Ft().Nt(i.baseValue.price,t.Wt),s=this.re.Bt().ul();if(null===this.lM||0===this.aM.length)return;let e,r;if(i.relativeGradient){e=this.aM[this.lM.from].ut,r=this.aM[this.lM.from].ut;for(let t=this.lM.from;t<this.lM.to;t++){const i=this.aM[t];i.ut<e&&(e=i.ut),i.ut>r&&(r=i.ut)}}this.kb.ht({ot:this.aM,ct:i.lineWidth,Zt:i.lineStyle,nb:i.lineType,ub:n,xb:e,Sb:r,cb:!1,lt:this.lM,ib:s}),this.Tb.ht({ot:this.aM,ct:i.lineWidth,Zt:i.lineStyle,nb:i.lineVisible?i.lineType:void 0,sb:i.pointMarkersVisible?i.pointMarkersRadius||i.lineWidth/2+2:void 0,ub:n,xb:e,Sb:r,lt:this.lM,ib:s})}}const we={type:\\"Baseline\\",isBuiltIn:!0,defaultOptions:{baseValue:{type:\\"price\\",price:0},relativeGradient:!1,topFillColor1:\\"rgba(38, 166, 154, 0.28)\\",topFillColor2:\\"rgba(38, 166, 154, 0.05)\\",topLineColor:\\"rgba(38, 166, 154, 1)\\",bottomFillColor1:\\"rgba(239, 83, 80, 0.05)\\",bottomFillColor2:\\"rgba(239, 83, 80, 0.28)\\",bottomLineColor:\\"rgba(239, 83, 80, 1)\\",lineWidth:3,lineStyle:0,lineType:0,lineVisible:!0,crosshairMarkerVisible:!0,crosshairMarkerRadius:4,crosshairMarkerBorderColor:\\"\\",crosshairMarkerBorderWidth:2,crosshairMarkerBackgroundColor:\\"\\",lastPriceAnimation:0,pointMarkersVisible:!1},YM:(t,i)=>new me(t,i)};class ge extends de{constructor(){super(...arguments),this.yb=new fe}fb(t,i){return this.yb.pb(t,{wb:i.eh,gb:\\"\\",Mb:\\"\\",bb:i.rh,xb:this.rt?.xb??0,Sb:t.bitmapSize.height})}}class Me extends Ks{constructor(t,i){super(t,i),this.cM=new C,this.Rb=new ge,this.Db=new ne,this.cM.nt([this.Rb,this.Db])}tb(t,i,n){return{...this.QM(t,i),...n.gh(t)}}wM(){const t=this.ee.N();if(null===this.lM||0===this.aM.length)return;let i;if(t.relativeGradient){i=this.aM[this.lM.from].ut;for(let t=this.lM.from;t<this.lM.to;t++){const n=this.aM[t];n.ut<i&&(i=n.ut)}}this.Rb.ht({nb:t.lineType,ot:this.aM,Zt:t.lineStyle,ct:t.lineWidth,ub:null,xb:i,cb:t.invertFilledArea,lt:this.lM,ib:this.re.Bt().ul()}),this.Db.ht({nb:t.lineVisible?t.lineType:void 0,ot:this.aM,Zt:t.lineStyle,ct:t.lineWidth,lt:this.lM,ib:this.re.Bt().ul(),sb:t.pointMarkersVisible?t.pointMarkersRadius||t.lineWidth/2+2:void 0})}}const be={type:\\"Area\\",isBuiltIn:!0,defaultOptions:{topColor:\\"rgba( 46, 220, 135, 0.4)\\",bottomColor:\\"rgba( 40, 221, 100, 0)\\",invertFilledArea:!1,relativeGradient:!1,lineColor:\\"#33D778\\",lineStyle:0,lineWidth:3,lineType:0,lineVisible:!0,crosshairMarkerVisible:!0,crosshairMarkerRadius:4,crosshairMarkerBorderColor:\\"\\",crosshairMarkerBorderWidth:2,crosshairMarkerBackgroundColor:\\"\\",lastPriceAnimation:0,pointMarkersVisible:!1},YM:(t,i)=>new Me(t,i)};class xe extends y{constructor(){super(...arguments),this.qt=null,this.Ib=0,this.Eb=0}ht(t){this.qt=t}et({context:t,horizontalPixelRatio:i,verticalPixelRatio:n}){if(null===this.qt||0===this.qt.Un.length||null===this.qt.lt)return;if(this.Ib=this.Vb(i),this.Ib>=2){Math.max(1,Math.floor(i))%2!=this.Ib%2&&this.Ib--}this.Eb=this.qt.Bb?Math.min(this.Ib,Math.floor(i)):this.Ib;let s=null;const e=this.Eb<=this.Ib&&this.qt.ul>=Math.floor(1.5*i);for(let r=this.qt.lt.from;r<this.qt.lt.to;++r){const h=this.qt.Un[r];s!==h.th&&(t.fillStyle=h.th,s=h.th);const a=Math.floor(.5*this.Eb),l=Math.round(h._t*i),o=l-a,_=this.Eb,u=o+_-1,c=Math.min(h.Xo,h.Jo),d=Math.max(h.Xo,h.Jo),f=Math.round(c*n)-a,p=Math.round(d*n)+a,v=Math.max(p-f,this.Eb);t.fillRect(o,f,_,v);const m=Math.ceil(1.5*this.Ib);if(e){if(this.qt.Ab){const i=l-m;let s=Math.max(f,Math.round(h.Go*n)-a),e=s+_-1;e>f+v-1&&(e=f+v-1,s=e-_+1),t.fillRect(i,s,o-i,e-s+1)}const i=l+m;let s=Math.max(f,Math.round(h.Qo*n)-a),e=s+_-1;e>f+v-1&&(e=f+v-1,s=e-_+1),t.fillRect(u+1,s,i-u,e-s+1)}}}Vb(t){const i=Math.floor(t);return Math.max(i,Math.floor(function(t,i){return Math.floor(.3*t*i)}(a(this.qt).ul,t)))}}class Se extends ms{constructor(t,i){super(t,i,!1)}mM(t,i,n){i.mc(this.aM,m(this.lM)),t.Zo(this.aM,n,m(this.lM))}zb(t,i,n){return{wt:t,Hr:i.Wt[0],Ur:i.Wt[1],$r:i.Wt[2],jr:i.Wt[3],_t:NaN,Go:NaN,Xo:NaN,Jo:NaN,Qo:NaN}}pM(){const t=this.ee.ga();this.aM=this.ee.Na().Dh().map((i=>this.tb(i.$n,i,t)))}}class Ce extends Se{constructor(){super(...arguments),this.cM=new xe}tb(t,i,n){return{...this.zb(t,i,n),...n.gh(t)}}wM(){const t=this.ee.N();this.cM.ht({Un:this.aM,ul:this.re.Bt().ul(),Ab:t.openVisible,Bb:t.thinBars,lt:this.lM})}}const ye={type:\\"Bar\\",isBuiltIn:!0,defaultOptions:{upColor:\\"#26a69a\\",downColor:\\"#ef5350\\",openVisible:!0,thinBars:!0},YM:(t,i)=>new Ce(t,i)};class Pe extends y{constructor(){super(...arguments),this.qt=null,this.Ib=0}ht(t){this.qt=t}et(t){if(null===this.qt||0===this.qt.Un.length||null===this.qt.lt)return;const{horizontalPixelRatio:i}=t;if(this.Ib=function(t,i){if(t>=2.5&&t<=4)return Math.floor(3*i);const n=1-.2*Math.atan(Math.max(4,t)-4)/(.5*Math.PI),s=Math.floor(t*n*i),e=Math.floor(t*i),r=Math.min(s,e);return Math.max(Math.floor(i),r)}(this.qt.ul,i),this.Ib>=2){Math.floor(i)%2!=this.Ib%2&&this.Ib--}const n=this.qt.Un;this.qt.Lb&&this.Ob(t,n,this.qt.lt),this.qt.Mi&&this.gm(t,n,this.qt.lt);const s=this.Nb(i);(!this.qt.Mi||this.Ib>2*s)&&this.Fb(t,n,this.qt.lt)}Ob(t,i,n){if(null===this.qt)return;const{context:s,horizontalPixelRatio:e,verticalPixelRatio:r}=t;let h=\\"\\",a=Math.min(Math.floor(e),Math.floor(this.qt.ul*e));a=Math.max(Math.floor(e),Math.min(a,this.Ib));const l=Math.floor(.5*a);let o=null;for(let t=n.from;t<n.to;t++){const n=i[t];n.nh!==h&&(s.fillStyle=n.nh,h=n.nh);const _=Math.round(Math.min(n.Go,n.Qo)*r),u=Math.round(Math.max(n.Go,n.Qo)*r),c=Math.round(n.Xo*r),d=Math.round(n.Jo*r);let f=Math.round(e*n._t)-l;const p=f+a-1;null!==o&&(f=Math.max(o+1,f),f=Math.min(f,p));const v=p-f+1;s.fillRect(f,c,v,_-c),s.fillRect(f,u+1,v,d-u),o=p}}Nb(t){let i=Math.floor(1*t);this.Ib<=2*i&&(i=Math.floor(.5*(this.Ib-1)));const n=Math.max(Math.floor(t),i);return this.Ib<=2*n?Math.max(Math.floor(t),Math.floor(1*t)):n}gm(t,i,n){if(null===this.qt)return;const{context:s,horizontalPixelRatio:e,verticalPixelRatio:r}=t;let h=\\"\\";const a=this.Nb(e);let l=null;for(let t=n.from;t<n.to;t++){const n=i[t];n.ih!==h&&(s.fillStyle=n.ih,h=n.ih);let o=Math.round(n._t*e)-Math.floor(.5*this.Ib);const _=o+this.Ib-1,u=Math.round(Math.min(n.Go,n.Qo)*r),c=Math.round(Math.max(n.Go,n.Qo)*r);if(null!==l&&(o=Math.max(l+1,o),o=Math.min(o,_)),this.qt.ul*e>2*a)E(s,o,u,_-o+1,c-u+1,a);else{const t=_-o+1;s.fillRect(o,u,t,c-u+1)}l=_}}Fb(t,i,n){if(null===this.qt)return;const{context:s,horizontalPixelRatio:e,verticalPixelRatio:r}=t;let h=\\"\\";const a=this.Nb(e);for(let t=n.from;t<n.to;t++){const n=i[t];let l=Math.round(Math.min(n.Go,n.Qo)*r),o=Math.round(Math.max(n.Go,n.Qo)*r),_=Math.round(n._t*e)-Math.floor(.5*this.Ib),u=_+this.Ib-1;if(n.th!==h){const t=n.th;s.fillStyle=t,h=t}this.qt.Mi&&(_+=a,l+=a,u-=a,o-=a),l>o||s.fillRect(_,l,u-_+1,o-l+1)}}}class ke extends Se{constructor(){super(...arguments),this.cM=new Pe}tb(t,i,n){return{...this.zb(t,i,n),...n.gh(t)}}wM(){const t=this.ee.N();this.cM.ht({Un:this.aM,ul:this.re.Bt().ul(),Lb:t.wickVisible,Mi:t.borderVisible,lt:this.lM})}}const Te={type:\\"Candlestick\\",isBuiltIn:!0,defaultOptions:{upColor:\\"#26a69a\\",downColor:\\"#ef5350\\",wickVisible:!0,borderVisible:!0,borderColor:\\"#378658\\",borderUpColor:\\"#26a69a\\",borderDownColor:\\"#ef5350\\",wickColor:\\"#737375\\",wickUpColor:\\"#26a69a\\",wickDownColor:\\"#ef5350\\"},YM:(t,i)=>new ke(t,i)};class Re extends y{constructor(){super(...arguments),this.qt=null,this.Wb=[]}ht(t){this.qt=t,this.Wb=[]}et({context:t,horizontalPixelRatio:i,verticalPixelRatio:n}){if(null===this.qt||0===this.qt.ot.length||null===this.qt.lt)return;this.Wb.length||this.Hb(i);const s=Math.max(1,Math.floor(n)),e=Math.round(this.qt.Ub*n)-Math.floor(s/2),r=e+s;for(let i=this.qt.lt.from;i<this.qt.lt.to;i++){const h=this.qt.ot[i],a=this.Wb[i-this.qt.lt.from],l=Math.round(h.ut*n);let o,_;t.fillStyle=h.th,l<=e?(o=l,_=r):(o=e,_=l-Math.floor(s/2)+s),t.fillRect(a.Aa,o,a.bi-a.Aa+1,_-o)}}Hb(t){if(null===this.qt||0===this.qt.ot.length||null===this.qt.lt)return void(this.Wb=[]);const i=Math.ceil(this.qt.ul*t)<=1?0:Math.max(1,Math.floor(t)),n=Math.round(this.qt.ul*t)-i;this.Wb=new Array(this.qt.lt.to-this.qt.lt.from);for(let i=this.qt.lt.from;i<this.qt.lt.to;i++){const s=this.qt.ot[i],e=Math.round(s._t*t);let r,h;if(n%2){const t=(n-1)/2;r=e-t,h=e+t}else{const t=n/2;r=e-t,h=e+t-1}this.Wb[i-this.qt.lt.from]={Aa:r,bi:h,$b:e,oe:s._t*t,wt:s.wt}}for(let t=this.qt.lt.from+1;t<this.qt.lt.to;t++){const n=this.Wb[t-this.qt.lt.from],s=this.Wb[t-this.qt.lt.from-1];n.wt===s.wt+1&&(n.Aa-s.bi!==i+1&&(s.$b>s.oe?s.bi=n.Aa-i-1:n.Aa=s.bi+i+1))}let s=Math.ceil(this.qt.ul*t);for(let t=this.qt.lt.from;t<this.qt.lt.to;t++){const i=this.Wb[t-this.qt.lt.from];i.bi<i.Aa&&(i.bi=i.Aa);const n=i.bi-i.Aa+1;s=Math.min(n,s)}if(i>0&&s<4)for(let t=this.qt.lt.from;t<this.qt.lt.to;t++){const i=this.Wb[t-this.qt.lt.from];i.bi-i.Aa+1>s&&(i.$b>i.oe?i.bi-=1:i.Aa+=1)}}}class De extends Ks{constructor(){super(...arguments),this.cM=new Re}tb(t,i,n){return{...this.QM(t,i),...n.gh(t)}}wM(){const t={ot:this.aM,ul:this.re.Bt().ul(),lt:this.lM,Ub:this.ee.Ft().Nt(this.ee.N().base,a(this.ee.zt()).Wt)};this.cM.ht(t)}}const Ie={type:\\"Histogram\\",isBuiltIn:!0,defaultOptions:{color:\\"#26a69a\\",base:0},YM:(t,i)=>new De(t,i)};class Ee{constructor(t,i){this.yt=t,this.jb=i,this.qb()}detach(){this.yt.detachPrimitive(this.jb)}getPane(){return this.yt}applyOptions(t){this.jb.cr?.(t)}qb(){this.yt.attachPrimitive(this.jb)}}const Ve={visible:!0,horzAlign:\\"center\\",vertAlign:\\"center\\",lines:[]},Be={color:\\"rgba(0, 0, 0, 0.5)\\",fontSize:48,fontFamily:w,fontStyle:\\"\\",text:\\"\\"};class Ae{constructor(t){this.Yb=new Map,this.qt=t}draw(t){t.useMediaCoordinateSpace((t=>{if(!this.qt.visible)return;const{context:i,mediaSize:n}=t;let s=0;for(const t of this.qt.lines){if(0===t.text.length)continue;i.font=t.k;const e=this.Kb(i,t.text);e>n.width?t.Rc=n.width/e:t.Rc=1,s+=t.lineHeight*t.Rc}let e=0;switch(this.qt.vertAlign){case\\"top\\":e=0;break;case\\"center\\":e=Math.max((n.height-s)/2,0);break;case\\"bottom\\":e=Math.max(n.height-s,0)}for(const t of this.qt.lines){i.save(),i.fillStyle=t.color;let s=0;switch(this.qt.horzAlign){case\\"left\\":i.textAlign=\\"left\\",s=t.lineHeight/2;break;case\\"center\\":i.textAlign=\\"center\\",s=n.width/2;break;case\\"right\\":i.textAlign=\\"right\\",s=n.width-1-t.lineHeight/2}i.translate(s,e),i.textBaseline=\\"top\\",i.font=t.k,i.scale(t.Rc,t.Rc),i.fillText(t.text,0,t.Zb),i.restore(),e+=t.lineHeight*t.Rc}}))}Kb(t,i){const n=this.Gb(t.font);let s=n.get(i);return void 0===s&&(s=t.measureText(i).width,n.set(i,s)),s}Gb(t){let i=this.Yb.get(t);return void 0===i&&(i=new Map,this.Yb.set(t,i)),i}}class ze{constructor(t){this.yn=Oe(t)}Pt(t){this.yn=Oe(t)}renderer(){return new Ae(this.yn)}}function Le(t){return{...t,k:g(t.fontSize,t.fontFamily,t.fontStyle),lineHeight:t.lineHeight||1.2*t.fontSize,Zb:0,Rc:0}}function Oe(t){return{...t,lines:t.lines.map(Le)}}function Ne(t){return{...Be,...t}}function Fe(t){return{...Ve,...t,lines:t.lines?.map(Ne)??[]}}class We{constructor(t){this.yn=Fe(t),this.Xb=[new ze(this.yn)]}updateAllViews(){this.Xb.forEach((t=>t.Pt(this.yn)))}paneViews(){return this.Xb}attached({requestUpdate:t}){this.Jb=t}detached(){this.Jb=void 0}cr(t){this.yn=Fe({...this.yn,...t}),this.Jb&&this.Jb()}}const He={alpha:1,padding:0};class Ue{constructor(t){this.qt=t}draw(t){t.useMediaCoordinateSpace((t=>{const i=t.context,n=this.Qb(this.qt,t.mediaSize);n&&this.qt.tx&&(i.globalAlpha=this.qt.alpha??1,i.drawImage(this.qt.tx,n._t,n.ut,n.nn,n.$t))}))}Qb(t,i){const{maxHeight:n,maxWidth:s,ix:e,nx:r,padding:h}=t,a=Math.round(i.width/2),l=Math.round(i.height/2),o=h??0;let _=i.width-2*o,u=i.height-2*o;n&&(u=Math.min(u,n)),s&&(_=Math.min(_,s));const c=_/r,d=u/e,f=Math.min(c,d),p=r*f,v=e*f;return{_t:a-.5*p,ut:l-.5*v,$t:v,nn:p}}}class $e{constructor(t){this.sx=null,this.hx=0,this.lx=0,this.yn=t,this.M=je(this.yn,this.sx,this.hx,this.lx)}ox(t){void 0!==t._x&&(this.hx=t._x),void 0!==t.ux&&(this.lx=t.ux),void 0!==t.vx&&(this.sx=t.vx),this.Pt()}mx(t){this.yn=t,this.Pt()}zOrder(){return\\"bottom\\"}Pt(){this.M=je(this.yn,this.sx,this.hx,this.lx)}renderer(){return new Ue(this.M)}}function je(t,i,n,s){return{...t,tx:i,nx:n,ix:s}}function qe(t){return{...He,...t}}class Ye{constructor(t,i){this.wx=null,this.gx=t,this.yn=qe(i),this.Xb=[new $e(this.yn)]}updateAllViews(){this.Xb.forEach((t=>t.Pt()))}paneViews(){return this.Xb}attached(t){const{requestUpdate:i}=t;this.Mx=i,this.wx=new Image,this.wx.onload=()=>{const t=this.wx?.naturalHeight??1,i=this.wx?.naturalWidth??1;this.Xb.forEach((n=>n.ox({ux:t,_x:i,vx:this.wx}))),this.Mx&&this.Mx()},this.wx.src=this.gx}detached(){this.Mx=void 0,this.wx=null}cr(t){this.yn=qe({...this.yn,...t}),this.bx(),this.Jb&&this.Jb()}Jb(){this.Mx&&this.Mx()}bx(){this.Xb.forEach((t=>t.mx(this.yn)))}}class Ke{constructor(t,i){this.ee=t,this.Zh=i,this.qb()}detach(){this.ee.detachPrimitive(this.Zh)}getSeries(){return this.ee}applyOptions(t){this.Zh&&this.Zh.cr&&this.Zh.cr(t)}qb(){this.ee.attachPrimitive(this.Zh)}}const Ze={autoScale:!0,zOrder:\\"normal\\"};function Ge(t,i){return ti(Math.min(Math.max(t,12),30)*i)}function Xe(t,i){switch(t){case\\"arrowDown\\":case\\"arrowUp\\":return Ge(i,1);case\\"circle\\":return Ge(i,.8);case\\"square\\":return Ge(i,.7)}}function Je(t){return function(t){const i=Math.ceil(t);return i%2!=0?i-1:i}(Ge(t,1))}function Qe(t){return Math.max(Ge(t,.1),3)}function tr(t,i,n){return i?t:n?Math.ceil(t/2):0}function ir(t,i,n,s){const e=(Xe(\\"arrowUp\\",s)-1)/2*n.xx,r=(ti(s/2)-1)/2*n.xx;i.beginPath(),t?(i.moveTo(n._t-e,n.ut),i.lineTo(n._t,n.ut-e),i.lineTo(n._t+e,n.ut),i.lineTo(n._t+r,n.ut),i.lineTo(n._t+r,n.ut+e),i.lineTo(n._t-r,n.ut+e),i.lineTo(n._t-r,n.ut)):(i.moveTo(n._t-e,n.ut),i.lineTo(n._t,n.ut+e),i.lineTo(n._t+e,n.ut),i.lineTo(n._t+r,n.ut),i.lineTo(n._t+r,n.ut-e),i.lineTo(n._t-r,n.ut-e),i.lineTo(n._t-r,n.ut)),i.fill()}function nr(t,i,n,s,e,r){const h=(Xe(\\"arrowUp\\",s)-1)/2,a=(ti(s/2)-1)/2;if(e>=i-a-2&&e<=i+a+2&&r>=(t?n:n-h)-2&&r<=(t?n+h:n)+2)return!0;return(()=>{if(e<i-h-3||e>i+h+3||r<(t?n-h-3:n)||r>(t?n:n+h+3))return!1;const s=Math.abs(e-i);return Math.abs(r-n)+3>=s/2})()}class sr{constructor(){this.qt=null,this.$s=new it,this.F=-1,this.W=\\"\\",this.qv=\\"\\",this.Sx=\\"normal\\"}ht(t){this.qt=t}js(t,i,n){this.F===t&&this.W===i||(this.F=t,this.W=i,this.qv=g(t,i),this.$s.Os()),this.Sx=n}Qs(t,i){if(null===this.qt||null===this.qt.lt)return null;for(let n=this.qt.lt.from;n<this.qt.lt.to;n++){const s=this.qt.ot[n];if(s&&rr(s,t,i))return{zOrder:\\"normal\\",externalId:s.te??\\"\\"}}return null}draw(t){\\"aboveSeries\\"!==this.Sx&&t.useBitmapCoordinateSpace((t=>{this.et(t)}))}drawBackground(t){\\"aboveSeries\\"===this.Sx&&t.useBitmapCoordinateSpace((t=>{this.et(t)}))}et({context:t,horizontalPixelRatio:i,verticalPixelRatio:n}){if(null!==this.qt&&null!==this.qt.lt){t.textBaseline=\\"middle\\",t.font=this.qv;for(let s=this.qt.lt.from;s<this.qt.lt.to;s++){const e=this.qt.ot[s];void 0!==e.ri&&(e.ri.nn=this.$s.Ii(t,e.ri.Cx),e.ri.$t=this.F,e.ri._t=e._t-e.ri.nn/2),er(e,t,i,n)}}}}function er(t,i,n,s){i.fillStyle=t.R,void 0!==t.ri&&function(t,i,n,s,e,r){t.save(),t.scale(e,r),t.fillText(i,n,s),t.restore()}(i,t.ri.Cx,t.ri._t,t.ri.ut,n,s),function(t,i,n){if(0===t.yh)return;switch(t.yx){case\\"arrowDown\\":return void ir(!1,i,n,t.yh);case\\"arrowUp\\":return void ir(!0,i,n,t.yh);case\\"circle\\":return void function(t,i,n){const s=(Xe(\\"circle\\",n)-1)/2;t.beginPath(),t.arc(i._t,i.ut,s*i.xx,0,2*Math.PI,!1),t.fill()}(i,n,t.yh);case\\"square\\":return void function(t,i,n){const s=Xe(\\"square\\",n),e=(s-1)*i.xx/2,r=i._t-e,h=i.ut-e;t.fillRect(r,h,s*i.xx,s*i.xx)}(i,n,t.yh)}t.yx}(t,i,function(t,i,n){const s=Math.max(1,Math.floor(i))%2/2;return{_t:Math.round(t._t*i)+s,ut:t.ut*n,xx:i}}(t,n,s))}function rr(t,i,n){return!(void 0===t.ri||!function(t,i,n,s,e,r){const h=s/2;return e>=t&&e<=t+n&&r>=i-h&&r<=i+h}(t.ri._t,t.ri.ut,t.ri.nn,t.ri.$t,i,n))||function(t,i,n){if(0===t.yh)return!1;switch(t.yx){case\\"arrowDown\\":return nr(!0,t._t,t.ut,t.yh,i,n);case\\"arrowUp\\":return nr(!1,t._t,t.ut,t.yh,i,n);case\\"circle\\":return function(t,i,n,s,e){const r=2+Xe(\\"circle\\",n)/2,h=t-s,a=i-e;return Math.sqrt(h*h+a*a)<=r}(t._t,t.ut,t.yh,i,n);case\\"square\\":return function(t,i,n,s,e){const r=Xe(\\"square\\",n),h=(r-1)/2,a=t-h,l=i-h;return s>=a&&s<=a+r&&e>=l&&e<=l+r}(t._t,t.ut,t.yh,i,n)}}(t,i,n)}function hr(t){return\\"atPriceTop\\"===t||\\"atPriceBottom\\"===t||\\"atPriceMiddle\\"===t}function ar(t,i,n,s,e,r,h,l){const o=function(t,i,n){if(hr(i.position)&&void 0!==i.price)return i.price;if(\\"value\\"in(s=t)&&\\"number\\"==typeof s.value)return t.value;var s;if(function(t){return\\"open\\"in t&&\\"high\\"in t&&\\"low\\"in t&&\\"close\\"in t}(t)){if(\\"inBar\\"===i.position)return t.close;if(\\"aboveBar\\"===i.position)return n?t.low:t.high;if(\\"belowBar\\"===i.position)return n?t.high:t.low}}(n,i,h.priceScale().options().invertScale);if(void 0===o)return;const _=hr(i.position),c=l.timeScale(),d=u(i.size)?Math.max(i.size,0):1,f=Je(c.options().barSpacing)*d,p=f/2;t.yh=f;switch(i.position){case\\"inBar\\":case\\"atPriceMiddle\\":return t.ut=a(h.priceToCoordinate(o)),void(void 0!==t.ri&&(t.ri.ut=t.ut+p+r+.6*e));case\\"aboveBar\\":case\\"atPriceTop\\":{const i=_?0:s.Px;return t.ut=a(h.priceToCoordinate(o))-p-i,void 0!==t.ri&&(t.ri.ut=t.ut-p-.6*e,s.Px+=1.2*e),void(_||(s.Px+=f+r))}case\\"belowBar\\":case\\"atPriceBottom\\":{const i=_?0:s.kx;return t.ut=a(h.priceToCoordinate(o))+p+i,void 0!==t.ri&&(t.ri.ut=t.ut+p+r+.6*e,s.kx+=1.2*e),void(_||(s.kx+=f+r))}}}class lr{constructor(t,i,n){this.Tx=[],this.St=!0,this.Rx=!0,this.Xt=new sr,this.ye=t,this.zv=i,this.qt={ot:[],lt:null},this.yn=n}renderer(){if(!this.ye.options().visible)return null;this.St&&this.Dx();const t=this.zv.options().layout;return this.Xt.js(t.fontSize,t.fontFamily,this.yn.zOrder),this.Xt.ht(this.qt),this.Xt}Ix(t){this.Tx=t,this.Pt(\\"data\\")}Pt(t){this.St=!0,\\"data\\"===t&&(this.Rx=!0)}Ex(t){this.St=!0,this.yn=t}zOrder(){return\\"aboveSeries\\"===this.yn.zOrder?\\"top\\":this.yn.zOrder}Dx(){const t=this.zv.timeScale(),i=this.Tx;this.Rx&&(this.qt.ot=i.map((t=>({wt:t.time,_t:0,ut:0,yh:0,yx:t.shape,R:t.color,te:t.id,Vx:t.Vx,ri:void 0}))),this.Rx=!1);const n=this.zv.options().layout;this.qt.lt=null;const s=t.getVisibleLogicalRange();if(null===s)return;const e=new Ti(Math.floor(s.from),Math.ceil(s.to));if(null===this.ye.data()[0])return;if(0===this.qt.ot.length)return;let r=NaN;const h=Qe(t.options().barSpacing),l={Px:h,kx:h};this.qt.lt=vs(this.qt.ot,e,!0);for(let s=this.qt.lt.from;s<this.qt.lt.to;s++){const e=i[s];e.time!==r&&(l.Px=h,l.kx=h,r=e.time);const o=this.qt.ot[s];o._t=a(t.logicalToCoordinate(e.time)),void 0!==e.text&&e.text.length>0&&(o.ri={Cx:e.text,_t:0,ut:0,nn:0,$t:0});const _=this.ye.dataByIndex(e.time,0);null!==_&&ar(o,e,_,l,n.fontSize,h,this.ye,this.zv)}this.St=!1}}function or(t){return{...Ze,...t}}class _r{constructor(t){this.$h=null,this.Tx=[],this.Bx=[],this.Ax=null,this.ye=null,this.zv=null,this.zx=!0,this.Lx=null,this.Ox=null,this.Nx=null,this.Fx=!0,this.yn=or(t)}attached(t){this.Wx(),this.zv=t.chart,this.ye=t.series,this.$h=new lr(this.ye,a(this.zv),this.yn),this.Mx=t.requestUpdate,this.ye.subscribeDataChanged((t=>this.IM(t))),this.Fx=!0,this.Jb()}Jb(){this.Mx&&this.Mx()}detached(){this.ye&&this.Ax&&this.ye.unsubscribeDataChanged(this.Ax),this.zv=null,this.ye=null,this.$h=null,this.Ax=null}Ix(t){this.Fx=!0,this.Tx=t,this.Wx(),this.zx=!0,this.Ox=null,this.Jb()}Hx(){return this.Tx}paneViews(){return this.$h?[this.$h]:[]}updateAllViews(){this.Ux()}hitTest(t,i){return this.$h?this.$h.renderer()?.Qs(t,i)??null:null}autoscaleInfo(t,i){if(this.yn.autoScale&&this.$h){const t=this.$x();if(t)return{priceRange:null,margins:t}}return null}cr(t){this.yn=or({...this.yn,...t}),this.Jb&&this.Jb()}$x(){const t=a(this.zv).timeScale().options().barSpacing;if(this.zx||t!==this.Nx){if(this.Nx=t,this.Tx.length>0){const i=Qe(t),n=1.5*Je(t)+2*i,s=this.jx();this.Lx={above:tr(n,s.aboveBar,s.inBar),below:tr(n,s.belowBar,s.inBar)}}else this.Lx=null;this.zx=!1}return this.Lx}jx(){return null===this.Ox&&(this.Ox=this.Tx.reduce(((t,i)=>(t[i.position]||(t[i.position]=!0),t)),{inBar:!1,aboveBar:!1,belowBar:!1,atPriceTop:!1,atPriceBottom:!1,atPriceMiddle:!1})),this.Ox}Wx(){if(!this.Fx||!this.zv||!this.ye)return;const t=this.zv.timeScale(),i=this.ye?.data();if(null==t.getVisibleLogicalRange()||!this.ye||0===i.length)return void(this.Bx=[]);const n=t.timeToIndex(a(i[0].time),!0);this.Bx=this.Tx.map(((i,s)=>{const e=t.timeToIndex(i.time,!0),r=e<n?1:-1,h=a(this.ye).dataByIndex(e,r),l={time:t.timeToIndex(a(h).time,!1),position:i.position,shape:i.shape,color:i.color,id:i.id,Vx:s,text:i.text,size:i.size,price:i.price,Gr:i.time};if(\\"atPriceTop\\"===i.position||\\"atPriceBottom\\"===i.position||\\"atPriceMiddle\\"===i.position){if(void 0===i.price)throw new Error(`Price is required for position ${i.position}`);return{...l,position:i.position,price:i.price}}return{...l,position:i.position,price:i.price}})),this.Fx=!1}Ux(t){this.$h&&(this.Wx(),this.$h.Ix(this.Bx),this.$h.Ex(this.yn),this.$h.Pt(t))}IM(t){this.Fx=!0,this.Jb()}}class ur extends Ke{constructor(t,i,n){super(t,i),n&&this.setMarkers(n)}setMarkers(t){this.Zh.Ix(t)}markers(){return this.Zh.Hx()}}class cr{constructor(t){this.Tx=new Map,this.qx=t}Yx(t,i,n){if(this.Kx(i),void 0!==n){const s=window.setTimeout((()=>{this.Tx.delete(i),this.Zx()}),n),e={...t,Gx:s,Xx:Date.now()+n};this.Tx.set(i,e)}else this.Tx.set(i,{...t,Gx:void 0,Xx:void 0});this.Zx()}Kx(t){const i=this.Tx.get(t);i&&void 0!==i.Gx&&window.clearTimeout(i.Gx),this.Tx.delete(t),this.Zx()}Jx(){for(const[t]of this.Tx)this.Kx(t)}Qx(){const t=Date.now(),i=[];for(const[n,s]of this.Tx)!s.Xx||s.Xx>t?i.push({time:s.time,sign:s.sign,value:s.value}):this.Kx(n);return i}tS(t){this.qx=t}Zx(){this.qx&&this.qx()}}const dr={positiveColor:\\"#22AB94\\",negativeColor:\\"#F7525F\\",updateVisibilityDuration:5e3};class fr{constructor(t,i,n,s){this.qt=t,this.iS=i,this.nS=n,this.sS=s}draw(t){t.useBitmapCoordinateSpace((t=>{const i=t.context,n=Math.max(1,Math.floor(t.horizontalPixelRatio))%2/2,s=4*t.verticalPixelRatio+n;this.qt.forEach((e=>{const r=Math.round(e._t*t.horizontalPixelRatio)+n;i.beginPath();const h=this.eS(e.rS);i.fillStyle=h,i.arc(r,e.ut*t.verticalPixelRatio,s,0,2*Math.PI,!1),i.fill(),e.rS&&(i.strokeStyle=h,i.lineWidth=Math.floor(2*t.horizontalPixelRatio),i.beginPath(),i.moveTo((e._t-4.7)*t.horizontalPixelRatio+n,(e.ut-7*e.rS)*t.verticalPixelRatio),i.lineTo(e._t*t.horizontalPixelRatio+n,(e.ut-7*e.rS-7*e.rS*.5)*t.verticalPixelRatio),i.lineTo((e._t+4.7)*t.horizontalPixelRatio+n,(e.ut-7*e.rS)*t.verticalPixelRatio),i.stroke())}))}))}eS(t){return 0===t?this.iS:t>0?this.sS:this.nS}}class pr{constructor(t,i,n){this.qt=[],this.ye=t,this.Jh=i,this.yn=n}Pt(t){this.qt=t.map((t=>{const i=this.ye.priceToCoordinate(t.value);if(null===i)return null;return{_t:a(this.Jh.timeToCoordinate(t.time)),ut:i,rS:t.sign}})).filter(v)}renderer(){const t=function(t,i){return function(t,i){return\\"Area\\"===i}(0,i)?t.lineColor:t.color}(this.ye.options(),this.ye.seriesType());return new fr(this.qt,t,this.yn.negativeColor,this.yn.positiveColor)}}function vr(t,i){return\\"Line\\"===i||\\"Area\\"===i}class mr{constructor(t){this.zv=void 0,this.ye=void 0,this.Xb=[],this.cu=null,this.hS=new Map,this.aS=new cr((()=>this.Jb())),this.yn={...dr,...t}}cr(t){this.yn={...this.yn,...t},this.Jb()}Ix(t){this.aS.Jx();const i=this.cu;i&&t.forEach((t=>{this.aS.Yx(t,i.key(t.time))}))}Hx(){return this.aS.Qx()}Jb(){this.Mx?.()}attached(t){const{chart:i,series:n,requestUpdate:s,horzScaleBehavior:e}=t;this.zv=i,this.ye=n,this.cu=e;const r=this.ye.seriesType();if(\\"Area\\"!==r&&\\"Line\\"!==r)throw new Error(\\"UpDownMarkersPrimitive is only supported for Area and Line series types\\");this.Xb=[new pr(this.ye,this.zv.timeScale(),this.yn)],this.Mx=s,this.Jb()}detached(){this.zv=void 0,this.ye=void 0,this.Mx=void 0}Gv(){return h(this.zv)}F_(){return h(this.ye)}updateAllViews(){this.Xb.forEach((t=>t.Pt(this.Hx())))}paneViews(){return this.Xb}ht(t){if(!this.ye)throw new Error(\\"Primitive not attached to series\\");const i=this.ye.seriesType();this.hS.clear();const n=this.cu;n&&t.forEach((t=>{Jn(t)&&vr(0,i)&&this.hS.set(n.key(t.time),t.value)})),h(this.ye).setData(t)}Pt(t,i){if(!this.ye||!this.cu)throw new Error(\\"Primitive not attached to series\\");const n=this.ye.seriesType(),s=this.cu.key(t.time);if(Xn(t)&&this.hS.delete(s),Jn(t)&&vr(0,n)){const i=this.hS.get(s);i&&this.aS.Yx({time:t.time,value:t.value,sign:wr(t.value,i)},s,this.yn.updateVisibilityDuration)}h(this.ye).update(t,i)}lS(){this.aS.Jx()}}function wr(t,i){return t===i?0:t-i>0?1:-1}class gr extends Ke{setData(t){return this.Zh.ht(t)}update(t,i){return this.Zh.Pt(t,i)}markers(){return this.Zh.Hx()}setMarkers(t){return this.Zh.Ix(t)}clearMarkers(){return this.Zh.lS()}}const Mr={...t,color:\\"#2196f3\\"};var br=Object.freeze({__proto__:null,AreaSeries:be,BarSeries:ye,BaselineSeries:we,CandlestickSeries:Te,get ColorType(){return Li},get CrosshairMode(){return $},HistogramSeries:Ie,get LastPriceAnimationMode(){return Ai},LineSeries:ee,get LineStyle(){return n},get LineType(){return i},get MismatchDirection(){return kt},get PriceLineSource(){return zi},get PriceScaleMode(){return mi},get TickMarkType(){return Oi},get TrackingModeExitMode(){return Bi},createChart:function(t,i){return Ys(t,new rn,rn.pf(i))},createChartEx:Ys,createImageWatermark:function(t,i,n){return new Ee(t,new Ye(i,n))},createOptionsChart:function(t,i){return Ys(t,new ue,i)},createSeriesMarkers:function(t,i,n){const s=new ur(t,new _r(n??{}));return i&&s.setMarkers(i),s},createTextWatermark:function(t,i){return new Ee(t,new We(i))},createUpDownMarkers:function(t,i={}){return new gr(t,new mr(i))},createYieldCurveChart:function(t,i){const n=qs(t);return new oe(n,i)},customSeriesDefaultOptions:Mr,defaultHorzScaleBehavior:function(){return rn},isBusinessDay:Wi,isUTCTimestamp:Hi,version:function(){return\\"5.1.0\\"}});window.LightweightCharts=br}();\\n", "lightweight-charts.LICENSE.txt": "                                 Apache License\\n                           Version 2.0, January 2004\\n                        http://www.apache.org/licenses/\\n\\n   TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION\\n\\n   1. Definitions.\\n\\n      \\"License\\" shall mean the terms and conditions for use, reproduction,\\n      and distribution as defined by Sections 1 through 9 of this document.\\n\\n      \\"Licensor\\" shall mean the copyright owner or entity authorized by\\n      the copyright owner that is granting the License.\\n\\n      \\"Legal Entity\\" shall mean the union of the acting entity and all\\n      other entities that control, are controlled by, or are under common\\n      control with that entity. For the purposes of this definition,\\n      \\"control\\" means (i) the power, direct or indirect, to cause the\\n      direction or management of such entity, whether by contract or\\n      otherwise, or (ii) ownership of fifty percent (50%) or more of the\\n      outstanding shares, or (iii) beneficial ownership of such entity.\\n\\n      \\"You\\" (or \\"Your\\") shall mean an individual or Legal Entity\\n      exercising permissions granted by this License.\\n\\n      \\"Source\\" form shall mean the preferred form for making modifications,\\n      including but not limited to software source code, documentation\\n      source, and configuration files.\\n\\n      \\"Object\\" form shall mean any form resulting from mechanical\\n      transformation or translation of a Source form, including but\\n      not limited to compiled object code, generated documentation,\\n      and conversions to other media types.\\n\\n      \\"Work\\" shall mean the work of authorship, whether in Source or\\n      Object form, made available under the License, as indicated by a\\n      copyright notice that is included in or attached to the work\\n      (an example is provided in the Appendix below).\\n\\n      \\"Derivative Works\\" shall mean any work, whether in Source or Object\\n      form, that is based on (or derived from) the Work and for which the\\n      editorial revisions, annotations, elaborations, or other modifications\\n      represent, as a whole, an original work of authorship. For the purposes\\n      of this License, Derivative Works shall not include works that remain\\n      separable from, or merely link (or bind by name) to the interfaces of,\\n      the Work and Derivative Works thereof.\\n\\n      \\"Contribution\\" shall mean any work of authorship, including\\n      the original version of the Work and any modifications or additions\\n      to that Work or Derivative Works thereof, that is intentionally\\n      submitted to Licensor for inclusion in the Work by the copyright owner\\n      or by an individual or Legal Entity authorized to submit on behalf of\\n      the copyright owner. For the purposes of this definition, \\"submitted\\"\\n      means any form of electronic, verbal, or written communication sent\\n      to the Licensor or its representatives, including but not limited to\\n      communication on electronic mailing lists, source code control systems,\\n      and issue tracking systems that are managed by, or on behalf of, the\\n      Licensor for the purpose of discussing and improving the Work, but\\n      excluding communication that is conspicuously marked or otherwise\\n      designated in writing by the copyright owner as \\"Not a Contribution.\\"\\n\\n      \\"Contributor\\" shall mean Licensor and any individual or Legal Entity\\n      on behalf of whom a Contribution has been received by Licensor and\\n      subsequently incorporated within the Work.\\n\\n   2. Grant of Copyright License. Subject to the terms and conditions of\\n      this License, each Contributor hereby grants to You a perpetual,\\n      worldwide, non-exclusive, no-charge, royalty-free, irrevocable\\n      copyright license to reproduce, prepare Derivative Works of,\\n      publicly display, publicly perform, sublicense, and distribute the\\n      Work and such Derivative Works in Source or Object form.\\n\\n   3. Grant of Patent License. Subject to the terms and conditions of\\n      this License, each Contributor hereby grants to You a perpetual,\\n      worldwide, non-exclusive, no-charge, royalty-free, irrevocable\\n      (except as stated in this section) patent license to make, have made,\\n      use, offer to sell, sell, import, and otherwise transfer the Work,\\n      where such license applies only to those patent claims licensable\\n      by such Contributor that are necessarily infringed by their\\n      Contribution(s) alone or by combination of their Contribution(s)\\n      with the Work to which such Contribution(s) was submitted. If You\\n      institute patent litigation against any entity (including a\\n      cross-claim or counterclaim in a lawsuit) alleging that the Work\\n      or a Contribution incorporated within the Work constitutes direct\\n      or contributory patent infringement, then any patent licenses\\n      granted to You under this License for that Work shall terminate\\n      as of the date such litigation is filed.\\n\\n   4. Redistribution. You may reproduce and distribute copies of the\\n      Work or Derivative Works thereof in any medium, with or without\\n      modifications, and in Source or Object form, provided that You\\n      meet the following conditions:\\n\\n      (a) You must give any other recipients of the Work or\\n          Derivative Works a copy of this License; and\\n\\n      (b) You must cause any modified files to carry prominent notices\\n          stating that You changed the files; and\\n\\n      (c) You must retain, in the Source form of any Derivative Works\\n          that You distribute, all copyright, patent, trademark, and\\n          attribution notices from the Source form of the Work,\\n          excluding those notices that do not pertain to any part of\\n          the Derivative Works; and\\n\\n      (d) If the Work includes a \\"NOTICE\\" text file as part of its\\n          distribution, then any Derivative Works that You distribute must\\n          include a readable copy of the attribution notices contained\\n          within such NOTICE file, excluding those notices that do not\\n          pertain to any part of the Derivative Works, in at least one\\n          of the following places: within a NOTICE text file distributed\\n          as part of the Derivative Works; within the Source form or\\n          documentation, if provided along with the Derivative Works; or,\\n          within a display generated by the Derivative Works, if and\\n          wherever such third-party notices normally appear. The contents\\n          of the NOTICE file are for informational purposes only and\\n          do not modify the License. You may add Your own attribution\\n          notices within Derivative Works that You distribute, alongside\\n          or as an addendum to the NOTICE text from the Work, provided\\n          that such additional attribution notices cannot be construed\\n          as modifying the License.\\n\\n      You may add Your own copyright statement to Your modifications and\\n      may provide additional or different license terms and conditions\\n      for use, reproduction, or distribution of Your modifications, or\\n      for any such Derivative Works as a whole, provided Your use,\\n      reproduction, and distribution of the Work otherwise complies with\\n      the conditions stated in this License.\\n\\n   5. Submission of Contributions. Unless You explicitly state otherwise,\\n      any Contribution intentionally submitted for inclusion in the Work\\n      by You to the Licensor shall be under the terms and conditions of\\n      this License, without any additional terms or conditions.\\n      Notwithstanding the above, nothing herein shall supersede or modify\\n      the terms of any separate license agreement you may have executed\\n      with Licensor regarding such Contributions.\\n\\n   6. Trademarks. This License does not grant permission to use the trade\\n      names, trademarks, service marks, or product names of the Licensor,\\n      except as required for reasonable and customary use in describing the\\n      origin of the Work and reproducing the content of the NOTICE file.\\n\\n   7. Disclaimer of Warranty. Unless required by applicable law or\\n      agreed to in writing, Licensor provides the Work (and each\\n      Contributor provides its Contributions) on an \\"AS IS\\" BASIS,\\n      WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or\\n      implied, including, without limitation, any warranties or conditions\\n      of TITLE, NON-INFRINGEMENT, MERCHANTABILITY, or FITNESS FOR A\\n      PARTICULAR PURPOSE. You are solely responsible for determining the\\n      appropriateness of using or redistributing the Work and assume any\\n      risks associated with Your exercise of permissions under this License.\\n\\n   8. Limitation of Liability. In no event and under no legal theory,\\n      whether in tort (including negligence), contract, or otherwise,\\n      unless required by applicable law (such as deliberate and grossly\\n      negligent acts) or agreed to in writing, shall any Contributor be\\n      liable to You for damages, including any direct, indirect, special,\\n      incidental, or consequential damages of any character arising as a\\n      result of this License or out of the use or inability to use the\\n      Work (including but not limited to damages for loss of goodwill,\\n      work stoppage, computer failure or malfunction, or any and all\\n      other commercial damages or losses), even if such Contributor\\n      has been advised of the possibility of such damages.\\n\\n   9. Accepting Warranty or Additional Liability. While redistributing\\n      the Work or Derivative Works thereof, You may choose to offer,\\n      and charge a fee for, acceptance of support, warranty, indemnity,\\n      or other liability obligations and/or rights consistent with this\\n      License. However, in accepting such obligations, You may act only\\n      on Your own behalf and on Your sole responsibility, not on behalf\\n      of any other Contributor, and only if You agree to indemnify,\\n      defend, and hold each Contributor harmless for any liability\\n      incurred by, or claims asserted against, such Contributor by reason\\n      of your accepting any such warranty or additional liability.\\n\\n   END OF TERMS AND CONDITIONS\\n\\n   APPENDIX: How to apply the Apache License to your work.\\n\\n      To apply the Apache License to your work, attach the following\\n      boilerplate notice, with the fields enclosed by brackets \\"[]\\"\\n      replaced with your own identifying information. (Don\'t include\\n      the brackets!)  The text should be enclosed in the appropriate\\n      comment syntax for the file format. We also recommend that a\\n      file or class name and description of purpose be included on the\\n      same \\"printed page\\" as the copyright notice for easier\\n      identification within third-party archives.\\n\\n   Copyright 2023 TradingView, Inc.\\n\\n   Licensed under the Apache License, Version 2.0 (the \\"License\\");\\n   you may not use this file except in compliance with the License.\\n   You may obtain a copy of the License at\\n\\n       http://www.apache.org/licenses/LICENSE-2.0\\n\\n   Unless required by applicable law or agreed to in writing, software\\n   distributed under the License is distributed on an \\"AS IS\\" BASIS,\\n   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.\\n   See the License for the specific language governing permissions and\\n   limitations under the License.\\n", "interactive-chart.js": "let researchChart=null,researchResize=null,chartMemory=null,chartPayload=null,chartRead=null;\\nconst chartOptions={short:true,mid:true,ma60:true,bands:true,volume:true,wyLevels:false};\\nfunction destroyResearchChart(){chartRead=null;if(researchChart){const range=researchChart.timeScale().getVisibleLogicalRange();if(range&&chartPayload)chartMemory={key:chartPayload.key,range};researchChart.remove();researchChart=null}if(researchResize){researchResize.disconnect();researchResize=null}}\\nfunction candleChart(result){\\n const closedDates=new Set(series(state.code,{includeLive:false}).map(b=>b.date)),all=series(state.code).map(b=>({...b,completed:closedDates.has(b.date)})),bars=all.filter(b=>b.date>=bt.start&&b.date<=bt.end);\\n const signals=[...result.signals,...(result.provisionalSignals||[])].sort((a,b)=>a.date.localeCompare(b.date));\\n chartPayload={all,bars,signals,wyPoints:result.wyckoff?.model.points||[],key:state.code+\':\'+bt.start+\':\'+bt.end};return `<div class=\\"chart-controls\\"><div class=\\"actions\\"><button class=\\"btn small\\" onclick=\\"chartZoom(.7)\\" aria-label=\\"放大K线\\">＋</button><button class=\\"btn small\\" onclick=\\"chartZoom(1.4)\\" aria-label=\\"缩小K线\\">−</button><button class=\\"btn small\\" onclick=\\"chartFit()\\">适应区间</button><button class=\\"btn small\\" onclick=\\"chartLatest()\\">最近60根</button></div><div class=\\"chart-toggles\\">${[[\'short\',\'SHORTL\'],[\'mid\',\'MIDL\'],[\'ma60\',\'MA60\'],[\'bands\',\'布林带\'],[\'volume\',\'成交量\'],...(bt.wyckoff?[[\'wyLevels\',\'威科夫区间\']]:[])].map(([key,label])=>`<label><input type=\\"checkbox\\" ${chartOptions[key]?\'checked\':\'\'} onchange=\\"chartOptions.${key}=this.checked;rebuildChart()\\">${label}</label>`).join(\'\')}</div></div><div id=\\"chart-readout\\" class=\\"chart-readout\\" role=\\"status\\" aria-live=\\"polite\\">拖动平移 · 滚轮/双指缩放 · 点击或悬浮查看OHLC与信号</div><div id=\\"candle-chart\\" class=\\"html5-chart\\" role=\\"img\\" aria-label=\\"可缩放、平移的交互K线图\\"></div><div id=\\"chart-window\\" class=\\"chart-window\\"></div><div class=\\"chart-footer\\"><span>选定区间${esc(bt.start)} — ${esc(bt.end)} · ${bars.length}根K线${bars.some(b=>b.completed===false)?\' · 含盘中未确认K线\':\'\'}</span><a href=\\"https://www.tradingview.com/lightweight-charts/\\" target=\\"_blank\\" rel=\\"noopener\\">TradingView Lightweight Charts™</a></div><details class=\\"chart-data-table\\"><summary>查看可访问的K线数据表</summary><div class=\\"table-wrap\\"><table><thead><tr><th>日期 / 状态</th><th>开 / 高 / 低 / 收</th><th>成交量</th></tr></thead><tbody>${bars.slice(-100).reverse().map(b=>`<tr><td>${b.date} ${b.completed===false?\'盘中\':\'收盘\'}</td><td>${num(b.open,3)} / ${num(b.high,3)} / ${num(b.low,3)} / ${num(b.close,3)}</td><td>${num(b.vol,0)}</td></tr>`).join(\'\')}</tbody></table></div></details>`}\\nfunction mountResearchChart(){const host=document.querySelector(\'#candle-chart\');if(!host||!chartPayload)return;if(!chartPayload.bars.length){host.innerHTML=\'<div class=\\"empty\\">所选日期内没有K线。</div>\';return}if(!window.LightweightCharts){host.innerHTML=\'<div class=\\"empty\\">图表组件加载失败，请重新启动完整本地运行包。</div>\';return}const {all,bars,signals,key,wyPoints}=chartPayload,LC=LightweightCharts,minMove=asset().type===\'etf\'?.001:.01,precision=asset().type===\'etf\'?3:2;\\n const palette=getComputedStyle(document.documentElement),surface=palette.getPropertyValue(\'--surface\').trim()||\'#ffffff\',muted=palette.getPropertyValue(\'--muted\').trim()||\'#728096\',grid=palette.getPropertyValue(\'--chart-grid\').trim()||\'#edf1f4\',lineColor=palette.getPropertyValue(\'--line\').trim()||\'#e7edf1\';\\n researchChart=LC.createChart(host,{width:host.clientWidth,height:410,layout:{background:{type:\'solid\',color:surface},textColor:muted,fontFamily:\'system-ui, sans-serif\',fontSize:11,attributionLogo:true},grid:{vertLines:{color:grid},horzLines:{color:grid}},rightPriceScale:{borderColor:lineColor,scaleMargins:{top:.1,bottom:.25}},timeScale:{borderColor:lineColor,timeVisible:false,rightOffset:4},crosshair:{mode:LC.CrosshairMode.Normal},handleScroll:{mouseWheel:true,pressedMouseMove:true,horzTouchDrag:true,vertTouchDrag:false},handleScale:{mouseWheel:true,pinch:true,axisPressedMouseMove:true},localization:{locale:\'zh-CN\'}});\\n const candles=researchChart.addSeries(LC.CandlestickSeries,{upColor:\'#df665e\',downColor:\'#219783\',wickUpColor:\'#df665e\',wickDownColor:\'#219783\',borderVisible:false,priceFormat:{type:\'price\',precision,minMove}});candles.setData(bars.map(b=>({time:b.date,open:b.open,high:b.high,low:b.low,close:b.close,...(b.completed===false?{borderColor:\'#bf791e\',wickColor:\'#bf791e\'}:{})})));\\n const map=new Map(E.indicator(all).map(b=>[b.date,b]));function line(field,color,dashed=false){const s=researchChart.addSeries(LC.LineSeries,{color,lineWidth:1,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false,...(dashed?{lineStyle:2}:{})});s.setData(bars.map(b=>{const i=map.get(b.date);const value=field===\'upper\'?i.ma20*(1+i.width/2):field===\'lower\'?i.ma20*(1-i.width/2):i[field];return {time:b.date,value}}))}\\n if(chartOptions.short)line(\'short\',\'#c5a262\');if(chartOptions.mid)line(\'mid\',\'#6b8db9\');if(chartOptions.ma60)line(\'ma60\',\'#997ba9\',true);if(chartOptions.bands){line(\'upper\',\'#a8b8bd\',true);line(\'lower\',\'#a8b8bd\',true)}if(chartOptions.volume){const v=researchChart.addSeries(LC.HistogramSeries,{priceFormat:{type:\'volume\'},priceScaleId:\'volume\',priceLineVisible:false,lastValueVisible:false});v.priceScale().applyOptions({scaleMargins:{top:.82,bottom:0},visible:false});v.setData(bars.map(b=>({time:b.date,value:b.vol,color:b.close>=b.open?\'#df665e55\':\'#21978355\'})))}\\n if(chartOptions.wyLevels&&wyPoints.length){\\n  const points=new Map(wyPoints.map(p=>[p.date,p]));\\n  for(const [field,color] of [[\'support\',\'#527ce4\'],[\'resistance\',\'#cc903b\']]){\\n   const level=researchChart.addSeries(LC.LineSeries,{color,lineWidth:1,lineStyle:2,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false});\\n   level.setData(bars.flatMap(b=>E.valid(points.get(b.date)?.[field])?[{time:b.date,value:points.get(b.date)[field]}]:[]));\\n  }\\n }\\n LC.createSeriesMarkers(candles,backtestMarkers(signals,muted,palette.getPropertyValue(\'--orange\').trim()||\'#bf791e\',palette.getPropertyValue(\'--green\').trim()||\'#087f74\',palette.getPropertyValue(\'--red\').trim()||\'#df554e\'));\\n const live=bars.find(b=>b.completed===false);if(live)candles.createPriceLine({price:live.close,color:\'#bf791e\',lineWidth:1,lineStyle:2,axisLabelVisible:true,title:\'盘中未确认\'});\\n const read=param=>{if(!param.time)return;const date=typeof param.time===\'string\'?param.time:typeof param.time===\'object\'?param.time.year+\'-\'+String(param.time.month).padStart(2,\'0\')+\'-\'+String(param.time.day).padStart(2,\'0\'):new Date(param.time*1000).toISOString().slice(0,10);const b=bars.find(b=>b.date===date);if(!b)return;const index=all.findIndex(v=>v.date===b.date),prev=all[index-1]?.close,pct=prev?(b.close/prev-1)*100:null,sig=signals.find(s=>s.date===b.date);document.querySelector(\'#chart-readout\').textContent=`${b.date} ${b.completed===false?\'盘中未确认\':\'收盘\'}  开 ${num(b.open,precision)}  高 ${num(b.high,precision)}  低 ${num(b.low,precision)}  收 ${num(b.close,precision)}  昨收涨跌 ${change(pct)}  量 ${num(b.vol,0)}${sig?\'  \'+(sig.type===\'buy\'?\'笑脸 \'+sig.grade:\'哭脸\')+\' · \'+sig.reason:\'\'}`};chartRead=read;researchChart.subscribeCrosshairMove(read);researchChart.subscribeClick(read);\\n researchChart.timeScale().subscribeVisibleLogicalRangeChange(range=>{if(!range)return;const first=bars[Math.max(0,Math.min(bars.length-1,Math.floor(range.from)))],last=bars[Math.max(0,Math.min(bars.length-1,Math.ceil(range.to)))];const el=document.querySelector(\'#chart-window\');if(el)el.textContent=`当前视窗 ${first?.date||\'—\'} — ${last?.date||\'—\'}`});if(chartMemory?.key===key)researchChart.timeScale().setVisibleLogicalRange(chartMemory.range);else researchChart.timeScale().fitContent();researchResize=new ResizeObserver(()=>{if(researchChart)researchChart.applyOptions({width:host.clientWidth})});researchResize.observe(host);read({time:bars.at(-1).date});\\n}\\nfunction chartZoom(factor){if(!researchChart)return;const r=researchChart.timeScale().getVisibleLogicalRange();if(!r)return;const center=(r.from+r.to)/2,half=Math.max(3,(r.to-r.from)*factor/2);researchChart.timeScale().setVisibleLogicalRange({from:center-half,to:center+half})}\\nfunction chartFit(){if(researchChart)researchChart.timeScale().fitContent()}\\nfunction chartLatest(){if(researchChart)researchChart.timeScale().setVisibleLogicalRange({from:Math.max(0,chartPayload.bars.length-60),to:chartPayload.bars.length+3})}\\nfunction rebuildChart(){destroyResearchChart();mountResearchChart()}\\nfunction changeBacktestDate(key,value){bt[key]=value;if(key===\'end\')bt.endTouched=true;else bt.startTouched=true;chartMemory=null;render()}\\n\\nfunction backtestMarkers(signals,muted,orange,green,red){\\n return signals.flatMap(s=>{\\n  const supported=!!s.wyckoff&&!s.provisional&&!s.filtered,position=s.type===\'buy\'||supported?\'belowBar\':\'aboveBar\';\\n  const face={time:s.date,position,color:s.filtered?muted:s.provisional?orange:s.type===\'buy\'?green:red,shape:s.type===\'buy\'?\'arrowUp\':\'arrowDown\',text:(s.provisional?\'盘中 \':\'\')+(s.type===\'buy\'?\'☺ \'+s.grade:\'☹\')+(s.filtered?\' 过滤\':\'\')};\\n  return supported?[face,{time:s.date,position:\'belowBar\',color:\'#397eff\',shape:\'circle\',size:0,text:\'▲\'}]:[face];\\n });\\n}\\nfunction focusBacktestDate(date){\\n const i=chartPayload?.bars.findIndex(b=>b.date===date);if(!researchChart||!(i>=0))return;\\n researchChart.timeScale().setVisibleLogicalRange({from:Math.max(-.5,i-9),to:Math.min(chartPayload.bars.length+1,i+9)});\\n document.getElementById(\'candle-chart\')?.scrollIntoView({block:\'center\'});chartRead?.({time:date});\\n}\\n", "evidence-views.js": "const safeURL=value=>{try{const u=new URL(value);return [\'https:\',\'http:\'].includes(u.protocol)?u.href:\'#\'}catch{return \'#\'}};\\nconst billions=(value,unit=obs(state.code)?.fundamentals?.currency||byCode(state.code)?.currency||\'CNY\')=>E.valid(value)?num(value/1e8,2)+\'亿\'+({CNY:\'元\',CNH:\'离岸人民币\',HKD:\'港元\',USD:\'美元\'}[unit]||unit):\'—\';\\n// Daily windows include their own date, before display slicing or sorting.\\nfunction flowHistory(rows=[]){\\n const dates=new Map();\\n for(const row of rows){if(row&&/^\\\\d{4}-\\\\d{2}-\\\\d{2}$/.test(row.date))dates.set(row.date,{...row})}\\n return [...dates.values()].sort((a,b)=>a.date.localeCompare(b.date));\\n}\\nfunction flowWindow(rows,end,days){\\n if(end+1<days)return null;\\n const window=rows.slice(end-days+1,end+1);\\n return window.every(r=>E.valid(r.netFlow))?window.reduce((sum,r)=>sum+r.netFlow,0):null;\\n}\\nfunction flowTableRows(c){\\n const history=flowHistory(c.r?.flows||c.flows||[]);\\n return history.map((r,i)=>({...r,...Object.fromEntries([3,5,10,20].map(n=>[\'flow\'+n,flowWindow(history,i,n)]))})).slice(-10).reverse();\\n}\\nconst WATCH_FLOW_WINDOWS=[1,3,5,10,20,60];\\nfunction watchFlowSnapshot(asset){\\n const record=obs(asset.code)||{},bars=series(asset.code),date=bars.at(-1)?.date||record.as_of?.slice(0,10)||record.latest_quote?.timestamp?.slice(0,10)||null;\\n const isEtf=asset.type===\'etf\',etf=record.etf_flow,flows=flowHistory(isEtf?etf?.rows||[]:record.flows||[]).filter(r=>isEtf||!date||r.date<=date);\\n const end=flows.findLastIndex(r=>E.valid(r.netFlow)),latest=flows[end];\\n const sourceDate=latest?.date||null,matched=!!date&&sourceDate===date;\\n return {date,sourceDate,isEtf,latestDaily:latest?.netFlow??null,values:Object.fromEntries(WATCH_FLOW_WINDOWS.map(n=>[\'flow\'+n,n===1&&!matched?null:flowWindow(flows,end,n)]))};\\n}\\nfunction watchFlowCells(asset){\\n const snapshot=watchFlowSnapshot(asset),currency=asset.currency||\'CNY\',basis=snapshot.isEtf?\'ETF净申赎估算\':\'超大单+大单净额\';\\n return WATCH_FLOW_WINDOWS.map(n=>{\\n  const value=snapshot.values[\'flow\'+n],missing=!E.valid(value),lag=!!snapshot.sourceDate&&snapshot.sourceDate!==snapshot.date,dateText=snapshot.sourceDate?\'资金截至 \'+snapshot.sourceDate:snapshot.isEtf?\'ETF净申赎未返回\':\'资金未返回\';\\n  const hint=missing?(!snapshot.sourceDate?dateText:n===1&&lag?\'行情日资金未返回；\'+dateText:\'不足\'+n+\'条或窗口内存在缺失；\'+dateText):dateText+\'；\'+basis+\'；\'+currency;\\n  return `<td class=\\"watch-flow-cell\\" title=\\"${esc(hint)}\\"><span class=\\"num ${cls(value)}\\">${billions(value,currency)}</span>${n===1?`<div class=\\"table-sub\\">${esc(dateText)}</div>${lag?`<div class=\\"table-sub\\">该日净额 ${billions(snapshot.latestDaily,currency)}</div>`:\'\'}${snapshot.isEtf&&snapshot.sourceDate?`<button class=\\"text-button\\" onclick=\\"openEtfFlow(\'${esc(asset.code)}\')\\">估算 · 逐日明细</button>`:\'\'}`:\'\'}</td>`;\\n }).join(\'\');\\n}\\nfunction openEtfFlow(code){\\n const asset=byCode(code),flow=obs(code)?.etf_flow;\\n if(asset?.type!==\'etf\'||!flow?.rows?.length)return;\\n const rows=flowHistory(flow.rows).reverse(),currency=flow.currency||asset.currency||\'CNY\';\\n modal(esc(asset.name)+\' · ETF逐日净申赎估算\',`<p class=\\"small muted\\">来源：${esc(flow.source)}。估算值＝（当日清算后总份额－上一交易日总份额）× 上一交易日单位净值；份额折算为份。份额或净值缺失时显示 —。</p><div class=\\"table-wrap etf-flow-detail\\"><table><thead><tr><th>交易日期</th><th>净申赎估算</th><th>当日总份额</th><th>前一交易日总份额</th><th>前一交易日单位净值</th></tr></thead><tbody>${rows.map(r=>`<tr><td>${esc(r.date)}</td><td class=\\"num ${cls(r.netFlow)}\\">${billions(r.netFlow,currency)}</td><td class=\\"num\\">${num(r.shares,0)}</td><td class=\\"num\\">${num(r.previous_shares,0)}</td><td class=\\"num\\">${num(r.previous_nav,4)}</td></tr>`).join(\'\')}</tbody></table></div><p class=\\"small muted\\">一级市场申赎估算；基金份额折算等公司行动可能影响估算。</p>`);\\n $(\'#dialog\').dataset.kind=\'etf-flow\';\\n}\\nfunction ctx(code=state.code){const a=byCode(code),r=obs(code)||{},bars=series(code),m=E.metrics(bars),closed=E.metrics(series(code,{includeLive:false})),f=r.fundamentals||{},benchmark=(a.market===\'US\'?\'QQQ\':a.market===\'HK\'?\'恒生科技\':\'沪深300\'),bm=E.metrics(a.market&&a.market!==\'CN\'?(data().external||[]).find(x=>x.symbol===(a.market===\'US\'?\'usQQQ\':\'hkHSTECH\'))?.history||[]:series(\'510300\')),flows=flowHistory(r.flows||[]),sum=n=>flowWindow(flows,flows.length-1,n);return {a,r,bars,m,closed,f,benchmark,flows,flow5:sum(5),flow20:sum(20),rel20:E.valid(m?.ret20)&&E.valid(bm?.ret20)?m.ret20-bm.ret20:null,events:r.announcements||[],live:bars.at(-1)?.completed===false,etf:r.etf||{},nav:r.nav||null}}\\nfunction provenance(c){const f=c.f,r=c.r;return `<div class=\\"provenance\\">行情 ${esc(r.latest_quote?.timestamp?.replace(\'T\',\' \')||r.as_of||\'未载入\')} · ${esc(r.source||\'来源待接入\')}${f.period?`<br>财务报告期 ${esc(f.period)} · 披露 ${esc(f.notice_date||\'—\')} · ${esc(f.source||\'\')}${f.period_basis?\' · \'+esc(f.period_basis):\'\'}`:\'\'}${c.flows.length?`<br>资金流截至 ${c.flows.at(-1).date} · 新浪超大单+大单净额；不等于机构身份`:\'\'}</div>`}\\nfunction sourceLink(url,label){return `<a href=\\"${esc(safeURL(url))}\\" target=\\"_blank\\" rel=\\"noopener\\">${esc(label)} ↗</a>`}\\nfunction finding(title,text,condition,tone=\'neutral\'){return `<div class=\\"finding ${tone}\\"><h3>${title}</h3><p>${text}</p><small><strong>后续验证：</strong>${condition}</small></div>`}\\nfunction financialRead(c){const f=c.f;if(!E.valid(f.revenueGrowth))return finding(\'财务数据不可用\',\'本次来源未提供可验证的财务报告，不能据此推导经营改善。\',\'查看连接详情中的具体失败原因，或导入带报告期与来源的数据。\',\'warn\');const cash=E.valid(f.operatingCash)?`经营现金净额${billions(f.operatingCash)}，现金/净利润${num(f.cashRatio)}倍。`:\'经营现金流尚未获取。\';const view=f.operatingCash<0?\'利润增长尚未得到正向经营现金流支持，需要检查库存、应收及预付款的资金占用。\':E.valid(f.cashRatio)&&f.cashRatio<1?\'经营现金流为正但弱于净利润，仍需检查利润兑现速度。\':\'经营现金流对利润形成一定支持，仍需核对资本开支及持续性。\';return finding(\'增长与现金兑现\',`截至${f.period}的累计营收同比${change(f.revenueGrowth)}，归母净利同比${change(f.profitGrowth)}。${cash}${view}`,`下一报告期重点核对收入/利润、存货周转${num(f.inventoryDays,0)}天与应收周转${num(f.receivableDays,0)}天能否同步改善。`,f.operatingCash<0?\'warn\':\'good\')}\\nfunction sentimentRead(c){const f=c.f,pressure=(E.valid(c.m?.ret120)&&c.m.ret120<=-20)||(E.valid(c.rel20)&&c.rel20<=-20),health=f.profit>0&&f.deductProfit>0&&f.operatingCash>0&&f.revenueGrowth>0;let label,text;if(!c.m){label=\'价格证据不足\';text=\'缺少价格序列，不能识别情绪压力。\'}else if(pressure&&health){label=\'价格与经营出现分化\';text=`价格压力与正利润、正经营现金流同时存在，可继续验证情绪偏离；尚不足以直接认定“错杀”。`}else if(pressure&&E.valid(f.operatingCash)&&f.operatingCash<0){label=\'价格与现金流同步承压\';text=\'财务侧也出现压力，不能把下跌全部解释为市场情绪。\'}else if(pressure){label=\'价格承压，经营证据尚不完整\';text=\'需要进一步排除经营、治理或周期的结构性变化。\'}else{label=\'当前未触发强价格背离筛选\';text=`未满足近120观察日跌幅≥20%或20日相对${c.benchmark}落后≥20个百分点的研究阈值。`}return {label,pressure,health,text}}\\nfunction valuationRead(c){const f=c.f;if(!E.valid(f.pe)&&!E.valid(f.ps))return finding(\'估值口径尚不完整\',\'没有可靠TTM盈利或收入时，不给出固定“合理倍数”结论。\',\'先核对报告期、币种、总股本与亏损处理。\',\'warn\');return finding(\'估值隐含的兑现要求\',`按${esc(f.valuation_date||\'当前快照\')}价格与最近披露总股本重建，PE（TTM）${num(f.pe,1)}倍、PB ${num(f.pb,1)}倍、PS（TTM）${num(f.ps,1)}倍。${E.valid(f.pe)?\'对应历史盈利收益率约\'+num(100/f.pe)+\'%。\':\'\'}${E.valid(f.revenueGrowth)?\'累计收入增长\'+change(f.revenueGrowth)+\'，并不等同未来增长。\':\'\'}`,c.a.questions?.[2]||\'用后续实际盈利、现金流及业务可比公司验证，不能机械套固定PE。\')}\\nfunction trendRead(c){if(!c.m?.ma60)return finding(\'趋势预热不足\',\'不足60条有效日线时，长期趋势判断保持空缺。\',\'样本积累后再观察均线及信号。\',\'warn\');const m=c.m,below=m.price<m.ma60;return finding(\'趋势与量价\',`最新价${num(m.price,3)}，${below?\'低于\':\'高于\'}MA60 ${num(m.ma60,3)}；20日涨跌${change(m.ret20)}，距近60日最高收盘${change(m.drawdown)}。${c.live?\'当前K线尚未收盘；当日量比未按盘中时段校准。\':\'\'}`,below?\'观察能否收复MA20/MA60并持续，而不是仅凭一次金叉认定反转。\':\'观察是否守住MA20/MA60，以及价格上涨是否得到成交与资金统计支持。\',below?\'warn\':\'good\')}\\nfunction flowRead(c){if(c.a.type===\'etf\')return finding(\'成交活跃度不等于净申购\',`当前累计成交量${num(c.bars.at(-1)?.vol,0)}份，量比${num(c.m?.vr)}。交易成交量可以观测，但不等于ETF份额新增。`,\'后续需用基金份额变化与净值估算申赎，不能用股票大单口径替代。\');if(!c.flows.some(r=>E.valid(r.netFlow)))return finding(\'资金统计未返回\',\'行情商未提供有效历史资金流，本页不将缺失补为0。\',\'查看本次取数错误及日期；必要时更换有授权的数据源。\',\'warn\');return finding(\'价格与分类资金交叉验证\',`资金统计截至${c.flows.at(-1).date}：近5条观察合计${billions(c.flow5)}，近20条观察合计${billions(c.flow20)}。${!E.valid(c.flow5)?\'近5条记录不足或存在缺失，不能判断累计流向。\':c.flow5<0?\'近期大单分类净额偏流出，需观察价格弱势是否持续。\':\'近期大单分类净额偏流入，仍需价格和现金经营证据确认。\'}`,\'这是供应商交易分类统计，不代表已识别机构真实买卖。最新交易日若缺数据，不推算当日净额。\',!E.valid(c.flow5)?\'neutral\':c.flow5<0?\'warn\':\'good\')}\\nfunction etfRead(c){const h=c.etf.holdings||[];return finding(\'ETF的风险来自成分暴露\',h.length?`${c.etf.period}披露${h.length}只持股，前十占净值${num(c.etf.top10_weight)}%。前列为${h.slice(0,3).map(x=>x.name+\' \'+num(x.weight)+\'%\').join(\'、\')}。${c.etf.top10_weight>=50?\'头部权重较集中，指数内分散不等于产业风险分散。\':\'仍需穿透行业与共同风险因子。\'}`:\'持仓来源尚未返回；不能套用经营公司的营收与ROE指标。\',\'季报持仓存在披露滞后，不能当作今日实时持仓。\',h.length?\'good\':\'warn\')}\\nfunction holdingsTable(c){const h=c.etf.holdings||[];return h.length?`<div class=\\"table-wrap\\"><table><thead><tr><th>披露持股</th><th>代码</th><th>占净值</th></tr></thead><tbody>${h.slice(0,12).map(x=>`<tr><td>${esc(x.name)}</td><td>${x.code}</td><td class=\\"num\\">${num(x.weight)}%</td></tr>`).join(\'\')}</tbody></table></div><div class=\\"panel-note\\">${c.etf.period} · ${sourceLink(c.etf.url,c.etf.source)}</div>`:\'<div class=\\"empty\\">本次ETF持仓接口未返回；错误和来源保留在数据页。</div>\'}\\nfunction eventList(c){return c.events.length?`<div class=\\"panel-body event-list\\">${c.events.map(e=>`<article><small>${esc(e.date)} · ${esc((e.categories||[]).join(\' / \'))}</small><p>${sourceLink(e.url,e.title)}</p></article>`).join(\'\')}</div>`:`<div class=\\"panel-body\\">${finding(\'公告来源尚未返回\',\'没有返回公告记录不代表“没有公告”或“没有风险”。\',\'请以数据页错误与上市公司原文披露为准。\',\'warn\')}</div>`}\\nfunction dimData(c,i){const f=c.f,m=c.m,etf=c.a.type===\'etf\',s=latestSignal(c.a.code),gap=sentimentRead(c),stock=[\\n {rows:[[\'20日涨跌\',change(m?.ret20)],[\'相对\'+c.benchmark+\'（各自20日）\',E.valid(c.rel20)?num(c.rel20)+\'个百分点\':\'—\'],[\'行业标签\',c.a.industry]],read:trendRead(c),extra:panel(\'产业验证问题\',`<div class=\\"panel-body\\"><ul class=\\"research-questions\\">${c.a.questions.map(q=>`<li>${q}</li>`).join(\'\')}</ul><p class=\\"small muted\\">价格相对宽基不等于相对同业；订单、客户及产品证据需与公告/财报核对。</p></div>`)},\\n {rows:[[\'营收 / 归母净利\',billions(f.revenue)+\' / \'+billions(f.profit)],[\'收入 / 净利累计同比\',change(f.revenueGrowth)+\' / \'+change(f.profitGrowth)],[\'经营现金 / 自由现金\',billions(f.operatingCash)+\' / \'+billions(f.freeCashFlow)],[\'ROE / 毛利率\',change(f.roe)+\' / \'+change(f.grossMargin)]],read:etf?etfRead(c):financialRead(c),extra:etf?holdingsTable(c):financialHistory(c)},\\n {rows:etf?[[\'单位净值\',c.nav?num(c.nav.value,4):\'—\'],[\'净值日期\',c.nav?.date||\'—\'],[\'相对该净值变化\',c.nav?change((m?.price/c.nav.value-1)*100):\'—\']]:[[\'PE / PB\',num(f.pe,1)+\' / \'+num(f.pb,1)],[\'PS（TTM）\',num(f.ps,1)],[\'估值基准\',f.valuation_date||\'—\']],read:etf?finding(\'净值与交易价格\',c.nav?`单位净值${num(c.nav.value,4)}截至${c.nav.date}，当前价格${num(m?.price,3)}。${c.nav.date===c.r.as_of?\'可比较同日收盘折溢价。\':\'两者日期不同，差值包含期间市场涨跌，不能称实时折溢价。\'}`:\'净值尚未返回，不能计算折溢价。\',\'同日净值或实时IOPV可用后再核实。\'):valuationRead(c)},\\n {rows:[[\'近5条大单净额\',billions(c.flow5)],[\'近20条大单净额\',billions(c.flow20)],[\'最新资金日期\',c.flows.at(-1)?.date||\'不适用 / 未返回\'],[\'报价换手率\',change(c.r.latest_quote?.turnover)]],read:flowRead(c),extra:flowTable(c)},\\n {rows:[[\'MA10 / MA20 / MA60\',num(m?.ma10,3)+\' / \'+num(m?.ma20,3)+\' / \'+num(m?.ma60,3)],[\'20日年化波动\',change(m?.vol20)],[\'量比（未按时段调整）\',num(m?.vr)],[\'最近信号\',s?(s.provisional?\'盘中暂定 \':\'收盘确认 \')+(s.type===\'buy\'?s.grade+\'级笑脸\':\'哭脸\')+\' · \'+s.date:\'预热不足或无信号\']],read:trendRead(c),extra:`<div class=\\"panel-body\\">${button(\'查看交互K线与回测\',\\"go(\'backtest\')\\",true,\'chart\')}</div>`},\\n {rows:[[\'近120观察日\',change(m?.ret120)],[\'60日高点回撤\',change(m?.drawdown)],[\'经营证据\',etf?\'穿透成分验证\':f.operatingCash>0?\'经营现金为正\':E.valid(f.operatingCash)?\'经营现金为负\':\'财务未返回\']],read:finding(gap.label,gap.text,\'情绪偏离模型不把价格下跌等同错杀；一致预期与独立舆情未接入时，不输出概率或偏差总分。\',gap.pressure?\'warn\':\'neutral\')},\\n {rows:[[\'已载入公告\',c.events.length+\'条\'],[\'最近披露\',c.events[0]?.date||\'—\'],[\'财报披露\',f.notice_date||c.etf.period||\'—\']],read:finding(\'治理与事件需要读原文\',c.events.length?`本次保留${c.events.length}条公告及分类、日期和原文链接。${c.events.some(e=>/关联交易|控股股东|减持|质押|诉讼|问询/.test(e.title))?\'存在需关注的治理类标题，标题匹配仅用于定位原文，不代表已证实负面事件。\':\'公告标题不等于事件影响结论。\'}`:\'缺少原文索引，不能认定事件风险为空。\',\'核对事项适用范围、金额/股比、执行期限与后续进展。\'),extra:eventList(c)}\\n ];return stock[i]}\\nfunction financialHistory(c){const rows=c.r.financial_history||[];return rows.length?`<div class=\\"table-wrap\\"><table><thead><tr><th>累计报告期</th><th>营收</th><th>归母净利</th><th>经营现金</th><th>披露日期</th></tr></thead><tbody>${rows.slice(0,8).map(r=>`<tr><td>${r.REPORT_DATE?.slice(0,10)}</td><td>${billions(r.TOTALOPERATEREVE)}</td><td>${billions(r.PARENTNETPROFIT)}</td><td>${billions(r.NETCASH_OPERATE_PK)}</td><td>${r.NOTICE_DATE?.slice(0,10)||\'—\'}</td></tr>`).join(\'\')}</tbody></table></div><div class=\\"panel-note\\">为各年累计报告期，不能直接把不同季度累计金额当成单季环比。</div>`:\'\'}\\nfunction flowTable(c){\\n const history=flowTableRows(c);if(!history.length)return \'\';\\n const columns=[[\'date\',\'日期\'],[\'flow1\',\'当日净流入\',\'该行日期的超大单+大单净额，与原分类净额列同口径\'],[\'netFlow\',\'超大单+大单净额\'],[\'totalNetFlow\',\'全分类净额\'],...[3,5,10,20].map(n=>[\'flow\'+n,\'近\'+n+\'日净流入\',\'截至该行日期（含当日）的\'+n+\'条资金日频记录合计\'])];\\n const rows=history.map(r=>({values:{...r,flow1:r.netFlow},cells:[esc(r.date),...[\'netFlow\',\'netFlow\',\'totalNetFlow\',\'flow3\',\'flow5\',\'flow10\',\'flow20\'].map(key=>`<span class=\\"num ${cls(r[key])}\\">${billions(r[key],c.a.currency||\'CNY\')}</span>`)]}));\\n return riskDataTable(\'flows\',\'每日资金净流入证据表\',columns,rows,\'flow-evidence-table\');\\n}\\nfunction coverage(c){const company=c.a.type!==\'etf\'&&typeof StockResearch!==\'undefined\',facts=company?StockResearch.facts(c.r):[],sources=company?StockResearch.evidence(c.r).providers||{}:{},news=company?StockResearch.news(c.r):[];return [c.bars.length>=20||facts.some(f=>[\'industry\',\'business\',\'products\'].includes(f.key)),c.a.type===\'etf\'?!!c.etf.holdings?.length:E.valid(c.f.revenue)||facts.some(f=>[\'revenue_growth\',\'operating_cash\',\'roic\'].includes(f.key)),c.a.type===\'etf\'?!!c.nav:E.valid(c.f.pe)||E.valid(c.f.ps),c.a.type===\'etf\'?E.valid(c.m?.vr):c.flows.some(r=>E.valid(r.netFlow))||!!sources.pingan?.data||!!sources.futu_capital?.data,c.bars.length>=60,!!c.m&&!!(c.f.period||c.etf.period)||news.length>0,c.events.length>0||news.length>0||!!sources.ifind?.data?.notices?.length]}\\nfunction researchV4(){const c=ctx(),i=state.dimension,d=dimData(c,i),ready=coverage(c);return title(\'个股七维分析\',\'从数据到解释，再到反证；每项证据保留来源与时间。\',selectAsset()+button(\'信号与回测\',\\"go(\'backtest\')\\",true,\'smile\'))+stockHeader()+(typeof stockResearchOverview===\'function\'?stockResearchOverview(c):\'\')+`<div class=\\"research-layout\\"><aside class=\\"panel\\"><div class=\\"panel-head\\"><h2>七维研究地图</h2>${pill(ready.filter(Boolean).length+\' / 7有数据\',\'good\')}</div><div class=\\"coverage-summary\\"><strong>${ready.filter(Boolean).length}<small>/ 7</small></strong><p>可用维度，不代表投资评分</p></div><ul class=\\"dimension-list\\">${DIMENSIONS.map((dim,j)=>`<li><button class=\\"${i===j?\'active\':\'\'}\\" onclick=\\"state.dimension=${j};render()\\"><span>0${j+1} ${c.a.type===\'etf\'&&j===1?\'成分与盈利\':dim.name}</span>${pill(ready[j]?\'有数据\':\'源未返回\',ready[j]?\'good\':\'warn\')}</button></li>`).join(\'\')}</ul>${provenance(c)}</aside><section class=\\"panel\\"><div class=\\"dimension-summary\\"><div class=\\"chip-line\\">${pill(\'0\'+(i+1)+\' / \'+DIMENSIONS[i].name,\'good\')}${pill(c.live?\'含盘中数据\':\'最新收盘\',\'neutral\')}</div><h2>${DIMENSIONS[i].title}</h2><p>${c.a.questions[i%3]}</p></div><div class=\\"evidence-metrics\\">${d.rows.map(([label,value])=>`<div><small>${label}</small><strong>${value}</strong></div>`).join(\'\')}</div><div class=\\"panel-body\\">${d.read}</div>${d.extra||\'\'}${typeof stockResearchDimension===\'function\'?stockResearchDimension(c,i):\'\'}<div class=\\"conclusion\\"><h3>失效条件</h3><p>${DIMENSIONS[i].invalidate}</p><div class=\\"actions\\" style=\\"margin-top:15px\\">${button(\'深入对应模块\',`go(\'${DIMENSIONS[i].page}\')`,true)}${button(\'记录判断与反证\',\\"noteDialog()\\")}</div></div><div class=\\"panel-note\\">${sourceLink(c.f.source_url||c.r.provider_url||\'https://gu.qq.com/\'+(c.a.code.startsWith(\'6\')?\'sh\':\'sz\')+c.a.code,\'数据来源\')}${c.f.cash_source_url?\' · \'+sourceLink(c.f.cash_source_url,\'现金流原始字段\'):\'\'}。结论由页内规则生成；不将最新财务回填到历史回测。</div></section></div>`}\\nfunction sentimentV4(){const c=ctx(),s=sentimentRead(c),checks=[[\'归母与扣非均为正\',c.f.profit>0&&c.f.deductProfit>0],[\'经营现金为正\',c.f.operatingCash>0],[\'收入累计同比为正\',c.f.revenueGrowth>0],[\'负债率已披露\',E.valid(c.f.debtRatio)]];return title(\'市场情绪偏离\',\'用已披露经营事实检验价格压力，识别需要继续核实的分化。\',selectAsset())+attribution(0)+`<div class=\\"metrics\\">${metric(\'价格压力筛选\',s.pressure?\'已触发\':\'未触发\',\'120日≤−20% 或20日落后宽基≥20个百分点\')}${metric(\'近120观察日\',change(c.m?.ret120),\'不足120条保持空缺\')}${metric(\'相对\'+c.benchmark+\'（各自20日）\',E.valid(c.rel20)?num(c.rel20)+\'pp\':\'—\',\'20日价格表现差\')}${metric(\'现金 / 净利润\',num(c.f.cashRatio)+\'×\',c.f.period||\'ETF应穿透成分\')}</div><div class=\\"grid-two\\">${panel(s.label,`<div class=\\"panel-body\\">${finding(s.label,s.text,\'暂时性与结构性问题仍需订单、价格、客户及治理证据；不输出伪造的修复概率。\',s.pressure?\'warn\':\'neutral\')}${c.a.type===\'etf\'?etfRead(c):financialRead(c)}</div>`)}${panel(\'基本面验证清单\',`<div class=\\"panel-body\\">${checks.map(([label,pass])=>`<div class=\\"definition-row\\"><span>${label}</span><strong>${pill(c.f.period?(pass?\'满足\':\'未满足\'):\'数据不足\',pass?\'good\':\'warn\')}</strong></div>`).join(\'\')}${provenance(c)}<div class=\\"actions\\" style=\\"margin-top:15px\\">${button(\'检查估值兑现\',\\"go(\'valuation\')\\",true)}${button(\'记录问题性质\',\\"noteDialog(\'情绪偏离\')\\")}</div></div>`)}</div>${panel(\'资金与价格的另一份证据\',`<div class=\\"panel-body\\">${flowRead(c)}</div>${flowTable(c)}`)}${panel(\'近期公司披露：催化剂及反证入口\',eventList(c))}`}\\nconst originalValuation=valuation;\\nfunction valuationV4(){const c=ctx();return originalValuation()+`<div style=\\"margin-top:18px\\">${panel(\'根据已披露数据生成的解读\',`<div class=\\"panel-body\\">${c.a.type===\'etf\'?etfRead(c):valuationRead(c)}${c.a.type===\'etf\'?\'\':financialRead(c)}${provenance(c)}${c.f.source_url?sourceLink(c.f.source_url,\'查看原始财务数据\'):\'\'}</div>`)}${c.a.type===\'etf\'?\'\':panel(\'财务历史与报告期对照\',financialHistory(c))}</div>`}\\nfunction etfValuationV4(){const c=ctx();return `<div class=\\"metrics\\">${metric(\'最新交易价格\',num(c.m?.price,3),c.live?\'盘中未确认\':\'最新收盘\')}${metric(\'最近单位净值\',num(c.nav?.value,4),c.nav?.date||\'来源未返回\')}${metric(\'前十大占净值\',change(c.etf.top10_weight),c.etf.period||\'季报持仓未返回\')}${metric(\'已披露持股\',(c.etf.holdings||[]).length+\'只\',\'存在季报披露滞后\')}</div><div class=\\"grid-two\\">${panel(\'成分结构与集中度\',holdingsTable(c))}${panel(\'交易价格与净值口径\',`<div class=\\"panel-body\\">${dimData(c,2).read}${etfRead(c)}${c.nav?sourceLink(c.nav.url,\'单位净值历史\'):\'\'}</div>`)}</div>`}\\nfunction marketConclusion(){const rows=BENCH_CODES.map(code=>({a:byCode(code),r:obs(code),m:E.metrics(series(code))})).filter(x=>x.m?.ma10),weak=rows.filter(x=>x.m.price<x.m.ma10).length,strong=rows.filter(x=>x.m.price>x.m.ma60).length,hs=rows.find(x=>x.a.code===\'510300\')?.m,small=rows.find(x=>x.a.code===\'512100\')?.m,tech=rows.find(x=>x.a.code===\'588080\')?.m,spread=E.valid(small?.ret20)&&E.valid(hs?.ret20)?small.ret20-hs.ret20:null,ts=E.valid(tech?.ret20)&&E.valid(hs?.ret20)?tech.ret20-hs.ret20:null;return {rows,weak,strong,spread,ts,label:rows.length<6?\'覆盖不足\':weak>=4?\'ETF趋势代理偏弱\':weak<=1?\'ETF趋势代理偏强\':\'宽基趋势分化\'}}\\nfunction externalV4(){const external=data().external||[],fresh=external.filter(x=>!x.stale),semis=fresh.filter(x=>[\'usSOXX\',\'usMU\',\'usTSM\',\'usNVDA\',\'usAVGO\'].includes(x.symbol)),negative=semis.filter(x=>x.change<0).length;return `<div class=\\"grid-two\\">${panel(\'外围科技：价格证据与产业传导\',`<div class=\\"panel-body\\">${finding(\'半导体及算力代理\',semis.length?`${semis.length}个有效样本中有${negative}个最近一日下跌。SOXX用于观察美股半导体交易风险，英伟达/美光/台积电分别对应算力、存储、制造链。`:\'没有足够的新鲜跨市场样本，保持判断空缺。\',\'价格同向变化可以提示风险偏好，不能代替订单、资本开支和实际收入证据。\',negative>=3?\'warn\':\'neutral\')}${finding(\'传导到你的研究池\',\'光迅科技/长飞光纤关注互联订单和交付；长鑫科技关注存储价格及扩产折旧；中芯国际关注利用率和资本开支。\',\'将海外价格、国内ETF相对表现与各公司现金流合并验证，不能机械映射隔夜涨跌。\')}</div>`)}${panel(\'时间与可用性\',`<div class=\\"panel-body\\"><p class=\\"muted small\\">A股、港股与美股处于不同时段。以下分别标注供应商时间；过期读数不参与归纳。宏观数据为日频时，不冒充实时行情。</p>${provenance(ctx())}</div>`)}</div><div class=\\"table-wrap panel\\"><table><thead><tr><th>外围标的</th><th>价格</th><th>最近一日</th><th>供应商时间 / 时区</th><th>状态 / 来源</th></tr></thead><tbody>${external.map(x=>`<tr><td>${esc(x.name)}</td><td class=\\"num\\">${num(x.price)}</td><td class=\\"num ${cls(x.change)}\\">${change(x.change)}</td><td>${esc(x.timestamp)}<div class=\\"table-sub\\">${esc(x.timezone)}</div></td><td>${pill(x.stale?\'过期，不参与判断\':\'有效快照\',x.stale?\'warn\':\'good\')} ${sourceLink(x.url,\'来源\')}</td></tr>`).join(\'\')||\'<tr><td colspan=\\"5\\" class=\\"empty\\">外围接口未返回。</td></tr>\'}</tbody></table></div>`}\\nfunction marketV4(){const q=marketConclusion(),selected=BENCH_CODES.includes(state.code)?state.code:\'588080\',a=byCode(selected),b=series(selected),m=E.metrics(b),sectors=data().sectors||[];return \'<div class=\\"market-analysis-page\\">\'+title(\'市场与行业\',\'市场结构 → 行业代理 → 公司经营 → 外围验证。\',pill(isDemo()?\'合成演示\':\'可追溯数据\',\'good\'))+`<div class=\\"metrics\\">${metric(\'市场技术状态\',q.label,\'六ETF代理，不等同全A市场宽度\')}${metric(\'低于MA10\',q.weak+\' / \'+q.rows.length,\'研究过滤阈值4/6\')}${metric(\'小盘相对大盘\',E.valid(q.spread)?num(q.spread)+\'pp\':\'—\',\'中证1000−沪深300，20日\')}${metric(\'科创相对大盘\',E.valid(q.ts)?num(q.ts)+\'pp\':\'—\',\'科创50−沪深300，20日\')}</div>${panel(\'市场结构解读\',`<div class=\\"panel-body analysis-grid\\">${finding(q.label,q.rows.length===6?`六类ETF中${q.weak}只低于MA10，${q.strong}只高于MA60。${q.weak>=4?\'短期弱势覆盖多个宽基/风格代理，不能将单一股票反弹视作全市场拐点。\':\'需观察均线位置和相对收益是否持续，而非仅观察单日涨跌。\'}`:\'六类ETF覆盖不完整，不输出完整市场状态。\',\'按历史信号日使用相同过滤口径；盘中状态仍会变化。\',q.weak>=4?\'warn\':\'neutral\')}${finding(\'大小盘与科技的差异\',`过去20个观察日，小盘相对沪深300${E.valid(q.spread)?num(q.spread)+\'个百分点\':\'样本不足\'}，科创50相对沪深300${E.valid(q.ts)?num(q.ts)+\'个百分点\':\'样本不足\'}。${q.ts<0?\'科技代理跑输宽基，科技个股需要更强的经营与量价证据。\':\'相对表现并不自动表示估值便宜或行业景气改善。\'}`,\'继续观察相对收益、年化波动和现金盈利能否同向改善。\')}</div>`)}<div class=\\"filter-tabs panel-space\\">${[[\'bench\',\'六ETF与行业\'],[\'external\',\'外围与产业传导\'],[\'flow\',\'资金与经营交叉\']].map(([id,label])=>`<button class=\\"filter-chip ${state.market===id?\'active\':\'\'}\\" onclick=\\"state.market=\'${id}\';render()\\">${label}</button>`).join(\'\')}</div>${state.market===\'external\'?externalV4():state.market===\'flow\'?marketFlowV4():`${marketBenchDisplay(selected)}${panel(a.name+\' · 历史价格与研究入口\',b.length?`<div class=\\"chart-wrap\\">${lineChart(b.slice(-100).map(x=>x.close),{height:230,labels:[b.at(-Math.min(100,b.length)).date,b.at(-1).date]})}</div><div class=\\"panel-note\\">${sourceLine(selected)} · ${b.at(-1)?.completed===false?\'当前末根未收盘\':\'末根已收盘\'}</div>`:\'<div class=\\"empty\\">价格未返回</div>\',button(\'打开交互K线\',`setAsset(\'${selected}\',\'backtest\')`,true))}${marketSectorsDisplay(sectors)}${panel(\'研究池：价格、增长与现金的同屏核对\',researchPoolTable(),\'\',\'research-pool-panel\')}`}`+\'</div>\'}\\nfunction researchPoolTable(){\\n const rows=WATCH_CODES.map(ctx).map(c=>({values:{name:c.a.name,ret20:c.m?.ret20,revenue:c.f.revenueGrowth,profit:c.f.profitGrowth,cash:c.f.operatingCash,ratio:c.f.cashRatio,period:c.f.period||c.etf.period||null},cells:[`<button class=\\"stock-link\\" onclick=\\"setAsset(\'${c.a.code}\',\'research\')\\">${esc(c.a.name)}</button>`,`<span class=\\"${cls(c.m?.ret20)}\\">${change(c.m?.ret20)}</span>`,change(c.f.revenueGrowth),change(c.f.profitGrowth),billions(c.f.operatingCash,c.f.currency||c.a.currency||\'CNY\'),E.valid(c.f.cashRatio)?num(c.f.cashRatio)+\'×\':\'—\',esc(c.f.period||c.etf.period||\'ETF / 未返回\')]}));\\n return riskDataTable(\'researchPool\',\'研究池价格增长与现金表\',[[\'name\',\'标的\'],[\'ret20\',\'20日价格\'],[\'revenue\',\'营收同比\'],[\'profit\',\'净利同比\'],[\'cash\',\'经营现金\',\'按原始金额排序，保留报告币种，不换汇\'],[\'ratio\',\'现金 / 净利\'],[\'period\',\'报告期\']],rows);\\n}\\nfunction marketFlowV4(){return `<div class=\\"grid-two\\">${panel(\'个股资金统计的证据\',`<div class=\\"panel-body\\">${WATCH_CODES.map(ctx).filter(c=>c.a.type===\'stock\').map(c=>finding(c.a.name,c.flows.length?`截至${c.flows.at(-1).date}近5条分类净额${billions(c.flow5)}；同期价格趋势${trend(c.m).text}。`:\'接口未返回有效资金流，保持缺失。\',c.f.period?`再核对${c.f.period}经营现金${billions(c.f.operatingCash,c.f.currency||c.a.currency||\'CNY\')}；公司现金流与二级市场资金流是不同概念。`:\'财务披露尚未返回。\',c.flow5<0?\'warn\':\'neutral\')).join(\'\')}</div>`)}${panel(\'四种口径不能互相替代\',`<div class=\\"panel-body\\">${[[\'大单统计\',\'按供应商交易分类汇总，不是机构真实账户。\'],[\'公司经营现金\',\'财报累计经营活动净现金，与股票交易资金不同。\'],[\'ETF份额申赎\',\'需份额与净值数据，不用成交量或股票资金流替代。\'],[\'北向与一致预期\',\'没有获取有效披露时保持缺失，不补造实时净流入。\']].map(([t,p])=>finding(t,p,\'保留单位、时间及来源后再比较。\')).join(\'\')}</div>`)}</div>`}\\nconst originalDataCenter=dataCenter;\\nfunction dataCenterV4(){return originalDataCenter()+verificationPanel()}\\nconst originalFactors=factors;\\nfunction factorsV4(){return `<div class=\\"actions panel-space\\">${button(\'使用已接入的质量 / 低波 / 规模\',\\"state.weights=[0,0,1,1,1,0];render()\\",true)}${button(\'恢复完整六因子\',\\"factorPreset(\'equal\')\\")}</div>`+originalFactors()+panel(\'实际子指标与缺失原因\',`<div class=\\"table-wrap\\"><table class=\\"wrap-table\\"><thead><tr><th>股票</th><th>已披露ROE / 现金利润比</th><th>估值口径</th><th>不能补造的指标</th></tr></thead><tbody>${WATCH_CODES.map(ctx).filter(c=>c.a.type===\'stock\').map(c=>`<tr><td>${c.a.name}</td><td>${change(c.f.roe)} / ${num(c.f.cashRatio)}</td><td>PE ${num(c.f.pe,1)} / PB ${num(c.f.pb,1)}<div class=\\"table-sub\\">${c.f.period||\'财务未返回\'}</div></td><td>一致预期修正、前瞻增长、完整EBIT/EBITDA与可验证EV未全部接入；缺失的完整因子不评分。</td></tr>`).join(\'\')}</tbody></table></div>`)}\\nwindow.research=researchV4;window.sentiment=sentimentV4;window.valuation=valuationV4;window.etfValuation=etfValuationV4;window.market=marketV4;window.factors=factorsV4;\\n\\nwindow.dataCenter=dataCenterV4;\\n", "views.js": "const NAV=[[\'overview\',\'风险总览\',\'home\'],[\'market\',\'市场与行业\',\'chart\'],[\'watchlist\',\'我的自选\',\'folder\'],[\'account\',\'账户\',\'wallet\'],[\'research\',\'个股七维分析\',\'nodes\'],[\'sentiment\',\'市场情绪偏离\',\'clock\'],[\'valuation\',\'估值与基本面\',\'shield\'],[\'factors\',\'多因子筛选\',\'settings\'],[\'backtest\',\'笑哭脸回测\',\'smile\'],[\'review\',\'研究复盘\',\'plan\'],[\'data\',\'数据与方法\',\'folder\']];\\nconst E=RiskEngine,byCode=c=>CATALOG.find(a=>a.code===c);\\nlet uploaded=null,mode=\'demo\';try{const s=localStorage.getItem(\'risklens-v2-snapshot\');if(s)uploaded=E.validateSnapshot(JSON.parse(s));mode=localStorage.getItem(\'risklens-v2-mode\')||\'demo\'}catch{}\\nconst state={page:\'overview\',code:\'002281\',dimension:0,query:\'\',filter:\'all\',market:\'bench\',metric:\'ret20\',btTab:\'equity\',weights:[1,1,1,1,1,1]};\\nconst bt={capital:1000000,position:50,fee:8,slip:5,lot:100,execution:\'open\',aExecution:\'next_open\',limit:3,start:\'2026-07-27\',end:\'2026-10-29\',enhanced:false,marketGate:false,wyckoff:false};\\nfunction syncThemeControl(){const theme=RiskUserState.validTheme(document.documentElement.dataset.theme),select=document.querySelector(\'#theme-select\'),meta=document.querySelector(\'meta[name=\\"theme-color\\"]\');if(select)select.value=theme;if(meta)meta.setAttribute(\'content\',theme===\'polymarket\'?\'#161f2c\':\'#087f74\')}\\nfunction setWebsiteTheme(value,remember=true){const theme=RiskUserState.validTheme(value);let saved=true;if(remember){try{RiskUserState.saveTheme(theme)}catch{saved=false}}document.documentElement.dataset.theme=theme;render();if(remember)toast((theme===\'polymarket\'?\'已切换 Polymarket 深色\':\'已切换明亮风格\')+(saved?\'\':\'；当前浏览器无法保存偏好\'))}\\nconst data=()=>mode===\'local\'?(localSnapshot||{data_kind:\'local\',instruments:{}}):mode===\'demo\'?E.demo:uploaded||{data_kind:\'uploaded\',instruments:{}};\\nconst obs=c=>data().instruments[c]||null,series=(c,options={})=>E.series(data(),c,{includeLive:true,...options}),asset=()=>byCode(state.code),isDemo=()=>mode===\'demo\';\\nconst num=(v,d=2)=>E.valid(v)?new Intl.NumberFormat(\'zh-CN\',{maximumFractionDigits:d,minimumFractionDigits:d}).format(v):\'—\';\\nconst currency=(v,d=0)=>num(v,d),money=v=>E.valid(v)?new Intl.NumberFormat(\'zh-CN\',{style:\'currency\',currency:state.page===\'backtest\'?(byCode(state.code)?.currency||\'CNY\'):\'CNY\',maximumFractionDigits:0}).format(v):\'—\',change=v=>E.valid(v)?(v>0?\'+\':\'\')+num(v)+\'%\':\'—\',cls=v=>!E.valid(v)?\'muted\':v>=0?\'positive\':\'negative\';\\nconst esc=x=>String(x??\'\').replace(/[&<>\\"\']/g,c=>({\'&\':\'&amp;\',\'<\':\'&lt;\',\'>\':\'&gt;\',\'\\"\':\'&quot;\',\\"\'\\":\'&#39;\'}[c]));\\nfunction pill(t,c=\'neutral\'){return `<span class=\\"pill ${c}\\">${t}</span>`}\\nfunction button(t,action,primary=false,ico=\'\'){return `<button class=\\"btn ${primary?\'primary\':\'\'}\\" onclick=\\"${action}\\">${ico?icon(ico):\'\'}${t}</button>`}\\nfunction title(t,sub,actions=\'\'){return `<div class=\\"page-head\\"><div><h1>${t}</h1><p>${sub}</p></div><div class=\\"head-actions\\">${actions}</div></div>`}\\nfunction panel(t,body,aside=\'\',klass=\'\'){return `<section class=\\"panel ${klass}\\"><div class=\\"panel-head\\"><h2>${t}</h2>${aside}</div>${body}</section>`}\\nfunction metric(t,v,sub){return `<div class=\\"metric\\"><div class=\\"metric-label\\">${t}</div><div class=\\"metric-value num\\">${v}</div><div class=\\"metric-foot\\">${sub}</div></div>`}\\nfunction notice(t,c=\'info\'){return `<div class=\\"notice ${c}\\">${icon(\'info\')}<span>${t}</span></div>`}\\nfunction face(s){return s?`<span class=\\"face ${s.type===\'buy\'?\'teal\':\'red\'}\\">${s.type===\'buy\'?icon(\'smile\'):\'<svg class=\\"icon\\" viewBox=\\"0 0 24 24\\" fill=\\"none\\" stroke=\\"currentColor\\" stroke-width=\\"1.6\\"><circle cx=\\"12\\" cy=\\"12\\" r=\\"9\\"/><path d=\\"M8 9h.1M16 9h.1M8 17q4-6 8 0\\"/></svg>\'}${s.provisional?\'盘中·\':\'\'}${s.filtered?\'已过滤\':s.type===\'buy\'?s.grade+\'级笑脸\':s.grade===\'strong\'?\'强哭脸\':\'哭脸\'}</span>`:\'<span class=\\"small muted\\">无确认信号</span>\'}\\nfunction sourceLine(c){const r=obs(c);return `<span class=\\"small muted\\">${isDemo()?\'合成示例\':esc(r?.source||(mode===\'local\'?\'等待本地行情\':\'待导入\'))} · ${esc(r?.as_of||\'日期待补齐\')}${r&&!r.completed?\' · 盘中未确认\':\'\'}</span>`}\\nfunction selectAsset(id=\'asset-select\',all=false){return `<select id=\\"${id}\\" aria-label=\\"选择研究标的\\" onchange=\\"setAsset(this.value)\\">${(all?CATALOG.filter(a=>a.watch||a.benchmark):[...new Set([...WATCH_CODES,state.code])].map(byCode)).map(a=>`<option value=\\"${a.code}\\" ${a.code===state.code?\'selected\':\'\'}>${esc(a.name)} · ${esc(a.symbol||a.code)}${a.market&&a.market!==\'CN\'?\' / \'+a.market:\'\'}</option>`).join(\'\')}</select>`}\\nfunction spark(vals,color=\'#087f74\'){if(vals.length<2)return \'<span class=\\"muted small\\">待导入</span>\';const lo=Math.min(...vals),range=Math.max(...vals)-lo||1;return `<svg class=\\"inline-spark\\" viewBox=\\"0 0 120 38\\" aria-hidden=\\"true\\"><polyline points=\\"${vals.map((v,i)=>`${2+i/(vals.length-1)*116},${34-(v-lo)/range*30}`).join(\' \')}\\" fill=\\"none\\" stroke=\\"${color}\\" stroke-width=\\"1.8\\"/></svg>`}\\nfunction renderShell(){$(\'#sidebar\').innerHTML=`<div class=\\"brand\\"><svg class=\\"brand-mark\\" viewBox=\\"0 0 40 44\\" aria-hidden=\\"true\\"><path d=\\"M20 1 38 11v9L20 10 9 16v12l11 6 8-4v-7l-8 4v-9l18-9v26L20 44 2 34V11Z\\" fill=\\"currentColor\\"/></svg><div><div class=\\"brand-name\\">观澜</div><div class=\\"brand-sub\\">RISK LENS</div></div></div><div class=\\"nav-label\\">市场观察 · 个股研究</div><nav aria-label=\\"主要导航\\">${NAV.map(([id,t,ico])=>`<button class=\\"nav-item ${state.page===id?\'active\':\'\'}\\" ${state.page===id?\'aria-current=\\"page\\"\':\'\'} onclick=\\"go(\'${id}\')\\">${icon(ico)}${t}</button>`).join(\'\')}</nav><div class=\\"sidebar-bottom\\"><div class=\\"small teal\\"><i class=\\"mini-dot\\"></i>研究工作台 v0.9.0</div><p>6类ETF · ${WATCH_CODES.length}个自选 · 4个技能</p><button class=\\"text-button\\" style=\\"margin-top:10px\\" onclick=\\"go(\'data\')\\">数据来源与方法 ${icon(\'arrow\')}</button></div>`;$(\'#crumb\').textContent=NAV.find(n=>n[0]===state.page)?.[1]||\'研究总览\';$(\'#search-icon\').innerHTML=icon(\'search\');$(\'#data-status\').innerHTML=`<i></i>${mode===\'local\'?(localStatus?.busy?\'真实行情刷新中\':\'行情快照 · \'+(localStatus?.as_of||\'连接中\')):isDemo()?\'合成演示数据\':uploaded?\'已导入快照\':\'待导入数据\'}`;$(\'#mode-toggle\').textContent=hasLocalServer?(mode===\'local\'?\'切换演示模式\':\'返回真实行情\'):isDemo()?\'切换快照模式\':\'返回演示模式\';$(\'#local-refresh\').hidden=!hasLocalServer;$(\'#local-refresh\').disabled=!!localStatus?.busy;syncThemeControl()}\\nfunction researchHref(code){return \'#research/\'+encodeURIComponent(code)}\\nfunction backtestHref(code){return \'#backtest/\'+encodeURIComponent(code)}\\nfunction isAssetRoute(page){return [\'research\',\'backtest\',\'valuation\',\'sentiment\'].includes(page)}\\nfunction assetPageHref(page,code){return \'#\'+page+\'/\'+encodeURIComponent(code)}\\nfunction parseAppRoute(hash){\\n const raw=String(hash||\'\').replace(/^#/,\'\'),parts=raw.split(\'/\'),legacy=parts[0]===\'wyckoff\',page=legacy?\'backtest\':parts[0]||\'overview\';\\n if(!NAV.some(n=>n[0]===page))return {page:\'overview\'};\\n if(!isAssetRoute(page))return {page};\\n if(parts.length===1)return {page,code:null,legacy};\\n try{const code=decodeURIComponent(parts[1]).toUpperCase();return parts.length===2&&/^[A-Z0-9][A-Z0-9.-]{0,31}$/.test(code)?{page,code,legacy}:{page,error:true}}catch{return {page,error:true}}\\n}\\nfunction configureAsset(code){\\n state.code=code;bt.lot=(byCode(code).market||\'CN\')===\'CN\'?100:1;\\n if((byCode(code).market||\'CN\')!==\'CN\')bt.marketGate=false;\\n}\\nfunction applyHashRoute(){\\n const route=parseAppRoute(location.hash);state.page=route.page;state.researchRouteError=!!route.error;\\n state.researchRouteCode=isAssetRoute(route.page)?route.code||(!route.error?state.code:null):null;\\n if(state.researchRouteCode&&byCode(state.researchRouteCode))configureAsset(state.researchRouteCode);\\n if(route.legacy)writeAppRoute(true);\\n state.dimension=0;document.body.classList.remove(\'menu-open\');\\n}\\nfunction resolveResearchRoute(){\\n if(isAssetRoute(state.page)&&state.researchRouteCode&&byCode(state.researchRouteCode)&&state.code!==state.researchRouteCode)configureAsset(state.researchRouteCode);\\n}\\nfunction researchRouteUnavailable(){return isAssetRoute(state.page)&&(state.researchRouteError||state.researchRouteCode&&!byCode(state.researchRouteCode))}\\nfunction unavailableResearchPage(){return title(NAV.find(n=>n[0]===state.page)?.[1]||\'个股研究\',\'按链接中的证券代码定位，数据以当前研究目录为准。\')+notice(state.researchRouteError?\'证券链接格式无效，请从自选标的重新进入。\':`证券 ${esc(state.researchRouteCode)} 尚未载入当前目录。${hasLocalServer&&!localSnapshot&&!localStatus?.errors?.connection?\'正在连接本地数据，载入目录后自动定位。\':\'请先在我的自选中搜索并添加该证券，再打开此链接。\'}`)+button(\'返回我的自选\',\\"go(\'watchlist\')\\",true)}\\nfunction writeAppRoute(replace=false){\\n const hash=isAssetRoute(state.page)?assetPageHref(state.page,state.researchRouteCode||state.code):\'#\'+state.page;\\n if(location.hash!==hash)history[replace?\'replaceState\':\'pushState\'](null,\'\',hash);\\n}\\nfunction go(page){\\n if(!NAV.some(n=>n[0]===page))return;\\n state.page=page;state.researchRouteError=false;state.researchRouteCode=isAssetRoute(page)?state.code:null;\\n document.body.classList.remove(\'menu-open\');writeAppRoute();render();window.scrollTo(0,0);\\n}\\nfunction setAsset(code,page){\\n if(!byCode(code))return toast(\'证券不在当前目录\');\\n configureAsset(code);state.dimension=0;if(page)state.page=page;\\n state.researchRouteError=false;state.researchRouteCode=isAssetRoute(state.page)?code:null;\\n writeAppRoute();render();window.scrollTo(0,0);\\n}\\nfunction toast(t){$(\'#toast\').textContent=t;$(\'#toast\').classList.add(\'show\');clearTimeout(window.toastTimeout);window.toastTimeout=setTimeout(()=>$(\'#toast\').classList.remove(\'show\'),3000)}\\nfunction switchMode(){mode=hasLocalServer?(mode===\'local\'?\'demo\':\'local\'):isDemo()?\'uploaded\':\'demo\';try{localStorage.setItem(\'risklens-v2-mode\',mode)}catch{}render();toast(mode===\'local\'?\'使用本地真实行情；未接入字段留空\':isDemo()?\'当前为合成数据交互演示\':uploaded?\'当前使用导入快照\':\'未导入数据，相关数值保持空缺\')}\\nfunction modal(t,body){delete $(\'#dialog\').dataset.kind;$(\'#dialog\').setAttribute(\'aria-label\',t);$(\'#dialog\').innerHTML=`<div class=\\"dialog-head\\"><h2>${t}</h2><button class=\\"icon-button\\" aria-label=\\"关闭对话框\\" onclick=\\"$(\'#dialog\').close()\\">${icon(\'close\')}</button></div><div class=\\"dialog-body\\">${body}</div>`;$(\'#dialog\').showModal()}\\nfunction banner(){if(mode===\'local\')return `<div class=\\"data-ribbon live-data\\"><span><strong>${localRefreshError?\'刷新请求未提交\':localStatus?.price_result===\'failed\'?\'行情刷新失败\':localStatus?.price_result===\'partial\'?\'真实行情 · 部分更新\':\'真实行情\'}</strong> · 快照 ${esc(localSnapshot?.fetched_at?.replace(\'T\',\' \').replace(\'+08:00\',\'\')||\'待连接\')} 北京时间 · 盘中K线与信号明确标记${localStatus?.busy?\' · \'+esc(localStatus.stage||\'抓取中\')+\' \'+localStatus.done+\'/\'+(localStatus.total||CATALOG.filter(a=>a.watch||a.benchmark).length):\'\'}${Object.keys(localStatus?.errors||{}).length?\' · 失败数据保留上次可用记录\':\'\'}${localStatus?.cache_warning?(localStatus.cache_persisted?\' · 已切换备用缓存目录\':\' · 缓存不可写，行情保留在内存\'):\'\'}${localStatus?.successful_quote_sources?.length?`<small class=\\"market-source-success\\"><strong>本轮行情取数成功</strong> · ${esc(localStatus.successful_quote_sources.join(\'、\'))}</small>`:\'\'}</span><button onclick=\\"openLocalRefreshDetails()\\">行情刷新详情 ${icon(\'arrow\')}</button></div>`;return `<div class=\\"data-ribbon\\"><span>${isDemo()?\'<strong>合成演示</strong> · 行情、财务、排名和绩效均非实际市场结论\':\'<strong>快照研究</strong> · 仅使用已导入数据，缺失保持为空\'}</span><button onclick=\\"go(\'data\')\\">数据覆盖与方法 ${icon(\'arrow\')}</button></div>`}\\nfunction latestSignal(c){return E.signals(series(c)).filter(x=>!x.filtered).at(-1)||null}\\nfunction trend(m){return !m?.ma60?{text:\'样本不足\',type:\'neutral\'}:m.price>m.ma20&&m.price>m.ma60?{text:\'趋势偏强\',type:\'good\'}:m.price<m.ma20&&m.price<m.ma60?{text:\'趋势偏弱\',type:\'warn\'}:{text:\'趋势分歧\',type:\'neutral\'}}\\nfunction strip(){return `<div class=\\"market-strip six\\">${BENCH_CODES.map(c=>{const a=byCode(c),m=E.metrics(series(c));return `<button class=\\"market-tile\\" onclick=\\"setAsset(\'${c}\',\'market\')\\"><div><strong>${a.shortName}</strong><div class=\\"value num ${cls(m?.change)}\\">${m?num(m.price,3):\'—\'} <span>${change(m?.change)}</span></div></div></button>`}).join(\'\')}</div>`}\\nfunction watchTable(list=WATCH_CODES.map(byCode)){return `<div class=\\"table-wrap watch-table-wrap\\"><table class=\\"watch-table\\"><thead><tr>${watchSortHeader(\'name\',\'自选标的\',\'按证券名称排序\')}${watchSortHeader(\'industry\',\'行业 / 类型\')}${watchSortHeader(\'price\',mode===\'local\'?\'最新价 / 状态\':isDemo()?\'合成价格\':\'快照价格\',\'按原币种价格数值排序，不换汇\')}${watchSortHeader(\'change\',\'日涨跌\')}${watchSortHeader(\'ret5\',\'5日表现\')}${watchSortHeader(\'ret20\',\'20日表现\')}${watchSortHeader(\'ret60\',\'60日表现\',\'需61条有效日线，缺失置后\')}${watchSortHeader(\'ret220\',\'220日表现\',\'需221条有效日线，缺失置后\')}${WATCH_FLOW_WINDOWS.map(n=>watchSortHeader(\'flow\'+n,(n===1?\'当日\':n+\'日\')+\'净流入\',\'股票为超大单+大单净额，ETF为净申赎估算；各自截至资金日期\')).join(\'\')}${watchSortHeader(\'trend\',\'趋势\',\'升序：偏弱、分歧、偏强；样本不足置后\')}${watchSortHeader(\'signal\',\'最近研究信号\',\'按最近信号日期排序，无信号置后\')}${watchSortHeader(\'samples\',\'样本 / 数据时间\')}<th scope=\\"col\\" class=\\"watch-research-column\\">研究</th><th>管理</th></tr></thead><tbody>${sortWatchRows(list).map(a=>{const b=series(a.code),m=E.metrics(b),s=latestSignal(a.code),t=trend(m);return `<tr><td><button class=\\"stock-link\\" onclick=\\"setAsset(\'${a.code}\',\'research\')\\"><span class=\\"stock-name\\">${esc(a.name)}</span><span class=\\"stock-code\\">${esc(a.symbol||a.code)}</span></button></td><td class=\\"muted\\">${esc(a.industry)}<div class=\\"table-sub\\">${({CN:\\"A股\\",HK:\\"港股\\",US:\\"美股\\"})[a.market||\\"CN\\"]} / ${esc(a.currency||\\"CNY\\")}</div></td><td class=\\"num\\">${num(m?.price,m?.price<10?3:2)}<div class=\\"table-sub\\">${!b.length?\'等待行情\':b.at(-1)?.completed===false?\'盘中未确认\':\'收盘\'} ${obs(a.code)?.latest_quote?.timestamp?.slice(11,19)||\'\'}</div></td><td class=\\"num ${cls(m?.change)}\\">${change(m?.change)}</td><td class=\\"num ${cls(m?.ret5)}\\">${change(m?.ret5)}</td><td class=\\"num ${cls(m?.ret20)}\\">${change(m?.ret20)}</td><td class=\\"num watch-performance ${cls(m?.ret60)}\\">${change(m?.ret60)}${!E.valid(m?.ret60)?\'<div class=\\"table-sub\\">历史不足61条</div>\':\'\'}</td><td class=\\"num watch-performance ${cls(m?.ret220)}\\">${change(m?.ret220)}${!E.valid(m?.ret220)?\'<div class=\\"table-sub\\">历史不足221条</div>\':\'\'}</td>${watchFlowCells(a)}<td>${pill(t.text,t.type)}</td><td>${face(s)}<div class=\\"table-sub\\">${s?s.date:\'—\'}</div></td><td>${watchJobText(a.code)}${b.length}条${a.shortHistory?\' · 短样本\':\'\'}<div class=\\"table-sub\\">${obs(a.code)?.as_of||\'待导入\'}</div></td><td class=\\"watch-research-column\\"><div class=\\"watch-research-links\\"><a class=\\"watch-study-link\\" href=\\"${esc(assetPageHref(\'research\',a.code))}\\" aria-label=\\"${esc(a.name)} · 查看七维分析\\">七维分析</a><a class=\\"watch-study-link\\" href=\\"${esc(assetPageHref(\'valuation\',a.code))}\\" aria-label=\\"${esc(a.name)} · 查看估值与基本面\\">基本面</a><a class=\\"watch-study-link\\" href=\\"${esc(assetPageHref(\'sentiment\',a.code))}\\" aria-label=\\"${esc(a.name)} · 查看市场情绪偏离\\">情绪面</a><a class=\\"watch-study-link\\" href=\\"${esc(assetPageHref(\'backtest\',a.code))}\\" aria-label=\\"${esc(a.name)} · 查看回测\\">回测</a></div></td>${watchManagementCell(a)}</tr>`}).join(\'\')||\'<tr><td colspan=\\"19\\" class=\\"empty\\">没有匹配标的。</td></tr>\'}</tbody></table></div><div class=\\"watch-period-note\\">同一表头依次点击：升序 → 降序 → 默认排序；排序时缺失值置后，同值保持原顺序。5日、20日、60日、220日表现按有效日频间隔计算：末值 ÷ 对应间隔前的价格 − 1；分别需要6 / 21 / 61 / 221条日线。停牌与节假日不插值；盘中末根随刷新变化，价格涨跌不含分红再投资。股票资金净流入采用超大单+大单净额；沪市ETF采用清算后份额变化×前一交易日单位净值的净申赎估算，点击「逐日明细」查看来源；当日指各标的行情日期，近N日为截至最新可用资金日的N条记录。行情日资金尚未返回时，当日显示—，另标最近可用日及该日净额；窗口内有缺失的累计值显示—；股票与ETF金额口径不同，排序仅比较数值；其他市场未有可核验数据时保持空缺。金额为原币种，未换汇。</div>`}\\nfunction overview(){const ms=BENCH_CODES.map(c=>E.metrics(series(c))),known=ms.filter(m=>m?.ma10),weak=known.filter(m=>m.price<m.ma10).length,count=WATCH_CODES.filter(c=>series(c).length).length,watchEtfs=WATCH_CODES.filter(c=>byCode(c)?.type===\'etf\').length;return strip()+title(\'研究总览\',\'从市场环境出发，逐层验证个股判断。\',button(\'导入研究快照\',\\"go(\'data\')\\",false,\'folder\'))+`<div class=\\"metrics\\">${metric(\'市场观察池\',\'6类ETF\',\'大盘 / 中盘 / 小盘 / 成长 / 科创\')}${metric(\'我的自选\',WATCH_CODES.length+\'个标的\',(WATCH_CODES.length-watchEtfs)+\'只股票 + \'+watchEtfs+\'只ETF\')}${metric(\'低于MA10\',known.length?weak+\' / \'+known.length:\'—\',\'ETF趋势分布，非全A市场宽度\')}${metric(\'数据覆盖\',count+\' / \'+WATCH_CODES.length,mode===\'local\'?\'真实收盘样本，缺失不补\':isDemo()?\'全部为合成样本\':\'按已导入快照统计\')}</div><div class=\\"grid-main\\">${panel(\'六ETF · 区间相对表现\',`<div class=\\"panel-body performance-bars\\">${BENCH_CODES.map(c=>{const a=byCode(c),m=E.metrics(series(c)),v=m?.[state.metric],width=E.valid(v)?Math.min(48,Math.abs(v)*2):0;return `<button class=\\"performance-row\\" onclick=\\"setAsset(\'${c}\',\'market\')\\"><div><strong>${a.shortName}</strong><small>${c} · ${a.manager}</small></div><div class=\\"center-bar\\"><i style=\\"width:${width}%;left:${v>=0?50:50-width}%;background:${v>=0?\'#df776f\':\'#55a293\'}\\"></i></div><span class=\\"num ${cls(v)}\\">${change(v)}</span></button>`}).join(\'\')}</div><div class=\\"panel-note\\">ETF作为对应指数的观察代理，含跟踪误差；${isDemo()?\'合成表现不用于市场判断。\':\'观察收益不等同未来表现。\'}</div>`,`<div class=\\"segmented\\">${[[\'ret20\',\'近20日\'],[\'ret120\',\'近120日\']].map(([id,t])=>`<button class=\\"${state.metric===id?\'active\':\'\'}\\" onclick=\\"state.metric=\'${id}\';render()\\">${t}</button>`).join(\'\')}</div>`)}${panel(\'研究优先事项\',`<button class=\\"alert-row\\" onclick=\\"setAsset(\'688825\',\'factors\')\\"><span class=\\"alert-mark\\"></span><div class=\\"alert-content\\"><strong>长鑫科技 · 处理短历史</strong><p>长期动量、年波动和两年Beta不足时不补造。</p>${pill(\'样本约束\',\'warn\')}</div></button><button class=\\"alert-row\\" onclick=\\"go(\'sentiment\')\\"><span class=\\"alert-mark\\" style=\\"background:var(--teal)\\"></span><div class=\\"alert-content\\"><strong>价格下跌 ≠ 基本面被错杀</strong><p>先排除结构性问题，再记录催化剂和反证。</p>${pill(\'情绪偏离\',\'good\')}</div></button><button class=\\"alert-row\\" onclick=\\"go(\'factors\')\\"><span class=\\"alert-mark\\"></span><div class=\\"alert-content\\"><strong>多因子 · 统一比较口径</strong><p>仅在六只自选股票内比较，ETF独立分析。</p>${pill(\'截面研究\')}</div></button>`)}</div>${panel(\'我的自选\',watchTable(),button(\'查看全部\',\\"go(\'watchlist\')\\"))}<div class=\\"section-heading\\" style=\\"margin-top:24px\\"><h2>四个技能，串联研究流程</h2></div><div class=\\"skill-grid\\">${SKILL_MAP.map((s,i)=>`<button class=\\"skill-tile\\" onclick=\\"go(\'${[\'sentiment\',\'valuation\',\'factors\',\'backtest\'][i]}\')\\"><span class=\\"skill-index\\">0${i+1}</span><h3>${s.name}</h3><p>${s.detail}</p><span class=\\"text-button\\">进入模块 ${icon(\'arrow\')}</span></button>`).join(\'\')}</div>`}\\nfunction market(){const selected=BENCH_CODES.includes(state.code)?state.code:\'588080\',a=byCode(selected),b=series(selected),m=E.metrics(b);return title(\'市场与行业\',\'六类ETF看市场结构，外围事件看产业传导。\',pill(\'ETF代理 ≠ 指数本身\'))+`<div class=\\"filter-tabs panel-space\\">${[[\'bench\',\'六ETF监控\'],[\'external\',\'外围与产业链\'],[\'flow\',\'资金与数据口径\']].map(([id,t])=>`<button class=\\"filter-chip ${state.market===id?\'active\':\'\'}\\" onclick=\\"state.market=\'${id}\';render()\\">${t}</button>`).join(\'\')}</div>${state.market===\'external\'?externalMarket():state.market===\'flow\'?flowMarket():`<div class=\\"etf-grid\\">${BENCH_CODES.map(c=>{const a=byCode(c),b=series(c),m=E.metrics(b),t=trend(m);return `<button class=\\"etf-tile ${c===selected?\'selected\':\'\'}\\" onclick=\\"setAsset(\'${c}\')\\"><div class=\\"etf-title\\"><strong>${a.shortName}</strong>${pill(t.text,t.type)}</div><div class=\\"table-sub\\">${c} · ${a.manager} · ${a.industry}</div><div class=\\"etf-price num\\">${num(m?.price,3)} <small class=\\"${cls(m?.change)}\\">${change(m?.change)}</small></div>${spark(b.slice(-40).map(x=>x.close))}<div class=\\"etf-foot\\"><span>20日 ${change(m?.ret20)}</span><span>60日回撤 ${change(m?.drawdown)}</span></div></button>`}).join(\'\')}</div><div class=\\"grid-main\\">${panel(a.name+\' · 趋势观察\',b.length?`<div class=\\"legend\\"><span><i></i>${isDemo()?\'合成价格\':\'导入收盘价\'}</span><span>${obs(selected).as_of}</span></div><div class=\\"chart-wrap\\">${lineChart(b.slice(-80).map(x=>x.close),{height:270,labels:[b.at(-Math.min(80,b.length)).date.slice(5),b.at(-1).date.slice(5)]})}</div>`:\'<div class=\\"empty\\">暂无价格序列，请导入快照。</div>\',button(\'查看信号\',`setAsset(\'${selected}\',\'backtest\')`))}${panel(\'趋势检查\',`<div class=\\"panel-body\\">${[[\'价格 / MA10\',m?num(m.price,3)+\' / \'+num(m.ma10,3):\'—\'],[\'MA20 / MA60\',m?num(m.ma20,3)+\' / \'+num(m.ma60,3):\'—\'],[\'20日年化波动\',change(m?.vol20)],[\'数据状态\',obs(selected)?.completed?\'声明为完整收盘\':\'缺失或盘中\']].map(([n,v])=>`<div class=\\"definition-row\\"><span>${n}</span><strong class=\\"num\\">${v}</strong></div>`).join(\'\')}</div><div class=\\"panel-note\\">上涨家数、跌停家数与全市场宽度待接入。六ETF属于宽基/风格观察。</div>`)}</div>`}`}\\nfunction externalMarket(){return `<div class=\\"grid-two\\">${OVERSEAS.map(([name,t,desc])=>panel(name,`<div class=\\"panel-body\\">${pill(\'尚未接入行情/事件\')}<h3 style=\\"margin-top:14px\\">${t}</h3><p class=\\"muted small\\" style=\\"margin:10px 0 18px\\">${desc}</p><div class=\\"definition-row\\"><span>读数 / 时间</span><strong>— / 待补齐</strong></div></div>`)).join(\'\')}</div>${panel(\'产业链验证清单\',`<div class=\\"table-wrap\\"><table><thead><tr><th>链路</th><th>观察证据</th><th>自选映射</th><th>需反向核实</th></tr></thead><tbody>${[[\'AI互联\',\'资本开支、迭代、订单与交付\',\'光迅科技 / 长飞光纤\',\'客户、产品和收入暴露\'],[\'存储周期\',\'DRAM价格、库存与供给\',\'长鑫科技\',\'涨价能否覆盖折旧与扩产\'],[\'制造周期\',\'利用率、晶圆价格与资本开支\',\'中芯国际\',\'增长能否带来现金创造\'],[\'市场活跃度\',\'交易活跃与付费产品转化\',\'同花顺\',\'短期热度能否持续\'],[\'材料周期\',\'锂价、库存、成本与回款\',\'天华新能\',\'低基数增长能否持续\']].map(r=>`<tr>${r.map(c=>`<td>${c}</td>`).join(\'\')}</tr>`).join(\'\')}</tbody></table></div>`)}`}\\nfunction flowMarket(){return `<div class=\\"grid-two\\">${panel(\'资金流：分开四种口径\',`<div class=\\"panel-body\\">${[[\'大单/主力统计\',\'行情商分类不等于真实机构身份\'],[\'融资净买入\',\'买入减偿还额，非全市场机构资金\'],[\'ETF份额与申赎\',\'份额变化×净值仅为申赎规模估算\'],[\'北向披露\',\'按实际可用频率，不伪造实时净流入\']].map(([a,b])=>`<div class=\\"rule-row\\"><div><strong>${a}</strong><p>${b}</p></div></div>`).join(\'\')}</div>`)}${panel(\'当前数据覆盖\',`<div class=\\"panel-body\\">${[[\'价格与成交量\',mode===\'local\'?\'新浪/腾讯真实日线\':isDemo()?\'合成序列\':\'按导入序列\'],[\'个股资金流\',isDemo()?\'合成netFlow\':\'缺失为null\'],[\'ETF资金流\',\'不以股票大单替代申赎\'],[\'机构持仓与融资\',\'尚未接入\'],[\'舆情与盈利预测\',\'尚未接入\']].map(([a,b])=>`<div class=\\"definition-row\\"><span>${a}</span><strong>${b}</strong></div>`).join(\'\')}</div>`)}</div>`}\\nfunction filteredStocks(){return WATCH_CODES.map(byCode).filter(a=>(state.filter===\'all\'||a.type===state.filter)&&(!state.query||[a.name,a.code,a.industry].some(s=>s.includes(state.query))))}\\nfunction watchlist(){return title(\'我的自选\',\'股票与ETF采用不同分析口径；研究范围以你的清单为准。\',button(\'比较多因子\',\\"go(\'factors\')\\",true,\'settings\'))+`<div class=\\"toolbar\\"><div class=\\"filter-tabs\\">${[[\'all\',\'全部 8\'],[\'stock\',\'股票 6\'],[\'etf\',\'ETF 2\']].map(([id,t])=>`<button class=\\"filter-chip ${state.filter===id?\'active\':\'\'}\\" onclick=\\"state.filter=\'${id}\';render()\\">${t}</button>`).join(\'\')}</div><input placeholder=\\"名称 / 代码 / 行业\\" aria-label=\\"筛选自选\\" value=\\"${esc(state.query)}\\" oninput=\\"state.query=this.value;$(\'#watch-rows\').innerHTML=watchTable(filteredStocks())\\"></div><section class=\\"panel\\"><div id=\\"watch-rows\\">${watchTable(filteredStocks())}</div></section><div style=\\"margin-top:18px\\">${notice(\'长鑫科技：688825，上市日2026-07-27；不足一年/两年时不计算长期因子。515980与588080进入ETF成分、估值及份额观察，不与公司财务因子混排。\')}</div>`}\\n", "local-connector.js": "let localSnapshot=null,localStatus=null,localPolling=null,localRefreshError=\'\',localRefreshPending=false;\\nconst MARKET_KEYS={\\n futu:{name:\'富途\',path:\'/api/market-keys/futu/test\',url:\'https://open.futunn.com/dashboard\',\\n  help:\'支持 AppKey ID 与 PEM 私钥签名，也支持具备行情权限的 OAuth 访问令牌。\'},\\n ifind:{name:\'同花顺 iFinD\',path:\'/api/ifind/test\',url:\'https://mcp.51ifind.com/\',\\n  help:\'A 股与场内 ETF 的备用报价。分别测试两个市场的样例报价。\'},\\n massive:{name:\'Massive\',path:\'/api/market-keys/massive/test\',url:\'https://massive.com/dashboard\',\\n  help:\'用于美股和 ETF 的搜索与日线，以及 SOX 指数和 BTC/USD 日线。分别测试三类数据的访问权限。\'},\\n pingan:{name:\'平安证券\',path:\'/api/market-keys/pingan/test\',url:\'https://stock.pingan.com/huodong/aiskill/skillPage/index.html#/\',\\n  help:\'管理平安证券行情查询的 API Key。测试会请求 A 股样例报价。\'}\\n};\\nconst marketKeyState=Object.fromEntries(Object.keys(MARKET_KEYS).map(id=>[id,{testing:false,result:null,error:\'\'}]));\\nlet verifiedMarketKeyStatuses=null;\\nconst hasLocalServer=window.RISKLENS_LOCAL===true;\\nasync function requestLocalPost(path,payload){\\n const send=()=>fetch(path,{method:\'POST\',mode:\'same-origin\',\\n  headers:{\'X-RiskLens-Token\':window.RISKLENS_TOKEN||\'\',...(payload?{\'Content-Type\':\'application/json\'}:{})},\\n  body:payload?JSON.stringify(payload):undefined});\\n let response=await send(),body=await response.json().catch(()=>null);\\n if(response.status===403&&body?.code===\'stale_session\'){\\n  const session=await fetch(\'/api/session\',{mode:\'same-origin\',cache:\'no-store\'});\\n  const fresh=session.ok?await session.json().catch(()=>null):null;\\n  if(!fresh?.token)throw Error(\'无法建立行情服务会话（HTTP \'+session.status+\'），请确认网页连接的是新版 LanCloudRisk 服务。\');\\n  window.RISKLENS_TOKEN=fresh.token;\\n  response=await send();body=await response.json().catch(()=>null);\\n }\\n if(!response.ok||!body)throw Object.assign(Error(body?.error||\'本地服务响应异常（HTTP \'+response.status+\'）\'),{\\n  code:body?.code||(!body?\'invalid_api_response\':undefined),status:response.status\\n });\\n return body;\\n}\\nasync function refreshRequest(){\\n const body=await requestLocalPost(\'/api/refresh\');\\n if(typeof body.started!==\'boolean\')throw Error(\'本地服务未返回刷新状态\');\\n return body.started;\\n}\\nfunction marketKeyStatus(id){return verifiedMarketKeyStatuses?.[id]||localStatus?.market_keys?.[id]||(id===\'ifind\'?localStatus?.ifind:null)}\\nfunction marketKeySection(id,provider){\\n const status=marketKeyStatus(id),{testing,result,error}=marketKeyState[id];\\n const configured=status?.configured??result?.configured;\\n const label=testing?\'正在测试…\':configured===undefined?\'待验证\':configured?\'已配置\':\'未配置\';\\n const summary={ok:\'行情测试通过\',partial:\'部分行情测试通过\',failed:\'行情测试未通过\'}[result?.result];\\n const report=result?`<div class=\\"notice\\" role=\\"status\\"><strong>${esc(summary)}${result.saved?\' · 密钥已保存\':\'\'}</strong>\\n  ${result.save_error?`<p>${esc(result.save_error)}</p>`:\'\'}\\n  <div class=\\"market-key-checks\\">${result.checks.map(check=>`<div>${esc(check.market)} ${esc(check.symbol)} · ${check.ok?\\n   [num(check.price,3),check.timestamp,check.detail].filter(Boolean).map(esc).join(\' · \'):esc(check.error)}</div>`).join(\'\')}</div></div>`:\'\';\\n return `<section class=\\"market-key-card\\" aria-labelledby=\\"market-key-${id}-title\\">\\n  <header class=\\"market-key-card-head\\"><h4 id=\\"market-key-${id}-title\\">${esc(provider.name)}</h4><strong>${label}</strong></header>\\n  <p class=\\"small muted\\">${esc(provider.help)}</p>\\n  <div class=\\"actions\\">\\n   <button type=\\"button\\" class=\\"btn primary\\" onclick=\\"openMarketKey(\'${id}\')\\" ${testing?\'disabled\':\'\'}>${configured?\'更换密钥\':\'输入或更换密钥\'}</button>\\n   <button type=\\"button\\" class=\\"btn\\" onclick=\\"runMarketKeyTest(\'${id}\')\\" ${testing?\'disabled\':\'\'}>测试已配置密钥</button>\\n   <a href=\\"${esc(provider.url)}\\" target=\\"_blank\\" rel=\\"noopener noreferrer\\">申请 / 管理密钥 ↗</a>\\n   ${id===\'futu\'?\'<a href=\\"https://open.futunn.com/zh-cn/mcp-docs/quick-start\\" target=\\"_blank\\" rel=\\"noopener noreferrer\\">富途 MCP 授权说明 ↗</a>\':\'\'}\\n  </div>\\n  ${testing?`<p class=\\"small muted\\" role=\\"status\\">正在请求 ${esc(provider.name)} 样例行情，请稍候。</p>`:\'\'}\\n  ${error?`<div class=\\"notice\\" role=\\"alert\\">${esc(error)}</div>`:report}\\n  ${configured===false&&status?.message&&!result&&!error?`<p class=\\"small muted\\">${esc(status.message)}</p>`:\'\'}\\n </section>`;\\n}\\nfunction marketKeyPanel(){\\n const entries=Object.entries(MARKET_KEYS);\\n return panel(\'行情密钥专区\',`<div class=\\"panel-body market-key-panel\\">\\n  <h3>密钥管理</h3>\\n  <p class=\\"small muted\\">新密钥通过至少一项样例测试后保存到当前部署。</p>\\n  <div class=\\"market-key-grid\\">${entries.map(([id,provider])=>marketKeySection(id,provider)).join(\'\')}</div>\\n </div>`,\'\',\'panel-space\');\\n}\\nfunction openMarketKey(id){\\n const provider=MARKET_KEYS[id];\\n if(!provider||marketKeyState[id].testing)return;\\n const futu=id===\'futu\',signing=futu&&marketKeyStatus(id)?.auth_mode!==\'oauth\';\\n modal(\'配置 \'+provider.name+\' 行情密钥\',`<form class=\\"market-key-form\\" method=\\"post\\" onsubmit=\\"confirmMarketKey(event,\'${id}\')\\" autocomplete=\\"off\\">\\n  ${futu?`<label for=\\"futu-auth-mode\\">富途认证方式</label>\\n  <select id=\\"futu-auth-mode\\" name=\\"auth-mode\\" onchange=\\"updateFutuKeyForm(this)\\">\\n   <option value=\\"appkey\\" ${signing?\'selected\':\'\'}>AppKey 签名</option><option value=\\"oauth\\" ${signing?\'\':\'selected\'}>OAuth 访问令牌</option>\\n  </select>`:\'\'}\\n  <label for=\\"market-key-input\\">${futu?(signing?\'AppKey ID\':\'OAuth 访问令牌\'):esc(provider.name+\' API Key\')}</label>\\n  <input id=\\"market-key-input\\" name=\\"provider-key\\" type=\\"password\\" required maxlength=\\"2048\\" autocomplete=\\"off\\" spellcheck=\\"false\\" autofocus>\\n  ${futu?`<fieldset class=\\"market-key-signing\\" ${signing?\'\':\'hidden disabled\'}>\\n   <label for=\\"futu-signing-algorithm\\">签名算法</label>\\n   <select id=\\"futu-signing-algorithm\\" name=\\"signing-algorithm\\"><option value=\\"Ed25519\\">Ed25519</option><option value=\\"RSA-SHA256\\">RSA-SHA256</option></select>\\n   <label for=\\"futu-private-key\\">PEM 私钥</label>\\n   <textarea id=\\"futu-private-key\\" name=\\"private-key\\" required rows=\\"4\\" maxlength=\\"8192\\" autocomplete=\\"off\\" spellcheck=\\"false\\" placeholder=\\"粘贴包含 BEGIN 和 END 的完整私钥\\"></textarea>\\n   <p class=\\"small muted\\">AppKey ID、公钥与私钥必须配套；这里的签名算法须与富途控制台一致。Mac 自动查找 Homebrew OpenSSL 3；未安装时运行 brew install openssl@3，再重启服务。</p>\\n  </fieldset>`:\'\'}\\n  <p class=\\"small muted\\">更换失败时继续使用之前的设置。</p>\\n  <p class=\\"notice\\" data-market-key-error role=\\"alert\\" hidden></p>\\n  <div class=\\"actions\\"><button type=\\"submit\\" class=\\"btn primary\\">确认并测试</button></div>\\n </form>`);\\n if(futu){\\n  const dialog=document.getElementById(\'dialog\'),form=dialog.querySelector(\'form\');\\n  dialog.addEventListener(\'close\',()=>form.reset(),{once:true});\\n }\\n}\\nfunction updateFutuKeyForm(select){\\n const form=select.form,signing=select.value===\'appkey\',fields=form.querySelector(\'fieldset\');\\n form.querySelector(\'label[for=\\"market-key-input\\"]\').textContent=signing?\'AppKey ID\':\'OAuth 访问令牌\';\\n form.elements.namedItem(\'provider-key\').value=\'\';\\n form.elements.namedItem(\'private-key\').value=\'\';\\n fields.hidden=fields.disabled=!signing;\\n}\\nasync function confirmMarketKey(event,id){\\n event.preventDefault();\\n const form=event.currentTarget,input=form.elements.namedItem(\'provider-key\');\\n const button=form.querySelector(\'button[type=\\"submit\\"]\'),feedback=form.querySelector(\'[data-market-key-error]\');\\n const token=input.value.trim();\\n if(!token){input.focus();return;}\\n if(marketKeyState[id].testing)return;\\n const payload={token};\\n const privateKey=form.elements.namedItem(\'private-key\');\\n if(id===\'futu\'){\\n  payload.mode=form.elements.namedItem(\'auth-mode\').value;\\n  if(payload.mode===\'appkey\'){\\n   payload.algorithm=form.elements.namedItem(\'signing-algorithm\').value;\\n   payload.private_key=privateKey.value.trim();\\n  }\\n }\\n button.disabled=true;\\n feedback.hidden=true;\\n const answered=await runMarketKeyTest(id,payload),result=marketKeyState[id].result;\\n if(answered&&(id!==\'futu\'||result.saved)){\\n  input.value=\'\';\\n  if(privateKey)privateKey.value=\'\';\\n  if(form.isConnected)document.getElementById(\'dialog\').close();\\n }else{\\n  feedback.textContent=marketKeyState[id].error||result?.save_error||result?.checks.filter(check=>!check.ok)\\n   .map(check=>check.market+\' \'+check.symbol+\' · \'+check.error).join(\'\\\\n\')||\'测试未能保存密钥\';\\n  feedback.hidden=false;\\n }\\n button.disabled=false;\\n}\\nasync function runMarketKeyTest(id,payload={}){\\n const current=marketKeyState[id];\\n if(current.testing)return false;\\n current.testing=true;current.error=\'\';current.result=null;\\n render();\\n try{\\n  const result=await requestLocalPost(MARKET_KEYS[id].path,payload);\\n  if(!Array.isArray(result.checks))throw Error(\'本地服务未返回测试明细\');\\n  current.result=result;\\n  verifiedMarketKeyStatuses=result.market_keys||null;\\n  return true;\\n }catch(error){\\n  current.error=error.code===\'invalid_api_response\'||error.status===404||error.status===405||error instanceof TypeError\\n   ?\'当前页面无法连接行情服务，请确认网页连接的是新版 LanCloudRisk 服务。\':error.message;\\n  return false;\\n }finally{\\n  current.testing=false;\\n  render();\\n }\\n}\\nfunction quoteAttemptTable(attempts){\\n const labels={ok:\'成功\',partial:\'部分成功\',failed:\'失败\',skipped:\'跳过\'};\\n return `<div class=\\"quote-attempt-table\\"><table><thead><tr><th>时间</th><th>阶段</th><th>标的</th><th>来源</th><th>结果</th><th>耗时</th><th>详情</th></tr></thead><tbody>\\n  ${attempts.map(row=>`<tr><td>${esc(row.at?.replace(\'T\',\' \').slice(0,19)||\'—\')}</td><td>${esc(row.stage)}</td><td>${esc(row.target||\'—\')}</td><td>${esc(row.provider)}</td>\\n   <td>${esc(labels[row.status]||row.status)}</td><td>${Number.isFinite(row.elapsed_ms)?esc(row.elapsed_ms+\' ms\'):\'—\'}</td><td>${esc(row.detail||\'—\')}</td></tr>`).join(\'\')}\\n </tbody></table></div>`;\\n}\\nfunction localRefreshDetails(status){\\n if(localRefreshError)return `<p class=\\"notice\\" role=\\"alert\\">${esc(localRefreshError)}</p>`;\\n if(!status&&localRefreshPending)return \'<p class=\\"small muted\\" role=\\"status\\">正在提交刷新请求…</p>\';\\n const attempts=status?.quote_attempts||[];\\n const sourceErrors=attempts.length?[]:Object.entries(status?.quote_sources||{}).flatMap(([stage,sources])=>Object.entries(sources).map(([source,error])=>[stage+\' · \'+source,error]));\\n const errors=[...sourceErrors,...Object.entries(status?.errors||{}).filter(([key])=>\\n  !(key===\'A股初始报价\'&&status.quote_sources?.[\'初始报价\']&&Object.keys(status.quote_sources[\'初始报价\']).length)\\n  &&!(key===\'A股二次报价\'&&status.quote_sources?.[\'二次报价\']&&Object.keys(status.quote_sources[\'二次报价\']).length))];\\n const label=status?.busy?(status.stage||\'刷新中\'):{ok:\'行情刷新完成\',partial:\'行情部分更新\',failed:\'行情刷新失败\'}[status?.price_result];\\n const time=(status?.busy?status.started_at:status?.last_refresh)?.replace(\'T\',\' \').slice(0,19);\\n return `${label?`<p class=\\"small muted\\" role=\\"status\\">${esc(label)}${time?\' · \'+esc(time)+\' 北京时间\':\'\'}</p>`:\'\'}\\n  ${attempts.length?quoteAttemptTable(attempts):\'<p class=\\"small muted\\">本轮暂无行情源记录。</p>\'}\\n  ${errors.length?`<ul class=\\"quote-refresh-errors\\">${errors.map(([source,error])=>`<li><strong>${esc(source)}</strong> · ${esc(error)}</li>`).join(\'\')}</ul>`:\'\'}`;\\n}\\nfunction openLocalRefreshDetails(status=localStatus){\\n modal(\'行情刷新详情\',`<div id=\\"quote-refresh-content\\">${localRefreshDetails(status)}</div>`);\\n document.getElementById(\'dialog\').dataset.kind=\'quote-refresh\';\\n}\\nfunction updateLocalRefreshDetails(){\\n const dialog=document.getElementById(\'dialog\');\\n if(!dialog?.open||dialog.dataset.kind!==\'quote-refresh\')return;\\n const content=dialog.querySelector(\'#quote-refresh-content\'),table=content.querySelector(\'.quote-attempt-table\');\\n const top=table?.scrollTop||0,left=table?.scrollLeft||0;\\n content.innerHTML=localRefreshDetails(localStatus);\\n content.querySelector(\'.quote-attempt-table\')?.scrollTo(left,top);\\n}\\nfunction localPanel(){if(!hasLocalServer)return \'\';const s=localStatus;return panel(\'本地数据连接\',`<div class=\\"panel-body\\"><div class=\\"definition-row\\"><span>连接状态</span><strong>${s?.busy?(s.stage||\'刷新中\')+\' · \'+s.done+\' / \'+s.total:s?.price_result===\'failed\'?\'刷新失败，保留可用快照\':s?.price_result===\'partial\'?\'行情部分更新\':s?.price_result===\'ok\'?\'行情刷新完成\':s?.errors?.connection?\'本地服务连接失败\':s?\'本地服务已连接\':\'正在连接\'}</strong></div><div class=\\"definition-row\\"><span>行情样本覆盖</span><strong>${s?.coverage??0} / ${s?.total??CATALOG.filter(a=>a.watch||a.benchmark).length} · ${esc(s?.as_of||\'待获取\')}</strong></div><div class=\\"definition-row\\"><span>最近刷新尝试（北京时间）</span><strong>${esc((s?.busy?s.started_at:s?.last_refresh)||\'—\')}</strong></div><div class=\\"definition-row\\"><span>本地缓存</span><strong>${esc(s?.cache_path||(s?.cache_persisted===false?\'仅保留在内存\':\'待获取\'))}</strong></div>${s?.cache_warning?`<div class=\\"notice\\" style=\\"margin-top:12px\\">${esc(s.cache_warning)}</div>`:\'\'}<p class=\\"small muted\\" style=\\"margin:13px 0\\">A 股及 A 股 ETF 依次尝试腾讯、东方财富、平安证券、同花顺 iFinD、富途、新浪；非 A 股（含港美股 ETF、A50 现货指数、美元/离岸人民币等）依次尝试富途、Yahoo Finance、腾讯、东方财富、同花顺 iFinD、新浪。报价、日线、搜索和添加核验共用市场顺序。失败后继续下一家，单标的成功后停止；缺少同一标的适配时记录跳过。先复核历史日线，再更新当天 K 线；来源、复权口径和延迟状态以实际返回为准。盘中 K 线及信号标为未确认，回测成交只使用收盘确认样本。</p><div class=\\"actions\\">${button(\'刷新真实行情\',\\"refreshLocalData()\\",true,\'refresh\')}${button(\'行情刷新详情\',\\"openLocalRefreshDetails()\\")}${button(\'下载当前快照\',\\"downloadLocalSnapshot()\\",false,\'download\')}</div><p class=\\"small muted\\" style=\\"margin-top:14px\\">已接入：日K、累计报价量、财务披露、历史资金流、公告、ETF持仓/净值及外围代理行情。各字段以实际来源和日期为准；一致预期与独立舆情样本尚未接入。</p></div>`,\'\',\'panel-space\')}\\nasync function connectLocal(){if(!hasLocalServer)return;try{const [sr,dr]=await Promise.all([fetch(\'/api/status\',{cache:\'no-store\'}),fetch(\'/api/snapshot\',{cache:\'no-store\'})]);if(!sr.ok||!dr.ok)throw Error(\'本地服务响应异常\');const status=await sr.json(),raw=await dr.json(),previousStatus=localStatus,changed=raw.fetched_at!==localSnapshot?.fetched_at||raw.data_revision!==localSnapshot?.data_revision||raw.watchlist_revision!==localSnapshot?.watchlist_revision||!localSnapshot;const clean=E.validateSnapshot(raw);if(clean.catalog)syncWatchCatalog(clean.catalog);for(const [code,r] of Object.entries(clean.instruments)){const source=raw.instruments[code];for(const key of [\'fetched_at\',\'volume_unit\',\'latest_quote\',\'provider_url\',\'skipped_rows\',\'closed_as_of\',\'previous_close_check\',\'history_checked_at\',\'financial_history\',\'announcements\',\'etf\',\'nav\',\'flows\',\'etf_flow\',\'main_capital_flow\',\'research_evidence\',\'research_errors\',\'research_fetched_at\',\'market\',\'currency\',\'timezone\',\'international_method\'])r[key]=source[key];}for(const key of [\'fetched_at\',\'closed_as_of\',\'previous_session\',\'shanghai_index\',\'external\',\'sectors\',\'geopolitics\',\'capital_flow_direction\',\'financial_news\',\'catalog\',\'watchlist_revision\',\'data_revision\'])clean[key]=raw[key];clean.data_kind=\'local\';localSnapshot=clean;localStatus=status;updateLocalRefreshDetails();if(clean.as_of&&Object.keys(clean.instruments).length&&!bt.endTouched){bt.end=clean.as_of;if(!bt.startTouched&&bt.start>bt.end)bt.start=Object.values(clean.instruments)[0].bars[0]?.date||bt.end;}if(changed||state.page===\'data\'||state.page===\'research\'&&JSON.stringify(previousStatus?.research_jobs)!==JSON.stringify(status.research_jobs))render();else{renderShell();const ribbon=document.querySelector(\'.data-ribbon\');if(ribbon)ribbon.outerHTML=banner();}if(status.price_result===\'failed\'&&!status.busy&&(previousStatus?.busy||localRefreshPending)&&previousStatus?.last_refresh!==status.last_refresh)toast(\'行情刷新失败，已保留可用快照。请查看连接详情\');if(status.busy||Object.values(status.research_jobs||{}).some(j=>j.status===\'loading\')||Object.values(status.asset_jobs||{}).some(j=>j.status===\'loading\')||status.data_revision!==raw.data_revision){clearTimeout(localPolling);localPolling=setTimeout(connectLocal,2200)}}catch(e){localStatus={busy:false,coverage:0,errors:{connection:e.message}};updateLocalRefreshDetails();render();toast(\'本地数据连接失败：\'+e.message)}}\\nasync function refreshLocalData(){\\n if(!hasLocalServer||localRefreshPending)return;\\n localRefreshPending=true;localRefreshError=\'\';\\n openLocalRefreshDetails(null);\\n try{\\n  const started=await refreshRequest();\\n  toast(started?\'正在抓取真实行情，完成后自动更新\':\'行情已在刷新，完成后自动更新\');\\n  await connectLocal();\\n }catch(e){\\n  localRefreshError=\'刷新请求未提交：\'+e.message;\\n  updateLocalRefreshDetails();\\n  render();\\n  toast(localRefreshError);\\n }finally{localRefreshPending=false}\\n}\\nfunction downloadLocalSnapshot(){if(!localSnapshot)return toast(\'尚无本地快照\');const a=document.createElement(\'a\'),url=URL.createObjectURL(new Blob([JSON.stringify(localSnapshot,null,2)],{type:\'application/json\'}));a.href=url;a.download=\'RiskLens_Market_Snapshot_\'+(localSnapshot.as_of||\'pending\')+\'.json\';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)}\\nfunction liveQuoteLine(code){if(mode!==\'local\')return \'\';const q=obs(code)?.latest_quote;return q?`<div class=\\"small muted\\" style=\\"margin-top:7px\\">${q.quote_only?\'独立报价 · K线未更新\':obs(code)?.completed===false?\'盘中更新\':\'最新报价\'} ${num(q.price,q.price<10?3:2)} · ${esc(q.timestamp?.replace(\'T\',\' \').replace(\'+08:00\',\'\'))} ${byCode(code)?.market&&byCode(code).market!==\'CN\'?esc(obs(code)?.timezone||\'交易所时区\'):\'北京时间\'}${q.source?\' · \'+esc(q.source):\'\'}</div>`:\'\'}\\n\\nfunction verificationPanel(){if(mode!==\'local\')return \'\';const names={verified:\'已复核\',repaired:\'已修正\',missing:\'缺失\'};return panel(\'前一交易日收盘复核\',`<div class=\\"table-wrap\\"><table><thead><tr><th>标的</th><th>复核交易日</th><th>结果</th><th>旧 / 新收盘</th><th>历史重取时间</th></tr></thead><tbody>${CATALOG.map(a=>{const check=obs(a.code)?.previous_close_check;return `<tr><td>${a.name}</td><td>${check?.date||\'—\'}</td><td>${pill(names[check?.status]||\'未执行\',check?.status===\'missing\'?\'warn\':\'good\')}</td><td class=\\"num\\">${num(check?.old_close,3)} / ${num(check?.new_close,3)}</td><td>${esc(check?.checked_at?.replace(\'T\',\' \')||\'—\')}</td></tr>`}).join(\'\')}</tbody></table></div><div class=\\"panel-note\\">先重新获取历史K线并覆盖核对前一交易日，再读取最新报价更新当天OHLC。若前日记录缺失，不自动宣称收盘已确认。</div>`,\'\',\'panel-space\')}\\n", "research-views.js": "function stockHeader(){const a=asset(),m=E.metrics(series(a.code));return `<section class=\\"panel panel-space\\"><div class=\\"panel-body stock-summary\\"><div class=\\"stock-header\\"><div class=\\"stock-emblem\\">${a.name[0]}</div><div><h2 style=\\"font-size:21px\\">${a.name} <span class=\\"stock-code\\">${a.code}</span></h2><div class=\\"stock-meta\\"><span>${a.industry}</span>${pill(a.type===\'etf\'?\'ETF适配\':\'公司研究\',\'good\')}${a.shortHistory?pill(\'短样本\',\'warn\'):\'\'}</div></div></div><div style=\\"text-align:right\\"><div class=\\"stock-price num\\">${num(m?.price,m?.price<10?3:2)}</div><div class=\\"small ${cls(m?.change)}\\">${change(m?.change)} · ${mode===\'local\'?(series(a.code).at(-1)?.completed===false?\'盘中价格\':\'日线收盘\'):isDemo()?\'合成价格\':\'快照价格\'}</div>${liveQuoteLine(a.code)}</div></div><div class=\\"panel-note\\">${sourceLine(a.code)}</div></section>`}\\nfunction radar(){const f=obs(state.code)?.fundamentals,m=E.metrics(series(state.code)),vals=[m?.ret20!==null&&m?.ret20!==undefined?.75:0,f&&E.valid(f.roe)?.75:0,f&&E.valid(f.pe)?.75:0,series(state.code).some(x=>E.valid(x.netFlow))?.75:0,m?.ma60?.75:0,0,0],cx=135,cy=112,r=76,pt=(i,k)=>[cx+Math.sin(i/7*2*Math.PI)*r*k,cy-Math.cos(i/7*2*Math.PI)*r*k];return `<svg class=\\"radar\\" viewBox=\\"0 0 270 225\\" role=\\"img\\" aria-label=\\"七维覆盖示意，不是综合评分\\">${[.3,.6,1].map(k=>`<polygon points=\\"${vals.map((_,i)=>pt(i,k).join(\',\')).join(\' \')}\\" fill=\\"none\\" stroke=\\"#e5ecef\\"/>`).join(\'\')}<polygon points=\\"${vals.map((v,i)=>pt(i,v).join(\',\')).join(\' \')}\\" fill=\\"#087f7418\\" stroke=\\"#087f74\\" stroke-width=\\"1.5\\"/>${[\'行业\',\'基本面\',\'估值\',\'资金\',\'技术\',\'情绪\',\'事件\'].map((n,i)=>{const p=pt(i,1.24);return `<text x=\\"${p[0]}\\" y=\\"${p[1]+3}\\" text-anchor=\\"middle\\" font-size=\\"10\\" fill=\\"#75879a\\">${n}</text>`}).join(\'\')}</svg>`}\\nfunction research(){const a=asset(),d=DIMENSIONS[state.dimension],s=latestSignal(a.code);return title(\'个股七维分析\',\'研究事实、解释与反证分开，七维覆盖不等于买入概率。\',selectAsset()+button(\'信号与回测\',\\"go(\'backtest\')\\",true,\'smile\'))+stockHeader()+`<div class=\\"three-states\\"><div class=\\"state-block\\"><small>研究证据</small><strong>财务与事件待核实</strong><p>${isDemo()?\'合成数值仅用于体验分析结构\':\'财务与事件尚未连接，不生成判断\'}</p></div><div class=\\"state-block warn\\"><small>技术研究信号</small><strong>${s?s.date+\' · \'+(s.type===\'buy\'?s.grade+\'级笑脸\':\'哭脸\'):\'暂无足够信号样本\'}</strong><p>最近已形成信号，不表示今天仍有效</p></div><div class=\\"state-block\\"><small>下一步研究</small><strong>${a.type===\'etf\'?\'成分结构与申赎\':\'验证研究逻辑与反证\'}</strong><p>问题性质在证据不足时保持不确定</p></div></div><div class=\\"research-layout\\"><aside class=\\"panel\\"><div class=\\"panel-head\\"><h2>七维研究地图</h2>${pill(\'覆盖示意\')}</div>${radar()}<ul class=\\"dimension-list\\">${DIMENSIONS.map((v,i)=>`<li><button class=\\"${i===state.dimension?\'active\':\'\'}\\" onclick=\\"state.dimension=${i};render()\\"><span>0${i+1} ${a.type===\'etf\'&&i===1?\'成分与盈利\':v.name}</span>${icon(\'arrow\')}</button></li>`).join(\'\')}</ul><div class=\\"panel-note\\">图形表示字段可用性，不表示研究质量或投资评分；情绪和事件尚缺证据。</div></aside><section class=\\"panel\\"><div class=\\"dimension-summary\\"><div class=\\"chip-line\\">${pill(\'0\'+(state.dimension+1)+\' / \'+d.name,\'good\')}${pill(\'真实证据待补齐\')}</div><h2 style=\\"margin-top:12px\\">${d.title}</h2><p>${a.questions[state.dimension%3]}</p></div>${dimensionReadings()}${d.fields.map(([n,t])=>`<div class=\\"evidence-row\\"><div class=\\"label\\">${n}</div><div><p>${a.type===\'etf\'&&state.dimension===1?\'从成分权重、整体盈利和集中度验证，不把基金当成经营公司。\':t}</p><div class=\\"source\\">${state.dimension===4?\'信号由当前模式的完整历史样本计算\':\'待接入公开披露与可追溯数据\'}</div></div><div class=\\"evidence-status\\">${pill(state.dimension===4?\'可计算\':\'待验证\',state.dimension===4?\'good\':\'neutral\')}</div></div>`).join(\'\')}<div class=\\"conclusion\\"><h3>需要重新评估的条件</h3><p>${d.invalidate}</p></div><div class=\\"conclusion\\" style=\\"border-top:1px solid var(--line)\\"><h3>${a.name} · 研究问题</h3><ul class=\\"research-questions\\">${a.questions.map(q=>`<li>${q}</li>`).join(\'\')}</ul><div class=\\"actions\\">${button(\'进入对应模块\',`go(\'${d.page}\')`,true)}${button(\'写研究记录\',\\"noteDialog()\\",false,\'plan\')}</div></div></section></div>`}\\nfunction dimensionReadings(){const a=asset(),m=E.metrics(series(a.code)),bm=E.metrics(series(\'510300\')),f=obs(a.code)?.fundamentals||{},net=series(a.code).slice(-5).map(b=>b.netFlow),flows=net.length===5&&net.every(E.valid)?net.reduce((x,y)=>x+y,0)/1e8:null;\\n const rows=[\\n [[\'近20日表现\',change(m?.ret20)],[\'相对沪深300ETF\',E.valid(m?.ret20)&&E.valid(bm?.ret20)?num(m.ret20-bm.ret20)+\'个百分点\':\'—\']],\\n [[\'收入增速\',a.type===\'stock\'?change(f.revenueGrowth):\'成分盈利待接入\'],[\'现金流 / 净利润\',a.type===\'stock\'?num(f.cashRatio)+\'×\':\'成分权重待接入\']],\\n [[\'PE / PB\',a.type===\'stock\'?num(f.pe,1)+\' / \'+num(f.pb,1):\'指数加权估值待接入\'],[\'PS\',a.type===\'stock\'?num(f.ps,1):\'亏损股处理待确认\']],\\n [[\'近5日资金统计\',E.valid(flows)?num(flows)+\'亿元\':\'—\'],[\'近日报价量比\',num(m?.vr)]],\\n [[\'MA20 / MA60\',num(m?.ma20,3)+\' / \'+num(m?.ma60,3)],[\'20日年化波动\',change(m?.vol20)]],\\n [[\'近120观察日表现\',change(m?.ret120)],[\'距60日最高收盘\',change(m?.drawdown)]],\\n [[\'上市日期\',a.listed||\'未纳入快照\'],[\'后续事件\', \'原文与披露时间待补齐\']]\\n ][state.dimension];return `<div class=\\"dimension-readings\\">${rows.map(([t,v])=>`<div><small>${t}</small><strong class=\\"num\\">${v}</strong></div>`).join(\'\')}<p>${mode===\'local\'?\'真实价格 · 财务与事件待接入\':isDemo()?\'价格和财务为合成示例\':\'仅使用导入字段\'} · 指标不替代证据判断</p></div>`}\\nfunction attribution(i){const s=SKILL_MAP[i];return `<div class=\\"skill-attribution\\"><span>应用技能</span><strong>${s.name}</strong><span>${s.detail}</span></div>`}\\nfunction sentiment(){const a=asset();return title(\'市场情绪偏离\',\'先验证基本面，再讨论情绪是否偏离现实。\',selectAsset())+attribution(0)+(a.type===\'etf\'?notice(\'ETF分析行业与成分情绪；财务健康需穿透成分，不套用单一公司标准。\'):\'\')+`<div class=\\"metrics\\">${metric(\'近120观察日表现\',change(E.metrics(series(a.code))?.ret120),isDemo()?\'合成近半年代理\':\'不足120条则不计算\')}${metric(\'财务健康检查\',\'待核实\',\'利润 / 现金 / 偿债 / 审计 / ST\')}${metric(\'问题性质\',\'不确定\',\'证据不足，不强行判定错杀\')}${metric(\'偏差综合评分\',\'—\',\'缺少真实情绪与基本面证据\')}</div><div class=\\"grid-two\\">${panel(a.name+\' · 叙事与现实对照\',`<div class=\\"table-wrap\\"><table class=\\"wrap-table\\"><thead><tr><th>待验证叙事</th><th>需要的事实证据</th><th>状态</th></tr></thead><tbody>${[[\'需求下滑只是短期波动\',\'订单、交付、价格与收入同周期对照\'],[\'跌得多所以已经便宜\',\'估值、盈利修正与行业可比样本\'],[\'行业即将触底\',\'供需、库存、现金流与验证时间\'],[\'资金流出说明经营恶化\',\'交易分类与公司经营事实分开\']].map(([l,r])=>`<tr><td>${l}</td><td>${r}</td><td>${pill(\'不确定\')}</td></tr>`).join(\'\')}</tbody></table></div>`)}${panel(\'两层验证：财务与竞争力\',`<div class=\\"panel-body\\">${[[\'财务健康\',\'扣非利润、经营现金流、短期偿债、审计与退市风险\'],[\'竞争优势\',\'市场份额、毛利率、研发、客户与管理层\'],[\'问题分类\',\'暂时性 / 结构性 / 不确定；保留支持及反对证据\'],[\'催化剂\',\'披露日期、兑现条件、失败后果；不编造概率\']].map(([n,t])=>`<div class=\\"rule-row\\"><div><strong>${n}</strong><p>${t}</p></div>${pill(\'待验证\')}</div>`).join(\'\')}</div>`)}</div>${panel(\'问题性质研究卡\',`<div class=\\"panel-body\\"><div class=\\"three-states\\"><div class=\\"state-block\\"><small>暂时性假设</small><strong>周期或一次性扰动</strong><p>需要恢复路径与验证时间。</p></div><div class=\\"state-block danger\\"><small>结构性假设</small><strong>盈利模式或竞争力受损</strong><p>价格下跌本身不足以否定这一假设。</p></div><div class=\\"state-block warn\\"><small>当前归类</small><strong>不确定</strong><p>不输出缺乏证据的逆向机会排名。</p></div></div><div class=\\"actions\\">${button(\'记录判断与反证\',\\"noteDialog(\'情绪偏离\')\\",true,\'plan\')}${button(\'继续检查估值\',\\"go(\'valuation\')\\")}</div></div>`)}<div style=\\"margin-top:18px\\">${notice(\'技能所列历史回归概率缺乏可核验样本，本页不展示。北向数据按实际可得披露口径处理，不把缺失补0。\')}</div>`}\\nfunction valuation(){const a=asset(),f=obs(a.code)?.fundamentals,v=k=>f?.[k];return title(\'估值与基本面\',\'把倍数放进企业阶段、增长和现金创造中。\',selectAsset())+attribution(1)+(a.type===\'etf\'?etfValuation():`<div class=\\"metrics\\">${metric(\'PE（TTM）\',num(v(\'pe\'),1),isDemo()?\'合成财务示例\':\'需确认利润与时点口径\')}${metric(\'PB / PS\',num(v(\'pb\'),1)+\' / \'+num(v(\'ps\'),1),\'不采用跨行业统一贵贱阈值\')}${metric(\'收入 / 利润增速\',num(v(\'revenueGrowth\'),1)+\'% / \'+num(v(\'profitGrowth\'),1)+\'%\',\'需核对报告期与基数\')}${metric(\'经营现金 / 净利润\',num(v(\'cashRatio\'),2)+\'×\',\'非正利润时单独解释\')}</div><div class=\\"grid-main\\">${panel(a.name+\' · 盈利质量检查\',`<div class=\\"table-wrap\\"><table class=\\"wrap-table\\"><thead><tr><th>维度</th><th>${isDemo()?\'合成示例\':\'快照字段\'}</th><th>解释与复核条件</th></tr></thead><tbody>${[[\'毛利率\',num(v(\'grossMargin\'),1)+\'%\',\'与细分同行及历史周期比较\'],[\'ROE\',num(v(\'roe\'),1)+\'%\',\'检查杠杆与一次性损益\'],[\'研发资本化比例\',num(v(\'rdCapitalization\'),1)+\'%\',\'核对资本化理由、摊销与历年变化\'],[\'股份支付 / 收入\',num(v(\'sbcRevenue\'),1)+\'%\',\'核对报表已计入的费用，不重复扣减\'],[\'概念相关收入\',\'待披露验证\',\'概念标签不能代替收入和交付\'],[\'自由现金流\',\'待原始报表核实\',\'检查经营现金与资本支出定义\']].map(r=>`<tr>${r.map(c=>`<td>${c}</td>`).join(\'\')}</tr>`).join(\'\')}</tbody></table></div>`)}${panel(\'适配企业阶段\',`<div class=\\"panel-body\\">${[[\'稳定盈利\',\'PE / PEG / 现金流情景\'],[\'盈利初期\',\'PS、利润率与盈利拐点\'],[\'亏损或投入期\',\'PS / EV收入、单位经济与现金消耗\'],[\'周期性公司\',\'中周期盈利、价格和成本\']].map(([n,t])=>`<div class=\\"rule-row\\"><div><strong>${n}</strong><p>${t}</p></div></div>`).join(\'\')}</div>`)}</div>${panel(\'预期与倍数敏感性实验\',`<div class=\\"panel-body\\"><p class=\\"small muted\\">仅在“每股收益×PE”适用时观察相对变化，不是目标价预测。</p><div class=\\"fields-two\\" style=\\"margin-top:16px\\"><div class=\\"field\\"><div class=\\"range-label\\"><label for=\\"earnings-shock\\">盈利相对变化</label><strong id=\\"earnings-value\\">0%</strong></div><input id=\\"earnings-shock\\" type=\\"range\\" min=\\"-50\\" max=\\"50\\" value=\\"0\\" oninput=\\"valuationScenario()\\"></div><div class=\\"field\\"><div class=\\"range-label\\"><label for=\\"multiple-shock\\">估值倍数相对变化</label><strong id=\\"multiple-value\\">0%</strong></div><input id=\\"multiple-shock\\" type=\\"range\\" min=\\"-50\\" max=\\"50\\" value=\\"0\\" oninput=\\"valuationScenario()\\"></div></div><div class=\\"scenario-result\\"><span>（1 + 盈利变化）×（1 + 倍数变化）− 1</span><strong id=\\"scenario-value\\" class=\\"num\\">0.00%</strong></div></div>`)}<div style=\\"margin-top:18px\\">${notice(\'不将固定政策溢价、统一PE/PS区间、“40法则”作为全科技通用结论。股份支付按报表/调整口径核对，避免重复扣减；亏损、极低基数和周期公司不机械套PEG。\')}</div>`)}\\nfunction etfValuation(){return `<div class=\\"grid-two\\">${panel(asset().name+\' · ETF口径\',`<div class=\\"panel-body\\">${[[\'成分估值\',\'注明指数加权、亏损股处理与报告日\'],[\'盈利质量\',\'成分盈利、行业分布及头部权重\'],[\'份额与规模\',\'份额变化与净值变化分别处理\'],[\'交易与跟踪\',\'折溢价、流动性、费率及跟踪误差\']].map(([n,t])=>`<div class=\\"rule-row\\"><div><strong>${n}</strong><p>${t}</p></div>${pill(\'待接入\')}</div>`).join(\'\')}</div>`)}${panel(\'与公司研究分开\',`<div class=\\"panel-body\\"><p class=\\"muted\\">不用基金自身经营利润计算公司PE。两只ETF不进入六只股票的财务因子排名。</p><div class=\\"actions\\" style=\\"margin-top:20px\\">${button(\'看市场趋势\',\\"go(\'market\')\\",true)}${button(\'看K线信号\',\\"go(\'backtest\')\\")}</div></div>`)}</div>`}\\nfunction valuationScenario(){const e=Number($(\'#earnings-shock\').value),p=Number($(\'#multiple-shock\').value),v=((1+e/100)*(1+p/100)-1)*100;$(\'#earnings-value\').textContent=change(e);$(\'#multiple-value\').textContent=change(p);$(\'#scenario-value\').textContent=change(v);$(\'#scenario-value\').className=\'num \'+cls(v)}\\nfunction factors(){const rows=E.factorRows(data(),state.weights),eligible=rows.filter(r=>r.total!==null),sum=state.weights.reduce((a,b)=>a+b,0);return title(\'多因子筛选\',\'在明确样本与口径内比较，缺失项不默认为中性分。\',button(\'等权基准\',\\"factorPreset(\'equal\')\\")+button(\'短样本适配\',\\"factorPreset(\'short\')\\",true))+attribution(2)+notice(\'比较池为当前\'+rows.length+\'只A股自选股票，跨行业小样本，未实施行业中性，不等同全A股选股。港美股与ETF不参与A股截面排名；长期动量与风险因子样本不足时留空。\')+`<div class=\\"factor-layout\\"><aside class=\\"panel\\"><div class=\\"panel-head\\"><h2>因子权重</h2>${pill(\'自动归一\')}</div><div class=\\"panel-body\\">${FACTOR_DEFS.map((f,i)=>`<div class=\\"field\\"><div class=\\"range-label\\"><label for=\\"weight-${i}\\">${f.name}</label><strong>${sum?num(state.weights[i]/sum*100,1):\'0\'}%</strong></div><input id=\\"weight-${i}\\" type=\\"range\\" min=\\"0\\" max=\\"10\\" value=\\"${state.weights[i]}\\" onchange=\\"state.weights[${i}]=Number(this.value);render()\\"></div>`).join(\'\')}<p class=\\"small muted\\">子指标至少3个可比样本。启用因子缺失时，不生成综合分。</p></div></aside><div><div class=\\"submetrics\\"><div class=\\"submetric\\"><label>A股股票样本</label><strong>${rows.length}</strong><small>港美股与ETF已排除</small></div><div class=\\"submetric\\"><label>可排名样本</label><strong>${eligible.length}</strong><small>依当前权重</small></div><div class=\\"submetric\\"><label>比较方式</label><strong style=\\"font-size:18px\\">非行业中性</strong><small>跨行业自选池</small></div><div class=\\"submetric\\"><label>数据环境</label><strong style=\\"font-size:18px\\">${mode===\'local\'?\'本地真实行情\':isDemo()?\'合成示例\':\'导入快照\'}</strong><small>非投资推荐</small></div></div>${panel(\'自选因子画像与排名\',`<div class=\\"table-wrap\\"><table><thead><tr><th>排序 / 标的</th>${FACTOR_DEFS.map(f=>`<th>${f.name}</th>`).join(\'\')}<th>综合</th><th>覆盖</th></tr></thead><tbody>${rows.map((r,i)=>`<tr><td><button class=\\"stock-link\\" onclick=\\"setAsset(\'${r.asset.code}\',\'research\')\\"><span class=\\"stock-name\\">${r.total!==null?i+1:\'—\'} ${r.asset.name}</span><span class=\\"stock-code\\">${r.asset.code}</span></button></td>${FACTOR_DEFS.map(f=>`<td class=\\"num factor-cell\\" style=\\"background:${r.scores[f.id]!==null?\'rgba(8,127,116,\'+(r.scores[f.id]/100*.12)+\')\':\'transparent\'}\\">${num(r.scores[f.id],0)}</td>`).join(\'\')}<td class=\\"num\\"><strong>${num(r.total,1)}</strong></td><td>${num(r.coverage*100,0)}% ${r.total===null?pill(\'不排名\',\'warn\'):\'\'}</td></tr>`).join(\'\')}</tbody></table></div>`)}<div style=\\"margin-top:18px\\">${panel(\'因子定义与约束\',`<div class=\\"panel-body factor-defs\\">${FACTOR_DEFS.map(f=>`<div><h3>${f.name}</h3><p>${f.parts.map(p=>p[3]+\' \'+num(p[1]*100,0)+\'%\').join(\' / \')}</p></div>`).join(\'\')}</div><div class=\\"panel-note\\">子指标在可用截面2.5%/97.5%处缩尾，平均秩处理并列，再按权重合成。宏观择时、拥挤度与无来源历史溢价不自动填充。</div>`)}</div></div></div>`}\\nfunction factorPreset(w){state.weights=w===\'short\'?[1,0,1,0,1,1]:[1,1,1,1,1,1];render();toast(w===\'short\'?\'停用长期动量与低波，统一使用四因子\':\'恢复六因子等权基准\')}\\n", "strategy-views.js": "function baseBacktestView(a,params,r){const hasFlow=series(a.code).some(x=>E.valid(x.netFlow));return title(\'笑哭脸信号与回测\',\'skill v2.2信号公式 · 独立的时序与成交研究模型。\',selectAsset(\'bt-select\',true))+attribution(3)+notice(isDemo()?\'价格与资金均为合成数据。回测验证交互和规则，不代表实盘表现；合成观察日不是真实交易日历。\':mode===\'local\'?((a.market||\'CN\')===\'CN\'?\'使用未复权真实日线。分红除权和执行模型可能影响收益，研究回测不等于实盘表现。\':\'海外日线采用供应商价格口径；回测以\'+a.currency+\'计价，初始100万该币种，不换算人民币。1股为简化研究单位，港股每手数量及完整税费尚未建模。\'):\'仅使用导入样本；仍需独立核实交易日历、复权、数据及产品交易规则，不作为实盘绩效证明。\')+strategyExplanation()+`<div class=\\"backtest-layout\\"><aside class=\\"panel form-panel\\"><div class=\\"panel-head\\"><h2>研究参数</h2>${pill(\'可重算\',\'good\')}</div><div class=\\"panel-body\\"><div class=\\"field\\"><label for=\\"bt-start\\">起始日期</label><input type=\\"date\\" id=\\"bt-start\\" value=\\"${bt.start}\\" onchange=\\"changeBacktestDate(\'start\',this.value)\\"></div><div class=\\"field\\"><label for=\\"bt-end\\">结束日期</label><input type=\\"date\\" id=\\"bt-end\\" value=\\"${bt.end}\\" onchange=\\"changeBacktestDate(\'end\',this.value)\\"></div><div class=\\"field\\"><label for=\\"bt-execution\\">执行研究模型</label><select id=\\"bt-execution\\" onchange=\\"bt.execution=this.value;render()\\"><option value=\\"open\\" ${bt.execution===\'open\'?\'selected\':\'\'}>次日开盘价格假设</option><option value=\\"vwap\\" ${bt.execution===\'vwap\'?\'selected\':\'\'}>当日分时均价</option><option value=\\"limit\\" ${bt.execution===\'limit\'?\'selected\':\'\'}>信号收盘价 ± 限价</option></select></div><div class=\\"field\\"><label for=\\"bt-a-execution\\">A级笑脸买入价</label><select id=\\"bt-a-execution\\" onchange=\\"bt.aExecution=this.value;render()\\"><option value=\\"next_open\\" ${bt.aExecution!==\'signal_open\'?\'selected\':\'\'}>第二天开盘价（可执行时序）</option><option value=\\"signal_open\\" ${bt.aExecution===\'signal_open\'?\'selected\':\'\'}>当天开盘价（对照情景）</option></select>${bt.aExecution===\'signal_open\'?\'<div class=\\"small muted\\" style=\\"margin-top:6px\\">信号须到当日收盘才确认；当天开盘价模式包含前视偏差，只作敏感性对照。</div>\':\'\'}</div><div class=\\"field\\"><label for=\\"bt-position\\">研究仓位（每次买入）</label><select id=\\"bt-position\\" onchange=\\"bt.position=Number(this.value);render()\\">${[25,50,75,100].map(v=>`<option value=\\"${v}\\" ${bt.position===v?\'selected\':\'\'}>${v}%</option>`).join(\'\')}</select></div><div class=\\"fields-two\\"><div class=\\"field\\"><label for=\\"bt-fee\\">单边成本 bp</label><input type=\\"number\\" id=\\"bt-fee\\" min=\\"0\\" max=\\"100\\" value=\\"${bt.fee}\\" onchange=\\"bt.fee=Math.max(0,Math.min(100,Number(this.value)||0));render()\\"></div><div class=\\"field\\"><label for=\\"bt-slip\\">滑点 bp</label><input type=\\"number\\" id=\\"bt-slip\\" min=\\"0\\" max=\\"100\\" value=\\"${bt.slip}\\" onchange=\\"bt.slip=Math.max(0,Math.min(100,Number(this.value)||0));render()\\"></div></div>${bt.execution===\'limit\'?`<div class=\\"field\\"><label for=\\"bt-limit\\">信号价买折 / 卖溢（%）</label><input type=\\"number\\" id=\\"bt-limit\\" min=\\"0\\" max=\\"15\\" value=\\"${bt.limit}\\" onchange=\\"bt.limit=Math.max(0,Math.min(15,Number(this.value)||0));render()\\"></div>`:\'\'}<label class=\\"check-row\\"><input type=\\"checkbox\\" ${bt.enhanced?\'checked\':\'\'} onchange=\\"bt.enhanced=this.checked;render()\\">三因子增强${hasFlow?\'\':\'（资金缺失则不启用资金增强）\'}</label><label class=\\"check-row\\"><input type=\\"checkbox\\" ${bt.marketGate&&(a.market||\'CN\')===\'CN\'?\'checked\':\'\'} ${(a.market||\'CN\')!==\'CN\'?\'disabled\':\'\'} onchange=\\"bt.marketGate=this.checked;render()\\">六ETF走弱过滤（仅A股，4/6）</label>${wyckoffFactorControl()}<button class=\\"btn primary\\" onclick=\\"chartMemory=null;render();toast(\'K线、信号与回测已同步重算\')\\">${icon(\'refresh\')}重新计算</button><div class=\\"small muted\\" style=\\"margin-top:12px\\">初始研究资金${money(bt.capital)}（100万${({CNY:\\"元\\",HKD:\\"港元\\",USD:\\"美元\\"})[a.currency||\\"CNY\\"]||a.currency}）；研究单位${params.lot}股/份。尚未覆盖全部产品交易规则。市场过滤按历史信号日判断。</div></div></aside><div>${r.error?panel(\'没有可计算样本\',`<div class=\\"empty\\">${r.error}。请修改区间或导入数据。</div>`):`<div class=\\"submetrics\\"><div class=\\"submetric\\"><label>研究策略收益</label><strong class=\\"num ${cls(r.ret)}\\">${change(r.ret)}</strong><small>${mode===\'local\'?\'真实日线\':isDemo()?\'合成\':\'导入\'}数据 · 含设定成本</small></div><div class=\\"submetric\\"><label>样本内最大回撤</label><strong class=\\"num\\">−${num(r.dd)}%</strong><small>每日收盘估值</small></div><div class=\\"submetric\\"><label>完成交易 / 胜率</label><strong class=\\"num\\">${r.completed} / ${r.win===null?\'—\':num(r.win,0)+\'%\'}</strong><small>只统计已平仓</small></div><div class=\\"submetric\\"><label>模拟成交 / 订单</label><strong class=\\"num\\">${r.trades.length} / ${r.orders.length}</strong><small>保留待确认和未成交原因</small></div></div>${panel(a.name+\' · K线与信号\',`<div class=\\"legend\\"><span><i style=\\"background:#c5a262\\"></i>SHORTL</span><span><i style=\\"background:#6b8db9\\"></i>MIDL</span><span><i style=\\"background:#997ba9\\"></i>MA60</span><span><i style=\\"background:#9aafb6\\"></i>布林上下轨</span><span>基础信号：买N=3/3 · 卖N=5/5</span>${bt.wyckoff?\'<span>\'+WY_TRIANGLE+\' 威科夫量价支持</span>\':\'\'}</div><div class=\\"chart-wrap\\">${candleChart(r)}</div><div class=\\"panel-note\\">图中随每次刷新重算当日盘中K线与暂定笑哭脸；暂定信号可能变化或消失。订单表会记录待确认信号，成交与绩效仍仅使用已确认收盘K线。改变日期或重算后同步更新。</div>`,pill(mode===\'local\'?\'真实收盘样本\':isDemo()?\'合成样本\':\'导入样本\',\'warn\'),\'panel-space\')}<section class=\\"panel\\"><div class=\\"tabs\\">${[[\'equity\',\'净值与基准\'],[\'orders\',\'订单与未成交\'],[\'signals\',\'研究信号\'],[\'method\',\'方法与限制\']].map(([id,t])=>`<button class=\\"tab ${state.btTab===id?\'active\':\'\'}\\" onclick=\\"state.btTab=\'${id}\';render()\\">${t}</button>`).join(\'\')}</div>${btResult(r)}</section>`}${wyckoffEvidencePanel(r)}</div></div>`}\\nfunction btResult(r){if(state.btTab===\'equity\')return `<div class=\\"legend\\"><span><i></i>研究策略</span><span><i class=\\"dashed\\"></i>同区间买入持有（不扣成本）</span></div><div class=\\"chart-wrap\\">${lineChart(r.net,{height:220,unit:\'%\',second:r.hold,dates:r.bars.map(x=>x.date),labels:[r.bars[0].date,r.bars.at(-1).date]})}</div><div class=\\"panel-note\\">期末模拟资产${money(r.lastEquity)}，现金${money(r.cash)}，剩余模拟单位${r.units}。基准不扣成本、策略含成本，不等同严格可比的超额收益归因。</div>`;if(state.btTab===\'orders\')return btOrdersTable(r);if(state.btTab===\'signals\')return backtestSignalTable(r)+wyckoffResearchTable(r);return `<div class=\\"panel-body\\">${[[\'信号来源\',\'三重EMA、SHORTL/MIDL、N3/3买入与N5/5卖出；B级买入若较前120日最高收盘跌幅超过40%，且信号前2日均收阳，则升级为A级强买入。\'],[\'盘中快照\',\'图表与监控包含盘中K线；暂定笑哭脸单独标记。历史回测和成交仅用completed=true的K线。\'],[\'仓位简化\',\'A/B级每次按研究仓位占总资产的比例买入，最多用到剩余现金。C级跳过，普通及强哭脸统一平仓。\'],[\'三日资金递进\',\'个股连续3日净流入为正且逐日增加，可将C级金叉提高为B级；连续3日净流出为负且流出额逐日扩大，可使N3死叉提前形成强哭脸。任一日缺失或为0均不触发。\'],[\'资金缺失\',\'保持null，资金增强及完整三因子分不启用，不填0\'],[\'A级成交时序\',\'可选信号次日开盘价；信号日开盘价只作为含前视偏差的对照情景，不代表可执行成交。\'],[\'分时均价\',\'按信号当日成交额÷成交量计算，并按东方财富、同花顺 iFinD、平安证券逐日核验补齐；缺少可核验数据时不模拟成交。信号日整日均价同样属于收盘后研究情景。\'],[\'限价模型\',\'按信号收盘价定价；次日严格穿价仅为研究成交假设，不保证排队成交\'],[\'市场过滤\',\'六ETF历史信号日MA10；缺历史时跳过新增模拟，不回填今天状态\'],[\'未覆盖约束\',\'真实涨跌停、竞价、排队、部分成交、税费明细和完整交易单位\'],[\'公司行动\',\'统一声明复权口径；尚未完整处理现金分红和公司行动\'],[\'取数服务\',mode===\'local\'?\'本地服务每次刷新最近640条日线并校验，未确认收盘K线剔除；财务披露与历史资金流按各自来源日期更新。\':\'当前手动导入全量快照；未接入skill v2.2自动增量取数服务\']].map(([a,b])=>`<div class=\\"method-row\\"><strong>${a}</strong><p>${b}</p></div>`).join(\'\')}</div>`}\\nfunction dataCenter(){const schema={instruments:{\'002281\':{source:\'你的数据来源\',as_of:\'YYYY-MM-DD\',adjustment:\'qfq\',completed:true,bars:[{date:\'YYYY-MM-DD\',open:10,high:11,low:9,close:10.5,vol:1000}],fundamentals:{pe:null}}}};return title(\'数据与方法\',\'明确哪些是事实、哪些是计算、哪些仍待补齐。\',button(isDemo()?\'切换快照模式\':\'返回演示模式\',\\"switchMode()\\",true))+localPanel()+marketKeyPanel()+`<div class=\\"grid-two\\">${panel(\'数据模式与导入\',`<div class=\\"panel-body\\"><div class=\\"definition-row\\"><span>当前模式</span><strong>${mode===\'local\'?\'本地真实行情\':isDemo()?\'合成演示\':\'导入快照\'}</strong></div><div class=\\"definition-row\\"><span>已保存导入标的</span><strong>${uploaded?Object.keys(uploaded.instruments).length:0} / ${CATALOG.length}</strong></div><p class=\\"small muted\\" style=\\"margin:15px 0\\">导入仅存当前浏览器；校验日期、OHLC、来源、复权口径及上市前数据，不自动认证来源真实性。</p><div class=\\"actions\\"><label class=\\"btn primary\\" for=\\"snapshot-file\\">${icon(\'folder\')}选择JSON快照</label><input type=\\"file\\" id=\\"snapshot-file\\" accept=\\"application/json,.json\\" hidden onchange=\\"importSnapshot(this.files[0])\\">${button(\'下载合成格式样例\',\\"downloadSample()\\",false,\'download\')}</div><p class=\\"small muted\\" style=\\"margin-top:12px\\">格式样例明确标为合成数据，不可直接当真实快照导入。</p></div>`)}${panel(\'数据结构与校验\',`<div class=\\"panel-body\\"><pre class=\\"code-sample\\">${esc(JSON.stringify(schema,null,2))}</pre><p class=\\"small muted\\">日期升序无重复；缺失用null；导入成交量统一为股/份，netFlow为元。本地兜底源如保留原始单位，将单列说明且仅用于量比。财务须注明来源与报告期间。</p></div>`)}</div>${panel(\'标的与覆盖\',`<div class=\\"table-wrap\\"><table><thead><tr><th>标的</th><th>角色</th><th>来源 / 日期</th><th>样本</th><th>口径</th><th>状态</th></tr></thead><tbody>${CATALOG.map(a=>{const r=obs(a.code);return `<tr><td>${a.name} <span class=\\"stock-code\\">${a.code}</span></td><td>${a.watch?\'自选 \':\'\'}${a.benchmark?\'市场观察\':\'\'}</td><td style=\\"white-space:normal;max-width:260px\\">${esc(r?.source||\'待导入\')}<div class=\\"table-sub\\">${esc(r?.as_of||\'—\')}</div></td><td>${r?.bars?.length||0}</td><td>${r?.adjustment||\'—\'}</td><td>${pill(r?isDemo()?\'合成样本\':r.completed?\'声明完整收盘\':\'盘中未确认\':\'缺失\',r?\'good\':\'warn\')}</td></tr>`}).join(\'\')}</tbody></table></div>`)}<div class=\\"section-heading\\" style=\\"margin-top:24px\\"><h2>四个技能的应用与适配</h2></div><div class=\\"grid-two\\">${SKILL_MAP.map(s=>panel(s.name,`<div class=\\"panel-body\\"><p class=\\"small muted\\">${s.detail}</p><div class=\\"definition-row\\"><span>对应模块</span><strong>${s.pages}</strong></div><a class=\\"text-button\\" href=\\"${s.url}\\" target=\\"_blank\\" rel=\\"noopener\\">查看已安装技能 ${icon(\'arrow\')}</a></div>`)).join(\'\')}</div>${panel(\'研究约束与本版范围\',`<div class=\\"panel-body\\">${[[\'情绪偏离\',\'不把下跌自动解释为错杀；没有真实证据时不打偏差总分，不沿用无来源历史概率。\'],[\'估值与基本面\',\'不输出固定政策溢价和通用合理倍数；股份支付不重复扣减；不将40法则套用所有科技企业。\'],[\'多因子\',\'按技能子指标结构计算。仅自选截面，未实施行业中性；不拼接新股历史，缺失不补分。\'],[\'笑哭脸\',\'应用v2.2信号公式，修正回溯成交假设；资金缺失不补0；市场过滤按历史日期。\'],[\'当前范围\',\'暂不建设持仓、账户与损失预算。本地模式可手动刷新真实日线；无券商、自动下单或无人值守后台监控。\']].map(([n,t])=>`<div class=\\"method-row\\"><strong>${n}</strong><p>${t}</p></div>`).join(\'\')}</div>`)}<div style=\\"margin-top:18px\\">${notice(\'身份核验与财务行情分开：长鑫科技代码来自上交所上市公告；基金名称参照管理人/披露文件。身份核实不代表合成价格、财务或研判是真实市场数据。\')}</div><div class=\\"source-links\\"><a href=\\"${IDENTITY_SOURCES.cxmt}\\" target=\\"_blank\\" rel=\\"noopener\\">长鑫科技上市公告</a><a href=\\"${IDENTITY_SOURCES.a500}\\" target=\\"_blank\\" rel=\\"noopener\\">国泰ETF清单</a><a href=\\"${IDENTITY_SOURCES.n1000}\\" target=\\"_blank\\" rel=\\"noopener\\">南方基金产品</a><a href=\\"${IDENTITY_SOURCES.efund}\\" target=\\"_blank\\" rel=\\"noopener\\">易方达基金披露</a></div>`}\\nasync function importSnapshot(file){if(!file)return;try{if(file.size>8*1024*1024)throw Error(\'文件请控制在8MB以内\');const raw=JSON.parse(await file.text());if(raw.data_kind===\'synthetic\')throw Error(\'合成格式样例不能当作真实快照导入\');const clean=E.validateSnapshot(raw);if(clean.catalog)syncWatchCatalog(clean.catalog);localStorage.setItem(\'risklens-v2-snapshot\',JSON.stringify(clean));uploaded=clean;mode=\'uploaded\';localStorage.setItem(\'risklens-v2-mode\',mode);render();toast(\'快照已导入，请继续核实来源与完整性\')}catch(e){toast(\'导入失败：\'+e.message)}}\\nfunction downloadSample(){const sample={data_kind:\'synthetic\',note:\'合成格式样例，不可当真实行情\',instruments:{\'002281\':{source:\'格式示例，请替换为真实来源\',as_of:\'2026-10-29\',adjustment:\'qfq\',completed:true,bars:[{date:\'2026-10-28\',open:10,high:11,low:9,close:10.2,vol:1000,netFlow:null},{date:\'2026-10-29\',open:10.2,high:11,low:10,close:10.5,vol:1200,netFlow:null}],fundamentals:{source:\'财报/估值来源\',period:\'报告期间\',pe:null,pb:null,ps:null}}}};const url=URL.createObjectURL(new Blob([JSON.stringify(sample,null,2)],{type:\'application/json\'})),a=document.createElement(\'a\');a.href=url;a.download=\'RiskLens_Synthetic_Schema_Example.json\';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)}\\n\\nfunction backtest(){\\n const a=asset(),params={...bt,lot:(a.market||\'CN\')===\'CN\'?100:1,marketGate:(a.market||\'CN\')===\'CN\'&&bt.marketGate},r=E.backtest(data(),a.code,params);\\n const view=baseBacktestView(a,params,r);return r.error?view+panel(a.name+\' · 当前日期K线\',`<div class=\\"chart-wrap\\">${candleChart(r)}</div>`)+(r.orders.length?panel(\'订单与未成交\',btOrdersTable(r)): \'\'):view;\\n}\\n\\nfunction btOrdersTable(r){\\n const hasTrades=r.fillCount>0,total=hasTrades?r.ret:null;\\n const position=r.openPosition;\\n const openRow=position?`<tr><td colspan=\\"4\\"><strong>当前持仓收益率（未实现）</strong><div class=\\"table-sub\\">最近买入 ${esc(position.buyDate)} · ${esc(position.date)} 期末收盘 · 剩余 ${num(position.units,0)} 单位</div></td><td class=\\"num\\"><strong class=\\"${cls(position.return)}\\">${change(position.return)}</strong></td><td class=\\"return-explain\\">收盘价 ${num(position.price,3)} · 期末市值 ${money(position.value)}<div class=\\"table-sub\\">剩余买入成本 ${money(position.cost)} · 浮动盈亏 ${money(position.profit)}</div></td></tr>`:\'\';\\n const rows=r.orders.map(o=>`<tr><td>${esc(o.signal)} → ${esc(o.date||\'待定\')}</td><td>${o.type===\'buy\'?\'买入\'+(o.grade?\' · \'+esc(o.grade)+\'级\':\'\'):\'卖出\'}</td><td>${pill(o.status,o.status===\'模拟成交\'?\'good\':o.status.startsWith(\'待\')?\'neutral\':\'warn\')}</td><td class=\\"num\\">${num(o.price,3)} / ${o.qty} / ${E.valid(o.positionPct)?num(o.positionPct,2)+\'%\':\'—\'}</td><td class=\\"num\\">${E.valid(o.cycleReturn)?`<strong class=\\"${cls(o.cycleReturn)}\\">${change(o.cycleReturn)}</strong><div class=\\"table-sub\\">合并 ${o.cycleBuyCount} 笔买入</div>`:\'<span class=\\"muted\\">—</span>\'}</td><td class=\\"return-explain\\">${esc(o.reason)}${E.valid(o.cycleReturn)?`<div class=\\"table-sub\\">对应买入成本 ${money(o.cycleBuyCost)} · 卖出净额 ${money(o.cycleNetProceeds)}</div>`:\'\'}</td></tr>`).join(\'\');\\n return `<div class=\\"table-wrap\\"><table class=\\"bt-orders\\"><thead><tr><th>信号日 → 执行日</th><th>方向</th><th>状态</th><th>价格 / 数量 / 仓位占比</th><th>本轮收益率（卖出时）</th><th>说明</th></tr></thead><tbody>${rows||\'<tr><td colspan=\\"6\\" class=\\"empty\\">当前区间没有笑哭脸信号对应的订单记录。</td></tr>\'}</tbody><tfoot><tr><td colspan=\\"4\\"><strong>总收益率（当前区间全部成交）</strong><div class=\\"table-sub\\">${hasTrades?esc(r.firstTradeDate)+\' 首笔成交 → \'+esc(r.bars.at(-1).date)+\' 回测期末\':\'当前区间尚无成交\'}</div></td><td class=\\"num\\"><strong class=\\"${E.valid(total)?cls(total):\'muted\'}\\">${E.valid(total)?change(total):\'—\'}</strong></td><td class=\\"return-explain\\">${hasTrades?`初始资金 ${money(r.capital)} · 期末资产 ${money(r.lastEquity)}<div class=\\"table-sub\\">已实现盈亏 ${money(r.realizedProfit)}${r.units>0?\'；含剩余 \'+r.units+\' 单位的期末估值\':\'；期末空仓\'}</div>`:\'有模拟成交后再计算收益。\'}</td></tr>${openRow}</tfoot></table></div><div class=\\"panel-note bt-orders-note\\">本轮收益率＝（卖出净额－对应买入成本）÷对应买入成本。按实际成交买入合并计算；部分卖出按数量分摊成本。买卖费用已扣除，滑点体现在成交价格中。等待、区间外及未成交订单不计入收益。<br>总收益率＝期末资产÷初始资金－1，含期末未平仓估值，与上方策略收益一致；仅统计当前日期区间。仓位占比按成交价计算，为成交后持仓市值占总资产的比例。${position?\'<br>持仓收益率＝（期末收盘市值－剩余买入成本）÷剩余买入成本，买入成本含已发生费用。\':\'\'}</div>`\\n}\\n", "record-ui.js": "let notesUndo=null,notesReadError=\'\',pendingClearNoteIds=null;\\nfunction getNotes(){try{const notes=RiskUserState.list();notesReadError=\'\';return notes}catch(e){notesReadError=e.message;return []}}\\nfunction noteDialog(topic=\'七维研究\'){\\n modal(\'记录研究判断\',`<form id=\\"note-form\\"><div class=\\"field\\"><label>研究标的</label><input value=\\"${esc(asset().name)} · ${asset().code}\\" readonly></div><div class=\\"field\\"><label for=\\"note-kind\\">问题性质</label><select id=\\"note-kind\\"><option>不确定</option><option>暂时性假设</option><option>结构性假设</option></select></div><div class=\\"field\\"><label for=\\"note-evidence\\">事实证据与来源</label><textarea id=\\"note-evidence\\" required maxlength=\\"800\\" placeholder=\\"记录事实、出处和数据时间。\\"></textarea></div><div class=\\"field\\"><label for=\\"note-counter\\">反证与后续验证条件</label><textarea id=\\"note-counter\\" required maxlength=\\"800\\" placeholder=\\"什么证据会推翻判断？什么时候复核？\\"></textarea></div><button class=\\"btn primary\\" type=\\"submit\\">保存到当前浏览器</button></form>`);\\n $(\'#note-form\').onsubmit=e=>{e.preventDefault();try{RiskUserState.add({code:state.code,name:asset().name,topic,kind:$(\'#note-kind\').value,evidence:$(\'#note-evidence\').value,counter:$(\'#note-counter\').value,createdAt:new Date().toISOString(),time:new Date().toLocaleString(\'zh-CN\',{timeZone:\'Asia/Shanghai\'}),environment:mode===\'local\'?\'本地真实行情\':isDemo()?\'合成演示\':\'导入快照\'});$(\'#dialog\').close();render();toast(\'研究记录已保存\')}catch(error){toast(\'保存失败：\'+error.message)}}\\n}\\nfunction review(){\\n const notes=getNotes(),undo=notesUndo?`<div class=\\"record-undo\\" role=\\"status\\"><span>已删除 ${notesUndo.length} 条研究记录，可在刷新页面前撤销。</span><button class=\\"btn small\\" onclick=\\"undoResearchNotes()\\">撤销删除</button></div>`:\'\';\\n const actions=`<span class=\\"muted small\\">${notes.length} 条 · 当前浏览器</span><button class=\\"btn small danger\\" onclick=\\"confirmClearResearchNotes()\\" ${!notes.length?\'disabled\':\'\'}>清空全部</button>`;\\n return title(\'研究复盘\',\'保留判断的来由、反证和当时的数据环境。\',selectAsset()+button(\'新增研究记录\',\\"noteDialog()\\",true,\'plus\'))+`<div class=\\"grid-three\\">${[[\'事实\',\'记录财报、价格、事件原文与披露时间，不以最新数据冒充历史已知。\'],[\'解释\',\'区分情绪修复、经营改善和估值重估，保留不确定项。\'],[\'验证\',\'记录失效条件、样本外表现和未成交原因。\']].map(([t,s])=>panel(t,`<div class=\\"panel-body\\"><p class=\\"muted small\\">${s}</p></div>`)).join(\'\')}</div>${undo}${notesReadError?notice(esc(notesReadError)+\'；现有记录未覆盖。\'):\'\'}${panel(\'研究记录\',notes.length?`<div class=\\"panel-body timeline\\">${notes.map(n=>`<article class=\\"timeline-item\\" data-record-id=\\"${n.id}\\"><div class=\\"timeline-date\\">${esc(n.time)}<br>${esc(n.environment)}</div><div class=\\"record-content\\"><div class=\\"record-heading\\"><h3>${esc(n.name)} · ${esc(n.topic)} ${pill(esc(n.kind),\'warn\')}</h3><button class=\\"btn small danger\\" aria-label=\\"删除记录：${esc(n.name)} · ${esc(n.topic)}\\" onclick=\\"confirmDeleteResearchNote(\'${n.id}\')\\">删除记录</button></div><p><strong>事实与来源：</strong>${esc(n.evidence)}</p><p><strong>反证与验证：</strong>${esc(n.counter)}</p><button class=\\"text-button\\" onclick=\\"openRecordedAsset(\'${n.id}\')\\">回到个股研究</button></div></article>`).join(\'\')}</div>`:\'<div class=\\"empty\\">尚无研究记录。从七维分析、情绪偏离或本页新增一条判断。</div>\',`<div class=\\"actions\\">${actions}</div>`)}`\\n}\\nfunction confirmDeleteResearchNote(id){const note=getNotes().find(n=>n.id===id);if(!note)return toast(\'该记录已不存在，请刷新列表\');modal(\'删除研究记录\',`<p>删除这条研究记录？</p><div class=\\"deletion-detail\\"><strong>${esc(note.name)} · ${esc(note.topic)}</strong><p class=\\"muted small\\">${esc(note.time)}</p><p>${esc(note.evidence)}</p></div><p class=\\"muted small\\">仅影响当前浏览器；删除后可在本页撤销，刷新后撤销失效。</p><div class=\\"dialog-actions\\"><button class=\\"btn\\" onclick=\\"$(\'#dialog\').close()\\">取消</button><button class=\\"btn danger-solid\\" onclick=\\"deleteResearchNote(\'${id}\')\\">确认删除该条记录</button></div>`)}\\nfunction deleteResearchNote(id){try{const removed=RiskUserState.remove(id);if(removed.length)notesUndo=removed;$(\'#dialog\').close();render();toast(removed.length?\'已删除该条记录，可撤销\':\'该记录已不存在\')}catch(e){toast(\'删除失败：\'+e.message)}}\\nfunction confirmClearResearchNotes(){const notes=getNotes();if(!notes.length)return;pendingClearNoteIds=notes.map(n=>n.id);modal(\'清空全部研究记录\',`<p>清空当前浏览器保存的全部 <strong>${notes.length}</strong> 条研究记录？</p><p class=\\"muted small\\" style=\\"margin-top:12px\\">此操作仅删除研究记录，不影响行情、研究参数或风格偏好。清空后可在本页撤销，刷新后撤销失效。</p><div class=\\"dialog-actions\\"><button class=\\"btn\\" onclick=\\"$(\'#dialog\').close();pendingClearNoteIds=null\\">取消</button><button class=\\"btn danger-solid\\" onclick=\\"clearResearchNotes()\\">确认清空全部记录</button></div>`)}\\nfunction clearResearchNotes(){if(!pendingClearNoteIds)return;try{const removed=RiskUserState.clear(pendingClearNoteIds);pendingClearNoteIds=null;if(removed.length)notesUndo=removed;$(\'#dialog\').close();render();toast(\'已清空 \'+removed.length+\' 条研究记录，可撤销\')}catch(e){pendingClearNoteIds=null;$(\'#dialog\').close();render();toast(\'未清空：\'+e.message)}}\\nfunction undoResearchNotes(){if(!notesUndo)return;try{const count=RiskUserState.restore(notesUndo);notesUndo=null;render();toast(\'已恢复 \'+count+\' 条研究记录\')}catch(e){toast(\'撤销失败：\'+e.message)}}\\n\\nfunction openRecordedAsset(id){const note=getNotes().find(n=>n.id===id);if(note&&CATALOG.some(a=>a.code===note.code))setAsset(note.code,\'research\');else toast(\'该记录的研究标的不在当前清单中\')}\\n", "user-state.js": "\'use strict\';\\nconst RiskUserState=(()=>{\\n const NOTES_KEY=\'risklens-v2-notes\',THEME_KEY=\'risklens-theme\';\\n const validTheme=value=>value===\'polymarket\'?\'polymarket\':\'light\';\\n function hash(value){let h=2166136261;for(const c of value){h^=c.charCodeAt(0);h=Math.imul(h,16777619)}return (h>>>0).toString(36)}\\n function normalize(notes){const seen=new Set();return notes.map((note,index)=>{if(!note||typeof note!==\'object\'||Array.isArray(note))throw Error(\'研究记录格式异常，现有数据未覆盖\');let id=typeof note.id===\'string\'&&/^[a-zA-Z0-9_-]{1,120}$/.test(note.id)?note.id:\'legacy-\'+hash(JSON.stringify(note))+\'-\'+index;while(seen.has(id))id+=\'-duplicate\';seen.add(id);return {...note,id}})}\\n function entries(notes){return notes.map((note,index)=>({note,index,beforeId:notes[index-1]?.id||null,afterId:notes[index+1]?.id||null}))}\\n function createStore(storage){\\n  function list(){if(!storage)throw Error(\'当前浏览器无法读取本地存储\');const raw=storage.getItem(NOTES_KEY);if(raw===null)return [];let notes;try{notes=JSON.parse(raw)}catch{throw Error(\'研究记录格式异常，现有数据未覆盖\')}if(!Array.isArray(notes))throw Error(\'研究记录格式异常，现有数据未覆盖\');return normalize(notes)}\\n  function save(notes){if(!storage)throw Error(\'当前浏览器无法保存研究记录\');storage.setItem(NOTES_KEY,JSON.stringify(normalize(notes)))}\\n  return {list,\\n   add(note){const notes=list(),id=typeof crypto!==\'undefined\'&&crypto.randomUUID?crypto.randomUUID():\'note-\'+Date.now().toString(36)+\'-\'+Math.random().toString(36).slice(2);const added={...note,id};save([added,...notes]);return added},\\n   remove(id){const notes=list(),removed=entries(notes).filter(e=>e.note.id===id);if(removed.length)save(notes.filter(n=>n.id!==id));return removed},\\n   clear(expectedIds){const notes=list();if(expectedIds&&(notes.length!==expectedIds.length||notes.some(n=>!expectedIds.includes(n.id))))throw Error(\'记录已发生变化，请重新确认清空\');if(notes.length)save([]);return entries(notes)},\\n   restore(deleted){const notes=list(),ids=new Set(notes.map(n=>n.id));let restored=0;for(const entry of deleted){if(ids.has(entry.note.id))continue;const next=notes.findIndex(n=>n.id===entry.afterId),previous=notes.findIndex(n=>n.id===entry.beforeId),index=next>=0?next:previous>=0?previous+1:notes.length;notes.splice(index,0,entry.note);ids.add(entry.note.id);restored++}if(restored)save(notes);return restored},\\n   getTheme(){try{return validTheme(storage?.getItem(THEME_KEY))}catch{return \'light\'}},\\n   saveTheme(theme){if(![\'light\',\'polymarket\'].includes(theme))throw Error(\'未知网站风格\');if(!storage)throw Error(\'当前浏览器无法保存风格偏好\');storage.setItem(THEME_KEY,theme)}\\n  }\\n }\\n let storage=null;try{if(typeof localStorage!==\'undefined\')storage=localStorage}catch{}\\n const store=createStore(storage);\\n if(typeof document!==\'undefined\')document.documentElement.dataset.theme=store.getTheme();\\n return {...store,createStore,NOTES_KEY,THEME_KEY,validTheme};\\n})();\\nif(typeof module!==\'undefined\')module.exports=RiskUserState;\\n", "themes.css": ":root{color-scheme:light;--chart-grid:#edf1f4;--surface-alt:#f8fafc;--hover:#f5f8fa;--danger:#c54e49;--danger-bg:#fff0ee}\\n.theme-select{display:flex;gap:7px;align-items:center;white-space:nowrap;color:var(--muted);font-size:11px}.theme-select select{font-size:11px;min-height:30px;padding:4px 25px 4px 8px;max-width:158px;border-radius:6px}.top-tools{gap:10px}.topbar{min-height:64px;height:auto;padding-top:12px;padding-bottom:12px}\\n.record-heading{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:8px}.record-heading h3{flex:1}.record-content{min-width:0}.record-content p{overflow-wrap:anywhere}.record-undo{display:flex;justify-content:space-between;gap:16px;align-items:center;padding:12px 16px;margin:0 0 16px;border:1px solid var(--line);border-radius:8px;background:var(--teal-soft);font-size:12px}.dialog-actions{display:flex;justify-content:flex-end;gap:10px;margin-top:24px}.deletion-detail{margin:16px 0;padding:14px;background:var(--surface-alt);border:1px solid var(--line);border-radius:8px;overflow-wrap:anywhere;max-height:220px;overflow:auto}.danger-solid{background:var(--danger);color:#fff;border-color:var(--danger)}.danger-solid:hover{background:var(--danger);filter:brightness(.92)}.btn.danger{color:var(--danger)}\\nhtml[data-theme=\\"polymarket\\"]{color-scheme:dark;--bg:#161f2c;--surface:#1d2b3e;--surface-alt:#223248;--hover:#273950;--text:#f0f4fa;--muted:#a4b4c9;--line:#34455b;--chart-grid:#2b3d53;--teal:#70a5ff;--teal-soft:#253e60;--red:#ff8b82;--red-soft:#482d37;--green:#59d4b3;--blue:#89b5f4;--orange:#efc17e;--orange-soft:#3c3428;--danger:#ff9a92;--danger-bg:#492e36}\\nhtml[data-theme=\\"polymarket\\"] .sidebar,html[data-theme=\\"polymarket\\"] .topbar,html[data-theme=\\"polymarket\\"] .panel,html[data-theme=\\"polymarket\\"] .metric,html[data-theme=\\"polymarket\\"] .market-strip,html[data-theme=\\"polymarket\\"] .skill-tile,html[data-theme=\\"polymarket\\"] .etf-tile,html[data-theme=\\"polymarket\\"] .submetric,html[data-theme=\\"polymarket\\"] .filter-chip,html[data-theme=\\"polymarket\\"] .finding,html[data-theme=\\"polymarket\\"] dialog,html[data-theme=\\"polymarket\\"] .hover-tip{background:var(--surface);color:var(--text)}\\nhtml[data-theme=\\"polymarket\\"] .brand-sub,html[data-theme=\\"polymarket\\"] .nav-label,html[data-theme=\\"polymarket\\"] .nav-item,html[data-theme=\\"polymarket\\"] .metric-label,html[data-theme=\\"polymarket\\"] .dimension-summary p,html[data-theme=\\"polymarket\\"] .evidence-row p,html[data-theme=\\"polymarket\\"] .conclusion p,html[data-theme=\\"polymarket\\"] .timeline-item p,html[data-theme=\\"polymarket\\"] .finding p,html[data-theme=\\"polymarket\\"] .research-questions{color:var(--muted)}\\nhtml[data-theme=\\"polymarket\\"] .nav-item.active{background:var(--teal-soft);color:var(--teal)}html[data-theme=\\"polymarket\\"] .nav-item:hover,html[data-theme=\\"polymarket\\"] tbody tr:hover,html[data-theme=\\"polymarket\\"] .alert-row:hover,html[data-theme=\\"polymarket\\"] .btn:hover{background:var(--hover)}\\nhtml[data-theme=\\"polymarket\\"] .search-box,html[data-theme=\\"polymarket\\"] .avatar,html[data-theme=\\"polymarket\\"] th,html[data-theme=\\"polymarket\\"] .dimension-summary,html[data-theme=\\"polymarket\\"] .dimension-readings,html[data-theme=\\"polymarket\\"] .evidence-metrics,html[data-theme=\\"polymarket\\"] .scenario-result,html[data-theme=\\"polymarket\\"] .code-sample,html[data-theme=\\"polymarket\\"] .chart-readout,html[data-theme=\\"polymarket\\"] .center-bar,html[data-theme=\\"polymarket\\"] .progress,html[data-theme=\\"polymarket\\"] .bar-row .bar,html[data-theme=\\"polymarket\\"] .strength-bars i{background:var(--surface-alt);color:var(--muted)}\\nhtml[data-theme=\\"polymarket\\"] input,html[data-theme=\\"polymarket\\"] select,html[data-theme=\\"polymarket\\"] textarea,html[data-theme=\\"polymarket\\"] .btn{background:var(--surface-alt);border-color:var(--line);color:var(--text)}html[data-theme=\\"polymarket\\"] input[type=\\"checkbox\\"]{accent-color:#3a82f6}html[data-theme=\\"polymarket\\"] .btn.primary{background:#337df3;border-color:#337df3;color:#fff}html[data-theme=\\"polymarket\\"] .btn.primary:hover{background:#4c8ff9}html[data-theme=\\"polymarket\\"] .btn.soft{background:var(--teal-soft);color:var(--teal)}html[data-theme=\\"polymarket\\"] .btn.danger{color:var(--danger)}html[data-theme=\\"polymarket\\"] .danger-solid{background:#b6414d;border-color:#b6414d;color:#fff}\\nhtml[data-theme=\\"polymarket\\"] .pill.warn,html[data-theme=\\"polymarket\\"] .notice{color:var(--orange);background:var(--orange-soft);border-color:#665239}html[data-theme=\\"polymarket\\"] .pill.danger{color:var(--red);background:var(--red-soft)}html[data-theme=\\"polymarket\\"] .pill.neutral{color:var(--muted);background:var(--surface-alt)}html[data-theme=\\"polymarket\\"] .notice.info{color:#bdd7fa;background:#243b54;border-color:#3a5777}html[data-theme=\\"polymarket\\"] .notice.good{color:#a1e2d0;background:#213d3d;border-color:#355d55}\\nhtml[data-theme=\\"polymarket\\"] .data-ribbon{color:#efce9a;background:#352f26;border-color:#594b36}html[data-theme=\\"polymarket\\"] .data-ribbon button{color:inherit}html[data-theme=\\"polymarket\\"] .live-data{background:#203b3b;border-color:#355857;color:#a1e2d0}html[data-theme=\\"polymarket\\"] .skill-attribution{background:var(--teal-soft);border-color:#3a5679;color:#b6cbe9}html[data-theme=\\"polymarket\\"] .finding.good{background:#203739}html[data-theme=\\"polymarket\\"] .finding.warn{background:#383127}html[data-theme=\\"polymarket\\"] .bt-orders tfoot td{background:#243c58;border-color:#4b6d96}html[data-theme=\\"polymarket\\"] td{border-color:var(--line)}html[data-theme=\\"polymarket\\"] .etf-tile.selected{border-color:#70a5ff;box-shadow:0 0 0 1px #70a5ff44}html[data-theme=\\"polymarket\\"] .filter-chip.active{border-color:#70a5ff;background:var(--teal-soft)}\\nhtml[data-theme=\\"polymarket\\"] .chart text,html[data-theme=\\"polymarket\\"] .radar text{fill:var(--muted)}html[data-theme=\\"polymarket\\"] .chart .grid,html[data-theme=\\"polymarket\\"] .radar line,html[data-theme=\\"polymarket\\"] .radar polygon[fill=\\"none\\"]{stroke:var(--line)}html[data-theme=\\"polymarket\\"] .toast{background:#34537c;color:#fff}html[data-theme=\\"polymarket\\"] dialog::backdrop{background:#070d17aa}html[data-theme=\\"polymarket\\"] .record-undo{background:var(--teal-soft)}\\n@media(min-width:1201px) and (max-width:1440px){.search-box input{width:115px}.topbar{padding-left:22px;padding-right:22px}}\\n@media(max-width:1050px){.topbar{flex-wrap:wrap;gap:9px}.top-tools{margin-left:auto;flex-wrap:wrap;justify-content:flex-end}}\\n@media(max-width:720px){.topbar{padding:10px 15px;gap:8px}.breadcrumb{margin-right:0}.top-tools{flex:1;gap:7px}.theme-select>span{display:none}.theme-select select{max-width:145px;min-height:28px;font-size:10px}.record-heading{flex-wrap:wrap;gap:8px}.record-undo{align-items:flex-start;font-size:11px}.panel-head:has(.actions){flex-wrap:wrap;gap:10px}.panel-head .actions{flex-wrap:wrap}.top-tools .avatar{display:none}}\\n@media(max-width:420px){.top-tools{width:100%;flex-basis:100%;justify-content:space-between}.theme-select{margin-left:0}.record-heading h3{min-width:150px}}\\n", "risk.css": ".risk-hero{display:flex;align-items:center;justify-content:space-between;gap:24px;padding:26px 30px;border:1px solid var(--line);border-radius:12px;background:var(--surface);margin-bottom:18px}.risk-eyebrow{color:var(--teal);font-size:10px;letter-spacing:1.6px;font-weight:700}.risk-hero h2{font-size:23px;letter-spacing:-.6px;margin:9px 0}.risk-hero p,.risk-model-tag small{color:var(--muted);font-size:12px;line-height:1.8}.risk-model-tag{border-left:1px solid var(--line);padding-left:24px;white-space:nowrap;font-size:12px;font-weight:700}.risk-model-tag small{display:block;font-size:10px;font-weight:400}.risk-cards{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}.risk-card{display:block;padding:21px 23px;border:1px solid var(--line);border-radius:10px;background:var(--surface);color:var(--text);text-decoration:none;transition:border-color .2s}.risk-card:hover{border-color:var(--teal)}.risk-card-head{display:flex;justify-content:space-between;align-items:center;gap:10px;font-size:12px;font-weight:600}.risk-number{display:block;font-size:46px;line-height:1.4;letter-spacing:-2px;margin:10px 0}.risk-number small{font-size:13px;font-weight:400;color:var(--muted);letter-spacing:0;margin-left:8px}.risk-card p{font-size:11px;color:var(--muted);line-height:1.8;min-height:39px}.risk-coverage{display:flex;justify-content:space-between;gap:10px;color:var(--muted);font-size:10px;margin-top:12px}.risk-track{height:4px;background:var(--line);border-radius:4px;margin-top:8px;overflow:hidden}.risk-track i{display:block;height:100%;background:var(--teal);border-radius:4px}.risk-caption{font-size:11px;line-height:1.9;color:var(--muted);margin:14px 0 28px}.risk-section{margin-top:24px;scroll-margin-top:90px}.risk-section-intro{display:flex;align-items:center;justify-content:space-between;gap:24px}.risk-section-intro h3{font-size:14px;margin:0 0 8px}.risk-section-intro p{font-size:12px;color:var(--muted);line-height:1.9;max-width:800px;margin:0}.risk-badge{display:inline-flex;align-items:center;gap:6px;white-space:nowrap}.risk-badge b{font-size:19px;font-weight:650}.risk-badge small{color:var(--muted);font-size:10px}.risk-explain{min-width:290px;max-width:600px;white-space:normal;line-height:1.8;font-size:12px}.risk-explain p{margin:0 0 5px}.risk-table td,.external-returns td{vertical-align:top}.risk-table th,.external-returns th{white-space:nowrap}.risk-table .table-sub,.external-returns .table-sub{display:block;line-height:1.7;white-space:normal}.risk-geo{padding:22px;gap:18px;background:var(--surface-alt);border-top:1px solid var(--line)}.risk-geo .panel{margin-bottom:0;min-width:0}.risk-description{font-size:12px;line-height:1.9;color:var(--muted);margin:12px 0}.risk-source-event{padding:15px;background:var(--surface-alt);border:1px solid var(--line);border-radius:7px;font-size:11px;line-height:1.9;margin:15px 0}.risk-source-event p{color:var(--muted);margin:5px 0}.risk-warning{color:var(--orange);display:block;font-size:10px;overflow-wrap:anywhere}.risk-etfs{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1px;background:var(--line);border-top:1px solid var(--line);border-bottom:1px solid var(--line)}.risk-etfs article{padding:20px;background:var(--surface)}.risk-etf-title{display:flex;gap:10px;align-items:center;margin-bottom:14px;font-size:12px}.risk-etf-title small,.risk-etfs article>small{color:var(--muted);font-size:10px}.risk-etfs p{font-size:11px;line-height:1.9;color:var(--muted);margin:12px 0 4px}.risk-watch-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px;padding:0 22px 22px}.risk-stock{padding:19px;border:1px solid var(--line);border-radius:9px;min-width:0}.risk-stock-head{display:flex;justify-content:space-between;align-items:start;gap:12px}.risk-stock-head small{display:block;color:var(--muted);font-size:10px;margin-top:5px}.risk-stock>p{font-size:11px;color:var(--muted);margin-top:14px}.risk-contributors{display:flex;gap:12px;flex-wrap:wrap;font-size:10px;color:var(--muted);padding:10px;background:var(--surface-alt);border-radius:5px;margin:12px 0}.risk-details{border-top:1px solid var(--line);padding:13px 0 0;margin-top:12px;font-size:12px;line-height:1.9}.risk-details>summary{cursor:pointer;font-weight:600;line-height:1.8;color:var(--teal);padding-bottom:8px}.panel>.risk-details{margin:0;padding:15px 22px}.risk-details table{font-size:10px}.risk-details th,.risk-details td{padding:10px;white-space:normal;min-width:55px}.risk-method-copy{padding:8px 0;font-size:12px;line-height:2;color:var(--muted);max-width:1000px}.risk-method-copy p{margin:0 0 12px}.strategy-help{align-items:start;gap:26px}.strategy-help h3{font-size:15px;margin:12px 0}.strategy-help p{font-size:12px;line-height:1.9;color:var(--muted)}.risk-formula{background:var(--surface-alt);border:1px solid var(--line);padding:12px;border-radius:5px;font:12px/1.8 monospace}.external-returns{min-width:1150px}.external-returns .risk-explain{min-width:280px}.risk-geo small.muted{font-size:10px;line-height:1.9;display:block}\\n@media(max-width:1100px){.risk-cards{gap:10px}.risk-card{padding:17px}.risk-card-head{flex-wrap:wrap}.risk-number{font-size:38px}.risk-watch-grid{grid-template-columns:1fr}}\\n@media(max-width:720px){.risk-hero{padding:20px;align-items:start;flex-direction:column;gap:12px}.risk-model-tag{border-left:0;padding-left:0}.risk-hero h2{font-size:20px}.risk-cards{grid-template-columns:1fr}.risk-number{font-size:38px;margin:4px 0}.risk-card p{min-height:0}.risk-etfs{grid-template-columns:repeat(2,minmax(0,1fr))}.risk-section-intro{align-items:start;flex-direction:column;gap:12px}.risk-watch-grid{padding:0 14px 14px}.risk-geo{padding:14px}.risk-stock-head{flex-wrap:wrap}.risk-caption{margin-bottom:18px}}\\n.risk-view-switch{display:inline-flex;flex:none;gap:3px;padding:3px;background:var(--surface-alt);border:1px solid var(--line);border-radius:8px}.risk-view-switch button{display:inline-flex;align-items:center;justify-content:center;gap:5px;padding:6px 11px;border-radius:5px;color:var(--muted);font-size:12px;white-space:nowrap}.risk-view-switch button svg{width:14px;height:14px}.risk-view-switch button[aria-pressed=true]{background:var(--teal-soft);color:var(--teal);font-weight:650}.risk-view-switch button:hover{color:var(--teal)}.risk-sort-button{display:inline-flex;align-items:center;gap:6px;color:inherit;font:inherit;padding:3px 0;white-space:nowrap}.risk-sort-button span{color:var(--muted);font-size:11px}.risk-sort-button.active,.risk-sort-button.active span,.risk-sort-button:hover{color:var(--teal)}.risk-sort-button.active{font-weight:650}.risk-data-table{min-width:1000px;width:100%;border-collapse:collapse}.risk-data-table td{vertical-align:top;font-size:12px}.risk-data-table .table-sub{display:block;white-space:normal;font-size:10px;line-height:1.8;margin-top:4px;color:var(--muted)}.risk-data-table th,.risk-data-table td{padding:15px 16px}.risk-data-table .stock-link{white-space:nowrap}.risk-data-table .risk-badge b{font-size:17px}.risk-data-table .risk-row-details{min-width:160px;max-width:580px;white-space:normal;line-height:1.9}.risk-row-details summary{cursor:pointer;color:var(--teal);font-size:12px;white-space:nowrap;margin-bottom:6px}.risk-row-details[open]{min-width:320px}.risk-row-details p{font-size:12px;line-height:1.9;margin:8px 0;overflow-wrap:anywhere}.risk-row-details .table-wrap{max-width:560px}.risk-row-details th,.risk-row-details td{font-size:10px;padding:9px;white-space:normal}.risk-sort-note{font-size:10px;line-height:1.9;color:var(--muted);padding:14px 20px 18px}.risk-data-wrap[data-risk-table=external] .risk-data-table{min-width:1560px}.risk-geo-table{background:var(--surface-alt);border-top:1px solid var(--line);padding-top:20px}.risk-geo-table>h3{padding:0 20px 18px}.risk-geo-table .risk-data-table{min-width:900px}.risk-geo-full{padding:0 20px 20px}.risk-geo-full>.risk-geo{margin-top:14px}.risk-geo-full .risk-geo .panel{background:var(--surface)}\\n@media(max-width:720px){.risk-view-switch button{padding:6px 9px}.risk-data-table th,.risk-data-table td{padding:12px}.risk-sort-note{padding:12px 14px}.risk-geo-table>h3{padding-left:14px}.risk-geo-full{padding:0 14px 16px}}\\n/* Contained native dialog: keep header and close actions visible while evidence scrolls. */\\ndialog[data-kind=\\"risk-details\\"]{margin:auto;padding:0;width:860px;max-width:calc(100vw - 32px);max-height:calc(100dvh - 32px);color:var(--text);background:var(--surface);overflow:hidden}\\ndialog[data-kind=\\"risk-details\\"][open]{display:flex;flex-direction:column}\\ndialog[data-kind=\\"risk-details\\"] .dialog-head{flex:none;gap:18px;padding:20px 24px;background:var(--surface);align-items:flex-start}\\ndialog[data-kind=\\"risk-details\\"] .dialog-head>div{min-width:0}\\ndialog[data-kind=\\"risk-details\\"] .dialog-head h2{line-height:1.6;overflow-wrap:anywhere}\\ndialog[data-kind=\\"risk-details\\"] .dialog-head p{font-size:11px;color:var(--muted);line-height:1.8;margin-top:5px}\\ndialog[data-kind=\\"risk-details\\"] .risk-dialog-body{min-height:0;overflow:auto;padding:20px 24px;overscroll-behavior:contain}\\n.risk-dialog-summary{display:flex;align-items:center;justify-content:space-between;gap:16px;font-size:13px}\\n.risk-dialog-body h3{font-size:13px;margin:20px 0 12px}\\n.risk-dialog-body .table-wrap{border:1px solid var(--line);border-radius:8px}\\n.risk-dialog-body table{white-space:normal;min-width:590px;font-size:12px}\\n.risk-dialog-body th,.risk-dialog-body td{padding:12px;vertical-align:top}\\n.risk-dialog-body th:last-child,.risk-dialog-body td:last-child{min-width:230px;overflow-wrap:anywhere;line-height:1.9}\\n.risk-dialog-body .provenance{padding:14px 0 0;margin:0;overflow-wrap:anywhere;line-height:1.9}\\n.risk-dialog-actions{flex:none;display:flex;justify-content:flex-end;gap:10px;border-top:1px solid var(--line);padding:16px 24px;background:var(--surface)}\\n.risk-detail-link{color:var(--teal);font-size:12px;text-align:left;line-height:1.8;white-space:nowrap}\\n.risk-detail-link:hover{text-decoration:underline}.risk-study-link{margin-top:10px}\\n.risk-detail-link:focus-visible,.risk-sort-button:focus-visible,.risk-view-switch button:focus-visible{outline:2px solid var(--teal);outline-offset:3px;border-radius:4px}\\n@media(max-width:600px){dialog[data-kind=\\"risk-details\\"]{max-width:calc(100vw - 24px);max-height:calc(100dvh - 24px)}dialog[data-kind=\\"risk-details\\"] .dialog-head,dialog[data-kind=\\"risk-details\\"] .risk-dialog-body{padding:16px}.risk-dialog-actions{padding:14px 16px}.risk-dialog-actions .btn{flex:1}.risk-dialog-body th,.risk-dialog-body td{padding:10px}}\\n\\n.risk-watch-asset{display:block;min-width:150px;padding:10px 12px;margin:-10px -12px;border-radius:7px;color:var(--text);text-decoration:none;transition:background .15s,color .15s}.risk-watch-asset:hover,.risk-watch-asset:focus-visible{background:var(--teal-soft);color:var(--teal)}.risk-watch-asset:hover .table-sub,.risk-watch-asset:focus-visible .table-sub{color:var(--teal)}.risk-watch-asset:focus-visible{outline:2px solid var(--teal);outline-offset:2px}.risk-dialog-reading{font-size:12px;line-height:1.9;margin:18px 0;color:var(--text)}.risk-dialog-reading p{margin:10px 0}\\n.risk-dialog-body .provenance .table-sub{display:block;line-height:1.8;margin:4px 0}.risk-dialog-body .provenance a{display:inline-block;margin-right:8px}\\n.geo-core-points{padding-left:20px;margin:14px 0;line-height:1.8}.geo-core-points li{margin:9px 0}.risk-geo .risk-source-event{overflow-wrap:anywhere}.risk-geo h3{line-height:1.6}.risk-geo details ul{padding-left:20px;line-height:1.8}\\n", "risk-engine.js": "\'use strict\';\\n// Ordinal research model, v1.2. Weights and thresholds are assumptions, not calibrated probabilities.\\nconst RiskModel=(()=>{\\n const weights={DXY:6,CNH:5,US10Y:4,DJI:2,IXIC:8,N225:2,KOSPI:2,SOX:12,usSOXX:10,usQQQ:14,hkHSTECH:5,A50:3,GOLD:2,SILVER:1,BTC:4};\\n const valid=x=>typeof x===\'number\'&&Number.isFinite(x),clip=x=>Math.max(0,Math.min(100,x));\\n const mean=a=>a.reduce((s,x)=>s+x,0)/a.length;\\n const day=()=>new Date(Date.now()+8*3600000).toISOString().slice(0,10);\\n const lag=(date,today=day())=>/^\\\\d{4}-\\\\d{2}-\\\\d{2}$/.test(date||\'\')?(Date.parse(today)-Date.parse(date))/864e5:Infinity;\\n const fresh=(date,max=7,today)=>lag(date,today)>=0&&lag(date,today)<=max;\\n function aggregate(parts){\\n  const total=parts.reduce((s,p)=>s+p.weight,0),known=parts.reduce((s,p)=>s+(valid(p.score)?p.weight*(valid(p.coverage)?Math.max(0,Math.min(1,p.coverage)):1):0),0);\\n  const sum=parts.reduce((s,p)=>s+(valid(p.score)?clip(p.score)*p.weight*(valid(p.coverage)?Math.max(0,Math.min(1,p.coverage)):1):0),0);\\n  return {score:known?sum/known:null,coverage:total?known/total:0,low:total?sum/total:0,high:total?(sum+100*(total-known))/total:100,parts};\\n }\\n const leaf=(name,weight,score,reason,date)=>({name,weight,score:valid(score)?clip(score):null,coverage:valid(score)?1:0,reason,date});\\n function technical(history,kind=\'equity\',today=day()){\\n  const bars=(history||[]).filter(x=>valid(x.close)&&x.close>0&&fresh(x.date,Infinity,today)).slice().sort((a,b)=>a.date.localeCompare(b.date));\\n  const latest=bars.at(-1),maxAge=kind===\'crypto\'?2:7;\\n  if(!latest||!fresh(latest.date,maxAge,today))return {...aggregate([leaf(\'价格证据\',100,null,\'数据缺失或过期\')]),reason:\'缺少有效且新鲜的日线\'};\\n  const c=bars.map(x=>x.close),last=latest.close,n=c.length,m20=n>=20?mean(c.slice(-20)):null,m60=n>=60?mean(c.slice(-60)):null,r20=n>20?(last/c.at(-21)-1)*100:null;\\n  const returns=c.slice(-21).slice(1).map((v,i)=>v/c.slice(-21)[i]-1),vol=returns.length>=20?Math.sqrt(mean(returns.map(x=>(x-mean(returns))**2)))*Math.sqrt(kind===\'crypto\'?365:252)*100:null;\\n  const dd=n>=60?(1-last/Math.max(...c.slice(-60)))*100:null;\\n  let parts;\\n  if(kind===\'macro\'||kind===\'yield\'){\\n   const rising=valid(m60)?((last>m20?50:0)+(last>m60?50:0)):null;\\n   const pressure=n>20?(kind===\'yield\'?clip((last-c.at(-21))*100/50*100):clip(r20/5*100)):null;\\n   const changes=c.slice(-21).slice(1).map((v,i)=>(v-c.slice(-21)[i])*100),yv=changes.length===20?Math.sqrt(mean(changes.map(x=>(x-mean(changes))**2))):null;\\n   parts=[leaf(\'上行趋势\',50,rising,\'高于MA20、MA60各计50分\'),leaf(\'20日上行压力\',30,pressure,kind===\'yield\'?\'升50bp封顶100\':\'升5%封顶100\'),leaf(\'波动\',20,kind===\'yield\'?(valid(yv)?clip(yv/10*100):null):(valid(vol)?clip(vol/20*100):null),kind===\'yield\'?\'日变化标准差10bp封顶\':\'年化波动20%封顶\')];\\n  }else if(kind===\'metal\'){\\n   parts=[leaf(\'20日价格冲击\',50,valid(r20)?clip(Math.abs(r20)/15*100):null,\'绝对涨跌15%封顶；不把上涨直接视作利空\'),leaf(\'波动\',50,valid(vol)?clip(vol/60*100):null,\'年化波动60%封顶\')];\\n  }else{\\n   parts=[leaf(\'趋势\',30,valid(m60)?((last<m20?50:0)+(last<m60?50:0)):null,\'低于MA20、MA60各计50分\'),leaf(\'20日下行\',25,valid(r20)?clip(-r20/15*100):null,\'跌15%封顶100\'),leaf(\'60日回撤\',25,valid(dd)?clip(dd/25*100):null,\'距近60日最高收盘回撤25%封顶100\'),leaf(\'波动\',20,valid(vol)?clip(vol/(kind===\'crypto\'?100:60)*100):null,\'年化波动60%封顶；比特币100%\')];\\n  }\\n  return {...aggregate(parts),date:latest.date,ret20:r20,vol,drawdown:dd,reason:`${n}条日线 · ${latest.date}`};\\n }\\n function geopoliticalRisk(geo,kind,today=day()){\\n  const item=geo?.items?.find(x=>x.kind===kind);\\n  if(geo?.method===\'public-evidence-v2\'){\\n   const parts=[\'news\',\'community\',\'gap\'].map(id=>{\\n    const p=item?.components?.find(x=>x.id===id),weight=({news:40,community:25,gap:35})[id];\\n    const available=p&&fresh(p.as_of,id===\'community\'?3:7,today)&&valid(p.score);\\n    return {...leaf(p?.name||({news:\'富途新闻\',community:\'富途社区情绪\',gap:\'市场情绪偏离筛查\'})[id],weight,available?p.score:null,available?p.reason:\'来源缺失、样本不足或已过期；\'+(p?.reason||\'\'),p?.as_of),coverage:available&&valid(p.coverage)?Math.max(0,Math.min(1,p.coverage)):0};\\n   });\\n   return {...aggregate(parts),method:\'public-evidence-v2\'};\\n  }\\n  return aggregate([leaf(\'等待新版三项证据\',100,null,\'旧版GPR不参与新版评分，请刷新新闻、社区与情绪偏离证据\',geo?.as_of)]);\\n }\\n function globalRisk(rows,geo,today=day()){\\n  const expected=Object.entries(weights);\\n  const assets=expected.map(([symbol,weight])=>{const r=(rows||[]).find(x=>x.symbol===symbol)||{symbol,name:symbol,history:[]};const model=technical(r.history,r.kind,today);return {...r,weight,model}});\\n  const parts=assets.map(r=>({...r.model,name:r.name,weight:r.weight}));\\n  for(const kind of [\'politics\',\'war\'])parts.push({...geopoliticalRisk(geo,kind,today),name:kind===\'politics\'?\'政治 / 地缘风险\':\'战争 / 冲突风险\',weight:10});\\n  return {...aggregate(parts),assets};\\n }\\n function regionalRisk(external,market){const symbols=market===\'US\'?[\'DJI\',\'IXIC\',\'SOX\',\'usSOXX\',\'usQQQ\']:[\'hkHSTECH\',\'A50\',\'CNH\'];return aggregate(external.assets.filter(r=>symbols.includes(r.symbol)).map(r=>({...r.model,name:r.name,weight:r.weight})));}\\n function domesticRisk(instruments,codes,external,today=day()){\\n  const rows=codes.map(code=>({code,weight:code===\'SH.000001\'?10:15,model:technical(instruments?.[code]?.bars,\'equity\',today)}));\\n  const local=aggregate(rows.map(r=>({...r.model,name:r.code,weight:r.weight})));\\n  return {...aggregate([{...local,name:\'上证指数与六ETF本地风险\',weight:70},{...external,name:\'外围风险传导\',weight:30}]),local,rows};\\n }\\n function watchRisk(instrument,asset,domestic,today=day()){\\n  const r=instrument||{},f=r.fundamentals||{},etf=asset.type===\'etf\',price=technical(r.bars,\'equity\',today),raw=price.parts,qualityDate=f.notice_date||f.period,finFresh=!!f.period&&fresh(qualityDate,220,today),h=r.etf||{},hFresh=fresh(h.period,220,today);\\n  const financial=aggregate([leaf(\'收入增长压力\',30,finFresh&&valid(f.revenueGrowth)?clip(-f.revenueGrowth/30*100):null,\'累计营收同比下降30%封顶\'),leaf(\'现金兑现压力\',50,finFresh&&valid(f.cashRatio)&&f.profit>0?clip((1-f.cashRatio)*100):null,\'正净利下，现金利润比低于1计压力；现金为负封顶\'),leaf(\'负债压力\',20,finFresh&&valid(f.debtRatio)?clip(f.debtRatio/80*100):null,\'负债率80%封顶；未区分有息负债\')]);\\n  const flows=(r.flows||[]).filter(x=>valid(x.netFlow)).slice().sort((a,b)=>a.date.localeCompare(b.date)),recent=flows.slice(-5),flow=recent.length===5&&fresh(recent.at(-1).date,7,today)?recent.reduce((s,x)=>s+x.netFlow,0):null;\\n  // No universal PE fair value and no event severity inferred from a headline count.\\n  const valuation=etf&&r.nav&&price.date&&r.nav.date===price.date&&valid(r.nav.value)&&r.nav.value>0?clip(Math.abs(r.bars.at(-1).close/r.nav.value-1)*100/3*100):null;\\n  const parts=[{...(raw.find(x=>x.name===\'趋势\')||{}),name:\'趋势与价格\',weight:20},\\n   etf?leaf(\'成分集中度\',20,hFresh&&valid(h.top10_weight)?h.top10_weight:null,\'前十占净值%映射关注分；季报非实时\',h.period):{...financial,name:\'盈利 / 现金 / 负债\',weight:20,date:f.period},\\n   leaf(etf?\'同日折溢价\':\'估值兑现\',10,valuation,etf?\'同日净值绝对偏离3%封顶；异日不计算\':\'缺行业可比与历史分位，不套固定PE阈值\',r.nav?.date||f.period),\\n   leaf(etf?\'申赎与流动性\':\'分类资金压力\',10,etf?null:valid(flow)?clip(-flow/5e8*100):null,etf?\'缺份额申赎与买卖价差，不用成交量替代\':\'近5条大单净流出5亿元封顶；非机构身份\',flows.at(-1)?.date),\\n   {...(raw.find(x=>x.name===\'波动\')||{}),name:\'波动风险\',weight:15},\\n   {...(raw.find(x=>x.name===\'60日回撤\')||{}),name:\'回撤压力\',weight:15},\\n   leaf(\'治理 / 事件\',10,null,`${(r.announcements||[]).length}条公告索引；须核对原文与影响，标题数量不自动评分`)];\\n  // A stale price series invalidates all price-dependent components.\\n  for(const p of parts)if([\'趋势与价格\',\'波动风险\',\'回撤压力\'].includes(p.name)&&!valid(p.score))Object.assign(p,{score:null,coverage:0,reason:\'有效日线不足或过期\'});\\n  const local=aggregate(parts),combined=aggregate([{...local,name:\'个股 / ETF自身\',weight:75},{...domestic,name:\'A股风险传导\',weight:25}]);\\n  return {...combined,local,code:asset.code,asset,price,parts:combined.parts};\\n }\\n return {aggregate,technical,geopoliticalRisk,globalRisk,domesticRisk,regionalRisk,watchRisk,fresh,day,leaf,weights};\\n})();\\nif(typeof module!==\'undefined\')module.exports=RiskModel;\\n", "risk-views.js": "\'use strict\';\\nconst R=RiskModel;\\nconst RISK_CONTEXT={\\n DXY:[\'美元偏强可能收紧全球美元流动性，并压制风险偏好。\',\'核对美债利率与人民币是否同向；美元上涨不必然导致A股下跌。\'],\\n CNH:[\'USD/CNH上升代表离岸人民币走弱，影响外资风险偏好、进口成本及汇兑。\',\'出口公司的外币收入与进口设备支出方向不同，需结合净敞口。\'],\\n US10Y:[\'美债收益率上行抬升全球折现率，科技长久期估值通常更敏感。\',\'区分增长预期上修与通胀/期限溢价；收益率变化用bp，不称债券收益。\'],\\n DJI:[\'道指观察美国大型蓝筹与经济周期风险。\',\'与纳指分化时，检查行业轮动，不能用道指替代科技景气。\'],\\n IXIC:[\'纳斯达克综合指数反映美国科技与成长股整体风险偏好。\',\'需与SOXX、QQQ及公司经营交叉验证；成分存在重合。\'],\\n N225:[\'日经225观察日本风险偏好、半导体设备及日元相关传导。\',\'本币指数未计汇率；关注设备供应链、出口限制及订单。\'],\\n KOSPI:[\'韩国综合指数对存储与电子周期较敏感，可辅助观察DRAM链。\',\'综合指数不等于存储价格；长鑫科技仍需产品价格与扩产证据。\'],\\n SOX:[\'SOX为纳斯达克发布的PHLX半导体行业价格指数，用于观察半导体设计、制造与设备链交易风险。\',\'与SOXX ETF的编制基准和成分权重不同；二者不互相替代，合计权重22%（SOX 12%、SOXX 10%）。\'],\\n usSOXX:[\'SOXX作为美股半导体价格代理，连接芯片、设备与制造链风险。\',\'对中芯国际/长鑫科技观察行业共振；ETF涨跌不能替代利用率和现金流。\'],\\n usQQQ:[\'QQQ跟踪纳指100，观察大型成长股折现率及AI资本开支预期。\',\'QQQ权重上调至14%，强化大型科技压力传导；与纳指、SOX/SOXX仍有相关性重叠。\'],\\n hkHSTECH:[\'恒生科技观察离岸中国科技风险偏好、流动性与盈利预期。\',\'与A股科创50业务结构不同，观察相对变化，不机械同步。\'],\\n A50:[\'富时中国A50观察中国大盘股离岸定价与风险偏好。\',\'本项是现货指数，不是A50期货；注意时区与期货基差。\'],\\n GOLD:[\'黄金连续期货同时受避险、实际利率与美元影响。\',\'仅把剧烈变动与波动计为跨资产压力；不把上涨统一视为利空。\'],\\n SILVER:[\'白银同时具有贵金属与工业需求属性，波动通常较大。\',\'结合黄金和工业周期；连续合约换月会影响长窗口变化。\'],\\n BTC:[\'比特币观察24小时高波动风险资产的杠杆与流动性压力。\',\'周末仍交易；与A股传导关系不稳定，不直接映射涨跌。\']\\n};\\nfunction riskState(r){return !E.valid(r.score)||r.coverage<.6?[\'证据不足\',\'warn\']:r.score>=80?[\'高关注\',\'danger\']:r.score>=60?[\'偏高\',\'warn\']:r.score>=30?[\'需关注\',\'neutral\']:[\'相对较低\',\'good\']}\\nfunction riskNumber(r){return E.valid(r.score)&&r.coverage>=.6?num(r.score,1):\'—\'}\\nfunction riskBadge(r){const [label,tone]=riskState(r);return `<span class=\\"risk-badge\\">${pill(label,tone)} <b>${riskNumber(r)}</b><small>/100</small></span>`}\\nfunction riskCoverage(r){return `<div class=\\"risk-coverage\\"><span>有效权重 ${num(r.coverage*100,0)}%</span><span>缺失边界 ${num(r.low,0)}–${num(r.high,0)}</span></div><div class=\\"risk-track\\"><i style=\\"width:${Math.round(r.coverage*100)}%\\"></i></div>`}\\nfunction riskCard(n,label,r,text,anchor){return `<a class=\\"risk-card\\" href=\\"#${anchor}\\" onclick=\\"event.preventDefault();document.getElementById(\'${anchor}\').scrollIntoView({behavior:\'smooth\',block:\'start\'})\\"><div class=\\"risk-card-head\\"><span>0${n} / ${label}</span>${pill(riskState(r)[0],riskState(r)[1])}</div><strong class=\\"risk-number\\">${riskNumber(r)}<small>/ 100</small></strong><p>${text}</p>${riskCoverage(r)}</a>`}\\nfunction riskPartsTable(parts){return `<div class=\\"table-wrap\\"><table class=\\"wrap-table\\"><thead><tr><th>分项</th><th>名义权重</th><th>关注分</th><th>有效覆盖</th><th>规则 / 证据时间</th></tr></thead><tbody>${parts.map(p=>`<tr><td>${esc(p.name)}</td><td>${num(p.weight,1)}</td><td>${E.valid(p.score)?num(p.score,1):\'缺失\'}</td><td>${E.valid(p.score)?num((p.coverage??1)*100,0)+\'%\':\'0%\'}</td><td>${esc(p.reason||\'本层分数按下层有效权重传递\')} ${esc(p.date||\'\')}</td></tr>`).join(\'\')}</tbody></table></div>`}\\nconst DOMESTIC_RETURN_DAYS=[3,5,10,20,60,120,220],SHANGHAI_INDEX=\'SH.000001\';\\nfunction domesticAsset(code){return code===SHANGHAI_INDEX?{code,name:\'上证指数\',shortName:\'上证指数\',manager:\'上海证券交易所\'}:byCode(code)}\\nfunction domesticBars(code){return code===SHANGHAI_INDEX?(data().shanghai_index?.bars||[]):series(code)}\\nfunction riskSnapshot(){const d=data(),ext=R.globalRisk(d.external,d.geopolitics),dom=R.domesticRisk({...d.instruments,[SHANGHAI_INDEX]:d.shanghai_index},[SHANGHAI_INDEX,...BENCH_CODES],ext),watch=WATCH_CODES.map(code=>{const a=byCode(code),parent=(a.market||\'CN\')===\'CN\'?dom:R.regionalRisk(ext,a.market);return {...R.watchRisk(d.instruments[code],a,parent),parentRisk:parent,parentLabel:({CN:\'A股\',HK:\'港股\',US:\'美股\'})[a.market||\'CN\']}}),group=R.aggregate(watch.map(r=>({...r,name:r.asset.name,weight:1})));return {d,ext,dom,watch,group}}\\nfunction externalChange(x,n){const r=x.returns?.[n];if(!E.valid(r?.value))return `<span class=\\"muted\\" title=\\"${esc(r?.reason||\'历史不足或未接入\')}\\">— 历史不足</span>`;return `<strong>${r.value>0?\'+\':\'\'}${num(r.value)}${r.unit===\'bp\'?\' bp\':\'%\'}</strong><small class=\\"table-sub\\">${esc(r.start)} → ${esc(r.end)}</small>`}\\nfunction externalRead(x){const m=x.model||R.technical(x.history,x.kind),s=RISK_CONTEXT[x.symbol];return `<p>${esc(s?.[0]||\'辅助观察海外产业链风险偏好，不计入外围总分。\')}</p><p class=\\"muted\\">${x.kind===\'yield\'&&x.history?.length>20?`20日变动 ${num((x.history.at(-1).close-x.history.at(-21).close)*100)} bp；`:E.valid(m.ret20)?`20日${change(m.ret20)}，`:\'\'}${x.kind!==\'yield\'&&E.valid(m.drawdown)?`近60日高点回撤${num(m.drawdown)}%；`:\'\'}${esc(s?.[1]||\'结合经营披露与国内相对走势验证。\')}</p>${x.error||x.history_error?`<small class=\\"risk-warning\\">本次${x.history_error?\'历史\':\'\'}取数失败${x.retained||x.retained_history?\'，保留上次可用数据\':\'\'}：${esc(x.error||x.history_error)}</small>`:\'\'}`}\\n\\nfunction geoEvidenceList(rows,empty){\\n return rows?.length?rows.map(row=>`<article class=\\"risk-source-event\\"><strong>${esc(row.title||row.opinion||\'来源观点\')}</strong><small class=\\"table-sub\\">${esc(row.published_at||\'时间未返回\')} · ${esc(row.source||\'来源样本\')} ${row.cue?\' · \'+esc(row.cue):\'\'}</small>${row.url?sourceLink(row.url,\'查看原文\'):\'\'}</article>`).join(\'\'):`<p class=\\"small muted\\">${esc(empty)}</p>`;\\n}\\nfunction geopoliticalConclusion(model){return model.coverage<.6?\'证据覆盖不足，暂不输出点分；请补齐或刷新来源。\':model.score>=60?\'多项文本与市场线索提示高关注，优先核对升级范围与传导证据。\':\'当前有效样本的压力相对有限，仍需持续验证政策或冲突变化。\'}\\nfunction geopoliticalPanel(geo){\\n return `<div class=\\"grid-two risk-geo\\">${[\'politics\',\'war\'].map(kind=>{\\n  const item=geo?.items?.find(x=>x.kind===kind),r=R.geopoliticalRisk(geo,kind),war=kind===\'war\';\\n  if(geo?.method!==\'public-evidence-v2\')return panel(war?\'B2 · 战争 / 冲突风险\':\'B1 · 政治 / 地缘风险\',`<div class=\\"panel-body\\"><p>请刷新行情，生成富途新闻、社区情绪和市场情绪偏离的新观点。</p><p class=\\"small muted\\">现有快照为旧版 GPR 数据，尚未生成本轮三项证据。</p></div>`);\\n  const community=item?.community||{},gap=item?.gap||{},counts=community.counts||{},parts=r.parts;\\n  const messages=(item?.components||[]).flatMap(p=>(p.errors||[]).map(error=>p.name+\'：\'+error));\\n  const conclusion=geopoliticalConclusion(r);\\n  return panel(war?\'B2 · 战争 / 冲突风险\':\'B1 · 政治 / 地缘风险\',`<div class=\\"panel-body\\">\\n   ${riskBadge(r)}${riskCoverage(r)}<h3 class=\\"panel-space\\">${esc(conclusion)}</h3>\\n   <p class=\\"small muted\\">${war?\'能源与航运线索 · 社区观察 XLE / ZIM\':\'半导体政策线索 · 社区观察 NVDA / SOXX\'} · 本层名义权重10%</p>\\n   <ul class=\\"geo-core-points\\">${(item?.core_points||[]).map(text=>`<li>${esc(text)}</li>`).join(\'\')}</ul>\\n   <div class=\\"risk-source-event\\"><strong>需要验证的传导路径</strong><p>${esc(item?.transmission||\'证据不足\')}</p></div>\\n   <h3>本轮新闻与出处</h3>${geoEvidenceList(item?.news?.slice(0,3),\'暂无近7日可核验的相关新闻；该项不按零风险计分。\')}\\n   ${(item?.news?.length||0)>3?`<details class=\\"risk-details\\"><summary>其余新闻线索</summary>${geoEvidenceList(item.news.slice(3),\'\')}</details>`:\'\'}\\n   <h3 class=\\"panel-space\\">社区观点与分歧</h3><p>${esc(community.group?.summary||\'暂无足够有效主题样本\')}</p>\\n   <p class=\\"small\\">有效 ${num(community.post_count||0,0)} 条 · 看多 ${num(counts.bullish||0,0)} · 看空 ${num(counts.bearish||0,0)} · 中性/分歧 ${num(counts.neutral||0,0)}。${community.time_range?\'样本时间 \'+esc(community.time_range.earliest)+\' 至 \'+esc(community.time_range.latest):\'暂无有效样本窗口\'}</p>\\n   <p class=\\"small muted\\">${(community.symbols||[]).map(x=>esc(x.symbol)+\'：\'+(x.status===\'error\'?\'读取失败\':num(x.post_count,0)+\'条\'+(x.status===\'limited\'||x.evidence_limited?\'（样本有限）\':\'\'))).join(\'；\')}</p>\\n   <details class=\\"risk-details\\"><summary>代表性社区观点</summary>${geoEvidenceList(community.top_opinions,\'主题相关有效样本不足，不能推断市场共识。\')}</details>\\n   <details class=\\"risk-details\\"><summary>价格与基本面偏离 · ${num(gap.sample_count||0,0)} / ${num(gap.scope_count||0,0)} 只</summary>\\n    ${(gap.items||[]).map(x=>`<div class=\\"risk-source-event\\"><strong>${esc(x.name)} · ${esc(x.code)}</strong><p>120日 ${change(x.ret120)}；相对沪深300 ETF 20日 ${E.valid(x.relative20)?num(x.relative20)+\'pp\':\'缺失\'}。</p><p>${esc(x.classification)}</p><small>${esc(x.date)} · 财务披露 ${esc(x.financial_date||\'缺失\')}</small></div>`).join(\'\')||\'<p>收盘样本不足，不生成错杀判断。</p>\'}\\n   </details>\\n   <details class=\\"risk-details\\"><summary>评分依据：新闻40% · 社区25% · 偏离35%</summary>${riskPartsTable(parts)}<p class=\\"small muted\\">文本规则为研究筛查，新闻标题或摘要未独立核验，最多计半覆盖；不按标题数量推断事件严重程度。社区与价格压力不证明政策或战争的因果关系。</p></details>\\n   <details class=\\"risk-details\\"><summary>反证与不确定性</summary><ul>${(item?.counterpoints||[]).map(x=>`<li>${esc(x)}</li>`).join(\'\')}</ul></details>\\n   ${messages.length?`<details class=\\"risk-details\\"><summary>本轮来源错误 ${messages.length} 条</summary><ul>${messages.map(x=>`<li>${esc(x)}</li>`).join(\'\')}</ul></details>`:\'\'}\\n   <small class=\\"muted\\">生成于 ${esc(geo.fetched_at)}。新闻7日、社区3日、行情7日；各来源独立过期停用。社区情绪与文本线索不等于未来价格，不构成投资建议。</small>\\n   ${geo.error?`<p class=\\"risk-warning\\">本轮更新失败，保留原证据时间：${esc(geo.error)}</p>`:\'\'}\\n  </div>`);\\n }).join(\'\')}</div><div class=\\"panel-note\\">0–100 为样本关注分，权重与词规则未经实证校准；不是政治事件、战争或亏损概率。有效覆盖不足60%隐藏点分，并把缺失权重传递到外围总分。</div>`;\\n}\\n\\nfunction financialNewsPanel(scope){\\n const feed=data().financial_news||{},group=feed.groups?.[scope],items=Array.isArray(group?.items)?group.items:[];\\n const label=group?.label||({external:\'外围风险\',domestic:\'A股指数风险\',watch:\'自选风险\'})[scope]||\'风险模块\';\\n return `<details class=\\"risk-details financial-news-panel\\" ${items.length?\'\':\'open\'}><summary>近三日重大财经新闻解读 · ${esc(label)}${items.length?\'（\'+items.length+\'条）\':\'\'}</summary><div class=\\"panel-body\\">\\n  ${items.length?`<div class=\\"company-event-list\\">${items.map(row=>`<article><div class=\\"chip-line\\">${pill(esc(row.topic||\'综合财经\'),\'neutral\')}<small>${esc((row.published_at||\'时间未返回\').replace(\'T\',\' \').slice(0,19))} · ${esc(row.source||feed.source||\'新闻来源\')}</small></div><h3>${row.url?sourceLink(row.url,row.title||\'未命名新闻\'):esc(row.title||\'未命名新闻\')}</h3>${row.text?`<p>${esc(row.text.slice(0,360))}</p>`:\'\'}<p><strong>风险传导解读：</strong>${esc(row.interpretation||\'需结合原文、价格与经营数据继续核对。\')}</p><small>${esc(row.limitation||\'新闻线索不直接构成风险分。\')}</small></article>`).join(\'\')}</div>`:`<p class=\\"notice\\">当前暂无近三日可核验的重大财经新闻${feed.error?\'：\'+esc(feed.error):\'；请刷新行情后重试\'}。</p>`}\\n  ${(group?.errors?.length||feed.errors?.length)?`<details class=\\"risk-details\\"><summary>来源失败详情</summary><ul>${[...(group?.errors||[]),...(feed.errors||[])].map(x=>`<li>${esc(x)}</li>`).join(\'\')}</ul></details>`:\'\'}\\n  <p class=\\"small muted\\">${esc(feed.method_note||\'近三日检索；缺失不补造。\')} 生成于 ${esc(feed.fetched_at||\'未返回\')}${feed.retained?\'；本轮失败，保留原快照\':\'\'}。新闻标题与摘要不参与风险分，需核对原文。</p>\\n </div></details>`;\\n}\\n\\nfunction riskOverview(){const {d,ext,dom,watch,group}=riskSnapshot();return title(\'风险总览\',\'从全球压力到A股结构，再到每一只自选。分数越高，需关注的风险越多。\',button(\'查看评分方法\',\\"document.getElementById(\'risk-method\').scrollIntoView({behavior:\'smooth\'})\\",false,\'info\'))+`<div class=\\"risk-hero\\"><div><span class=\\"risk-eyebrow\\">RISK TRANSMISSION / 风险传导</span><h2>把风险放在同一张地图上</h2><p>外围分项加权 → A股本地70% + 外围30% → 自选自身75% + 对应市场25%</p></div><div class=\\"risk-model-tag\\">研究模型 v1.2<small>非概率 · 权重尚未实证校准</small></div></div><div class=\\"risk-cards\\">${riskCard(1,\'外围风险\',ext,\'15类跨市场资产80% + 政治10% + 战争10%\',\'risk-external\')}${riskCard(2,\'A股指数风险\',dom,\'上证指数与六ETF本地风险70% + 外围风险30%\',\'risk-domestic\')}${riskCard(3,\'自选风险\',group,WATCH_CODES.length+\'只自选综合风险等权观察；非账户持仓风险\',\'risk-watch\')}</div><p class=\\"risk-caption\\">分数按已知有效权重暂估；有效权重不足60%时隐藏点分。边界假设缺失项分别为0/100，不是置信区间。各市场日频时间不同，均以行内日期为准。</p>${isDemo()?notice(\'当前为合成演示：A股分数仅演示规则；外围及GPR未伪造样本。请连接本地数据后刷新。\'):\'\'}<section id=\\"risk-external\\" class=\\"risk-section\\">${panel(\'01 · 外围风险\',`<div class=\\"panel-body risk-section-intro\\"><div><h3>A · 跨市场资产压力</h3><p>美元/人民币/美债15% · 海外股票50%（纳指8%、SOX 12%、SOXX 10%、QQQ 14%） · 离岸中国8% · 贵金属/比特币7%。股指用下行、趋势和波动；汇率/利率以上行压力；贵金属用绝对冲击。</p></div>${riskBadge(ext)}</div>${riskExternalDisplay(ext.assets)}${riskGeopoliticalDisplay(d.geopolitics)}${financialNewsPanel(\'external\')}`,riskLayoutControl(\'external\'))}</section><section id=\\"risk-domestic\\" class=\\"risk-section\\">${panel(\'02 · A股指数风险\',`<div class=\\"panel-body risk-section-intro\\"><div><h3>上证指数低权重、六类ETF提高风格覆盖</h3><p>本地层权重：上证指数10%，六类ETF各15%。本地分 ${riskNumber(dom.local)} ×70% + 外围分 ${riskNumber(ext)} ×30%；缺失有效权重逐层折减。上证指数采用指数点位，六类ETF为价格代理且未计分红总回报。</p></div>${riskBadge(dom)}</div>${riskDomesticDisplay(dom.rows)}<div class=\\"panel-body\\">${finding(\'科技链的传导需要二次确认\',`${marketConclusion().label}。SOX、SOXX/韩国市场用于观察半导体风险，QQQ/纳指用于观察AI与成长风险，人民币和美债用于观察流动性与折现率。`,\'结合六ETF相对走势、公司订单、利用率及现金流；模型加权反映研究关注程度，不代表统计因果关系。\')}</div><details class=\\"risk-details\\"><summary>展开本层权重及覆盖</summary>${riskPartsTable(dom.parts)}</details>${financialNewsPanel(\'domestic\')}`,riskLayoutControl(\'domestic\'))}</section><section id=\\"risk-watch\\" class=\\"risk-section\\">${panel(\'03 · 自选风险\',`<div class=\\"panel-body\\"><p class=\\"risk-description\\">每只标的：自身七维75% + 对应市场风险25%（A股指数风险、港股离岸中国代理、美股科技及宽基代理）。自身权重为趋势20%、经营/成分20%、估值10%、资金10%、波动15%、回撤15%、治理事件10%。ETF改用成分集中度、同日净值及申赎口径。</p></div>${riskWatchDisplay(watch)}${financialNewsPanel(\'watch\')}`,riskLayoutControl(\'watch\'))}</section>${riskMethod()}`}\\nfunction riskMethod(){return `<section id=\\"risk-method\\" class=\\"risk-section\\">${panel(\'评分方法与适用边界\',`<div class=\\"panel-body\\"><h3>0–100关注分，不是亏损概率</h3><p class=\\"risk-description\\">0–30相对较低，30–60需关注，60–80偏高，80–100高关注。阈值与权重均为可审查的研究假设，尚未经过样本外校准；本页实时快照评分不回填历史回测，也不自动下单。</p><details class=\\"risk-details\\"><summary>资产评分公式与时效</summary><div class=\\"risk-method-copy\\"><p>股票/ETF：趋势30%（低于MA20与MA60各50分）+20日下行25%（跌15%封顶100）+近60日最高收盘回撤25%（回撤25%封顶）+20日收益标准差年化波动20%（60%封顶；比特币100%）。年化天数股票252、比特币365。</p><p>美元/人民币/利率：上行趋势50%（高于MA20、MA60各50分）+20日上行压力30%（美元/人民币升5%，美债升50bp封顶）+波动20%（年化20%或利率日变化标准差10bp封顶）。人民币报价为USD/CNH，数值上升代表人民币走弱。黄金/白银：20日绝对涨跌冲击50%（15%封顶）+年化波动50%（60%封顶）。</p><p>自身七维与外围资产模型的权重分别计算。自选经营项内部：收入下降压力30%（降30%封顶）、现金兑现50%（正净利条件下，1−经营现金/净利）、负债20%（资产负债率80%封顶）。资金项近5条大单净流出5亿元封顶。ETF前十持仓占净值直接映射集中关注分；同日净值偏离3%封顶。负净利的现金兑现不适用，保留缺失。</p><p>价格超过7个自然日（比特币2日）、财报披露/ETF报告期超过220日、B1/B2新闻超过7日、社区超过3日或价格偏离超过7日，停止计入相应维度。收盘前价格可变，图中及表内标明盘中。估值缺同行/历史分位、治理缺原文影响判断时保持缺失；不把没有公告视为零风险。</p></div></details><details class=\\"risk-details\\"><summary>缺失权重如何层层传递</summary><div class=\\"risk-method-copy\\"><p>有效权重=名义权重×下层覆盖率；暂估分=Σ(有效权重×分项分)/Σ有效权重。覆盖率=Σ有效权重/Σ名义权重。上层使用相同公式继续传播，不将不完整的外围分视作完整证据。</p><p>缺失边界下限=Σ(有效权重×分项分)/总权重，上限=下限+100×缺失比例。边界宽说明证据不足，不用于构造虚假的精确结论。外围与A股权重有相关性；本模型尚未估计跨市场贝塔与滞后影响。</p></div></details></div>`)}</section>`}\\nfunction externalV6(){const rows=data().external||[];return `<div class=\\"grid-two\\">${panel(\'外围表现与产业传导\',`<div class=\\"panel-body\\">${finding(\'把短期情绪与中长期变化分开\',\'最近60日与250日按相应标的有效日频观察值计算：末值÷60/250个间隔前价格−1；需要61/251条日线。不填补停牌或节假日，不将年内收益当250日收益。\',\'半导体观察SOXX及美光/台积电，算力互联观察QQQ/英伟达/博通；国内公司仍需订单、盈利和经营现金流证据。\')}${button(\'查看完整风险传导\',\\"go(\'overview\')\\",true)}</div>`)}${panel(\'比较口径\',`<div class=\\"panel-body\\"><p class=\\"risk-description\\">美债收益率使用基点变化；黄金/白银为连续期货价格代理，包含换月影响。ETF与股指为价格变化，不含现金分红总回报；美元报价未换算人民币。比特币包含周末观察值，跨市场窗口的日历长度不同。末根若盘中将随刷新变化。</p></div>`)}</div>${externalMarketTable(rows)}`}\\nfunction strategyExplanation(){return panel(\'策略解释 · 三因子增强与六ETF走弱过滤\',`<div class=\\"panel-body\\"><div class=\\"grid-two strategy-help\\"><div><div class=\\"chip-line\\">${pill(\'三因子增强\',bt.enhanced?\'good\':\'neutral\')}${pill(bt.enhanced?\'当前已启用\':\'当前未启用\',\'neutral\')}</div><h3>给金叉增加量价与资金验证</h3><p>基础信号来自三重EMA：买入用N=3/3，卖出用N=5/5。增强模式用资金流入、量价背离、布林带宽扩张共同打分；A级买入分数低于−0.5则跳过。B级仍按所选成交模型执行。资金缺失时不凑分，保留基础信号。</p><details class=\\"risk-details\\"><summary>展开三因子公式与附加信号</summary><p>资金因子 M=clip(当日大单净额÷5亿元, −2, 2)，权重40%；量价因子 D 比较5日前：价涨量缩=−1、价跌量缩=+1、价量齐升=0.5，其余=0，权重30%；带宽扩张 X=当前布林带宽÷此前20日平均带宽，权重30%。布林带宽=4×20日收盘标准差÷MA20。</p><div class=\\"risk-formula\\">Score = 0.4M + 0.3D + 0.3(X−1)×2</div><p>增强还可能提前生成信号：净流入&gt;2亿元、POS≥0.8、量比≥1、|SHORTL−MIDL|&lt;6时提前买入；N3死叉且净流出&lt;−3亿元时提前卖出。另对个股连续3个交易日资金方向作递进确认：三日均净流入且逐日增加时，C级金叉提高为B级、已有B级增加理由权重；三日均净流出且流出额逐日扩大时，N3死叉可提前形成强哭脸。任一日缺失或为0均不触发。POS是收盘在日内高低区间的位置。以上为本版研究阈值，波动扩张既可能伴随上涨也可能伴随下跌，分高不保证盈利。</p></details></div><div><div class=\\"chip-line\\">${pill(\'六ETF走弱过滤\',bt.marketGate?\'good\':\'neutral\')}${pill(bt.marketGate?\'当前已启用\':\'当前未启用\',\'neutral\')}</div><h3>先看市场环境，再决定是否新增模拟</h3><p>沪深300ETF、中证A500ETF、中证500ETF、中证1000ETF、创业板ETF、科创50ETF，分别用历史信号日收盘价比较当日MA10。至少4/6低于MA10时，跳过该笔新增买入；卖出继续按原规则执行。任一ETF缺历史或MA10，也跳过新增买入。</p><details class=\\"risk-details\\"><summary>展开回测时序与适用边界</summary><p>使用信号当日以前已确认收盘的ETF数据，禁止拿今天的市场状态回填历史。过滤是暂停新增模拟，不是自动卖出或按级减仓；不同于技能原始四指数≥3只走弱版本。</p><p>两个开关可独立比较。信号收盘后形成订单，次日开盘、信号当日分时均价或按信号收盘价±限价模拟；未穿价保留未成交，不事后回到同日开盘追单。绩效含所设成本与滑点。风险总览新评分仅供当前研究，不会自动改变历史策略。</p></details></div></div><p class=\\"small muted\\">A/B级每次按研究仓位比例买入，受现金、费用和交易单位约束。C级跳过，卖出统一平仓。当前开关状态已与左侧研究参数同步；改变后自动重算订单、信号及图表。六ETF过滤仅用于A股；港美股按各自市场日期、交易币种和1股研究单位独立回测。</p></div>`,\'\',\'panel-space\')}\\nwindow.overview=riskOverview;window.externalV4=externalV6;\\n\\n// Presentation state is independent for each risk block and each sortable table.\\nconst RISK_TABLE_COLUMNS={\\n external:[\'name\',\'weight\',\'price\',\'change\',\'ret5\',\'ret20\',\'ret60\',\'ret250\',\'risk\',\'coverage\',\'date\'],\\n domestic:[\'name\',\'weight\',\'price\',\'change\',...DOMESTIC_RETURN_DAYS.map(n=>\'ret\'+n),\'volatility\',\'risk\',\'coverage\',\'date\'],\\n watch:[\'name\',\'market\',\'risk\',\'coverage\',\'local\',\'parent\',\'ret20\',\'date\'],\\n geopolitical:[\'name\',\'weight\',\'risk\',\'value\',\'date\'],\\n externalMarket:[\'name\',\'price\',\'change\',\'ret60\',\'ret250\',\'date\'],\\n flows:[\'date\',\'flow1\',\'netFlow\',\'totalNetFlow\',\'flow3\',\'flow5\',\'flow10\',\'flow20\'],\\n researchPool:[\'name\',\'ret20\',\'revenue\',\'profit\',\'cash\',\'ratio\',\'period\'],\\n marketBench:[\'name\',\'price\',\'change\',...DOMESTIC_RETURN_DAYS.map(n=>\'ret\'+n),\'volatility\',\'trend\',\'date\'],\\n marketSector:[\'name\',\'price\',\'change\',\'ret20\',\'ret60\',\'drawdown\',\'trend\',\'date\']\\n};\\nconst RISK_LAYOUT_LABELS={external:\'外围风险\',domestic:\'A股指数风险\',watch:\'自选风险\'};\\nfunction riskLayout(group){return state.riskLayouts?.[group]===\'table\'?\'table\':\'cards\'}\\nfunction riskLayoutControl(group){return `<div class=\\"risk-view-switch\\" role=\\"group\\" aria-label=\\"${RISK_LAYOUT_LABELS[group]}展示方式\\">${[[\'cards\',\'卡片\'],[\'table\',\'表格\']].map(([value,label])=>`<button data-risk-view=\\"${group}-${value}\\" aria-pressed=\\"${riskLayout(group)===value}\\" onclick=\\"setRiskLayout(\'${group}\',\'${value}\')\\">${icon(value===\'cards\'?\'nodes\':\'settings\')}${label}</button>`).join(\'\')}</div>`}\\nfunction setRiskLayout(group,layout){\\n if(!RISK_LAYOUT_LABELS[group]||![\'cards\',\'table\'].includes(layout))return;\\n const section=document.getElementById(\'risk-\'+group),top=section?.getBoundingClientRect().top;\\n state.riskLayouts={...state.riskLayouts,[group]:layout};render();\\n const updated=document.getElementById(\'risk-\'+group);\\n if(updated&&Number.isFinite(top))window.scrollBy(0,updated.getBoundingClientRect().top-top);\\n document.querySelector(`[data-risk-view=\\"${group}-${layout}\\"]`)?.focus({preventScroll:true});\\n}\\nfunction visibleRiskValue(model){return model&&E.valid(model.score)&&model.coverage>=.6?model.score:null}\\nfunction sortedRiskRows(rows,table,sort=state.riskSorts?.[table]){\\n if(!sort||!RISK_TABLE_COLUMNS[table]?.includes(sort.key)||![\'asc\',\'desc\'].includes(sort.direction))return rows.slice();\\n const missing=v=>v==null||v===\'\'||typeof v===\'number\'&&!Number.isFinite(v),sign=sort.direction===\'asc\'?1:-1;\\n return rows.map((row,index)=>({row,index,value:row.values[sort.key]})).sort((a,b)=>{\\n  const am=missing(a.value),bm=missing(b.value);if(am||bm)return am===bm?a.index-b.index:am?1:-1;\\n  const delta=typeof a.value===\'number\'&&typeof b.value===\'number\'?a.value-b.value:String(a.value).localeCompare(String(b.value),\'zh-CN\',{numeric:true,sensitivity:\'base\'});\\n  return sign*delta||a.index-b.index;\\n }).map(x=>x.row);\\n}\\nfunction riskTableHeader(table,key,label,hint=\'\'){\\n if(!key)return `<th scope=\\"col\\">${esc(label)}</th>`;\\n const active=state.riskSorts?.[table]?.key===key,direction=active?state.riskSorts[table].direction:null,next=direction===\'asc\'?\'降序\':direction===\'desc\'?\'恢复默认排序\':\'升序\';\\n return `<th scope=\\"col\\" aria-sort=\\"${active?(direction===\'asc\'?\'ascending\':\'descending\'):\'none\'}\\"><button class=\\"risk-sort-button ${active?\'active\':\'\'}\\" data-risk-sort=\\"${table}-${key}\\" onclick=\\"toggleRiskSort(\'${table}\',\'${key}\')\\" aria-label=\\"${esc(label)}，点击${next}\\" title=\\"${esc(hint||label)}；点击${next}\\">${esc(label)}<span aria-hidden=\\"true\\">${direction===\'asc\'?\'↑\':direction===\'desc\'?\'↓\':\'↕\'}</span></button></th>`;\\n}\\nfunction toggleRiskSort(table,key){\\n if(!RISK_TABLE_COLUMNS[table]?.includes(key))return;\\n const old=state.riskSorts?.[table];state.riskSorts={...state.riskSorts,[table]:old?.key===key&&old.direction===\'desc\'?null:{key,direction:old?.key===key&&old.direction===\'asc\'?\'desc\':\'asc\'}};\\n const left=document.querySelector(`[data-risk-table=\\"${table}\\"]`)?.scrollLeft||0,x=window.scrollX,y=window.scrollY;\\n render();const wrap=document.querySelector(`[data-risk-table=\\"${table}\\"]`);if(wrap)wrap.scrollLeft=left;\\n window.scrollTo(x,y);document.querySelector(`[data-risk-sort=\\"${table}-${key}\\"]`)?.focus({preventScroll:true});\\n}\\nfunction riskDataTable(table,label,columns,rows,extraClass=\'\'){\\n const sorted=sortedRiskRows(rows,table);\\n return `<div class=\\"table-wrap risk-data-wrap\\" data-risk-table=\\"${table}\\"><table class=\\"risk-data-table ${extraClass}\\" aria-label=\\"${esc(label)}\\"><thead><tr>${columns.map(([key,title,hint])=>riskTableHeader(table,key,title,hint)).join(\'\')}</tr></thead><tbody>${sorted.map(row=>`<tr>${row.cells.map(cell=>`<td>${cell}</td>`).join(\'\')}</tr>`).join(\'\')||`<tr><td colspan=\\"${columns.length}\\" class=\\"empty\\">暂无可用标的，缺失数据不会补造。</td></tr>`}</tbody></table></div><p class=\\"risk-sort-note\\">同一表头依次点击：升序 → 降序 → 默认排序；排序时缺失值置后，同值保持原顺序。${table===\'flows\'?\'默认展示最近10个资金记录日期；当日净流入与原超大单+大单净额列同口径。累计净流入为超大单+大单净额，截至各行日期并包含当日。近N日按N条去重后的日频记录计算；不足N条或窗口内缺失显示—，零值正常计入。节假日不插值；来源未返回的日期无法据此确认。金额按标的原币种展示，不代表机构身份或ETF净申购。\':table===\'researchPool\'?\'经营现金按各自报告币种的原始金额排序，未换汇；报告期与累计/年度口径不同，请逐项核对。\':table.startsWith(\'market\')?\'ETF为价格代理，不含分红再投资；盘中末根会随行情刷新变化。\':\'关注分覆盖不足60%不展示、不参与数值排名。价格按原单位数值排序，不换汇。外围变化列按展示数值排序，bp与%不可视作同口径收益排名。\'}</p>`;\\n}\\nfunction riskReturnCell(x,n){const r=x.returns?.[String(n)];return `<span class=\\"num ${cls(r?.value)}\\">${E.valid(r?.value)?(r.value>0?\'+\':\'\')+num(r.value)+(r.unit===\'bp\'?\' bp\':\'%\'):\'—\'}</span>`}\\nfunction riskDateCell(x){return `${esc(x.history_as_of||x.timestamp||\'未返回\')}<small class=\\"table-sub\\">${esc(x.timezone||\'日频\')}${x.provisional?\' · 盘中快照\':\'\'}</small>${x.url?sourceLink(x.url,\'来源\'):\'\'}`}\\nfunction riskExternalTable(assets){\\n const columns=[[\'name\',\'外围标的\'],[\'weight\',\'权重\'],[\'price\',\'价格 / 单位\'],[\'change\',\'最近一日\'],[\'ret5\',\'5日变化\'],[\'ret20\',\'20日变化\'],[\'ret60\',\'60日变化\'],[\'ret250\',\'250日变化\'],[\'risk\',\'关注分\'],[\'coverage\',\'有效覆盖\'],[\'date\',\'观察日期 / 来源\'],[null,\'解读与依据\']];\\n const rows=assets.map(x=>({values:{name:x.name,weight:x.weight,price:x.price,change:x.change,ret5:x.returns?.[\'5\']?.value,ret20:x.returns?.[\'20\']?.value,ret60:x.returns?.[\'60\']?.value,ret250:x.returns?.[\'250\']?.value,risk:visibleRiskValue(x.model),coverage:x.model?.coverage,date:x.history_as_of||x.timestamp},cells:[\\n `<strong>${esc(x.name)}</strong><small class=\\"table-sub\\">${esc(x.ticker||x.symbol)}</small>`,num(x.weight,0)+\'%\',`${num(x.price,x.symbol===\'CNH\'?4:2)}<small class=\\"table-sub\\">${esc(x.unit||\'—\')}</small>`,`<span class=\\"num ${cls(x.change)}\\">${change(x.change)}</span>`,...[5,20,60,250].map(n=>riskReturnCell(x,n)),riskBadge(x.model),num(x.model.coverage*100,0)+\'%\',riskDateCell(x),`<button class=\\"risk-detail-link\\" aria-haspopup=\\"dialog\\" onclick=\\"openExternalRiskDetails(\'${x.symbol}\')\\">解读与评分依据</button>`]}));\\n return riskDataTable(\'external\',\'外围资产风险表\',columns,rows,\'risk-table\');\\n}\\nfunction riskExternalDisplay(assets){return riskLayout(\'external\')===\'cards\'?globalAssetCards(assets):globalAssetControls(assets)+riskExternalTable(selectedGlobalAssets(assets))}\\nfunction riskGeopoliticalDisplay(geo){\\n if(riskLayout(\'external\')===\'cards\'||geo?.method!==\'public-evidence-v2\')return geopoliticalPanel(geo);\\n const rows=[\'politics\',\'war\'].map(kind=>{const item=geo?.items?.find(x=>x.kind===kind),model=R.geopoliticalRisk(geo,kind),name=kind===\'war\'?\'战争 / 冲突风险\':\'政治 / 地缘风险\';return {values:{name,weight:10,risk:visibleRiskValue(model),value:model.coverage*100,date:geo?.fetched_at},cells:[`<strong>${name}</strong><small class=\\"table-sub\\">新闻 / 社区 / 情绪偏离</small>`,\'10%\',riskBadge(model),num(model.coverage*100,0)+\'%\',esc(geo?.fetched_at||\'未生成\'),esc(geopoliticalConclusion(model))]}});\\n return `<div class=\\"risk-geo-table\\"><h3>B · 政治与战争风险</h3>${riskDataTable(\'geopolitical\',\'政治与战争风险表\',[[\'name\',\'分项\'],[\'weight\',\'权重\'],[\'risk\',\'关注分\'],[\'value\',\'有效覆盖\'],[\'date\',\'生成时间\'],[null,\'核心观点\']],rows)}<details class=\\"risk-row-details risk-geo-full\\"><summary>核心观点、证据、反证与评分依据</summary>${geopoliticalPanel(geo)}</details></div>`;\\n}\\n\\nfunction riskDomesticDisplay(riskRows){\\n if(riskLayout(\'domestic\')===\'cards\')return benchmarkCards(null,riskRows);\\n const rows=riskRows.map(x=>{const a=domesticAsset(x.code),bars=domesticBars(x.code),m=E.metrics(bars),date=bars.at(-1)?.date,isIndex=x.code===SHANGHAI_INDEX;return {values:{name:a.shortName||a.name,weight:x.weight,price:m?.price,change:m?.change,...Object.fromEntries(DOMESTIC_RETURN_DAYS.map(n=>[\'ret\'+n,m?.[\'ret\'+n]])),volatility:m?.vol20,risk:visibleRiskValue(x.model),coverage:x.model.coverage,date},cells:[isIndex?\'<strong>上证指数</strong><small class=\\"table-sub\\">SH.000001 · 本地权重10%</small>\':`<a class=\\"risk-watch-asset risk-benchmark-asset\\" href=\\"${esc(backtestHref(x.code))}\\" aria-label=\\"${esc(a.shortName||a.name)} · 打开回测\\"><strong>${esc(a.shortName||a.name)}</strong><small class=\\"table-sub\\">${x.code} · 本地权重15%</small></a>`,num(x.weight,0)+\'%\',num(m?.price,3),`<span class=\\"${cls(m?.change)}\\">${change(m?.change)}</span>`,...DOMESTIC_RETURN_DAYS.map(n=>{const value=m?.[\'ret\'+n];return `<span class=\\"${cls(value)}\\">${change(value)}</span>`}),change(m?.vol20),riskBadge(x.model),num(x.model.coverage*100,0)+\'%\',esc(date||\'未返回\')+(bars.at(-1)?.completed===false?\' · 盘中\':\'\'),`<button class=\\"risk-detail-link\\" aria-haspopup=\\"dialog\\" onclick=\\"openDomesticRiskDetails(\'${x.code}\')\\">评分依据</button>`]}});\\n return riskDataTable(\'domestic\',\'A股指数风险表\',[[\'name\',\'指数 / ETF\'],[\'weight\',\'本地权重\'],[\'price\',\'点位 / 价格（元）\'],[\'change\',\'日涨跌\'],...DOMESTIC_RETURN_DAYS.map(n=>[\'ret\'+n,n+\'日涨跌\']),[\'volatility\',\'20日年化波动\'],[\'risk\',\'本地关注分\'],[\'coverage\',\'有效覆盖\'],[\'date\',\'数据日期\'],[null,\'评分依据\']],rows);\\n}\\nfunction riskWatchCards(watch){\\n return `<div class=\\"risk-watch-grid\\">${watch.map(x=>`<article class=\\"risk-stock\\"><div class=\\"risk-stock-head\\"><div><a class=\\"risk-watch-asset\\" href=\\"${esc(researchHref(x.code))}\\" aria-label=\\"${esc(x.asset.name)} · 打开个股七维分析\\"><strong>${esc(x.asset.name)}</strong><small>${esc(x.code)} · ${esc(x.asset.industry||\'\')}</small></a></div>${riskBadge(x)}</div>${riskCoverage(x)}<p>${x.price.date?\'价格截至 \'+esc(x.price.date):\'价格证据不足\'}${E.valid(x.price.ret20)?\' · 20日 \'+change(x.price.ret20):\'\'}</p><div class=\\"risk-contributors\\"><span>自身 ${riskNumber(x.local)} ×75%</span><span>${esc(x.parentLabel)} ${riskNumber(x.parentRisk)} ×25%</span></div><button class=\\"risk-detail-link\\" aria-haspopup=\\"dialog\\" onclick=\\"openWatchRiskDetails(\'${x.code}\')\\">七维评分、缺失项与依据</button></article>`).join(\'\')}</div>`;\\n}\\nfunction riskWatchDisplay(watch){\\n if(riskLayout(\'watch\')===\'cards\')return riskWatchCards(watch);\\n const rows=watch.map(x=>({values:{name:x.asset.name,market:x.parentLabel,risk:visibleRiskValue(x),coverage:x.coverage,local:visibleRiskValue(x.local),parent:visibleRiskValue(x.parentRisk),ret20:x.price.ret20,date:x.price.date},cells:[`<a class=\\"risk-watch-asset\\" href=\\"${esc(researchHref(x.code))}\\" aria-label=\\"${esc(x.asset.name)} · 打开个股七维分析\\"><strong>${esc(x.asset.name)}</strong><small class=\\"table-sub\\">${esc(x.code)} · ${esc(x.asset.industry||\'\')}</small></a>`,esc(x.parentLabel),riskBadge(x),num(x.coverage*100,0)+\'%\',riskNumber(x.local),riskNumber(x.parentRisk),`<span class=\\"${cls(x.price.ret20)}\\">${change(x.price.ret20)}</span>`,esc(x.price.date||\'未返回\'),`<button class=\\"risk-detail-link\\" aria-haspopup=\\"dialog\\" onclick=\\"openWatchRiskDetails(\'${x.code}\')\\">七维评分、缺失项与依据</button>`]}));\\n return riskDataTable(\'watch\',\'自选风险表\',[[\'name\',\'自选标的\'],[\'market\',\'市场\'],[\'risk\',\'综合关注分\'],[\'coverage\',\'有效覆盖\'],[\'local\',\'自身分（75%）\'],[\'parent\',\'市场分（25%）\'],[\'ret20\',\'20日表现\'],[\'date\',\'价格日期\'],[null,\'七维依据\']],rows);\\n}\\nfunction externalMarketTable(assets){\\n const rows=assets.map(x=>({values:{name:x.name,price:x.price,change:x.change,ret60:x.returns?.[\'60\']?.value,ret250:x.returns?.[\'250\']?.value,date:x.history_as_of||x.timestamp},cells:[`<strong>${esc(x.name)}</strong><small class=\\"table-sub\\">${esc(x.ticker||x.symbol)}</small>`,`${num(x.price)}<small class=\\"table-sub\\">${esc(x.unit||\'\')}</small>`,`<span class=\\"${cls(x.change)}\\">${change(x.change)}</span>`,externalChange(x,\'60\'),externalChange(x,\'250\'),riskDateCell(x)+`<small class=\\"table-sub\\">${x.history?.length||0}条日线</small>`+pill(R.fresh(x.history_as_of,x.kind===\'crypto\'?2:7)?(x.provisional?\'盘中快照\':\'日频快照\'):\'缺失 / 过期\',R.fresh(x.history_as_of,x.kind===\'crypto\'?2:7)?\'good\':\'warn\'),`<div class=\\"risk-explain\\">${externalRead(x)}</div>`]}));\\n return `<section class=\\"panel\\">${riskDataTable(\'externalMarket\',\'外围标的表\',[[\'name\',\'外围标的\'],[\'price\',\'价格\'],[\'change\',\'最近一日\'],[\'ret60\',\'最近60日收益 / bp\'],[\'ret250\',\'最近250日收益 / bp\'],[\'date\',\'观察日期 / 来源\'],[null,\'解读\']],rows,\'external-returns\')}</section>`;\\n}\\n\\nfunction openWatchRiskDetails(code){\\n const x=riskSnapshot().watch.find(item=>item.code===code);if(!x)return;\\n const dialog=document.getElementById(\'dialog\');if(dialog.open)dialog.close();\\n dialog.dataset.kind=\'risk-details\';dialog.setAttribute(\'aria-label\',x.asset.name+\' · 七维评分、缺失项与依据\');\\n dialog.innerHTML=`<div class=\\"dialog-head\\"><div><h2>${esc(x.asset.name)} · 七维评分</h2><p>${esc(x.code)} · ${esc(x.asset.industry||\'\')} · ${esc(x.parentLabel)}</p></div><button class=\\"icon-button\\" autofocus aria-label=\\"关闭七维评分弹窗\\" onclick=\\"document.getElementById(\'dialog\').close()\\">${icon(\'close\')}</button></div><div class=\\"dialog-body risk-dialog-body\\"><div class=\\"risk-dialog-summary\\"><span>综合关注分</span>${riskBadge(x)}</div>${riskCoverage(x)}<p class=\\"risk-description\\">自身 ${riskNumber(x.local)} ×75% + ${esc(x.parentLabel)}市场 ${riskNumber(x.parentRisk)} ×25%。以下为自身七维分项；缺失证据不会按零风险处理。</p><h3>七维分项与缺失依据</h3>${riskPartsTable(x.local.parts)}<p class=\\"risk-description\\">分数为研究关注程度，不是亏损概率。有效覆盖不足60%时隐藏综合点分；各分项按行内证据日期核对。</p>${provenance(ctx(x.code))}</div><div class=\\"risk-dialog-actions\\"><button class=\\"btn\\" onclick=\\"document.getElementById(\'dialog\').close()\\">关闭</button><button class=\\"btn primary\\" onclick=\\"document.getElementById(\'dialog\').close();setAsset(\'${x.code}\',\'research\')\\">打开七维研究</button></div>`;\\n dialog.showModal();\\n}\\n\\nfunction openExternalRiskDetails(symbol){\\n const x=riskSnapshot().ext.assets.find(item=>item.symbol===symbol);if(!x)return;\\n const dialog=document.getElementById(\'dialog\');if(dialog.open)dialog.close();\\n dialog.dataset.kind=\'risk-details\';dialog.setAttribute(\'aria-label\',x.name+\' · 解读与评分依据\');\\n dialog.innerHTML=`<div class=\\"dialog-head\\"><div><h2>${esc(x.name)} · 解读与评分依据</h2><p>${esc(x.ticker||x.symbol)} · 权重 ${num(x.weight,0)}% · ${esc(x.history_as_of||\'日期缺失\')}</p></div><button class=\\"icon-button\\" autofocus aria-label=\\"关闭解读与评分依据弹窗\\" onclick=\\"document.getElementById(\'dialog\').close()\\">${icon(\'close\')}</button></div><div class=\\"dialog-body risk-dialog-body\\"><div class=\\"risk-dialog-summary\\"><span>资产关注分</span>${riskBadge(x.model)}</div>${riskCoverage(x.model)}<div class=\\"risk-dialog-reading\\">${externalRead(x)}</div><h3>评分分项与缺失依据</h3>${riskPartsTable(x.model.parts)}<p class=\\"risk-description\\">有效覆盖不足60%时隐藏点分。评分为研究关注程度，不是亏损概率；各市场日频日期不同，盘中数据会变化。</p><div class=\\"provenance\\">${riskDateCell(x)}${x.history_url?\' · \'+sourceLink(x.history_url,\'历史日线来源\'):\'\'}${x.symbol===\'SOX\'?\' · \'+sourceLink(\'https://indexes.nasdaq.com/Index/Overview/sox\',\'Nasdaq指数说明\'):x.symbol===\'usSOXX\'?\' · \'+sourceLink(\'https://www.ishares.com/us/products/239705/fund\',\'iShares基金说明\'):\'\'}</div></div><div class=\\"risk-dialog-actions\\"><button class=\\"btn\\" onclick=\\"document.getElementById(\'dialog\').close()\\">关闭</button></div>`;\\n dialog.showModal();\\n}\\n\\nfunction openDomesticRiskDetails(code){\\n if(code!==SHANGHAI_INDEX&&!BENCH_CODES.includes(code))return;\\n const x=riskSnapshot().dom.rows.find(item=>item.code===code);if(!x)return;\\n const a=domesticAsset(code),bars=domesticBars(code),last=bars.at(-1),dialog=document.getElementById(\'dialog\');if(dialog.open)dialog.close();\\n dialog.dataset.kind=\'risk-details\';dialog.setAttribute(\'aria-label\',(a.shortName||a.name)+\' · 评分依据\');\\n const index=code===SHANGHAI_INDEX;\\n dialog.innerHTML=`<div class=\\"dialog-head\\"><div><h2>${esc(a.shortName||a.name)} · 评分依据</h2><p>${esc(code)} · ${esc(a.manager||\'ETF代理\')} · ${esc(last?.date||\'日期缺失\')}${last?.completed===false?\' · 盘中未确认\':\'\'}</p></div><button class=\\"icon-button\\" autofocus aria-label=\\"关闭ETF评分依据弹窗\\" onclick=\\"document.getElementById(\'dialog\').close()\\">${icon(\'close\')}</button></div><div class=\\"dialog-body risk-dialog-body\\"><div class=\\"risk-dialog-summary\\"><span>本地关注分</span>${riskBadge(x.model)}</div>${riskCoverage(x.model)}<p class=\\"risk-description\\">该标的本地权重为 ${num(x.weight,0)}%（上证指数10%，六类ETF各15%）。A股指数风险在本地综合分基础上叠加外围风险（本地70% + 外围30%）；本弹窗展示自身技术评分依据。</p><h3>评分分项与缺失依据</h3>${riskPartsTable(x.model.parts)}<p class=\\"risk-description\\">分数为研究关注程度，不是亏损概率。有效覆盖不足60%时隐藏点分；${index?\'指数点位\':\'ETF价格代理未计分红再投资\'}，盘中末根随刷新变化。</p><div class=\\"provenance\\">${index?esc(data().shanghai_index?.source||\'上证指数行情待刷新\'):sourceLine(code)}</div></div><div class=\\"risk-dialog-actions\\"><button class=\\"btn\\" onclick=\\"document.getElementById(\'dialog\').close()\\">关闭</button></div>`;\\n dialog.showModal();\\n}\\n", "market-cards.js": "\'use strict\';\\n// Shared card anatomy for global assets and the six benchmark ETFs.\\nconst MARKET_CARD_GROUPS = [\\n [\'all\',\'全部\'],[\'macro\',\'美元 / 汇率 / 利率\'],[\'equity\',\'海外股市\'],[\'china\',\'离岸中国\'],[\'cross\',\'贵金属 / 加密\']\\n];\\nfunction marketAssetGroup(symbol){return [\'DXY\',\'CNH\',\'US10Y\'].includes(symbol)?\'macro\':[\'hkHSTECH\',\'A50\'].includes(symbol)?\'china\':[\'GOLD\',\'SILVER\',\'BTC\'].includes(symbol)?\'cross\':\'equity\'}\\nfunction marketMonogram(symbol){return ({DXY:\'DX\',CNH:\'CNH\',US10Y:\'10Y\',DJI:\'DJ\',IXIC:\'IXIC\',N225:\'225\',KOSPI:\'KR\',SOX:\'SOX\',usSOXX:\'SOXX\',usQQQ:\'QQQ\',hkHSTECH:\'HST\',A50:\'A50\',GOLD:\'Au\',SILVER:\'Ag\',BTC:\'₿\',\'510300\':\'300\',\'159338\':\'A500\',\'510500\':\'500\',\'512100\':\'1000\',\'159915\':\'创业\',\'588080\':\'科创\'})[symbol]||symbol}\\nfunction cardPeriod(label,value,{unit=\'%\',start,end,need}={}){\\n const known=E.valid(value),detail=known&&start&&end?`${start} → ${end}`:need?`至少需要${need}条有效日线`:\'历史不足\';\\n return `<div class=\\"market-period ${known?(value>0?\'positive\':value<0?\'negative\':\'flat\'):\'unavailable\'}\\" title=\\"${esc(detail)}\\"><span>${esc(label)}</span><strong>${known?(value>0?\'+\':\'\')+num(value)+(unit===\'bp\'?\' bp\':\'%\'):\'—\'}</strong>${!known?\'<small>历史不足</small>\':\'\'}</div>`;\\n}\\nfunction marketMiniChart(bars,label){\\n const b=(bars||[]).filter(x=>E.valid(x.close)&&x.close>0).slice(-61);\\n if(b.length<2)return `<div class=\\"market-card-chart empty-chart\\"><span>历史日线不足</span></div>`;\\n const lo=Math.min(...b.map(x=>x.close)),hi=Math.max(...b.map(x=>x.close)),up=b.at(-1).close>=b[0].close;\\n const points=b.map((x,i)=>`${(i/(b.length-1)*300).toFixed(2)},${(38-(x.close-lo)/(hi-lo||1)*32).toFixed(2)}`).join(\' \');\\n return `<div class=\\"market-card-chart\\"><svg viewBox=\\"0 0 300 44\\" role=\\"img\\" aria-label=\\"${esc(label)} · 最近${b.length}条日线 ${esc(b[0].date)}至${esc(b.at(-1).date)}\\"><path d=\\"M0 42H300\\" stroke=\\"var(--line)\\" fill=\\"none\\"/><polyline points=\\"${points}\\" fill=\\"none\\" stroke=\\"${up?\'var(--red)\':\'var(--green)\'}\\" stroke-width=\\"1.8\\" stroke-linejoin=\\"round\\" stroke-linecap=\\"round\\"/></svg></div>`;\\n}\\nfunction globalAssetCard(x){\\n const model=x.model||R.technical(x.history,x.kind),context=RISK_CONTEXT[x.symbol],fresh=R.fresh(x.history_as_of,x.kind===\'crypto\'?2:7);\\n return `<article class=\\"market-card global-asset-card\\" data-symbol=\\"${esc(x.symbol)}\\"><header class=\\"market-card-heading\\"><span class=\\"market-monogram ${marketAssetGroup(x.symbol)}\\" aria-hidden=\\"true\\">${esc(marketMonogram(x.symbol))}</span><div class=\\"market-card-identity\\"><h3>${esc(x.name)}</h3><span>${esc(x.ticker||x.symbol)} · ${x.kind===\'yield\'?\'国债收益率\':x.unit===\'点\'?\'指数\':\'资产代理\'}</span></div><div class=\\"market-card-score\\"><strong>${riskNumber(model)}</strong><small>风险 /100</small></div></header><div class=\\"market-card-price\\"><strong>${num(x.price,x.symbol===\'CNH\'?4:2)}</strong><span>${esc(x.unit||\'\')}</span>${E.valid(x.change)?`<span class=\\"market-day ${cls(x.change)}\\">${change(x.change)}<small>最近一日</small></span>`:\'\'}</div>${marketMiniChart(x.history,x.name)}<div class=\\"market-card-periods\\">${cardPeriod(\'5日变化\',x.returns?.[\'5\']?.value,{...x.returns?.[\'5\'],need:6})}${cardPeriod(\'20日变化\',x.returns?.[\'20\']?.value,{...x.returns?.[\'20\'],need:21})}${cardPeriod(\'60日变化\',x.returns?.[\'60\']?.value,{...x.returns?.[\'60\'],need:61})}${cardPeriod(\'250日变化\',x.returns?.[\'250\']?.value,{...x.returns?.[\'250\'],need:251})}</div><p class=\\"market-card-insight\\">${esc(context?.[0]||\'辅助观察海外产业链风险。\')}</p><button class=\\"market-card-evidence\\" aria-haspopup=\\"dialog\\" onclick=\\"openExternalRiskDetails(\'${x.symbol}\')\\">解读与评分依据 ${icon(\'arrow\')}</button><footer class=\\"market-card-footer\\"><span class=\\"market-card-time ${fresh?\'\':\'outdated\'}\\">${esc(x.history_as_of||\'日期缺失\')}${fresh?(x.provisional?\' · 盘中\':\'\'):\' · 缺失或过期\'}</span><span>${x.url?sourceLink(x.url,\'来源\'):\'\'}<span class=\\"market-card-weight\\">权重 ${num(x.weight,0)}%</span></span></footer></article>`;\\n}\\nfunction selectedGlobalAssets(assets){const selected=MARKET_CARD_GROUPS.some(([key])=>key===state.riskGroup)?state.riskGroup:\'all\';return assets.filter(x=>selected===\'all\'||marketAssetGroup(x.symbol)===selected)}\\nfunction globalAssetControls(assets){const selected=MARKET_CARD_GROUPS.some(([key])=>key===state.riskGroup)?state.riskGroup:\'all\';return `<div class=\\"market-card-controls\\" role=\\"group\\" aria-label=\\"外围风险分类\\">${MARKET_CARD_GROUPS.map(([key,label])=>{const count=key===\'all\'?assets.length:assets.filter(x=>marketAssetGroup(x.symbol)===key).length;return `<button class=\\"filter-chip ${key===selected?\'active\':\'\'}\\" aria-pressed=\\"${key===selected}\\" onclick=\\"state.riskGroup=\'${key}\';render()\\">${label}<span>${count}</span></button>`}).join(\'\')}</div>`}\\nfunction globalAssetCards(assets){return globalAssetControls(assets)+`<div class=\\"market-card-grid global-card-grid\\">${selectedGlobalAssets(assets).map(globalAssetCard).join(\'\')}</div>`}\\n\\nfunction openBenchmark(code){state.market=\'bench\';setAsset(code,\'market\')}\\nfunction benchmarkCard(code,model,selected,weight){\\n const index=code===SHANGHAI_INDEX,a=domesticAsset(code),bars=domesticBars(code),m=E.metrics(bars),last=bars.at(-1),r=index?data().shanghai_index:obs(code),hasRisk=!!model;\\n const periods=(hasRisk?DOMESTIC_RETURN_DAYS:[20,60]).map(days=>cardPeriod(days+\'日涨跌\',m?.[\'ret\'+days],{need:days+1,start:bars.at(-1-days)?.date,end:last?.date})).join(\'\');\\n const title=index?\'上证指数\':`<button onclick=\\"openBenchmark(\'${code}\')\\">${esc(a.shortName||a.name)}</button>`;\\n return `<article class=\\"market-card benchmark-card ${selected===code?\'selected\':\'\'}\\" data-code=\\"${code}\\"><header class=\\"market-card-heading\\"><span class=\\"market-monogram benchmark\\" aria-hidden=\\"true\\">${index?\'上证\':marketMonogram(code)}</span><div class=\\"market-card-identity\\"><h3>${title}</h3><span>${code} · ${esc(a.manager||\'ETF代理\')}</span></div>${hasRisk?`<div class=\\"market-card-score\\"><strong>${riskNumber(model)}</strong><small>风险 /100</small></div>`:`<span class=\\"market-card-trend\\">${pill(trend(m).text,trend(m).type)}</span>`}</header><div class=\\"market-card-price\\"><strong>${num(m?.price,3)}</strong><span>${index?\'点\':\'元 / 份\'}</span><span class=\\"market-day ${cls(m?.change)}\\">${change(m?.change)}<small>最近一日</small></span></div>${marketMiniChart(bars,a.shortName||a.name)}<div class=\\"market-card-periods\\">${periods}</div><div class=\\"market-card-context\\"><span>20日年化波动 <b>${change(m?.vol20)}</b></span><span>${hasRisk?\'本地权重 \'+num(weight,0)+\'%\':esc(a.industry||\'指数观察代理\')}</span></div><footer class=\\"market-card-footer\\"><span>${esc(last?.date||\'日期缺失\')}${last?.completed===false?\' · 盘中\':r?\' · 收盘\':\'\'}</span><button class=\\"market-card-link\\" onclick=\\"${index?`openDomesticRiskDetails(\'${code}\')`:`setAsset(\'${code}\',\'backtest\')`}\\">${index?\'评分依据\':\'查看K线\'} ${icon(\'arrow\')}</button></footer></article>`;\\n}\\nfunction marketBenchmarkCodes(){return [SHANGHAI_INDEX,...BENCH_CODES]}\\nfunction benchmarkCards(selected=null,riskRows=null){return `<div class=\\"market-card-grid benchmark-card-grid\\">${(riskRows||marketBenchmarkCodes().map(code=>({code}))).map(row=>benchmarkCard(row.code,row.model,selected,row.weight)).join(\'\')}</div>`}\\n\\n// Market layouts are independent of the risk overview; both ETF groups share one view.\\nfunction marketLayout(){return state.marketLayout===\'table\'?\'table\':\'cards\'}\\nfunction marketLayoutControl(){return `<div class=\\"risk-view-switch\\" role=\\"group\\" aria-label=\\"六ETF与行业展示方式\\">${[[\'cards\',\'卡片\'],[\'table\',\'表格\']].map(([value,label])=>`<button data-market-view=\\"${value}\\" aria-pressed=\\"${marketLayout()===value}\\" onclick=\\"setMarketLayout(\'${value}\')\\">${icon(value===\'cards\'?\'nodes\':\'settings\')}${label}</button>`).join(\'\')}</div>`}\\nfunction setMarketLayout(layout){\\n if(![\'cards\',\'table\'].includes(layout))return;\\n const top=document.getElementById(\'market-bench-view\')?.getBoundingClientRect().top;\\n state.marketLayout=layout;render();\\n const section=document.getElementById(\'market-bench-view\');if(section&&Number.isFinite(top))window.scrollBy(0,section.getBoundingClientRect().top-top);\\n document.querySelector(`[data-market-view=\\"${layout}\\"]`)?.focus({preventScroll:true});\\n}\\nfunction marketTrendRank(metrics){return metrics?.ma60?({warn:0,neutral:1,good:2})[trend(metrics).type]??null:null}\\nfunction marketBenchDisplay(selected){return `<section id=\\"market-bench-view\\" class=\\"panel market-bench-view\\"><div class=\\"panel-head\\"><h2>上证指数与六类ETF · 市场观察</h2>${marketLayoutControl()}</div>${marketLayout()===\'cards\'?benchmarkCards(selected):marketBenchmarkTable()}</section>`}\\nfunction marketBenchmarkTable(){\\n const rows=marketBenchmarkCodes().map(code=>{const index=code===SHANGHAI_INDEX,a=domesticAsset(code),bars=domesticBars(code),m=E.metrics(bars),last=bars.at(-1),t=trend(m);return {values:{name:a.shortName||a.name,price:m?.price,change:m?.change,...Object.fromEntries(DOMESTIC_RETURN_DAYS.map(n=>[\'ret\'+n,m?.[\'ret\'+n]])),volatility:m?.vol20,trend:marketTrendRank(m),date:last?.date},cells:[index?`<strong>${esc(a.name)}</strong><small class=\\"table-sub\\">SH.000001 · 上海证券交易所</small>`:`<button class=\\"stock-link\\" onclick=\\"openBenchmark(\'${code}\')\\">${esc(a.shortName||a.name)}</button><small class=\\"table-sub\\">${esc(code)} · ${esc(a.manager||\'ETF代理\')}</small>`,num(m?.price,3),`<span class=\\"${cls(m?.change)}\\">${change(m?.change)}</span>`,...DOMESTIC_RETURN_DAYS.map(n=>`<span class=\\"${cls(m?.[\'ret\'+n])}\\">${change(m?.[\'ret\'+n])}</span>`),change(m?.vol20),pill(t.text,t.type),esc(last?.date||\'未返回\')+(last?.completed===false?\' · 盘中\':\'\'),index?`<button class=\\"risk-detail-link\\" onclick=\\"openDomesticRiskDetails(\'${code}\')\\">评分依据</button>`:button(\'查看K线\',`setAsset(\'${code}\',\'backtest\')`)]}});\\n return riskDataTable(\'marketBench\',\'上证指数与六ETF市场观察表\',[[\'name\',\'指数 / ETF\'],[\'price\',\'点位 / 价格\'],[\'change\',\'日涨跌\'],...DOMESTIC_RETURN_DAYS.map(n=>[\'ret\'+n,n+\'日涨跌\']),[\'volatility\',\'20日年化波动\'],[\'trend\',\'趋势\',\'升序：偏弱、分歧、偏强；样本不足置后\'],[\'date\',\'数据日期\'],[null,\'研究\']],rows);\\n}\\nfunction marketSectorRead(s,m){return `20日涨跌${change(m?.ret20)}，距60日最高收盘${change(m?.drawdown)}，最新价${num(m?.price,3)}${m?.ma60?(m.price<m.ma60?\'低于\':\'高于\')+\'MA60\':\'；MA60样本不足\'}。${s.code===\'512480\'?\'与长鑫科技/中芯国际的经营、资本开支和折旧交叉观察。\':\'与光迅科技/长飞光纤的订单、盈利与现金流交叉观察。\'}`}\\nfunction marketSectorsDisplay(sectors){\\n const body=marketLayout()===\'cards\'?`<div class=\\"panel-body\\">${sectors.map(s=>{const m=E.metrics(s.bars);return finding(esc(s.name),marketSectorRead(s,m),\'该ETF为行业交易代理；覆盖与自选公司业务并不完全一致。\',m?.ret20<0?\'warn\':\'neutral\')}).join(\'\')||\'<p class=\\"muted small\\">行业代理接口未返回，不以股票涨跌拼造行业指数。</p>\'}</div>`:marketSectorTable(sectors);\\n return panel(\'科技与半导体行业代理\',body,\'\',\'market-sector-panel\');\\n}\\nfunction marketSectorTable(sectors){\\n const rows=sectors.map(s=>{const m=E.metrics(s.bars),last=s.bars?.at(-1),t=trend(m);return {values:{name:s.name,price:m?.price,change:m?.change,ret20:m?.ret20,ret60:m?.ret60,drawdown:m?.drawdown,trend:marketTrendRank(m),date:last?.date},cells:[`<strong>${esc(s.name)}</strong><small class=\\"table-sub\\">${esc(s.code)}</small>`,num(m?.price,3),`<span class=\\"${cls(m?.change)}\\">${change(m?.change)}</span>`,`<span class=\\"${cls(m?.ret20)}\\">${change(m?.ret20)}</span>`,`<span class=\\"${cls(m?.ret60)}\\">${change(m?.ret60)}</span>`,change(m?.drawdown),pill(t.text,t.type),esc(last?.date||\'未返回\')+(last?.completed===false?\' · 盘中\':\'\'),`<div class=\\"risk-explain\\">${marketSectorRead(s,m)}<p class=\\"muted\\">该ETF为行业交易代理，不能替代公司经营证据。</p></div>`]}});\\n return riskDataTable(\'marketSector\',\'科技与半导体行业代理表\',[[\'name\',\'行业代理\'],[\'price\',\'价格（元）\'],[\'change\',\'日涨跌\'],[\'ret20\',\'20日涨跌\'],[\'ret60\',\'60日涨跌\'],[\'drawdown\',\'60日高点回撤\'],[\'trend\',\'趋势\',\'升序：偏弱、分歧、偏强；样本不足置后\'],[\'date\',\'数据日期\'],[null,\'产业核对\']],rows);\\n}\\n", "market-cards.css": "/* Compact market cards: title + symbol, large value, paired metrics, quiet provenance. */\\n:root{--market-card-radius:14px;--market-card-shadow:0 1px 3px #1b294306;--market-positive-bg:#fff0ee;--market-negative-bg:#eaf6f1;--market-card-blue:#315cf5}\\nhtml[data-theme=\\"polymarket\\"]{--market-positive-bg:#432c36;--market-negative-bg:#203c39;--market-card-shadow:none;--market-card-blue:#82adff}\\n.market-card-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;align-items:start}.global-card-grid{padding:0 20px 22px}.benchmark-card-grid{padding:0 20px 22px}.etf-grid+.panel{margin-top:18px}.market-card-grid+.panel{margin-top:20px}.market-card{min-width:0;border:1px solid var(--line);border-radius:var(--market-card-radius);padding:16px 16px 0;background:var(--surface);box-shadow:var(--market-card-shadow);transition:border-color .16s,box-shadow .16s}.market-card:hover{border-color:#b6c4db;box-shadow:0 3px 12px #1b29430a}.market-card.selected{border-color:var(--market-card-blue);box-shadow:0 0 0 1px var(--market-card-blue)}.market-card-heading{display:flex;align-items:flex-start;gap:10px;min-height:48px}.market-monogram{width:36px;height:36px;flex-shrink:0;display:flex;align-items:center;justify-content:center;border-radius:9px;font-size:10px;font-weight:800;letter-spacing:-.2px;color:#3556a7;background:#edf2fd}.market-monogram.cross{color:#9e6a13;background:#fff3da}.market-monogram.china{color:#ac514a;background:#fcece9}.market-monogram.macro{color:#3d766b;background:#eaf5f0}.market-monogram.benchmark{color:#3556a7;background:#edf2fd}.market-card-identity{flex:1;min-width:0;padding-top:1px}.market-card-identity h3{font-size:13px;font-weight:650;line-height:1.55;letter-spacing:-.1px;margin:0;color:var(--text);overflow-wrap:anywhere}.market-card-identity h3 button{border:0;padding:0;background:none;color:inherit;font:inherit;line-height:inherit;text-align:left;cursor:pointer}.market-card-identity h3 button:hover{color:var(--market-card-blue)}.market-card-identity>span{font-size:10px;line-height:1.6;color:var(--muted);display:block;margin-top:2px}.market-card-score{display:flex;flex-direction:column;align-items:flex-end;flex-shrink:0;gap:2px;min-width:42px}.market-card-score>strong{font-size:24px;font-weight:650;line-height:1.1;letter-spacing:-.6px}.market-card-score small{font-size:9px;color:var(--muted);white-space:nowrap}.market-card-price{display:flex;gap:6px;align-items:baseline;margin-top:15px;min-height:32px}.market-card-price>strong{font-size:21px;letter-spacing:-.55px;line-height:1.4;font-weight:650;white-space:nowrap}.market-card-price>span:not(.market-day){color:var(--muted);font-size:10px}.market-card-price .market-day{display:flex;flex-direction:column;align-items:flex-end;margin-left:auto;line-height:1.6;font-size:12px;font-weight:600;white-space:nowrap}.market-day>small{color:var(--muted);font-size:9px;font-weight:400}.market-card-chart{height:48px;margin:6px 0 9px}.market-card-chart svg{width:100%;height:44px;display:block}.market-card-chart.empty-chart{display:flex;align-items:center;justify-content:center;color:var(--muted);font-size:10px}.market-card-periods{display:grid;grid-template-columns:1fr 1fr;gap:8px}.market-period{display:flex;justify-content:space-between;align-items:center;gap:6px;border-radius:6px;padding:10px 9px;background:var(--surface-alt);min-width:0;flex-wrap:wrap}.market-period>span{font-size:10px;white-space:nowrap}.market-period>strong{font-size:13px;line-height:1.35;letter-spacing:-.2px;white-space:nowrap}.market-period.positive{color:var(--red);background:var(--market-positive-bg)}.market-period.negative{color:var(--green);background:var(--market-negative-bg)}.market-period.flat,.market-period.unavailable{color:var(--muted)}.market-period>small{font-size:9px}.market-card-insight{font-size:11px;line-height:1.85;color:var(--muted);margin:13px 0 7px;display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden;min-height:41px}.market-card-details{font-size:11px;line-height:1.85;margin-bottom:2px}.market-card-details>summary{display:flex;align-items:center;justify-content:space-between;cursor:pointer;color:var(--market-card-blue);font-weight:500;padding:7px 0;list-style:none}.market-card-details>summary::-webkit-details-marker{display:none}.market-card-details>summary .icon{width:12px;height:12px;transition:transform .15s}.market-card-details[open]>summary .icon{transform:rotate(90deg)}.market-card-detail-body{padding:8px 0 12px;color:var(--muted);border-top:1px solid var(--line)}.market-card-detail-body p{margin:0 0 8px}.market-card-detail-body .table-wrap{margin:10px -6px}.market-card-detail-body td,.market-card-detail-body th{font-size:10px;padding:8px;white-space:normal}.market-card-coverage{margin-top:13px;font-size:10px}.market-card-footer{border-top:1px solid var(--line);margin-top:8px;padding:11px 0;display:flex;flex-direction:row;justify-content:space-between;align-items:center;gap:8px;min-height:38px;color:var(--muted);font-size:10px}.market-card-footer>span:last-child{display:flex;align-items:center;gap:9px}.market-card-footer a{color:var(--muted)}.market-card-footer a:hover{color:var(--market-card-blue)}.market-card-weight{border-left:1px solid var(--line);padding-left:9px;white-space:nowrap}.market-card-time.outdated{color:var(--orange)}.market-card-context{display:flex;justify-content:space-between;align-items:center;gap:8px;margin:13px 0;color:var(--muted);font-size:10px}.market-card-context b{font-weight:500;color:var(--text)}.market-card-link{border:0;background:none;padding:0;display:inline-flex;align-items:center;gap:4px;color:var(--market-card-blue);font-family:inherit;font-size:10px;font-weight:500;line-height:1.5;cursor:pointer;white-space:nowrap}.market-card-link .icon{width:12px;height:12px}.market-card-trend .pill{font-size:9px;padding:3px 5px;white-space:nowrap}.market-card-controls{display:flex;align-items:center;gap:7px;flex-wrap:wrap;padding:0 20px 17px}.market-card-controls .filter-chip{font-size:11px;border-radius:8px;padding:7px 11px;border:1px solid transparent;background:var(--surface-alt);color:var(--muted)}.market-card-controls .filter-chip.active{background:var(--teal-soft);color:var(--teal);border-color:transparent}.market-card-controls .filter-chip>span{font-size:10px;margin-left:6px;opacity:.75}.watch-period-note{font-size:11px;line-height:1.9;color:var(--muted);padding:12px 18px;border-top:1px solid var(--line)}.watch-table{min-width:1160px}.watch-performance{min-width:100px}.watch-performance .table-sub{font-size:9px;line-height:1.6}\\nhtml[data-theme=\\"polymarket\\"] .market-monogram,html[data-theme=\\"polymarket\\"] .market-monogram.benchmark{background:#2d4162;color:#b2ccff}html[data-theme=\\"polymarket\\"] .market-monogram.macro{background:#27423e;color:#91d6c5}html[data-theme=\\"polymarket\\"] .market-monogram.china{background:#4a343c;color:#f2afa5}html[data-theme=\\"polymarket\\"] .market-monogram.cross{background:#493e2d;color:#f1d59b}html[data-theme=\\"polymarket\\"] .market-card:hover{border-color:#5c7695;box-shadow:none}\\n@media(min-width:1500px){.global-card-grid{grid-template-columns:repeat(4,minmax(0,1fr))}}\\n@media(max-width:1200px){.market-card-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}\\n@media(max-width:720px){.market-card-grid{grid-template-columns:1fr;gap:12px}.global-card-grid,.benchmark-card-grid{padding-left:14px;padding-right:14px}.market-card-controls{padding-left:14px;padding-right:14px}.market-card{padding:16px 16px 0}.market-card-identity h3{font-size:14px}.market-card-score strong{font-size:25px}.market-card-price strong{font-size:23px}.market-period>strong{font-size:14px}}\\n@media(prefers-reduced-motion:reduce){.market-card,.market-card-details>summary .icon{transition:none}}\\n.market-bench-view{margin-bottom:24px}.market-bench-view>.panel-head{margin-bottom:20px;gap:12px}.market-sector-panel{margin-top:24px}.market-analysis-page .research-pool-panel{margin-top:32px}.market-analysis-page .market-bench-view+.panel{margin-top:24px}\\n@media(max-width:720px){.market-analysis-page .research-pool-panel{margin-top:28px}.market-bench-view>.panel-head{align-items:center;flex-wrap:wrap}}\\n\\n.market-card-evidence{display:flex;align-items:center;justify-content:space-between;width:100%;padding:7px 0;margin-bottom:2px;font-size:11px;line-height:1.85;color:var(--market-card-blue);text-align:left}.market-card-evidence svg{width:12px;height:12px}.market-card-evidence:hover{text-decoration:underline}.market-card-evidence:focus-visible{outline:2px solid var(--teal);outline-offset:2px;border-radius:4px}\\n", "watchlist-manager.js": "\'use strict\';\\nconst OPTION_UNDERLYING_CODES=[\'510050\',\'510300\',\'159919\',\'510500\',\'588000\',\'588080\',\'159901\',\'159915\',\'159922\'];\\nconst WATCH_MARKET_NAMES={CN:\'A股\',HK:\'港股\',US:\'美股\'};\\nconst originalCatalog=new Map(CATALOG.map(a=>[a.code,{...a,market:a.market||\'CN\',currency:a.currency||\'CNY\',symbol:a.symbol||a.code}]));\\nlet watchSearch={sequence:0,query:\'\',market:\'ALL\',results:[],loading:false,error:\'\',timer:null,controller:null,busy:false};\\nfunction syncWatchCatalog(items){\\n const normalized=E.validateCatalog(items),previous=new Map(CATALOG.map(a=>[a.code,a]));\\n const next=normalized.map(m=>{const old=originalCatalog.get(m.code)||previous.get(m.code)||{};return {...old,...m,industry:old.industry||WATCH_MARKET_NAMES[m.market]+(m.type===\'etf\'?\'ETF\':\'股票\'),topic:old.topic||\'跨市场证券研究\',questions:old.questions||[\'价格趋势与本地市场是否同步？\',\'财报的报告期、披露时间与币种是否一致？\',\'交易单位、费用、流动性与公司行动有哪些限制？\']}});\\n CATALOG.splice(0,CATALOG.length,...next);WATCH_CODES.splice(0,WATCH_CODES.length,...next.filter(a=>a.watch).map(a=>a.code));\\n if(!CATALOG.some(a=>a.code===state.code&&(a.watch||a.benchmark))){state.code=WATCH_CODES[0]||BENCH_CODES[0];state.dimension=0;bt.lot=(byCode(state.code)?.market||\'CN\')===\'CN\'?100:1;}\\n}\\nfunction watchRevision(){return localSnapshot?.watchlist_revision??0}\\nfunction watchJob(code){return localStatus?.asset_jobs?.[code]||{}}\\nfunction watchJobText(code){const job=watchJob(code);return job.status===\'loading\'?`<div class=\\"table-sub watch-job loading\\" role=\\"status\\">${esc(job.stage||\'更新中\')}</div>`:job.status===\'error\'?`<div class=\\"table-sub watch-job error\\" title=\\"${esc(job.error)}\\">更新失败${series(code).length?\' · 保留旧快照\':\'\'}</div>`:!series(code).length?\'<div class=\\"table-sub muted\\">等待行情</div>\':\'\'}\\nfunction watchManagementCell(a){const enabled=hasLocalServer&&mode===\'local\';return `<td class=\\"watch-manage\\"><button class=\\"text-button\\" aria-label=\\"刷新${esc(a.name)}数据\\" onclick=\\"refreshWatchAsset(\'${a.code}\')\\" ${!enabled||watchJob(a.code).status===\'loading\'?\'disabled\':\'\'}>刷新</button><button class=\\"text-button danger\\" aria-label=\\"删除${esc(a.name)}自选\\" onclick=\\"requestRemoveWatch(\'${a.code}\')\\" ${!enabled?\'disabled\':\'\'}>删除</button></td>`}\\nasync function watchRequest(path,payload){const r=await fetch(path,{method:\'POST\',headers:{\'Content-Type\':\'application/json\',\'X-RiskLens-Token\':window.RISKLENS_TOKEN},body:JSON.stringify(payload)});const value=await r.json();if(!r.ok){if(r.status===409)await connectLocal();throw Error(value.error||\'操作失败\')}return value}\\nfunction openWatchSearch(){\\n if(!hasLocalServer||mode!==\'local\')return toast(\'请在本地真实行情模式管理自选\');\\n clearTimeout(watchSearch.timer);watchSearch.controller?.abort();watchSearch={...watchSearch,query:\'\',results:[],error:\'\',loading:false,sequence:watchSearch.sequence+1};\\n const dialog=$(\'#dialog\');dialog.dataset.kind=\'watch-search\';dialog.setAttribute(\'aria-label\',\'添加自选股\');dialog.innerHTML=`<div class=\\"dialog-head watch-dialog-heading\\"><div><h2>添加自选股</h2><p>A股、港股与美股按独立证券代码管理</p></div><button class=\\"icon-button\\" aria-label=\\"关闭添加自选\\" onclick=\\"document.getElementById(\'dialog\').close()\\">${icon(\'close\')}</button></div><div class=\\"dialog-body watch-dialog-body\\"><div class=\\"watch-search-form\\"><label>搜索市场<select id=\\"watch-search-market\\" aria-label=\\"搜索市场\\" onchange=\\"queueWatchSearch()\\"><option value=\\"ALL\\">全部市场</option><option value=\\"CN\\">A股</option><option value=\\"HK\\">港股</option><option value=\\"US\\">美股</option></select></label><label>名称或代码<input id=\\"watch-search-query\\" aria-label=\\"搜索证券名称或代码\\" placeholder=\\"光迅 / 00700 / NVDA\\" maxlength=\\"50\\" autocomplete=\\"off\\" oninput=\\"queueWatchSearch()\\"></label></div><div id=\\"watch-search-results\\" class=\\"watch-search-results\\" aria-live=\\"polite\\"><p class=\\"muted\\">输入名称、拼音或证券代码搜索。</p></div><p class=\\"watch-dialog-note\\">添加后自动获取日线和可用研究数据，并联动风险、七维分析与回测。海外回测采用交易币种；缺失的财务、资金与公告不会补造。</p></div>`;\\n dialog.showModal();$(\'#watch-search-query\').focus();\\n}\\nfunction queueWatchSearch(){clearTimeout(watchSearch.timer);watchSearch.controller?.abort();const query=$(\'#watch-search-query\')?.value.trim()||\'\',market=$(\'#watch-search-market\')?.value||\'ALL\';watchSearch.query=query;watchSearch.market=market;watchSearch.sequence++;if(!query){watchSearch.results=[];watchSearch.error=\'\';watchSearch.loading=false;renderWatchSearch();return}watchSearch.loading=true;watchSearch.error=\'\';renderWatchSearch();watchSearch.timer=setTimeout(searchWatchAssets,300)}\\nasync function searchWatchAssets(){const sequence=watchSearch.sequence,controller=new AbortController();watchSearch.controller=controller;try{const r=await fetch(\'/api/search?\'+new URLSearchParams({q:watchSearch.query,market:watchSearch.market}),{signal:controller.signal,cache:\'no-store\'}),value=await r.json();if(!r.ok)throw Error(value.error||\'证券搜索失败\');if(sequence!==watchSearch.sequence)return;watchSearch.results=E.validateCatalog((value.results||[]).map(x=>({...x,watch:false})));watchSearch.loading=false;watchSearch.error=\'\'}catch(e){if(e.name===\'AbortError\'||sequence!==watchSearch.sequence)return;watchSearch.loading=false;watchSearch.error=e.message}renderWatchSearch()}\\nfunction renderWatchSearch(){const root=$(\'#watch-search-results\');if(!root||!$(\'#dialog\').open||$(\'#dialog\').dataset.kind!==\'watch-search\')return;if(watchSearch.loading){root.innerHTML=\'<p class=\\"muted\\" role=\\"status\\">正在搜索证券…</p>\';return}if(watchSearch.error){root.innerHTML=`<p class=\\"watch-search-error\\" role=\\"alert\\">${esc(watchSearch.error)}</p>`;return}root.innerHTML=watchSearch.results.map(a=>`<article class=\\"watch-search-result\\"><div><strong>${esc(a.name)}</strong><small>${WATCH_MARKET_NAMES[a.market]} · ${esc(a.symbol)} · ${a.type===\'etf\'?\'ETF\':\'股票\'} · ${esc(a.currency)}</small></div><button class=\\"btn small ${WATCH_CODES.includes(a.code)?\'\':\'primary\'}\\" onclick=\\"addWatchCandidate(\'${a.code}\')\\" ${WATCH_CODES.includes(a.code)||watchSearch.busy?\'disabled\':\'\'}>${WATCH_CODES.includes(a.code)?\'已在自选\':\'添加\'}</button></article>`).join(\'\')||`<p class=\\"muted\\">${watchSearch.query?\'搜索源未返回匹配的股票/ETF，可尝试准确代码或切换市场。\':\'输入名称、拼音或证券代码搜索。\'}</p>`}\\nasync function addWatchCandidate(code){const a=watchSearch.results.find(x=>x.code===code);if(!a||watchSearch.busy)return;watchSearch.busy=true;renderWatchSearch();try{await watchRequest(\'/api/watchlist/add\',{market:a.market,symbol:a.symbol,expected_revision:watchRevision()});await connectLocal();toast(\'已添加\'+a.name+\'，正在更新行情及研究数据\')}catch(e){toast(\'添加失败：\'+e.message)}finally{watchSearch.busy=false;renderWatchSearch()}}\\nasync function refreshWatchAsset(code){if(!hasLocalServer||mode!==\'local\')return toast(\'请在本地行情模式刷新\');try{await watchRequest(\'/api/watchlist/refresh\',{code});await connectLocal();toast(\'正在重新获取该标的数据\')}catch(e){toast(\'刷新失败：\'+e.message)}}\\nfunction requestRemoveWatch(code){const a=byCode(code);if(!a?.watch)return;const revision=watchRevision(),dialog=$(\'#dialog\');dialog.dataset.kind=\'watch-remove\';dialog.setAttribute(\'aria-label\',\'删除自选股\');dialog.innerHTML=`<div class=\\"dialog-head\\"><h2>删除这只自选股？</h2><button class=\\"icon-button\\" aria-label=\\"关闭删除自选\\" onclick=\\"document.getElementById(\'dialog\').close()\\">${icon(\'close\')}</button></div><div class=\\"dialog-body watch-dialog-body\\"><div class=\\"deletion-detail\\"><strong>${esc(a.name)}</strong><p>${WATCH_MARKET_NAMES[a.market||\'CN\']} · ${esc(a.symbol||a.code)}</p></div><p class=\\"small muted\\">仅移出自选，已保存的研究记录保留。${a.benchmark?\'该ETF仍在六ETF观察池中，继续更新市场数据。\':\'之后可通过搜索重新添加。\'}</p><div class=\\"dialog-actions\\"><button class=\\"btn\\" onclick=\\"document.getElementById(\'dialog\').close()\\">取消</button><button id=\\"confirm-watch-remove\\" class=\\"btn danger-solid\\" onclick=\\"confirmRemoveWatch(\'${code}\',${revision})\\">删除自选</button></div></div>`;dialog.showModal()}\\nasync function confirmRemoveWatch(code,revision){const control=$(\'#confirm-watch-remove\');if(control)control.disabled=true;try{await watchRequest(\'/api/watchlist/remove\',{code,expected_revision:revision});$(\'#dialog\').close();await connectLocal();toast(\'已从自选移除，可通过搜索重新添加\')}catch(e){if(control)control.disabled=false;toast(\'删除失败：\'+e.message)}}\\nfunction watchMarketOf(asset){\\n if(asset.market)return asset.market;\\n return /^(US|HK)\\\\./.exec(asset.code)?.[1]||\'CN\';\\n}\\nfunction watchMatchesCategory(asset,category){\\n return category===\'options\'?watchMarketOf(asset)===\'CN\'&&asset.type===\'etf\'&&OPTION_UNDERLYING_CODES.includes(asset.code):category===\'all\'||asset.type===category||watchMarketOf(asset)===category;\\n}\\nfunction managedFilteredStocks(){\\n const category=state.filter||\'all\';\\n const query=state.query?.toLowerCase();\\n const rows=WATCH_CODES.map(byCode).filter(a=>a&&watchMatchesCategory(a,category)&&(!query||\\n  [a.name,a.code,a.symbol,a.industry,a.verified_name].filter(Boolean).some(value=>value.toLowerCase().includes(query))));\\n return category===\'options\'?rows.sort((a,b)=>OPTION_UNDERLYING_CODES.indexOf(a.code)-OPTION_UNDERLYING_CODES.indexOf(b.code)):rows;\\n}\\nfunction managedWatchlist(){\\n const stocks=WATCH_CODES.map(byCode).filter(Boolean),category=state.filter||\'all\';\\n const canManage=hasLocalServer&&mode===\'local\';\\n const categories=[[\'all\',\'全部\'],...Object.entries(WATCH_MARKET_NAMES),[\'stock\',\'股票\'],[\'etf\',\'ETF\'],[\'options\',\'期权标的\']];\\n const tabs=categories.map(([id,label])=>{\\n  const count=stocks.filter(asset=>watchMatchesCategory(asset,id)).length;\\n  return `<button type=\\"button\\" class=\\"filter-chip ${category===id?\'active\':\'\'}\\" aria-pressed=\\"${category===id}\\" onclick=\\"state.filter=\'${id}\';render()\\">${label} ${count}</button>`;\\n }).join(\'\');\\n return title(\'我的自选\',\'按上市市场查看股票与 ETF，新增后自动联动研究和回测。\',\\n  `<button class=\\"btn primary\\" onclick=\\"openWatchSearch()\\" ${canManage?\'\':\'disabled\'}>${icon(\'plus\')}添加自选股</button>`+button(\'比较A股因子\',\\"go(\'factors\')\\",false,\'settings\'))+\\n  `<div class=\\"toolbar\\"><div class=\\"filter-tabs watch-category-tabs\\" role=\\"group\\" aria-label=\\"自选分类\\">${tabs}</div>\\n   <div class=\\"watch-filter-tools\\"><input placeholder=\\"名称 / 代码 / 行业\\" aria-label=\\"筛选自选\\" value=\\"${esc(state.query)}\\" oninput=\\"state.query=this.value;document.getElementById(\'watch-rows\').innerHTML=watchTable(filteredStocks())\\"></div>\\n  </div>\\n  ${!canManage?notice(\'运行本地单文件服务并切换真实行情模式后，可搜索、添加和删除自选股。\'):\'\'}\\n  ${localStatus?.cache_warning?notice(\'自选持久化状态：\'+esc(localStatus.cache_warning),\'warn\'):\'\'}\\n  <section class=\\"panel\\"><div id=\\"watch-rows\\">${watchTable(filteredStocks())}</div></section>\\n  <p class=\\"watch-market-note\\">5 / 20 / 60 / 220日均为各标的有效日频间隔，按交易币种计算，不是人民币组合收益。港美股不套A股六ETF过滤；海外研究成交单位为1股，港股真实每手数量、碎股撮合与完整税费尚未建模。年度财务与A股累计季度披露分开标注。</p>`;\\n}\\nwindow.watchlist=managedWatchlist;window.filteredStocks=managedFilteredStocks;\\nif(uploaded?.catalog)syncWatchCatalog(uploaded.catalog);\\ndocument.getElementById(\'dialog\').addEventListener(\'close\',()=>{if(document.getElementById(\'dialog\').dataset.kind===\'watch-search\'){watchSearch.controller?.abort();clearTimeout(watchSearch.timer);watchSearch.sequence++}});\\n\\nconst WATCH_SORT_KEYS=new Set([\'name\',\'industry\',\'price\',\'change\',\'ret5\',\'ret20\',\'ret60\',\'ret220\',\'trend\',\'signal\',\'samples\',\'asOf\',\'flow1\',\'flow3\',\'flow5\',\'flow10\',\'flow20\',\'flow60\']);\\nfunction watchSortValue(a,key){\\n if([\'flow1\',\'flow3\',\'flow5\',\'flow10\',\'flow20\',\'flow60\'].includes(key))return watchFlowSnapshot(a).values[key];\\n if(key===\'name\')return a.name||null;\\n if(key===\'industry\')return [a.industry,a.type===\'etf\'?\'ETF\':\'股票\'].filter(Boolean).join(\' \');\\n const bars=series(a.code);\\n if(key===\'samples\')return bars.length;\\n if(key===\'asOf\')return obs(a.code)?.as_of||null;\\n if(key===\'signal\')return latestSignal(a.code)?.date||null;\\n const m=E.metrics(bars);\\n if(key===\'trend\')return ({\'趋势偏弱\':0,\'趋势分歧\':1,\'趋势偏强\':2})[trend(m).text]??null;\\n return m?.[key]??null;\\n}\\nfunction sortWatchRows(list,sort=state.watchSort,valueOf=watchSortValue){\\n if(!sort||!WATCH_SORT_KEYS.has(sort.key)||![\'asc\',\'desc\'].includes(sort.direction))return list.slice();\\n const missing=v=>v===null||v===undefined||typeof v===\'number\'&&!Number.isFinite(v)||v===\'\';\\n const sign=sort.direction===\'asc\'?1:-1;\\n return list.map((asset,index)=>({asset,index,value:valueOf(asset,sort.key)})).sort((a,b)=>{\\n  const am=missing(a.value),bm=missing(b.value);\\n  if(am||bm)return am===bm?a.index-b.index:am?1:-1;\\n  const order=typeof a.value===\'number\'&&typeof b.value===\'number\'?a.value-b.value:String(a.value).localeCompare(String(b.value),\'zh-CN\',{numeric:true,sensitivity:\'base\'});\\n  return order*sign||a.index-b.index;\\n }).map(row=>row.asset);\\n}\\nfunction watchSortButton(key,label,hint=\'\'){\\n const active=state.watchSort?.key===key,direction=active?state.watchSort.direction:null,next=direction===\'asc\'?\'降序\':direction===\'desc\'?\'恢复默认排序\':\'升序\';\\n return `<button class=\\"watch-sort-button ${active?\'active\':\'\'}\\" data-watch-sort=\\"${key}\\" onclick=\\"toggleWatchSort(\'${key}\')\\" aria-label=\\"${esc(label)}，点击${next}\\" title=\\"${esc(hint||label)}；点击${next}\\">${esc(label)}<span aria-hidden=\\"true\\">${direction===\'asc\'?\'↑\':direction===\'desc\'?\'↓\':\'↕\'}</span></button>`;\\n}\\nfunction watchSortHeader(key,label,hint=\'\'){\\n const active=state.watchSort?.key===key||key===\'samples\'&&state.watchSort?.key===\'asOf\';\\n const order=active?(state.watchSort.direction===\'asc\'?\'ascending\':\'descending\'):\'none\';\\n return `<th aria-sort=\\"${order}\\">${key===\'samples\'?watchSortButton(\'samples\',\'样本\',\'按有效日线条数排序\')+\'<span class=\\"watch-sort-separator\\">/</span>\'+watchSortButton(\'asOf\',\'数据时间\',\'按行情日期排序\'):watchSortButton(key,label,hint)}</th>`;\\n}\\nfunction toggleWatchSort(key){\\n if(!WATCH_SORT_KEYS.has(key))return;\\n const old=state.watchSort;\\n state.watchSort=old?.key===key&&old.direction===\'desc\'?null:{key,direction:old?.key===key&&old.direction===\'asc\'?\'desc\':\'asc\'};\\n const root=document.getElementById(\'watch-rows\');\\n if(!root){render();return}\\n const scroll=root.querySelector(\'.table-wrap\')?.scrollLeft||0;\\n root.innerHTML=watchTable(filteredStocks());\\n const wrap=root.querySelector(\'.table-wrap\');if(wrap)wrap.scrollLeft=scroll;\\n root.querySelector(`[data-watch-sort=\\"${key}\\"]`)?.focus({preventScroll:true});\\n}\\n", "watchlist-manager.css": ".watch-dialog-heading{display:flex;justify-content:space-between;align-items:start;gap:15px}.watch-dialog-heading h2{font-size:20px}.watch-dialog-heading p{font-size:12px;color:var(--muted);margin-top:5px}.watch-search-form{display:grid;grid-template-columns:125px 1fr;gap:12px;margin:22px 0 15px}.watch-search-form label{font-size:12px;color:var(--muted);display:flex;flex-direction:column;gap:6px}.watch-search-form input,.watch-search-form select{width:100%;min-height:39px;font-size:13px}.watch-search-results{min-height:160px;max-height:360px;overflow:auto;border:1px solid var(--line);border-radius:9px}.watch-search-results>p{padding:24px 16px;font-size:12px;line-height:1.9}.watch-search-result{padding:14px 16px;display:flex;justify-content:space-between;align-items:center;gap:14px;border-bottom:1px solid var(--line)}.watch-search-result:last-child{border-bottom:0}.watch-search-result strong{display:block;font-size:13px}.watch-search-result small{display:block;color:var(--muted);font-size:10px;line-height:1.8;margin-top:3px}.watch-search-result .btn{white-space:nowrap}.watch-dialog-note,.watch-market-note{font-size:11px;line-height:1.9;color:var(--muted);margin-top:14px}.watch-search-error,.watch-job.error{color:var(--danger)}.watch-job.loading{color:var(--teal)}.watch-filter-tools{display:flex;align-items:center;gap:10px}.filter-tabs.watch-category-tabs{flex-wrap:nowrap;max-width:100%;overflow-x:auto}.watch-category-tabs .filter-chip{flex-shrink:0}.watch-manage{min-width:90px}.watch-manage button{font-size:11px}.watch-manage .danger{color:var(--danger)}.watch-table{min-width:1380px}.watch-table th:last-child,.watch-table td:last-child{position:sticky;right:0;z-index:1;background:var(--surface);box-shadow:-5px 0 8px -8px #16273d66}.watch-table th:last-child{background:var(--surface-alt);z-index:2}.watch-table td:first-child,.watch-table th:first-child{position:sticky;left:0;z-index:1;background:var(--surface);box-shadow:5px 0 8px -8px #16273d66}.watch-table th:first-child{background:var(--surface-alt);z-index:2}.watch-manage button:disabled{opacity:.45;cursor:default}.market-card-periods{row-gap:8px}\\n@media(max-width:720px){.watch-filter-tools{width:100%;flex-wrap:wrap}.watch-filter-tools input{min-width:0;flex:1}.watch-search-form{grid-template-columns:1fr}.watch-dialog-heading h2{font-size:18px}.watch-search-result{padding:12px}.watch-search-result strong{font-size:12px}.watch-table td:first-child,.watch-table th:first-child{position:static;box-shadow:none}.watch-table{min-width:1300px}}\\n/* Keep the research entry usable alongside management in a wide watch table. */\\n.watch-table th:last-child,.watch-table td:last-child{width:110px;min-width:110px}\\n.watch-table th:nth-last-child(2),.watch-table td:nth-last-child(2){position:sticky;right:110px;width:130px;min-width:130px;z-index:1;background:var(--surface);box-shadow:-5px 0 8px -8px #16273d66}\\n.watch-table th:nth-last-child(2){z-index:2;background:var(--surface-alt)}\\n@media(max-width:720px){.watch-table th:nth-last-child(2),.watch-table td:nth-last-child(2){position:static;box-shadow:none}}\\n\\n/* Search and delete dialogs share a contained header/body layout. */\\ndialog[data-kind=\\"watch-search\\"],dialog[data-kind=\\"watch-remove\\"]{margin:auto;padding:0;max-height:calc(100dvh - 40px);color:var(--text);background:var(--surface);overflow:auto}\\ndialog[data-kind=\\"watch-search\\"]{width:600px}\\ndialog[data-kind=\\"watch-remove\\"]{width:460px}\\n.watch-dialog-heading{align-items:center;gap:18px;padding:20px 24px}\\n.watch-dialog-heading>div{min-width:0;flex:1}.watch-dialog-heading .icon-button,.dialog-head .icon-button{flex:none;width:32px;height:32px;display:grid;place-items:center;border-radius:7px}\\n.watch-dialog-heading .icon-button svg,.dialog-head .icon-button svg{width:18px;height:18px}\\n.watch-dialog-body{padding:22px 24px 24px}.watch-dialog-body .watch-search-form{margin:0 0 18px;grid-template-columns:130px minmax(0,1fr);gap:16px}\\n.watch-dialog-body label{min-width:0}.watch-dialog-body input,.watch-dialog-body select{width:100%;min-width:0;height:42px;border:1px solid var(--line);border-radius:7px;padding:9px 11px;background:var(--surface-alt);color:var(--text)}\\n.watch-dialog-body .watch-search-results{min-height:170px;max-height:34dvh;background:var(--surface-alt)}\\n.watch-dialog-body .watch-search-result{background:var(--surface);padding:16px;gap:18px}.watch-search-result>div{min-width:0}.watch-search-result strong,.watch-search-result small{overflow-wrap:anywhere}.watch-search-result .btn{flex:none}\\n.watch-dialog-body .watch-dialog-note{margin-top:18px;line-height:1.9}.watch-dialog-body .deletion-detail{margin:0 0 18px;padding:16px}.watch-dialog-body .dialog-actions{padding-top:20px;margin-top:20px;border-top:1px solid var(--line)}\\n.watch-dialog-body .danger-solid,.watch-dialog-body .danger-solid:hover{background:var(--danger);border-color:var(--danger);color:#fff}\\n@media(max-width:600px){dialog[data-kind=\\"watch-search\\"],dialog[data-kind=\\"watch-remove\\"]{max-width:calc(100vw - 24px);max-height:calc(100dvh - 24px)}.watch-dialog-heading,.watch-dialog-body{padding:18px}.watch-dialog-body .watch-search-form{grid-template-columns:1fr;gap:14px}.watch-dialog-body .watch-search-results{max-height:32dvh}.watch-dialog-heading h2{font-size:18px}.watch-dialog-body .dialog-actions .btn{flex:1}}\\n.watch-dialog-body input:focus-visible,.watch-dialog-body select:focus-visible{outline:2px solid var(--teal);outline-offset:2px}\\n\\n.watch-sort-button{display:inline-flex;align-items:center;gap:5px;padding:3px 0;color:inherit;font:inherit;white-space:nowrap;text-align:left}.watch-sort-button>span{font-size:11px;color:var(--muted);min-width:10px}.watch-sort-button:hover,.watch-sort-button.active,.watch-sort-button.active>span{color:var(--teal)}.watch-sort-button.active{font-weight:650}.watch-sort-button:focus-visible{outline:2px solid var(--teal);outline-offset:3px;border-radius:3px}.watch-sort-separator{margin:0 3px;color:var(--muted)}\\n\\n.watch-table{min-width:2180px}.watch-study-link{display:inline-flex;align-items:center;gap:5px;padding:6px 8px;border-radius:6px;color:var(--teal);font-size:11px;line-height:1.7;text-decoration:none;white-space:nowrap}.watch-study-link svg{width:12px;height:12px;flex:none}.watch-study-link:hover,.watch-study-link:focus-visible{background:var(--teal-soft);color:var(--teal)}.watch-study-link:focus-visible{outline:2px solid var(--teal);outline-offset:2px}\\n@media(max-width:720px){.watch-table{min-width:2100px}}\\n\\n.watch-table-wrap{scroll-padding-inline:200px 300px}@media(max-width:720px){.watch-table-wrap{scroll-padding-inline:12px}}\\n@media(max-width:720px){.watch-table th:last-child,.watch-table td:last-child{position:static;box-shadow:none}}\\n\\n.watch-table th.watch-research-column,.watch-table td.watch-research-column{width:180px;min-width:180px}\\n.watch-research-links{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:2px 6px;min-width:146px}.watch-research-links .watch-study-link{padding:5px 6px;justify-content:flex-start}\\n\\n.watch-table .stock-link{display:flex;flex-direction:column;align-items:flex-start;gap:3px;text-align:left}.watch-table .stock-name,.watch-table .stock-code{display:block}.watch-table .stock-code{margin-left:0}.watch-flow-cell{min-width:130px;white-space:nowrap}\\n\\ndialog[data-kind=\\"etf-flow\\"]{width:860px;max-width:calc(100vw - 32px)}\\n.etf-flow-detail{max-height:54vh;overflow:auto;margin:12px 0}\\n.etf-flow-detail table{min-width:630px}\\n.watch-flow-cell .text-button{margin-top:4px;white-space:nowrap}\\n", "factor-screening.js": "\'use strict\';\\nconst factorScreen={source:\'\',market:\'CN\',codes:[],weights:[0,0,1,1,1,0],minimum:50,limit:10,refresh:false,busy:false,jobId:null,job:null,result:null,error:\'\',runConfig:null,dirty:false,timer:null};\\nfunction screeningChoices(){return CATALOG.filter(a=>a.watch&&a.type===(factorScreen.source===\'etf\'?\'etf\':\'stock\')&&(a.market||\'CN\')===factorScreen.market)}\\nfunction screeningConfig(){return {environment:mode,source:factorScreen.source,market:factorScreen.market,codes:[...factorScreen.codes].sort(),weights:[...factorScreen.weights],minimum:factorScreen.minimum,limit:factorScreen.limit,refresh:factorScreen.refresh}}\\nfunction screeningChanged(){factorScreen.error=\'\';factorScreen.dirty=!!factorScreen.result;render()}\\nfunction markScreenDirty(){factorScreen.dirty=!!factorScreen.result;const out=document.querySelector(\'.screen-output\');if(factorScreen.dirty&&out&&!out.querySelector(\'.screen-dirty\'))out.insertAdjacentHTML(\'afterbegin\',\'<div class=\\"screen-dirty\\">\'+notice(\'筛选条件已变化。以下保留上次结果，请点击“开始筛选”应用新条件。\',\'warn\')+\'</div>\')}\\nfunction setScreenMinimum(input){factorScreen.minimum=Math.min(100,Math.max(0,Number(input.value)||0));markScreenDirty()}\\nfunction setScreenWeight(index,input){factorScreen.weights[index]=Number(input.value);const total=factorScreen.weights.reduce((a,b)=>a+b,0);document.querySelectorAll(\'.screen-weights .range-label strong\').forEach((label,i)=>label.textContent=(total?num(factorScreen.weights[i]/total*100,0):0)+\'%\');const submit=document.querySelector(\'.screen-submit\');if(submit)submit.disabled=!factorScreen.source||!factorScreen.codes.length||factorScreen.busy||!total;markScreenDirty()}\\n\\nfunction selectScreenSource(source){factorScreen.source=source;factorScreen.codes=[];if(source===\'etf\')factorScreen.market=\'CN\';screeningChanged()}\\nfunction selectScreenMarket(market){factorScreen.market=market;factorScreen.codes=[];screeningChanged()}\\nfunction selectScreenCode(code,checked){if(checked&&!factorScreen.codes.includes(code))factorScreen.codes.push(code);if(!checked)factorScreen.codes=factorScreen.codes.filter(c=>c!==code);screeningChanged()}\\nfunction selectAllScreenCodes(on){factorScreen.codes=on?screeningChoices().map(a=>a.code).slice(0,factorScreen.source===\'etf\'?3:50):[];screeningChanged()}\\nfunction screenPreset(preset){factorScreen.weights=preset===\'complete\'?[1,1,1,1,1,1]:preset===\'size\'?[0,0,0,0,1,0]:[0,0,1,1,1,0];screeningChanged()}\\nfunction screeningErrorText(e){return esc(String(e?.message||e))}\\nfunction screeningPoolFromSnapshot(config){\\n const snapshot=data(),catalog=[],origins={},disclosures=[];\\n if(config.source===\'watch\')catalog.push(...CATALOG.filter(a=>config.codes.includes(a.code)&&a.watch&&a.type===\'stock\'&&(a.market||\'CN\')===config.market));\\n else for(const code of config.codes){const etf=byCode(code),disclosure=snapshot.instruments[code]?.etf;\\n  if(!disclosure?.holdings?.length)throw Error((etf?.name||code)+\'没有已导入的披露持股，请连接本地服务补充\');\\n  disclosures.push({code,name:etf.name,period:disclosure.period,source:disclosure.source,url:disclosure.url,count:disclosure.holdings.length});\\n  for(const h of disclosure.holdings){if(!/^(00|30|60|68|43|83|87|92)\\\\d{4}$/.test(h.code))continue;if(!catalog.some(a=>a.code===h.code))catalog.push({code:h.code,symbol:h.code,name:h.name,market:\'CN\',currency:\'CNY\',type:\'stock\',watch:false});(origins[h.code]??=[]).push({etf:code,name:etf.name,weight:h.weight,period:disclosure.period})}\\n }\\n if(!catalog.length)throw Error(\'所选范围内没有可筛选的股票\');\\n return {catalog,instruments:Object.fromEntries(catalog.filter(a=>snapshot.instruments[a.code]).map(a=>[a.code,snapshot.instruments[a.code]])),benchmark_instruments:Object.fromEntries(BENCH_CODES.filter(c=>snapshot.instruments[c]).map(c=>[c,snapshot.instruments[c]])),external:snapshot.external||[],origins,disclosures,source:config.source,errors:{},fetched_at:new Date().toISOString()};\\n}\\nasync function startFactorScreen(){\\n if(factorScreen.busy)return;const config=screeningConfig(),choices=screeningChoices();\\n if(!config.source||!config.codes.length)return toast(\'请选择股票池并勾选标的或ETF\');\\n if(config.codes.some(code=>!choices.some(a=>a.code===code)))return toast(\'所选范围已变化，请重新选择\');\\n if(config.source===\'etf\'&&config.codes.length>3)return toast(\'单次最多选择3只ETF\');\\n if(!config.weights.some(w=>w>0))return toast(\'请至少启用一个因子\');\\n factorScreen.runConfig=config;factorScreen.busy=true;factorScreen.job=null;factorScreen.error=\'\';factorScreen.result=null;factorScreen.dirty=false;render();\\n try{\\n  if(hasLocalServer&&mode===\'local\'){\\n   const response=await watchRequest(\'/api/screening/start\',{source:config.source,market:config.market,codes:config.codes,refresh:config.refresh});factorScreen.jobId=response.id;await pollFactorScreen();\\n  }else{factorScreen.result=screeningPoolFromSnapshot(config);factorScreen.busy=false;render()}\\n }catch(e){factorScreen.error=e.message;factorScreen.busy=false;render()}\\n}\\nasync function pollFactorScreen(){\\n try{const r=await fetch(\'/api/screening?id=\'+encodeURIComponent(factorScreen.jobId),{cache:\'no-store\'}),job=await r.json();if(!r.ok)throw Error(job.error||\'读取筛选进度失败\');factorScreen.job=job;\\n  if(job.status===\'ready\'){const raw=job.result,metadata=E.validateCatalog(raw.catalog),clean=E.validateSnapshot({catalog:raw.catalog,instruments:raw.instruments});factorScreen.result={...raw,catalog:metadata,instruments:Object.fromEntries(Object.keys(clean.instruments).map(code=>[code,{...raw.instruments[code],...clean.instruments[code]}]))};factorScreen.busy=false;factorScreen.dirty=JSON.stringify(screeningConfig())!==JSON.stringify(factorScreen.runConfig)}\\n  else if(job.status===\'error\')throw Error(job.error||\'数据准备失败\');\\n  if(state.page===\'factors\')render();if(factorScreen.busy)factorScreen.timer=setTimeout(pollFactorScreen,2000);\\n }catch(e){factorScreen.error=e.message;factorScreen.busy=false;if(state.page===\'factors\')render()}\\n}\\nfunction screenAssess(result,config){\\n const dataset={...result,instruments:{...(result.benchmark_instruments||{}),...result.instruments}},nowDate=new Intl.DateTimeFormat(\'sv-SE\',{timeZone:\'Asia/Shanghai\'}).format(new Date()),problems={};\\n for(const a of result.catalog){const r=dataset.instruments[a.code],age=r?.as_of?(Date.parse(nowDate)-Date.parse(r.as_of))/864e5:Infinity;\\n  if(!r?.bars?.length)problems[a.code]=\'未返回有效价格或财务数据\';else if(age>7||age<0){problems[a.code]=\'行情日期过期或无效，不参与本次排名\';delete dataset.instruments[a.code]}}\\n const all=E.factorRows(dataset,config.weights,result.catalog),ranked=all.filter(r=>r.total!==null&&!problems[r.asset.code]),matched=ranked.filter(r=>r.total>=config.minimum),shown=matched.slice(0,config.limit),shownCodes=new Set(shown.map(r=>r.asset.code));\\n const reason=r=>{\\n  if(problems[r.asset.code])return problems[r.asset.code];\\n  const active=FACTOR_DEFS.filter((d,i)=>config.weights[i]>0),missing=active.filter(d=>r.scores[d.id]===null).map(d=>d.name);\\n  if(missing.length)return missing.join(\'、\')+\'因子缺少有效指标或至少3个同市场可比样本，暂不排名\';\\n  if(r.total<config.minimum)return \'综合\'+num(r.total,1)+\'分，低于最低\'+config.minimum+\'分\';\\n  if(!shownCodes.has(r.asset.code))return \'达到分数要求，但排序位于前\'+config.limit+\'名之外\';\\n  const strengths=active.slice().sort((a,b)=>r.scores[b.id]-r.scores[a.id]).slice(0,2).map(d=>d.name+\' \'+num(r.scores[d.id],1)+\'分\').join(\'、\');\\n  const weak=active.filter(d=>r.scores[d.id]<40).map(d=>d.name).join(\'、\');return \'综合\'+num(r.total,1)+\'分达到阈值；相对优势：\'+strengths+(weak?\'；需关注：\'+weak+\'分位偏低\':\'\')+\'。\';\\n };\\n return {all,ranked,matched,shown,excluded:all.filter(r=>!shownCodes.has(r.asset.code)),reason,problems};\\n}\\nfunction factorRawValue(key,v){if(!E.valid(v))return \'缺失\';if([\'marketCap\'].includes(key))return num(v,2)+\'亿元\';if([\'cashRatio\',\'invPb\',\'beta104\',\'ebitEv\',\'fcfEv\',\'ebitdaEv\'].includes(key))return num(v,3);return num(v,2)+(key===\'turnover3m\'?\'%\':key===\'epsStd\'?\'\':\'%\')}\\nfunction screenResultDetails(row,config,result){const r=result.instruments[row.asset.code]||{},f=r.fundamentals||{},origin=(result.origins?.[row.asset.code]||[]).map(x=>esc(x.name)+\' \'+(E.valid(x.weight)?num(x.weight)+\'%\':\'\')+\' · \'+esc(x.period||\'\')).join(\'；\');return `<details class=\\"screen-reason-details\\"><summary>查看评分依据与数据缺口</summary><div class=\\"screen-evidence\\">${FACTOR_DEFS.filter((d,i)=>config.weights[i]>0).map(d=>`<p><strong>${d.name} ${num(row.scores[d.id],1)}</strong>：${d.parts.map(([key,,dir,label])=>esc(label)+\' \'+factorRawValue(key,row.raw[key])+\'（\'+(dir>0?\'较高占优\':\'较低占优\')+\'）\').join(\'；\')}</p>`).join(\'\')}<p>行情 ${esc(r.as_of||\'未返回\')} · 财务 ${esc(f.period||\'未返回\')} · ${esc(f.period_basis||\'累计报告期\')} · 披露 ${esc(f.notice_date||\'未返回\')}</p>${origin?\'<p>来自ETF披露持股：\'+origin+\'</p>\':\'\'}<p>${esc(r.source||\'来源未返回\')}${f.source?\' · \'+esc(f.source):\'\'}</p>${r.provider_url?sourceLink(r.provider_url,\'行情来源\'):\'\'} ${f.source_url?sourceLink(f.source_url,\'财务来源\'):\'\'}${r.live_error?\'<p class=\\"orange\\">实时补丁未采用：\'+esc(r.live_error)+\'；当前使用已校验历史日线。</p>\':\'\'}${result.errors?.[row.asset.code]?\'<p class=\\"orange\\">部分数据未获取：\'+esc(Object.entries(result.errors[row.asset.code]).map(([k,v])=>k+\'：\'+v).join(\'；\'))+\'</p>\':\'\'}</div></details>`}\\nfunction factorResultsView(){\\n if(factorScreen.busy){const j=factorScreen.job;return panel(\'正在准备股票池\',`<div class=\\"screen-progress\\" role=\\"status\\"><span class=\\"mini-dot\\"></span><div><h3>${esc(j?.stage||\'提交筛选任务\')}</h3><p>${j?.total?j.done+\' / \'+j.total+\'只已处理\':\'正在核验范围及ETF披露持股\'}。完成后按本次参数自动计算；不会加入或替换自选列表。</p></div></div>`)}\\n if(factorScreen.error)return panel(\'筛选未完成\',`<div class=\\"empty\\" role=\\"alert\\">${esc(factorScreen.error)}<p>调整范围或网络状态后，可再次点击“开始筛选”。</p></div>`);\\n if(!factorScreen.result)return panel(\'筛选结果\',`<div class=\\"screen-empty\\"><span>${icon(\'settings\')}</span><h2>从你的研究范围开始</h2><p>选择股票池、勾选股票或ETF，再点击“开始筛选”。<br>这里会展示结果、评分依据和未入选原因。</p></div>`);\\n const result=factorScreen.result,config=factorScreen.runConfig,q=screenAssess(result,config),active=FACTOR_DEFS.filter((d,i)=>config.weights[i]>0),sum=config.weights.reduce((s,w)=>s+w,0);\\n return `${factorScreen.dirty?\'<div class=\\"screen-dirty\\">\'+notice(\'筛选条件、股票池或数据环境已变化。以下保留上次结果，请点击“开始筛选”应用新条件。\',\'warn\')+\'</div>\':\'\'}<div class=\\"screen-result-summary\\">${[[\'候选股票\',q.all.length],[\'可完整评分\',q.ranked.length],[\'达到最低分\',q.matched.length],[\'本次展示\',q.shown.length]].map(([t,v])=>`<div><small>${t}</small><strong>${v}</strong></div>`).join(\'\')}</div>${panel(\'筛选结果与入选理由\',q.shown.length?`<div class=\\"table-wrap\\"><table class=\\"screen-results-table\\"><thead><tr><th>排序 / 股票</th>${active.map(d=>`<th>${d.name}</th>`).join(\'\')}<th>综合</th><th>入选理由</th></tr></thead><tbody>${q.shown.map((r,i)=>`<tr><td><strong>${i+1}. ${esc(r.asset.name)}</strong><small class=\\"table-sub\\">${esc(r.asset.symbol)} · ${esc(r.asset.market)}</small></td>${active.map(d=>`<td class=\\"num\\">${num(r.scores[d.id],1)}</td>`).join(\'\')}<td class=\\"num screen-total\\">${num(r.total,1)}</td><td class=\\"screen-explanation\\">${esc(q.reason(r))}${screenResultDetails(r,config,result)}</td></tr>`).join(\'\')}</tbody></table></div>`:\'<div class=\\"empty\\">当前条件下没有符合要求的股票。可降低最低分、调整因子，或检查下方数据缺口；系统不会用缺失值凑分。</div>\')}${q.excluded.length?panel(\'未入选与暂不排名的原因\',`<div class=\\"panel-body screen-exclusions\\">${q.excluded.map(r=>`<article><div><strong>${esc(r.asset.name)}</strong><small>${esc(r.asset.symbol)} · 覆盖${num(r.coverage*100,0)}%</small></div><div><p>${esc(q.reason(r))}</p>${screenResultDetails(r,config,result)}</div></article>`).join(\'\')}</div>`):\'\'}${panel(\'本次筛选口径\',`<div class=\\"panel-body screen-method\\"><p>股票池：${config.source===\'watch\'?\'用户勾选的自选股票\':\'用户选择的ETF已披露持股并集，按代码去重\'}；市场：${WATCH_MARKET_NAMES[config.market]}。最低综合${config.minimum}分，最多展示${config.limit}只。</p><p>启用因子：${active.map(d=>d.name+\' \'+num(config.weights[FACTOR_DEFS.indexOf(d)]/sum*100,1)+\'%\').join(\'、\')}。同一市场内比较，未做行业中性；分数是样本内相对排名，不是预期收益或买入建议。</p><p>子指标须有至少3个有效可比样本，2.5%/97.5%缩尾、并列平均秩；启用因子缺项即不产生综合分。过期行情不参与排名。规模口径为亿元人民币，仅A股提供可比字段；港美股缺失字段不换汇凑分。</p>${(result.disclosures||[]).map(d=>`<p>${esc(d.name)}：披露期${esc(d.period||\'未返回\')}，返回${d.count}只持股。${sourceLink(d.url,d.source||\'披露来源\')}</p>`).join(\'\')}${config.source===\'etf\'?\'<p>季报可能仅披露前十大持股，其他报告可能返回更多；本池不是保证完整、实时的指数成分股，披露有滞后。</p>\':\'\'}<p>宏观择时、行业中性、拥挤度和一致预期尚未完整接入，不自动推断或补造。</p></div>`)} `;\\n}\\nfunction interactiveFactors(){\\n const s=factorScreen,choices=screeningChoices();if(s.result&&s.runConfig?.environment!==mode){s.result=null;s.dirty=false;s.error=\'数据环境已切换，请重新筛选\'}if(s.result&&s.codes.some(c=>!choices.some(a=>a.code===c)))s.dirty=true;const sum=s.weights.reduce((a,b)=>a+b,0),canRun=!!s.source&&s.codes.length>0&&!s.busy&&sum>0;\\n return title(\'多因子筛选\',\'选择自己的研究范围，用可核验指标筛选，并解释每个结果。\',pill(isDemo()?\'合成演示\':mode===\'local\'?\'本地公开数据\':\'导入快照\',\'neutral\'))+attribution(2)+`<div class=\\"factor-screen-layout\\"><section class=\\"screen-setup\\"><div class=\\"panel\\"><div class=\\"panel-head\\"><h2>01 · 选择筛选范围</h2>${pill(\'主动选择\',\'neutral\')}</div><div class=\\"panel-body\\"><div class=\\"screen-source-options\\" role=\\"group\\" aria-label=\\"筛选股票池\\"><button class=\\"screen-source ${s.source===\'watch\'?\'active\':\'\'}\\" aria-pressed=\\"${s.source===\'watch\'}\\" onclick=\\"selectScreenSource(\'watch\')\\" ${s.busy?\'disabled\':\'\'}><strong>自选股票</strong><span>勾选当前自选中的股票</span></button><button class=\\"screen-source ${s.source===\'etf\'?\'active\':\'\'}\\" aria-pressed=\\"${s.source===\'etf\'}\\" onclick=\\"selectScreenSource(\'etf\')\\" ${s.busy?\'disabled\':\'\'}><strong>自选ETF披露持股</strong><span>合并持股、去重后比较</span></button></div>${s.source?`<div class=\\"screen-pool-heading\\"><label>筛选市场<select aria-label=\\"筛选市场\\" onchange=\\"selectScreenMarket(this.value)\\" ${s.busy||s.source===\'etf\'?\'disabled\':\'\'}>${[[\'CN\',\'A股\'],[\'HK\',\'港股\'],[\'US\',\'美股\']].map(([k,t])=>`<option value=\\"${k}\\" ${k===s.market?\'selected\':\'\'}>${t}</option>`).join(\'\')}</select></label><div><button class=\\"text-button\\" onclick=\\"selectAllScreenCodes(true)\\" ${s.busy?\'disabled\':\'\'}>全选${s.source===\'etf\'?\'（最多3只）\':\'\'}</button><button class=\\"text-button\\" onclick=\\"selectAllScreenCodes(false)\\" ${s.busy?\'disabled\':\'\'}>清空</button></div></div><div class=\\"screen-choice-list\\">${choices.map(a=>`<label><input type=\\"checkbox\\" aria-label=\\"选择${esc(a.name)}\\" ${s.codes.includes(a.code)?\'checked\':\'\'} onchange=\\"selectScreenCode(\'${a.code}\',this.checked)\\" ${s.busy?\'disabled\':\'\'}><span><strong>${esc(a.name)}</strong><small>${esc(a.symbol||a.code)}${s.source===\'etf\'?\' · 披露期 \'+esc(obs(a.code)?.etf?.period||\'待获取\'):\'\'}</small></span></label>`).join(\'\')||\'<p class=\\"muted small\\">当前市场没有可选标的，请先添加自选。</p>\'}</div><p class=\\"screen-selection-note\\">已选 ${s.codes.length} ${s.source===\'etf\'?\'只ETF；使用已披露持股，并非保证完整的实时成分股\':\'只股票；单个子指标至少需要3个可比样本\'}。</p>`:\'<p class=\\"screen-selection-note\\">尚未选择股票池，不加载默认标的或默认结果。</p>\'}</div></div><div class=\\"panel\\"><div class=\\"panel-head\\"><h2>02 · 设置因子与条件</h2></div><div class=\\"panel-body\\"><div class=\\"screen-presets\\"><button class=\\"btn small\\" onclick=\\"screenPreset(\'available\')\\" ${s.busy?\'disabled\':\'\'}>质量 / 低波 / 规模</button><button class=\\"btn small\\" onclick=\\"screenPreset(\'complete\')\\" ${s.busy?\'disabled\':\'\'}>完整六因子</button></div><div class=\\"screen-weights\\">${FACTOR_DEFS.map((d,i)=>`<div class=\\"field\\"><div class=\\"range-label\\"><label for=\\"screen-weight-${i}\\">${d.name}</label><strong>${sum?num(s.weights[i]/sum*100,0):0}%</strong></div><input id=\\"screen-weight-${i}\\" aria-label=\\"${d.name}因子权重\\" type=\\"range\\" min=\\"0\\" max=\\"10\\" value=\\"${s.weights[i]}\\" oninput=\\"setScreenWeight(${i},this)\\" ${s.busy?\'disabled\':\'\'}></div>`).join(\'\')}</div><div class=\\"screen-thresholds\\"><label>最低综合分<input aria-label=\\"最低综合分\\" type=\\"number\\" min=\\"0\\" max=\\"100\\" value=\\"${s.minimum}\\" oninput=\\"setScreenMinimum(this)\\" onchange=\\"this.value=factorScreen.minimum\\" ${s.busy?\'disabled\':\'\'}></label><label>结果数量<select aria-label=\\"结果数量\\" onchange=\\"factorScreen.limit=Number(this.value);screeningChanged()\\" ${s.busy?\'disabled\':\'\'}>${[5,10,20,50].map(n=>`<option ${s.limit===n?\'selected\':\'\'}>${n}</option>`).join(\'\')}</select></label></div>${hasLocalServer&&mode===\'local\'?`<label class=\\"screen-refresh\\"><input type=\\"checkbox\\" aria-label=\\"重新获取池内数据\\" ${s.refresh?\'checked\':\'\'} onchange=\\"factorScreen.refresh=this.checked;screeningChanged()\\" ${s.busy?\'disabled\':\'\'}>重新获取池内行情与财务（较慢）</label>`:\'\'}<p class=\\"small muted\\">默认复用7日内且带财务的快照，缺失时获取。海外指标覆盖不完整，未返回的估值和盈利预测不评分。</p><button class=\\"btn primary screen-submit\\" onclick=\\"startFactorScreen()\\" ${canRun?\'\':\'disabled\'}>${icon(\'settings\')}${s.busy?\'正在筛选…\':\'开始筛选\'}</button></div></div></section><section class=\\"screen-output\\" aria-live=\\"polite\\">${factorResultsView()}</section></div>`;\\n}\\nwindow.factors=interactiveFactors;\\n", "factor-screening.css": ".factor-screen-layout{display:grid;grid-template-columns:minmax(280px,340px) minmax(0,1fr);gap:24px;align-items:start}.screen-setup,.screen-output{min-width:0;display:grid;gap:20px}.screen-setup .panel-head{padding:16px 20px}.screen-setup .panel-body{padding:20px}.screen-source-options{display:grid;gap:10px}.screen-source{border:1px solid var(--line);border-radius:9px;padding:14px;text-align:left;background:var(--surface-alt);transition:border-color .15s,background .15s}.screen-source strong{display:block;font-size:13px}.screen-source span{font-size:11px;color:var(--muted);display:block;margin-top:4px}.screen-source.active{border-color:var(--teal);background:var(--teal-soft)}.screen-source:disabled{cursor:default;opacity:.65}.screen-pool-heading{display:flex;justify-content:space-between;align-items:end;gap:12px;margin:20px 0 12px}.screen-pool-heading label{font-size:11px;color:var(--muted);display:grid;gap:6px}.screen-pool-heading>div{display:flex;gap:12px;align-items:center;flex-wrap:wrap}.screen-pool-heading .text-button{font-size:11px}.screen-choice-list{display:grid;max-height:280px;overflow:auto;border:1px solid var(--line);border-radius:8px;padding:4px 12px}.screen-choice-list>label{display:flex;gap:10px;padding:11px 0;align-items:center;border-bottom:1px solid var(--line);cursor:pointer}.screen-choice-list>label:last-child{border:0}.screen-choice-list input{width:16px;height:16px;accent-color:var(--teal);flex:none}.screen-choice-list span{display:block;min-width:0}.screen-choice-list strong{display:block;font-size:12px;overflow-wrap:anywhere}.screen-choice-list small{font-size:10px;color:var(--muted);display:block;margin-top:2px}.screen-choice-list>p{padding:16px 0}.screen-selection-note{margin-top:14px;color:var(--muted);font-size:11px;line-height:1.9}.screen-presets{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:20px}.screen-weights{display:grid;grid-template-columns:1fr 1fr;column-gap:18px;row-gap:12px}.screen-weights .field{margin:0}.screen-weights .range-label label,.screen-weights .range-label strong{font-size:12px}.screen-weights input{width:100%;accent-color:var(--teal)}.screen-thresholds{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin:20px 0}.screen-thresholds label{display:grid;gap:6px;font-size:11px;color:var(--muted)}.screen-setup select,.screen-setup input[type=number]{background:var(--surface-alt);color:var(--text);border:1px solid var(--line);border-radius:6px;min-height:36px;padding:6px 9px;width:100%;min-width:0}.screen-refresh{display:flex;align-items:center;gap:8px;font-size:11px;margin-bottom:12px}.screen-refresh input{accent-color:var(--teal)}.screen-submit{width:100%;margin-top:20px}.screen-empty{min-height:390px;display:flex;align-items:center;justify-content:center;flex-direction:column;padding:44px 24px;text-align:center}.screen-empty>span{width:56px;height:56px;border-radius:14px;background:var(--teal-soft);color:var(--teal);display:grid;place-items:center;margin-bottom:20px}.screen-empty svg{width:24px;height:24px}.screen-empty h2{font-size:18px;margin-bottom:12px}.screen-empty p{color:var(--muted);font-size:12px;line-height:2}.screen-progress{display:flex;gap:15px;align-items:start;padding:32px 24px}.screen-progress .mini-dot{color:var(--teal);margin-top:8px;flex:none}.screen-progress p{font-size:12px;color:var(--muted);margin-top:10px;line-height:1.9}.screen-result-summary{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}.screen-result-summary>div{padding:16px;background:var(--surface);border:1px solid var(--line);border-radius:8px}.screen-result-summary small{display:block;color:var(--muted);font-size:10px}.screen-result-summary strong{display:block;font-size:25px;margin-top:6px}.screen-results-table{min-width:600px}.screen-results-table td{vertical-align:top}.screen-results-table th,.screen-results-table td{padding:16px 14px}.screen-total{font-weight:700;color:var(--teal)}.screen-explanation{min-width:260px;max-width:430px;white-space:normal;font-size:12px;line-height:1.9}.screen-reason-details{margin-top:8px;font-size:11px;white-space:normal}.screen-reason-details summary{color:var(--teal);cursor:pointer}.screen-evidence{background:var(--surface-alt);border-radius:6px;padding:12px;margin-top:9px;color:var(--muted);line-height:1.9;overflow-wrap:anywhere}.screen-evidence p+p{margin-top:8px}.screen-evidence a{display:inline-block;margin:6px 10px 0 0}.screen-exclusions article{display:grid;grid-template-columns:130px minmax(0,1fr);gap:18px;padding:16px 0;border-bottom:1px solid var(--line)}.screen-exclusions article:first-child{padding-top:0}.screen-exclusions article:last-child{border:0;padding-bottom:0}.screen-exclusions article strong{font-size:12px}.screen-exclusions article small{display:block;color:var(--muted);font-size:10px;margin-top:4px}.screen-exclusions article p{font-size:12px;line-height:1.8}.screen-method{font-size:12px;color:var(--muted);line-height:1.9}.screen-method p+p{margin-top:12px}\\n.market-analysis-page>.panel,.market-analysis-page>.grid-two{margin-bottom:24px}.market-analysis-page>.filter-tabs{margin:24px 0 22px;gap:10px}.market-analysis-page>.benchmark-card-grid{padding:0;gap:20px;margin:0 0 24px}.market-analysis-page>.benchmark-card-grid+.panel{margin-top:0}.market-analysis-page .analysis-grid{gap:22px}.market-analysis-page>.grid-two{gap:24px}.market-analysis-page>.panel:last-child{margin-bottom:0}\\n@media(max-width:1150px){.factor-screen-layout{grid-template-columns:290px minmax(0,1fr);gap:18px}.screen-result-summary{grid-template-columns:repeat(2,minmax(0,1fr))}}\\n@media(max-width:860px){.factor-screen-layout{grid-template-columns:1fr}.screen-setup{grid-template-columns:repeat(2,minmax(0,1fr));align-items:start}.screen-result-summary{grid-template-columns:repeat(4,minmax(0,1fr))}}\\n@media(max-width:600px){.screen-setup{grid-template-columns:1fr}.screen-empty{min-height:260px;padding:30px 18px}.screen-result-summary{grid-template-columns:repeat(2,minmax(0,1fr))}.screen-exclusions article{grid-template-columns:1fr;gap:8px}.screen-setup .panel-body,.screen-exclusions,.screen-method{padding:18px}.market-analysis-page>.filter-tabs{margin-top:20px;margin-bottom:18px}.market-analysis-page>.benchmark-card-grid{gap:18px;margin-bottom:22px}.market-analysis-page>.panel,.market-analysis-page>.grid-two{margin-bottom:22px}}\\n.screen-results-table td:first-child .table-sub{display:block;margin-top:4px}\\n", "bootstrap.js": "function render(){resolveResearchRoute();destroyResearchChart();renderShell();const pages={overview,market,watchlist,account:futuAccountPage,research,sentiment,valuation,factors,backtest,review,data:dataCenter};$(\'#main\').innerHTML=`<div class=\\"loading-free\\">${banner()}${researchRouteUnavailable()?unavailableResearchPage():(pages[state.page]||overview)()}</div>`;mountResearchChart()}\\n$(\'#global-search\').addEventListener(\'input\',e=>{state.query=e.target.value;state.filter=\'all\';go(\'watchlist\')});\\n$(\'#dialog\').addEventListener(\'click\',e=>{if(e.target===$(\'#dialog\')){const r=$(\'#dialog\').getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)$(\'#dialog\').close()}});\\napplyHashRoute();\\nwindow.addEventListener(\'hashchange\',()=>{applyHashRoute();if(document.getElementById(\'dialog\').open)document.getElementById(\'dialog\').close();render();window.scrollTo(0,0)});\\nif(hasLocalServer)mode=\'local\';\\nrender();\\nif(hasLocalServer)connectLocal();\\nwindow.addEventListener(\'storage\',event=>{if(event.key===RiskUserState.NOTES_KEY&&state.page===\'review\')render();if(event.key===RiskUserState.THEME_KEY)setWebsiteTheme(RiskUserState.getTheme(),false)});\\n", "wyckoff-engine.js": "/* Rule-based Wyckoff research proxies. */\\n(function(root){\\n \'use strict\';\\n const valid=Number.isFinite,mean=a=>a.reduce((s,x)=>s+x,0)/a.length;\\n const LABELS={Support:\'支撑附近承接\',Spring:\'Spring · 假跌破\',SOS:\'SOS · 强势信号\',LPS:\'LPS · 缩量回踩支撑\',UT:\'UT／UTAD候选 · 假突破\',SOW:\'SOW · 弱势信号\',Test:\'Spring 后缩量测试\'};\\n const RULES={range:40,localRange:20,volume:20,confirm:3,retest:18,breakout:.0015,atrBreakout:.12,near:.55,highVolume:1.25,wideSpread:1.05,lowVolume:.9,maxRange:.35};\\n const margin=(level,atr)=>Math.max(level*RULES.breakout,atr*RULES.atrBreakout);\\n function rangeLevels(bars,i,window,atr){\\n  if(i<window)return null;\\n  const prior=bars.slice(i-window,i),support=Math.min(...prior.map(b=>b.low)),resistance=Math.max(...prior.map(b=>b.high));\\n  const touches=(field,level)=>{\\n   const tolerance=Math.max(.35*atr,level*.002);\\n   let count=0,last=-3;\\n   prior.forEach((b,j)=>{if(j-last>=3&&Math.abs(b[field]-level)<=tolerance){count++;last=j}});\\n   return count;\\n  };\\n  return {window,support,resistance,supportTouches:touches(\'low\',support),resistanceTouches:touches(\'high\',resistance)};\\n }\\n\\n function detect(p,previous,levels,events,bars){\\n  const {index:i,atr,low,high,close,open,vol,volumeRatio:v,spreadRatio:s,closePosition:pos}=p;\\n  const match=(field,test)=>levels.find(zone=>(zone.primary||zone[field+\'Touches\']>=2)&&test(zone,zone[field],margin(zone[field],atr)));\\n  const event=(type,field,zone)=>({type,level:zone[field],window:zone.window,touches:zone[field+\'Touches\']});\\n  const inRange=z=>z.resistance-z.support<=Math.max(z.support*RULES.maxRange,12*atr);\\n  let zone=match(\'support\',(z,level,m)=>inRange(z)&&low<level-m&&low>=level-1.5*atr&&close>level&&close<z.resistance&&pos>=.6);\\n  if(zone)return event(\'Spring\',\'support\',zone);\\n  zone=match(\'resistance\',(z,level,m)=>inRange(z)&&high>level+m&&high<=level+1.5*atr&&close<level&&close>z.support&&pos<=.4);\\n  if(zone)return event(\'UT\',\'resistance\',zone);\\n\\n  const expansion=(v>=RULES.highVolume&&s>=RULES.wideSpread)||(v>=1.1&&s>=1.45);\\n  if(expansion&&pos>=.65&&close>Math.max(open,previous.close)){\\n   zone=match(\'resistance\',(_,level,m)=>close>level+m);\\n   if(zone)return event(\'SOS\',\'resistance\',zone);\\n  }\\n  if(expansion&&pos<=.35&&close<Math.min(open,previous.close)){\\n   zone=match(\'support\',(_,level,m)=>close<level-m);\\n   if(zone)return event(\'SOW\',\'support\',zone);\\n  }\\n\\n  const near=atr*RULES.near;\\n  if(v<RULES.lowVolume&&s<1&&pos>=.5){\\n   const recent=events.slice(-RULES.retest),spring=recent.findLast(e=>e.type===\'Spring\'&&i-e.index<=10);\\n   if(spring&&low>spring.low&&low<=spring.level+near&&close>=spring.level&&vol<spring.volume\\n     &&bars.slice(spring.index+1,i).every(b=>b.close>=spring.low)){\\n    return {type:\'Test\',level:spring.level,window:spring.window,parent:spring};\\n   }\\n   const sos=recent.findLast(e=>e.type===\'SOS\'&&i-e.index<=RULES.retest);\\n   if(sos){\\n    const floor=sos.level-Math.max(sos.level*.01,near);\\n    if(low>=floor&&low<=sos.level+near&&close>=sos.level&&vol<sos.volume*.8\\n      &&bars.slice(sos.index+1,i).every(b=>b.close>=floor)){\\n     return {type:\'LPS\',level:sos.level,window:sos.window,parent:sos};\\n    }\\n   }\\n  }\\n\\n  const lowerWick=(Math.min(open,close)-low)/(high-low);\\n  if(pos>=.65&&lowerWick>=.25&&v>=1.05&&s<=1.25&&(close>open||close>previous.close)){\\n   zone=match(\'support\',(z,level,m)=>z.supportTouches>=2&&low>=level-m&&low<=level+near&&close>level);\\n   if(zone)return event(\'Support\',\'support\',zone);\\n  }\\n  return null;\\n }\\n\\n function validationLevels(type,p,level,bullish){\\n  const {close,low,high,atr}=p;\\n  if(type===\'SOS\'||type===\'SOW\')return {trigger:close,invalidLevel:bullish?Math.max(low,level-margin(level,atr)):Math.min(high,level+margin(level,atr))};\\n  return {trigger:bullish?Math.min(high,close+.2*atr):Math.max(low,close-.2*atr),invalidLevel:bullish?low:high};\\n }\\n function analyze(input,{end=\'\',range=40}={}){\\n  range=[20,40,60].includes(Number(range))?Number(range):40;\\n  const base={ready:false,reason:\'至少需要21根有效收盘日线。\',bars:[],points:[],events:[],latest:null,live:[],range,rules:{...RULES,range},warnings:[]};\\n  if(!Array.isArray(input))return base;\\n  const bars=input.filter(b=>!end||b.date<=end).map(b=>({...b}));\\n  let previous=\'\';\\n  for(const b of bars){\\n   if(!/^\\\\d{4}-\\\\d{2}-\\\\d{2}$/.test(b.date)||b.date<=previous||![\'open\',\'high\',\'low\',\'close\'].every(k=>valid(b[k])&&b[k]>0)||b.low>Math.min(b.open,b.close)||b.high<Math.max(b.open,b.close))return {...base,reason:\'日期须升序且唯一，OHLC须有效；请先核对行情。\'};\\n   previous=b.date;\\n  }\\n  const firstLive=bars.findIndex(b=>b.completed===false);\\n  if(firstLive>=0&&bars.slice(firstLive+1).some(b=>b.completed!==false))return {...base,reason:\'盘中记录出现在历史收盘记录之前，请先重新核验行情。\'};\\n  const closed=bars.filter(b=>b.completed!==false),live=bars.filter(b=>b.completed===false),points=[],events=[];\\n  for(let i=0;i<closed.length;i++){\\n   const b=closed[i],volumePast=closed.slice(Math.max(0,i-RULES.volume),i);\\n   const volumesReady=volumePast.length===RULES.volume&&volumePast.every(x=>valid(x.vol)&&x.vol>0)&&valid(b.vol)&&b.vol>0;\\n   const avgVolume=volumesReady?mean(volumePast.map(x=>x.vol)):null,avgSpread=volumePast.length===RULES.volume?mean(volumePast.map(x=>x.high-x.low)):null;\\n   const volumeRatio=avgVolume?b.vol/avgVolume:null,spreadRatio=avgSpread>0?(b.high-b.low)/avgSpread:null,closePosition=b.high>b.low?(b.close-b.low)/(b.high-b.low):.5;\\n   const atr=avgSpread===null?null:mean(volumePast.map((x,j)=>{\\n    const prev=closed[i-volumePast.length+j-1]?.close??x.open;\\n    return Math.max(x.high,prev)-Math.min(x.low,prev);\\n   }));\\n   const levels=[...new Set([range,RULES.localRange])].map(n=>rangeLevels(closed,i,n,atr)).filter(Boolean);\\n   for(const zone of levels)zone.primary=zone.window===range;\\n   const p={...b,index:i,ma20:i>=19?mean(closed.slice(i-19,i+1).map(x=>x.close)):null,ma60:i>=59?mean(closed.slice(i-59,i+1).map(x=>x.close)):null,support:levels[0]?.support??null,resistance:levels[0]?.resistance??null,atr,volumeRatio,spreadRatio,closePosition,events:[]};\\n   points.push(p);if(!levels.length||!volumesReady||!(atr>0)||!(spreadRatio>0))continue;\\n   const candidate=detect(p,closed[i-1],levels,events,closed);\\n   if(candidate){\\n    const {type,level,window,touches,parent}=candidate,bullish=type!==\'UT\'&&type!==\'SOW\';\\n    const e={id:b.date+\'-\'+type,date:b.date,index:i,type,label:LABELS[type],bullish,level,window,touches,parent:parent?.date??null,parentId:parent?.id??null,low:b.low,high:b.high,close:b.close,volume:b.vol,volumeRatio,spreadRatio,closePosition,atr,...validationLevels(type,p,level,bullish),status:\'pending\',knownAt:b.date,confirmAt:null,observationClose:null};\\n    events.push(e);p.events.push(e.id);\\n   }\\n  }\\n  // Confirmation is a separate dated observation, never an event backdated to a later bar.\\n  const byId=new Map(events.map(e=>[e.id,e]));\\n  for(const e of events){\\n   const parent=byId.get(e.parentId);\\n   const after=closed.slice(e.index+1,e.index+1+RULES.confirm);\\n   for(const b of after){\\n    const parentFailed=parent?.status===\'failed\'&&parent.knownAt<=b.date;\\n    const fail=parentFailed||(e.bullish?b.close<e.invalidLevel:b.close>e.invalidLevel);\\n    const parentReady=!parent||(parent.status===\'validated\'&&parent.knownAt<=b.date);\\n    const pass=parentReady&&(e.bullish?b.close>e.trigger:b.close<e.trigger);\\n    if(fail||pass){e.status=fail?\'failed\':\'validated\';e.confirmAt=b.date;e.knownAt=b.date;e.observationClose=b.close;e.parentFailed=parentFailed;break}\\n   }\\n   if(e.status===\'pending\'&&after.length===RULES.confirm){e.status=\'unconfirmed\';e.knownAt=after.at(-1).date}\\n  }\\n  const latest=points.at(-1)||null,ready=closed.length>RULES.volume;\\n  const recent=closed.slice(-20),directions=recent.map((b,j)=>({b,prev:closed[closed.length-recent.length+j-1]}));\\n  const volumeReady=recent.length===20&&directions.every(({b,prev})=>prev&&valid(b.vol)&&b.vol>0);\\n  const up=volumeReady?directions.filter(x=>x.b.close>x.prev.close).reduce((s,x)=>s+x.b.vol,0):null;\\n  const down=volumeReady?directions.filter(x=>x.b.close<x.prev.close).reduce((s,x)=>s+x.b.vol,0):null;\\n  const upDownRatio=volumeReady&&down>0?up/down:null;\\n  const ret20=closed.length>20?(latest.close/closed.at(-21).close-1)*100:null;\\n  const slope=points.length>=65&&latest.ma60&&points.at(-6)?.ma60?(latest.ma60/points.at(-6).ma60-1)*100:null;\\n  let phase=\'样本不足\',tone=\'neutral\';\\n  if(closed.length>=61){\\n   if(latest.close>latest.ma20&&latest.ma20>latest.ma60&&slope>0){phase=\'需求占优 · 上涨结构\';tone=\'good\'}\\n   else if(latest.close<latest.ma20&&latest.ma20<latest.ma60&&slope<0){phase=\'供给占优 · 下跌结构\';tone=\'warn\'}\\n   else if(Math.abs(ret20)<=8){phase=\'区间震荡 · 方向待辨\'}else{phase=\'结构过渡 · 多空分歧\'}\\n  }\\n  const effort=!valid(latest?.volumeRatio)?\'成交量证据不足\':latest.volumeRatio>=1.5&&latest.spreadRatio<=.8?\'放量窄幅 · 努力与结果背离\':latest.volumeRatio>=1.5&&latest.spreadRatio>=1.2?\'放量宽幅 · 波动扩张\':latest.volumeRatio<=.8?\'缩量 · 需结合价格位置\':\'量幅未触发显著阈值\';\\n  const warnings=[];\\n  if(live.length)warnings.push(\'盘中K线仅展示，不参与结构、事件识别及验证；盘中成交量未经时段校准。\');\\n  if(!valid(latest?.volumeRatio))warnings.push(\'最近21根成交量存在缺失、零值或预热不足，量价事件识别暂停。\');\\n  return {...base,ready,reason:ready?\'\':base.reason,bars,points,events,latest,live,closedCount:closed.length,asOf:latest?.date||null,upDownRatio,ret20,slope,phase,tone,effort,warnings};\\n }\\n // Decisions use the confirmation date, never the earlier candidate date.\\n function integrate(bars,baseline){\\n  const model=analyze(bars),byDate=new Map(baseline.map(s=>[s.date,s])),confirmations=new Map(),rows=[];\\n  for(const event of model.events){\\n   if(event.status!==\'validated\'||!event.confirmAt)continue;\\n   const group=confirmations.get(event.confirmAt)||[];group.push(event);confirmations.set(event.confirmAt,group);\\n  }\\n  let active=null;\\n  for(const p of model.points){\\n   const original=byDate.get(p.date),today=confirmations.get(p.date)||[];\\n   if(today.length){\\n    const event=today.findLast(e=>!e.bullish)||today.findLast(e=>e.type!==\'Support\')||today.at(-1);\\n    active={event,index:p.index};\\n   }\\n   if(!active||p.index-active.index>=3||(!today.length&&!original))continue;\\n   const event=active.event,direction=event.bullish?\'buy\':\'sell\',evidence={event,direction,confirmationDate:event.confirmAt,confirmationClose:model.points[active.index].close};\\n   let action=\'unchanged\',reason=\'\',signal=original;\\n   if(!valid(p.volumeRatio)){reason=\'当前日有效量比不足，保留原策略，不用该证据修改信号。\'}\\n   else if(original?.type===direction){\\n    if(original.filtered){reason=\'方向一致，但原三因子过滤仍生效。\'}\\n    else {action=\'supported\';reason=original.grade===\'C\'?\'量价方向一致，仍按原规则跳过C级。\':\'量价方向一致，保留原信号。\';signal={...original,wyckoff:evidence,reason:original.reason+\'；威科夫量价支持\'};}\\n   }else if(direction===\'sell\'&&original?.type===\'buy\'&&!today.length){\\n    if(!original.filtered){action=\'filtered\';reason=\'近3个收盘观察日内已有偏弱验证，过滤反向笑脸。\';signal={...original,filtered:true,filterReason:\'威科夫偏弱，过滤笑脸\',reason:original.reason+\'；\'+reason};}\\n    else reason=\'原笑脸已被三因子过滤。\';\\n   }else if(direction===\'buy\'&&original?.type===\'sell\'){reason=\'出现偏强证据，但保留原哭脸，不阻挡退出。\';}\\n   else if(today.length){\\n    action=original?.type===\'buy\'&&!original.filtered?\'replaced\':\'added\';\\n    reason=action===\'replaced\'?\'同日偏弱验证优先，移除原笑脸并新增哭脸。\':direction===\'buy\'?\'偏强事件当日获收盘验证，新增B级笑脸。\':\'偏弱事件当日获收盘验证，新增强哭脸。\';\\n    signal={i:p.index,date:p.date,type:direction,grade:direction===\'buy\'?\'B\':\'strong\',reason,filtered:false,price:p.close,vr:p.volumeRatio,pos:p.closePosition,score:null,provisional:false,origin:\'wyckoff\',wyckoff:evidence};\\n   }else continue;\\n   if(signal)byDate.set(p.date,signal);\\n   rows.push({date:p.date,...evidence,action,reason,signal:signal||null,events:today.length?today:[event]});\\n  }\\n  return {signals:[...byDate.values()].sort((a,b)=>a.date.localeCompare(b.date)),rows,model};\\n }\\n const api={analyze,integrate,RULES,LABELS};if(typeof module===\'object\'&&module.exports)module.exports=api;else root.WyckoffEngine=api;\\n})(typeof globalThis!==\'undefined\'?globalThis:this);\\n", "wyckoff-views.js": "\'use strict\';\\nconst WY_TRIANGLE=\'<span class=\\"wy-triangle\\" aria-label=\\"威科夫量价支持\\">▲</span>\';\\nconst WY_ACTIONS={added:\'新增信号\',supported:\'原信号获支持\',filtered:\'过滤笑脸\',replaced:\'移除笑脸，新增哭脸\',unchanged:\'原策略不变\'};\\nconst WY_STATUSES={pending:\'待验证\',validated:\'已验证\',failed:\'已失效\',unconfirmed:\'3根内未验证\'};\\nfunction wyckoffEventReason(e){\\n const level=num(e.level,3),close=num(e.close,3),low=num(e.low,3),high=num(e.high,3),prior=`前${e.window}日`;\\n const reasons={\\n  Support:`${prior}支撑 ${level} 有 ${e.touches} 次分散触及。本日低点 ${low} 接近支撑，下影承接后收于 ${close}。`,\\n  Spring:`低点 ${low} 跌穿${prior}支撑 ${level}，收盘 ${close} 收回区间。`,\\n  SOS:`放量扩幅，收盘 ${close} 突破${prior}阻力 ${level}，收在当日振幅上部。`,\\n  LPS:`${e.parent} 出现 SOS。低点 ${low} 缩量回踩原阻力 ${level}，收盘 ${close} 守住该位。`,\\n  UT:`高点 ${high} 上穿${prior}阻力 ${level}，收盘 ${close} 回落至区间内。`,\\n  SOW:`放量扩幅，收盘 ${close} 跌穿${prior}支撑 ${level}，收在当日振幅下部。`,\\n  Test:`${e.parent} 出现 Spring。低点 ${low} 高于弹簧低点，缩量测试支撑 ${level} 后收于 ${close}。`\\n };\\n return `${reasons[e.type]} 量比 ${num(e.volumeRatio)}×，振幅比 ${num(e.spreadRatio)}×，收盘位置 ${num(e.closePosition*100,0)}%。`;\\n}\\nfunction wyckoffObservation(e){\\n if(e.parentFailed)return `${e.knownAt} 前置形态已失效。`;\\n const pass=`收盘${e.bullish?\'高于\':\'低于\'} ${num(e.trigger,3)}`;\\n if(e.status===\'validated\')return `${e.confirmAt} 收盘 ${num(e.observationClose,3)} ${e.bullish?\'高于\':\'低于\'}验证价 ${num(e.trigger,3)}。`;\\n if(e.status===\'failed\')return `${e.knownAt} 收盘 ${num(e.observationClose,3)} ${e.bullish?\'跌破\':\'升破\'}失效价 ${num(e.invalidLevel,3)}。`;\\n const conditions=e.parent?`前置形态通过验证，且${pass}`:pass;\\n return e.status===\'unconfirmed\'?`${e.knownAt} 观察期结束，验证条件未达成（${conditions}）。`:`观察接下来最多3根收盘线，验证条件为${conditions}。`;\\n}\\nfunction backtestSignalTable(r){\\n const adjustments=new Map((r.wyckoff?.rows||[]).map(row=>[row.date,row]));\\n const orders=new Map((r.orders||[]).map(order=>[order.signal,order]));\\n const rows=[...r.signals,...(r.provisionalSignals||[])].sort((a,b)=>a.date.localeCompare(b.date)).map(s=>{\\n  const event=adjustments.get(s.date)?.event;\\n  const order=orders.get(s.date);\\n  const outcome=order?`<div class=\\"table-sub\\">${order.date?esc(order.date)+\' · \':\'\'}${esc(order.status)} · ${esc(order.reason)}</div>`:\'\';\\n  const reason=event?`<div class=\\"table-sub\\">${esc(event.label)} · ${esc(event.date)}<br>${esc(wyckoffEventReason(event))} ${esc(wyckoffObservation(event))}</div>`:\'\';\\n  return `<tr><td>${esc(s.date)} ${s.provisional?\'盘中未确认\':\'收盘\'}</td><td>${face(s)} ${s.wyckoff?WY_TRIANGLE:\'\'}</td><td class=\\"num\\">${num(s.pos)} / ${num(s.vr)}</td><td class=\\"num\\">${num(s.score)}${s.origin===\'wyckoff\'?\'（威科夫新增）\':s.score===null?\'（资金缺失）\':\'\'}</td><td class=\\"wy-evidence-text\\">${esc(s.reason)}${reason}${outcome}</td></tr>`;\\n }).join(\'\');\\n return `<div class=\\"table-wrap\\"><table class=\\"wy-backtest-table\\"><thead><tr><th>形成时间</th><th>信号</th><th>POS / 量比</th><th>三因子分</th><th>触发依据</th></tr></thead><tbody>${rows||\'<tr><td colspan=\\"5\\" class=\\"empty\\">当前区间没有笑哭脸研究信号。</td></tr>\'}</tbody></table></div>`;\\n}\\nfunction wyckoffResearchTable(r){\\n const model=r.wyckoff?.model||WyckoffEngine.analyze(E.series(data(),asset().code),{end:bt.end});\\n const events=model.events.filter(e=>e.date>=bt.start&&e.date<=bt.end).reverse();\\n const rows=events.map(e=>`<tr><td><button class=\\"text-button\\" onclick=\\"focusBacktestDate(\'${esc(e.date)}\')\\" aria-label=\\"定位量价形态 ${esc(e.date)}\\">${esc(e.date)}</button></td><td>${esc(e.label)}<div class=\\"table-sub\\">${e.bullish?\'偏强\':\'偏弱\'}</div></td><td>${pill(WY_STATUSES[e.status],e.status===\'validated\'?\'good\':e.status===\'failed\'?\'warn\':\'neutral\')}<div class=\\"table-sub\\">${e.knownAt!==e.date?esc(e.knownAt):\'—\'}</div></td><td class=\\"wy-evidence-text\\">${esc(wyckoffEventReason(e))} ${esc(wyckoffObservation(e))}</td></tr>`).join(\'\');\\n const message=model.ready?\'当前区间没有识别到符合规则的量价形态。\':model.reason;\\n return `<div class=\\"panel-head\\"><h2>威科夫量价形态与理由</h2><span class=\\"small muted\\">${bt.wyckoff?\'因子已启用\':\'形态观察 · 因子已关闭\'}</span></div><div class=\\"table-wrap\\"><table class=\\"wy-backtest-table\\"><thead><tr><th>形态日</th><th>形态与方向</th><th>状态 / 观察日</th><th>触发理由与验证条件</th></tr></thead><tbody>${rows||`<tr><td colspan=\\"4\\" class=\\"empty\\">${esc(message)}</td></tr>`}</tbody></table></div>${model.warnings.length?`<div class=\\"panel-note\\">${esc(model.warnings.join(\' \'))}</div>`:\'\'}`;\\n}\\nfunction wyckoffFactorControl(){\\n return \'<label class=\\"check-row\\"><input type=\\"checkbox\\" id=\\"bt-wyckoff\\" \'+(bt.wyckoff?\'checked\':\'\')+\' onchange=\\"toggleBacktestWyckoff(this.checked)\\">威科夫量价因子</label><p class=\\"small muted wy-control-note\\">按收盘验证新增或过滤信号；\'+WY_TRIANGLE+\' 标记获量价支持的笑哭脸。</p>\';\\n}\\nfunction toggleBacktestWyckoff(enabled){\\n const old=document.getElementById(\'bt-wyckoff\'),top=old?.getBoundingClientRect().top;\\n bt.wyckoff=!!enabled;render();\\n const current=document.getElementById(\'bt-wyckoff\');\\n if(current&&Number.isFinite(top))window.scrollBy(0,current.getBoundingClientRect().top-top);\\n current?.focus({preventScroll:true});\\n}\\nfunction wyckoffEvidencePanel(r){\\n const explanation=\'<details class=\\"wy-rule\\"><summary>查看威科夫信号规则</summary><p>优先检查前40根收盘K线的区间，再检查前20根的局部结构。穿越幅度随近期真实波幅调整，量比与振幅比使用此前20根。形态候选、失效与未验证记录可在「研究信号」查看。候选出现后最多观察3根收盘K线，验证日须有有效量比。</p><p>确认当天可新增B级笑脸或强哭脸。同向原信号保留并加蓝色三角；偏弱验证可替换当日笑脸，或过滤随后两根收盘K线的反向笑脸。新验证覆盖旧方向，同日冲突偏弱优先。原哭脸不被偏强证据取消；三因子已过滤的买入、C级跳过及六ETF买入门槛继续生效。</p><p>候选日与验证日分别展示。新增信号从验证日收盘后生效，按所选模型在下一根已收盘日线模拟成交。盘中、未验证和已失效事件不产生因子交易。数值阈值是研究规则。</p></details>\';\\n const w=r.wyckoff;\\n if(!bt.wyckoff||!w)return panel(\'威科夫量价 · 买卖信号明细\',\'<div class=\\"panel-body\\"><p class=\\"small muted\\">勾选研究参数中的“威科夫量价因子”，查看逐日买卖证据和信号变更。</p>\'+explanation+\'</div>\',\'\',\'wy-backtest-panel\');\\n const counts={added:0,filtered:0,supported:0};\\n for(const row of w.rows){if(row.action===\'replaced\'){counts.added++;counts.filtered++;}else if(row.action in counts)counts[row.action]++;}\\n const orders=new Map((r.orders||[]).map(o=>[o.signal,o]));\\n const rows=w.rows.slice().reverse().map(row=>{\\n  const e=row.event,order=orders.get(row.date);\\n  const name=row.direction===\'buy\'?\'偏强 · 买入依据\':\'偏弱 · 卖出依据\';\\n  const status=order?esc(order.status)+\' · \'+esc(order.reason):\'—\';\\n  return \'<tr><td><button class=\\"text-button\\" onclick=\\"focusBacktestDate(\\\\\'\'+esc(row.date)+\'\\\\\')\\" aria-label=\\"定位威科夫信号 \'+esc(row.date)+\'\\">\'+esc(row.date)+\'</button></td><td>\'+esc(name)+\'<div class=\\"table-sub\\">\'+esc(e.label)+\'</div></td><td>\'+esc(e.date)+\'<div class=\\"table-sub\\">验证 \'+esc(row.confirmationDate)+\'</div></td><td>\'+pill(WY_ACTIONS[row.action],row.action===\'filtered\'||row.action===\'replaced\'?\'warn\':\'neutral\')+(row.signal?.wyckoff?\' \'+WY_TRIANGLE:\'\')+\'<div class=\\"table-sub\\">\'+status+\'</div></td><td class=\\"wy-evidence-text\\">\'+esc(wyckoffEventReason(e))+\' \'+esc(wyckoffObservation(e))+(row.events.length>1?\' 同日确认：\'+row.events.map(x=>esc(x.type)+\' \'+esc(x.date)).join(\'、\')+\'。\':\'\')+\' \'+esc(row.reason)+\'</td></tr>\';\\n }).join(\'\');\\n return panel(\'威科夫量价 · 买卖信号明细\',\'<div class=\\"panel-body\\"><div class=\\"wy-counts\\">\'+pill(\'新增 \'+counts.added,\'good\')+\' \'+pill(\'移除 / 过滤 \'+counts.filtered,\'warn\')+\' \'+pill(\'同向支持 \'+counts.supported)+\' <span class=\\"small muted\\">按当前回测区间统计 · 点击日期定位K线</span></div>\'+(!w.model.ready?\'<p class=\\"small muted\\">\'+esc(w.model.reason)+\'</p>\':\'\')+explanation+\'</div><div class=\\"table-wrap\\"><table class=\\"wy-backtest-table\\"><thead><tr><th>信号日</th><th>量价方向 / 事件</th><th>候选日 / 验证日</th><th>策略处理 / 模拟订单</th><th>量价证据与理由</th></tr></thead><tbody>\'+(rows||\'<tr><td colspan=\\"5\\" class=\\"empty\\">本区间没有可用于调整信号的已验证事件。</td></tr>\')+\'</tbody></table></div>\',\'\',\'wy-backtest-panel\');\\n}\\n", "wyckoff.css": ".wy-triangle{color:#2772ea;font-weight:700}.wy-control-note{margin:-6px 0 12px;line-height:1.65}.wy-backtest-panel{margin-top:18px;min-width:0}.wy-counts{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.wy-rule{font-size:12px;line-height:1.8;color:var(--muted);margin-top:12px}.wy-rule summary{cursor:pointer;color:var(--teal)}.wy-rule p{margin-top:8px}.wy-backtest-table{min-width:760px}.wy-backtest-table .wy-evidence-text{white-space:normal;min-width:250px;line-height:1.8}.wy-backtest-table td:nth-child(4):not(.wy-evidence-text){white-space:normal;min-width:126px}.wy-backtest-table .text-button:focus-visible{outline:2px solid #2772ea;outline-offset:3px}[data-theme=polymarket] .wy-triangle{color:#6fa6ff}\\n", "stock-research.js": "/* Company evidence and conservative readings; independent of signals/backtest inputs. */\\nconst StockResearch=(()=>{\\n const labels={pingan:\'平安证券资金查询\',futu_capital:\'富途资金异动\',ifind:\'同花顺经营与披露\',futu_news:\'富途新闻\'};\\n const rows=value=>Array.isArray(value)?value:[];\\n const available=p=>p?.data&&typeof p.data===\'object\'?p.data:null;\\n function evidence(record){const raw=record?.research_evidence;return raw?.version===1?raw:{providers:{}}}\\n function facts(record){return rows(available(evidence(record).providers?.ifind)?.facts).filter(f=>f&&typeof f.label===\'string\').slice(0,60)}\\n function news(record){return rows(available(evidence(record).providers?.futu_news)?.items).filter(n=>n&&typeof n.title===\'string\').slice(0,10)}\\n function eventCue(item){\\n  const text=item.title+\' \'+(item.text||\'\');\\n  const negative=/下滑|下降|预亏|亏损扩大|减持|诉讼|处罚|终止|取消订单|调查|降级|下调|decline|downgrade|lawsuit/i.test(text);\\n  const positive=/增长|增持|回购|中标|订单增加|量产|交付|上调|获批|profit growth|upgrade|buyback/i.test(text);\\n  const uncertain=/拟|计划|传闻|网传|或将|辟谣|否认|未获|未经证实|rumou?r|denies|plans? to/i.test(text);\\n  const topic=/订单|产品|交付|量产|客户/.test(text)?\'产品与订单\':/财报|业绩|营收|利润|盈利/.test(text)?\'经营业绩\':/回购|增持|减持|解禁/.test(text)?\'股本与治理\':\'公司动态\';\\n  const transmission={\\n   \'产品与订单\':[\'产品验证或交付可能影响未来收入与毛利，但技术路线、客户认证与商业订单处在不同阶段。\',\'核对是否有正式合同、交付批次、对应收入占比及回款；不能将研发合作直接计作收入。\'],\\n   \'经营业绩\':[\'业绩信息可能改变盈利兑现预期；收入、利润与经营现金应在同一报告期交叉验证。\',\'核对同比与环比、累计与单季、主营与一次性收益，并检查现金流是否同步。\'],\\n   \'股本与治理\':[\'回购、增持、减持或解禁可能改变股票供给与治理预期，影响取决于规模和实际执行。\',\'核对拟议/完成状态、金额或股数、占总股本/流通股比例、执行期限及后续披露。\'],\\n   \'公司动态\':[\'这条信息与公司有关，但对经营与估值的传导仍需具体事实支持。\',\'先核对原文涉及的业务、事项范围与时间，再判断是否改变现有研究假设。\']};\\n  return {direction:uncertain||positive===negative?\'neutral\':positive?\'bullish\':\'bearish\',topic,\\n   impact:transmission[topic][0],verify:transmission[topic][1],\\n   limitation:uncertain?\'计划、否认或未确认措辞，暂不判断兑现方向\':\'仅为标题/摘要措辞线索，须核对原文适用范围\'};\\n }\\n function digest(record){\\n  const events=news(record).map(n=>({...n,...eventCue(n)})),positive=events.filter(n=>n.direction===\'bullish\').length,negative=events.filter(n=>n.direction===\'bearish\').length;\\n  const direction=!events.length?\'missing\':positive&&negative?\'neutral\':positive?\'bullish\':negative?\'bearish\':\'neutral\';\\n  return {events,direction,positive,negative,label:{missing:\'近期公司新闻未取得\',neutral:\'事件线索分化 / 待核实\',bullish:\'偏正面事件线索\',bearish:\'偏负面事件线索\'}[direction],\\n   summary:!events.length?\'没有可核验的近期新闻，不能判断消息面方向。\':`${events.length}条去重公司新闻中，${positive}条包含正向措辞、${negative}条包含负向措辞。${positive&&negative?\'正负线索同时存在，保持中性。\':\'方向仅用于定位原文，尚未核实对收入、利润和现金流的实际影响。\'}`};\\n }\\n function checks(c){\\n  const f=c.f||{},valid=Number.isFinite,fs=facts(c.r),has=key=>fs.find(x=>x.key===key);\\n  if(c.a.type===\'etf\')return [];\\n  const tech=(c.a.market||\'CN\')===\'CN\'&&/科技|芯片|半导体|通信|光|算力|AI|人工智能|新能源|锂|云|软件|电子|存储|机器人|数据/i.test([c.a.industry,c.a.topic,c.a.name].join(\' \'));\\n  const checks=[\\n   {title:\'增长与估值兑现\',ready:valid(f.pe)||valid(f.ps),warn:valid(f.pe)&&f.pe>60&&valid(f.revenueGrowth)&&f.revenueGrowth<20,\\n    text:`PE（TTM）${valid(f.pe)?f.pe.toFixed(1)+\'倍\':\'未返回\'}，PS（TTM）${valid(f.ps)?f.ps.toFixed(1)+\'倍\':\'未返回\'}；${f.period||\'报告期未返回\'}收入同比${valid(f.revenueGrowth)?f.revenueGrowth.toFixed(1)+\'%\':\'未返回\'}。`,\\n    next:\'比较同一细分行业的增长、毛利率及估值；历史累计同比不用于计算前瞻 PEG。PE>60 且收入增长<20%仅为本页关注阈值。\'},\\n   {title:\'利润到现金的转换\',ready:valid(f.operatingCash),warn:valid(f.operatingCash)&&(f.operatingCash<0||f.profit>0&&valid(f.cashRatio)&&f.cashRatio<.8),\\n    text:valid(f.operatingCash)?`经营现金${f.operatingCash<0?\'为负\':\'为正\'}，现金/净利润${valid(f.cashRatio)?f.cashRatio.toFixed(2)+\'倍\':\'不可比 / 未返回\'}；自由现金流${valid(f.freeCashFlow)?(f.freeCashFlow<0?\'为负\':\'为正\'):\'未返回\'}。`:\'经营现金、利润及资本开支尚未形成同报告期证据。\',\\n    next:\'同报告期核对应收、存货与资本开支；负现金流需区分投入扩张和回款恶化。\'},\\n   {title:\'研发与股份支付\',ready:!!has(\'rd_capitalization\')||!!has(\'sbc\'),warn:false,\\n    text:[has(\'rd_capitalization\')?\'已取得研发资本化字段\':\'研发资本化比例未返回\',has(\'sbc\')?\'已取得股份支付字段\':\'股份支付费用未返回\'].join(\'；\')+\'。\',\\n    next:\'核对资本化会计政策及同行差异；GAAP 净利润已含股份支付费用时，不重复扣减。\'},\\n   {title:\'资本效率\',ready:!!has(\'roic\')||valid(f.roe),warn:false,\\n    text:has(\'roic\')?`已取得 ROIC：${has(\'roic\').value} ${has(\'roic\').unit}。`:`ROIC 未返回；ROE ${valid(f.roe)?f.roe.toFixed(1)+\'%\':\'未返回\'}不能直接替代 ROIC。`,\\n    next:\'将资本效率与资本成本、研发和扩产周期比较；缺少同业或资本成本时不判定高低估。\'},\\n   {title:tech?\'科技概念与商业化\':\'产品与业务兑现\',ready:!!has(\'business_share\')||!!has(\'segments\'),warn:false,\\n    text:has(\'business_share\')||has(\'segments\')?\'已有主营收入构成或占比字段，见业务证据及其报告期。\':\'尚未取得产品收入占比、商业化收入或主营构成，不能把概念热度当作订单收入。\',\\n    next:\'从公告核实产品验证→交付→收入确认→现金回款；战略合作及研发计划保持待验证。\'},\\n   {title:\'供给与治理压力\',ready:!!c.events?.length||!!available(evidence(c.r).providers?.ifind)?.notices?.length,warn:false,\\n    text:\'从减持、解禁、关联交易和客户集中度等披露定位风险；未披露数值不估计。\',\\n    next:\'核对实际规模、占流通股比例、执行日期和进展；标题中的“拟减持”不等于已完成。\'}\\n  ];\\n  return checks.map(x=>({...x,tech,status:!x.ready?\'缺少证据\':x.warn?\'需关注\':\'继续核对\'}));\\n }\\n return {labels,evidence,facts,news,eventCue,digest,checks};\\n})();\\nfunction stockResearchProvider(c,key){return StockResearch.evidence(c.r).providers?.[key]||{}}\\nfunction stockResearchData(c,key){return stockResearchProvider(c,key).data||{}}\\nfunction researchTimestamp(value){return esc(typeof value===\'string\'?value.replace(\'T\',\' \').slice(0,19):\'未返回\')}\\nfunction stockResearchActions(c){\\n if(c.a.type===\'etf\')return \'\';\\n const job=typeof localStatus===\'undefined\'?{}:localStatus?.research_jobs?.[c.a.code]||{},enabled=typeof hasLocalServer!==\'undefined\'&&hasLocalServer&&mode===\'local\';\\n return `<button class=\\"btn primary\\" onclick=\\"refreshStockResearch(\'${esc(c.a.code)}\')\\" ${!enabled||job.status===\'loading\'?\'disabled\':\'\'}>${job.status===\'loading\'?\'研究证据读取中…\':\'补充 / 刷新公司研究\'}</button>`;\\n}\\nasync function refreshStockResearch(code){\\n try{await requestLocalPost(\'/api/research/refresh\',{code});await connectLocal();toast(\'正在补充该股票的独立研究证据\')}catch(e){toast(\'研究刷新失败：\'+e.message)}\\n}\\nfunction stockResearchOverview(c){\\n if(c.a.type===\'etf\')return `<div class=\\"notice panel-space\\">ETF 研究继续使用成分持仓、净值与申赎证据；经营、产品和科技估值模型仅适用于公司。</div>`;\\n const evidence=StockResearch.evidence(c.r),digest=StockResearch.digest(c.r),checks=StockResearch.checks(c),warn=checks.filter(x=>x.warn),facts=StockResearch.facts(c.r),job=typeof localStatus===\'undefined\'?{}:localStatus?.research_jobs?.[c.a.code]||{};\\n const adopted=Object.values(evidence.providers||{}).filter(p=>p.data).length;\\n return `<section class=\\"panel company-research panel-space\\" aria-label=\\"公司研究摘要\\"><div class=\\"panel-head\\"><div><h2>公司研究摘要</h2><p class=\\"small muted\\">经营兑现 × 资金行为 × 事件证据</p></div>${stockResearchActions(c)}</div>\\n <div class=\\"company-summary-grid\\"><article><span class=\\"small muted\\">经营与估值</span><h3>${warn.length?warn.length+\'项需要进一步核对\':\'先核对经营兑现\'}</h3><p>${esc(warn[0]?.text||checks[0]?.text||\'经营证据尚未返回\')}</p><small>财务报告期 ${esc(c.f.period||\'未返回\')} · 估值时点 ${researchTimestamp(c.f.valuation_date)}</small></article>\\n <article><span class=\\"small muted\\">公司事件摘要</span><h3>${esc(digest.label)}</h3><p>${esc(digest.summary)}</p>${digest.events[0]?`<p><strong>最新关注：</strong>${esc(digest.events[0].title)}</p>`:\'\'}<small>最新新闻 ${researchTimestamp(digest.events[0]?.published_at)} · 规则摘要，非独立事实鉴定</small></article>\\n <article><span class=\\"small muted\\">证据完整性</span><h3>${adopted} / 4 类来源有返回</h3><p>${facts.length}项业务/财务字段，${digest.events.length}条公司新闻。${Object.values(evidence.providers||{}).some(p=>p.status===\'retained\')?\'本轮部分来源失败，正在展示带原日期的旧证据。\':\'数据覆盖不等于研究结论可信度。\'}</p><small>最近读取 ${researchTimestamp(evidence.checked_at)}${job.result===\'failed\'?\' · 本轮所有来源均未取得新证据\':\'\'}</small></article></div>\\n ${job.status===\'error\'?`<p class=\\"notice\\" role=\\"alert\\">${esc(job.error)}</p>`:\'\'}\\n <details class=\\"company-source-details\\"><summary>来源连接、缺口与证据日期</summary><div class=\\"company-source-grid\\">${Object.entries(StockResearch.labels).map(([key,label])=>{\\n  const p=stockResearchProvider(c,key),d=p.data,asof=d?.as_of||(d?.time_range||d?.requested_range?.start&&d.requested_range.start+\' — \'+d.requested_range.end);\\n  const status={ok:\'已返回\',partial:\'部分字段返回\',retained:\'失败，保留旧证据\',skipped:\'跳过\',failed:\'失败\'}[p.status]||\'尚未读取\';\\n  return `<article><strong>${esc(label)}</strong><span>${esc(status)}</span><p>${p.error?esc(p.error):d?.basis?esc(d.basis):\'点击补充研究读取此来源。\'}</p>${d?.errors?`<p>${Object.entries(d.errors).map(([k,v])=>esc(k+\'：\'+v)).join(\'；\')}</p>`:\'\'}<small>证据日期 ${esc(asof||\'未返回；不得视为当日数据\')}<br>读取 ${researchTimestamp(p.data_checked_at||p.checked_at)}</small></article>`;\\n }).join(\'\')}</div></details><div class=\\"panel-note\\">仅为公开信息研究。新闻摘要与经营核对由规则生成，不构成投资建议；当前证据不回填历史回测。</div></section>`;\\n}\\nfunction stockResearchFactTable(c,keys){\\n const rows=StockResearch.facts(c.r).filter(f=>keys.includes(f.key));\\n if(!rows.length)return \'<div class=\\"empty\\">该类结构化经营证据尚未返回；原有财报及下方验证框架继续保留。</div>\';\\n return `<div class=\\"table-wrap\\"><table class=\\"wrap-table\\"><thead><tr><th>证据字段</th><th>供应商原值 / 单位</th><th>报告期 / 披露日期</th><th>来源</th></tr></thead><tbody>${rows.map(f=>`<tr><td>${esc(f.label)}</td><td class=\\"company-fact-value\\">${esc(f.value)}${f.kind===\'text\'?\'\':\' · \'+esc(f.unit||\'单位未返回\')}${f.currency?\' · \'+esc(f.currency):\'\'}</td><td>${esc(f.period)}<br><small>${esc(f.notice_date||\'披露日期未返回\')}</small></td><td>${f.url?sourceLink(f.url,f.source||\'原文\'):esc(f.source||\'同花顺 iFinD\')+\' · 原文链接未返回\'}</td></tr>`).join(\'\')}</tbody></table></div>`;\\n}\\nfunction stockResearchNews(c,includeNotices=false){\\n const digest=StockResearch.digest(c.r),notices=Array.isArray(stockResearchData(c,\'ifind\').notices)?stockResearchData(c,\'ifind\').notices.filter(n=>n&&typeof n.title===\'string\'):[],events=includeNotices?[...notices.map(n=>({...n,direction:\'neutral\',topic:\'公告检索\',limitation:\'检索片段不等于公告全文，核对原文\'})),...digest.events]:digest.events;\\n if(!events.length)return \'<div class=\\"empty\\">未取得该公司可核验的近期新闻或公告；不据此判断“没有事件风险”。</div>\';\\n return `<div class=\\"company-event-list\\">${events.slice(0,18).map(n=>`<article><div class=\\"chip-line\\">${pill(esc(n.topic||\'公司动态\'))}${pill({bullish:\'偏正面措辞\',bearish:\'偏负面措辞\',neutral:\'待核实\'}[n.direction]||\'待核实\',n.direction===\'bearish\'?\'warn\':\'neutral\')}<small>${researchTimestamp(n.published_at)} · ${esc(n.source||\'富途新闻\')}</small></div><h3>${sourceLink(n.url,n.title)}</h3>${typeof n.text===\'string\'&&n.text?`<p>${esc(n.text.slice(0,500))}</p>`:\'\'}${n.impact?`<p><strong>潜在传导：</strong>${esc(n.impact)}</p><p><strong>下一步验证：</strong>${esc(n.verify)}</p>`:\'\'}<small>${esc(n.limitation||\'仅为线索，需核对原文\')}</small></article>`).join(\'\')}</div>`;\\n}\\nfunction stockResearchCapital(c){\\n const pingan=stockResearchData(c,\'pingan\'),futu=stockResearchData(c,\'futu_capital\'),m=pingan.metrics||{},direction=data().capital_flow_direction||{};\\n const cleanCode=value=>(String(value||\'\').match(/\\\\d{6}/)||[])[0],stock=(direction.stocks||[]).find(x=>cleanCode(x.stockcode||x.innercode)===c.a.code);\\n const market=direction.market||{},numberValue=value=>{const n=parseFloat(String(value??\'\').replace(/,/g,\'\'));return Number.isFinite(n)?n:null},sh=numberValue(market.shprice),pre=numberValue(market.precloseprice),indexChange=sh!==null&&pre>0?(sh/pre-1)*100:null,net=numberValue(market.netinflow);\\n const alignment=net===null||indexChange===null?\'市场价量方向证据不足\':indexChange>0&&net<0?\'指数上涨、主力净流出：价资背离\':indexChange<0&&net>0?\'指数下跌、主力净流入：逆向承接候选\':indexChange>=0&&net>=0?\'指数与主力资金同向偏强\':\'指数与主力资金同向偏弱\';\\n const raw=value=>value===null||value===undefined||value===\'\'?\'—\':esc(String(value)),plates=(direction.plates||[]).slice(0,6),daily=(direction.daily||[]).slice(0,5);\\n const stockRead=stock?`接口榜单返回 ${esc(stock.stockname||c.a.name)}；净流入 ${raw(stock.netinflow)}，净流入率 ${raw(stock.netinrate)}，区间涨跌 ${raw(stock.periodupdownrate)}。`:\'该股未出现在本次接口返回的个股榜单中；这不代表净流入为零，也不据此判断资金中性。\';\\n const plateHtml=plates.length?`<details class=\\"company-source-details\\"><summary>行业 / 地域 / 概念资金前列（接口原序）</summary><div class=\\"company-source-grid\\">${plates.map(x=>{const type=({1:\'行业\',3:\'地域\',4:\'概念\'})[x.platetype]||\'板块\';return `<article><strong>${esc(x.platename||\'未命名板块\')}</strong><span>${type} · 净流入 ${raw(x.netinflow)}</span><p>净流入率 ${raw(x.netinrate)}；区间涨跌 ${raw(x.periodupdownrate)}</p></article>`}).join(\'\')}</div></details>`:\'\';\\n const directionHtml=direction.method===\'main-capital-flow-direction-v1\'?`<div class=\\"evidence-metrics\\"><div><small>全市场主力净流入</small><strong>${raw(market.netinflow)}</strong></div><div><small>上证点位 / 涨跌</small><strong>${raw(market.shprice)} / ${change(indexChange)}</strong></div><div><small>个股榜单净流入</small><strong>${stock?raw(stock.netinflow):\'未进入返回榜单\'}</strong></div><div><small>个股净流入率 / 区间涨跌</small><strong>${stock?raw(stock.netinrate)+\' / \'+raw(stock.periodupdownrate):\'—\'}</strong></div></div><div class=\\"company-check-grid\\"><article class=\\"${/背离|偏弱/.test(alignment)?\'attention\':\'\'}\\"><div>${pill(/背离|偏弱/.test(alignment)?\'需关注\':\'继续核对\',/背离|偏弱/.test(alignment)?\'warn\':\'neutral\')}</div><h3>${esc(alignment)}</h3><p>${stockRead}</p><small>全市场方向用于判断环境，个股榜单用于定位异常；两者不能替代逐日资金分类。</small></article><article><div>${pill(\'近5期结构\',\'neutral\')}</div><h3>大中小单的对手关系</h3><p>${daily.length?daily.map(x=>`${esc(String(x.date||\'日期缺失\'))} 主力${raw(x.mainnetinflow)}（超大${raw(x.superlarge)} / 大单${raw(x.large)} / 中单${raw(x.middle)} / 小单${raw(x.small)}）`).join(\'；\'):\'当前暂无数据\'}</p><small>金额字段保持供应商原始单位，不重复换算；主力分类是成交统计，不等于机构真实账户。</small></article></div>${plateHtml}<p class=\\"small muted\\">牛股王 · 数据时点 ${researchTimestamp(direction.as_of||direction.fetched_at)}。${esc(direction.coverage_note||\'未返回的行保持缺失。\')}${direction.retained?\' 本轮连接失败，保留旧快照。\':\'\'}${direction.error?\' 失败详情：\'+esc(direction.error):\'\'}</p>`:`<p class=\\"notice\\">全市场主力资金方向当前暂无数据${direction.error?\'：\'+esc(direction.error):\'；请刷新行情后重试\'}。</p>`;\\n const pinganHtml=pingan.metrics?`<h3>平安证券 · 个股大单分类</h3><div class=\\"evidence-metrics\\"><div><small>主力分类净额</small><strong>${billions(m.main_net_inflow,\'CNY\')}</strong></div><div><small>超大单 / 大单</small><strong>${billions(m.super_large_net_inflow,\'CNY\')} / ${billions(m.large_net_inflow,\'CNY\')}</strong></div></div><p class=\\"small muted\\">行情时间 ${researchTimestamp(pingan.as_of)}${pingan.time_missing?\'；缺少资金观察时间，本数值不计入当日或连续净流入。\':\'\'}</p>`:\'<p class=\\"muted\\">平安证券资金分类尚未返回。</p>\';\\n const futuHtml=futu.content?`<h3>富途 · 最近7个自然日资金异动</h3><p class=\\"small muted\\">${esc(futu.time_range||\'请求窗口 \'+futu.requested_range?.start+\' — \'+futu.requested_range?.end)}</p><div class=\\"company-capital-original\\">${esc(futu.content)}</div>`:\'<p class=\\"muted\\">富途资金分布/经纪商、流向与卖空异动尚未取得。查看来源详情中的 CLI 或权限提示。</p>\';\\n const conclusion=stock?\'该股进入本轮资金榜单，先把净流入方向与同期价格、成交量和近5/20日逐日大单净额交叉验证；若价格上涨但个股及市场主力净流出，优先作为筹码分歧而非趋势确认。\':\'当前只有市场环境与既有逐日资金证据，不能给该股补造实时主力方向。\';\\n return `<div class=\\"panel-body\\"><h3>全市场主力方向 × 个股资金分类 × 异动线索</h3>${directionHtml}${pinganHtml}${futuHtml}<h3>深度结论与反证</h3><p>${conclusion}</p><p class=\\"small muted\\">供应商原文保留各类“无异动”结论。资金分类、卖空成交、ETF申赎与公司经营现金流不能互相替代；不同供应商金额不直接相加。</p><div class=\\"panel-note\\">数据来源：牛股王 | 更多指标：App端/PC端 https://www.stockhn.com/#/appDownload<br><br>以上内容由AI生成，不构成投资建议，请仔细甄别。</div></div>`;\\n}\\nfunction stockResearchHype(c){\\n const checks=StockResearch.checks(c);\\n return `<div class=\\"panel-body\\"><h3>${checks[0]?.tech?\'科技炒作与基本面验证\':\'经营与估值验证\'}</h3><p class=\\"small muted\\">概念→产品→收入→现金回款逐步验证。缺少同业估值、前瞻盈利或商业化收入时，不输出“高估/低估”断言、目标价或修复概率。</p><div class=\\"company-check-grid\\">${checks.map(x=>`<article class=\\"${x.warn?\'attention\':\'\'}\\"><div>${pill(x.status,x.warn?\'warn\':\'neutral\')}</div><h3>${esc(x.title)}</h3><p>${esc(x.text)}</p><small><strong>下一步：</strong>${esc(x.next)}</small></article>`).join(\'\')}</div></div>`;\\n}\\nfunction stockResearchDimension(c,index){\\n if(c.a.type===\'etf\')return \'\';\\n const parts=[\\n  ()=>panel(\'主营产品与产业兑现证据\',stockResearchFactTable(c,[\'industry\',\'business\',\'products\',\'segments\',\'business_share\'])+`<div class=\\"panel-body\\"><h3>最近产品 / 订单线索</h3>${stockResearchNews(c)}</div>`),\\n  ()=>panel(\'增长、现金与资本效率补充\',stockResearchFactTable(c,[\'revenue_growth\',\'profit_growth\',\'gross_margin\',\'operating_cash\',\'capex\',\'roic\',\'rd_capitalization\',\'sbc\'])+stockResearchHype(c)),\\n  ()=>panel(\'估值兑现与科技概念核对\',stockResearchHype(c)+stockResearchFactTable(c,[\'segments\',\'business_share\',\'roic\',\'rd_capitalization\',\'sbc\'])),\\n  ()=>panel(\'资金异动与交易分类补充\',stockResearchCapital(c)),\\n  ()=>panel(\'量价与事件的交叉验证\',`<div class=\\"panel-body\\"><p>量价和信号由原有收盘规则计算；下方事件单独保留发布时间，不用于回填或解释发布前的信号。</p>${stockResearchNews(c)}</div>`),\\n  ()=>panel(\'公司事件语气与经营兑现\',`<div class=\\"panel-body\\"><h3>${esc(StockResearch.digest(c.r).label)}</h3><p>${esc(StockResearch.digest(c.r).summary)}</p>${stockResearchNews(c)}</div>`),\\n  ()=>panel(\'公司新闻与公告原文核对\',`<div class=\\"panel-body\\">${stockResearchNews(c,true)}</div>`)\\n ];return parts[index]?.()||\'\';\\n}\\n", "stock-research.css": ".company-summary-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:0}.company-summary-grid>article{padding:22px;border-right:1px solid var(--line);min-width:0}.company-summary-grid>article:last-child{border:0}.company-summary-grid h3{font-size:18px;margin:10px 0}.company-summary-grid p,.company-source-grid p,.company-check-grid p{line-height:1.75;margin:10px 0;font-size:13px}.company-summary-grid small,.company-check-grid small,.company-source-grid small{color:var(--muted);font-size:11px;line-height:1.7}.company-source-details{border-top:1px solid var(--line);padding:16px 22px}.company-source-details summary{cursor:pointer;font-size:13px;font-weight:600}.company-source-grid,.company-check-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:16px}.company-source-grid article,.company-check-grid article{border:1px solid var(--line);border-radius:10px;padding:16px;min-width:0;overflow-wrap:anywhere}.company-source-grid article>span{display:block;margin-top:8px;font-size:12px;color:var(--muted)}.company-check-grid h3{margin:10px 0}.company-check-grid .attention{border-color:#d6a343}.company-event-list article{padding:18px 0;border-bottom:1px solid var(--line)}.company-event-list article:last-child{border:0}.company-event-list h3{margin:10px 0;font-size:14px;line-height:1.7}.company-event-list p{font-size:13px;line-height:1.8}.company-event-list small{font-size:11px;color:var(--muted)}.company-fact-value{min-width:180px;max-width:540px;white-space:normal;overflow-wrap:anywhere;line-height:1.7}.company-capital-original{white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px;line-height:1.85;border-left:3px solid var(--line);padding-left:16px;margin:14px 0}.company-research .panel-head{gap:16px;flex-wrap:wrap}.company-research .panel-head p{margin:6px 0 0}@media(max-width:900px){.company-summary-grid{grid-template-columns:1fr}.company-summary-grid>article{border-right:0;border-bottom:1px solid var(--line)}}@media(max-width:600px){.company-source-grid,.company-check-grid{grid-template-columns:1fr}.company-summary-grid>article{padding:18px}.company-research .panel-head .btn{width:100%}}\\n", "futu-account.js": "/* Private account data is kept only in this page\'s memory, outside research snapshots/storage. */\\nconst futuAccountView={accounts:[],accountId:\'\',currency:\'HKD\',snapshot:null,loading:false,error:\'\',errorCode:\'\',sequence:0};\\nconst FUTU_ACCOUNT_STATUS={WAITING_SUBMIT:\'等待提交\',SUBMITTING:\'提交中\',SUBMITTED:\'已提交未成交\',FILLED_PART:\'部分成交\',CANCELLING_PART:\'部分撤单处理中\',CANCELLING_ALL:\'撤单处理中\'};\\nfunction accountRender(){if(state.page===\'account\')render()}\\nfunction accountValue(value,digits=2){if(value===null||value===undefined||value===\'\')return \'—\';const n=Number(value);return Number.isFinite(n)?new Intl.NumberFormat(\'zh-CN\',{maximumFractionDigits:digits,minimumFractionDigits:digits===2?2:0}).format(n):\'—\'}\\nfunction accountReadTime(section){return esc((section?.data_checked_at||section?.checked_at||\'未读取\').replace(\'T\',\' \').slice(0,19))}\\nfunction accountSectionNote(section){return `<p class=\\"account-section-note ${section?.ok===false?\'account-warning\':\'\'}\\">${section?.ok===false?esc(section.error||\'读取失败\')+\'。\':\'\'}${section?.retained?\'保留此前数据；\':\'\'}读取时间 ${accountReadTime(section)}${section?.checked_at?\' 北京时间\':\'\'}</p>`}\\nfunction accountMerge(previous,current){\\n if(!previous||previous.account?.account_id!==current.account?.account_id||previous.currency!==current.currency)return current;\\n const sections={...current.sections};\\n for(const [key,value] of Object.entries(sections))if(value.ok===false&&previous.sections?.[key]?.data){\\n  const old=previous.sections[key];sections[key]={...value,data:old.data,retained:true,data_checked_at:old.data_checked_at||old.checked_at};\\n }\\n return {...current,sections};\\n}\\nasync function loadFutuAccounts(){\\n const sequence=++futuAccountView.sequence;\\n Object.assign(futuAccountView,{accounts:[],accountId:\'\',snapshot:null,loading:true,error:\'\',errorCode:\'\'});accountRender();\\n try{\\n  const result=await requestLocalPost(\'/api/account/read\',{action:\'list\'});\\n  if(sequence!==futuAccountView.sequence)return;\\n  if(!Array.isArray(result.accounts))throw Error(\'账户服务未返回有效账户清单\');\\n  futuAccountView.accounts=result.accounts;\\n  if(result.accounts.length===1){futuAccountView.accountId=result.accounts[0].account_id;futuAccountView.loading=false;await loadFutuAccount();return}\\n }catch(e){if(sequence===futuAccountView.sequence)Object.assign(futuAccountView,{error:e.message,errorCode:e.code||\'\'})}\\n finally{if(sequence===futuAccountView.sequence){futuAccountView.loading=false;accountRender()}}\\n}\\nasync function selectFutuAccount(value){\\n ++futuAccountView.sequence;\\n Object.assign(futuAccountView,{accountId:value,snapshot:null,error:\'\',errorCode:\'\',loading:false});\\n if(value)await loadFutuAccount();else accountRender();\\n}\\nasync function setFutuAccountCurrency(value){\\n ++futuAccountView.sequence;Object.assign(futuAccountView,{currency:value,snapshot:null,error:\'\',errorCode:\'\',loading:false});\\n if(futuAccountView.accountId)await loadFutuAccount();else accountRender();\\n}\\nasync function loadFutuAccount(){\\n if(!futuAccountView.accountId)return;\\n const sequence=++futuAccountView.sequence,accountId=futuAccountView.accountId,currency=futuAccountView.currency;\\n const previous=futuAccountView.snapshot;\\n Object.assign(futuAccountView,{loading:true,error:\'\',errorCode:\'\'});accountRender();\\n try{\\n  const value=await requestLocalPost(\'/api/account/read\',{action:\'snapshot\',account_id:accountId,currency});\\n  if(sequence!==futuAccountView.sequence)return;\\n  if(value.account?.account_id!==accountId||value.currency!==currency||!value.sections)throw Error(\'账户响应与当前选择不一致\');\\n  futuAccountView.snapshot=accountMerge(previous,value);\\n }catch(e){if(sequence===futuAccountView.sequence)Object.assign(futuAccountView,{error:e.message,errorCode:e.code||\'\'})}\\n finally{if(sequence===futuAccountView.sequence){futuAccountView.loading=false;accountRender()}}\\n}\\nfunction clearFutuAccountView(){\\n ++futuAccountView.sequence;Object.assign(futuAccountView,{accounts:[],accountId:\'\',snapshot:null,loading:false,error:\'\',errorCode:\'\'});accountRender();\\n}\\nfunction futuAccountSetup(){return `<section class=\\"panel panel-space\\"><div class=\\"panel-head\\"><h2>首次连接富途账户</h2>${pill(\'账户 OAuth 授权\')}</div><div class=\\"panel-body account-setup\\"><p><a class=\\"btn\\" href=\\"/install_futu_cli.py\\" download=\\"install_futu_cli.py\\">下载 Futu 安装与诊断工具</a></p><p class=\\"small muted\\">下载后在运行服务的电脑执行 <code>python3 \\"$HOME/Downloads/install_futu_cli.py\\" --login</code>。工具使用 Python HTTP/1.1 下载官方签名程序，显示具体失败阶段。</p><ol><li>安装工具先检查本机 Futu CLI；已正常安装时直接检查登录。</li><li>在该电脑终端运行 <code>futu auth login</code>，按富途授权页提示完成账户访问授权。</li><li>返回本页点击“连接 / 重新读取账户”，多账户时选择需要查看的账户。</li></ol><p class=\\"small muted\\">行情密钥专区中的 AppKey 用于行情查询；账户读取使用 CLI 独立授权。每台新电脑需完成一次相应授权。</p><a href=\\"https://github.com/FutunnOpen/futu-cli\\" target=\\"_blank\\" rel=\\"noopener noreferrer\\">官方安装与授权说明 ↗</a></div></section>`}\\nfunction futuFundsPanel(section){\\n const data=section?.data;\\n return panel(\'可用资金与资产\',data?`<div class=\\"account-funds-grid\\">${[\\n  [\'可用资金\',\'available_funds\',\'以富途 available_funds 为准\'],[\'现金余额\',\'cash\',\'现金余额不等于可用资金\'],\\n  [\'冻结现金\',\'frozen_cash\',\'订单或其他事项冻结金额\'],[\'购买力（可能含融资）\',\'power\',\'不作为现金余额或可提现金额\'],\\n  [\'可提取金额\',\'max_withdrawal\',\'以富途可提取口径为准\'],[\'总资产\',\'total_assets\',\'供应商按所选展示币种汇总\']\\n ].map(([name,key,hint])=>`<article><small>${name}</small><strong>${accountValue(data[key])}<em>${esc(data.currency)}</em></strong><p>${hint}</p></article>`).join(\'\')}</div>${accountSectionNote(section)}`:\\n `<div class=\\"empty\\">${esc(section?.error||\'连接账户后读取可用资金\')}</div>${section?accountSectionNote(section):\'\'}`);\\n}\\nfunction futuPositionsPanel(section){\\n const data=section?.data,rows=Array.isArray(data?.items)?data.items:[];\\n return panel(\'当前持仓\',!data?`<div class=\\"empty\\">${esc(section?.error||\'连接账户后读取当前持仓\')}</div>${section?accountSectionNote(section):\'\'}`:\\n `<div class=\\"table-wrap account-position-table\\"><table><thead><tr><th>标的</th><th>方向 / 币种</th><th>持仓数量</th><th>可卖数量</th><th>成本价</th><th>参考价</th><th>持仓市值</th><th>持仓盈亏</th><th>盈亏率</th><th>当日盈亏</th></tr></thead><tbody>${rows.map(row=>`<tr><td><strong>${esc(row.name||row.code)}</strong><div class=\\"table-sub\\">${esc(row.code)}</div></td><td>${esc(({LONG:\'多头\',SHORT:\'空头\'})[row.side]||row.side||\'未返回\')}<div class=\\"table-sub\\">${esc(row.currency)}</div></td><td class=\\"num\\">${accountValue(row.qty,8)}</td><td class=\\"num\\">${accountValue(row.can_sell_qty,8)}</td><td class=\\"num\\">${accountValue(row.cost_price,4)}</td><td class=\\"num\\">${accountValue(row.nominal_price,4)}</td><td class=\\"num\\">${accountValue(row.market_val)}</td><td class=\\"num\\">${accountValue(row.pl_val)}</td><td class=\\"num\\">${row.pl_ratio==null?\'—\':accountValue(row.pl_ratio)+\'%\'}</td><td class=\\"num\\">${accountValue(row.today_pl_val)}</td></tr>`).join(\'\')||`<tr><td colspan=\\"10\\" class=\\"empty\\">${data.skipped?\'持仓校验不完整，不能确认没有持仓。\':\'富途本次成功返回空持仓列表。\'}</td></tr>`}</tbody></table></div>\\n ${data.skipped?`<p class=\\"account-section-note account-warning\\">另有 ${esc(data.skipped)} 条缺少可核验代码或数量，未展示。</p>`:\'\'}${accountSectionNote(section)}<div class=\\"panel-note\\">持仓保留标的原币种，不将跨币种市值或盈亏相加；成本价与盈亏字段按供应商有效性标记展示。读取时间不等于各证券的最新成交时间。</div>`);\\n}\\nfunction futuOrdersPanel(snapshot){\\n const sections=Object.entries(snapshot?.sections||{}).filter(([key])=>key.startsWith(\'orders:\'));\\n const orders=sections.flatMap(([,value])=>Array.isArray(value.data?.items)?value.data.items.map(row=>({...row,retained:value.retained})):[]);\\n const unclassified=sections.some(([,value])=>value.data?.unclassified>0),failed=sections.some(([,value])=>!value.ok),hasData=sections.some(([,value])=>value.data);\\n const missing=snapshot?.order_markets_missing,unsupported=snapshot?.unsupported_order_markets||[];\\n return panel(\'今日未成交订单\',`<div class=\\"panel-body account-order-summary\\"><p>按各市场交易所当地日期筛选<strong>今日新建</strong>、仍在途或部分成交的订单。已全部成交、已撤销和失败订单不计入；此前创建的 GTC 订单不在本列表。</p><div class=\\"account-market-status\\">${sections.map(([key,value])=>`<div><strong>${esc(key.slice(7))}</strong> · ${esc(value.data?.local_date||\'日期未取得\')} · ${value.ok?\'读取成功\':value.retained?\'本轮失败，保留此前记录\':\'读取失败\'}${value.data?.timezone?\' · \'+esc(value.data.timezone):\'\'}<small>${value.error?esc(value.error)+\' · \':\'\'}读取 ${accountReadTime(value)}${value.data?.unclassified?\'；另有 \'+esc(value.data.unclassified)+\' 条状态、时间或数量无法分类\':\'\'}</small></div>`).join(\'\')||\'尚未取得授权市场订单\'}\\n ${missing?\'<p class=\\"account-warning\\">富途未返回该账户的可交易市场，订单覆盖无法确认。</p>\':\'\'}${unsupported.length?`<p class=\\"account-warning\\">尚未接入订单读取的授权市场编号：${unsupported.map(esc).join(\'、\')}。</p>`:\'\'}</div></div>\\n <div class=\\"table-wrap account-order-table\\"><table><thead><tr><th>标的 / 订单号</th><th>市场</th><th>方向 / 类型</th><th>状态</th><th>委托价</th><th>委托数量</th><th>已成交</th><th>未成交数量</th><th>创建时间（北京时间）</th></tr></thead><tbody>${orders.map(row=>`<tr><td><strong>${esc(row.name||row.symbol)}</strong><div class=\\"table-sub\\">${esc(row.symbol)} · ${esc(row.order_id)}</div></td><td>${esc(row.market)}</td><td>${esc(({BUY:\'买入\',SELL:\'卖出\',SELL_SHORT:\'卖空\',BUY_BACK:\'买回\'})[row.side]||row.side)}<div class=\\"table-sub\\">${esc(row.type)}</div></td><td>${esc(FUTU_ACCOUNT_STATUS[row.status]||row.status)}${row.retained?\'<div class=\\"table-sub\\">此前读取记录</div>\':\'\'}</td><td class=\\"num\\">${accountValue(row.price,4)}</td><td class=\\"num\\">${accountValue(row.qty,8)}</td><td class=\\"num\\">${accountValue(row.filled_qty,8)}</td><td class=\\"num\\">${accountValue(row.remaining_qty,8)}</td><td>${esc(new Intl.DateTimeFormat(\'sv-SE\',{timeZone:\'Asia/Shanghai\',dateStyle:\'short\',timeStyle:\'medium\'}).format(new Date(row.created_at)))}</td></tr>`).join(\'\')||`<tr><td colspan=\\"9\\" class=\\"empty\\">${!snapshot?\'连接账户后读取今日订单\':failed||missing||unsupported.length||unclassified?\'订单读取不完整，不能确认今日没有未成交订单\':hasData?\'已查询市场今日暂无未成交订单\':\'未取得可核验订单数据\'}</td></tr>`}</tbody></table></div>\\n <div class=\\"panel-note\\">部分成交只展示尚未完成的订单，剩余数量在委托与成交数量均返回时计算。CLI 可能省略数值为 0 的字段；未返回数量显示 —，不擅自补为 0。市场单未返回委托价时同样显示 —。</div>`);\\n}\\nfunction futuAccountPage(){\\n const view=futuAccountView,snapshot=view.snapshot,local=typeof hasLocalServer!==\'undefined\'&&hasLocalServer;\\n return \'<div class=\\"futu-account-page\\">\'+title(\'账户\',\'查看富途授权账户的资金、持仓和今日未成交订单。\',`<button class=\\"btn\\" onclick=\\"clearFutuAccountView()\\">清除本页数据</button><button class=\\"btn primary\\" onclick=\\"loadFutuAccounts()\\" ${!local||view.loading?\'disabled\':\'\'}>${view.loading?\'正在读取…\':\'连接 / 重新读取账户\'}</button>`)+\\n (!local?notice(\'账户读取需要运行本地启动程序。此页不会使用研究演示数据作为真实账户数据。\'):\'\')+\\n (view.error?`<div class=\\"notice account-warning\\" role=\\"alert\\">${esc(view.error)}${snapshot?\'；保留同一账户此前读取的数据，日期见各表。\':\'\'}</div>`:\'\')+\\n `<section class=\\"panel panel-space\\"><div class=\\"panel-body account-controls\\"><label>富途账户<select aria-label=\\"富途账户\\" onchange=\\"selectFutuAccount(this.value)\\" ${view.loading?\'disabled\':\'\'}><option value=\\"\\">${view.accounts.length?\'请选择账户\':\'尚未读取账户\'}</option>${view.accounts.map(account=>`<option value=\\"${esc(account.account_id)}\\" ${view.accountId===account.account_id?\'selected\':\'\'}>${esc([account.display_id,account.name,account.type,account.security_firm].filter(Boolean).join(\' · \'))}</option>`).join(\'\')}</select></label><label>资金展示币种<select aria-label=\\"资金展示币种\\" onchange=\\"setFutuAccountCurrency(this.value)\\" ${view.loading?\'disabled\':\'\'}>${[\'HKD\',\'USD\',\'CNY\',\'SGD\',\'JPY\',\'AUD\',\'CAD\',\'MYR\',\'KRW\'].map(code=>`<option ${view.currency===code?\'selected\':\'\'}>${code}</option>`).join(\'\')}</select></label><button class=\\"btn primary\\" onclick=\\"loadFutuAccount()\\" ${!view.accountId||view.loading?\'disabled\':\'\'}>刷新账户数据</button><span class=\\"small muted\\" role=\\"status\\">${view.loading?\'正在读取账户，请稍候\':snapshot?\'最近读取 \'+esc(snapshot.checked_at?.replace(\'T\',\' \').slice(0,19))+\' 北京时间\':view.accounts.length>1?\'已读取多个账户，请选择要查看的账户\':\'账户数据按需读取\'}</span></div></section>`+\\n (!view.accounts.length?futuAccountSetup():\'\')+futuFundsPanel(snapshot?.sections?.funds)+futuPositionsPanel(snapshot?.sections?.positions)+futuOrdersPanel(snapshot)+\\n \'<p class=\\"small muted account-privacy\\">本页仅查询账户；资金、持仓和订单保留在当前浏览器内存，不写入行情缓存、导出快照或 Git 文件。清除本页数据或关闭页面后需重新读取。</p></div>\';\\n}\\n", "futu-account.css": ".futu-account-page>.panel{margin-bottom:20px}.account-controls{display:flex;align-items:flex-end;gap:16px;flex-wrap:wrap}.account-controls label{display:flex;flex-direction:column;gap:8px;font-size:12px;color:var(--muted)}.account-controls select{min-width:150px;max-width:430px;width:100%;padding-right:34px}.account-controls label:first-child{min-width:260px}.account-funds-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr))}.account-funds-grid article{padding:22px;border-right:1px solid var(--line);border-bottom:1px solid var(--line);min-width:0}.account-funds-grid article:nth-child(3n){border-right:0}.account-funds-grid small{display:block;color:var(--muted);font-size:12px}.account-funds-grid strong{font-size:26px;display:block;margin:12px 0;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.account-funds-grid em{font-size:12px;font-style:normal;margin-left:8px;font-weight:500;color:var(--muted)}.account-funds-grid p{font-size:11px;line-height:1.7;color:var(--muted)}.account-section-note{font-size:12px;color:var(--muted);padding:14px 20px;margin:0;line-height:1.8}.account-warning{color:#b37925}.account-order-summary p{font-size:13px;line-height:1.8}.account-market-status{font-size:12px;line-height:1.8;margin-top:14px}.account-market-status>div{margin:10px 0}.account-market-status small{display:block;color:var(--muted)}.account-order-table table{min-width:1060px}.account-position-table table{min-width:1060px}.account-setup li{font-size:13px;line-height:1.9;margin:8px 0}.account-setup a{font-size:13px}.account-privacy{line-height:1.8;padding:8px 0 20px}@media(max-width:900px){.account-funds-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.account-funds-grid article:nth-child(3n){border-right:1px solid var(--line)}.account-funds-grid article:nth-child(2n){border-right:0}}@media(max-width:600px){.account-funds-grid{grid-template-columns:1fr}.account-funds-grid article{border-right:0!important}.account-controls label,.account-controls label:first-child{width:100%;min-width:0}.account-controls select{max-width:100%}.account-controls button{width:100%}.futu-account-page .head-actions{flex-wrap:wrap}}\\n", "install_futu_cli.py": "#!/usr/bin/env python3\\n# -*- coding: utf-8 -*-\\n\\"\\"\\"Install a signed official Futu CLI release using Python HTTPS (HTTP/1.1), not curl.\\"\\"\\"\\nimport argparse\\nimport hashlib\\nimport json\\nimport os\\nfrom pathlib import Path\\nimport platform\\nimport re\\nimport shutil\\nimport ssl\\nimport subprocess\\nimport sys\\nimport tarfile\\nimport tempfile\\nimport time\\nimport urllib.error\\nimport urllib.parse\\nimport urllib.request\\n\\nRELEASE_BASE = \'https://github.com/FutunnOpen/futu-cli\'\\nRELEASE_KEY = b\'\'\'-----BEGIN PUBLIC KEY-----\\nMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEyk556CXX05/DwVDZl9lJIt74Vut5\\n+4Fj6BuwyUATzxXDI5O3GohEhC3X3m0ygsH/p3ClarvAUwfmRF+1DfEkWQ==\\n-----END PUBLIC KEY-----\\n\'\'\'\\nSTAGE = \'环境检查\'\\n\\n\\nclass InstallError(Exception):\\n    pass\\n\\n\\ndef say(stage, message):\\n    global STAGE\\n    STAGE = stage\\n    print(\'[{}] {}\'.format(stage, message), flush=True)\\n\\n\\ndef asset_platform(system=None, machine=None):\\n    system, machine = system or platform.system(), machine or platform.machine()\\n    arch = {\'arm64\':\'arm64\', \'aarch64\':\'arm64\', \'x86_64\':\'amd64\', \'amd64\':\'amd64\'}.get(machine.lower())\\n    if not arch or system not in (\'Darwin\', \'Linux\'):\\n        raise InstallError(\'此工具支持 Mac Intel / Apple Silicon 和 Linux；Windows 请使用富途官方 PowerShell 安装器。\')\\n    return (\'darwin_\' if system==\'Darwin\' else \'linux_musl_\')+arch\\n\\n\\ndef opener():\\n    context = ssl.create_default_context()\\n    if hasattr(context, \'set_alpn_protocols\'):\\n        context.set_alpn_protocols([\'http/1.1\'])\\n    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=context))\\n\\n\\ndef request_url(client, url, *, output=None, limit=128*1024*1024, method=\'GET\'):\\n    last = None\\n    for attempt in range(3):\\n        request = urllib.request.Request(url, method=method, headers={\'User-Agent\':\'LanCloudRisk-FutuInstaller/1.0\'})\\n        try:\\n            with client.open(request, timeout=30) as response:\\n                if urllib.parse.urlsplit(response.geturl()).scheme!=\'https\':\\n                    raise InstallError(\'下载地址重定向到非 HTTPS，已停止。\')\\n                if method==\'HEAD\':\\n                    return response.geturl()\\n                content, count = [], 0\\n                handle = open(output,\'wb\') if output else None\\n                try:\\n                    while True:\\n                        chunk = response.read(256*1024)\\n                        if not chunk:\\n                            break\\n                        count += len(chunk)\\n                        if count>limit:\\n                            raise InstallError(\'官方下载内容超过允许大小，已停止。\')\\n                        if handle:\\n                            handle.write(chunk)\\n                        else:\\n                            content.append(chunk)\\n                finally:\\n                    if handle:\\n                        handle.close()\\n                return output if output else b\'\'.join(content)\\n        except (OSError, urllib.error.URLError) as exc:\\n            last = exc\\n            if isinstance(exc, urllib.error.HTTPError) and exc.code in (401,403,404):\\n                break\\n            if attempt<2:\\n                time.sleep(attempt+1)\\n    if isinstance(last, urllib.error.HTTPError):\\n        raise InstallError(\'官方源返回 HTTP {}（{}）；请保留本行错误。\'.format(last.code,urllib.parse.urlsplit(url).hostname))\\n    reason = getattr(last,\'reason\',last)\\n    if isinstance(reason,ssl.SSLCertVerificationError):\\n        raise InstallError(\'Python HTTPS 证书校验失败；请修复当前 Python 的证书配置后重试，不应关闭证书校验。\')\\n    raise InstallError(\'HTTPS 下载失败（{}）；请检查系统网络或代理。\'.format(type(reason).__name__))\\n\\n\\ndef latest_version(client):\\n    try:\\n        url=request_url(client,RELEASE_BASE+\'/releases/latest\',method=\'HEAD\')\\n        version=urllib.parse.urlsplit(url).path.rstrip(\'/\').split(\'/\')[-1]\\n        if re.fullmatch(r\'v\\\\d+\\\\.\\\\d+\\\\.\\\\d+(?:-[A-Za-z0-9.-]+)?\',version):\\n            return version\\n    except InstallError:\\n        pass\\n    raw=request_url(client,\'https://api.github.com/repos/FutunnOpen/futu-cli/releases/latest\',limit=1024*1024)\\n    version=json.loads(raw).get(\'tag_name\')\\n    if not isinstance(version,str) or not re.fullmatch(r\'v\\\\d+\\\\.\\\\d+\\\\.\\\\d+(?:-[A-Za-z0-9.-]+)?\',version):\\n        raise InstallError(\'官方版本信息无法核验。\')\\n    return version\\n\\n\\ndef verified_members(archive, expected_version):\\n    with tarfile.open(archive,\'r:gz\') as package:\\n        binaries=[m for m in package.getmembers() if m.name in (\'futu\',\'./futu\')]\\n        versions=[m for m in package.getmembers() if m.name in (\'VERSION\',\'./VERSION\')]\\n        if len(binaries)!=1 or len(versions)!=1 or not binaries[0].isfile() or not versions[0].isfile():\\n            raise InstallError(\'安装包缺少唯一的程序或版本文件；不解压目录、链接或其他文件。\')\\n        if binaries[0].size>256*1024*1024 or versions[0].size>100:\\n            raise InstallError(\'安装包文件大小异常。\')\\n        actual=package.extractfile(versions[0]).read().decode(\'ascii\').strip()\\n        if actual!=expected_version:\\n            raise InstallError(\'安装包内版本与官方发布版本不一致。\')\\n        return package.extractfile(binaries[0]).read()\\n\\n\\ndef install(destination, version=None, *, client=None):\\n    target_platform=asset_platform()\\n    openssl=shutil.which(\'openssl\')\\n    if not openssl:\\n        raise InstallError(\'缺少 openssl，无法验证富途官方发布签名；未安装程序。\')\\n    client=client or opener()\\n    say(\'版本查询\',\'正在通过 Python HTTPS 查询官方发行版（不调用 curl）。\')\\n    version=version or latest_version(client)\\n    if not re.fullmatch(r\'v\\\\d+\\\\.\\\\d+\\\\.\\\\d+(?:-[A-Za-z0-9.-]+)?\',version):\\n        raise InstallError(\'版本格式无效。\')\\n    asset=\'futu_{}_{}.tar.gz\'.format(version,target_platform)\\n    say(\'下载\',\'{} / {}\'.format(version,target_platform))\\n    with tempfile.TemporaryDirectory(prefix=\'futu-python-install-\') as tmp:\\n        tmp=Path(tmp)\\n        for name,maximum in ((asset,128*1024*1024),(\'futu_checksums.txt\',1024*1024),(\'futu_checksums.txt.sig\',65536)):\\n            say(\'下载\',name)\\n            request_url(client,RELEASE_BASE+\'/releases/download/\'+version+\'/\'+name,output=tmp/name,limit=maximum)\\n        say(\'校验\',\'验证富途官方签名和安装包 SHA-256。\')\\n        (tmp/\'release.pub\').write_bytes(RELEASE_KEY)\\n        checked=subprocess.run([openssl,\'dgst\',\'-sha256\',\'-verify\',str(tmp/\'release.pub\'),\'-signature\',\\n            str(tmp/\'futu_checksums.txt.sig\'),str(tmp/\'futu_checksums.txt\')],capture_output=True,timeout=20)\\n        if checked.returncode:\\n            raise InstallError(\'官方签名验证未通过；未安装程序。\')\\n        checksums=[]\\n        for line in (tmp/\'futu_checksums.txt\').read_text(encoding=\'utf-8\').splitlines():\\n            parts=line.split()\\n            if len(parts)==2 and parts[1].lstrip(\'*\')==asset and re.fullmatch(r\'[a-fA-F0-9]{64}\',parts[0]):\\n                checksums.append(parts[0].lower())\\n        if len(checksums)!=1 or hashlib.sha256((tmp/asset).read_bytes()).hexdigest()!=checksums[0]:\\n            raise InstallError(\'安装包 SHA-256 未通过，未安装程序。\')\\n        binary=verified_members(tmp/asset,version)\\n        say(\'写入\',str(destination))\\n        destination=Path(destination).expanduser()\\n        destination.parent.mkdir(parents=True,exist_ok=True,mode=0o700)\\n        staging=None\\n        try:\\n            with tempfile.NamedTemporaryFile(dir=destination.parent,prefix=\'.futu-install-\',delete=False) as handle:\\n                staging=Path(handle.name);handle.write(binary);handle.flush();os.fsync(handle.fileno())\\n            staging.chmod(0o755)\\n            tested=subprocess.run([str(staging),\'version\'],capture_output=True,text=True,timeout=15)\\n            if tested.returncode or version not in tested.stdout:\\n                raise InstallError(\'程序无法运行或版本不匹配；原程序保持不变。\')\\n            os.replace(staging,destination)\\n        finally:\\n            if staging is not None:\\n                staging.unlink(missing_ok=True)\\n    say(\'完成\',\'官方 Futu CLI {} 已安装且版本验证通过。\'.format(version))\\n    return destination\\n\\n\\ndef auth_status(binary):\\n    say(\'登录检查\',\'检查富途 CLI 登录状态；不读取账户持仓或输出令牌。\')\\n    result=subprocess.run([str(binary),\'auth\',\'status\',\'--format\',\'json\',\'--source\',\'skill\'],capture_output=True,text=True,timeout=20)\\n    try:\\n        payload=json.loads(result.stdout)\\n    except (ValueError,TypeError):\\n        raise InstallError(\'CLI 登录状态响应无法解析；请单独运行程序的 auth status 检查。\')\\n    status=(payload.get(\'token\') or {}).get(\'status\') if isinstance(payload,dict) else None\\n    if status==\'logged in\' and result.returncode==0:\\n        say(\'登录检查\',\'已登录。可回到 LanCloudRisk 账户页刷新账户。\')\\n        return True\\n    say(\'需要登录\',\'CLI 已安装；富途 OAuth 尚未完成或已过期。\')\\n    return False\\n\\n\\ndef main():\\n    parser=argparse.ArgumentParser(description=__doc__)\\n    parser.add_argument(\'--directory\',type=Path,default=Path.home()/\'.futu/bin\')\\n    parser.add_argument(\'--version\',default=None)\\n    parser.add_argument(\'--login\',action=\'store_true\',help=\'安装成功后打开官方 CLI 登录；由用户完成富途授权\')\\n    parser.add_argument(\'--force\',action=\'store_true\',help=\'重新安装，即使当前已有可运行的 CLI\')\\n    args=parser.parse_args()\\n    try:\\n        binary=args.directory.expanduser()/\'futu\'\\n        healthy=False\\n        if binary.is_file() and not args.force:\\n            try:\\n                result=subprocess.run([str(binary),\'version\'],capture_output=True,text=True,timeout=15)\\n                healthy=result.returncode==0 and \'futu version\' in result.stdout\\n            except OSError:\\n                pass\\n        if healthy:\\n            say(\'环境检查\',\'已找到可运行的 Futu CLI：\'+str(binary))\\n        else:\\n            binary=install(binary,args.version)\\n        if auth_status(binary):\\n            return 0\\n        if args.login:\\n            say(\'授权\',\'即将运行富途官方登录；请在弹出的浏览器中完成授权。\')\\n            return subprocess.run([str(binary),\'auth\',\'login\',\'--source\',\'skill\']).returncode\\n        print(\'下一步运行：\\\\n\\"{}\\" auth login\'.format(binary),flush=True)\\n        return 0\\n    except (InstallError,OSError,ValueError,subprocess.TimeoutExpired,tarfile.TarError) as exc:\\n        if isinstance(exc,PermissionError):\\n            message=\'目录权限不足：{}。请将此行和当前阶段反馈，不要使用 sudo 运行登录。\'.format(getattr(exc,\'filename\',\'未返回\'))\\n        elif isinstance(exc,InstallError):\\n            message=str(exc)\\n        else:\\n            message=\'{}；程序已停止，没有继续尝试登录。\'.format(type(exc).__name__)\\n        print(\'[失败阶段：{}] {}\'.format(STAGE,message),file=sys.stderr,flush=True)\\n        return 1\\n\\n\\nif __name__==\'__main__\':\\n    sys.exit(main())\\n"}')

if __name__ == '__main__':
    main()
