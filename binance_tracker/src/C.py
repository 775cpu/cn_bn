"""C: Binance spot / futures / bstock 统计 + coin 级统筹视图。

本地 RPC（9900）直接调用：
	http://127.0.0.1:9900//import%20C;r=C.get_summary()
	http://127.0.0.1:9900//import%20C;r=C.get_stats()
	http://127.0.0.1:9900//import%20C;r=C.get_coin_dict()['BTC']
	http://127.0.0.1:9900//import%20C;r=C.get_bstock_trading()

网络层与 X.py 一致，双通道：
	source='auto'     官方 python-binance 客户端可用则用官方客户端，否则走 REST API（默认）
	source='official' 只用官方客户端 B.get_client()
	source='api'      只用 REST API，复用 config.py 的 REST_IPS / HTTP_PROXY / VERIFY_SSL

说明：
	* 公开行情接口不需要 API Key。
	* 市值等 CMC 字段：优先读项目根目录 C_cmc.json（已聚合 Binance 全币种）；
	  没有该文件时再尝试 CMC_API_KEY / config.py 的 CMC_API_KEY。
	  未配置时这些字段为 None，不影响 Binance 数据。
	* get_stats() 默认 detail=False；不要轻易用 detail=True，返回的逐 symbol 明细很大。
"""

from pathlib import Path
import json
import os
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

_PROJECT_DIR = Path(__file__).resolve().parents[1]
_CONFIG_PATH = _PROJECT_DIR / "config.py"
HISTORY_CACHE = _PROJECT_DIR / "C_history.json"
CMC_JSON = _PROJECT_DIR / "C_cmc.json"
COIN_MAP = _PROJECT_DIR / "C_map.json"
CMC_LISTINGS_URL = "https://pro-api.coinmarketcap.com/v1/cryptocurrency/listings/latest"

EXCHANGE = {
	"spot": ("api.binance.com", "/api/v3/exchangeInfo", "get_exchange_info"),
	"usdm": ("fapi.binance.com", "/fapi/v1/exchangeInfo", "futures_exchange_info"),
	"coinm": ("dapi.binance.com", "/dapi/v1/exchangeInfo", "futures_coin_exchange_info"),
}
TICKERS = {
	"spot": ("api.binance.com", "/api/v3/ticker/24hr", "get_ticker"),
	"usdm": ("fapi.binance.com", "/fapi/v1/ticker/24hr", "futures_ticker"),
}

COIN = "COIN"
BSTOCK_TYPES = ("EQUITY", "HK_EQUITY", "KR_EQUITY", "TW_EQUITY", "CN_EQUITY",
	"PREMARKET", "INDEX", "COMMODITY", "FX")

CMC_FIELDS = (
	"id", "name", "symbol", "slug", "cmc_rank", "num_market_pairs", "date_added",
	"max_supply", "circulating_supply", "total_supply", "infinite_supply",
	"self_reported_circulating_supply", "self_reported_market_cap", "platform",
	"price", "volume_24h", "volume_change_24h", "percent_change_1h",
	"percent_change_24h", "percent_change_7d", "percent_change_30d",
	"percent_change_60d", "percent_change_90d", "market_cap",
	"market_cap_dominance", "fully_diluted_market_cap", "last_updated",
	"tvl", "tvl_ratio",
	"token_market_cap", "token_fully_diluted_market_cap",
	"token_circulating_supply", "token_total_supply",
	"token_price", "token_market_cap_source",
)

# 聚合 JSON 里额外携带的市值来源/底层资产字段
EXTRA_FIELDS = (
	"market_cap_source", "market_cap_type", "underlying_type",
	"underlying_symbol", "underlying_name", "underlying_price",
	"underlying_currency", "underlying_shares",
	"market_cap_local", "market_cap_currency",
	"metal", "above_ground_tonnes", "above_ground_oz",
	"metal_price_usd_oz", "market_cap_note", "market_cap_basis",
)

_ip_lock = threading.Lock()
_ip_cache = None
_cmc_cache = {"ts": 0, "dss": {}}
_client = None


# ---------------------------------------------------------------------------
# 网络层：官方客户端 / REST API 双通道（参考 X.py）
# ---------------------------------------------------------------------------

def _settings():
	try:
		from binance_tracker.config import Settings
		return Settings.from_python(_CONFIG_PATH) if _CONFIG_PATH.exists() else Settings()
	except Exception:
		return None


