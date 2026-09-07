"""Service handlers for the LeChange door lock integration.

Includes 对话 (doorbell call answer/refuse/hangup + voice replies) and
temporary password (snapkey) management on the client-side cloud API.
"""

from __future__ import annotations

import logging
import os

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .const import (
    CONF_DEVICE_PASSWORD,
    CONF_SECURITY_CODE,
    DOMAIN,
    EVENT_PREFIX,
    SERVICE_CALL_ANSWER,
    SERVICE_CALL_HANGUP,
    SERVICE_CALL_REFUSE,
    SERVICE_CALL_SERVICE,
    SERVICE_DOORFRONT_SNAPSHOT,
    SERVICE_ALARM_IMAGE,
    SERVICE_RECORD_PREVIEW,
    SERVICE_DUMP_DIAGNOSTICS,
    SERVICE_SET_CREDENTIALS,
    SERVICE_GENERATE_SNAPKEY,
    SERVICE_DELETE_SNAPKEY,
    SERVICE_GET_OPEN_DOOR_RECORD,
    SERVICE_GET_SNAPKEY_LIST,
    SERVICE_GET_VOICE_REPLY,
    SERVICE_OPEN_DOOR_REMOTE,
    SERVICE_RELOAD_DATA,
    SERVICE_SEND_SMS_CODE,
    SERVICE_AUTHORIZE_TERMINAL,
    SERVICE_SET_PROPERTIES,
    SERVICE_SET_VOICE_REPLY,
    SERVICE_WAKE_UP_DEVICE,
)
from .coordinator import LeChangeDataUpdateCoordinator
from .imou_client import ImouAPIError

_LOGGER = logging.getLogger(__name__)

DEVICE_ID_SCHEMA = vol.Schema({vol.Required("device_id"): cv.string})
SET_CREDENTIALS_SCHEMA = vol.Schema({
    vol.Required("device_id"): cv.string,
    vol.Optional(CONF_SECURITY_CODE): cv.string,
    vol.Optional(CONF_DEVICE_PASSWORD): cv.string,
})
RELOAD_DATA_SCHEMA = vol.Schema({
    vol.Required("device_id"): cv.string,
    vol.Optional("wake", default=False): cv.boolean,
})

CALL_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Optional("user_info", default=""): cv.string,
    }
)

CALL_REFUSE_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Optional("index", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
        vol.Optional("user_info", default=""): cv.string,
    }
)

VOICE_REPLY_GET_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Optional("relate_type", default=4): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=5)
        ),
    }
)

VOICE_REPLY_SET_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required("index"): vol.All(vol.Coerce(int), vol.Range(min=0, max=256)),
        vol.Optional("relate_type", default=4): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=5)
        ),
        vol.Optional("time_stab", default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=999999)
        ),
    }
)

CREATE_SNAPKEY_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required("name"): cv.string,
        vol.Optional("effect_times", default=1): vol.All(
            vol.Coerce(int), vol.Range(min=-1, max=999999)
        ),
        vol.Optional("number", default=1): vol.All(
            vol.Coerce(int), vol.Range(min=-1, max=255)
        ),
    }
)

GET_SNAPKEY_LIST_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Optional("offset", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
        vol.Optional("count", default=50): vol.All(vol.Coerce(int), vol.Range(min=1, max=255)),
    }
)

GET_OPEN_DOOR_RECORD_SCHEMA = vol.Schema({vol.Required("device_id"): cv.string})

DELETE_SNAPKEY_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required("key_id"): vol.All(vol.Coerce(int), vol.Range(min=0)),
        vol.Optional("extra", default={}): dict,
    }
)

SEND_SMS_CODE_SCHEMA = vol.Schema(
    {
        vol.Required("account"): cv.string,
        vol.Optional("usage", default="GrantingCredit"): vol.In(
            ["GrantingCredit", "SMSLogin", "GenerateSnapkey", "ChangeAccount"]
        ),
    }
)

AUTHORIZE_TERMINAL_SCHEMA = vol.Schema(
    {
        vol.Required("account"): cv.string,
        vol.Required("valid_code"): cv.string,
    }
)

