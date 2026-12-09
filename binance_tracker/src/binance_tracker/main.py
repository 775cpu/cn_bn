import argparse
import asyncio
import logging
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from .config import Settings
from .logging_setup import setup_logging
from .service import BinanceTracker, normalize_symbol
from .console_log import async_print
from .hard_exit import install_hard_interrupt

# RPC/HTTP 服务复用上游多通道库 multi_mqtt 的 server_http（本地 rpc.py 已彻底废弃）。
# 该库是若干独立顶层模块（server_http / rpc_executor / rpc_config），需要把目录加进
# sys.path；允许用环境变量 MULTI_MQTT_DIR 覆盖，不把机器路径写死在代码里。
_MULTI_MQTT_DIR = os.environ.get('MULTI_MQTT_DIR') or r'C:\test\github\multi_mqtt'
if _MULTI_MQTT_DIR not in sys.path:
    sys.path.insert(0, _MULTI_MQTT_DIR)
import server_http
# import X  # RPC: r=X.klines(symbol='BTCUSDT')

def chart_page(response, symbol=None, interval=None, time=None):
    symbol = str(symbol or next(iter(tracker.subscribed_symbols), "BTCUSDT")).upper()
    interval = str(interval or tracker.settings.intervals[0])
    if symbol not in tracker.books:
        symbol = next(iter(tracker.subscribed_symbols), "BTCUSDT")
    if interval not in tracker.settings.intervals:
        interval = tracker.settings.intervals[0]
    # Optional ms-timestamp anchor: the frontend loads the history window around it
    # and positions the view/crosshair there (shareable URL for a specific bar time).
    try:
        initial_time = int(time)
    except (TypeError, ValueError):
        initial_time = 0
    if initial_time < 0:
        initial_time = 0
    page = (Path(__file__).resolve().parents[2] / "realtime_chart" / "dist" / "index.html").read_text(encoding="utf-8")
    ticker_data = tracker.get_ticker24h()
    page = page.replace("</head>", f"<script>window.__SYMBOLS__={json.dumps(sorted(tracker.subscribed_symbols))};window.__INTERVALS__={json.dumps(list(tracker.settings.intervals))};window.__INITIAL_SYMBOL__={json.dumps(symbol)};window.__INITIAL_INTERVAL__={json.dumps(interval)};window.__INITIAL_TIME__={initial_time};window.__TICKERS__={json.dumps(ticker_data['tickers'], ensure_ascii=False)};window.__TICKER_TIME__={ticker_data['time']};</script></head>")
    response.set_header("Content-Type", "text/html; charset=utf-8")
    # 每次请求都读盘重发，禁止浏览器启发式缓存，否则前端重新构建后刷新拿到的仍是旧页面
    response.set_header("Cache-Control", "no-store, must-revalidate")
    response.set_data(page)