def get_client(client=None):
	"""官方 python-binance 客户端；B 里没有可用客户端时创建一个公开客户端。"""
	global _client
	if client is not None:
		return client
	if _client is None:
		import B
		c = B.get_client()
		if c is None or not hasattr(c, "get_exchange_info"):
			# 独立 IPython 里没有 B.set_client 时，B.get_client() 会返回 'No'。
			# util 已给 Client 打过 IP 补丁，这里创建一个无需 Key 的公开客户端。
			try:
				from binance.client import Client
				c = Client()
			except Exception:
				c = None
		_client = c
	return _client


def _official(method, client=None, **kwargs):
	client = get_client(client)
	if client is None or not hasattr(client, method):
		raise RuntimeError("官方客户端不可用（没有 %s），改用 source='api' 或先 B.set_client(...)" % method)
	return getattr(client, method)(**kwargs)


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


def _api_get(host, path, params=None, timeout=15):
	"""REST API 通道，复用本项目 config.py 的网络配置。"""
	import requests
	settings = _settings()
	proxy = getattr(settings, "http_proxy", None)
	mode = (getattr(settings, "network_mode", None) or "domain").lower()
	verify = bool(getattr(settings, "verify_ssl", True))
	rest_ips = tuple(getattr(settings, "rest_ips", ()) or ())
	timeouts = (5, timeout)
	session = requests.Session()
	try:
		if proxy:
			response = session.get(f"https://{host}{path}", params=params,
				proxies={"http": proxy, "https": proxy}, verify=verify, timeout=timeouts)
			response.raise_for_status()
			return response.json()
		# 与 util.py 的官方客户端补丁一致：任何 *.binance.com 都走 REST_IPS，
		# 用 Host 头保留原域名（fapi/dapi 也复用同一批 CDN IP）。
		if mode == "direct" and rest_ips:
			last_error = None
			for ip in _ordered_ips(rest_ips):
				try:
					response = session.get(f"https://{ip}{path}", params=params,
						headers={"Host": host}, verify=False, timeout=timeouts)
					response.raise_for_status()
					_remember_ip(ip)
					return response.json()
				except requests.RequestException as exc:
					last_error = exc
			if last_error is not None:
				raise last_error
		response = session.get(f"https://{host}{path}", params=params, verify=verify, timeout=timeouts)
		response.raise_for_status()
		return response.json()
	finally:
		session.close()


def _fetch(kind, client=None, source="auto"):
	source = str(source or "auto").lower()
	if source not in ("auto", "official", "api"):
		raise ValueError(f"source 只能是 auto/official/api，收到 {source!r}")
	host, path, method = EXCHANGE[kind]
	official_error = None
	if source in ("auto", "official"):
		try:
			return _official(method, client=client)
		except Exception as exc:
			official_error = exc
			if source == "official":
				raise
	try:
		return _api_get(host, path)
	except Exception:
		if official_error is not None:
			raise official_error
		raise


def _tickers(kind, client=None, source="auto"):
	source = str(source or "auto").lower()
	host, path, method = TICKERS[kind]
	official_error = None
	data = None
	if source in ("auto", "official"):
		try:
			data = _official(method, client=client)
		except Exception as exc:
			official_error = exc
			if source == "official":
				raise
	if data is None:
		try:
			data = _api_get(host, path)
		except Exception:
			if official_error is not None:
				raise official_error
			raise
	if isinstance(data, dict):
		data = [data]
	return {d["symbol"]: d for d in data}


def _klines(symbol, market="spot", client=None, interval="1M", limit=1000, source="auto"):
	params = {"symbol": symbol, "interval": interval, "limit": limit}
	official_error = None
	if source in ("auto", "official"):
		try:
			if market == "spot":
				return _official("get_klines", client=client, **params)
			return _official("futures_klines", client=client, **params)
		except Exception as exc:
			official_error = exc
			if source == "official":
				raise
	try:
		return _api_get("fapi.binance.com" if market == "usdm" else "api.binance.com",
			"/fapi/v1/klines" if market == "usdm" else "/api/v3/klines",
			params, timeout=30)
	except Exception:
		if official_error is not None:
			raise official_error
		raise


# ---------------------------------------------------------------------------
# 市场信息
# ---------------------------------------------------------------------------

def _f(x, default=None):
	try:
		return float(x)
	except Exception:
		return default