SET_PROPERTIES_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required("properties"): dict,
    }
)

DOORFRONT_SNAPSHOT_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Optional("force", default=False): cv.boolean,  # 绕过节流(谨慎: 唤醒耗电)
        vol.Optional("filename", default=""): cv.string,   # 相对 www 的路径; 空=仅事件
        # 本地选择(按次覆盖, 不持久化; 留空=用配置/实体的当前选择)
        vol.Optional("channels", default=""): cv.string,   # '0+1' / '0' / '1'
        vol.Optional("layout", default=""): cv.string,     # 'hstack' / 'vstack' / 'single'
        vol.Optional("osd", default=""): cv.string,        # 'on' / 'off'
    }
)

ALARM_IMAGE_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Optional("alarm_id", default=""): cv.string,  # 空=取最新告警
        vol.Optional("filename", default=""): cv.string,
    }
)

RECORD_PREVIEW_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Optional("seconds", default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=60)
        ),   # 0=用配置时长
        vol.Optional("osd", default=""): cv.string,      # 'on'/'off'; 空=用配置
        vol.Optional("channel_id", default="0"): cv.string,
        vol.Optional("filename", default=""): cv.string, # 相对 www(如 preview.h264)
    }
)

CALL_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required("service_name"): cv.string,
        vol.Optional("input_data", default={}): dict,
        vol.Optional("channel_id", default=""): cv.string,
    }
)


def _get_coordinator(hass: HomeAssistant, device_id: str):
    """Find the coordinator by device_id (skip non-coordinator data keys)."""
    for value in hass.data.get(DOMAIN, {}).values():
        if isinstance(value, LeChangeDataUpdateCoordinator) and value.device_id == device_id:
            return value
    return None


def _fire_event(hass: HomeAssistant, event_type: str, device_id: str, **extra) -> None:
    hass.bus.async_fire(
        EVENT_PREFIX, {"type": event_type, "device_id": device_id, **extra}
    )


async def async_open_door_remote(call: ServiceCall):
    """远程开门: iot.control.SetService remoteOpenDoor (MQTT 优先, 云 API 兜底)."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    # ref 编码 payload(与 async_set_service 同源), 供 MQTT/云统一控制
    model = await coordinator.api.async_get_model(
        coordinator.device_id, coordinator.product_id
    )
    payload = {
        "deviceId": coordinator.device_id,
        "productId": coordinator.product_id,
        "channelId": "0",
        "service": model.service_ref("remoteOpenDoor"),
        "inputData": model.encode_service_input("remoteOpenDoor", {}),
    }
    result = await coordinator.async_iot_control("iot.control.SetService", payload)
    _fire_event(hass, "open_door", device_id, result=result)
    await coordinator.async_request_refresh()


async def async_wake_up_device(call: ServiceCall):
    """唤醒休眠设备(清除休眠标志,尽力而为)."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    errors = []
    # ★ 无需唤醒操作(逆向报告 §5.2/用户实测): 设备休眠由轮询降级链自动拉取
    #   (GetProperties 10003 → GetDeviceDetailInfo/BasicInfoGetV2 propertiesMap
    #   缓存)。旧 SetProperties(Dormant/sleepStatus=False) 实测 40999 设备拒绝,
    #   已废弃。本服务语义 = 立即触发一次数据拉取(拉最新)。
    try:
        await coordinator.async_request_refresh()
    except Exception as err:  # noqa: BLE001
        errors.append(str(err))
    _fire_event(hass, "wake_up", device_id, errors=errors)


async def async_reload_data(call: ServiceCall):
    """强制重载设备全部数据(持久化会话, 无需重新登录).

    全量拉取: 设备快照 + IoT 属性 + 云侧告警 + 型号/固件标定更新到
    设备注册表。会话失效时 EVERGREEN 自主续期链自动补会话。
    wake=True: 直接触发一次数据拉取(旧 SetProperties 写入实测 40999
    被设备拒绝已废弃; 休眠数据由降级链拉缓存)。
    """
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    wake = bool(call.data.get("wake", False))
    if wake:
        try:
            await coordinator.async_request_refresh()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Fast pull before reload failed: %s", err)

        import asyncio as _aio

        await _aio.sleep(8)   # 唤醒窗口(取流唤醒 ~5s 上线)
    try:
        await coordinator.async_refresh()          # 全量: 快照+属性+告警
        await coordinator.async_update_device_info()  # 型号/固件/名称 → 注册表
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Reload data failed for %s", device_id)
        raise HomeAssistantError(f"重载数据失败: {err}") from err
    _fire_event(hass, "reload_data", device_id, ok=True)


