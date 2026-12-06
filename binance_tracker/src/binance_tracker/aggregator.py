from collections import deque
from datetime import datetime, timezone
from .config import INTERVAL_MS
from .indicators import bollinger
from .models import Kline

class SymbolBook:
    def __init__(self, symbol: str, intervals: tuple[str, ...], boll_period: int = 20, boll_stddev: float = 2.0, maxlen: int = 500):
        self.symbol = symbol.upper()
        self.intervals = intervals
        self._bars = {interval: deque(maxlen=maxlen) for interval in intervals}
        self.boll_period, self.boll_stddev = boll_period, boll_stddev
        # 数据可信度标记：出现超长时间缺口时置 True，由上层触发 REST 校准
        self.stale = False
        # 过期/乱序成交（连接挂起后读到的旧缓冲）丢弃计数
        self.dropped_trades = 0

    def _new_bar(self, interval: str, open_time: int, price: float) -> Kline:
        return Kline(open_time, price, price, price, price)

    @staticmethod
    def _bucket(interval: str, timestamp_ms: int) -> int:
        if interval != "1M":
            step = INTERVAL_MS[interval]
            return timestamp_ms - timestamp_ms % step
        date = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)
        return int(datetime(date.year, date.month, 1, tzinfo=timezone.utc).timestamp() * 1000)

    @staticmethod
    def _next_bucket(interval: str, open_time: int) -> int:
        if interval != "1M":
            return open_time + INTERVAL_MS[interval]
        date = datetime.fromtimestamp(open_time / 1000, tz=timezone.utc)
        year, month = (date.year + 1, 1) if date.month == 12 else (date.year, date.month + 1)
        return int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp() * 1000)

    def _gap_limit_ms(self, interval: str) -> int:
        """单次允许自动补 bar 的最大缺口；超过则视为挂起/断流，交给 REST 校准。"""
        step = INTERVAL_MS.get(interval)
        if step is None:  # 1M
            step = 32 * INTERVAL_MS["1d"]
        return max(step * 10, 300_000)

    def _advance(self, interval: str, timestamp_ms: int) -> bool:
        """将最后一根 bar 推进到目标时间；返回是否因缺口过大而跳过补 bar。"""
        bars = self._bars[interval]
        if not bars:
            return False
        target = self._bucket(interval, timestamp_ms)
        if bars[-1].open_time >= target:
            return False
        if target - bars[-1].open_time > self._gap_limit_ms(interval):
            # 进程/系统挂起造成的超长缺口：不要逐根伪造 K 线，交给 REST 校准补齐
            return True
        while bars[-1].open_time < target:
            bars[-1].closed = True
            bars.append(self._new_bar(interval, self._next_bucket(interval, bars[-1].open_time), bars[-1].close))
        return False

    def _update_latest_boll(self, interval: str) -> None:
        bars = self._bars[interval]
        if bars:
            closes = [item.close for item in list(bars)[-self.boll_period:]]
            bars[-1].upper, bars[-1].middle, bars[-1].lower = bollinger(closes, self.boll_period, self.boll_stddev)

    def update_trade(self, price: float, quantity: float, timestamp_ms: int, quote_quantity: float = 0.0) -> None:
        for interval in self.intervals:
            bucket = self._bucket(interval, timestamp_ms)
            bars = self._bars[interval]
            if not bars:
                bars.append(self._new_bar(interval, bucket, price))
            else:
                if bucket < bars[-1].open_time:
                    # 过期/乱序成交（常见于连接挂起后读到的旧缓冲）：直接丢弃，不能写进最新 bar
                    self.dropped_trades += 1
                    continue
                if self._advance(interval, timestamp_ms):
                    self.stale = True
                if bars[-1].open_time < bucket:
                    bars[-1].closed = True
                    bars.append(self._new_bar(interval, bucket, price))
            bar = bars[-1]
            if bar.trades == 0:
                bar.open = bar.high = bar.low = price
            bar.high = max(bar.high, price)
            bar.low = min(bar.low, price)
            bar.close = price
            bar.volume += quantity
            bar.quote_volume += quote_quantity
            bar.trades += 1
            closes = [item.close for item in list(bars)[-self.boll_period:]]
            bar.upper, bar.middle, bar.lower = bollinger(closes, self.boll_period, self.boll_stddev)

    def advance(self, timestamp_ms: int) -> bool:
        gapped = False
        for interval in self.intervals:
            if self._advance(interval, timestamp_ms):
                gapped = True
            self._update_latest_boll(interval)
        if gapped:
            self.stale = True
        return gapped

    def replace(self, interval: str, klines: list[Kline]) -> None:
        ordered = {bar.open_time: bar for bar in klines}
        self._bars[interval].clear()
        self._bars[interval].extend(sorted(ordered.values(), key=lambda bar: bar.open_time))
        closes: list[float] = []
        for bar in self._bars[interval]:
            closes.append(bar.close)
            bar.upper, bar.middle, bar.lower = bollinger(closes, self.boll_period, self.boll_stddev)

    def merge_mismatch(self, interval: str, klines: list[Kline]) -> None:
        """Replace closed history while retaining the locally newer active bar."""
        current = self._bars[interval][-1] if self._bars[interval] else None
        active = current if current and not current.closed else None
        merged = list(klines)
        # trades == 0 的活跃 bar 是补出来的假数据（挂起恢复/跳空），让 REST 覆盖它
        if active and active.trades > 0 and (not klines or active.open_time >= klines[-1].open_time):
            merged = [bar for bar in merged if bar.open_time != active.open_time]
            merged.append(active)
        self.replace(interval, merged)

    def bars(self, interval: str) -> tuple[Kline, ...]:
        return tuple(self._bars[interval])

    def snapshot(self, interval: str, count: int = 1) -> list[dict]:
        return [bar.as_dict() for bar in list(self._bars[interval])[-count:]]
