"""GT4 网页滑块助手.

账号风险态/新终端首登时, GetToken → 12114(captchaData)需要 GT4 人机验证。
本模块提供"半自动"闭环:

  1. gt4_helper.build_gt4_html(verify_token, account_enc)
       → 生成 gt4.html(注入 verifyToken, 用户浏览器打开后直接出现滑块)
  2. GT4TupleListener (aiohttp 服务器, 端口 8765)
       → 用户手动滑块 → 校验页面 POST 四元组 → 监听器收到
  3. GT4TupleListener 内部回调 → ImouClient.async_check_geetest4()
       → 10000 → 重发短信(GetValidCode/SMSLogin) → 用户输码 → 闭环

部署形态(HA 插件内, 定稿):
  - async_setup 注册 HomeAssistantView(挂在 HA 自身 8123 端口, 容器零配置)
  - 用户浏览器: http://<ha-host>:8123/api/lechange/gt4/slides (config_flow 生成时缓存)
  - 滑块回传: POST /api/lechange/gt4/tuple (requires_auth=False, 同源无 CORS 问题)
  - 用户无需 phpStudy / 额外端口映射; 反向代理/HTTPS 场景相对路径自动跟随
  - 独立监听形态(start/stop, 8765)保留供调试/无 HA 场景, 容器需 -p 8765:8765

实现注意(实测结论):
  - CheckGeeTest4 身份必须是 default 前缀 + OEM_AK, 用 SK 单哈希密钥(与密码双哈希不同!)
  - usage 必须与 GetValidCode 的 usage 一致(SMSLogin/Login/GrantingCredit)
  - verifyToken 从 12114 响应的 captchaData.verifyToken 取(10min 有效)
  - 四元组 lot_number/captcha_output/pass_token/gen_time 缺一不可
  - 电脑浏览器滑块可行(WebView UA 已注入页面), 设备指纹层差异不影响
    CheckGeeTest4 受理(实测闭环成功)
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable, Optional

from aiohttp import web

from .const import (
    DOMAIN,
    GT4_CAPTCHA_ID,
    GT4_LISTEN_PATH,
    GT4_LISTEN_PORT,
    OEM_AK,
)

_LOGGER = logging.getLogger(__name__)

_GT4_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<title>乐橙 GT4 人机验证</title>
<script>
// 使用移动端 WebView UA: 与线上客户端四元组产出环境保持一致
Object.defineProperty(navigator, 'userAgent', {
  get: function () { return 'Mozilla/5.0 (Linux; Android 11; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/117.0.0.0 Mobile Safari/537.36'; }
});
</script>
<script src="https://static.geetest.com/v4/gt4.js"></script>
<style>
  body { font-family: sans-serif; background: #f6f7f9; text-align: center; padding-top: 48px; }
  #box { display: inline-block; background: #fff; padding: 24px 32px; border-radius: 12px;
         box-shadow: 0 2px 12px rgba(0,0,0,.08); }
  #status { margin: 12px 0; color: #b45309; }
  #result { margin-top: 12px; color: #16a34a; font-weight: 600; display: none; }
</style>
</head>
<body>
<div id="box">
  <h3>乐橙 GT4 人机验证</h3>
  <div>账号: <b>__ACCOUNT_LABEL__</b></div>
  <div id="captcha"></div>
  <div id="status">正在加载验证组件…</div>
  <button id="showBtn" style="margin-top:12px; padding:6px 18px; display:none;">弹出滑块</button>
  <div id="result"></div>
</div>
<script>
  var CAPTCHA_ID = "__CAPTCHA_ID__";
  var ENDPOINT = "__ENDPOINT__";
  var VERIFY_TOKEN = "__VERIFY_TOKEN__";
  var USAGE = "__USAGE__";
  var ACCOUNT_ENC = "__ACCOUNT_ENC__";
  var TOKEN = "__TOKEN__";
  var statusEl = document.getElementById("status");
  var resultEl = document.getElementById("result");

  function setStatus(t, c) { statusEl.textContent = t; statusEl.style.color = c || "#b45309"; }

  initGeetest4({
    captchaId: CAPTCHA_ID,
    product: "bind",
    language: "zho",
    riskType: "ai"
  }, function (captcha) {
    // ★ GT4 product=bind 模式组件默认隐藏, 必须显式 showCaptcha() 才弹出
    //   (appendTo 是 GT3 API, GT4 没有 — 此前页面打开但滑块永不出现)
    captcha.onReady(function () {
      setStatus("✔ 验证组件就绪, 请完成滑块", "#16a34a");
      try { captcha.showCaptcha(); } catch (e) { /* 弹出失败时用户可点按钮重试 */ }
    });
    captcha.onSuccess(function (obj) {
      // ★ GT4 取验证结果的正规姿势是 getValidate(): onSuccess 回调参数在
      //   部分 gcaptcha4.js 版本里是 undefined(实测报 "Cannot read
      //   properties of undefined (reading 'lot_number')"), 不能依赖 obj。
      //   整个回传处理套 try/catch: 任何异常都显示在页面, 不再"卡在回传中"。
      var res = null;
      try { res = obj || captcha.getValidate(); } catch (e) { res = null; }
      if (!res || !res.lot_number || !res.captcha_output ||
          !res.pass_token || !res.gen_time) {
        setStatus("✉ 滑块已通过但未取到验证数据, 请点击下方按钮重新验证", "#dc2626");
        return;
      }
      try {
        setStatus("✔ 滑块通过, 回传给 HA …", "#2563eb");
        fetch(ENDPOINT, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            lot_number: res.lot_number,
            captcha_output: res.captcha_output,
            pass_token: res.pass_token,
            gen_time: res.gen_time,
            captcha_id: res.captcha_id || CAPTCHA_ID,
            verify_token: VERIFY_TOKEN,
            usage: USAGE,
            account_enc: ACCOUNT_ENC,
            token: TOKEN
          })
        }).then(function (r) { return r.json(); }).then(function (j) {
          resultEl.style.display = "block";
          if (j.ok) {
            resultEl.textContent = "✔ 已回传 HA, 请回到 HA 点击提交(短信验证码将自动发送)";
            resultEl.style.color = "#16a34a";
          } else if (j.error && j.error.indexOf("stale") === 0) {
            resultEl.textContent = "✉ 滑块页已过期: " + (j.error || "") + " (回到 HA 重新发起登录)";
            resultEl.style.color = "#dc2626";
          } else {
            resultEl.textContent = "✉ 回传失败: " + (j.error || "未知原因");
            resultEl.style.color = "#dc2626";
          }
        }).catch(function (e) {
          resultEl.style.display = "block";
          resultEl.textContent = "✉ 回传异常: " + e;
          resultEl.style.color = "#dc2626";
        });
      } catch (e) {
        resultEl.style.display = "block";
        resultEl.textContent = "✉ 回传处理异常: " + e;
        resultEl.style.color = "#dc2626";
      }
    });
    captcha.onError(function (e) { setStatus("验证组件错误: " + (e.msg || e.code || ""), "#dc2626"); });
    captcha.onClose(function () { setStatus("滑框已关闭, 点击下方按钮重新弹出", "#b45309"); });
    // 兜底: 弹出失败/被误关时手动再次弹出
    var showBtn = document.getElementById("showBtn");
    showBtn.style.display = "inline-block";   // 组件就绪后常驻兜底入口
    showBtn.onclick = function () {
      try { captcha.showCaptcha(); } catch (e) { setStatus("弹出滑块失败: " + e, "#dc2626"); }
    };
  });
</script>
</body>
</html>
"""


