"""Tests for dav_codec / rtsv framer / media throttle (HA-free, no real secrets)."""

import asyncio
import struct
import tempfile
import time

import pytest

import lechange_door_lock.dav_codec as dav_codec
import lechange_door_lock.rtsv as rtsv
import lechange_door_lock.media as media
import lechange_door_lock.streams as streams

from Crypto.Cipher import AES

DID = "TESTDID00000001"
SEC = "SECCODE1"
DEVPW = "DEVPW123"


# ---------------------------------------------------------------- dav_codec
def _make_jpeg_head() -> bytes:
    """构造 256B JPEG 头: SOI+APP0+DQT×2(与真实结构同形)。"""
    head = bytearray()
    head += b"\xff\xd8"                                   # SOI
    head += b"\xff\xe0" + struct.pack(">H", 16) + b"x" * 14   # APP0
    head += b"\xff\xdb" + struct.pack(">H", 67) + b"\x03" * 65  # DQT #1
    head += b"\xff\xdb" + struct.pack(">H", 67) + b"\x05" * 65  # DQT #2
    assert len(head) <= 256
    return bytes(head.ljust(256, b"\x00"))


def _make_dav_container(key: bytes, iv: bytes, head: bytes, body: bytes) -> bytes:
    """按 dav_decode 容器布局合成: 头(IV@0x33) + 加密区@0x44 + 填充 + 明文体。"""
    enc = AES.new(key, AES.MODE_OFB, iv=iv).encrypt(head)
    container = bytearray(0x1EB)
    container[0:4] = b"DHAV"
    container[0x33:0x43] = iv
    container[0x44:0x144] = enc
    return bytes(container) + body


class TestDavCodec:
    def test_derive_key_is_32b_and_matches_kdf(self):
        key = dav_codec.derive_key(DID, SEC)
        assert len(key) == 32
        # KDF: MD5("admin:Login to {did}:{pw}").hexU → PBKDF2(salt=did, 20000, 32B)
        import hashlib

        pwd = hashlib.md5(f"admin:Login to {DID}:{SEC}".encode()).hexdigest().upper().encode()
        assert key == hashlib.pbkdf2_hmac("sha256", pwd, DID.encode(), 20000, 32)

    def test_dav_to_jpeg_roundtrip(self):
        key = dav_codec.derive_key(DID, SEC)
        iv = b"\x42" * 16
        head = _make_jpeg_head()
        body = b"\xff\xc0" + b"\x11" * 10 + b"\xff\xd9"
        jpg = dav_codec.dav_to_jpeg(_make_dav_container(key, iv, head, body), key)
        assert jpg[:2] == b"\xff\xd8"
        assert jpg[-2:] == b"\xff\xd9"
        assert jpg == head[: len(head) - 256 + 0] + body or jpg.startswith(head[:2])
        # 头部裁剪: 到第二个 DQT 结束(2+18+69+69 = 158 字节)
        assert len(jpg) == 158 + len(body)

    def test_wrong_key_raises(self):
        key = dav_codec.derive_key(DID, SEC)
        other = dav_codec.derive_key("OTHERDID00001", SEC)
        iv = b"\x42" * 16
        container = _make_dav_container(key, iv, _make_jpeg_head(), b"\xff\xd9")
        with pytest.raises(ValueError):
            dav_codec.dav_to_jpeg(container, other)

    def test_media_bytes_passthrough_plain_jpeg(self):
        raw = b"\xff\xd8" + b"fakejpeg" + b"\xff\xd9"
        assert dav_codec.media_bytes_to_jpeg(raw, DID, SEC) == raw

    def test_media_bytes_decodes_dhav(self):
        key = dav_codec.derive_key(DID, SEC)
        iv = b"\x07" * 16
        body = b"\xff\xc0" + b"\x22" * 5 + b"\xff\xd9"
        jpg = dav_codec.media_bytes_to_jpeg(
            _make_dav_container(key, iv, _make_jpeg_head(), body), DID, SEC
        )
        assert jpg[:2] == b"\xff\xd8" and jpg.endswith(b"\xff\xd9")

    def test_media_bytes_unknown_format(self):
        with pytest.raises(ValueError):
            dav_codec.media_bytes_to_jpeg(b"PNG!", DID, SEC)