def _filters(s):
	r = {}
	for f in s.get("filters", []):
		ft = f.get("filterType")
		if ft == "PRICE_FILTER":
			r["tickSize"] = f.get("tickSize")
		elif ft == "LOT_SIZE":
			r["stepSize"] = f.get("stepSize")
			r["minQty"] = f.get("minQty")
		elif ft in ("MIN_NOTIONAL", "NOTIONAL"):
			r["minNotional"] = f.get("notional", f.get("minNotional"))
	return r


def _symbol_info(s, futures=False, coinm=False):
	d = {"symbol": s.get("symbol"), "base": s.get("baseAsset"), "quote": s.get("quoteAsset")}
	if coinm:
		d["contractType"] = s.get("contractType")
		d["marginAsset"] = s.get("marginAsset")
		d["contractSize"] = s.get("contractSize")
	elif futures:
		d["contractType"] = s.get("contractType")
		d["underlyingType"] = s.get("underlyingType")
		d["subType"] = s.get("underlyingSubType")
		d["marginAsset"] = s.get("marginAsset")
	d.update(_filters(s))
	return d


def get_spot_trading(client=None, source="auto"):
	"""当前可交易的 spot 交易对：symbol -> info"""
	r = {}
	for s in _fetch("spot", client, source).get("symbols", []):
		if s.get("status") != "TRADING":
			continue
		if s.get("isSpotTradingAllowed") is False:
			continue
		d = _symbol_info(s)
		d["permissions"] = s.get("permissions")
		r[d["symbol"]] = d
	return r


def get_futures_trading(client=None, source="auto"):
	"""当前可交易的 USDⓈ-M 合约：symbol -> info（含 crypto 与 bstock）"""
	r = {}
	for s in _fetch("usdm", client, source).get("symbols", []):
		if s.get("status") != "TRADING":
			continue
		r[s["symbol"]] = _symbol_info(s, futures=True)
	return r


def is_bstock(d):
	"""bstock = Binance 股票/TradFi 类合约（非 COIN）。"""
	return d.get("underlyingType") not in (None, COIN)


def get_bstock_trading(client=None, source="auto"):
	return {k: v for k, v in get_futures_trading(client, source).items() if is_bstock(v)}


def get_crypto_futures_trading(client=None, source="auto"):
	return {k: v for k, v in get_futures_trading(client, source).items()
		if v.get("underlyingType") == COIN}


def get_coinm_trading(client=None, source="auto"):
	r = {}
	for s in _fetch("coinm", client, source).get("symbols", []):
		if s.get("contractStatus", s.get("status")) != "TRADING":
			continue
		r[s["symbol"]] = _symbol_info(s, coinm=True)
	return r


def get_stats(client=None, detail=False, source="auto"):
	"""汇总统计。detail=True 会附带逐 symbol 明细（很大，按需使用）。"""
	spot = get_spot_trading(client, source)
	fut = get_futures_trading(client, source)
	coinm = get_coinm_trading(client, source)
	bstock = {k: v for k, v in fut.items() if is_bstock(v)}
	crypto = {k: v for k, v in fut.items() if v.get("underlyingType") == COIN}

	spot_bases = {v["base"] for v in spot.values()}
	fut_bases = {v["base"] for v in fut.values()}
	bstock_bases = {v["base"] for v in bstock.values()}

	r = {
		"time": time.strftime("%Y-%m-%d %H:%M:%S"),
		"ts": int(time.time()),
		"spot": {
			"trading": len(spot),
			"quotes": dict(Counter(v["quote"] for v in spot.values())),
			"symbols": sorted(spot),
		},
		"futures": {
			"trading": len(fut),
			"crypto": len(crypto),
			"bstock": len(bstock),
			"by_underlyingType": dict(Counter(v.get("underlyingType") for v in fut.values())),
			"by_contractType": dict(Counter(v.get("contractType") for v in fut.values())),
			"by_quote": dict(Counter(v["quote"] for v in fut.values())),
			"bstock_by_type": dict(Counter(v.get("underlyingType") for v in bstock.values())),
			"bstock_symbols": sorted(bstock),
			"crypto_symbols": sorted(crypto),
		},
		"coinm": {"trading": len(coinm), "symbols": sorted(coinm)},
		"cross": {
			"spot_and_usdm": len(spot_bases & fut_bases),
			"spot_and_bstock": len(spot_bases & bstock_bases),
		},
	}
	if detail:
		r["detail"] = {"spot": spot, "futures": fut, "coinm": coinm}
	return r


