"""Application lifecycle, process lock, EventBridge webhook, and CLI entrypoint."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import socket
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import clock
from .config import load_config, parse_webhook_listen, setup_logging
from .models import Config, LOGGER
from .rotator import Rotator
from .storage import StateJson, StateStore
from .telegram import TGClient
from .web.log_buffer import LogRingBuffer
from .web.server import start_web_server
from .web.snapshot import StatusSnapshotStore, collect_secrets


class ProcessLock:
    """Linux/macOS 进程锁。锁文件保留，锁由内核在退出/崩溃时释放。"""

    def __init__(self, paths):
        self.paths = sorted({os.path.realpath(path) + ".lock" for path in paths})
        self._fds: list[int] = []

    def __enter__(self):
        try:
            for path in self.paths:
                fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                self._fds.append(fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError(f"已有 CDT-switcher 使用此配置或状态文件：{path}") from exc
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_args):
        for fd in reversed(self._fds):
            os.close(fd)
        self._fds.clear()


def make_webhook_handler(id_to_account, submit_intent):
    class WebhookHandler(BaseHTTPRequestHandler):
        MAX_BODY_SIZE = 64 * 1024

        def do_POST(self):
            self.connection.settimeout(5)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0 or length > self.MAX_BODY_SIZE:
                    self.send_response(413)
                    self.end_headers()
                    return
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError("incomplete body")
                data = json.loads(body.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("event must be an object")
                detail = data.get("detail", {})
                if not isinstance(detail, dict):
                    raise ValueError("detail must be an object")
                for obj in (data, detail):
                    if "instance_id" in obj and (not isinstance(obj["instance_id"], str)
                                                 or not obj["instance_id"].strip()):
                        raise ValueError("instance_id must be a nonempty string")
                iid = data.get("instance_id") or detail.get("instance_id")
            except (ValueError, OSError, RecursionError):
                self.send_response(400)
                self.end_headers()
                return
            acc = id_to_account.get(iid)
            accepted = True
            if acc:
                accepted = submit_intent("SPOT_WARN", account=acc)
                if accepted:
                    LOGGER.info("[EXPERIMENTAL] webhook %s -> 抢占预警 %s", iid, acc)
            self.send_response(200 if accepted else 503)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    return WebhookHandler


def main() -> None:
    # 配置路径：允许 sys.argv[1] 覆盖
    path = sys.argv[1] if len(sys.argv) > 1 else "config.yaml"
    setup_logging()
    try:
        cfg = load_config(path)
    except ValueError as exc:
        LOGGER.error("配置无效：%s", exc)
        raise SystemExit(1) from exc
    # 云 API 和数据库初始化之前先独占配置与持久化文件，绝不删除锁文件。
    try:
        with ProcessLock([path, cfg.th.db_path, cfg.th.state_path]):
            _run(cfg)
    except RuntimeError as exc:
        LOGGER.error("启动失败：%s", exc)
        raise SystemExit(1) from exc


def _run(cfg: Config) -> None:
    def cleanup(name, action):
        try:
            action()
        except Exception:
            LOGGER.exception("关闭%s失败", name)

    store = StateStore(cfg.th.db_path)
    sj = StateJson(cfg.th.state_path)
    tg = TGClient(cfg.tg, store=store)
    pkg_logger = logging.getLogger("cdt_switcher")
    log_buffer: Optional[LogRingBuffer] = None
    snapshot_store: Optional[StatusSnapshotStore] = None
    web_srv: Optional[ThreadingHTTPServer] = None
    if cfg.web_ui.enabled:
        secrets = collect_secrets(cfg)
        log_buffer = LogRingBuffer(secrets=secrets)
        pkg_logger.addHandler(log_buffer)
        try:
            snapshot_store = StatusSnapshotStore(
                cfg.th.db_path, stale_after_sec=cfg.th.patrol_interval_sec * 3,
                secrets=secrets,
            )
        except Exception:
            LOGGER.exception("Web UI 状态快照库初始化失败，主控制器继续运行")
            pkg_logger.removeHandler(log_buffer)
            log_buffer = None
            snapshot_store = None
    rotator = Rotator(cfg, store, sj, tg, snapshot_store=snapshot_store)
    if cfg.web_ui.enabled and snapshot_store is not None:
        try:
            web_srv = start_web_server(cfg, snapshot_store, store, rotator, log_buffer)
        except Exception:
            LOGGER.exception("Web UI 服务启动失败，主控制器继续运行")
            cleanup("状态快照数据库", snapshot_store.close)
            snapshot_store = None
            rotator._snapshot_store = None
            if log_buffer is not None:
                pkg_logger.removeHandler(log_buffer)
                log_buffer = None

    # 启动即刷新 CDT，避免首次定时任务前把“未知流量”误当成 0。
    LOGGER.info("启动时刷新 CDT 流量")
    rotator.traffic_job()
    if cfg.realtime_traffic.enabled:
        LOGGER.info("启动时采集 %s 实时流量", cfg.realtime_traffic.provider)
        rotator.realtime_traffic_job()

    # 首轮 UNKNOWN reconcile（只读不写云侧）
    try:
        rotator.tick()
    except Exception:
        LOGGER.exception("首轮 reconcile 异常")

    # 稳态巡检保持 60s 级别；控制流水线按 probe_interval 快速推进，二者共用单飞锁。
    th = cfg.th
    scheduler = BackgroundScheduler(timezone=clock.APP_TZ)
    scheduler.add_job(rotator.tick, "interval", seconds=th.patrol_interval_sec,
                      coalesce=True, max_instances=1, id="tick")
    scheduler.add_job(rotator.transition_tick, "interval",
                      seconds=max(1, th.probe_interval_sec),
                      coalesce=True, max_instances=1, id="transition")
    scheduler.add_job(rotator.traffic_job, "interval", minutes=th.traffic_interval_min,
                      coalesce=True, max_instances=1, id="traffic")
    if cfg.realtime_traffic.enabled:
        scheduler.add_job(rotator.realtime_traffic_job, "interval",
                          seconds=cfg.realtime_traffic.interval_sec,
                          coalesce=True, max_instances=1, id="realtime_traffic")
    scheduler.add_job(rotator.daily_report, CronTrigger(hour=23, minute=58, timezone=clock.APP_TZ),
                      coalesce=True, max_instances=1, id="daily")
    scheduler.add_job(rotator.traffic_job, CronTrigger(day=1, hour=0, minute=1, timezone=clock.APP_TZ),
                      coalesce=True, max_instances=1, id="month_traffic")
    scheduler.add_job(rotator.month_reset, CronTrigger(day=1, hour=0, minute=5, timezone=clock.APP_TZ),
                      coalesce=True, max_instances=1, id="month")
    scheduler.add_job(rotator.maintenance_job, CronTrigger(hour=0, minute=30, timezone=clock.APP_TZ),
                      coalesce=True, max_instances=1, id="maintenance")
    if rotator._bill_guard_enabled() or (cfg.web_ui.enabled and cfg.billing.enabled):
        scheduler.add_job(
            rotator.billing_job, "interval", minutes=cfg.billing.refresh_interval_min,
            next_run_time=datetime.now(clock.APP_TZ), coalesce=True, max_instances=1, id="billing",
        )
        scheduler.add_job(
            rotator.billing_job, CronTrigger(day=1, hour=0, minute=2, timezone=clock.APP_TZ),
            coalesce=True, max_instances=1, id="month_billing",
        )

    # TG 命令菜单 + 长轮询（回调只入队/只读；Telegram 禁用时跳过）
    if cfg.tg.enabled:
        tg.register_commands(billing_enabled=cfg.billing.enabled)
        tg.start_polling(rotator.handle_tg_command)

    # 可选 webhook（默认关，EXPERIMENTAL）：POST 匹配 instance_id -> 入队 EV_SPOT_WARN
    srv: Optional[ThreadingHTTPServer] = None
    if th.enable_eventbridge_webhook:
        wb_host, wb_port = parse_webhook_listen(th.webhook_listen)
        id_to_account = {a.instance_id: name for name, a in cfg.accounts.items()}
        server_class = _WebhookHTTPServerV6 if ":" in wb_host else ThreadingHTTPServer

        try:
            srv = server_class((wb_host, wb_port), make_webhook_handler(id_to_account, rotator.submit_intent))
        except OSError:
            LOGGER.exception("webhook 启动失败，主状态机继续运行")
        else:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            LOGGER.info("[EXPERIMENTAL] webhook 监听 %s:%s", wb_host, wb_port)

    # 主线程阻塞 + 信号优雅退出
    stop = threading.Event()

    def _sig(signum, _frame):
        LOGGER.info("收到信号 %s，准备退出", signum)
        stop.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    try:
        scheduler.start()
        while not stop.wait(1.0):
            pass
    finally:
        # 停止接收新命令，等所有会访问数据库的任务结束后再关闭连接。
        if scheduler.running:
            cleanup("调度入口", scheduler.pause)
        cleanup("Telegram 轮询", tg.stop_polling)
        if srv is not None:
            cleanup("webhook 服务", srv.shutdown)
            cleanup("webhook 监听", srv.server_close)
        if web_srv is not None:
            cleanup("Web UI 服务", web_srv.shutdown)
            cleanup("Web UI 监听", web_srv.server_close)
        if scheduler.running:
            cleanup("调度器", lambda: scheduler.shutdown(wait=True))
        cleanup("实时流量客户端", rotator.close_realtime_client)
        cleanup("后台流量刷新", rotator.wait_for_traffic_refresh)
        cleanup("手动账单查询", rotator.wait_for_billing)
        cleanup("Telegram 发件箱", tg.stop)
        if snapshot_store is not None:
            cleanup("状态快照数据库", snapshot_store.close)
        cleanup("状态数据库", store.close)
        LOGGER.info("退出清理完成")
        if log_buffer is not None:
            cleanup("Web UI 日志缓冲", lambda: pkg_logger.removeHandler(log_buffer))


class _WebhookHTTPServerV6(ThreadingHTTPServer):
    address_family = socket.AF_INET6