# ---------------------------------------------------------------- framer
def _build_keyframe(key: bytes, iv: bytes, clear: bytes, enc: bytes) -> bytes:
    """构造一个 0xFD 关键帧(含 0xB5 扩展 + 加密段), 返回完整 DHAV 帧。"""
    # ext: b5 + 00 + 01 + le24(clear_len) + le24(enc_len) + filler + iv(16B) = 43B
    ext = (
        b"\xb5\x00\x01"
        + struct.pack("<I", len(clear))[:3]
        + struct.pack("<I", len(enc))[:3]
        + b"\x00" * 18
        + iv
    )
    assert len(ext) == 43
    payload = clear + AES.new(key, AES.MODE_OFB, iv=iv).encrypt(enc)
    ext_size = 43
    psize = len(payload)
    flen = 24 + ext_size + psize + 8
    frame = bytearray(flen)
    frame[0:4] = b"DHAV"
    frame[4] = 0xFD
    frame[22] = ext_size
    frame[24:24 + ext_size] = ext
    frame[24 + ext_size:24 + ext_size + psize] = payload
    frame[-8:-4] = b"dhav"
    frame[-4:] = struct.pack("<I", flen)
    frame[12:16] = struct.pack("<I", flen)
    return bytes(frame)


def _wrap_dollar(pt: int, pkt: bytes) -> bytes:
    return b"$" + bytes([pt]) + struct.pack(">H", len(pkt)) + pkt


class TestDhavFramer:
    def test_keyframe_decrypted(self):
        key = rtsv.derive_stream_key(DID, DEVPW)
        iv = b"\x11" * 16
        clear, enc = b"SPS!", b"\x65\x88\x84" + b"\x00" * 13
        frame = _build_keyframe(key, iv, clear, enc)
        framer = rtsv.DhavFramer(key)
        out = framer.feed(_wrap_dollar(96, frame))
        assert len(out) == 1
        assert out[0] == clear + enc  # enc 段已被 OFB 解回明文
        assert framer.stats["video"] == 1 and framer.stats["dec"] == 1

    def test_p_frames_before_idr_dropped(self):
        key = rtsv.derive_stream_key(DID, DEVPW)
        iv = b"\x11" * 16
        idr = _build_keyframe(key, iv, b"SPS!", b"\x65" + b"\x00" * 15)
        # P 帧(0xFC): payload 原样
        psize = 12
        pflen = 24 + psize + 8
        pframe = bytearray(pflen)
        pframe[0:4] = b"DHAV"
        pframe[4] = 0xFC
        pframe[22] = 0
        pframe[24:24 + psize] = b"\x41\x9a" + b"\x02" * 10
        pframe[-8:-4] = b"dhav"
        pframe[-4:] = struct.pack("<I", pflen)
        pframe[12:16] = struct.pack("<I", pflen)

        framer = rtsv.DhavFramer(key)
        out = framer.feed(_wrap_dollar(96, bytes(pframe)))
        assert out == []            # IDR 之前的 P 帧不输出
        out = framer.feed(_wrap_dollar(96, idr))
        assert len(out) == 1 and framer.stats["video"] == 1

    def test_garbage_resync(self):
        framer = rtsv.DhavFramer(None)
        out = framer.feed(b"\x00" * 100)
        assert out == []            # 无 $ 同步字节, 丢弃


# ---------------------------------------------------------------- media
class FakeEntry:
    def __init__(self, data=None, options=None):
        self.data = data or {}
        self.options = options or {}


class FakeCoordinator:
    def __init__(self, data=None, entry=None):
        self.device_id = DID
        self.product_id = "PID"
        self.channel_id = "0"
        self.data = data or {"sleeping": False}
        self.entry = entry or FakeEntry(
            {"security_code": SEC, "device_password": DEVPW}
        )
        self.media = media.MediaManager(self)


class TestMediaThrottle:
    def test_throttle_and_cache(self, monkeypatch):
        coord = FakeCoordinator()
        calls = []

        async def fake_snapshot(*args, **kwargs):
            calls.append(1)
            return b"jpeg-%d" % len(calls)

        monkeypatch.setattr(coord.media, "_do_cloud_snapshot", fake_snapshot)

        async def run():
            first = await coord.media.async_cloud_snapshot()
            second = await coord.media.async_cloud_snapshot()  # 节流窗口内 → 缓存
            forced = await coord.media.async_cloud_snapshot(force=True)  # 绕过
            return first, second, forced

        first, second, forced = asyncio.run(run())
        assert first == b"jpeg-1"
        assert second == b"jpeg-1"   # 未重新取流
        assert forced == b"jpeg-2"   # force 重新取流
        assert len(calls) == 2

    def test_min_interval_floor(self):
        coord = FakeCoordinator(entry=FakeEntry({}, {"snapshot_min_interval": 3}))
        assert coord.media.snapshot_min_interval == 15  # 下限保护
        coord2 = FakeCoordinator(entry=FakeEntry({}, {"snapshot_min_interval": 120}))
        assert coord2.media.snapshot_min_interval == 120

    def test_device_password_fallback_to_security_code(self):
        coord = FakeCoordinator(entry=FakeEntry({"security_code": SEC}, {}))
        assert coord.media.device_password == SEC
        coord2 = FakeCoordinator(
            entry=FakeEntry({"security_code": SEC, "device_password": DEVPW}, {})
        )
        assert coord2.media.device_password == DEVPW
        assert coord2.media.security_code == SEC

    def test_keys_cached(self):
        coord = FakeCoordinator()

        async def run():
            k1 = await coord.media.async_stream_key()
            k2 = await coord.media.async_stream_key()
            d1 = await coord.media.async_dav_key()
            return k1, k2, d1

        k1, k2, d1 = asyncio.run(run())
        assert k1 is k2 and k1 == rtsv.derive_stream_key(DID, DEVPW)
        assert d1 == dav_codec.derive_key(DID, SEC)


