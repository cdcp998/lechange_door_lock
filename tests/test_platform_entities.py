"""平台实体构造冒烟测试: 任何平台 setup 列表中的实体都必须能被构造.

回归背景: sensor 平台 6 个实体类缺 __init__(未传 translation_key),
async_setup_entry 直接 TypeError → 整个 sensor 平台搭建失败,
所有传感器(电量/门状态/电量模式/WiFi/开门记录/临时密码列表)从 HA 消失。
本测试实例化每个平台 setup 列表中的全部实体, 构造签名漂移立即红。
"""

from __future__ import annotations

import sys
import time
import types
from unittest.mock import AsyncMock, MagicMock

# 沿用本文件族的最小 HA 桩(conftest 只注册了包路径, 不含 HA 模块)
from test_config_flow_device_step import _install_ha_stubs  # noqa: E402

_install_ha_stubs()

# 实体平台桩(sensor/switch/binary_sensor/button/camera 均 import)
helpers = sys.modules["homeassistant.helpers"]
if not hasattr(helpers, "entity_platform"):
    ep = types.ModuleType("homeassistant.helpers.entity_platform")
    ep.AddEntitiesCallback = object
    helpers.entity_platform = ep
    sys.modules["homeassistant.helpers.entity_platform"] = ep
const = types.ModuleType("homeassistant.const")
if not hasattr(const, "PERCENTAGE"):
    const.PERCENTAGE = "%"
    sys.modules["homeassistant.const"] = const
    setattr(sys.modules["homeassistant"], "const", const)

# CoordinatorEntity 桩(entity.py 基类依赖)
if "homeassistant.helpers.update_coordinator" not in sys.modules:
    uc = types.ModuleType("homeassistant.helpers.update_coordinator")


    class _CoordinatorEntity:
        def __init__(self, coordinator):
            self.coordinator = coordinator

        @property
        def available(self):
            return self.coordinator.last_update_success


    uc.CoordinatorEntity = _CoordinatorEntity
    sys.modules["homeassistant.helpers.update_coordinator"] = uc
    helpers.update_coordinator = uc

import pytest  # noqa: E402

# ---------------------------------------------------------------- HA 组件桩
_already = "homeassistant.components.sensor" in sys.modules
if not _already:
    _sensor_mod = types.ModuleType("homeassistant.components.sensor")


    class _SensorDeviceClass:
        BATTERY = "battery"
        ENUM = "enum"


    class _SensorEntity:
        pass


    _sensor_mod.SensorDeviceClass = _SensorDeviceClass
    _sensor_mod.SensorEntity = _SensorEntity
    sys.modules["homeassistant.components.sensor"] = _sensor_mod
    ha = sys.modules["homeassistant"]
    ha.components = getattr(ha, "components", types.SimpleNamespace())
    ha.components.sensor = _sensor_mod

if "homeassistant.components.binary_sensor" not in sys.modules:
    _bs_mod = types.ModuleType("homeassistant.components.binary_sensor")


    class _BSDeviceClass:
        CONNECTIVITY = "connectivity"
        TAMPER = "tamper"
        LOCK = "lock"
        BATTERY = "battery"
        BATTERY_CHARGING = "battery_charging"
        DOOR = "door"
        WINDOW = "window"
        OPENING = "opening"
        MOTION = "motion"


    class _BinarySensorEntity:
        pass


    _bs_mod.BinarySensorDeviceClass = _BSDeviceClass
    _bs_mod.BinarySensorEntity = _BinarySensorEntity
    sys.modules["homeassistant.components.binary_sensor"] = _bs_mod
    ha = sys.modules["homeassistant"]
    ha.components = getattr(ha, "components", types.SimpleNamespace())
    ha.components.binary_sensor = _bs_mod

if "homeassistant.components.switch" not in sys.modules:
    _sw_mod = types.ModuleType("homeassistant.components.switch")


    class _SwitchEntity:
        pass


    _sw_mod.SwitchEntity = _SwitchEntity
    sys.modules["homeassistant.components.switch"] = _sw_mod
    ha = sys.modules["homeassistant"]
    ha.components = getattr(ha, "components", types.SimpleNamespace())
    ha.components.switch = _sw_mod

if "homeassistant.components.button" not in sys.modules:
    _btn_mod = types.ModuleType("homeassistant.components.button")


    class _ButtonEntity:
        pass


    _btn_mod.ButtonEntity = _ButtonEntity
    sys.modules["homeassistant.components.button"] = _btn_mod
    ha = sys.modules["homeassistant"]
    ha.components = getattr(ha, "components", types.SimpleNamespace())
    ha.components.button = _btn_mod