async def async_set_credentials(call: ServiceCall):
    """显式设置/清空安全码与设备密码(验证/排障专用, 即时生效).

    参数语义(与表单"留空=保持"互补):
    · 不传该键 → 不修改;
    · 传空串("") → 显式清空(options 写空串, media._cred 空串生效);
    · 传值 → 设置。
    ★ 设备密码清空后流帧解密回退安全码 —— 仅在"从未改过设备密码"
      时等价; 改过的锁清空即解密失败(截图/预览损坏), 验证完请填回。
    """
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    entry = coordinator.entry
    updates: dict = {}
    applied: dict = {}
    for key in (CONF_SECURITY_CODE, CONF_DEVICE_PASSWORD):
        if key in call.data:
            val = str(call.data[key] or "").strip()
            updates[key] = val
            applied[key] = val if val else "(cleared)"
    if updates:
        hass.config_entries.async_update_entry(
            entry, options={**(entry.options or {}), **updates}
        )
    _fire_event(hass, "set_credentials", device_id, applied=applied)
    _LOGGER.info(
        "Credentials updated for %s via service: %s", device_id, applied or "none"
    )


async def async_dump_diagnostics(call: ServiceCall):
    """诊断转储: 各数据源的原始响应与解码结果一次性拉平 → 事件.

    用于排查"某属性永远未知"类问题 —— 转储里能看到:
    ① GetProperties(带列表) 实际返回了哪些键/值; ② V2 单设备快照
    propertiesMap 原文; ③ 设备列表快照 propertiesMap 原文; ④ 解码后
    的 identifier 清单(型号表未覆盖的 ref 一目了然)。
    """
    import json as _json

    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    api = coordinator.api
    dump: dict = {"device_id": device_id}

    # ① GetProperties(带显式列表) — 原始 ref 键 + 解码后
    try:
        model = await api.async_get_model(coordinator.device_id, coordinator.product_id)
        raw = await api.async_post("iot.control.GetProperties", {
            "deviceId": coordinator.device_id,
            "productId": coordinator.product_id,
            "channelId": coordinator.channel_id,
            "properties": list(api.CORE_PROPERTY_IDENTIFIERS),
            "timeout": 15000,
            "qos": 1,
        }, timeout=20.0)
        dump["get_properties_raw"] = raw
        dump["get_properties_decoded"] = model.decode_properties(
            raw.get("properties") or raw or {}
        )
    except Exception as err:  # noqa: BLE001
        dump["get_properties_error"] = str(err)

    # ② V2 单设备快照 propertiesMap 原文
    try:
        info = await api.async_get_device_info(
            coordinator.device_id, coordinator.product_id
        )
        dump["basic_info_v2_status"] = info.get("status")
        pm = info.get("properties_map") or ""
        dump["basic_info_v2_properties_map"] = (
            _json.loads(pm) if isinstance(pm, str) and pm[:1] == "{" else pm
        )
        if pm:
            dump["basic_info_v2_decoded"] = await coordinator._decode_properties_map(pm)
    except Exception as err:  # noqa: BLE001
        dump["basic_info_v2_error"] = str(err)

    # ③ 设备列表快照(本设备条目) propertiesMap 原文
    try:
        for dev in await api.async_get_devices():
            if dev.get("deviceId") == coordinator.device_id:
                pm = dev.get("properties_map") or ""
                dump["device_list_properties_map"] = (
                    _json.loads(pm) if isinstance(pm, str) and pm[:1] == "{" else pm
                )
                break
    except Exception as err:  # noqa: BLE001
        dump["device_list_error"] = str(err)

    # ④ coordinator 当前内存数据(props/派生字段/继承状态)
    data = coordinator.data or {}
    dump["coordinator_props"] = data.get("props")
    dump["coordinator_derived"] = {
        k: data.get(k) for k in (
            "props_ok", "door_lock_status", "battery_lock", "battery_camera",
            "wifi", "sleeping", "online", "last_error",
        )
    }
    _fire_event(hass, "diagnostics", device_id, dump=dump)
    _LOGGER.info("Diagnostics dump for %s fired via event (see lechange_door_lock_event)", device_id)