def get_summary(client=None, source="auto"):
	s = get_stats(client, detail=False, source=source)
	sp, fu, cm = s["spot"], s["futures"], s["coinm"]
	quotes = ", ".join("%s:%d" % (k, v) for k, v in
		sorted(sp["quotes"].items(), key=lambda kv: -kv[1]))
	types = ", ".join("%s:%d" % (k, v) for k, v in
		sorted(fu["bstock_by_type"].items(), key=lambda kv: -kv[1]))
	cts = ", ".join("%s:%d" % (k, v) for k, v in
		sorted(fu["by_contractType"].items(), key=lambda kv: -kv[1]))
	lines = [
		"Binance 正在交易统计  %s" % s["time"],
		"spot        : %d 个交易对   (%s)" % (sp["trading"], quotes),
		"USDⓈ-M 合约 : %d 个 (crypto %d / bstock %d)" % (fu["trading"], fu["crypto"], fu["bstock"]),
		"  bstock 分类: %s" % types,
		"  合约类型   : %s" % cts,
		"COIN-M 合约  : %d 个" % cm["trading"],
		"spot∩合约    : %d 个 (其中 spot∩bstock %d)" %
		(s["cross"]["spot_and_usdm"], s["cross"]["spot_and_bstock"]),
	]
	return "\n".join(lines)


# ---------------------------------------------------------------------------
# CMC 增强（可选）
# ---------------------------------------------------------------------------

def _cmc_key():
	key = os.getenv("CMC_API_KEY") or os.getenv("COINMARKETCAP_API_KEY")
	if key:
		return key
	try:
		import runpy
		return runpy.run_path(str(_CONFIG_PATH)).get("CMC_API_KEY")
	except Exception:
		return None


def _flatten_cmc(d):
	r = dict(d or {})
	tags = r.pop("tags", None) or []
	quote = r.pop("quote", None) or {}
	r.update(quote.get("USD") or {})
	r["tags"] = tags
	return r


_BSTOCK_ALIAS = {"BRKBB": "BRKB"}
_BSTOCK_COPY = (
	"market_cap", "market_cap_local", "market_cap_currency", "market_cap_source",
	"market_cap_type", "underlying_type", "underlying_symbol", "underlying_name",
	"underlying_price", "underlying_currency", "underlying_shares",
)


def _normalize_bstock(data):
	"""bStocks 代币（如 DELLB/NVDAB）的 CMC 市值只是代币自身供应量，不是公司市值。

	回填为底层股票/ETF 的市值；底层数据缺失时保持原样。
	"""
	for k, v in data.items():
		if "Tokenized bStocks" not in (v.get("name") or ""):
			continue
		price = v.get("price")
		circ = v.get("circulating_supply")
		if price and circ and v.get("token_market_cap") is None:
			v["token_market_cap"] = round(price * circ, 2)
			v["token_circulating_supply"] = circ
			v["token_total_supply"] = v.get("total_supply")
			v["token_price"] = price
			v["token_market_cap_source"] = "cmc"
			if v.get("fully_diluted_market_cap") is not None:
				v["token_fully_diluted_market_cap"] = v["fully_diluted_market_cap"]
		if v.get("market_cap_source") in ("yahoo", "calculated") and (v.get("market_cap") or 0) > 0:
			continue
		src = _BSTOCK_ALIAS.get(k) or (k[:-1] if k.endswith("B") else None)
		s = data.get(src) if src else None
		if not s or s.get("market_cap_source") not in ("yahoo", "calculated") or not (s.get("market_cap") or 0) > 0:
			continue
		for f in _BSTOCK_COPY:
			if f in s:
				v[f] = s[f]
		v["market_cap_basis"] = "underlying_company"
	return data


def _coin_map():
	"""维护的币种映射：base -> 统一币种键。

	用于把现货代币（如 SPCXB）和同名 TradFi 合约（如 SPCX）归到同一行。
	"""
	if "_map" not in _cmc_cache:
		try:
			with open(COIN_MAP, "r", encoding="utf-8") as f:
				_cmc_cache["_map"] = json.load(f).get("base_to_coin") or {}
		except Exception:
			_cmc_cache["_map"] = {}
	return _cmc_cache["_map"]


def _cmc_file_load():
	if "_file" not in _cmc_cache:
		try:
			with open(CMC_JSON, "r", encoding="utf-8") as f:
				_cmc_cache["_file"] = _normalize_bstock(json.load(f))
		except Exception:
			_cmc_cache["_file"] = {}
	return _cmc_cache["_file"]