def chart_history(response, symbol, interval, end_time=0, limit=100, start_time=0):
    """Return bars through the existing RPC HTTP endpoint.

    end_time>0: bars strictly before it (older paging, forward in klinecharts terms);
    start_time>0: bars at/after it (newer paging, backward when dragging right)."""
    symbol = str(symbol).upper()
    interval = str(interval)
    try:
        end_time = int(end_time)
        start_time = int(start_time)
        limit = min(max(int(limit), 1), 1000)
    except (TypeError, ValueError, OverflowError):
        logging.getLogger("error").warning(
            "invalid chart history arguments symbol=%r interval=%r end_time=%r start_time=%r limit=%r",
            symbol, interval, end_time, start_time, limit,
        )
        response.set_status(400)
        response.set_header("Content-Type", "application/json; charset=utf-8")
        response.set_data(json.dumps({"error": "end_time、start_time 和 limit 必须是整数"}, ensure_ascii=False))
        return
    if end_time <= 0 and start_time <= 0:
        response.set_status(400)
        response.set_header("Content-Type", "application/json; charset=utf-8")
        response.set_data(json.dumps({"error": "必须提供 end_time 或 start_time"}, ensure_ascii=False))
        return
    if symbol not in tracker.books or interval not in tracker.settings.intervals:
        response.set_status(400)
        response.set_header("Content-Type", "application/json; charset=utf-8")
        response.set_data(json.dumps({"error": "无效的 symbol 或周期"}, ensure_ascii=False))
        return
    if not tracker._loop or not tracker._client:
        response.set_status(503)
        response.set_header("Content-Type", "application/json; charset=utf-8")
        response.set_data(json.dumps({"error": "行情服务尚未准备完成"}, ensure_ascii=False))
        return
    if start_time > 0:
        coro = tracker._client.klines(symbol, interval, limit, start_time=start_time)
        rpc_desc = f"start_time={start_time}"
    else:
        coro = tracker._client.klines(symbol, interval, limit, end_time=end_time - 1)
        rpc_desc = f"end_time={end_time}"
    future = asyncio.run_coroutine_threadsafe(coro, tracker._loop)
    try:
        bars = [bar.as_dict() for bar in future.result(timeout=20)]
    except Exception:
        logging.getLogger("error").exception(
            "chart history RPC failed symbol=%s interval=%s %s limit=%d",
            symbol, interval, rpc_desc, limit,
        )
        response.set_status(502)
        bars = []
    response.set_header("Content-Type", "application/json; charset=utf-8")
    response.set_data(json.dumps({"type": "history", "symbol": symbol, "interval": interval, "bars": bars}, ensure_ascii=False))

def chart_drill_extreme(symbol, start_time, interval, side="high"):
    """Pure-text RPC API: server-side recursive drill-down from a selected bar to the exact
    1s bar where its high (side='high') or low (side='low') occurred. The recursion
    (coarse interval -> finer -> 1s, each level <=1000 bars in one REST request) runs
    entirely on the server. Call as
    r=chart_drill_extreme(symbol='ETHUSDT',start_time=1788000000000,interval='12h',side='high');
    returns JSON {"ok": true, "bar": <1s kline dict>, "path": [{interval, open_time, high, low}, ...]}."""
    def reply(payload: dict) -> str:
        return json.dumps(payload, ensure_ascii=False)

    try:
        symbol = normalize_symbol(symbol)
        start_time = int(start_time)
        interval = str(interval)
        side = str(side)
    except (TypeError, ValueError):
        return reply({"ok": False, "error": "start_time 必须是整数毫秒时间戳"})
    if side not in ("high", "low"):
        return reply({"ok": False, "error": "side 必须是 high 或 low"})
    if symbol not in tracker.books:
        return reply({"ok": False, "error": f"未订阅 {symbol}"})
    if not tracker._loop or not tracker._client:
        return reply({"ok": False, "error": "行情服务尚未准备完成"})
    future = asyncio.run_coroutine_threadsafe(
        tracker.drill_extreme(symbol, start_time, interval, side), tracker._loop
    )
    try:
        result = future.result(timeout=60)
    except Exception as exc:
        logging.getLogger("error").exception(
            "chart drill extreme failed symbol=%s start_time=%s interval=%s side=%s", symbol, start_time, interval, side
        )
        return reply({"ok": False, "error": f"钻取失败: {type(exc).__name__}: {exc}"})
    logging.getLogger("app").info(
        "chart drill extreme ok symbol=%s side=%s levels=%d 1s_time=%d",
        symbol, side, len(result["path"]), result["bar"]["open_time"],
    )
    return reply({"ok": True, "symbol": symbol, "interval": interval, **result})

