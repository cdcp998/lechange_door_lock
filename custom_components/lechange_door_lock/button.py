"""Button platform for the LeChange door lock."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_DEVICE_ID, DOMAIN, EVENT_PREFIX
from .entity import LeChangeEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
):
    """Set up button entities."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    device_id = entry.data[CONF_DEVICE_ID]
    entities = [
        LeChangeOpenDoorButton(coordinator, device_id),
        LeChangeSnapshotDoorButton(coordinator, device_id),
        LeChangeGenerateSnapkeyButton(coordinator, device_id),
        LeChangeRefreshSnapkeyListButton(coordinator, device_id),
        LeChangeWakeUpButton(coordinator, device_id),
    ]
    async_add_entities(entities)


class _BaseLeChangeButton(LeChangeEntity, ButtonEntity):
    def __init__(self, coordinator, device_id: str, translation_key: str) -> None:
        super().__init__(coordinator, device_id, translation_key)


class LeChangeOpenDoorButton(_BaseLeChangeButton):
    """远程开门 (iot.control.SetService remoteOpenDoor)."""

    def __init__(self, coordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "open_door")

    async def async_press(self) -> None:
        coordinator = self.coordinator
        result = await coordinator.api.async_set_service(
            coordinator.device_id,
            coordinator.product_id,
            "remoteOpenDoor",
            {},
        )
        _LOGGER.info("Remote open door result: %s", result)
        coordinator.hass.bus.async_fire(
            EVENT_PREFIX,
            {"type": "open_door", "device_id": self._device_id, "result": result},
        )
        await coordinator.async_request_refresh()


class LeChangeSnapshotDoorButton(_BaseLeChangeButton):
    """获取门外截图:唤醒/采流 → 存 www/ → **截图直接反馈到按钮上**。

    ★ 反馈方式(HA 能显示图片的标准方法):
      - 按钮实体 `entity_picture` 指向最新截图(/local/... 相对地址) —
        more-info 弹窗、Tile 卡片、Glance 卡片(show_entity_picture)直接
        显示该图片;
      - extra_state_attributes 提供最近截图 URL(单张/多张)供自动化引用;
      - 事件(lechange_door_lock_event type=snapshot)带完整 urls 列表。
    """

    _attr_icon = "mdi:camera"

    def __init__(self, coordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "snapshot_door")
        self._attr_translation_placeholders = {"channel_id": "0"}
        # 重启后恢复最近截图(entity_picture 从持久化 options 回填)
        self._attr_entity_picture: str | None = (
            str((coordinator.entry.options or {}).get("last_snapshot_url", "")) or None
        )
        self._snapshot_urls: list[str] = []

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "last_snapshot_url": str(
                self.coordinator.entry.options.get("last_snapshot_url", "")
            ),
            "last_snapshot_urls": list(self._snapshot_urls),
        }

    async def async_press(self) -> None:
        coordinator = self.coordinator
        # 按布局语义采集(force=按钮语义即时抓拍):
        #   组合布局(左右/上下) → 一张拼接图; 单摄单图 → 每选中通道一张
        captures = await coordinator.media.async_doorfront_captures(force=True)
        if not captures:
            raise HomeAssistantError(
                "获取门外截图失败:云端采流与局域网抓拍均不可用 — "
                "请确认设备在线(休眠设备会被自动唤醒, 可稍后重试);"
                "或在集成选项的「本地通道直连地址」中配置设备局域网 IP"
            )

        def _write(ch: str, image: bytes) -> str:
            # ★ 按条目设备分子目录(与 services._save_www 同规则):
            #   多设备(多条目)时文件互不覆盖, 一目了然归属哪台锁
            # ★ 单摄单图多通道 → 文件名带 _ch{ch} 区分(每通道一张)
            www = Path(coordinator.hass.config.path("www", "lechange_door_lock", self._device_id))
            www.mkdir(parents=True, exist_ok=True)
            suffix = f"_ch{ch}" if ch and len(captures) > 1 else ""
            filename = (
                f"lechange_{self._device_id}{suffix}_"
                f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
            )
            (www / filename).write_bytes(image)
            return f"/local/lechange_door_lock/{self._device_id}/{filename}"

        urls = [
            await coordinator.hass.async_add_executor_job(_write, ch, image)
            for ch, image in captures
        ]
        url = urls[-1]
        # ★ 截图直接反馈到按钮: entity_picture = 最新截图(more-info/卡片
        #   直接显示);多张时属性带完整 urls。
        self._attr_entity_picture = url
        self._snapshot_urls = urls
        # 记录最近一次快照地址(多张时为最后一张)
        if isinstance(coordinator.entry.options, dict):
            coordinator.hass.config_entries.async_update_entry(
                coordinator.entry, options={**coordinator.entry.options, "last_snapshot_url": url}
            )
        coordinator.hass.bus.async_fire(
            EVENT_PREFIX,
            {"type": "snapshot", "device_id": self._device_id, "url": url,
             "urls": urls, "bytes": sum(len(img) for _ch, img in captures),
             "count": len(urls)},
        )
        self.async_write_ha_state()
        _LOGGER.info("Door snapshot saved: %s (%d file(s))", urls, len(urls))