def _cmc_snapshot(symbols, ttl=300):
	"""优先读本地聚合的 C_cmc.json；没有再走 CMC API。"""
	data = _cmc_file_load()
	if data:
		return {k: v for k, v in data.items() if k in symbols}
	now = time.time()
	if _cmc_cache["dss"] and now - _cmc_cache["ts"] < ttl:
		return _cmc_cache["dss"]
	key = _cmc_key()
	if not key or not symbols:
		return {}
	import requests
	response = requests.get(CMC_LISTINGS_URL, params={"limit": 5000, "convert": "USD"},
		headers={"X-CMC_PRO_API_KEY": key, "Accept": "application/json"}, timeout=(5, 20))
	response.raise_for_status()
	dss = {}
	for d in response.json().get("data", []):
		s = (d.get("symbol") or "").upper()
		if not s or s not in symbols:
			continue
		d = _flatten_cmc(d)
		old = dss.get(s)
		if old is None or (d.get("cmc_rank") or 10 ** 9) < (old.get("cmc_rank") or 10 ** 9):
			dss[s] = d
	_cmc_cache.update({"ts": now, "dss": dss})
	return dss


def _fmt_number(n):
	try:
		n = float(n)
	except Exception:
		return ""
	for unit, div in (("万亿", 1e12), ("亿", 1e8), ("万", 1e4)):
		if abs(n) >= div:
			return ("%.2f" % (n / div)).rstrip("0").rstrip(".") + unit
	return ("%.2f" % n).rstrip("0").rstrip(".")


# ---------------------------------------------------------------------------
# 历史高低（月线，最多 1000 根），本地缓存
# ---------------------------------------------------------------------------

def _history_cache_load():
	try:
		with open(HISTORY_CACHE, "r", encoding="utf-8") as f:
			return json.load(f)
	except Exception:
		return {}


def _history_cache_save(cache):
	try:
		HISTORY_CACHE.parent.mkdir(parents=True, exist_ok=True)
		tmp = str(HISTORY_CACHE) + ".tmp"
		with open(tmp, "w", encoding="utf-8") as f:
			json.dump(cache, f, ensure_ascii=False)
		os.replace(tmp, HISTORY_CACHE)
	except Exception:
		pass


def _ts(ms):
	try:
		return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ms) / 1000))
	except Exception:
		return ""


def _calc_history(symbol, market, rows):
	if not rows:
		return None
	lows = [(_f(r[3]), int(r[0])) for r in rows]
	highs = [(_f(r[4]), int(r[0])) for r in rows]
	lows = [x for x in lows if x[0] is not None]
	highs = [x for x in highs if x[0] is not None]
	if not lows or not highs:
		return None
	lo = min(lows)
	hi = max(highs)
	return {
		"symbol": symbol, "market": market,
		"low": lo[0], "low_time": _ts(lo[1]),
		"high": hi[0], "high_time": _ts(hi[1]),
		"ts": int(time.time()),
	}


def get_all_time_high_low(symbol, market="spot", client=None, refresh=False, source="auto"):
	"""单个 symbol 的历史最低/最高（月线，最多 1000 根），结果缓存到 C_history.json。"""
	cache = _history_cache_load()
	key = "%s:%s" % (market, symbol)
	if not refresh and key in cache:
		return cache[key]
	h = _calc_history(symbol, market, _klines(symbol, market, client, source=source))
	if h:
		cache[key] = h
		_history_cache_save(cache)
	return h


def update_history(coins=None, client=None, workers=4, refresh=False, source="auto"):
	"""批量补齐历史高低缓存。coins=None 表示全部 coin。"""
	data = get_coin_dict(client=client, use_cmc=False, history=False, source=source, flat=False)
	if coins is None:
		coins = list(data)
	elif isinstance(coins, str):
		coins = [c.strip() for c in coins.split(",") if c.strip()]
	jobs = []
	for k in coins:
		c = data.get(k)
		if not c:
			continue
		if c.get("spot"):
			jobs.append(("spot", c["spot"]["symbol"]))
		elif c.get("futures"):
			jobs.append(("usdm", c["futures"]["symbol"]))
	cache = _history_cache_load()
	jobs = [j for j in jobs if refresh or "%s:%s" % j not in cache]

	def work(market, symbol):
		return _calc_history(symbol, market, _klines(symbol, market, client, source=source))

	done = 0
	with ThreadPoolExecutor(max_workers=workers) as ex:
		futs = {ex.submit(work, m, s): (m, s) for m, s in jobs}
		for fu in as_completed(futs):
			try:
				h = fu.result()
			except Exception:
				continue
			if h:
				cache["%s:%s" % (h["market"], h["symbol"])] = h
				done += 1
	_history_cache_save(cache)
	return {"total": len(jobs), "updated": done, "cached": len(cache)}