async def async_call_answer(call: ServiceCall):
    """对话: 应答门铃呼叫 (CallAnswer)."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    result = await coordinator.api.async_set_service(
        coordinator.device_id,
        coordinator.product_id,
        "CallAnswer",
        {"userInfo": call.data["user_info"]},
    )
    _fire_event(hass, "call_answer", device_id, result=result)


async def async_call_refuse(call: ServiceCall):
    """对话: 拒绝门铃呼叫 (CallRefuse)."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    result = await coordinator.api.async_set_service(
        coordinator.device_id,
        coordinator.product_id,
        "CallRefuse",
        {"index": call.data["index"], "userInfo": call.data["user_info"]},
    )
    _fire_event(hass, "call_refuse", device_id, result=result)


async def async_call_hangup(call: ServiceCall):
    """对话: 挂断门铃呼叫 (CallHangup)."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    result = await coordinator.api.async_set_service(
        coordinator.device_id,
        coordinator.product_id,
        "CallHangup",
        {"userInfo": call.data["user_info"]},
    )
    _fire_event(hass, "call_hangup", device_id, result=result)


async def async_get_voice_reply(call: ServiceCall):
    """对话: 获取语音回复列表 (GetVoiceReply) -> 事件. """
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    result = await coordinator.api.async_set_service(
        coordinator.device_id,
        coordinator.product_id,
        "GetVoiceReply",
        {"relateType": call.data["relate_type"]},
    )
    _fire_event(hass, "voice_reply_list", device_id, result=result)


async def async_set_voice_reply(call: ServiceCall):
    """对话: 设置语音回复 (SetVoiceReply)."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    result = await coordinator.api.async_set_service(
        coordinator.device_id,
        coordinator.product_id,
        "SetVoiceReply",
        {
            "index": call.data["index"],
            "relateType": call.data["relate_type"],
            "timeStab": call.data["time_stab"],
        },
    )
    _fire_event(hass, "voice_reply_set", device_id, result=result)


async def async_create_snapkey(call: ServiceCall):
    """生成临时密码:云消息 API (设备休眠也可用)."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    config = {
        "name": call.data["name"],
        "effective_num": call.data["number"],
        "effective_day": call.data["effect_times"],
        "begin_time": "00:00:00",
        "end_time": "23:59:59",
    }
    result = await coordinator.async_create_snapkey_cloud(config)
    coordinator.set_snapkey_result(result)
    _fire_event(hass, "snapkey_created", device_id, result=result)
    await coordinator.async_request_refresh()


async def async_get_snapkey_list(call: ServiceCall):
    """获取临时密码列表 (iot.message.SmartLockSecretListV2, 设备休眠可用).

    ★ 响应里 secretGroups[] 是 80 个用户分组槽位(固定),
      secrets[] 才是真正的临时密码(含 tempKey/state 0 待下发/1 已生效)。
    """
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    result = await coordinator.api.async_smart_lock_secret_list(
        coordinator.device_id, coordinator.product_id, types=3
    )
    if isinstance(result, dict):
        coordinator.set_snapkey_list(result.get("secrets") or [])
    _fire_event(hass, "snapkey_list", device_id, result=result)
    await coordinator.async_request_refresh()


async def async_get_open_door_record(call: ServiceCall):
    """获取开门记录(来自轮询到的 lockNoteReport 属性) -> 事件."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    await coordinator.async_request_refresh()
    records = []
    if coordinator.data:
        notes = coordinator.data.get("lock_notes") or []
        if isinstance(notes, list):
            records = notes[-50:]
    _fire_event(hass, "open_door_records", device_id, records=records)