def build_gt4_html(
    account_label: str,
    verify_token: str,
    endpoint: str,
    usage: str = "SMSLogin",
    account_enc: str = "",
    token: str = "",
) -> str:
    """Render gt4.html with the current challenge parameters injected."""
    html = _GT4_HTML_TEMPLATE
    html = html.replace("__ACCOUNT_LABEL__", account_label)
    html = html.replace("__CAPTCHA_ID__", GT4_CAPTCHA_ID)
    html = html.replace("__ENDPOINT__", endpoint)
    html = html.replace("__VERIFY_TOKEN__", verify_token or "")
    html = html.replace("__USAGE__", usage)
    html = html.replace("__ACCOUNT_ENC__", account_enc or "")
    html = html.replace("__TOKEN__", token or "")
    return html


class GT4TupleListener:
    """GT4 四元组接收器 — 双部署形态:

    形态A(推荐, HA 插件): HomeAssistantView 挂在 HA 8123 端口
        - 容器部署零额外端口映射, 浏览器直接用现有 HA 地址
        - 页面: GET /api/lechange/gt4/slides?token=...
        - 回传: POST /api/lechange/gt4/tuple (requires_auth=False)
        - 用法: hass.http.register_view(GT4HomeAssistantView(callback))
    形态B(独立进程/调试): aiohttp 独立端口监听
        - 端口 8765(与 HA 8123 不冲突); 容器部署需 -p 8765:8765 映射
        - 用法: await listener.start()

    callback 签名: async def on_tuple(t: dict) -> Any
    """

    def __init__(
        self,
        port: int = GT4_LISTEN_PORT,
        on_tuple: Optional[Callable[[dict], Any]] = None,
    ):
        self.port = port
        self._on_tuple = on_tuple
        self._callbacks: dict[str, Callable[[dict], Any]] = {}  # token → 回调(多 flow)
        self._html_cache: Optional[str] = None          # 最后生成的一页(无 token 调试/兼容)
        self._html_by_token: dict[str, str] = {}        # 多挑战路由: token → 页面
        self._dispatched: set[str] = set()              # 已派发(单次消费)
        self._server: Optional[asyncio.AbstractServer] = None
        self._task: Optional[asyncio.Task] = None
        self.last_tuple: Optional[dict] = None
        self._token: str = ""            # 最近一次挑战令牌(无 token 兼容)
        self._last_dispatch: float = 0.0  # 无 token 路径的幂等/限速

    # ------------------------------------------------------------- html
    def html_for(
        self, account_label: str, verify_token: str,
        usage: str = "SMSLogin", account_enc: str = "",
        endpoint: Optional[str] = None,
        token: str = "",
    ) -> str:
        """Generate + cache the slider page for the current challenge.

        endpoint 默认回传到独立端口; HA 形态A 时由调用方传
        '/api/lechange/gt4/tuple'(相对路径, 浏览器自动带 HA host:port)。
        token: 一次性挑战令牌(页面注入, 回传校验; 空=不校验, 兼容旧用法)。
        并发多流程: 每次 html_for 带唯一 token, 页面按 token 分页缓存,
        回传时按 token 路由到对应挑战(单次消费)。
        """
        html = build_gt4_html(
            account_label, verify_token,
            endpoint or f"http://<ha-host>:{self.port}{GT4_LISTEN_PATH}",
            usage, account_enc, token,
        )
        self._html_cache = html
        if token:
            self._html_by_token[token] = html
            self._dispatched.discard(token)  # 重新武装(新挑战)
            self._token = token
            self._last_dispatch = 0.0
        return html

    def set_callback(self, token: str, cb: Callable[[dict], Any]) -> None:
        """绑定一个挑战(按 token)的回调; 空 token 走全局 _on_tuple。"""
        if token:
            self._callbacks[token] = cb
        else:
            self._on_tuple = cb

    def clear_callback(self, token: str = "") -> None:
        """清除挑战回调(流程结束/abort 时调用, 防泄漏)。"""
        if token:
            self._callbacks.pop(token, None)
            self._html_by_token.pop(token, None)
            self._dispatched.discard(token)
        else:
            self._on_tuple = None
            self._html_cache = None

    def tuple_received(self, token: str) -> bool:
        """该挑战是否已收到四元组回传(仅代表已收到, 不代表接力链完成)。

        config_flow 提交分支用它区分"用户还没滑"与"滑了但接力在途":
        前者立即提示先完成滑块, 后者才值得继续等待。
        """
        return bool(token) and token in self._dispatched

    # ------------------------------------------------------------- server(形态B)
    async def start(self) -> None:
        """Start standalone listener (idempotent). 容器部署需端口映射."""
        if self._server is not None:
            return
        app = web.Application()
        app.router.add_get("/gt4.html", self._handle_html)
        app.router.add_get("/", self._handle_html)
        app.router.add_post(GT4_LISTEN_PATH, self._handle_tuple)
        app.router.add_options(GT4_LISTEN_PATH, self._handle_options)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", self.port)
        await site.start()
        self._server = runner
        _LOGGER.info("GT4 standalone listener on 0.0.0.0:%s (container: -p %s:%s)", self.port, self.port, self.port)

    async def stop(self) -> None:
        if self._server is not None:
            await self._server.cleanup()
            self._server = None
            _LOGGER.info("GT4 listener stopped")

    # ------------------------------------------------------------- handlers(共用)
    async def handle_html_request(self, request) -> "web.Response":
        """HTML handler — HA view 与独立监听共用.

        支持 ?token=xxx 按挑战取页(多 flow 并发); 无 token 回退最近一页。
        """
        token = (request.query.get("token") or "") if hasattr(request, "query") else ""
        html = self._html_by_token.get(token) if token else None
        if html is None:
            html = self._html_cache
        if not html:
            return web.Response(
                text="slider page not prepared yet (call html_for first)",
                status=503, content_type="text/plain",
            )
        return web.Response(text=html, content_type="text/html")

    async def handle_tuple_request(self, request) -> "web.Response":
        """Tuple handler — HA view 与独立监听共用.

        带 token 的回传按 token 路由到对应挑战的回调(单次消费);
        无 token 走全局 _on_tuple(独立监听/调试兼容)。
        """
        try:
            body = await request.text()
            t = json.loads(body)
        except Exception:
            t = {}
        need = ("lot_number", "captcha_output", "pass_token", "gen_time")
        ok = all(t.get(k) for k in need)
        token = str(t.get("token") or "").strip()
        error = ""
        if ok and token:
            if token not in self._html_by_token:
                _LOGGER.warning("GT4 tuple token not found (stale/unknown challenge)")
                ok = False
                error = ("stale/unknown token — 该滑块页来自旧挑战(流程已重建或 HA 已重启), "
                         "请回到 HA 重新发起登录获取新滑块页")
            elif token in self._dispatched:
                _LOGGER.warning("GT4 tuple already dispatched; ignoring replay")
                ok = False
                error = "tuple already used (replay) — 请重新完成滑块"
        elif not ok:
            error = "missing required tuple fields"
        if not ok:
            _LOGGER.warning("GT4 tuple rejected (%s): %s", error or "unknown", body[:120])
        # ★ 响应禁止手动携带 Access-Control-Allow-Origin: HA 路径下视图
        #   cors_allowed=True 由 aiohttp_cors 统一注入; 手动设置会触发
        #   aiohttp_cors assertion(ACAO already present) → 未处理异常 →
        #   ERR_EMPTY_RESPONSE → 浏览器 "Failed to fetch"(即使四元组已成功
        #   派发, 页面也收不到回执)。独立监听(形态B, 无 aiohttp_cors)由
        #   _handle_tuple 包装补头。
        resp = web.Response(
            text=json.dumps({"ok": ok, "error": error or None}),
            content_type="application/json",
        )
        if not ok:
            return resp
        t.setdefault("captcha_id", GT4_CAPTCHA_ID)
        t["age_min"] = round((time.time() - int(t["gen_time"])) / 60, 2) if str(t.get("gen_time", "")).isdigit() else None
        self.last_tuple = t
        if token:
            self._dispatched.add(token)   # 单次消费(重放拒绝)
        else:
            self._last_dispatch = time.monotonic()
        _LOGGER.info("GT4 tuple received (age=%s min), dispatching callback", t.get("age_min"))
        asyncio.get_running_loop().create_task(self._dispatch(t, token))
        return resp

    async def _dispatch(self, t: dict, token: str = "") -> None:
        """按 token 路由回调; 无 token 走全局 _on_tuple(调试/兼容)."""
        cb = self._callbacks.get(token) if token else self._on_tuple
        if cb is None:
            _LOGGER.debug("GT4 tuple has no callback (token=%s)", token or "-")
            return
        try:
            result = cb(t)
            if asyncio.iscoroutine(result):
                await result
        except Exception as err:  # noqa: BLE001 - 回调异常不拖垮监听
            _LOGGER.exception("GT4 callback failed: %s", err)

    # ------------------------------------------------------- 形态B内部handler
    async def _handle_html(self, request) -> "web.Response":
        return await self.handle_html_request(request)

    async def _handle_options(self, request) -> "web.Response":
        """形态B(独立监听)预检响应(无 aiohttp_cors, 手动补全套 CORS 头)."""
        return web.Response(status=204, headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "*",
        })

    async def _handle_tuple(self, request) -> "web.Response":
        """形态B(独立监听)包装: 补 CORS 头(无 aiohttp_cors, 页面可能异源)."""
        resp = await self.handle_tuple_request(request)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp


# ---------------------------------------------------------------------------
# 形态A: HomeAssistantView(挂在 HA 8123 端口, 容器零配置)
# ---------------------------------------------------------------------------
def build_ha_views(listener: "GT4TupleListener", html_route: str = "/api/lechange/gt4/slides",
                   tuple_route: str = "/api/lechange/gt4/tuple"):
    """构造 HA 原生 view 类(挂在 8123, 免额外端口; requires_auth=False).

    __init__.py 的 async_setup 里:
        from .gt4_helper import GT4TupleListener, build_ha_views
        listener = GT4TupleListener(on_tuple=_my_callback)
        for view in build_ha_views(listener):
            hass.http.register_view(view)
        listener.html_for(account, verify_token, usage,
                          endpoint='/api/lechange/gt4/tuple')  # 相对路径!
        # 浏览器: http://<ha>:8123/api/lechange/gt4/slides

    说明:
      - requires_auth=False: 滑块页需在手机/任意浏览器匿名打开(短信场景);
        回传携带一次性挑战 token(页面注入, 后端单次消费 + 按 token 路由),
        非持有 token 的回传被拒绝。
      - CORS: 同源(页面与回传同在 8123)无需 CORS 头, 但页面以相对路径 fetch
        更稳(反向代理/HTTPS 场景自动跟随)。
    """
    from homeassistant.components.http import HomeAssistantView

    class GT4SlidesView(HomeAssistantView):
        url = html_route
        name = "api:lechange:gt4:slides"
        requires_auth = False

        async def get(self, request):
            return await listener.handle_html_request(request)

    class GT4TupleView(HomeAssistantView):
        url = tuple_route
        name = "api:lechange:gt4:tuple"
        requires_auth = False
        cors_allowed = True

        async def post(self, request):
            return await listener.handle_tuple_request(request)

    return [GT4SlidesView(), GT4TupleView()]


