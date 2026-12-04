"""X: Binance 行情查询模块（官方 python-binance 客户端 / REST API 双通道）。

本地 RPC 直接调用（9900 端口）：
	http://127.0.0.1:9900/r=X.klines(symbol='BTCUSDT')
	http://127.0.0.1:9900/r=X.klines(symbol='BTCUSDT',interval='1m',startTime=1744353060000,endTime=1744354020000,limit=10)

数据来源 source：
	auto     官方客户端可用则用官方客户端，否则走 REST API（默认）
	official 只用官方 python-binance 客户端（B.get_client()，已带 IP 直连补丁）
	api      只用 /api/v3/klines，复用本项目 config.py 的 REST_IPS/HTTP_PROXY/VERIFY_SSL

返回 Binance 原始 K 线数组（list[list]），字段与
https://api.binance.com/api/v3/klines 完全一致。
"""
from pathlib import Path
import threading

_ip_lock = threading.Lock()
_ip_cache = None
_CONFIG_PATH = Path(__file__).resolve().parents[1] / 'config.py'


def _settings():
	"""读取本项目配置；任何异常都退回默认设置，不影响查询。"""
	try:
		from binance_tracker.config import Settings
		return Settings.from_python(_CONFIG_PATH) if _CONFIG_PATH.exists() else Settings()
	except Exception:
		return None


def _official_klines(params, client=None):
	if client is None:
		import B
		client = B.get_client()
	if client is None:
		raise RuntimeError('官方 python-binance 客户端未初始化，请先 B.set_client(binance.client.Client(...))')
	return client.get_klines(**params)


def _ordered_ips(ips):
	with _ip_lock:
		cached = _ip_cache
	if cached in ips:
		return (cached,) + tuple(ip for ip in ips if ip != cached)
	return tuple(ips)


def _remember_ip(ip):
	global _ip_cache
	with _ip_lock:
		_ip_cache = ip


def _api_klines(params, timeout=10):
	import requests
	settings = _settings()
	rest_url = (getattr(settings, 'rest_url', None) or 'https://api.binance.com').rstrip('/')
	proxy = getattr(settings, 'http_proxy', None)
	mode = (getattr(settings, 'network_mode', None) or 'domain').lower()
	verify = bool(getattr(settings, 'verify_ssl', True))
	rest_ips = tuple(getattr(settings, 'rest_ips', ()) or ())
	path = '/api/v3/klines'
	timeouts = (5, timeout)
	session = requests.Session()
	try:
		if proxy:
			response = session.get(rest_url + path, params=params, proxies={'http': proxy, 'https': proxy}, verify=verify, timeout=timeouts)
			response.raise_for_status()
			return response.json()
		if mode == 'direct' and rest_ips:
			last_error = None
			for ip in _ordered_ips(rest_ips):
				try:
					response = session.get(f'https://{ip}{path}', params=params, headers={'Host': 'api.binance.com'}, verify=False, timeout=timeouts)
					response.raise_for_status()
					_remember_ip(ip)
					return response.json()
				except requests.RequestException as exc:
					last_error = exc
			if last_error is not None:
				raise last_error
		response = session.get(rest_url + path, params=params, verify=verify, timeout=timeouts)
		response.raise_for_status()
		return response.json()
	finally:
		session.close()


def klines(symbol='BTCUSDT', interval='1m', limit=500, startTime=None, endTime=None, source='auto', client=None, timeout=10):
	"""查询现货 K 线，参数含义与 /api/v3/klines 一致。"""
	symbol = str(symbol or '').upper()
	interval = str(interval or '1m')
	limit = int(limit or 500)
	startTime = None if startTime in (None, '') else int(startTime)
	endTime = None if endTime in (None, '') else int(endTime)
	source = str(source or 'auto').lower()
	if source not in ('auto', 'official', 'api'):
		raise ValueError(f'source 只能是 auto/official/api，收到 {source!r}')

	params = {'symbol': symbol, 'interval': interval, 'limit': limit}
	if startTime is not None:
		params['startTime'] = startTime
	if endTime is not None:
		params['endTime'] = endTime

	official_error = None
	if source in ('auto', 'official'):
		try:
			return _official_klines(params, client=client)
		except Exception as exc:
			official_error = exc
			if source == 'official':
				raise
	try:
		return _api_klines(params, timeout=timeout)
	except Exception:
		if official_error is not None:
			raise official_error
		raise