# ---------------------------------------------------------------------------
# coin 级统筹视图
# ---------------------------------------------------------------------------

def _pick_symbol(symbols, quotes):
	ss = set(symbols)
	for q in quotes:
		for s in ss:
			if s.endswith(q) and len(s) > len(q):
				return s
	return sorted(ss)[0] if ss else ""


def _new_coin(key):
	c = {"coin": key, "b": key, "symbol": key, "name": key, "slug": None,
		"tags": [], "spot": {}, "futures": {}, "history": {},
		"has_spot": False, "has_futures": False, "bases": [],
		"min_notional": None, "future_quote_volume_24h": None,
		"T.market_cap": "", "price": None, "cp": None, "market_cap": None}
	for k in CMC_FIELDS:
		c.setdefault(k, None)
	for k in EXTRA_FIELDS:
		c.setdefault(k, None)
	return c


def _apply_cmc(c, d):
	for k in CMC_FIELDS:
		v = d.get(k)
		if v is not None:
			c[k] = v
	for k in EXTRA_FIELDS:
		if k in d:
			c[k] = d[k]
	c["tags"] = d.get("tags") or []
	if not c.get("name") or c.get("name") == c.get("coin"):
		c["name"] = d.get("name") or c.get("coin")
	c["slug"] = d.get("slug") or c.get("slug")
	c["symbol"] = (d.get("symbol") or c.get("symbol") or c.get("coin"))


def _normalize_base(base, bases):
	for pre in ("1000", "10000", "1M"):
		if base.startswith(pre) and base[len(pre):] in bases:
			return base[len(pre):]
	return base


def _spot_entry(base, infos, ticker):
	symbols = sorted({d["symbol"] for d in infos})
	sym = _pick_symbol(symbols, ("USDT", "USDC", "FDUSD", "BTC", "ETH", "BNB", "TRY", "EUR"))
	d = next(x for x in infos if x["symbol"] == sym)
	t = ticker.get(sym, {})
	return {
		"symbol": sym, "symbols": symbols, "base": base, "quote": d.get("quote"),
		"price": _f(t.get("lastPrice")),
		"high_24h": _f(t.get("highPrice")),
		"low_24h": _f(t.get("lowPrice")),
		"quote_volume_24h": _f(t.get("quoteVolume")),
		"volume_24h": _f(t.get("volume")),
		"price_change_percent_24h": _f(t.get("priceChangePercent")),
		"tickSize": d.get("tickSize"), "stepSize": d.get("stepSize"),
		"minQty": d.get("minQty"), "minNotional": _f(d.get("minNotional")),
	}


def _futures_entry(base, infos, ticker):
	symbols = sorted({d["symbol"] for d in infos})
	sym = _pick_symbol(symbols, ("USDT", "USDC", "USD1", "U", "BTC"))
	d = next(x for x in infos if x["symbol"] == sym)
	t = ticker.get(sym, {})
	return {
		"symbol": sym, "symbols": symbols, "base": base, "quote": d.get("quote"),
		"price": _f(t.get("lastPrice")),
		"high_24h": _f(t.get("highPrice")),
		"low_24h": _f(t.get("lowPrice")),
		"quote_volume_24h": _f(t.get("quoteVolume")),
		"volume_24h": _f(t.get("volume")),
		"price_change_percent_24h": _f(t.get("priceChangePercent")),
		"contractType": d.get("contractType"),
		"underlyingType": d.get("underlyingType"),
		"tickSize": d.get("tickSize"), "stepSize": d.get("stepSize"),
		"minNotional": _f(d.get("minNotional")),
	}


def _merge_side(c, side, entry):
	old = c.get(side) or {}
	if not old:
		c[side] = entry
	else:
		merged = dict(old)
		symbols = sorted(set(old.get("symbols", [])) | set(entry.get("symbols", [])))
		if (entry.get("quote_volume_24h") or 0) > (old.get("quote_volume_24h") or 0):
			merged.update(entry)
		merged["symbols"] = symbols
		c[side] = merged
	c["has_" + side] = True