if "homeassistant.components.select" not in sys.modules:
    _sel_mod = types.ModuleType("homeassistant.components.select")


    class _SelectEntity:
        pass


    _sel_mod.SelectEntity = _SelectEntity
    sys.modules["homeassistant.components.select"] = _sel_mod
    ha = sys.modules["homeassistant"]
    ha.components = getattr(ha, "components", types.SimpleNamespace())
    ha.components.select = _sel_mod

if "homeassistant.components.text" not in sys.modules:
    _txt_mod = types.ModuleType("homeassistant.components.text")


    class _TextEntity:
        @property
        def native_value(self):
            # 真实 HA TextEntity.native_value 即返回 _attr_native_value
            return getattr(self, "_attr_native_value", None)


    _txt_mod.TextEntity = _TextEntity
    sys.modules["homeassistant.components.text"] = _txt_mod
    ha = sys.modules["homeassistant"]
    ha.components = getattr(ha, "components", types.SimpleNamespace())
    ha.components.text = _txt_mod

_const_mod = sys.modules.get("homeassistant.const")
if _const_mod is not None and not hasattr(_const_mod, "EntityCategory"):
    _const_mod.EntityCategory = types.SimpleNamespace(CONFIG="config", DIAGNOSTIC="diagnostic")

if "homeassistant.components.camera" not in sys.modules:
    _cam_mod = types.ModuleType("homeassistant.components.camera")


    class _CameraEntityFeature(int):
        STREAM = 1


    class _Camera:
        def __init__(self):
            pass


    _cam_mod.CameraEntityFeature = _CameraEntityFeature
    _cam_mod.Camera = _Camera
    sys.modules["homeassistant.components.camera"] = _cam_mod
    ha = sys.modules["homeassistant"]
    ha.components = getattr(ha, "components", types.SimpleNamespace())
    ha.components.camera = _cam_mod

from lechange_door_lock import (  # noqa: E402
    binary_sensor,
    button,
    camera,
    select as select_mod,
    sensor,
    switch,
)


def _fake_coordinator() -> MagicMock:
    c = MagicMock()
    c.data = {
        "channels": [{"channelId": "0", "channelName": "猫眼"}],
        "props": {},
    }
    c.entry.data = {"device_id": "DEV1"}
    c.language = ""  # 实例语言(空 → i18n 回退 zh-Hans)
    return c


def test_sensor_platform_entities_constructible():
    """sensor 平台 setup 列表中的每个实体都必须能构造(translation_key 完整)."""
    coord = _fake_coordinator()
    entities = [
        sensor.LeChangeBatterySensor(coord, "DEV1", "battery_lock"),
        sensor.LeChangeBatterySensor(coord, "DEV1", "battery_camera"),
        sensor.LeChangeDoorStateSensor(coord, "DEV1"),
        sensor.LeChangePowerModeSensor(coord, "DEV1"),
        sensor.LeChangeWorkModeSensor(coord, "DEV1"),
        sensor.LeChangeWifiSignalSensor(coord, "DEV1"),
        sensor.LeChangeLastOpenSensor(coord, "DEV1"),
        sensor.LeChangeLatestOpenDoorTimeSensor(coord, "DEV1"),
        sensor.LeChangeLatestOpenDoorMethodSensor(coord, "DEV1"),
        sensor.LeChangeSnapkeyCountSensor(coord, "DEV1"),
        sensor.LeChangeLatestAlarmSensor(coord, "DEV1"),
    ]
    for e in entities:
        assert getattr(e, "_attr_translation_key", None), type(e).__name__
        assert e._attr_unique_id == f"DEV1_{e._attr_translation_key}"