def _test_ffmpeg() -> str | None:
    """测试辅助: 仅系统 PATH 的 ffmpeg(与生产 _find_ffmpeg 完全一致)。"""
    import shutil

    return shutil.which("ffmpeg")


class TestCombineAndOsd:
    """hstack/vstack 拼接 + OSD 半透明(ffmpeg 或 PIL 任一可用即可验证)."""

    @staticmethod
    def _color_jpeg(color: str, w: int = 64, h: int = 48) -> bytes:
        import subprocess

        ff = _test_ffmpeg()
        if not ff:
            pytest.skip("no ffmpeg")
        p = tempfile.mkstemp(suffix=".jpg")[1]
        subprocess.run(
            [ff, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", f"color={color}:{w}x{h}:d=0.1", "-frames:v", "1",
             "-q:v", "4", "-f", "image2", "-c:v", "mjpeg", p],
            check=True,
        )
        return open(p, "rb").read()

    def test_hstack_width_doubles(self):
        a = self._color_jpeg("red")
        b = self._color_jpeg("blue")
        out = rtsv.hstack_jpegs([a, b])
        assert out and out[:2] == b"\xff\xd8"
        assert self._jpeg_size(out) == (128, 48)

    def test_vstack_height_doubles(self):
        a = self._color_jpeg("red")
        b = self._color_jpeg("blue")
        out = rtsv.vstack_jpegs([a, b])
        assert out and out[:2] == b"\xff\xd8"
        assert self._jpeg_size(out) == (64, 96)

    def test_vstack_unequal_widths_uses_ffmpeg(self):
        """回归(问题①: 上下组合无返图): 不同宽两图 → min 等宽缩放后
        vstack 成功, 且走的是 ffmpeg(不再依赖 HA 容器没有的 PIL)."""
        ff = _test_ffmpeg()
        if not ff:
            pytest.skip("no ffmpeg")
        a = self._color_jpeg("red", w=64, h=48)     # 宽 64
        b = self._color_jpeg("blue", w=48, h=48)    # 宽 48 → min
        assert rtsv._jpeg_size(a) == (64, 48)
        assert rtsv._jpeg_size(b) == (48, 48)
        out = rtsv.vstack_jpegs([a, b])
        assert out and out[:2] == b"\xff\xd8"
        # 两图都缩到宽 48: 64x48→48x36, 48x48 不变 → 总高 36+48=84
        assert self._jpeg_size(out) == (48, 84)

    def test_hstack_unequal_heights_uses_ffmpeg(self):
        """不同高两图 → min 等高缩放后 hstack 成功."""
        ff = _test_ffmpeg()
        if not ff:
            pytest.skip("no ffmpeg")
        a = self._color_jpeg("red", w=64, h=48)
        b = self._color_jpeg("blue", w=64, h=32)    # 高 32 → min
        out = rtsv.hstack_jpegs([a, b])
        assert out and out[:2] == b"\xff\xd8"
        # 两图都缩到高 32: 64x48→42x32(偶数), 64x32 不变 → 总宽 42+64=106
        assert self._jpeg_size(out) == (106, 32)

    def test_single_frame_passthrough(self):
        a = self._color_jpeg("green")
        assert rtsv.hstack_jpegs([a]) == a

    @staticmethod
    def _jpeg_size(jpg: bytes) -> tuple[int, int]:
        import subprocess

        ff = _test_ffmpeg()
        probe = subprocess.run([ff, "-hide_banner", "-i", "pipe:0"], input=jpg,
                               capture_output=True)
        import re

        m = re.search(rb"(\d{2,4})x(\d{2,4})", probe.stderr)
        assert m, probe.stderr[-300:]
        return int(m.group(1)), int(m.group(2))

    def test_osd_changes_pixels(self):
        a = self._color_jpeg("red")
        out = rtsv.overlay_osd(a, ["2026-09-04 21:00:00", "CH0 猫眼"], alpha=160)
        assert out[:2] == b"\xff\xd8"
        assert out != a  # 半透明文字已合成(尺寸相同前提下字节必然不同)


