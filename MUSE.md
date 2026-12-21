# duck-bridge 的 MCP server（给 Muse 和其他 MCP client 用）

## 这是什么

duck-bridge 可以开一个 MCP server。任何支持 MCP 的 client 都能通过它调用 8 个工具：
`move`、`look`、`mouth`、`do_skill`、`list_skills`、`stop`、`get_frame`、`get_state`。

工具和桌面面板用的是同一个安全层（`controller.py`）。限速、限时、状态检查都在那里，MCP 绕不过去。

- 传输方式：Streamable HTTP，stateless。每个 POST 自成一体，没有 session。断线重连不用收拾什么。
- 回复是普通 JSON，不用 SSE。原因：Cloudflare quick tunnel 不支持 SSE。
- 动作类工具（`move`、`look`、`do_skill` 等）等动作做完才返回，回复里带新的 state。
- `get_frame` 返回一张 JPEG（`image` 部分，base64）加一段文字，写着宽、高和图片多旧。
- `stop` 永远不排队。一个 `move` 还在等结果时调 `stop`，`stop` 马上返回，那个 `move` 回复 `stopped`。
- 被拒绝的动作（比如机器人坐着）不算 error：`isError` 是 false，JSON 里 `ok:false` 加原因。
  只有工具名不存在、参数格式不对时，`isError` 才是 true。

## 打开它

二选一：

- 在 `duck-bridge.toml` 里写：

  ```toml
  [mcp]
  enabled = true
  ```

- 或者在 app 的 Settings 页里打开。

地址固定是：

```
http://127.0.0.1:8766/mcp
```

端口在 `[mcp] port` 里改。server 只监听 loopback，配置里写别的地址会拒绝启动。

## Token

每个请求都要带：

```
Authorization: Bearer <token>
```

没带或不对，返回 401。

token 从哪来：

- 环境变量 `DUCK_BRIDGE_MCP_TOKEN`。设了就用它。
- 没设，并且是本地模式：每次启动生成一个临时 token。它只显示在 Settings 页里，不写进日志，也不出现在状态信息里。

临时 token 的寿命是"这一次运行"：

- app 启动时生成一次。在 Settings 里把 MCP 关掉再打开，还是同一个 token，配好的 client 不用改。
- 重启 app（或重启 `duck-bridge`）才会换。
- Settings 里点 Show 才显示。显示 20 秒后自己藏起来；MCP 开关、公网开关或 token 来源一变，也立刻藏起来。

token 来自 `DUCK_BRIDGE_MCP_TOKEN` 时，bridge 不会把它交给任何页面。Settings 背后的 `POST /api/mcp-token` 这时回复 `token: null`，`message` 写着 `the token is set in DUCK_BRIDGE_MCP_TOKEN`。MCP 没开时也是 `token: null`。这个接口只回答本机、同源的请求。

token 永远不写进 `duck-bridge.toml`。

生成一个够长的 token：

```sh
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

## 本地例子（Python SDK，已在本机测过）

先启动 duck-bridge，打开 MCP。然后：

```python
import asyncio
import os

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

URL = os.environ.get("DUCK_MCP_URL", "http://127.0.0.1:8766/mcp")
TOKEN = os.environ["DUCK_BRIDGE_MCP_TOKEN"]


async def main():
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with httpx2.AsyncClient(headers=headers, timeout=30, trust_env=False) as http:
        async with streamable_http_client(URL, http_client=http) as (read, write):
            async with ClientSession(read, write) as duck:
                await duck.initialize()
                tools = await duck.list_tools()
                print([t.name for t in tools.tools])
                state = await duck.call_tool("get_state", {})
                print(state.content[0].text)
                moved = await duck.call_tool("move", {"vx": 0.3, "wz": 0.0, "duration_s": 1.0})
                print(moved.content[0].text)