def _flatten_coin(c):
	"""把 spot/futures/history/platform 这几个子 dict 拍平成前缀键。"""
	r = {}
	for k, v in c.items():
		if k in ("spot", "futures", "history", "platform"):
			continue
		r[k] = v
	for side in ("spot", "futures", "history"):
		for k, v in (c.get(side) or {}).items():
			r[side + "_" + k] = v
	platform = c.get("platform")
	if isinstance(platform, dict):
		for k, v in platform.items():
			r["platform_" + k] = v
	return r


def get_coin_dict(client=None, use_cmc=True, history="cache", source="auto", flat=True):
	"""以 coin 为键，统筹 spot + future（+ 可选 CMC）信息。

	flat=True（默认）返回扁平结构：spot/futures/history/platform 不再嵌套，
	分别展开为 spot_xxx / futures_xxx / history_xxx / platform_xxx。
	flat=False 保留原来的嵌套结构。

	history:
		'cache'  只合并本地历史高低缓存（默认，快）
		False    不带历史高低
		True     先补齐缺失的历史高低（慢，会并发请求 klines）
	"""
	spot = get_spot_trading(client, source)
	fut = get_futures_trading(client, source)
	st = _tickers("spot", client, source)
	ft = _tickers("usdm", client, source)

	spot_by_base = {}
	for d in spot.values():
		spot_by_base.setdefault(d["base"], []).append(d)
	fut_by_base = {}
	for d in fut.values():
		fut_by_base.setdefault(d["base"], []).append(d)

	bases = sorted(set(spot_by_base) | set(fut_by_base))
	# TradFi 合约（股票/商品/FX）的 base 与加密 base 在 Binance 上互不重叠，
	# 但加密 base 去掉 1000 前缀后可能撞上股票名（如 1000CAT vs CAT）。
	tradifi_bases = set()
	for b, infos in fut_by_base.items():
		for x in infos:
			if (x.get("underlyingType") or "COIN") != "COIN":
				tradifi_bases.add(b)
				break
	crypto_bases = set(bases) - tradifi_bases
	dss = _cmc_snapshot(set(b.upper() for b in bases)) if use_cmc else {}
	cmap = _coin_map() if use_cmc else {}

	coins = {}
	key_slug = {}
	for base in bases:
		cmc = dss.get(base.upper())
		canonical = cmap.get(base)
		if canonical:
			key = canonical
			cmc = dss.get(canonical.upper()) or dss.get(base.upper())
		elif base in tradifi_bases:
			key = base
		else:
			key = ((cmc or {}).get("symbol") or "").upper() or _normalize_base(base, crypto_bases)
			if key in tradifi_bases:
				key = base
		slug = (cmc or {}).get("slug")
		if not canonical and key in key_slug and slug and key_slug[key] and key_slug[key] != slug:
			key = base
		key_slug.setdefault(key, slug)

		c = coins.setdefault(key, _new_coin(key))
		c["bases"].append(base)
		if cmc:
			_apply_cmc(c, cmc)
		if base in spot_by_base:
			_merge_side(c, "spot", _spot_entry(base, spot_by_base[base], st))
		if base in fut_by_base:
			_merge_side(c, "futures", _futures_entry(base, fut_by_base[base], ft))

	cache = _history_cache_load() if history in (True, "cache") else {}
	for c in coins.values():
		if c.get("market_cap_basis") == "underlying_company" and c.get("underlying_name"):
			c["name"] = c["underlying_name"]
		spot = c.get("spot") or {}
		fut = c.get("futures") or {}
		if spot:
			c["b"] = spot.get("base") or c["coin"]
		else:
			c["b"] = ""
		c["min_notional"] = spot.get("minNotional")
		if c["min_notional"] is None:
			c["min_notional"] = fut.get("minNotional")
		c["future_quote_volume_24h"] = fut.get("quote_volume_24h")
		price = (c.get("spot") or {}).get("price") or (c.get("futures") or {}).get("price") \
			or c.get("price")
		c["price"] = price
		c["cp"] = price
		c["T.market_cap"] = _fmt_number(c.get("market_cap"))
		c["bf"] = (c.get("futures") or {}).get("symbol") or ""
		if history:
			h = cache.get("spot:" + ((c.get("spot") or {}).get("symbol") or ""))
			if not h:
				h = cache.get("usdm:" + ((c.get("futures") or {}).get("symbol") or ""))
			if h:
				c["history"] = h

	if history is True:
		update_history(list(coins), client, source=source)
		cache = _history_cache_load()
		for c in coins.values():
			h = cache.get("spot:" + ((c.get("spot") or {}).get("symbol") or ""))
			if not h:
				h = cache.get("usdm:" + ((c.get("futures") or {}).get("symbol") or ""))
			if h:
				c["history"] = h
	if flat:
		return {k: _flatten_coin(v) for k, v in coins.items()}
	return coins