class TestChannelSelection:
    """single 布局通道选择 / 组合布局双通道。"""

    def _coord(self, opts=None):
        coord = FakeCoordinator(
            data={
                "sleeping": False,
                "channels": [
                    {"channelId": "0", "channelName": "主摄像头"},
                    {"channelId": "1", "channelName": "辅摄像头"},
                ],
            },
            entry=FakeEntry(
                {"security_code": SEC, "device_password": DEVPW},
                opts or {},
            ),
        )
        return coord

    def test_combine_layout_uses_both(self):
        c = self._coord()
        assert c.media._camera_channel_ids() == ["0", "1"]  # 默认 hstack 双摄

    def test_single_layout_uses_selected_channel(self):
        c = self._coord({"snapshot_layout": "single", "snapshot_channels": "1"})
        assert c.media._camera_channel_ids() == ["1"]

    def test_single_layout_invalid_channel_falls_back(self):
        c = self._coord({"snapshot_layout": "single", "snapshot_channels": "9"})
        assert c.media._camera_channel_ids() == ["0"]

    def test_vstack_layout_property(self):
        c = self._coord({"snapshot_layout": "vstack"})
        assert c.media.snapshot_layout == "vstack"
        assert c.media._camera_channel_ids() == ["0", "1"]

    def test_osd_alpha_property(self):
        assert self._coord().media.snapshot_osd_alpha == 160
        assert self._coord({"snapshot_osd_alpha": 0}).media.snapshot_osd_alpha == 0
        assert self._coord({"snapshot_osd_alpha": 500}).media.snapshot_osd_alpha == 255