async def _safe_key_id(key_id) -> int:
    """设备域 ref 211443 定义 int(-1~999999); 非数字/超范围 → -1(实测设备域接受 -1+name 匹配删除)."""
    try:
        v = int(str(key_id).strip())
    except (TypeError, ValueError):
        return -1
    if v < -1 or v > 999999:
        return -1
    return v


async def async_delete_snapkey(call: ServiceCall):
    """删除临时密码 (iot.message.SmartLockSecretDelete, 消息域).

    ★ 必须整条记录回传(真机抓包): 从 snapkey_list 取该 keyId 的条目
    原样传给 API —— 仅 keyId 服务端返回 10000 但设备侧匹配不上,
    手机端列表残留无法删除。找不到记录时先刷新再找, 仍无则报错。

    ★ 删除结果核验: 服务端 10000 ≠ 设备侧真删(SmartLockSecretDelete
    是"请求式", App 对 state=0 待设备确认的密钥也会本地拦截不发包)。
    删后重新拉列表核验, 仍在 → 发 snapkey_delete_failed 事件并告警日志,
    把假成功变成可诊断信号(密钥会在到期后由服务端自动清理)。
    """
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    key_id = call.data["key_id"]

    async def _find_record():
        for secret in coordinator.snapkey_list or []:
            if not isinstance(secret, dict):
                continue
            try:
                if int(str(secret.get("keyId") or "0") or "0") == int(key_id):
                    return secret
            except (TypeError, ValueError):
                continue
        return None

    record = await _find_record()
    if record is None:
        # ★ 直接拉一次列表(消息域 ListV2, 设备休眠可用) —— 不依赖主轮询
        #   (async_request_refresh 只刷快照/属性, 不更新 snapkey_list)
        try:
            fresh = await coordinator.api.async_smart_lock_secret_list(
                coordinator.device_id, coordinator.product_id, types=3
            )
            if isinstance(fresh, dict):
                coordinator.set_snapkey_list(fresh.get("secrets") or [])
        except ImouAPIError:
            pass
        record = await _find_record()
    if record is None:
        raise HomeAssistantError(
            f"Temp password {key_id} not in device list; refresh and retry"
        )

    # ★ 设备域删除优先(App 删除链第一步, 2026-09-06 实测铁证):
    #   SetService sdl_standardDelKey(211400) 按设备数据库删 —— 绕过消息域
    #   对 state=0 草稿/非数字 keyId 的 12100/500; 对畸形记录(keyId="abc")
    #   实测 10000 + ListV2 立即移除。消息域 deleteKey 兜底(兼容旧行为)。
    try:
        dev_result = await coordinator.api.async_sdl_standard_del_key(
            coordinator.device_id,
            coordinator.product_id,
            [{
                "type": record.get("type", 3),
                "name": record.get("name", ""),
                "keyID": _safe_key_id(record.get("keyId")),
                "groupName": record.get("groupName") or "",
                "groupID": record.get("groupID") or "",
            }],
        )
        _LOGGER.info(
            "Device-domain SetService sdl_standardDelKey delete %s: %s",
            key_id, dev_result,
        )
        result = {"device_domain": dev_result}
    except ImouAPIError as dev_err:
        _LOGGER.warning(
            "Device-domain SetService delete failed (%s); falling back to "
            "message-domain SmartLockSecretDelete",
            dev_err,
        )
        result = await coordinator.api.async_smart_lock_secret_delete(
            coordinator.device_id,
            coordinator.product_id,
            key_id,
            extra=call.data.get("extra") or {},
            secret=record,
        )

    # ---- 结果核验: 重拉列表确认真删(而非仅信 10000) --------------------
    try:
        secret = await coordinator.api.async_smart_lock_secret_list(
            coordinator.device_id, coordinator.product_id, types=3
        )
        if isinstance(secret, dict):
            coordinator.set_snapkey_list(secret.get("secrets") or [])
    except ImouAPIError:
        coordinator.set_snapkey_list([])  # 拉取失败 → 下轮轮询自会纠正
    still_there = await _find_record()

    _fire_event(
        hass,
        "snapkey_deleted",
        device_id,
        key_id=key_id,
        result=result,
        verified=not still_there,
    )
    if still_there:
        _LOGGER.warning(
            "Temp password %s delete acked by cloud but still in list "
            "(state=%s, awaiting device confirm); it will be auto-cleaned "
            "when expired",
            key_id, record.get("state"),
        )
        _fire_event(hass, "snapkey_delete_failed", device_id, key_id=key_id)
    await coordinator.async_request_refresh()


