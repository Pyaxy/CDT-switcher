"""Telegram Bot API client with SQLite outbox / retry queue."""

from __future__ import annotations

import html as _html
import math
import queue
import threading
import time
from typing import Callable, Iterator, Optional

import requests

from . import clock
from .models import LOGGER, TGCfg
from .storage import StateStore


class FormattedMessage(str):
    """Plain-text string carrying a pre-escaped, line-balanced Telegram HTML payload."""

    html: str

    def __new__(cls, plain: str, html_text: str) -> "FormattedMessage":
        obj = super().__new__(cls, plain)
        obj.html = html_text
        return obj


def escape_html(text: object) -> str:
    return _html.escape(str(text), quote=False)


class MessageBuilder:
    """Line-aligned builder producing balanced Telegram HTML and clean plain text."""

    def __init__(self) -> None:
        self._plain: list[str] = []
        self._html: list[str] = []

    def line(self, plain: str = "", html_text: Optional[str] = None) -> "MessageBuilder":
        self._plain.append(plain)
        self._html.append(escape_html(plain) if html_text is None else html_text)
        return self

    def blank(self) -> "MessageBuilder":
        return self.line("", "")

    def bold(self, text: str) -> "MessageBuilder":
        lines = str(text).splitlines() or [""]
        for ln in lines:
            self.line(ln, f"<b>{escape_html(ln)}</b>")
        return self

    def extend(self, other: str) -> "MessageBuilder":
        if isinstance(other, FormattedMessage):
            self._plain.extend(str(other).splitlines())
            self._html.extend(other.html.splitlines())
        else:
            for ln in str(other).splitlines():
                self.line(ln)
        return self

    def build(self) -> FormattedMessage:
        return FormattedMessage("\n".join(self._plain), "\n".join(self._html))