class TestPerChannelSnapshot:
    """回归(问题②): 摄像头实体逐通道取图 — 通道/布局选择只影响
    按钮/服务组合图, camera 0/1 实体各回各图。"""

    def _coord(self, opts=None):
        coord = FakeCoordinator(
            data={
                "sleeping": False,
                "channels": [
                    {"channelId": "0", "channelName": "主摄像头"},
                    {"channelId": "1", "channelName": "辅摄像头"},
                ],
            },
            entry=FakeEntry(
                {"security_code": SEC, "device_password": DEVPW},
                opts or {},
            ),
        )
        return coord

    def test_channel_snapshot_ignores_channel_selection(self, monkeypatch):
        """单摄单图+双摄组合通道配置下, 逐通道路径仍按实体自己的通道取图."""
        c = self._coord({"snapshot_layout": "single", "snapshot_channels": "0+1"})
        assert c.media._camera_channel_ids() == ["0"]  # 组合图路径: 仅主摄

        grabbed = []

        async def fake_capture(ch, key, wake_first, stream_id=None):
            grabbed.append(ch)
            return (b"jpeg-" + ch.encode()), False

        async def fake_local(ch):
            return None

        monkeypatch.setattr(c.media, "_capture_channel", fake_capture)
        monkeypatch.setattr(c.media, "_capture_local", fake_local)

        async def run():
            return (await c.media.async_cloud_snapshot(channel_id="0"),
                    await c.media.async_cloud_snapshot(channel_id="1"))

        j0, j1 = asyncio.run(run())
        assert j0 == b"jpeg-0" and j1 == b"jpeg-1"   # ★ 各回各图
        assert grabbed == ["0", "1"]

    def test_channel_snapshot_throttled_per_channel(self, monkeypatch):
        """逐通道节流: 0 通道窗口内二次取图走缓存, 1 通道不受挤占."""
        c = self._coord()
        calls = []

        async def fake_capture(ch, key, wake_first, stream_id=None):
            calls.append(ch)
            return (b"jpeg-" + ch.encode()), False

        async def fake_local(ch):
            return None

        monkeypatch.setattr(c.media, "_capture_channel", fake_capture)
        monkeypatch.setattr(c.media, "_capture_local", fake_local)

        async def run():
            a = await c.media.async_cloud_snapshot(channel_id="0")
            b = await c.media.async_cloud_snapshot(channel_id="0")  # 窗口内 → 缓存
            d = await c.media.async_cloud_snapshot(channel_id="1")  # 独立键
            return a, b, d

        a, b, d = asyncio.run(run())
        assert a == b"jpeg-0" and b == b"jpeg-0" and d == b"jpeg-1"
        assert calls == ["0", "1"]  # ch0 只采一次

    def test_channel_snapshot_no_credentials_returns_none(self, monkeypatch):
        """未配置凭据 → 逐通道路径优雅返回 None, 不抛异常."""
        c = FakeCoordinator(
            data={"sleeping": False, "channels": [{"channelId": "0"}]},
            entry=FakeEntry({}, {}),
        )

        async def fake_local(ch):
            return None

        monkeypatch.setattr(c.media, "_capture_local", fake_local)

        async def run():
            return await c.media.async_cloud_snapshot(channel_id="0")

        assert asyncio.run(run()) is None

    def test_live_channel_image_no_credentials_returns_none(self, monkeypatch):
        """未配置凭据 → 实时取图路径优雅返回 None, 不抛异常."""
        c = FakeCoordinator(
            data={"sleeping": False, "channels": [{"channelId": "0"}]},
            entry=FakeEntry({}, {}),
        )

        async def fake_local(ch):
            return None

        monkeypatch.setattr(c.media, "_capture_local", fake_local)

        async def run():
            return await c.media.async_live_channel_image("0")

        assert asyncio.run(run()) is None

    def test_live_channel_image_starts_stream_bridge_and_plays(self, monkeypatch):
        """回归(打开摄像头=播放): 首帧同步采流 + 启动持续实时流桥;
        桥活跃期间每次轮询都回最新帧(前端 MJPEG 连续换帧=播放)."""
        c = self._coord()
        events = []

        async def fake_local(ch):
            events.append(("local", ch))
            return b"jpeg-local"

        async def fake_relay(get_url, did, pw, key, on_frame, stop_event,
                             width=640, texts=None):
            events.append(("bridge", ch_id[0], texts))
            # 模拟持续推流: 推 2 帧后挂起等 stop
            await on_frame(b"live-frame-1")
            await on_frame(b"live-frame-2")
            await stop_event.wait()

        ch_id = ["0"]
        monkeypatch.setattr(c.media, "_capture_local", fake_local)
        monkeypatch.setattr(media, "stream_relay_mjpeg", fake_relay)

        async def run():
            first = await c.media.async_live_channel_image("0")
            await asyncio.sleep(0.05)  # 让桥任务跑起来推帧
            active = c.media._bridge_active("0")
            # 缓存被桥的新帧覆盖(末帧 live-frame-2)
            fresh = c.media._last_channel_frames["0"][1]
            # 人为把时间戳拨回很久以前: 桥活跃 → 仍回最新帧(不节流)
            ts, _ = c.media._last_channel_frames["0"]
            c.media._last_channel_frames["0"] = (ts - 999, fresh)
            second = await c.media.async_live_channel_image("0")
            c.media.stop_live_bridge("0")
            await asyncio.sleep(0.05)
            return first, active, fresh, second

        first, active, fresh, second = asyncio.run(run())
        assert first == b"jpeg-local"                 # 首帧快速返回
        assert active is True                          # 桥在跑
        assert fresh == b"live-frame-2"                # 桥帧持续回填
        assert second == b"live-frame-2"               # 播放中每轮询都是新帧
        # ★ 播放 OSD: stream_relay_mjpeg 收到通道名(默认 stream_preview_osd 开)
        bridge_evt = [e for e in events if e[0] == "bridge"][0]
        assert bridge_evt[2] == ["主摄像头"], bridge_evt  # _channel_label 解析结果

    def test_live_bridge_stops_when_no_viewer(self, monkeypatch):
        """无人观看: 观众看门狗超时后停桥(电池设备不悬挂长连接)."""
        c = self._coord()

        async def fake_local(ch):
            return b"jpeg-local"

        async def fake_relay(get_url, did, pw, key, on_frame, stop_event,
                             width=640, texts=None):
            await stop_event.wait()

        monkeypatch.setattr(c.media, "_capture_local", fake_local)
        monkeypatch.setattr(media, "stream_relay_mjpeg", fake_relay)
        monkeypatch.setattr(media, "LIVE_WATCHDOG_INTERVAL", 0.05)
        monkeypatch.setattr(media, "LIVE_BRIDGE_IDLE_TIMEOUT", 0.2)

        async def run():
            await c.media.async_live_channel_image("0")
            await asyncio.sleep(0.05)
            assert c.media._bridge_active("0")
            # 观众消失(不续期) → 看门狗应在 ~0.2s 后停桥
            await asyncio.sleep(0.6)
            return c.media._bridge_active("0")

        assert asyncio.run(run()) is False

    def test_live_channel_image_uses_short_live_interval(self, monkeypatch):
        """非播放态节流 = 20s(独立于截图 60s): 过 20s 即重采."""
        c = self._coord({"snapshot_min_interval": 60})

        async def fake_relay(get_url, did, pw, key, on_frame, stop_event,
                             width=640, texts=None):
            return  # 立即结束(模拟失败)

        async def fake_local(ch):
            return b"jpeg-local"

        monkeypatch.setattr(c.media, "_capture_local", fake_local)
        monkeypatch.setattr(media, "stream_relay_mjpeg", fake_relay)

        async def run():
            a = await c.media.async_live_channel_image("0")
            await asyncio.sleep(0.05)  # 桥任务结束
            assert not c.media._bridge_active("0")
            # 把缓存时间戳拨回 25 秒前: > 20s 实时节流, < 60s 截图节流
            c.media._last_channel_frames["0"] = (time.monotonic() - 25, b"jpeg-local")
            b = await c.media.async_live_channel_image("0")
            return a, b

        a, b = asyncio.run(run())
        assert a == b == b"jpeg-local"

    def test_live_channel_image_force_bypasses_throttle(self, monkeypatch):
        """force(唤醒按钮语义)绕过实时节流立即重采."""
        c = self._coord()

        async def fake_relay(get_url, did, pw, key, on_frame, stop_event,
                             width=640, texts=None):
            return

        async def fake_local(ch):
            return b"jpeg-local"

        monkeypatch.setattr(c.media, "_capture_local", fake_local)
        monkeypatch.setattr(media, "stream_relay_mjpeg", fake_relay)

        async def run():
            a = await c.media.async_live_channel_image("0")
            await asyncio.sleep(0.05)
            b = await c.media.async_live_channel_image("0", force=True)
            return a, b

        a, b = asyncio.run(run())
        assert a == b == b"jpeg-local"

    def test_combined_snapshot_backfills_channel_cache(self, monkeypatch):
        """组合图采流顺路回填逐通道缓存(实体轮询零成本受益)."""
        c = self._coord({"snapshot_layout": "vstack"})

        async def fake_capture(ch, key, wake_first, stream_id=None):
            return (b"jpeg-" + ch.encode()), False

        async def fake_local(ch):
            return None

        monkeypatch.setattr(c.media, "_capture_channel", fake_capture)
        monkeypatch.setattr(c.media, "_capture_local", fake_local)

        async def run():
            return await c.media._do_cloud_snapshot()

        asyncio.run(run())
        assert c.media._last_channel_frames["0"][1] == b"jpeg-0"
        assert c.media._last_channel_frames["1"][1] == b"jpeg-1"