async def async_send_sms_code(call: ServiceCall):
    """发送短信/邮箱验证码 (GetValidCode, 会话提交实测 10000).

    usage 与业务一一对应:GrantingCredit(终端授权,默认)/ GenerateSnapkey /
    SMSLogin 等。结果经事件 sms_code_sent 返回。
    """
    hass = call.hass
    coordinator = _first_coordinator(hass, call.data["account"])
    if coordinator is None:
        raise HomeAssistantError("未找到已配置的集成(发送验证码需登录会话)")
    await coordinator.api.async_send_sms_code(call.data["account"], usage=call.data["usage"])
    _fire_event(hass, "sms_code_sent", call.data["account"], usage=call.data["usage"])


async def async_authorize_terminal(call: ServiceCall):
    """终端授权提交 (user.account.GrantingCredit).

    实测(2026-09-03):发送验证码(usage=GrantingCredit)10000 ✅;
    提交 → 账号未开终端管理=11001 bad request;App 专用未登录上下文=11010/11001。
    失败时请改在乐橙 App 完成授权(登录页触发终端管理验证)。
    """
    hass = call.hass
    coordinator = _first_coordinator(hass, call.data["account"])
    if coordinator is None:
        raise HomeAssistantError("未找到已配置的集成(需登录会话)")
    result = await coordinator.api.async_granting_credit(
        call.data["account"], call.data["valid_code"]
    )
    _fire_event(hass, "terminal_authorized", call.data["account"], result=result)


def _first_coordinator(hass: HomeAssistant, account: str | None = None):
    """按账号匹配协调器; 不传 account 时取第一个(兼容旧调用).

    ★ 多账号安装: 发送验证码/授权需用**目标账号**的会话(api.username 即
    外部手机号, 登录时 "account\\" + username), 任意条目会拿错账号会话。
    """
    for value in hass.data.get(DOMAIN, {}).values():
        if not isinstance(value, LeChangeDataUpdateCoordinator):
            continue
        if account is not None and getattr(value.api, "username", "") == account:
            return value
        if account is None:
            return value
    return None


async def async_set_properties(call: ServiceCall):
    """通用属性设置 (iot.control.SetProperties)."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    result = await coordinator.api.async_set_properties(
        coordinator.device_id, coordinator.product_id, call.data["properties"]
    )
    _fire_event(hass, "set_properties", device_id, properties=call.data["properties"])
    await coordinator.async_request_refresh()


async def async_call_service(call: ServiceCall):
    """通用服务调用 (iot.control.SetService),用于调试/高级玩法."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    result = await coordinator.api.async_set_service(
        coordinator.device_id,
        coordinator.product_id,
        call.data["service_name"],
        call.data["input_data"],
        channel_id=call.data["channel_id"],
    )
    _fire_event(
        hass,
        "service_result",
        device_id,
        service=call.data["service_name"],
        result=result,
    )


# ------------------------------------------------------------- 媒体
def _save_www(
    hass: HomeAssistant,
    filename: str,
    data: bytes,
    *,
    image: bool = False,
    device_id: str = "",
) -> str | None:
    """保存文件到 <config>/www/lechange_door_lock/<device_id>/, 返回 /local/ URL.

    ★ 按条目设备分子目录: 多设备(多条目)共用同一 www 目录时, 相同文件名
      (如 preview_h264)会互相覆盖 —— 设备间文件互不串扰。
    """
    safe = os.path.basename(filename.strip().replace("\\", "/")) or ""
    if not safe:
        return None
    if image and not safe.lower().endswith(".jpg"):
        safe += ".jpg"
    device_dir = str(device_id or "").strip()
    if device_dir:
        # device_id 是设备 SN(字母数字); 仍按 basename 防路径逃逸
        device_dir = os.path.basename(device_dir)
    if device_dir:
        www_dir = hass.config.path("www", "lechange_door_lock", device_dir)
        rel = f"lechange_door_lock/{device_dir}/{safe}"
    else:
        www_dir = hass.config.path("www", "lechange_door_lock")
        rel = f"lechange_door_lock/{safe}"
    try:
        os.makedirs(www_dir, exist_ok=True)
        path = os.path.join(www_dir, safe)
        with open(path, "wb") as f:
            f.write(data)
        return f"/local/{rel}"
    except OSError as err:
        _LOGGER.warning("保存文件到 www 失败: %s", err)
        return None