def chart_add_symbol(symbol):
    """Pure-text RPC API: subscribe a new symbol at runtime (auto-subscribe WS stream,
    REST-calibrate klines, load price precision). Call as r=chart_add_symbol(symbol='ETHUSDT');
    returns a JSON string."""
    def reply(payload: dict) -> str:
        return json.dumps(payload, ensure_ascii=False)

    try:
        symbol = normalize_symbol(symbol)
    except ValueError:
        return reply({"ok": False, "error": f"无效的 symbol: {symbol!r}"})
    already = symbol in tracker.subscribed_symbols
    payload = {"ok": True, "symbol": symbol, "added": not already, "symbols": sorted(tracker.subscribed_symbols)}
    if not already:
        if not tracker._loop or not tracker._client:
            return reply({"ok": False, "error": "行情服务尚未准备完成"})
        tracker.add_symbols(symbol)  # creates the book and triggers a WS resubscribe via _changed
        future = asyncio.run_coroutine_threadsafe(tracker.calibrate_new_symbol(symbol), tracker._loop)
        try:
            future.result(timeout=60)
        except Exception as exc:
            logging.getLogger("error").exception("chart add symbol failed symbol=%s", symbol)
            tracker.remove_symbols(symbol)  # roll back: unsubscribe stream and drop the empty book
            with tracker._symbols_lock:
                tracker.books.pop(symbol, None)
            return reply({"ok": False, "error": f"订阅 {symbol} 失败: {exc}"})
        payload["symbols"] = sorted(tracker.subscribed_symbols)
        logging.getLogger("app").info("chart add symbol ok symbol=%s total=%d", symbol, len(payload["symbols"]))
    return reply(payload)

def chart_ticker24h():
    """Pure-text RPC API: return the cached 24hr ticker list (all spot symbols),
    refreshed together with the periodic calibration. Call as r=chart_ticker24h();
    returns a JSON string: {"ok": true, "time": <ms>, "tickers": [{"symbol", "lastPrice", "priceChangePercent"}, ...]}"""
    data = tracker.get_ticker24h()
    return json.dumps({"ok": True, "time": data["time"], "tickers": data["tickers"]}, ensure_ascii=False)

def chart_remove_symbol(symbol):
    """Pure-text RPC API: unsubscribe a symbol at runtime (drop the WS stream and its book).
    Call as r=chart_remove_symbol(symbol='ETHUSDT'); returns a JSON string."""
    def reply(payload: dict) -> str:
        return json.dumps(payload, ensure_ascii=False)

    try:
        symbol = normalize_symbol(symbol)
    except ValueError:
        return reply({"ok": False, "error": f"无效的 symbol: {symbol!r}"})
    if symbol not in tracker.subscribed_symbols:
        return reply({"ok": True, "symbol": symbol, "removed": False, "symbols": sorted(tracker.subscribed_symbols)})
    tracker.remove_symbols(symbol)
    logging.getLogger("app").info("chart remove symbol symbol=%s remaining=%d", symbol, len(tracker.subscribed_symbols))
    return reply({"ok": True, "symbol": symbol, "removed": True, "symbols": sorted(tracker.subscribed_symbols)})

def reload_price_precisions():
    if not tracker._loop or not tracker._client:
        return {"ok": False, "error": "行情服务尚未准备完成", "price_precisions": dict(tracker._price_precisions)}
    future = asyncio.run_coroutine_threadsafe(tracker.reload_price_precisions(), tracker._loop)
    try:
        loaded = future.result(timeout=30)
    except Exception as exc:
        logging.getLogger("error").exception("manual price precision reload failed")
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "price_precisions": dict(tracker._price_precisions)}
    return {"ok": loaded, "price_precisions": dict(tracker._price_precisions)}

def resolve_verify_ssl(mode: str, configured: bool, insecure: bool = False) -> bool:
    if insecure:
        return False
    if mode == "direct":
        return False
    return configured