class LeChangeGenerateSnapkeyButton(_BaseLeChangeButton):
    """按实体化配置(名称/次数/天数)生成临时密码.

    两步式优先(App 同链路): SetService CreateDeviceSnapkey 服务端签发
    key/keyID(设备知晓 → state 0→1 认可, 激活时不再被清理) → 消息域
    SmartLockSecretAdd 固化登记; 设备离线回落客户端自产(state=0 草稿,
    mode 字段区分)。
    """

    def __init__(self, coordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "generate_snapkey")

    @property
    def extra_state_attributes(self) -> dict:
        result = self.coordinator.last_snapkey_result or {}
        attrs = {}
        if result.get("name"):
            attrs["last_generated_name"] = result["name"]
        if result.get("key"):
            attrs["last_generated_password"] = result["key"]
        return attrs

    async def async_press(self) -> None:
        coordinator = self.coordinator
        # 两步式优先(服务端签发), 离线回落客户端自产 — coordinator 内分流
        result = await coordinator.async_create_snapkey_cloud()
        coordinator.set_snapkey_result(result)
        coordinator.hass.bus.async_fire(
            EVENT_PREFIX,
            {"type": "snapkey_created", "device_id": self._device_id, "result": result},
        )
        self.async_write_ha_state()  # 立即刷新按钮的 last_generated_* 属性
        await coordinator.async_request_refresh()
        _LOGGER.info("Temporary password generated for %s", self._device_id)


class LeChangeRefreshSnapkeyListButton(_BaseLeChangeButton):
    """按需拉取当前临时密码分组列表(消息域,设备休眠可用)."""

    def __init__(self, coordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "refresh_snapkey_list")

    async def async_press(self) -> None:
        coordinator = self.coordinator
        result = await coordinator.api.async_smart_lock_secret_list(
            coordinator.device_id, coordinator.product_id, types=3
        )
        # ★ secrets[] 才是临时密码(secretGroups[] 是 80 个固定分组槽位)
        groups = result.get("secrets") if isinstance(result, dict) else None
        if groups is None:
            raise HomeAssistantError("Get temporary password list failed")
        coordinator.set_snapkey_list(groups)
        coordinator.hass.bus.async_fire(
            EVENT_PREFIX,
            {"type": "snapkey_list", "device_id": self._device_id, "result": result},
        )
        await coordinator.async_request_refresh()
        _LOGGER.info("Temporary password list refreshed for %s", self._device_id)


class LeChangeWakeUpButton(_BaseLeChangeButton):
    """唤醒设备(电池锁休眠后手动唤醒) → **触发摄像头实时捕获**。

    用途: 开门设置等改值写在设备休眠时会被拒(19999, 见
    开门设置API提取与测试.md §3.3)—— 先点此按钮唤醒(~5s 上线,
    GetRealTransferStreamUrl 请求自带唤醒语义), 再操作开关/选择。
    属性写入路径也内置了"失败→唤醒→重试一次", 此按钮是手动兜底。

    ★ 唤醒成功后立即触发**所有摄像头通道实时捕获**(用户要求):
      按通道逐一实时取流抽帧(force 绕过节流), 帧回填各 camera 实体
      缓存 → 打开 channel_X_camera 即有画面/实体轮询直接取到。
    """

    _attr_icon = "mdi:power-sleep"

    def __init__(self, coordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id, "wake_up")

    async def async_press(self) -> None:
        coordinator = self.coordinator
        awake = await coordinator.ensure_awake(max_wait=15.0)
        captured: list[str] = []
        if awake:
            # ★ 触发实时捕获: 每通道拉一帧回填实体缓存(force 绕过节流)
            for ch in coordinator.media.available_channels():
                try:
                    frame = await coordinator.media.async_live_channel_image(
                        ch, force=True
                    )
                except Exception as err:  # noqa: BLE001 — 单通道失败不拖垮其余
                    _LOGGER.debug("通道%s 实时捕获失败: %s", ch, err)
                    frame = None
                if frame:
                    captured.append(ch)
                    # 通知对应 camera 实体立即刷新状态(卡片即时显示新帧)
                    coordinator.hass.bus.async_fire(
                        EVENT_PREFIX,
                        {"type": "camera_frame_ready", "device_id": self._device_id,
                         "channel_id": ch, "bytes": len(frame)},
                    )
        coordinator.hass.bus.async_fire(
            EVENT_PREFIX,
            {"type": "wake_up", "device_id": self._device_id, "awake": awake,
             "captured_channels": captured},
        )
        _LOGGER.info(
            "Wake-up button pressed for %s: device %s, live capture: %s",
            self._device_id, "online" if awake else "still sleeping",
            captured or "none",
        )