asyncio.run(main())
```

运行：

```sh
export DUCK_BRIDGE_MCP_TOKEN=...   # 用临时 token 的话，从 Settings 页复制
uv run python example.py
```

`trust_env=False` 是为了不让环境里的 HTTP 代理接管 127.0.0.1 的请求。
这个例子用的是 mcp 2.x 和 httpx2（mcp 自带的依赖）。

## 本地模式挡掉什么

`[mcp] public = false`（默认）时：

- Host header 必须是 `127.0.0.1:8766` 或 `localhost:8766`。这是防 DNS rebinding。
- 带 Origin 的请求，Origin 必须是这个 server 自己。别的网页发不进来。
- 带代理或隧道 header 的请求一律 403：`x-forwarded-for`、`x-forwarded-host`、`forwarded`、
  `cf-connecting-ip`、`cf-ray`、`cdn-loop`、`x-real-ip`、`tailscale-*`。
  回复写着：`this server is in local mode; set [mcp] public = true to use it through a tunnel`。

隧道也是从 127.0.0.1 连进来的，所以只看来源地址不够，要看这些 header。

请求体最大 64 KiB，超过返回 413。

## 公网使用

Muse 这类云端 client 连不到你的 localhost。要让它用，需要一条隧道指向 `127.0.0.1:8766`。

**先做这两件事，顺序不能反：**

1. 设一个至少 24 个字符的 token：

   ```sh
   export DUCK_BRIDGE_MCP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
   ```

2. 在 `duck-bridge.toml` 里：

   ```toml
   [mcp]
   enabled = true
   public = true
   ```

`public = true` 而环境变量没设或太短，server 拒绝启动，并说明原因。临时 token 在公网模式下不能用。

公网模式下：

- 不检查 Host（隧道的域名会作为 Host 到达）。
- token 照样必须对。
- 带 Origin 的请求，Origin 必须和 Host 是同一个域名。
- 每一次 `move` 都用更低的上限（见下一节）。
- `list_tools` 里 `move` 的说明写的是公网这组上限（比如前进最多 0.2 m/s、最长 1 s），不是本地那组。模型读到的数和真正执行的一致。本地模式下写的是 `[limits]` 那组。

### 公网模式的上限，以及为什么

默认值（在 `[mcp]` 里改，每一项最多是本地上限的四分之三）：

| | 本地 `[limits]` | 公网 `[mcp]` |
|---|---|---|
| 前进速度 | 0.40 m/s | `public_vx_forward_max = 0.20` |
| 后退速度 | 0.30 m/s | `public_vx_back_max = 0.15` |
| 转向 | 1.00 rad/s | `public_wz_max = 0.60` |
| 单次时长 | 2.0 s | `public_max_duration_s = 1.0` |

为什么要更低：命令从公网来，中间多了隧道和云端，延迟更大，也更不稳定。
发命令的人通常不在机器人旁边，看不到现场。
慢一点、短一点，出错时机器人走不远。

超出上限的值会被压到上限，回复的 `clamped` 里写着改了什么，比如 `"vx 0.4 -> 0.2 m/s"`。

## 有人按了 STOP 以后

面板的 STOP、全局键、终端里的 `stop` 都会让 MCP 进入 10 秒的暂停：

- 这 10 秒里 `move`（速度不为零）、`look`、`mouth`、`do_skill` 都被拒，原因写着还剩几秒。
- `stop`、`get_state`、`get_frame`、`list_skills` 照常。
- `vx` 和 `wz` 都是 0 的 `move` 照常接受：它本身就是一次 stop。
- 面板顶上的 MCP 标签这时显示 `paused N s`。
- 这期间在 Settings 里开始一个 Muse 任务，不会提前结束这 10 秒。

起步 kick 也在这组上限之内。鸭子从站立开始慢走、后退或原地转向时，bridge 会先发一小段前进把步态带起来（本地是 0.4 m/s × 0.3 s）。
公网模式下这段 kick 降到公网上限（默认 0.2 m/s），整个动作连 kick 一起不超过 1.0 s。
0.2 m/s 在仿真里刚好能起步，真机上够不够要首测时确认。起不了步的话，后退和原地转向在公网模式下会没有效果，但不会超速。

### Cloudflare Tunnel

以下命令来自 Cloudflare 官方文档（2026-12-21 查），**未在本机验证**。

**Quick tunnel**（不用账号，适合试一下）：

```sh
cloudflared tunnel --url http://127.0.0.1:8766
```

它会打印一个 `https://xxxx.trycloudflare.com` 地址。MCP 地址是在后面加 `/mcp`：

```
https://xxxx.trycloudflare.com/mcp
```

注意：

- 每次启动域名都会变，Muse 里的 connector 也要跟着改。
- 官方说 quick tunnel 没有可用性保证，只用于测试。
- 官方说 quick tunnel 不支持 SSE。本 server 回复是普通 JSON，不受影响。

**Named tunnel**（固定域名，需要 Cloudflare 账号和一个托管在 Cloudflare 的域名）：

```sh
cloudflared tunnel login
cloudflared tunnel create duck
cloudflared tunnel route dns duck duck.example.com
```

`~/.cloudflared/config.yml`：

```yaml
tunnel: duck
credentials-file: /Users/<you>/.cloudflared/<tunnel-UUID>.json
ingress:
  - hostname: duck.example.com
    service: http://127.0.0.1:8766
  - service: http_status:404
```

运行：

```sh
cloudflared tunnel run duck
```

MCP 地址：`https://duck.example.com/mcp`。

### Tailscale Funnel

以下命令来自 Tailscale 官方文档（2026-12-21 查），**未在本机验证**。需要先装好 Tailscale，并在 tailnet 里允许 Funnel。

前台运行（Ctrl+C 结束）：

```sh
tailscale funnel 8766
```

后台运行，重启后还在：

```sh
tailscale funnel --bg 8766
```

关掉：

