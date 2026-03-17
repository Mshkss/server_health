import asyncio
import logging
import os
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional

from telegram import Bot
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.request import HTTPXRequest


@dataclass
class CpuTimes:
    idle: int
    total: int


@dataclass
class Sample:
    ts: float
    cpu: float
    mem: float


class HostMetrics:
    def __init__(self, proc_root: str = "/proc") -> None:
        self.proc_root = proc_root

    def _read_proc_stat(self) -> CpuTimes:
        path = os.path.join(self.proc_root, "stat")
        with open(path, "r", encoding="utf-8") as f:
            first = f.readline().strip()

        parts = first.split()
        if not parts or parts[0] != "cpu":
            raise RuntimeError("unexpected /proc/stat format")

        values = [int(v) for v in parts[1:]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        total = sum(values)
        return CpuTimes(idle=idle, total=total)

    def _read_mem_percent(self) -> float:
        path = os.path.join(self.proc_root, "meminfo")
        mem_total_kb: Optional[int] = None
        mem_available_kb: Optional[int] = None

        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    mem_total_kb = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    mem_available_kb = int(line.split()[1])

        if not mem_total_kb or mem_available_kb is None:
            raise RuntimeError("failed to parse /proc/meminfo")

        used_kb = mem_total_kb - mem_available_kb
        return (used_kb / mem_total_kb) * 100.0

    def read_mem_percent(self) -> float:
        return self._read_mem_percent()

    def read_loadavg(self) -> tuple[float, float, float]:
        path = os.path.join(self.proc_root, "loadavg")
        with open(path, "r", encoding="utf-8") as f:
            parts = f.readline().split()
        if len(parts) < 3:
            raise RuntimeError("failed to parse /proc/loadavg")
        return float(parts[0]), float(parts[1]), float(parts[2])

    def sample(self, prev: Optional[CpuTimes]) -> tuple[float, float, CpuTimes]:
        current = self._read_proc_stat()
        mem_percent = self._read_mem_percent()

        if prev is None:
            cpu_percent = 0.0
        else:
            idle_delta = current.idle - prev.idle
            total_delta = current.total - prev.total
            if total_delta <= 0:
                cpu_percent = 0.0
            else:
                cpu_percent = (1.0 - (idle_delta / total_delta)) * 100.0

        return cpu_percent, mem_percent, current


class MonitorBot:
    def __init__(self) -> None:
        self.token = self._must_env("TG_BOT_TOKEN")
        raw_chat_id = self._must_env("TG_CHAT_ID").strip()
        if raw_chat_id.lstrip("-").isdigit():
            self.chat_id: int | str = int(raw_chat_id)
        else:
            self.chat_id = raw_chat_id

        self.report_interval_minutes = int(os.getenv("REPORT_INTERVAL_MINUTES", "15"))
        self.sample_interval_seconds = int(os.getenv("SAMPLE_INTERVAL_SECONDS", "60"))
        self.command_poll_seconds = int(os.getenv("COMMAND_POLL_SECONDS", "5"))
        self.cpu_alert_threshold = float(os.getenv("CPU_ALERT_THRESHOLD", "50"))
        self.mem_alert_threshold = float(os.getenv("MEM_ALERT_THRESHOLD", "50"))
        self.alert_cooldown_minutes = int(os.getenv("ALERT_COOLDOWN_MINUTES", "15"))
        self.proc_root = os.getenv("HOST_PROC", "/host/proc")

        proxy_url = os.getenv("ALL_PROXY")
        if proxy_url:
            request = HTTPXRequest(proxy=proxy_url)
        else:
            request = HTTPXRequest()

        self.bot = Bot(token=self.token, request=request)
        self.metrics = HostMetrics(proc_root=self.proc_root)

        self.samples: Deque[Sample] = deque()
        self.last_sample: Optional[Sample] = None
        self.prev_cpu_times: Optional[CpuTimes] = None
        self.last_cpu_alert_ts: float = 0.0
        self.last_mem_alert_ts: float = 0.0
        self.updates_offset: Optional[int] = None
        self.last_report_ts: float = time.time()

    @staticmethod
    def _must_env(name: str) -> str:
        value = os.getenv(name)
        if not value:
            raise RuntimeError(f"missing required env var: {name}")
        return value

    async def send(self, text: str) -> bool:
        try:
            await self.bot.send_message(chat_id=self.chat_id, text=text)
            return True
        except BadRequest as exc:
            logging.error(
                "Telegram BadRequest: %s. Check TG_CHAT_ID and ensure bot is added to chat.",
                exc,
            )
            return False
        except Forbidden as exc:
            logging.error(
                "Telegram Forbidden: %s. Bot likely has no permission to write in this chat.",
                exc,
            )
            return False
        except TelegramError as exc:
            logging.exception("Telegram request failed: %s", exc)
            return False

    async def maybe_send_alerts(self, cpu: float, mem: float, now: float) -> None:
        cooldown = self.alert_cooldown_minutes * 60

        if cpu >= self.cpu_alert_threshold and now - self.last_cpu_alert_ts >= cooldown:
            self.last_cpu_alert_ts = now
            await self.send(
                f"CPU alert: {cpu:.1f}% (threshold {self.cpu_alert_threshold:.1f}%)"
            )

        if mem >= self.mem_alert_threshold and now - self.last_mem_alert_ts >= cooldown:
            self.last_mem_alert_ts = now
            await self.send(
                f"RAM alert: {mem:.1f}% (threshold {self.mem_alert_threshold:.1f}%)"
            )

    async def maybe_send_report(self, now: float) -> None:
        if not self.samples:
            return

        window = self.report_interval_minutes * 60
        if now - self.last_report_ts < window:
            return

        avg_cpu = sum(s.cpu for s in self.samples) / len(self.samples)
        avg_mem = sum(s.mem for s in self.samples) / len(self.samples)
        l1, l5, l15 = self.metrics.read_loadavg()

        text = (
            f"Host report ({self.report_interval_minutes}m avg)\n"
            f"CPU avg: {avg_cpu:.1f}%\n"
            f"RAM avg: {avg_mem:.1f}%\n"
            f"Load avg: {l1:.2f} / {l5:.2f} / {l15:.2f}\n"
            f"Samples: {len(self.samples)}"
        )
        await self.send(text)

        self.samples.clear()
        self.last_report_ts = now

    async def _send_check_report(self) -> None:
        l1, l5, l15 = self.metrics.read_loadavg()
        if self.last_sample is None:
            text = (
                "Check report\n"
                "CPU: n/a (wait ~1 minute for first sample)\n"
                f"RAM: {self.metrics.read_mem_percent():.1f}%\n"
                f"Load avg: {l1:.2f} / {l5:.2f} / {l15:.2f}"
            )
        else:
            text = (
                "Check report\n"
                f"CPU: {self.last_sample.cpu:.1f}%\n"
                f"RAM: {self.last_sample.mem:.1f}%\n"
                f"Load avg: {l1:.2f} / {l5:.2f} / {l15:.2f}"
            )
        await self.send(text)

    async def command_loop(self) -> None:
        if not isinstance(self.chat_id, int):
            logging.warning("Command loop disabled: TG_CHAT_ID must be numeric for /check.")
            return

        while True:
            try:
                updates = await self.bot.get_updates(
                    offset=self.updates_offset,
                    timeout=20,
                    allowed_updates=["message"],
                )
                for upd in updates:
                    self.updates_offset = upd.update_id + 1
                    msg = upd.effective_message
                    if msg is None or msg.chat is None:
                        continue
                    if msg.chat.id != self.chat_id:
                        continue
                    text = (msg.text or "").strip().lower()
                    if text in ("/check", "/status"):
                        await self._send_check_report()
            except TelegramError as exc:
                logging.exception("Command loop failed: %s", exc)
                await asyncio.sleep(5)
                continue

            await asyncio.sleep(self.command_poll_seconds)

    async def run(self) -> None:
        startup_sent = await self.send("Host monitor started")
        if not startup_sent:
            logging.warning("Startup message was not delivered.")

        asyncio.create_task(self.command_loop())

        while True:
            now = time.time()
            had_prev = self.prev_cpu_times is not None
            cpu, mem, self.prev_cpu_times = self.metrics.sample(self.prev_cpu_times)

            if had_prev:
                sample = Sample(ts=now, cpu=cpu, mem=mem)
                self.samples.append(sample)
                self.last_sample = sample

            await self.maybe_send_alerts(cpu=cpu, mem=mem, now=now)
            await self.maybe_send_report(now=now)

            await asyncio.sleep(self.sample_interval_seconds)


async def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    bot = MonitorBot()
    await bot.run()


if __name__ == "__main__":
    asyncio.run(main())