def get_coin(coin, client=None, use_cmc=True, history="cache", source="auto", flat=True):
	"""只取一个 coin，避免 RPC 返回大对象。

	支持映射表里的任一名，例如 SPCX / SPCXUSDT / SPCXB 都能取到同一行。
	"""
	key = str(coin).strip().upper()
	if key.endswith("USDT"):
		key = key[:-4]
	d = get_coin_dict(client=client, use_cmc=use_cmc, history=history,
		source=source, flat=flat)
	if key in d:
		return d[key]
	canonical = _coin_map().get(key)
	if canonical and canonical in d:
		return d[canonical]
	return None


def _norm_stock_code(code):
	c = str(code).strip().upper()
	if "." in c:
		return c
	if c.isdigit():
		if len(c) == 6:
			if c[0] == "6":
				return c + ".SS"
			if c[0] in "03":
				return c + ".SZ"
			if c[0] in "48":
				return c + ".BJ"
		if len(c) in (4, 5):
			return c.zfill(5) + ".HK"
	return c


def _stock_code_key(code):
	s = str(code).strip().upper()
	if s.endswith(".HK"):
		return (s[:-3].lstrip("0") or "0") + ".HK"
	return s


def _stock_view(rec):
	return {
		"symbol": rec.get("underlying_symbol"),
		"name": rec.get("underlying_name") or rec.get("name"),
		"market_cap": rec.get("market_cap"),
		"market_cap_local": rec.get("market_cap_local"),
		"currency": rec.get("market_cap_currency") or rec.get("underlying_currency"),
		"price": rec.get("underlying_price"),
		"market_cap_type": rec.get("market_cap_type"),
	}


def get_stock_market_cap(code):
	"""按 A股/港股/美股代码或 Binance base 返回底层公司市值（USD）。

	数据来自 C_cmc.json（由 pty127 上的 c_enrich.py 刷新），本地不发起网络请求。
	例：get_stock_market_cap('300308') / ('02513.HK') / ('PFE') / ('ZHONGJI')
	"""
	data = _cmc_file_load()
	key = str(code).strip().upper()
	rec = data.get(key)
	if rec and (rec.get("market_cap") or 0) > 0 and rec.get("market_cap_type") in ("equity", "etf_aum"):
		return _stock_view(rec)
	target = _stock_code_key(_norm_stock_code(code))
	for rec in data.values():
		sym = rec.get("underlying_symbol")
		if sym and _stock_code_key(sym) == target and (rec.get("market_cap") or 0) > 0:
			return _stock_view(rec)
	return None


def get_metal_market_cap(name):
	"""黄金/白银/铂金/钯金全球地上存量市值（USD）。"""
	aliases = {
		"GOLD": "XAU", "XAU": "XAU", "黄金": "XAU",
		"SILVER": "XAG", "XAG": "XAG", "白银": "XAG",
		"PLATINUM": "XPT", "XPT": "XPT", "铂金": "XPT",
		"PALLADIUM": "XPD", "XPD": "XPD", "钯金": "XPD",
	}
	raw = str(name).strip()
	base = aliases.get(raw.upper()) or aliases.get(raw)
	if not base:
		return None
	rec = _cmc_file_load().get(base) or {}
	if not rec:
		return None
	return {
		"symbol": base,
		"name": rec.get("name"),
		"market_cap": rec.get("market_cap"),
		"market_cap_type": rec.get("market_cap_type"),
		"metal_price_usd_oz": rec.get("metal_price_usd_oz"),
		"above_ground_tonnes": rec.get("above_ground_tonnes"),
		"note": rec.get("market_cap_note"),
	}


# 常用别名
stats = get_stats
summary = get_summary
get_spot = get_spot_trading
get_futures = get_futures_trading
get_bstock = get_bstock_trading
get_coinm = get_coinm_trading
get_coins = get_coin_dict
stock_market_cap = get_stock_market_cap
metal_market_cap = get_metal_market_cap


if __name__ == "__main__":
	print(get_summary())