```sh
tailscale funnel --bg 8766 off
# 或者清掉全部 Funnel 配置
tailscale funnel reset
```

查看状态：`tailscale funnel status`。

MCP 地址是 `https://<机器名>.<tailnet 名>.ts.net/mcp`。Funnel 对外只开 443、8443、10000 端口，本地的 8766 不会直接暴露。

## 在 Muse 里创建 custom connector

**先说清楚：Muse app 的 custom connector 没有可读的官方文档。** 下面全部来自第三方文章，**未验证**。

有两种说法，互相冲突：

- **说法 A（sprites.ai、parallel.ai、shipwithmuse.live）：** app 里没有填 URL 的设置页。
  在聊天里让 Muse 创建一个 connector，把 server URL 给它。它会问传输方式和鉴权方式。**未验证。**
- **说法 B（anythingmcp.com）：** Settings → Connectors → Add custom connector。**未验证。**

不管哪种，要填的东西是一样的：

- URL：公网 HTTPS 地址，**以 `/mcp` 结尾**，例如 `https://duck.example.com/mcp`。
- 传输方式：**Streamable HTTP**。
- 鉴权：**Bearer token**，就是 `DUCK_BRIDGE_MCP_TOKEN` 的值。

**token 只在 Muse 弹出的凭据输入框里输入，绝对不要贴进聊天。** 聊天内容会被保存，也会被模型读到。
如果不小心贴了，马上换一个新 token，重启 duck-bridge。

localhost 地址在 Muse 里用不了。Meta 的云要能访问到这个 URL，所以必须先走上面的隧道。

**Muse 会不会显示工具结果里的图片，没有确认。** 没有任何来源提到这一点。
如果 Muse 不认 `get_frame` 的图片部分，它仍然能读到文字部分（宽、高、图片多旧），但看不到画面。

## 内置的 Muse runner

不经过 MCP server，也不需要隧道：app 自己调 Meta 的 Model API，工具在本机执行。

- 在 Settings 的 Muse 卡片里输入一句话，点 Start。命令行是 `duck-bridge --muse "instruction"`。
- API key 从环境变量 `MODEL_API_KEY` 读（app 从 `~/.duck-bridge.env` 读），不写进配置文件。
- key 会发到 `[muse] base_url`（文字）和 `voice_url`（语音）。这两个地址只接受 `https://` / `wss://`；`http://` / `ws://` 只在主机名正好是 `127.0.0.1`、`::1`、`localhost` 时接受（本机的假服务端）。地址按 URL 解析，不是看前缀：`http://127.0.0.1.example.com` 会被拒绝。带用户名密码的地址也拒绝。
- 模型在 Settings 里改，或 `[muse] model`。`max_turns`（默认 30）轮以后自己结束。
- "Show Muse the camera" 打开时，每个动作之后发一张最新的画面给模型，历史里只留最近两张。图片用 OpenAI 的 `image_url` + base64 格式。Meta 收不收这个格式**没有确认**。被 400 拒绝时，runner 会去掉图片重试一次，这次运行不再发图，日志里有一条 note。
- Start voice 开语音会话（`muse-realtime-voice-1.0`）。语音模型把工具调用交给 `[muse] model`。语音链路的工具结果只能是文字，所以这时模型看不到画面，只能读状态。会话最长 60 分钟。
- 面板的 STOP、全局键、终端里的 `stop`、Stop Muse 都会结束它，并先把鸭子停下。
- `--muse` 命令行模式没有面板。停它用 Ctrl-C，或全局 STOP 键（启动时会打印它有没有生效）。
- 用的是同一组工具和同一个安全层，走本地上限。发给模型的工具说明里写的就是这组上限的数字。
- 语音要可选依赖：终端模式先跑 `uv sync --extra voice`。`scripts/make-mac-app.sh` 已经替 app 装好。
- 开始一个 Muse 任务不会清掉 STOP 之后 MCP 的 10 秒暂停。bridge 正在关闭时不会开始新任务。

## 首次接通

- [ ] 本地先通：`[mcp] enabled = true`，启动，跑一遍上面的 Python 例子。
- [ ] 例子能列出 8 个工具，`get_state` 有回复，`move` 真的动了。
- [ ] 要上公网：先设 `DUCK_BRIDGE_MCP_TOKEN`（至少 24 个字符），再设 `[mcp] public = true`，重启。
- [ ] 开隧道（Cloudflare 或 Tailscale），记下 `https://.../mcp`。
- [ ] 用 Python 例子连一次公网地址（把 `DUCK_MCP_URL` 设成它），确认能通。
- [ ] 不带 token 再试一次，应该是 401。
- [ ] 在 Muse 里创建 connector，token 只在凭据框里输入。
- [ ] 让 Muse 先调 `get_state` 和 `get_frame`，看它能不能读到状态、能不能看到图片。
- [ ] 机器人旁边留一个人。面板上的 STOP 一直可用。