async def run(args: argparse.Namespace) -> None:
    direct_ip = args.ip or args.rest_ip
    direct_ws_ip = args.ws_ip or args.ip
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = Path(__file__).resolve().parents[2] / config_path
    if config_path.exists():
        print(f"[配置] 读取 {config_path.resolve()}", flush=True)
        settings = Settings.from_python(config_path)
    else:
        print(f"[配置] 未找到 {args.config}，使用默认配置", flush=True)
        settings = Settings()
    mode = args.network_mode or settings.network_mode
    rest_ips = (args.rest_ip or args.ip,) if args.rest_ip or args.ip else settings.rest_ips
    ws_ips = (args.ws_ip or args.ip,) if args.ws_ip or args.ip else settings.ws_ips
    if mode != "direct":
        rest_ips, ws_ips = (), ()
    settings = replace(settings, symbols=tuple(args.symbols or settings.symbols), network_mode=mode, direct_ip=direct_ip, direct_ws_ip=direct_ws_ip, rest_ips=rest_ips, ws_ips=ws_ips, verify_ssl=resolve_verify_ssl(mode, settings.verify_ssl, args.insecure))
    setup_logging(settings.log_dir, settings.log_max_bytes, settings.log_backup_count)
    global tracker,rpc_server
    tracker = BinanceTracker(settings)
    tracker.add_symbols(*settings.symbols)
    logging.getLogger("app").info("starting tracker symbols=%s", sorted(tracker.subscribed_symbols))
    # 命名空间直接用 main 模块的 globals：tracker/rpc_server 已 global 声明，chart_page /
    # chart_history 等也都是模块级函数，RPC 里可直接引用（multi_mqtt 的执行器只认 globals，
    # 不再有 locals 参数，任何只存在于 run() 局部的名字 RPC 里都看不到）。
    # rpc_timeout：单条 RPC 的等待上限，主循环被冻死或代码卡住时请求线程到点返回 500，
    # 而不是永久挂死；取 60s 是为了容下 chart_history(内层 20s 超时) 与 chart_drill_extreme。
    # persist_aliases=False：别名不落盘，避免改写上游库目录里的 multi_mqtt/rpc.json。
    # log_sink=async_print：访问日志进后台线程，控制台被选中/暂停时不再阻塞请求线程。
    rpc_server = server_http.start_rpc_server(
        port=args.port, key='', globals=globals(),
        redirect_root='/chart_page(p)',
        websocket_handlers={'/chart-ws': tracker.chart_websocket},
        log_sink=async_print, persist_aliases=False, rpc_timeout=60,
    )

    try:
        await tracker.start()
    except Exception as exc:
        print(f"[启动失败] {type(exc).__name__}: {exc}", flush=True)
        raise
    # 执行器不再自动扫描 tracker._loop：要等 tracker.start() 建好 aiohttp 会话后回填，
    # 否则 RPC 里的顶层 await 会在 worker 线程新建 event loop，跨 loop 操作直接报错。
    rpc_server.rpc_config['executor'].main_loop = tracker._loop
    try:
        await asyncio.Event().wait()
    finally:
        await tracker.stop()
    

def main() -> None:

    parser = argparse.ArgumentParser(description="Realtime Binance multi-period kline tracker")
    parser.add_argument("--config", default="config.py", help="Python 配置文件")
    parser.add_argument("--symbols", nargs="+", help="覆盖配置文件中的 symbol 列表")
    parser.add_argument("--ip", help="同时指定 REST 和 WebSocket 的 Binance IP")
    parser.add_argument("--rest-ip", help="仅指定 REST API IP")
    parser.add_argument("--ws-ip", help="仅指定 WebSocket IP")
    parser.add_argument("--insecure", action="store_true", help="指定 IP 直连时关闭 TLS 证书校验")
    parser.add_argument("--network-mode", choices=("direct", "domain", "proxy"), help="网络模式，默认读取配置")
    parser.add_argument("--port", "-p", type=int, default=9900, help="RPC/HTTP 服务端口，默认 9900")
    # Ctrl+C 看门狗：主线程卡在 sendall/控制台写等 C 调用里时也能保证退出
    install_hard_interrupt(grace=3.0)
    asyncio.run(run(parser.parse_args()))

if __name__ == "__main__":
    main()