async def async_doorfront_snapshot(call: ServiceCall):
    """门外截图: 云端 RTSV1 取流抽帧(节流; force 绕过, 电池设备慎用).

    支持按次本地选择 channels/layout/osd(覆盖配置, 不持久化)。
    """
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    media = coordinator.media
    # 按次覆盖(仅本次调用生效)
    overrides = {}
    ch = str(call.data.get("channels") or "").strip()
    if ch:
        overrides["channels"] = [c.strip() for c in ch.split("+") if c.strip()]
    layout = str(call.data.get("layout") or "").strip()
    if layout:
        overrides["layout"] = layout
    osd = str(call.data.get("osd") or "").strip().lower()
    if osd in ("on", "off"):
        overrides["osd"] = osd == "on"

    captures = await media.async_doorfront_captures(
        force=bool(call.data["force"]),
        want_channels=overrides.get("channels"),
        want_layout=overrides.get("layout"),
        want_osd=overrides.get("osd"),
    )
    if not captures:
        raise HomeAssistantError(
            "门外截图失败: 设备可能休眠/未配置安全码/ffmpeg 不可用(详见日志)"
        )
    # 落盘: filename 参数为基准名; 单摄单图多通道 → 追加 _ch{ch} 区分
    base = str(call.data.get("filename") or "").strip()
    urls: list[str] = []
    for ch, jpeg in captures:
        if not base:
            continue
        fname = base
        if ch and len(captures) > 1:
            stem, dot, ext = base.rpartition(".")
            fname = f"{stem}_ch{ch}{dot}{ext}" if dot else f"{base}_ch{ch}"
        url = await hass.async_add_executor_job(
            _save_www, hass, fname, jpeg, image=True, device_id=device_id
        )
        if url:
            urls.append(url)
    url = urls[-1] if urls else None
    _fire_event(
        hass,
        "doorfront_snapshot",
        device_id,
        size=sum(len(jpeg) for _ch, jpeg in captures),
        url=url,
        urls=urls,
        channels=call.data.get("channels", ""),
        layout=call.data.get("layout", ""),
    )