def _escape_plain_chunks(text: str, limit: int = 1800) -> Iterator[str]:
    while text:
        end = min(len(text), limit)
        if end < len(text):
            newline = text.rfind("\n", 0, end)
            if newline >= 0:
                end = newline + 1
        chunk, text = text[:end], text[end:]
        yield chunk.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class TGClient:
    # Telegram Bot API 基址（无公网入口也能收命令，靠 getUpdates 长轮询）
    BASE = "https://api.telegram.org"
    RETRY_BASE_SEC = 5.0
    RETRY_MAX_SEC = 300.0
    WARN_INTERVAL_SEC = 60.0
    MAX_QUEUE_SIZE = 1000
    DEFAULT_TTL_SEC = 24 * 3600
    CRITICAL_TTL_SEC = 7 * 24 * 3600
    OUTBOX_RETENTION_SEC = 7 * 24 * 3600
    OUTBOX_CLEANUP_INTERVAL_SEC = 3600.0

    def __init__(self, cfg: TGCfg, store: Optional[StateStore] = None) -> None:
        self._cfg = cfg
        self._token = cfg.bot_token
        self._store = store
        # 白名单 chat_id 集合，非白名单一律忽略
        self._chat_ids = set(cfg.chat_ids)
        # 内存维护的 update offset，避免重复收取同一条消息
        self._offset = 0
        # 退出事件：stop() 置位即让轮询线程退出
        self._stop_event = threading.Event()
        self._poll_stop = threading.Event()
        self._send_wake = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._send_session = requests.Session()
        self._poll_session = requests.Session()
        # 发送失败不丢消息：无 store 时回退为内存重试队列；有 store 时持久化到 SQLite。
        self._send_queue: "queue.PriorityQueue" = queue.PriorityQueue(
            maxsize=self.MAX_QUEUE_SIZE
        )
        self._send_thread: Optional[threading.Thread] = None
        self._send_seq = 0
        self._send_lock = threading.Lock()
        self._last_outbox_cleanup_at = 0.0
        # 同类网络告警做节流，并在下次输出时报告被抑制条数。
        self._warn_lock = threading.Lock()
        self._warn_state: dict[str, tuple[float, int]] = {}
        if self._store is not None and self._cfg.enabled:
            self._store.drop_tg_outbox_for_unlisted(self._chat_ids)
            self._store.expire_tg_outbox()
            self._maybe_cleanup_outbox()
            if self._token and self._chat_ids and self._store.has_pending_tg_outbox():
                self._ensure_send_worker()

    @property
    def enabled(self) -> bool:
        return bool(self._cfg.enabled and self._token and self._chat_ids)

    def _api_url(self, method: str) -> str:
        # 形如 https://api.telegram.org/bot<token>/<method>
        return f"{self.BASE}/bot{self._token}/{method}"

    def _safe_error(self, exc: object) -> str:
        """异常文本可能包含请求 URL；无条件抹掉 bot token。"""
        text = f"{type(exc).__name__}: {exc}"
        return text.replace(self._token, "<redacted>") if self._token else text

    def _warn_throttled(self, key: str, message: str, *args) -> None:
        now = time.time()
        with self._warn_lock:
            last, suppressed = self._warn_state.get(key, (0.0, 0))
            if now - last < self.WARN_INTERVAL_SEC:
                self._warn_state[key] = (last, suppressed + 1)
                return
            self._warn_state[key] = (now, 0)
        rendered = message % args if args else message
        if suppressed:
            rendered += f"（期间抑制 {suppressed} 条同类告警）"
        LOGGER.warning("%s", rendered)

    @staticmethod
    def _retry_after(resp: requests.Response) -> Optional[float]:
        if resp.status_code != 429:
            return None
        try:
            value = (resp.json().get("parameters") or {}).get("retry_after")
            delay = float(value)
            return max(0.0, delay) if math.isfinite(delay) else None
        except (TypeError, ValueError, AttributeError, OverflowError):
            return None

    def _retry_delay(self, attempt: int, retry_after: Optional[float] = None) -> float:
        if retry_after is not None:
            return max(retry_after, 1.0)
        return min(self.RETRY_BASE_SEC * (2 ** min(attempt, 6)), self.RETRY_MAX_SEC)

    def _maybe_cleanup_outbox(self, now: Optional[float] = None) -> None:
        if self._store is None:
            return
        ts = time.time() if now is None else float(now)
        if ts - self._last_outbox_cleanup_at < self.OUTBOX_CLEANUP_INTERVAL_SEC:
            return
        self._last_outbox_cleanup_at = ts
        self._store.cleanup_tg_outbox(self.OUTBOX_RETENTION_SEC, now=ts)

    def _ensure_send_worker(self) -> None:
        with self._send_lock:
            if self._send_thread is not None and self._send_thread.is_alive():
                return
            if self._stop_event.is_set():
                return
            self._send_thread = threading.Thread(target=self._send_loop, daemon=True)
            self._send_thread.start()

    def _enqueue_send(self, cid: int, text: str, attempt: int = 0,
                      delay: float = 0.0, ttl_sec: Optional[float] = None) -> bool:
        if self._store is not None:
            now = time.time()
            effective_ttl = self.DEFAULT_TTL_SEC if ttl_sec is None else float(ttl_sec)
            enqueued = self._store.enqueue_tg_outbox(
                cid, text,
                due_at=now + delay,
                created_at=now,
                expires_at=now + effective_ttl,
                max_pending=self.MAX_QUEUE_SIZE,
            )
            if not enqueued:
                self._warn_throttled(
                    "send-queue-full",
                    "TG 待发队列已达上限 %s，丢弃一条消息以保护进程内存",
                    self.MAX_QUEUE_SIZE,
                )
                return False
            self._send_wake.set()
            self._ensure_send_worker()
            return True
        self._ensure_send_worker()
        with self._send_lock:
            self._send_seq += 1
            seq = self._send_seq
        try:
            self._send_queue.put_nowait((time.time() + delay, seq, cid, text, attempt))
            return True
        except queue.Full:
            self._warn_throttled(
                "send-queue-full",
                "TG 待发队列已达上限 %s，丢弃一条消息以保护进程内存",
                self.MAX_QUEUE_SIZE,
            )
            return False

    def _send_once(self, cid: int, text: str) -> tuple[bool, bool, Optional[float], str]:
        """返回 success, retryable, retry_after, safe_reason。"""
        try:
            resp = self._send_session.post(
                self._api_url("sendMessage"),
                json={"text": text, "parse_mode": "HTML", "chat_id": cid},
                timeout=10,
            )
        except Exception as exc:
            return False, True, None, self._safe_error(exc)
        if resp.ok:
            return True, False, None, ""
        status = int(resp.status_code)
        reason = f"HTTP {status}"
        if 400 <= status < 500 and status != 429:
            try:
                description = resp.json().get("description")
            except (ValueError, AttributeError):
                description = None
            if isinstance(description, str):
                safe = self._safe_error(description).removeprefix("str: ")
                safe = " ".join("".join(c for c in safe if c.isprintable()).split())[:200]
                if safe:
                    reason += f" ({safe})"
        return False, status == 429 or status >= 500, self._retry_after(resp), reason

    @staticmethod
    def _message_chunks(text: str) -> Iterator[str]:
        # 1800 个 Unicode 字符最多占 3600 个 UTF-16 单元，留出余量。
        # 普通 str 保持纯文本全转义；FormattedMessage 按行切分预转义 HTML，
        # 避免跨段截断标签导致 Telegram 返回 HTTP 400。
        if isinstance(text, FormattedMessage):
            html_lines = text.html.splitlines(keepends=True)
            plain_lines = str(text).splitlines(keepends=True)
            if len(html_lines) != len(plain_lines):
                yield from _escape_plain_chunks(str(text))
                return
            buf: list[str] = []
            buf_len = 0
            for html_line, plain_line in zip(html_lines, plain_lines):
                if len(html_line) > 1800:
                    if buf:
                        yield "".join(buf)
                        buf.clear()
                        buf_len = 0
                    yield from _escape_plain_chunks(plain_line)
                    continue
                if buf and buf_len + len(html_line) > 1800:
                    yield "".join(buf)
                    buf.clear()
                    buf_len = 0
                buf.append(html_line)
                buf_len += len(html_line)
            if buf:
                yield "".join(buf)
            return
        yield from _escape_plain_chunks(text)

    def send(self, text: str, ttl_sec: Optional[float] = None) -> None:
        # 发送线程与状态机解耦；网络失败进入重试队列，绝不拖死或打断切换。
        if not self.enabled:
            return
        for chunk in self._message_chunks(text):
            for cid in self._chat_ids:
                if ttl_sec is None:
                    self._enqueue_send(cid, chunk)
                else:
                    self._enqueue_send(cid, chunk, ttl_sec=ttl_sec)

    def send_traffic_warning(self, account: str, month: str, text: str) -> bool:
        """本月预警成功持久化入队时才返回 True。"""
        if self._store is None or not self.enabled:
            return False
        messages = [(cid, chunk) for chunk in self._message_chunks(text) for cid in self._chat_ids]
        now = time.time()
        if not self._store.enqueue_traffic_warning(
            account, month, messages, now, now + self.DEFAULT_TTL_SEC, self.MAX_QUEUE_SIZE,
        ):
            return False
        self._send_wake.set()
        self._ensure_send_worker()
        return True

    def _send_loop(self) -> None:
        if self._store is not None:
            while not self._stop_event.is_set():
                try:
                    self._send_loop_store()
                except Exception as exc:
                    self._warn_throttled("outbox-worker", "通知发件箱处理失败 (%s)，稍后重试", type(exc).__name__)
                    self._stop_event.wait(5)
            return
        rate_limited: dict[int, tuple[int, float]] = {}
        while not self._stop_event.is_set():
            try:
                item = self._send_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            due_at, seq, cid, text, attempt = item
            blocked_seq, retry_at = rate_limited.get(cid, (None, 0))
            if blocked_seq is not None and seq != blocked_seq and due_at <= retry_at:
                self._requeue_send((math.nextafter(retry_at, math.inf), seq, cid, text, attempt))
                continue
            delay = due_at - time.time()
            if delay > 0:
                self._requeue_send(item)
                self._stop_event.wait(min(delay, 0.5))
                continue
            success, retryable, retry_after, reason = self._send_once(cid, text)
            if seq == blocked_seq and not retryable:
                rate_limited.pop(cid, None)
            if success:
                if attempt:
                    LOGGER.info("TG 消息补发成功 chat=%s attempts=%s", cid, attempt + 1)
                continue
            if not retryable:
                self._warn_throttled(
                    f"send-permanent:{cid}",
                    "TG 发送失败且不重试 chat=%s reason=%s", cid, reason,
                )
                continue
            next_attempt = attempt + 1
            wait = self._retry_delay(attempt, retry_after)
            self._warn_throttled(
                f"send-retry:{cid}",
                "TG 发送失败，已排队重试 chat=%s reason=%s retry_in=%.1fs",
                cid, reason, wait,
            )
            retry_at = time.time() + wait
            pending = self._requeue_send((retry_at, seq, cid, text, next_attempt))
            if pending and (reason == "HTTP 429" or seq == blocked_seq):
                rate_limited[cid] = (seq, retry_at)
            elif seq == blocked_seq:
                rate_limited.pop(cid, None)

    def _requeue_send(self, item: tuple) -> bool:
        try:
            self._send_queue.put_nowait(item)
            return True
        except queue.Full:
            self._warn_throttled(
                "send-queue-full",
                "TG 待发队列已达上限 %s，丢弃一条重试消息以保护进程内存",
                self.MAX_QUEUE_SIZE,
            )
            return False

    def _send_loop_store(self) -> None:
        assert self._store is not None
        while not self._stop_event.is_set():
            now = time.time()
            self._maybe_cleanup_outbox(now)
            self._store.expire_tg_outbox(now)
            item, next_wake_at = self._store.next_tg_outbox_item(now)
            if item is None:
                self._send_wake.clear()
                now = time.time()
                item, next_wake_at = self._store.next_tg_outbox_item(now)
                if item is None:
                    if self._stop_event.is_set():
                        break
                    wait_sec = (
                        60.0 if next_wake_at is None
                        else min(60.0, max(0.001, next_wake_at - now))
                    )
                    self._send_wake.wait(wait_sec)
                    continue
            msg_id, cid, text, attempt, expires_at = item
            if cid not in self._chat_ids:
                self._store.delete_tg_outbox(msg_id)
                continue
            if expires_at <= time.time():
                self._store.expire_tg_outbox(time.time())
                continue
            if self._stop_event.is_set():
                break
            success, retryable, retry_after, reason = self._send_once(cid, text)
            now = time.time()
            if success:
                self._store.mark_tg_outbox_sent(msg_id, now=now)
                if attempt:
                    LOGGER.info("TG 消息补发成功 chat=%s attempts=%s", cid, attempt + 1)
                continue
            if not retryable:
                self._store.mark_tg_outbox_dead(msg_id, reason, now=now)
                self._warn_throttled(
                    f"send-permanent:{cid}",
                    "TG 发送失败且不重试 chat=%s reason=%s", cid, reason,
                )
                continue
            wait = self._retry_delay(attempt, retry_after)
            self._warn_throttled(
                f"send-retry:{cid}",
                "TG 发送失败，已排队重试 chat=%s reason=%s retry_in=%.1fs",
                cid, reason, wait,
            )
            self._store.reschedule_tg_outbox(msg_id, due_at=now + wait, reason=reason, now=now)

    def register_commands(self, billing_enabled: bool = False) -> None:
        # 注册机器人命令菜单（description 中文）
        if not self._cfg.enabled or not self._token:
            return
        commands = [
            {"command": "check", "description": "查看系统状态与全部节点详情"},
            {"command": "traffic", "description": "刷新并查看本月流量"},
            {"command": "switch", "description": "安全切换节点，可填写节点键"},
            {"command": "breaker", "description": "让全部节点进入节省停机"},
            {"command": "resume", "description": "从保护停机中恢复服务"},
            {"command": "last", "description": "查看最近 10 条系统事件"},
        ]
        if billing_enabled:
            commands.insert(2, {"command": "bill", "description": "查看本月账单，填写账号键可展开产品费用"})
        try:
            resp = requests.post(
                self._api_url("setMyCommands"),
                json={"commands": commands},
                timeout=10,
            )
            if resp.ok:
                LOGGER.info("TG 命令菜单注册成功")
            else:
                LOGGER.warning("TG 命令菜单注册失败 status=%s", resp.status_code)
        except Exception as exc:
            LOGGER.warning("TG 命令菜单注册异常: %s", self._safe_error(exc))

    def start_polling(self, on_command: Callable[..., None]) -> None:
        # 启动守护线程做 getUpdates 长轮询；白名单过滤；把 "/cmd args"
        # 归一为 "cmd args" 后回调 on_command。线程内绝不调云 API。
        if not self._cfg.enabled:
            LOGGER.info("Telegram 已禁用，跳过轮询")
            return
        if not self._token:
            LOGGER.warning("TG bot_token 为空，跳过轮询")
            return
        self._poll_thread = threading.Thread(
            target=self._poll_loop, args=(on_command,), daemon=True
        )
        self._poll_thread.start()

    def _poll_loop(self, on_command: Callable[..., None]) -> None:
        # 长轮询主循环：失败指数退避；429 优先服从 retry_after；同类日志节流。
        failures = 0
        while not self._poll_stop.is_set():
            try:
                resp = self._poll_session.get(
                    self._api_url("getUpdates"),
                    params={"timeout": 10, "offset": self._offset},
                    timeout=(5, 15),
                )
                if self._poll_stop.is_set():
                    return
                if not resp.ok:
                    retry_after = self._retry_after(resp)
                    wait = self._retry_delay(failures, retry_after)
                    failures += 1
                    self._warn_throttled(
                        "poll",
                        "TG getUpdates 失败 status=%s retry_in=%.1fs",
                        resp.status_code, wait,
                    )
                    self._poll_stop.wait(wait)
                    continue
                if failures:
                    LOGGER.info("TG 轮询连接已恢复")
                failures = 0
                data = resp.json()
                for upd in data.get("result", []):
                    if self._poll_stop.is_set():
                        return
                    # 推进 offset，确保已处理的 update 不再回放
                    self._offset = upd.get("update_id", self._offset) + 1
                    self._handle_update(upd, on_command)
            except Exception as exc:  # 网络抖动等，退避后重试
                wait = self._retry_delay(failures)
                failures += 1
                self._warn_throttled(
                    "poll", "TG 轮询异常: %s retry_in=%.1fs",
                    self._safe_error(exc), wait,
                )
                self._poll_stop.wait(wait)

    def _handle_update(self, upd: dict, on_command: Callable[..., None]) -> None:
        # 只处理白名单 chat 的文本消息，非命令消息忽略。
        msg = upd.get("message")
        if not msg:
            return
        chat = msg.get("chat") or {}
        cid = chat.get("id")
        if cid not in self._chat_ids:
            return  # 非白名单直接丢弃
        text = msg.get("text")
        if not text or not text.startswith("/"):
            return  # 非命令文本忽略
        cmd = self._normalize_cmd(text)
        if cmd:
            # 回调交由状态机层入队，线程内不碰云 API
            if cmd.split()[0] in ("switch", "resume", "breaker"):
                timestamp = msg.get("date")
                if not clock._tg_control_fresh(timestamp):
                    LOGGER.warning("丢弃时间无效或已过期的 TG 控制命令")
                    self.send("⚠️ 这条控制命令已过期或时间无效，请重新发送。")
                    return
                on_command(cmd, cid, timestamp)
            else:
                on_command(cmd, cid)

    @staticmethod
    def _normalize_cmd(text: str) -> str:
        # "/switch B" -> "switch B"；去斜杠、去 @botname、压空白。
        t = text.strip()
        if not t.startswith("/"):
            return ""
        t = t[1:]  # 去掉前导斜杠
        parts = t.split()
        if not parts:
            return ""
        # 首 token 可能带 @botname（如 switch@mybot）
        cmd_token = parts[0].split("@", 1)[0]
        rest = parts[1:]
        return " ".join([cmd_token] + rest)

    def stop_polling(self) -> None:
        self._poll_stop.set()
        poll_thread = self._poll_thread
        if poll_thread is not None and poll_thread is not threading.current_thread():
            poll_thread.join()
        self._poll_session.close()

    def stop(self, timeout: float = 15.0) -> None:
        # 置退出事件，轮询线程自然退出，并等待发送线程停止后再允许关闭数据库。
        self._stop_event.set()
        self._send_wake.set()
        self.stop_polling()
        with self._send_lock:
            send_thread = self._send_thread
        if send_thread is not None and send_thread is not threading.current_thread():
            send_thread.join(timeout=timeout)
            if send_thread.is_alive():
                LOGGER.warning("等待正在进行的通知请求结束后关闭数据库")
                send_thread.join()
        self._send_session.close()