def test_other_platform_entities_constructible():
    """binary_sensor/switch/button/camera 平台实体构造冒烟."""
    coord = _fake_coordinator()
    # binary_sensor(含通道实体)
    bs = [
        binary_sensor.LeChangeOnlineSensor(coord, "DEV1"),
        binary_sensor.LeChangeSleepingSensor(coord, "DEV1"),
        binary_sensor.LeChangeTamperSensor(coord, "DEV1"),
        binary_sensor.LeChangeChildLockSensor(coord, "DEV1"),
        binary_sensor.LeChangeChannelOnlineSensor(coord, "DEV1", "0"),
    ]
    # switch/button
    sw = [switch.LeChangeChildLockSwitch(coord, "DEV1")]
    btn = [
        button.LeChangeOpenDoorButton(coord, "DEV1"),
        button.LeChangeSnapshotDoorButton(coord, "DEV1"),
        button.LeChangeGenerateSnapkeyButton(coord, "DEV1"),
        button.LeChangeRefreshSnapkeyListButton(coord, "DEV1"),
        button.LeChangeWakeUpButton(coord, "DEV1"),
    ]
    # select(工作模式 + 截图通道/布局)
    sel = [
        select_mod.LeChangeWorkModeSelect(coord, "DEV1"),
        select_mod.LeChangeSnapshotChannelSelect(coord, "DEV1"),
        select_mod.LeChangeSnapshotLayoutSelect(coord, "DEV1"),
    ]
    # camera
    cam = camera.LeChangeCameraEntity(coord, "DEV1", "0")
    for e in [*bs, *sw, *btn, *sel]:
        assert e._attr_unique_id and e._attr_translation_key, type(e).__name__
    assert cam._attr_unique_id == "DEV1_camera_0"