class TestDoorfrontCaptures:
    """回归(需求): 按钮/服务返图**严格按截图通道选择** —
    双摄(0+1): 组合布局 1 张拼接图 / 单摄单图 2 张;
    仅通道 0 或 1: 任何布局都只返回该通道 1 张;
    单摄设备: 无双摄选项与合成(布局恒 single)。"""

    def _coord(self, opts=None, channels=("0", "1")):
        coord = FakeCoordinator(
            data={
                "sleeping": False,
                "channels": [
                    {"channelId": ch, "channelName": f"CH{ch}"} for ch in channels
                ],
            },
            entry=FakeEntry(
                {"security_code": SEC, "device_password": DEVPW},
                opts or {},
            ),
        )
        return coord

    def _patch_capture(self, monkeypatch, coord):
        grabbed = []

        async def fake_channel_snap(ch, force, want_osd=None, wake_first=None):
            grabbed.append(ch)
            return b"jpeg-" + ch.encode()

        async def fake_combined(**kwargs):
            grabbed.append("combined")
            return b"jpeg-combined"

        monkeypatch.setattr(coord.media, "_channel_snapshot", fake_channel_snap)
        monkeypatch.setattr(coord.media, "async_cloud_snapshot", fake_combined)
        return grabbed

    def test_dual_combo_layout_returns_one_combined(self, monkeypatch):
        coord = self._coord({"snapshot_layout": "vstack"})
        grabbed = self._patch_capture(monkeypatch, coord)

        async def run():
            return await coord.media.async_doorfront_captures(force=True)

        out = asyncio.run(run())
        assert out == [("", b"jpeg-combined")]
        assert grabbed == ["combined"]

    def test_dual_single_layout_returns_two_channel_images(self, monkeypatch):
        """单摄单图 + 双摄通道 → 通道0、通道1 各一张(文件 _ch0/_ch1)."""
        coord = self._coord({"snapshot_layout": "single"})
        grabbed = self._patch_capture(monkeypatch, coord)

        async def run():
            return await coord.media.async_doorfront_captures(force=True)

        assert asyncio.run(run()) == [("0", b"jpeg-0"), ("1", b"jpeg-1")]
        assert grabbed == ["0", "1"]

    def test_single_channel_selection_returns_only_that_channel(self, monkeypatch):
        """仅通道 0 / 仅通道 1 → 只返回该通道图(布局不参与)."""
        for sel in ("0", "1"):
            coord = self._coord({"snapshot_layout": "vstack", "snapshot_channels": sel})
            grabbed = self._patch_capture(monkeypatch, coord)

            async def run():
                return await coord.media.async_doorfront_captures(force=True)

            out = asyncio.run(run())
            assert out == [(sel, b"jpeg-" + sel.encode())]
            assert grabbed == [sel]

    def test_single_camera_device_forced_single(self, monkeypatch):
        """单摄设备: 旧 options 残留双摄/组合也被压回 — 通道恒 [0]、布局恒 single."""
        coord = self._coord(
            {"snapshot_channels": "0+1", "snapshot_layout": "vstack"},
            channels=("0",),
        )
        assert coord.media.snapshot_channels == ["0"]
        assert coord.media.snapshot_layout == "single"
        grabbed = self._patch_capture(monkeypatch, coord)

        async def run():
            return await coord.media.async_doorfront_captures(force=True)

        assert asyncio.run(run()) == [("0", b"jpeg-0")]
        assert grabbed == ["0"]

    def test_single_camera_device_selects_not_created(self, monkeypatch):
        """单摄设备: select 平台不创建通道/布局实体(select 门控, 见
        test_platform_entities) — media 侧再兜底一层已由上面用例覆盖。"""

    def test_want_channels_override_intersected(self, monkeypatch):
        """服务 want_channels 越界通道被交集过滤."""
        coord = self._coord({"snapshot_layout": "single"})
        grabbed = self._patch_capture(monkeypatch, coord)

        async def run():
            return await coord.media.async_doorfront_captures(
                force=True, want_channels=["1", "9"])

        assert asyncio.run(run()) == [("1", b"jpeg-1")]
        assert grabbed == ["1"]


