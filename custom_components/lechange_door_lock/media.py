"""云端媒体管理: 门外截图(节流+缓存) 与 告警图解码。

电池设备约束:
  - 取流请求(GetRealTransferStreamUrl)自带唤醒语义(~5s 上线, 窗口 30-60s);
  - 唤醒泵(>2 次/30s)触发设备保护 → 快照必须节流(默认 60s, 可配置);
  - 中继等设备仅 ~10s → 休眠唤醒后先等再 PLAY;
  - 并发取流串行化(asyncio.Lock)。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from pathlib import Path

from .const import (
    CHANNELS_DUAL,
    CONF_CHANNEL_HOSTS,
    CONF_DEVICE_PASSWORD,
    CONF_SECURITY_CODE,
    CONF_SNAPSHOT_CHANNELS,
    CONF_SNAPSHOT_LAYOUT,
    CONF_SNAPSHOT_MIN_INTERVAL,
    CONF_SNAPSHOT_OSD,
    CONF_SNAPSHOT_OSD_ALPHA,
    CONF_SNAPSHOT_STREAM_ID,
    CONF_STREAM_PREVIEW_OSD,
    CONF_STREAM_PREVIEW_SECONDS,
    DEFAULT_SNAPSHOT_CHANNELS,
    DEFAULT_SNAPSHOT_LAYOUT,
    DEFAULT_SNAPSHOT_MIN_INTERVAL,
    DEFAULT_SNAPSHOT_OSD,
    DEFAULT_SNAPSHOT_OSD_ALPHA,
    DEFAULT_SNAPSHOT_STREAM_ID,
    DEFAULT_STREAM_PREVIEW_OSD,
    DEFAULT_STREAM_PREVIEW_SECONDS,
    LAYOUT_HSTACK,
    LAYOUT_SINGLE,
    LAYOUT_VSTACK,
)
from .dav_codec import derive_key as dav_derive_key, media_bytes_to_jpeg
from .rtsv import (
    RtsvStreamSession,
    StreamError,
    _find_cjk_font,
    async_h264_snapshot,
    async_osd_h264,
    derive_stream_key,
    hstack_jpegs,
    live_video_last_frame,
    overlay_osd,
    stream_relay_mjpeg,
    vstack_jpegs,
)
from .streams import parse_channel_hosts, split_host_port, is_lan_host

_LOGGER = logging.getLogger(__name__)

WAKE_SETTLE_SECONDS = 6.0     # 取流请求唤醒后等待设备上线的兜底时长
COLLECT_SECONDS = 6.0         # 采流时长(IDR 15fps 实测 ~2s 内必到)
SNAPSHOT_COLLECT_SECONDS = 1.0  # 门外截图采流目标 1 秒(出关键帧即收, 见 _capture_channel)
CAMERA_LIVE_MIN_INTERVAL = 20.0  # 摄像头实时取图最小间隔(20s ≈ 采流时长+余量,
                                 # 且不触唤醒泵保护; 独立于门外截图节流 60s)
LIVE_BRIDGE_IDLE_TIMEOUT = 30.0  # 实时流桥无观众自动停(秒): 无人观看 30s 后
                                 # 结束取流(电池设备不悬挂长连接)
LIVE_WATCHDOG_INTERVAL = 2.0     # 流桥观众看门狗轮询间隔(秒)


def _derive_in_executor(device_id: str, password: str) -> bytes:
    return derive_stream_key(device_id, password)


def _tag_frames(frames: list[bytes], labels: list[str]) -> list[bytes]:
    """逐帧画通道名(右下角, 白字黑描边小字号); 顺序与拼接一致。"""
    return [
        overlay_osd(frame, [label], position="bottom-right") if label else frame
        for frame, label in zip(frames, labels)
    ]


def _compose_osd_frames(
    frames: list[bytes], labels: list[str], layout: str, timestamp: str
) -> bytes:
    """OSD 合成(用户认可的简洁版): 逐帧右下角白字标签 → 拼接 → 整图左上时间戳。

    通道名小而低调(白字 + 1px 黑描边), 置于各通道画面右下角;
    时间戳白字黑描边置于整图左上角, 互不遮挡。
    """
    # 1) 逐帧右下角画通道名(白字黑描边小字号)
    tagged = _tag_frames(frames, labels)
    # 2) 拼接
    if len(tagged) == 1 or layout == LAYOUT_SINGLE:
        combined = tagged[0]
    else:
        combine = vstack_jpegs if layout == LAYOUT_VSTACK else hstack_jpegs
        combined = combine(tagged) or tagged[0]
    # 3) 整图左上角时间戳
    return overlay_osd(combined, [timestamp])


class MediaManager:
    """Per-device media facade (coordinator 持有)。"""

    def __init__(self, coordinator):
        self.coordinator = coordinator
        self._snapshot_lock: asyncio.Lock | None = None
        self._last_snapshot: tuple[float, bytes] = (0.0, b"")
        # 摄像头实体逐通道缓存 {channel_id: (ts, jpeg)} — 实体各回各图
        self._last_channel_frames: dict[str, tuple[float, bytes]] = {}
        self._stream_key: bytes | None = None
        self._dav_key: bytes | None = None
        # 实时流桥(播放): {channel_id: {"task": Task, "stop": Event,
        #               "last_seen": float}}
        self._live_bridges: dict[str, dict] = {}
        self._bridge_lock: asyncio.Lock | None = None
        # 桥上次启动尝试时间(失败冷却防唤醒泵风暴)
        self._bridge_last_attempt: dict[str, float] = {}

    async def _get_snapshot_lock(self) -> asyncio.Lock:
        """惰性创建锁(避免在非事件循环上下文绑定 loop)."""
        if self._snapshot_lock is None:
            self._snapshot_lock = asyncio.Lock()
        return self._snapshot_lock

    # ---- 凭据(options 显式覆盖 entry.data;设备密码留空回退安全码) ---------
    def _cred(self, key: str) -> str:
        """读取凭据: options **显式设置**(含空串=用户清空)优先于 data.

        ★ 不能用 `opts.get(key) or data.get(key)` —— 空串 falsy 会让
          "清空"操作被 data 旧值顶回(永远清不掉)。
        """
        entry = self.coordinator.entry
        opts = entry.options or {}
        data = entry.data or {}
        if key in opts:
            return str(opts.get(key) or "").strip()
        return str(data.get(key) or "").strip()

    @property
    def security_code(self) -> str:
        """安全码(出厂代) — 告警图解密 + WSSE 回退。"""
        return self._cred(CONF_SECURITY_CODE)

    @property
    def device_password(self) -> str:
        """设备密码(当前代) — 流帧解密;未配置时回退安全码。"""
        return self._cred(CONF_DEVICE_PASSWORD) or self.security_code

    @property
    def snapshot_min_interval(self) -> int:
        opts = self.coordinator.entry.options or {}
        try:
            return max(15, int(opts.get(CONF_SNAPSHOT_MIN_INTERVAL, DEFAULT_SNAPSHOT_MIN_INTERVAL)))
        except (TypeError, ValueError):
            return DEFAULT_SNAPSHOT_MIN_INTERVAL

    @property
    def snapshot_stream_id(self) -> str:
        """取流码流偏好: '1'主码流(默认) / '2'子码流(用户要求时)。

        ★ 实测: 仅主码流在中继有数据, 子码流 SDP 后零包;
        故选子码流但采流为空时自动回退主码流一次。
        """
        opts = self.coordinator.entry.options or {}
        val = str(opts.get(CONF_SNAPSHOT_STREAM_ID, DEFAULT_SNAPSHOT_STREAM_ID)).strip()
        return val if val in ("1", "2") else DEFAULT_SNAPSHOT_STREAM_ID

    @property
    def snapshot_osd(self) -> bool:
        """门外截图 OSD(时间戳+通道名)开关; 默认 False=干净截图(要才开)。"""
        opts = self.coordinator.entry.options or {}
        return bool(opts.get(CONF_SNAPSHOT_OSD, DEFAULT_SNAPSHOT_OSD))

    @property
    def snapshot_osd_alpha(self) -> int:
        """OSD 底色不透明度(0-255, 默认 160 半透明)。"""
        opts = self.coordinator.entry.options or {}
        try:
            return max(0, min(255, int(opts.get(CONF_SNAPSHOT_OSD_ALPHA, DEFAULT_SNAPSHOT_OSD_ALPHA))))
        except (TypeError, ValueError):
            return DEFAULT_SNAPSHOT_OSD_ALPHA

    # ---- 实时预览 -----------------------------------------------------------
    @property
    def stream_preview_osd(self) -> bool:
        """实时预览 OSD 开关(独立于门外截图; 默认开, 可设置不添加)。"""
        opts = self.coordinator.entry.options or {}
        return bool(opts.get(CONF_STREAM_PREVIEW_OSD, DEFAULT_STREAM_PREVIEW_OSD))

    @property
    def stream_preview_seconds(self) -> int:
        """实时预览录制时长(秒)。"""
        opts = self.coordinator.entry.options or {}
        try:
            return max(3, min(60, int(opts.get(CONF_STREAM_PREVIEW_SECONDS, DEFAULT_STREAM_PREVIEW_SECONDS))))
        except (TypeError, ValueError):
            return DEFAULT_STREAM_PREVIEW_SECONDS

    @property
    def snapshot_layout(self) -> str:
        """多通道布局: hstack 左右 / vstack 上下 / single 单摄单图。

        ★ 单摄设备(仅 1 通道)恒为 single —— 不提供合成功能(用户要求),
          旧 options 残留的组合布局在此被强制压回。
        """
        if len(self._available_channels()) <= 1:
            return LAYOUT_SINGLE
        opts = self.coordinator.entry.options or {}
        val = str(opts.get(CONF_SNAPSHOT_LAYOUT, DEFAULT_SNAPSHOT_LAYOUT)).strip()
        return val if val in (LAYOUT_HSTACK, LAYOUT_VSTACK, LAYOUT_SINGLE) else DEFAULT_SNAPSHOT_LAYOUT

    @property
    def snapshot_channels(self) -> list[str]:
        """本次截图要截取的通道(按用户选择, 交集设备实际通道)。

        '0+1' 双摄(默认) / '0' 仅主摄(猫眼) / '1' 仅辅摄。
        ★ 单摄设备(仅 1 通道)恒为 [该通道] — 旧 options 残留的双摄
          选择在此被压回(不提供双摄选项, 用户要求)。
        """
        opts = self.coordinator.entry.options or {}
        raw = str(opts.get(CONF_SNAPSHOT_CHANNELS, DEFAULT_SNAPSHOT_CHANNELS)).strip()
        available = self._available_channels()
        if len(available) <= 1:
            return available
        want = []
        if raw == CHANNELS_DUAL:
            want = ["0", "1"]
        elif raw:
            want = [c.strip() for c in raw.split("+") if c.strip()]
        else:
            want = ["0", "1"]
        picked = [c for c in want if c in available]
        return picked or [available[0]]

    def _available_channels(self) -> list[str]:
        """设备实际摄像头通道列表;空则回退 ['0']。"""
        available = [
            str(ch.get("channelId"))
            for ch in (self.coordinator.data or {}).get("channels") or []
            if isinstance(ch, dict) and str(ch.get("channelId", "")).strip()
        ]
        return available or ["0"]

    def available_channels(self) -> list[str]:
        """设备实际摄像头通道列表(公开门控入口, select 选项/实体创建用)。"""
        return self._available_channels()

    # ---- 本地通道地址(局域网直连) ------------------------------------------
    @property
    def channel_hosts(self) -> dict[str, str]:
        """每通道局域网地址 {'0': '192.168.1.10:80', ...}; 空=走云端。"""
        opts = self.coordinator.entry.options or {}
        return parse_channel_hosts(opts.get(CONF_CHANNEL_HOSTS) or {})

    def channel_local_addr(self, channel_id: str) -> tuple[str, int] | None:
        """通道本地 (host, port); 未配置/非 LAN 返回 None。"""
        raw = self.channel_hosts.get(str(channel_id), "")
        host, port = split_host_port(raw, 80)
        if not host or not is_lan_host(host):
            return None
        return host, port

    async def _capture_local(self, channel_id: str) -> bytes | None:
        """局域网 CGI 快照(优先, 无唤醒/免税流功耗); 失败返回 None。"""
        addr = self.channel_local_addr(channel_id)
        if not addr:
            return None
        host, port = addr
        url = (
            f"http://{host}:{port}/cgi-bin/snapshot.cgi"
            f"?channel={int(channel_id) + 1}&subtype=0"
        )
        try:
            resp = await self.coordinator.api._session.get(url, timeout=5)
            if resp.status == 200:
                data = await resp.read()
                if data[:2] == b"\xff\xd8":
                    return data
                return await self._decode_local_media(data)
            _LOGGER.debug("通道%s LAN 快照 HTTP %s", channel_id, resp.status)
        except Exception as err:  # noqa: BLE001 - 局域网不通属常态(设备不在本网)
            _LOGGER.debug("通道%s LAN 快照失败: %s", channel_id, err)
        return None

    async def _decode_local_media(self, data: bytes) -> bytes | None:
        """本地抓拍若是 DHAV 加密容器(部分固件)则按安全码解。"""
        try:
            return await self.async_alarm_jpeg_bytes(data)
        except Exception:  # noqa: BLE001
            return None

    async def async_alarm_jpeg_bytes(self, raw: bytes) -> bytes | None:
        """原始 DAV/JPEG 字节 → JPEG(供 LAN 快照/告警图共用)。"""
        if not self.security_code:
            _LOGGER.warning("媒体解码跳过: 未配置安全码")
            return None
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(
                None, media_bytes_to_jpeg, raw, self.coordinator.device_id, self.security_code
            )
        except ValueError as err:
            _LOGGER.warning("媒体解码失败: %s", err)
            return None

    async def async_alarm_jpeg(self, pic_url: str) -> bytes | None:
        """下载告警图(picUrl)并解码 → JPEG。"""
        try:
            raw = await self.coordinator.api.async_download_alarm_image(pic_url)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("告警图下载失败: %s", err)
            return None
        dav_key = await self.async_dav_key()
        if dav_key is None:
            _LOGGER.warning("告警图解码跳过: 未配置安全码")
            return None
        try:
            return await self.async_alarm_jpeg_bytes(raw)
        except ValueError as err:
            _LOGGER.warning("告警图解码失败: %s", err)
            return None

    def _channel_label(self, channel_id: str) -> str:
        """通道显示名: 用户命名(channel_names / channels[].channelName) →
        无中文字体回退 ASCII → CHx。

        供截图 OSD 与预览 OSD 共用(同步同一命名规则)。
        """
        data = self.coordinator.data or {}
        label = ""
        # 1) coordinator 属性 channel_names(若已解析)
        ch_names = data.get("channel_names") or {}
        if ch_names:
            raw = ch_names.get(channel_id) or ""
            label = str(raw) if str(raw).strip() else ""
        # 2) 设备 channels[] 自带的 channelName(设备信息原始字段)
        if not label:
            for ch in data.get("channels") or []:
                if isinstance(ch, dict) and str(ch.get("channelId")) == str(channel_id):
                    raw = ch.get("channelName") or ""
                    label = str(raw) if str(raw).strip() else ""
                    break
        if label and any("\u4e00" <= c <= "\u9fff" for c in label):
            if _find_cjk_font() is None:
                label = ""
        return label or ("CH" + str(channel_id))

    # ---- KDF(懒派生, executor 执行 PBKDF2 20000 轮) ------------------------
    async def async_stream_key(self) -> bytes | None:
        if not self.device_password:
            return None
        if self._stream_key is None:
            loop = asyncio.get_running_loop()
            self._stream_key = await loop.run_in_executor(
                None, _derive_in_executor, self.coordinator.device_id, self.device_password
            )
        return self._stream_key

    async def async_dav_key(self) -> bytes | None:
        if not self.security_code:
            return None
        if self._dav_key is None:
            loop = asyncio.get_running_loop()
            self._dav_key = await loop.run_in_executor(
                None, dav_derive_key, self.coordinator.device_id, self.security_code
            )
        return self._dav_key

    # ---- 门外截图 -----------------------------------------------------------
    def _camera_channel_ids(self) -> list[str]:
        """本次截图通道列表(组合布局=多通道; single=单通道)。"""
        picked = self.snapshot_channels
        if self.snapshot_layout == LAYOUT_SINGLE:
            return picked[:1]
        return picked

    async def async_cloud_snapshot(
        self,
        force: bool = False,
        want_channels: list[str] | None = None,
        want_layout: str | None = None,
        want_osd: bool | None = None,
        channel_id: str | None = None,
    ) -> bytes | None:
        """云端门外截图(RTSV1 采流 → ffmpeg 抽帧), 节流 + 缓存。

        双摄门锁: 所选通道逐一采流后按布局拼接(通道0|通道1);
        单通道/某通道失败: 优雅回退输出已有画面。
        force=True(服务调用)绕过节流; camera entity 轮询走节流。
        want_* 为按次覆盖(自动化/服务按次选择), None=用配置。
        channel_id: **摄像头实体逐通道路径** — 只采该通道、不做组合拼接
        (「截图通道选择/布局」仅作用于按钮与服务的组合图), 按通道独立
        节流缓存。传了 channel_id 时 want_*/布局参数被忽略。
        失败返回 None(不抛出, 由调用方记录)。
        """
        if channel_id is not None:
            return await self._channel_snapshot(str(channel_id), force=force)
        now = time.monotonic()
        ts, cached = self._last_snapshot
        if not force and cached and now - ts < self.snapshot_min_interval:
            return cached
        async with await self._get_snapshot_lock():
            # 双检:等锁期间别人可能刚刷过
            now = time.monotonic()
            ts, cached = self._last_snapshot
            if not force and cached and now - ts < self.snapshot_min_interval:
                return cached
            jpeg = await self._do_cloud_snapshot(
                want_channels=want_channels,
                want_layout=want_layout,
                want_osd=want_osd,
            )
            if jpeg:
                self._last_snapshot = (time.monotonic(), jpeg)
            return jpeg

    async def _channel_snapshot(
        self,
        channel_id: str,
        force: bool = False,
        want_osd: bool | None = None,
        wake_first: bool | None = None,
    ) -> bytes | None:
        """「获取门外截图」逐通道单图: LAN CGI → 云端采流抽帧(节流缓存)。

        供按钮/服务/单摄单图布局使用; 与摄像头实体无关(实体走
        async_live_channel_image 实时取流, 见其 docstring)。
        出图后按配置叠加逐通道 OSD(右下通道名 + 左上时间戳, 与组合图
        同款); want_osd 按次覆盖(None=用配置)。
        """
        now = time.monotonic()
        ts, cached = self._last_channel_frames.get(channel_id, (0.0, b""))
        if not force and cached and now - ts < self.snapshot_min_interval:
            return cached
        async with await self._get_snapshot_lock():
            # 双检:等锁期间该通道可能刚刷过
            now = time.monotonic()
            ts, cached = self._last_channel_frames.get(channel_id, (0.0, b""))
            if not force and cached and now - ts < self.snapshot_min_interval:
                return cached
            jpeg = await self._capture_local(channel_id)
            if not jpeg:
                stream_key = await self.async_stream_key()
                if not stream_key:
                    _LOGGER.warning("通道%s 云端取图跳过: 未配置安全码/设备密码", channel_id)
                    return None
                if wake_first is None:
                    wake_first = bool((self.coordinator.data or {}).get("sleeping"))
                jpeg, _fb = await self._capture_channel(
                    channel_id, stream_key, wake_first=wake_first
                )
            if jpeg:
                jpeg = await self._apply_channel_osd(jpeg, channel_id, want_osd)
                self._last_channel_frames[channel_id] = (time.monotonic(), jpeg)
            return jpeg

    # ---- 摄像头实时流桥(播放) ----------------------------------------------
    async def _ensure_live_bridge(self, channel_id: str) -> None:
        """确保该通道的**持续实时流桥**在跑(无人观看自动停)。

        桥 = RTSV1 单会话长连接(取流请求自带唤醒) + 单 ffmpeg 进程实时
        转 MJPEG; 每解出一帧 JPEG 回调更新 _last_channel_frames →
        前端 MJPEG 轮询(async_camera_image ~0.5s/次)连续拿到新帧 =
        **实时视频播放**。无观众(IDLE 超时)自动结束, 电池设备不悬挂。
        失败冷却: 桥刚启动失败(CAMERA_LIVE_MIN_INTERVAL 内)不立即重试,
        防止设备不可达时每次轮询都发起取流(唤醒泵风暴)。
        """
        if self._bridge_lock is None:
            self._bridge_lock = asyncio.Lock()
        async with self._bridge_lock:
            bridge = self._live_bridges.get(channel_id)
            if bridge and not bridge["task"].done():
                bridge["last_seen"] = time.monotonic()  # 观众续期
                return
            now = time.monotonic()
            if now - self._bridge_last_attempt.get(channel_id, 0.0) < CAMERA_LIVE_MIN_INTERVAL:
                return  # 失败冷却中
            self._bridge_last_attempt[channel_id] = now
            coord = self.coordinator
            stream_key = await self.async_stream_key()
            if not stream_key:
                _LOGGER.warning("通道%s 实时流桥跳过: 未配置安全码/设备密码", channel_id)
                return
            stop_event = asyncio.Event()
            bridge = {
                "task": None,
                "stop": stop_event,
                "last_seen": time.monotonic(),
            }

            async def _on_frame(jpeg: bytes) -> None:
                self._last_channel_frames[channel_id] = (time.monotonic(), jpeg)

            async def _get_url() -> str:
                return await coord.api.async_get_transfer_stream_url(
                    coord.device_id, coord.product_id, channel_id, stream_id="1"
                )

            # 播放 OSD(用户要求叠加): 左上实时墙钟时间戳 + 右下通道名,
            # 烧进 ffmpeg 转码管线(零 Python 每帧开销); 开关沿用
            # 「实时预览 OSD」配置(stream_preview_osd, 默认开)
            bridge_texts = (
                [self._channel_label(channel_id)] if self.stream_preview_osd else None
            )

            async def _run() -> None:
                try:
                    # 取流请求自带唤醒语义: 休眠时先唤醒等上线
                    was_sleeping = bool((coord.data or {}).get("sleeping"))
                    if was_sleeping:
                        try:
                            await _get_url()
                            await asyncio.sleep(WAKE_SETTLE_SECONDS)
                        except Exception as err:  # noqa: BLE001
                            _LOGGER.debug("通道%s 唤醒失败(继续尝试直连): %s", channel_id, err)
                    await stream_relay_mjpeg(
                        _get_url, coord.device_id, self.device_password,
                        stream_key, _on_frame, stop_event,
                        texts=bridge_texts,
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("通道%s 实时流桥结束: %s", channel_id, err)
                finally:
                    self._live_bridges.pop(channel_id, None)

            bridge["task"] = asyncio.create_task(_run())
            self._live_bridges[channel_id] = bridge
            _LOGGER.info("通道%s 实时流桥已启动(无人观看 %ss 后自动停)", channel_id, LIVE_BRIDGE_IDLE_TIMEOUT)

            # 观众看门狗: 无人观看 → 停桥
            async def _watchdog() -> None:
                while not stop_event.is_set():
                    await asyncio.sleep(LIVE_WATCHDOG_INTERVAL)
                    if time.monotonic() - bridge["last_seen"] > LIVE_BRIDGE_IDLE_TIMEOUT:
                        stop_event.set()
                        return

            asyncio.create_task(_watchdog())

    def _bridge_active(self, channel_id: str) -> bool:
        bridge = self._live_bridges.get(channel_id)
        return bool(bridge and not bridge["task"].done())

    async def save_www_images(
        self, captures: list[tuple[str, bytes]], tag: str = ""
    ) -> list[str]:
        """把采集图落盘 www/lechange_door_lock/{设备}/, 返回 /local/ URL 列表。

        按钮(获取门外截图)与告警联动截图共用; tag 追加在文件名
        (如 alarm_20260907_213000_ch0.jpg / 空则不带前缀)。
        单摄单图多通道 → 文件名带 _ch{ch} 区分(每通道一张)。
        """
        multi = len(captures) > 1

        def _write(ch: str, image: bytes) -> str:
            www = Path(self.coordinator.hass.config.path(
                "www", "lechange_door_lock", self.coordinator.device_id
            ))
            www.mkdir(parents=True, exist_ok=True)
            prefix = f"{tag}_" if tag else ""
            suffix = f"_ch{ch}" if ch and multi else ""
            filename = (
                f"lechange_{self.coordinator.device_id}_{prefix}"
                f"{datetime.now().strftime('%Y%m%d_%H%M%S')}{suffix}.jpg"
            )
            (www / filename).write_bytes(image)
            return (
                f"/local/lechange_door_lock/{self.coordinator.device_id}/{filename}"
            )

        return [
            await asyncio.get_running_loop().run_in_executor(None, _write, ch, image)
            for ch, image in captures
        ]

    def stop_live_bridge(self, channel_id: str | None = None) -> None:
        """手动停实时流桥(全部或指定通道)。"""
        targets = (
            self._live_bridges.values()
            if channel_id is None
            else ([b] if (b := self._live_bridges.get(channel_id)) else [])
        )
        for bridge in targets:
            bridge["stop"].set()

    async def async_alarm_triggered_snapshot(
        self, alarm: dict, label_type: str
    ) -> list[str]:
        """**告警触发门外截图**(按「获取门外截图」设置采集+落盘)。

        每个新告警(非积压回放)调用一次: 按截图通道选择/布局/OSD 配置
        采集(force=即时出图, 报警时刻的画面最重要) → 落盘 www/ → 返回
        /local/ URL 列表(经 lechange_door_lock_event type=alarm 事件
        的 snapshot_urls 字段带回, 供自动化/通知直接展示图片)。
        告警截图文件名带 alarm_ 前缀 + alarmId。
        失败返回 [](不拖垮告警事件)。
        """
        try:
            captures = await self.async_doorfront_captures(force=True)
            if not captures:
                return []
            alarm_id = str(alarm.get("alarmId") or "").strip()
            tag = f"alarm{alarm_id}" if alarm_id else "alarm"
            urls = await self.save_www_images(captures, tag=tag)
            if urls:
                _LOGGER.info(
                    "告警 %s(%s) 联动截图: %s", alarm_id or "-", label_type, urls
                )
            return urls
        except Exception as err:  # noqa: BLE001 — 截图失败不影响告警事件
            _LOGGER.warning("告警联动截图失败: %s", err)
            return []

    async def async_live_channel_image(
        self, channel_id: str, force: bool = False
    ) -> bytes | None:
        """摄像头实体取图: **实时取流, 打开摄像头即播放**。

        前端对无 STREAM 实体以 MJPEG 轮询(async_camera_image ~0.5s/次)
        播放 —— 本方法保证轮询期间画面**连续更新**:
          - 首次请求: 同步采流抽一帧(关键帧早停, ~1-3s 出首帧), 同时
            启动**实时流桥**(持续取流, 每解出一帧即更新缓存);
          - 桥活跃期间: 直接返回最新帧 → MJPEG 连续换帧 = 实时视频播放
            (OSD 已烧进转码管线, 不节流);
          - 无人观看 %ds 后桥自动停; 重启采集走 CAMERA_LIVE_MIN_INTERVAL
            节流(20s, force 绕过 — 唤醒按钮触发)。
        """ % LIVE_BRIDGE_IDLE_TIMEOUT
        now = time.monotonic()
        _ts, cached = self._last_channel_frames.get(channel_id, (0.0, b""))
        if self._bridge_active(channel_id):
            # 播放中: 刷新观众计时, 直接回最新帧(每帧都是新采的)
            bridge = self._live_bridges.get(channel_id)
            if bridge:
                bridge["last_seen"] = time.monotonic()
            return cached or None
        await self._ensure_live_bridge(channel_id)
        now = time.monotonic()
        if (
            not force
            and cached
            and now - _ts < CAMERA_LIVE_MIN_INTERVAL
        ):
            return cached
        async with await self._get_snapshot_lock():
            now = time.monotonic()
            _ts, cached = self._last_channel_frames.get(channel_id, (0.0, b""))
            if not force and cached and now - _ts < CAMERA_LIVE_MIN_INTERVAL:
                return cached
            # 首帧: 快速采流(1s 关键帧早停) — 桥已在后台持续拉流
            jpeg = await self._capture_local(channel_id)
            if not jpeg:
                stream_key = await self.async_stream_key()
                if not stream_key:
                    _LOGGER.warning("通道%s 实时取图跳过: 未配置安全码/设备密码", channel_id)
                    return None
                was_sleeping = bool((self.coordinator.data or {}).get("sleeping"))
                jpeg, _fb = await self._capture_channel(
                    channel_id, stream_key, wake_first=was_sleeping
                )
            if jpeg:
                self._last_channel_frames[channel_id] = (time.monotonic(), jpeg)
            return jpeg

    async def _apply_channel_osd(
        self, jpeg: bytes, channel_id: str, want_osd: bool | None = None
    ) -> bytes:
        """逐通道 OSD(与组合图同款): 右下通道名 + 左上时间戳。

        开关/底色沿用门外截图配置(snapshot_osd / alpha); 关闭或叠加失败
        返回原图。
        """
        osd_on = self.snapshot_osd if want_osd is None else bool(want_osd)
        if not osd_on or not jpeg:
            return jpeg
        label = self._channel_label(channel_id)
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        loop = asyncio.get_running_loop()

        def _burn() -> bytes:
            out = jpeg
            if label:
                out = overlay_osd(out, [label], position="bottom-right")
            return overlay_osd(out, [timestamp])

        try:
            return await loop.run_in_executor(None, _burn)
        except Exception:  # noqa: BLE001
            return jpeg

    async def async_doorfront_captures(
        self,
        force: bool = False,
        want_channels: list[str] | None = None,
        want_layout: str | None = None,
        want_osd: bool | None = None,
    ) -> list[tuple[str, bytes]]:
        """「获取门外截图」按钮/服务采集(**严格按截图通道选择**), 返回 [(key, jpeg), ...]。

        返图规则(用户要求):
          - 截图通道选 '0+1'(双摄) → 组合布局为左右/上下时返回 1 张拼接图
            (key=""); 布局为单摄单图时返回 2 张(通道 0 与通道 1 各一张);
          - 截图通道选 '0' 或 '1' → 永远只返回该通道 1 张图(任何布局)。
        单摄设备(仅 1 通道): 只能选通道 0, 布局恒为单图, 无合成。
        want_*: 按次覆盖(服务), None=用配置。节流: 组合图走 _last_snapshot,
        单张走 _last_channel_frames(与摄像头实体共享, 零重复采流)。
        """
        available = self._available_channels()
        channels = [
            c for c in (want_channels if want_channels is not None
                        else self.snapshot_channels)
            if c in available
        ] or self.snapshot_channels[:1]
        layout = want_layout or self.snapshot_layout
        # 单通道选择 → 单图, 布局/合成不参与
        if len(channels) == 1:
            was_sleeping = bool((self.coordinator.data or {}).get("sleeping"))
            jpeg = await self._channel_snapshot(
                channels[0], force=force, want_osd=want_osd,
                wake_first=(was_sleeping or None),
            )
            return [(channels[0], jpeg)] if jpeg else []
        # 双摄: 布局组合(左右/上下) → 拼接 1 张; 单摄单图 → 各通道 1 张
        if layout == LAYOUT_SINGLE:
            was_sleeping = bool((self.coordinator.data or {}).get("sleeping"))
            out: list[tuple[str, bytes]] = []
            for i, ch in enumerate(channels):
                # 仅首通道承担唤醒等待(其后设备已在线, 不重复 6s settle)
                jpeg = await self._channel_snapshot(
                    ch, force=force, want_osd=want_osd,
                    wake_first=(was_sleeping and i == 0) or None,
                )
                if jpeg:
                    out.append((ch, jpeg))
            return out
        combined = await self.async_cloud_snapshot(
            force=force, want_channels=channels,
            want_layout=layout, want_osd=want_osd,
        )
        return [("", combined)] if combined else []

    async def async_record_preview(
        self,
        seconds: float | None = None,
        with_osd: bool | None = None,
        channel_id: str = "0",
    ) -> tuple[bytes | None, str]:
        """实时预览: 采集 N 秒视频 → 可选 OSD 烧录 → 返回 (视频字节, codec)。

        with_osd=None → 用配置(stream_preview_osd, 默认开);
        codec: 'h264'/'h265'(HEVC 优先保持原编码重编码)。
        与门外截图共用节流锁(_snapshot_lock)避免并发唤醒。
        """
        if seconds is None:
            seconds = self.stream_preview_seconds
        osd_on = self.stream_preview_osd if with_osd is None else bool(with_osd)
        stream_key = await self.async_stream_key()
        if not stream_key:
            _LOGGER.warning("实时预览跳过: 未配置安全码/设备密码")
            return None, "h264"
        async with await self._get_snapshot_lock():
            coord = self.coordinator
            was_sleeping = bool((coord.data or {}).get("sleeping"))

            async def _get_url() -> str:
                return await coord.api.async_get_transfer_stream_url(
                    coord.device_id, coord.product_id, channel_id, stream_id="1"
                )

            try:
                if was_sleeping:
                    await _get_url()
                    await asyncio.sleep(WAKE_SETTLE_SECONDS)
                session = RtsvStreamSession(_get_url, coord.device_id, self.device_password)
                video, codec = await session.async_collect(
                    seconds, stream_key
                )
                if not video:
                    _LOGGER.warning("实时预览采流为空")
                    return None, codec
                ch_names = (coord.data or {}).get("channel_names") or {}
                # 通道名: 与截图共用 _channel_label(用户命名/字体回退/ASCII);
                # 时间戳由 rtsv 逐秒叠加真实时间(enable 区间, 预估时长 seconds)
                label = self._channel_label(channel_id)
                texts = [label]
                out = await async_osd_h264(
                    video, texts, overlay=osd_on, codec=codec, seconds=seconds
                )
                return out or video, codec
            except (StreamError, asyncio.TimeoutError, TimeoutError) as err:
                _LOGGER.warning("实时预览失败: %s", err)
                return None, "h264"
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("实时预览异常: %s", err)
                return None, "h264"

    async def _capture_channel(
        self, channel_id: str, stream_key: bytes, wake_first: bool,
        stream_id: str | None = None,
    ) -> tuple[bytes | None, bool]:
        """单通道采流+抽帧; 返回 (jpeg, fell_back_main)。

        wake_first=先发取流请求再等设备上线(休眠唤醒);
        所选码流为空时自动回退主码流('1')重试一次(子码流中继无数据)。

        ★ 采流时长: 目标 1 秒(SNAPSHOT_COLLECT_SECONDS), 至少采 1 秒后
          只要解出关键帧(IDR, 0xFD)即提前收流 — ffmpeg 抽首帧只需关键帧,
          不必等满长窗口; 设备不给数据时最多 6 秒(COLLECT_SECONDS)硬顶。
        """
        coord = self.coordinator
        sid = stream_id or self.snapshot_stream_id

        async def _get_url() -> str:
            return await coord.api.async_get_transfer_stream_url(
                coord.device_id, coord.product_id, channel_id, stream_id=sid
            )

        def _keyframe_seen(framer) -> bool:
            # DhavFramer.stats['video'] 计入起播后的所有视频帧(首帧即 IDR),
            # 'key' 计入解密过的关键帧; 任一 >0 即已有可解码画面
            stats = getattr(framer, "stats", {}) or {}
            return bool(stats.get("video") or stats.get("key"))

        try:
            if wake_first:
                await _get_url()  # 兼具唤醒语义(~5s 上线)
                await asyncio.sleep(WAKE_SETTLE_SECONDS)
            session = RtsvStreamSession(_get_url, coord.device_id, self.device_password)
            video, codec = await session.async_collect(
                SNAPSHOT_COLLECT_SECONDS, stream_key,
                early_stop=_keyframe_seen, max_seconds=COLLECT_SECONDS,
            )
            if not video and sid != "1":
                # 子码流零包 → 回退主码流(默认码流)
                _LOGGER.info("通道%s 码流%s 无数据, 回退主码流", channel_id, sid)

                async def _get_url_main() -> str:
                    return await coord.api.async_get_transfer_stream_url(
                        coord.device_id, coord.product_id, channel_id, stream_id="1"
                    )

                session = RtsvStreamSession(_get_url_main, coord.device_id, self.device_password)
                video, codec = await session.async_collect(
                    SNAPSHOT_COLLECT_SECONDS, stream_key,
                    early_stop=_keyframe_seen, max_seconds=COLLECT_SECONDS,
                )
                sid = "1"
            if not video:
                _LOGGER.warning("通道%s 采流为空", channel_id)
                return None, sid != "1"
            jpeg = await async_h264_snapshot(video, codec=codec)
            if not jpeg:
                _LOGGER.warning("通道%s ffmpeg 抽帧失败(%dB 流)", channel_id, len(video))
            return jpeg, sid != "1"
        except (StreamError, asyncio.TimeoutError, TimeoutError) as err:
            _LOGGER.warning("通道%s 云端采流失败: %s", channel_id, err)
            return None, False
        except Exception as err:  # noqa: BLE001 - 媒体失败不能拖垮轮询
            _LOGGER.warning("通道%s 云端采流异常: %s", channel_id, err)
            return None, False

    async def _do_cloud_snapshot(
        self,
        want_channels: list[str] | None = None,
        want_layout: str | None = None,
        want_osd: bool | None = None,
    ) -> bytes | None:
        """执行一次云端截图(内部, 支持按次参数覆盖)。

        want_channels: 覆盖通道选择('0'/'1'/'0+1'); want_layout/want_osd 同理;
        None → 使用 options 中的持久配置。节流/缓存由 async_cloud_snapshot 负责。
        """
        coord = self.coordinator
        stream_key = await self.async_stream_key()
        if not stream_key:
            _LOGGER.warning("云门外截图跳过: 未配置安全码/设备密码")
            return None
        was_sleeping = bool((coord.data or {}).get("sleeping"))
        if want_channels is not None:
            channel_ids = [c for c in want_channels if c in self._available_channels()]
            channel_ids = channel_ids or self._available_channels()[:1]
        else:
            channel_ids = self._camera_channel_ids()
        layout = want_layout or self.snapshot_layout
        osd_on = self.snapshot_osd if want_osd is None else want_osd
        if len(channel_ids) > 1:
            _LOGGER.debug("云端门外截图: 通道 %s 布局 %s", channel_ids, layout)

        frames: list[bytes] = []
        prev_cloud = False
        for idx, ch in enumerate(channel_ids[:4]):  # 安全上限 4 通道
            # LAN 优先(配置了本地地址才试; 设备不在本网则快速失败→云端)
            jpeg = await self._capture_local(ch)
            used_cloud = False
            if not jpeg:
                # 云→云之间留间隔: relay 上一会话 teardown 未完成时立即
                # 取第二路流会被拒/无数据(组合图缺辅摄的来源之一)
                if prev_cloud:
                    await asyncio.sleep(1.5)
                jpeg, _fell_back = await self._capture_channel(
                    ch, stream_key, wake_first=was_sleeping and idx == 0
                )
                used_cloud = True
            if jpeg:
                frames.append(jpeg)
                # 组合图顺路回填逐通道缓存 → 摄像头实体零成本受益
                self._last_channel_frames[ch] = (time.monotonic(), jpeg)
            prev_cloud = used_cloud
        if not frames:
            return None
        # OSD 合成(背景全透明, 白字+描边; 无遮画面黑底框):
        #   拼接后统一绘制: 时间戳整图左上 + 通道名各分区右下。
        # 这样 CH0 标签在左画面、CH1 标签在右画面(上下布局同理), 对应各通道位置。
        if osd_on:
            # 同步截图/预览命名: 统一 _channel_label(用户命名/字体回退)
            labels = [self._channel_label(ch) for ch in channel_ids[: len(frames)]]
            loop = asyncio.get_running_loop()
            combined = await loop.run_in_executor(
                None,
                _compose_osd_frames,
                frames,
                labels,
                layout,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
        else:
            loop = asyncio.get_running_loop()
            combined = await loop.run_in_executor(None, _combine_no_osd, frames, layout)
        return combined


def _combine_no_osd(frames: list[bytes], layout: str) -> bytes:
    """无 OSD 纯拼接(同步, executor 执行)。"""
    if len(frames) == 1 or layout == LAYOUT_SINGLE:
        return frames[0]
    combine = vstack_jpegs if layout == LAYOUT_VSTACK else hstack_jpegs
    return combine(frames) or frames[0]