async def async_record_preview_service(call: ServiceCall):
    """实时预览录制: 取流 N 秒 → 可选 OSD 烧录 → 保存并触发事件."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")
    seconds = int(call.data.get("seconds") or 0) or None
    osd = str(call.data.get("osd") or "").strip().lower()
    with_osd = osd == "on" if osd in ("on", "off") else None
    video, codec = await coordinator.media.async_record_preview(
        seconds=seconds, with_osd=with_osd, channel_id=call.data.get("channel_id", "0")
    )
    if not video:
        raise HomeAssistantError("实时预览失败: 设备可能休眠/未配置安全码(详见日志)")
    url = None
    ext = "h265" if codec == "h265" else "h264"
    filename = call.data.get("filename") or f"preview_{ext}"
    url = await hass.async_add_executor_job(
        _save_www, hass, filename, video, device_id=device_id
    )
    _fire_event(
        hass,
        "record_preview",
        device_id,
        size=len(video),
        codec=codec,
        url=url,
        osd=with_osd,
    )


async def async_alarm_image(call: ServiceCall):
    """告警图: 下载最新(或指定)告警抓拍并解码(DHAV→JPEG, 安全码)."""
    hass, device_id = call.hass, call.data["device_id"]
    coordinator = _get_coordinator(hass, device_id)
    if not coordinator:
        raise HomeAssistantError(f"Device {device_id} not found")

    alarm_id = str(call.data.get("alarm_id") or "").strip()
    alarms = (coordinator.data or {}).get("alarms") or []
    alarm = None
    if alarm_id:
        alarm = next(
            (a for a in alarms if str(a.get("alarmId")) == alarm_id), None
        )
        if alarm is None:
            raise HomeAssistantError(f"告警 {alarm_id} 不在当前缓存(先刷新或检查 ID)")
    else:
        for a in reversed(alarms):
            if a.get("picUrl"):
                alarm = a
                break
    if not alarm or not alarm.get("picUrl"):
        raise HomeAssistantError("当前告警缓存中没有带抓拍图的告警")

    def _pick_pic_url(a: dict) -> str:
        """安全提取告警图 URL: 字符串直用 / list 取首 / dict 取 picUrl 键。"""
        v = a.get("picUrl") or a.get("pic_url") or a.get("thumbUrl") or ""
        if isinstance(v, str):
            return v
        if isinstance(v, list) and v:
            first = v[0]
            return first if isinstance(first, str) else ""
        if isinstance(v, dict):
            inner = v.get("picUrl") or v.get("url") or ""
            return inner if isinstance(inner, str) else ""
        return ""

    jpeg = await coordinator.media.async_alarm_jpeg(_pick_pic_url(alarm))
    if not jpeg:
        raise HomeAssistantError("告警图下载/解码失败(检查安全码配置, 详见日志)")
    url = None
    if call.data.get("filename"):
        url = await hass.async_add_executor_job(
            _save_www, hass, call.data["filename"] or f"alarm_{alarm.get('alarmId')}",
            jpeg, image=True, device_id=device_id,
        )
    _fire_event(
        hass,
        "alarm_image",
        device_id,
        alarm_id=alarm.get("alarmId"),
        time=alarm.get("time"),
        title=alarm.get("title"),
        url=url,
    )


async def async_setup_services(hass: HomeAssistant) -> None:
    """Register LeChange services."""
    if hass.services.has_service(DOMAIN, SERVICE_OPEN_DOOR_REMOTE):
        return

    hass.services.async_register(
        DOMAIN, SERVICE_OPEN_DOOR_REMOTE, async_open_door_remote, schema=DEVICE_ID_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_WAKE_UP_DEVICE, async_wake_up_device, schema=DEVICE_ID_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_RELOAD_DATA, async_reload_data, schema=RELOAD_DATA_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DUMP_DIAGNOSTICS, async_dump_diagnostics, schema=DEVICE_ID_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_CREDENTIALS, async_set_credentials, schema=SET_CREDENTIALS_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CALL_ANSWER, async_call_answer, schema=CALL_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CALL_REFUSE, async_call_refuse, schema=CALL_REFUSE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CALL_HANGUP, async_call_hangup, schema=CALL_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_GET_VOICE_REPLY, async_get_voice_reply, schema=VOICE_REPLY_GET_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_VOICE_REPLY, async_set_voice_reply, schema=VOICE_REPLY_SET_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_GENERATE_SNAPKEY, async_create_snapkey, schema=CREATE_SNAPKEY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_GET_SNAPKEY_LIST, async_get_snapkey_list, schema=GET_SNAPKEY_LIST_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DELETE_SNAPKEY, async_delete_snapkey, schema=DELETE_SNAPKEY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SEND_SMS_CODE, async_send_sms_code, schema=SEND_SMS_CODE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_AUTHORIZE_TERMINAL,
        async_authorize_terminal,
        schema=AUTHORIZE_TERMINAL_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_OPEN_DOOR_RECORD,
        async_get_open_door_record,
        schema=GET_OPEN_DOOR_RECORD_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_PROPERTIES, async_set_properties, schema=SET_PROPERTIES_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CALL_SERVICE, async_call_service, schema=CALL_SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_DOORFRONT_SNAPSHOT,
        async_doorfront_snapshot,
        schema=DOORFRONT_SNAPSHOT_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_ALARM_IMAGE, async_alarm_image, schema=ALARM_IMAGE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RECORD_PREVIEW,
        async_record_preview_service,
        schema=RECORD_PREVIEW_SCHEMA,
    )

    _LOGGER.debug("LeChange services registered")