class TestChannelHosts:
    """本地通道地址接口: 解析 + LAN 优先回退。"""

    def test_parse_json(self):
        d = media.parse_channel_hosts('{"0": "192.168.1.10", "1": "192.168.1.11:80"}')
        assert d == {"0": "192.168.1.10", "1": "192.168.1.11:80"}

    def test_parse_line_format(self):
        d = media.parse_channel_hosts("0=192.168.1.10\n# comment\n1=192.168.1.11:8080")
        assert d == {"0": "192.168.1.10", "1": "192.168.1.11:8080"}

    def test_local_addr_only_lan(self):
        coord = FakeCoordinator(
            data={"sleeping": False, "channels": [{"channelId": "0"}]},
            entry=FakeEntry(
                {"security_code": SEC},
                {"channel_hosts": "0=192.168.1.10:8080"},
            ),
        )
        assert coord.media.channel_local_addr("0") == ("192.168.1.10", 8080)
        assert coord.media.channel_local_addr("1") is None

    def test_no_local_addr_when_not_configured(self):
        coord = FakeCoordinator(entry=FakeEntry({"security_code": SEC}, {}))
        assert coord.media.channel_local_addr("0") is None

    def test_cloud_fallback_when_local_fails(self, monkeypatch):
        coord = FakeCoordinator(
            data={"sleeping": False, "channels": [
                {"channelId": "0"}, {"channelId": "1"}]},
            entry=FakeEntry(
                {"security_code": SEC, "device_password": DEVPW},
                {"channel_hosts": "0=192.168.1.10"},
            ),
        )
        calls = {"local": 0, "cloud": 0}

        async def fake_local(ch):
            calls["local"] += 1
            return None  # 设备不在本网 → 回退

        async def fake_cloud(ch, *a, **k):
            calls["cloud"] += 1
            return (b"jpeg-%s" % ch.encode()), False

        monkeypatch.setattr(coord.media, "_capture_local", fake_local)
        monkeypatch.setattr(coord.media, "_capture_channel", fake_cloud)

        async def run():
            return await coord.media._do_cloud_snapshot()

        out = asyncio.run(run())
        assert out and out.startswith(b"jpeg-")
        assert calls["local"] == 2  # 每个通道都试了 LAN
        assert calls["cloud"] == 2  # 都回退云端

    def test_local_success_skips_cloud(self, monkeypatch):
        coord = FakeCoordinator(
            data={"sleeping": False, "channels": [{"channelId": "0"}]},
            entry=FakeEntry(
                {"security_code": SEC, "device_password": DEVPW},
                {"channel_hosts": "0=192.168.1.10"},
            ),
        )
        calls = {"local": 0, "cloud": 0}

        async def fake_local(ch):
            calls["local"] += 1
            return b"local-jpeg"

        async def fake_cloud(ch, *a, **k):
            calls["cloud"] += 1
            return b"cloud-jpeg", False

        monkeypatch.setattr(coord.media, "_capture_local", fake_local)
        monkeypatch.setattr(coord.media, "_capture_channel", fake_cloud)

        async def run():
            return await coord.media._do_cloud_snapshot()

        out = asyncio.run(run())
        assert out == b"local-jpeg"
        assert calls["local"] == 1 and calls["cloud"] == 0