@pytest.mark.asyncio
async def test_camera_entity_live_stream_capture_path():
    """回归(实体=实时取流抽帧): async_camera_image 走 async_live_channel_image,
    不再走门外截图链路(async_cloud_snapshot); 自动取图关 → 只回缓存."""
    from unittest.mock import AsyncMock

    # 1) 自动取图开 → 实时取流抽帧(实体自己的通道)
    coord = _fake_coordinator()
    coord.entry.options = {"camera_auto_image": True}
    coord.media = MagicMock()
    coord.media.async_live_channel_image = AsyncMock(return_value=b"live-frame")
    cam = camera.LeChangeCameraEntity(coord, "DEV1", "1")
    img = await cam.async_camera_image()
    assert img == b"live-frame"
    coord.media.async_live_channel_image.assert_awaited_once_with("1")

    # 2) 自动取图关 → 仅返回缓存帧, 绝不采流
    coord2 = _fake_coordinator()
    coord2.entry.options = {"camera_auto_image": False}
    coord2.media = MagicMock()
    coord2.media._last_channel_frames = {"1": (time.time(), b"cached-frame")}
    coord2.media.async_live_channel_image = AsyncMock()
    cam2 = camera.LeChangeCameraEntity(coord2, "DEV1", "1")
    img2 = await cam2.async_camera_image()
    assert img2 == b"cached-frame"
    coord2.media.async_live_channel_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_snapshot_button_press_feedback_picture_and_attrs(tmp_path):
    """回归: 截图直接反馈到按钮 — entity_picture 指向 /local/ 最新截图,
    attributes 提供 URL, www 目录落盘; 多张时 picture=最后一张."""
    coord = _fake_coordinator()
    coord.entry.options = {}
    coord.media.async_doorfront_captures = AsyncMock(
        return_value=[("0", b"jpeg-bytes-0"), ("1", b"jpeg-bytes-1")]
    )
    hass = MagicMock()
    hass.config.path = lambda *parts: str(tmp_path.joinpath(*parts))

    async def _exec(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    hass.async_add_executor_job = _exec

    def _update_entry(entry, options=None, **_kw):
        coord.entry.options = options or {}

    hass.config_entries.async_update_entry = MagicMock(side_effect=_update_entry)
    coord.hass = hass

    btn = button.LeChangeSnapshotDoorButton(coord, "DEV1")
    btn.hass = hass
    btn.async_write_ha_state = MagicMock()

    await btn.async_press()

    # ★ entity_picture 指向 /local/ 最新截图(HA 直接显示图片的标准方法)
    assert btn._attr_entity_picture and btn._attr_entity_picture.startswith(
        "/local/lechange_door_lock/DEV1/"
    )
    assert "_ch1_" in btn._attr_entity_picture  # 多张 → 最后一张(带 _ch1)
    # www 目录两张文件都落盘(单摄单图双通道各一张)
    written = sorted(p.name for p in tmp_path.rglob("*.jpg"))
    assert len(written) == 2
    assert all("_ch0" in n or "_ch1" in n for n in written)
    # attributes 提供 URL
    attrs = btn.extra_state_attributes
    assert attrs["last_snapshot_url"] == btn._attr_entity_picture
    assert len(attrs["last_snapshot_urls"]) == 2
    assert btn._attr_entity_picture in attrs["last_snapshot_urls"]
    # 事件带 urls
    evt = hass.bus.async_fire.call_args
    assert evt.args[1]["count"] == 2 and len(evt.args[1]["urls"]) == 2


@pytest.mark.asyncio
async def test_snapshot_button_restores_picture_after_restart():
    """重启恢复: entity_picture 从持久化 options.last_snapshot_url 回填."""
    coord = _fake_coordinator()
    coord.entry.options = {"last_snapshot_url": "/local/lechange_door_lock/DEV1/x.jpg"}
    btn = button.LeChangeSnapshotDoorButton(coord, "DEV1")
    assert btn._attr_entity_picture == "/local/lechange_door_lock/DEV1/x.jpg"


@pytest.mark.asyncio
async def test_wake_up_button_triggers_live_capture_all_channels():
    """回归: 唤醒按钮 → 设备在线后触发所有通道实时捕获(force), 帧回填缓存;
    仍休眠 → 不采流."""
    from unittest.mock import AsyncMock

    # 1) 唤醒成功 → 双通道都实时捕获
    coord = _fake_coordinator()
    coord.data["channels"] = [
        {"channelId": "0", "channelName": "猫眼"},
        {"channelId": "1", "channelName": "辅摄"},
    ]
    coord.ensure_awake = AsyncMock(return_value=True)
    coord.media.available_channels = MagicMock(return_value=["0", "1"])
    coord.media.async_live_channel_image = AsyncMock(
        side_effect=lambda ch, force=False: b"frame-" + ch.encode()
    )
    coord.hass = MagicMock()
    btn = button.LeChangeWakeUpButton(coord, "DEV1")
    btn.hass = coord.hass
    await btn.async_press()
    assert coord.media.async_live_channel_image.await_count == 2
    # force=True 绕过节流(按钮语义即时抓拍)
    assert all(
        call.kwargs.get("force") is True
        for call in coord.media.async_live_channel_image.await_args_list
    )
    fired = [c.args[1] for c in coord.hass.bus.async_fire.call_args_list]
    assert any(f.get("type") == "wake_up" and f.get("captured_channels") == ["0", "1"]
               for f in fired)

    # 2) 仍休眠 → 不触发采流
    coord2 = _fake_coordinator()
    coord2.ensure_awake = AsyncMock(return_value=False)
    coord2.media = MagicMock()
    coord2.media.async_live_channel_image = AsyncMock()
    coord2.hass = MagicMock()
    btn2 = button.LeChangeWakeUpButton(coord2, "DEV1")
    btn2.hass = coord2.hass
    await btn2.async_press()
    coord2.media.async_live_channel_image.assert_not_awaited()


def test_camera_auto_image_default_on():
    """回归: 打开摄像头即自动唤醒拉流 — camera_auto_image 默认开."""
    from lechange_door_lock.const import DEFAULT_CAMERA_AUTO_IMAGE

    assert DEFAULT_CAMERA_AUTO_IMAGE is True


@pytest.mark.asyncio
async def test_select_setup_gates_snapshot_selects_by_channel_count():
    """回归: 单摄设备(1 通道)不创建截图通道/布局 select(无双摄/合成)."""
    coord = _fake_coordinator()  # channels: 只有通道 0
    coord.media.available_channels.return_value = ["0"]

    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "E1"
    entry.data = {"device_id": "DEV1"}
    hass.data = {"lechange_door_lock": {"E1": coord}}
    added = []
    await select_mod.async_setup_entry(hass, entry, added.extend)
    keys = [e._attr_translation_key for e in added]
    assert "work_mode" in keys
    assert "snapshot_channels" not in keys  # ★ 单摄: 无通道选择
    assert "snapshot_layout" not in keys    # ★ 单摄: 无布局/合成


@pytest.mark.asyncio
async def test_select_setup_keeps_snapshot_selects_for_dual_camera():
    """双摄设备(2 通道)仍创建截图通道/布局 select."""
    coord = _fake_coordinator()
    coord.data["channels"] = [
        {"channelId": "0", "channelName": "猫眼"},
        {"channelId": "1", "channelName": "辅摄"},
    ]
    coord.media.available_channels.return_value = ["0", "1"]

    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "E1"
    entry.data = {"device_id": "DEV1"}
    hass.data = {"lechange_door_lock": {"E1": coord}}
    added = []
    await select_mod.async_setup_entry(hass, entry, added.extend)
    keys = [e._attr_translation_key for e in added]
    assert "snapshot_channels" in keys and "snapshot_layout" in keys


def _ensure_entity_category_stub():
    """运行期兜底: 其他文件的桩可能覆盖 homeassistant.const(无 EntityCategory).

    text.py 引用 EntityCategory.CONFIG/DIAGNOSTIC —— 桩缺符号时补齐,
    保证 text 平台模块在任意测试执行顺序下均可导入。
    """
    const_mod = sys.modules.get("homeassistant.const")
    if const_mod is not None and not hasattr(const_mod, "EntityCategory"):
        const_mod.EntityCategory = types.SimpleNamespace(
            CONFIG="config", DIAGNOSTIC="diagnostic"
        )


def test_text_platform_entities_constructible():
    """text 平台(临时密码名称配置实体)构造冒烟."""
    _ensure_entity_category_stub()
    from lechange_door_lock import text as text_mod

    coord = _fake_coordinator()
    name_e = text_mod.LeChangeSnapkeyNameText(coord, "DEV1")
    assert name_e._attr_translation_key == "snapkey_name"
    assert name_e._attr_unique_id == "DEV1_snapkey_name"


@pytest.mark.asyncio
async def test_sensor_setup_entry_end_to_end():
    """整平台 setup 冒烟: async_setup_entry 不再 TypeError."""
    import lechange_door_lock.sensor as sensor_mod

    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "E1"
    entry.data = {"device_id": "DEV1"}
    hass.data = {"lechange_door_lock": {"E1": _fake_coordinator()}}
    added = []
    await sensor_mod.async_setup_entry(hass, entry, added.extend)
    keys = [e._attr_translation_key for e in added]
    # 关键实体一个不能少
    for expect in (
        "battery_lock", "door_state", "power_mode", "work_mode", "wifi_signal",
        "last_open", "latest_open_door_time", "latest_open_door_method",
        "snapkey_count", "latest_alarm",
    ):
        assert expect in keys, f"missing sensor entity: {expect}"


@pytest.mark.asyncio
async def test_work_mode_sensor_and_select():
    """工作模式: sensor 读 props.powerMode → 选项键; select 写 → 接口调用."""
    from unittest.mock import AsyncMock

    coord = _fake_coordinator()
    coord.device_id = "DEV1"
    coord.product_id = "PROD1"
    coord.data["props"]["powerMode"] = 2

    sensor_entity = sensor.LeChangeWorkModeSensor(coord, "DEV1")
    assert sensor_entity.native_value == "power_saving"
    assert list(sensor_entity._attr_options) == [
        "auto", "normal", "power_saving", "super_power_saving",
    ]

    sel = select_mod.LeChangeWorkModeSelect(coord, "DEV1")
    assert sel.current_option == "power_saving"
    assert list(sel._attr_options) == [
        "auto", "normal", "power_saving", "super_power_saving",
    ]

    coord.api.async_set_work_mode = AsyncMock(return_value={})
    coord.async_request_refresh = AsyncMock()
    await sel.async_select_option("super_power_saving")
    coord.api.async_set_work_mode.assert_awaited_once_with("DEV1", "PROD1", 3)
    coord.async_request_refresh.assert_awaited_once()

    # 非法选项 → 拒绝且不触发接口
    coord.api.async_set_work_mode.reset_mock()
    await sel.async_select_option("turbo")
    coord.api.async_set_work_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_work_mode_unsupported_shows_unavailable():
    """设备模型无 powerMode → sensor/select 均无值(unavailable 语义)."""
    coord = _fake_coordinator()
    coord.data["props"] = {"child_lock": True}  # 无 powerMode
    sensor_entity = sensor.LeChangeWorkModeSensor(coord, "DEV1")
    assert sensor_entity.native_value is None
    sel = select_mod.LeChangeWorkModeSelect(coord, "DEV1")
    assert sel.current_option is None


def test_latest_alarm_sensor_readable_lines():
    """最新告警: alarms 属性输出结构化条目(最新在最上), 不外露原始 dict."""
    coord = _fake_coordinator()
    coord.data["alarms"] = [
        {"refId": 328800, "labelType": "accessAlarm", "pTimestamp": "1788566400",
         "time": "20260905T080000", "title": "有人出门了"},
        {"refId": 339600, "labelType": "accessAlarm", "pTimestamp": "1788567816",
         "time": "20260905T082336", "title": "伟使用指纹开门了"},
    ]
    coord.data["latest_alarm"] = coord.data["alarms"][-1]

    entity = sensor.LeChangeLatestAlarmSensor(coord, "DEV1")
    # native_value: 最新一条(行为 · 标题, 不含时间)
    assert entity.native_value == "开门/出门事件 · 伟使用指纹开门了"
    attrs = entity.extra_state_attributes
    assert attrs["alarm_count"] == 2
    entries = attrs["alarms"]
    # 结构化条目(dict 列表): more-info 逐块渲染, 永不截断
    assert entries[0] == {
        "行为": "开门/出门事件", "标题": "伟使用指纹开门了",
        "时间": "2026-09-05 08:23:36",
    }
    assert entries[1] == {
        "行为": "开门/出门事件", "标题": "有人出门了",
        "时间": "2026-09-05 08:00:00",
    }
    # 原始字段(refId/pTimestamp/alarmId)不再外露
    joined = str(entries)
    assert "refId" not in joined and "pTimestamp" not in joined


def test_snapkey_sensor_dict_list_attributes():
    """临时密码: 单属性 snapkeys = 字典列表(与 alarms 同形).

    more-info 对 dict 列表逐块渲染小表, 每条独立、永不截断; 字符串
    列表/嵌套 dict 会被拼成单行一段(不分行、截断, 界面实测)。
    """
    coord = _fake_coordinator()
    coord.snapkey_list = [
        {"name": "Home Assistant", "tempKey": "89561560",
         "createTime": "1788556812", "state": 0, "number": -1,
         "effectTimes": "1",
         "expiredTime": "1893456000"},   # 2030-01-01 08:00 UTC+8(远期, 不受时钟影响)
        {"name": "Home Assistant", "tempKey": "46753218",
         "createTime": "1788550539", "state": 1, "number": 3,
         "effectTimes": "1",
         "expiredTime": "1893456000"},
    ]
    coord.last_snapkey_result = None
    entity = sensor.LeChangeSnapkeyCountSensor(coord, "DEV1")
    assert entity.native_value == 2
    attrs = entity.extra_state_attributes
    # 单属性字典列表(createTime 新→旧), 每条一张字段小表
    # ★ 次数读 number(-1=不限), 非 effectTimes(有效天数)
    assert attrs["snapkeys"] == [
        {
            "名称": "Home Assistant", "密码": "89561560",
            "过期时间": "2030-01-01 08:00:00",
            "次数": "无限次", "状态": "未使用",
        },
        {
            "名称": "Home Assistant", "密码": "46753218",
            "过期时间": "2030-01-01 08:00:00",
            "次数": "3 次", "状态": "已使用",
        },
    ]
    assert len(attrs) == 1  # 无多余键
    # 未生成过临时密码 → last_generated 不输出(避免 more-info 显示"未知")


def test_snapkey_sensor_last_generated_only_when_present():
    coord = _fake_coordinator()
    coord.snapkey_list = []
    coord.last_snapkey_result = {"name": "P", "tempKey": "12345678"}
    entity = sensor.LeChangeSnapkeyCountSensor(coord, "DEV1")
    attrs = entity.extra_state_attributes
    assert attrs == {"last_generated": {"name": "P", "tempKey": "12345678"}}


def test_door_setting_entities_constructible():
    """开门设置实体(开关/选择/只读状态)构造冒烟(能力门控前的可构造性)."""
    coord = _fake_coordinator()
    switches = [
        switch.LeChangeDoorSettingSwitch(coord, "DEV1", "sdl_autoLock", "auto_lock"),
        switch.LeChangeDoorSettingSwitch(
            coord, "DEV1", "sdl_doorOpenReSwitch", "door_open_reminder"
        ),
    ]
    selects = [
        select_mod.LeChangeDoorSettingSelect(
            coord, "DEV1", "sdl_autoLockTime", "auto_lock_time",
            {15: "15s", 30: "30s", 45: "45s", 60: "60s", 180: "180s"},
        ),
        select_mod.LeChangeDoorSettingSelect(
            coord, "DEV1", "deviceLockVol", "lock_volume",
            {0: "mute", 1: "low", 2: "lower", 3: "normal", 4: "higher", 5: "high"},
        ),
    ]
    state_sensors = [
        sensor.LeChangeDoorSettingStateSensor(
            coord, "DEV1", "sdl_forceLock", "force_lock_state"
        ),
    ]
    for e in [*switches, *selects, *state_sensors]:
        assert e._attr_unique_id and e._attr_translation_key, type(e).__name__
        assert e._attr_unique_id == f"DEV1_{e._attr_translation_key}"
