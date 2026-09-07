"""Tests for RtsvStreamSession.async_collect 时序语义(无真实网络).

回归(需求: 门外截图取 1 秒图即返回):
- seconds=软目标(至少采这么久);
- early_stop(framer) 成立且采满软目标 → 提前结束(不等满长窗口);
- 条件不成立 → 最多延至 max_seconds 硬顶;
- 无 early_stop → 采满软目标即收(行为与旧版一致)。

另: iter_mjpeg_frames(MJPEG 帧切分, 实时流桥播放用)。
"""

from __future__ import annotations

import asyncio
import time

import pytest

from lechange_door_lock.rtsv import RtsvStreamSession, iter_mjpeg_frames, _live_osd_vf


async def _noop_url() -> str:
    # build_play_request 以 split("/")[0] 取 host:port(无 scheme 形态)
    return "relay.example:11004/test"


class _FakeReader:
    """read() 先吐完预备块, 之后永久阻塞(由采集循环的 wait_for 超时收束)."""

    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def read(self, n=-1):
        if self._chunks:
            return self._chunks.pop(0)
        await asyncio.Event().wait()  # 永久挂起 → 超时路径
        return b""


class _FakeWriter:
    def __init__(self):
        self.written = []
        self.closed = False

    def write(self, data):
        self.written.append(data)

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


_HEADERS = b"HTTP/1.1 200 OK\r\nContent-Type: application/x-rtsv\r\n\r\n"


def _install_fake_socket(monkeypatch, reader, writer):
    async def _fake_open_connection(host, port, ssl=None):
        return reader, writer

    monkeypatch.setattr(asyncio, "open_connection", _fake_open_connection)


@pytest.mark.asyncio
async def test_collect_stops_at_soft_deadline_without_early_stop(monkeypatch):
    """无 early_stop → 采满软目标即收(兼容旧行为), 不得触及硬顶."""
    session = RtsvStreamSession(_noop_url, "DEV", "pw")
    _install_fake_socket(monkeypatch, _FakeReader([_HEADERS]), _FakeWriter())
    t0 = time.monotonic()
    video, codec = await session.async_collect(0.15, None)
    elapsed = time.monotonic() - t0
    assert video == b"" and codec in ("h264", "h265")
    assert 0.12 <= elapsed < 0.42  # 软目标处停止, 远小于硬顶


@pytest.mark.asyncio
async def test_collect_early_stop_false_extends_to_hard_cap(monkeypatch):
    """条件永不成立 → 越过软目标继续采, 直到 max_seconds 硬顶."""
    session = RtsvStreamSession(_noop_url, "DEV", "pw")
    _install_fake_socket(monkeypatch, _FakeReader([_HEADERS]), _FakeWriter())
    t0 = time.monotonic()
    await session.async_collect(
        0.15, None, early_stop=lambda fr: False, max_seconds=0.45
    )
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.42  # 软目标处不收, 硬顶兜底


@pytest.mark.asyncio
async def test_collect_early_stop_true_stops_at_soft(monkeypatch):
    """条件成立 → 采满软目标(至少 1 秒语义)即收, 不等硬顶."""
    session = RtsvStreamSession(_noop_url, "DEV", "pw")
    _install_fake_socket(monkeypatch, _FakeReader([_HEADERS]), _FakeWriter())
    t0 = time.monotonic()
    await session.async_collect(
        0.15, None, early_stop=lambda fr: True, max_seconds=5.0
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.45  # 软目标处即收


@pytest.mark.asyncio
async def test_collect_early_stop_receives_framer(monkeypatch):
    """回调收到的实参是 framer(可读 stats 判断关键帧)."""
    session = RtsvStreamSession(_noop_url, "DEV", "pw")
    _install_fake_socket(monkeypatch, _FakeReader([_HEADERS]), _FakeWriter())
    seen = []

    def _cb(framer):
        seen.append(getattr(framer, "stats", None))
        return True

    await session.async_collect(0.1, None, early_stop=_cb, max_seconds=5.0)
    assert seen and isinstance(seen[0], dict) and "video" in seen[0]


# ---- iter_mjpeg_frames(实时流桥 MJPEG 帧切分) -----------------------------
def _jpeg(payload: bytes) -> bytes:
    """构造最小 JPEG 形态: FF D8 FF ... payload ... FF D9。"""
    return b"\xff\xd8\xff" + payload + b"\xff\xd9"


def test_iter_mjpeg_frames_splits_complete_frames():
    a, b = _jpeg(b"AAA"), _jpeg(b"BBBB")
    frames, rest = iter_mjpeg_frames(a + b)
    assert frames == [a, b]
    assert rest == b""


def test_iter_mjpeg_frames_keeps_partial_tail():
    a = _jpeg(b"AAA")
    partial = b"\xff\xd8\xffhalf-no-eoi"
    frames, rest = iter_mjpeg_frames(a + partial)
    assert frames == [a]
    assert rest == partial  # 半帧留给下次拼接


def test_iter_mjpeg_frames_drops_garbage():
    a = _jpeg(b"XYZ")
    frames, rest = iter_mjpeg_frames(b"garbage-bytes" + a)
    assert frames == [a]
    assert rest == b""  # 起始标记前的垃圾被丢弃


def test_iter_mjpeg_frames_empty_input():
    assert iter_mjpeg_frames(b"") == ([], b"")


# ---- _live_osd_vf(实时流桥播放 OSD 滤镜串) --------------------------------
def test_live_osd_vf_with_texts_burns_timestamp_and_channel_name():
    vf = _live_osd_vf(["猫眼"], width=640)
    # 左上实时墙钟时间戳(localtime 展开, 每帧取当前时间)
    assert "drawtext=text='%{localtime" in vf and "%Y-%m-%d %H.%M.%S}" in vf
    # 右下通道名
    assert "drawtext=text='猫眼'" in vf and "x=w-text_w-12" in vf
    assert vf.startswith("scale='min(640,iw)':-2,")


def test_live_osd_vf_without_texts_is_clean():
    vf = _live_osd_vf(None, width=640)
    assert vf == "scale='min(640,iw)':-2"  # 无 OSD → 仅缩放
    assert "drawtext" not in _live_osd_vf([], width=640)


def test_live_osd_vf_escapes_special_chars_in_label():
    vf = _live_osd_vf(["通道:0"], width=640)
    # 冒号是滤镜选项分隔符 → drawtext 文本内被转义, 不破坏解析
    assert "drawtext=text='通道\\:0'" in vf