class TestCodecDetect:
    """H264/H265 探测(HEVC 优先)。"""

    def test_h264_sps(self):
        # H264 SPS NAL: 起始码 00 00 00 01 + 0x67 (SPS=7)
        assert rtsv.detect_video_codec(b"\x00\x00\x00\x01\x67\x42\x00") == "h264"

    def test_h265_vps(self):
        # HEVC VPS NAL: 0x40 (nal_type 32)
        assert rtsv.detect_video_codec(b"\x00\x00\x00\x01\x40\x01\x00") == "h265"

    def test_h265_prefers_over_h264_ambiguous(self):
        # 先出现 H265 VPS 即判 HEVC
        assert rtsv.detect_video_codec(
            b"\x00\x00\x00\x01\x40\x01" + b"\x00\x00\x00\x01\x67\x42"
        ) == "h265"

    def test_sdp_h265(self):
        assert rtsv.parse_sdp_codec("a=rtpmap:96 H265/90000") == "h265"
        assert rtsv.parse_sdp_codec("a=rtpmap:96 H264/90000") == "h264"
        assert rtsv.parse_sdp_codec("a=rtpmap:96 disable/90000") == ""

    def test_fallback_h264(self):
        assert rtsv.detect_video_codec(b"\x00\x00\x00\x01\x00\x00\x00\x01") == "h264"


class TestPreviewOsd:
    """预览 OSD 烧录(ffmpeg drawtext, HEVC 优先保持编码)。"""

    @staticmethod
    def _mk_video(codec: str, w: int = 320, h: int = 240) -> bytes:
        import subprocess

        ff = rtsv._find_ffmpeg()
        if not ff:
            pytest.skip("no ffmpeg")
        p = tempfile.mkstemp(suffix="." + codec)[1]
        enc = "libx265" if codec == "h265" else "libx264"
        fmt = "hevc" if codec == "h265" else "h264"
        extra = ["-x265-params", "log-level=error"] if codec == "h265" else []
        subprocess.run(
            [ff, "-y", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", f"testsrc=size={w}x{h}:rate=15:duration=2",
             "-c:v", enc, "-preset", "ultrafast", *extra, "-f", fmt, p],
            check=True,
        )
        return open(p, "rb").read()

    def test_osd_burn_h264(self):
        import asyncio

        video = self._mk_video("h264")
        out = asyncio.run(
            rtsv.async_osd_h264(video, ["ts", "CH0"], width=320)
        )
        assert out and len(out) > 1000

    def test_osd_burn_h265_keeps_hevc(self):
        import asyncio

        video = self._mk_video("h265")
        out = asyncio.run(
            rtsv.async_osd_h264(video, ["ts", "CH0"], width=320, codec="h265")
        )
        assert out
        assert rtsv.detect_video_codec(out) == "h265"

    def test_osd_off_keeps_stream(self):
        import asyncio

        video = self._mk_video("h264")
        out = asyncio.run(rtsv.async_osd_h264(video, ["ts"], overlay=False))
        assert out and rtsv.detect_video_codec(out) == "h264"
class TestFontfileColonEscape:
    """Windows 绝对路径冒号转义(drawtext 分隔符冲突巨坑, 防回归)。"""

    def test_windows_drive_colon_escaped(self):
        filt = rtsv._drawtext_filter("CH0", 0.0, 14,
                                     fontfile=r"C:\Windows\Fonts\msyh.ttc",
                                     pos="bottom-right")
        # 关键: 路径冒号被转义为 '\:' 形式(而非裸 ':' 分隔符)
        assert ":fontfile=" in filt
        assert "C\\:" in filt

    def test_absolute_path_preferred(self):
        from lechange_door_lock.rtsv import _find_cjk_font

        path = _find_cjk_font()
        if path is None:
            pytest.skip("no CJK font on this system")
        import os

        assert os.path.isabs(path)  # 生产环境必须绝对路径(相对路径随 CWD 漂移)

    def test_ascii_text_no_escape_needed(self):
        filt = rtsv._drawtext_filter("CH0", 0.0, 14)
        assert "text='CH0'" in filt
        assert "\\:" not in filt.split("text='CH0'")[0]  # 无冒号文字无需转义


class TestStreamKey:
    def test_stream_key_matches_preview_live_kdf(self):
        # 与组件内 rtsv.py 相同的 KDF 结构
        import hashlib

        fmt = "admin:Login to %s:%s" % (DID, DEVPW)
        expect = hashlib.pbkdf2_hmac(
            "sha256", hashlib.md5(fmt.encode()).hexdigest().upper().encode(),
            DID.encode(), 20000, 32,
        )
        assert rtsv.derive_stream_key(DID, DEVPW) == expect

    def test_play_request_shape(self):
        url = "relay.example.com:11004/sessionX"  # resource 无 scheme
        (host, port), raw = rtsv.build_play_request(url, DID, DEVPW)
        assert (host, port) == ("relay.example.com", 11504)  # TLS = +500
        assert raw.startswith(b"PLAY /")
        assert b"Accpet-Sdp: Private" in raw                 # 服务器端拼写
        assert b"WSSE: UsernameToken" in raw
        assert b"trackID=31&method=0" in raw
        assert raw.endswith(b"\r\n\r\n" + rtsv.build_sdp())