def ensure_gt4_views_registered(hass) -> None:
    """幂等注册 GT4 滑块视图到 hass.http(可重复调用, 重复调用零副作用).

    新版 HA 的既定行为: 纯 config-flow 集成在第一个配置项创建成功之前
    不调用 async_setup —— 而"添加设备"流程内就需要这些视图
    (GT4 滑块 / _after_login 的回调清理)。配置流程入口先调用本函数,
    保证 hass.data[DOMAIN] 与视图在流程内可用。
    """
    if hass.data.get(DOMAIN, {}).get("gt4_listener") is not None:
        return
    hass.data.setdefault(DOMAIN, {})

    # GT4 本地滑块: 注册 HA 原生 view(挂在 HA 自身 HTTP 端口, 容器零配置).
    # 页面: GET /api/lechange/gt4/slides?token=... (config_flow 生成时缓存)
    # 回传: POST /api/lechange/gt4/tuple (requires_auth=False, 一次性 token 校验)
    listener = GT4TupleListener()  # 回调由 config_flow 按 token 注入
    try:
        for view in build_ha_views(listener):
            hass.http.register_view(view)
    except Exception as err:  # noqa: BLE001
        _LOGGER.error("Registering GT4 slider views failed: %s", err)
        return
    # 先注册成功再占位(同步代码, 事件循环内无并发窗口)
    hass.data[DOMAIN]["gt4_listener"] = listener
    _LOGGER.info("LeChange GT4 slider view registered on HA http port")


def parse_verify_token(captcha_data: dict) -> str:
    """Extract verifyToken from a 12114 response data.captchaData."""
    return (captcha_data or {}).get("verifyToken") or ""


def parse_12114(err_code: int, data: dict) -> Optional[dict]:
    """Recognize a 12114 GT4 challenge; return captchaData (may be empty dict)."""
    if err_code != 12114:
        return None
    return (data or {}).get("captchaData") or {}
