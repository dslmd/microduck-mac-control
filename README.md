# Duck Bridge

Mac 上的 Microduck 连接器。让只会看屏幕点鼠标的模型（Skydive）和会调工具的模型（Muse）都能开鸭子。所有指令都过同一个安全层。

三条路，同一只鸭子：

| 谁来开 | 走哪条路 | 说明 |
|---|---|---|
| Skydive（看屏幕、按键） | Duck Bridge 窗口 | [SKYDIVE.md](SKYDIVE.md) |
| Muse app 或任何 MCP 客户端 | MCP server（streamable HTTP + Bearer token） | [MUSE.md](MUSE.md) |
| Muse 的 Model API（文字或语音） | app 里自带的 Muse runner | [MUSE.md](MUSE.md) 末尾，下面"Muse" 一节 |

## 装成 Mac app

需要 [uv](https://docs.astral.sh/uv/)。Python 3.12 由 uv 自己准备。

```bash
scripts/make-mac-app.sh
```

会在 `~/Applications` 里生成 `Duck Bridge.app`，双击启动。它是这个目录的启动器，挪了目录要重新生成。脚本会顺带跑一次 `uv sync --extra voice`，所以 app 里语音能用。日志在 `~/Library/Logs/duck-bridge.log`。启动失败时会弹一个提示说明原因（配置写错、已经开着一个、窗口组件缺失）。

连不上配置里的鸭子时，app 不退出：它在内置的假鸭子（`fake`）上起来，什么真东西都不会动。主界面顶上有一个橙色提示 `FAKE ROBOT · <地址> unreachable`，鼠标停在上面能看到完整原因。去 Settings 里改好地址再 Connect。配置文件不会被改。

从 Finder 启动的 app 读不到终端里的环境变量。密钥放在 `~/.duck-bridge.env`，启动器会读它：

```bash
MODEL_API_KEY=...            # Meta Model API 的 key，Muse 用
DUCK_BRIDGE_MCP_TOKEN=...    # MCP server 的 token，公网模式必须有
```

```bash
chmod 600 ~/.duck-bridge.env
```

密钥只从环境变量读，不进 `duck-bridge.toml`，不进 app 包。

### 窗口里有什么

- **主界面**：左边鸭子的画面，右边状态、走、头、身体、skill、输入框、STOP。每个按钮一个单键。
- **Settings**（右上角）：
  - Connection：连仿真、练习模式（不连鸭子）、还是真机 IP。换的时候先停下当前这只。
  - Connection：新地址要先连上才写进配置。连不上时回到原来那只，配置不变，并写明原因。原来那只也连不上时，落到假鸭子上，主界面顶上出提示。
  - Button speeds：按一下走多快、多久。每个数字旁边写着它的上限。超过上限的数字变红，Save 直接拒绝，bridge 那边也拒绝。等于上限可以。
  - Keys：全局 STOP 键是否生效，没生效时写着原因和要加权限的程序。还有 ESC、SPACE 停鸭子，BACKSPACE 回主界面。
  - MCP server：开关、是否走隧道、地址、token。点 Show 看临时 token，20 秒后或 MCP 状态一变就自己藏起来。token 来自 `DUCK_BRIDGE_MCP_TOKEN` 时页面不显示它，只说明它在环境变量里。
  - Muse：模型、要不要给它看画面、输入一句指令让它开、语音会话、运行日志。

Settings 里的改动写回 `duck-bridge.toml`，注释和其他内容不动。Settings 页面里按字母键不会开鸭子，顶上会提示回主界面；BACKSPACE 回主界面。bridge 没响应时，右上角变红写 `no bridge`，卡片变暗。

## 从终端运行

```bash
uv run duck-bridge --target sim
```

`--target` 可以是：

| 值 | 连到哪 | 说明 |
|---|---|---|
| `sim` | 本机的 duck-sim（robotd 的 unix socket） | 功能最全 |
| `<ip>` | 真机的 netpadd（UDP 4210） | 备用后端。只能走、转、张嘴、按键绑定的 skill。不能转头，没有画面，看不到几种模式（见下） |
| `fake` | 不连任何东西 | 试界面和命令用 |

不写 `--target` 时用 `duck-bridge.toml` 里 `[app] target` 的值。

起来以后：Mac 上弹出 Duck Bridge 窗口；同一个界面的网页版地址打印在终端里（默认 `http://127.0.0.1:8765/`，只监听本机）；终端里可以直接打命令（`help` 看列表）。

| 开关 | 作用 |
|---|---|
| `--no-window` | 不弹窗口，只起网页版（非 Mac 默认如此） |
| `--no-panel` | 只要终端 |
| `--port 9000` | 换面板端口 |
| `--mcp` | 这次运行打开 MCP server |
| `--muse "走到黄球前面"` | 让 Muse 执行这一句，做完退出（要 `MODEL_API_KEY`）。这个模式没有面板，停它用 Ctrl-C 或全局 STOP 键 |
| `-c "fwd" -c "state"` | 跑完这几条命令就退出 |

终端模式连不上鸭子时直接报错退出，不会落到假鸭子上。

终端里打 `stop`（或 `s`、`x`、`halt`）和面板上的 STOP 一样：停鸭子，结束 Muse 和语音，MCP 的动作指令停 10 秒。

终端模式要用语音（Settings 里的 Start voice），先装可选依赖：

```bash
uv sync --extra voice
```

没装时 Start voice 会报错并说明这条命令。文字 Muse 不需要它。

### `--muse` 模式怎么停

`--muse` 不开面板，所以没有 STOP 按钮。启动时会装上全局 STOP 键，并打印它是否生效；没生效时打印原因。终端里还会打印 `Ctrl-C stops the duck and leaves.`。两种停法：

- 按全局 STOP 键：和面板上的 STOP 一样，鸭子停，Muse 结束，MCP 的动作指令停 10 秒。
- Ctrl-C：先发 stop，再退出。全局键没生效时，只有这一种。
### 全局 STOP 键

默认 `Ctrl+Option+Cmd+S`，任何窗口在前台都有效。要在系统设置 › 隐私与安全性里把 Duck Bridge（或运行它的终端）加进**辅助功能**和**输入监控**，然后重开。如果加了还是 off，把提示里写的那个 Python 程序路径也加进去：macOS 可能认的是 app 启动的 Python，不是 app 本身。这个路径会写在日志和 Settings 的 Keys 卡片里。

在终端里运行时，Mac 上用 Quartz 的 event tap 只听不拦，不用 pynput。这时 macOS 认的是终端 app。

生效时窗口右上角显示 `Global stop ⌃⌥⌘S`，没生效时显示橙色的 `Global stop off`，原因写在 Settings 里。bridge 会向系统确认权限，没权限就如实显示 off。在 `[panel] stop_hotkey` 里改键；不要用 `Ctrl+Space` 这类系统已经占用的组合（会切输入法），启动时会提醒。

### 命令

```
fwd            前进（默认 0.3 m/s，1 s）
fwd 0.2 1.5    前进 0.2 m/s，1.5 s
back / left / right
move 0.3 0.8 2 线速度 角速度 时长
look 30 10     头转到左 30°、上 10°
up / down / lookleft / lookright / center
mouth open | close
do yes         跑一个 skill
sit            坐下 / 站起
pick           地面拾取
stop           随时可用（s、x、halt 也行）。和面板 STOP 一样会结束 Muse，并让 MCP 动作停 10 秒
state / skills
```

## 仿真

仿真在官方 repo 里，不在这个项目里。需要 `microduck` 和 `microduck_rl` 两个 checkout、Rust、uv。

```bash
cd ~/Pollen/microduck
scripts/duck-sim up
```

没有显示器或不要窗口时加 `DUCK_SIM_VIEWER=0`。细节和踩过的坑在 NOTES.md 第 8、11 节。

## 配置

`duck-bridge.toml`，放在当前目录或用 `--config` 指定。常用的几项可以在 Settings 里改。密钥不放这里，只从环境变量读：`MODEL_API_KEY`、`DUCK_BRIDGE_MCP_TOKEN`。

速度和时长的上限写死在代码里：前进 0.40 m/s、后退 0.30 m/s、转向 1.0 rad/s、单条指令 2 s。配置里可以调低，调高会拒绝启动。

`[defaults]` 里按钮的默认值高于上限时，按钮实际按上限走，主界面上显示的也是这个数。Settings 里保存高于上限的值会被拒绝。

`[muse] base_url` 和 `voice_url` 会带着 API key 出去，所以只接受 `https://`（语音 `wss://`），或者只发到本机（主机名正好是 `127.0.0.1`、`::1`、`localhost`）的 `http://`（`ws://`）。带用户名密码、没有主机、端口不是数字的 URL 都拒绝。

`[app] target` 写的是 IP 时，bridge 会拒绝明显不是一台鸭子的地址：`0.0.0.0` 这类未指定地址、组播、保留地址、`255.255.255.255`。子网广播（比如 `192.168.1.255`）认不出来，因为不知道子网掩码。

## MCP server

默认关。在 Settings 里打开，或 `[mcp] enabled = true`，或 `--mcp`。地址 `http://127.0.0.1:8766/mcp`，8 个工具和 DuckLink 一一对应：`move`、`look`、`mouth`、`do_skill`、`list_skills`、`stop`、`get_frame`、`get_state`。动作类工具等动作做完才返回，带着新状态。`get_frame` 返回图片。

- 永远只监听本机，永远要 Bearer token。没设 `DUCK_BRIDGE_MCP_TOKEN` 时每次启动生成一个临时的，在 Settings 里看。这个临时 token 整个运行期间不变，在 Settings 里关掉再打开 MCP 也不变，配好的客户端不用重配；重启 app 才换。token 来自环境变量时，Settings 和 `/api/mcp-token` 都不会把它给出去。
- 要让 Muse app 从外面连，用隧道指到这个端口，并设 `[mcp] public = true`。这时必须有环境变量里的 token（至少 24 个字符），而且每个 `move` 都按更低的上限执行：默认 0.20 m/s、后退 0.15、转向 0.60 rad/s、最长 1.0 s，并且永远不超过本地上限的四分之三。起步 kick 也按这组上限。
- `public = false` 时，带隧道或代理痕迹的请求一律拒绝。所以不会出现"悄悄暴露到公网但没降档"。
- 你在面板上按 STOP（或全局键，或终端里打 `stop`）之后，MCP 来的动作指令 10 秒内全部拒绝。`stop`、读状态、速度为零的 `move`（它就是一个 stop）照常。这 10 秒里在 Settings 里开始一个 Muse 任务，不会把这 10 秒清掉。
- 工具说明里写的速度和时长上限，是这次真正生效的那组：公网模式下就是公网那组更低的数。

隧道命令和在 Muse 里建 connector 的步骤见 [MUSE.md](MUSE.md)。

## Muse

在 Settings 的 Muse 卡片里输入一句话，点 Start。Muse 用同样的 8 个工具开鸭子，每一步写在日志里。STOP 会同时结束它。

- 文字：OpenAI SDK 接 `https://api.meta.ai/v1`，Chat Completions 的 tool calling。模型在 `[muse] model` 里改（如 `muse-spark-1.3`、`muse-ember-1.1`）。一轮里多个工具调用按顺序一个个执行。最多 `max_turns` 轮。
- 语音：`muse-realtime-voice-1.0`，server-side delegation（语音模型把工具调用交给 `[muse] model`）。要麦克风权限。语音链路的工具结果只能是文字，所以语音模式下模型看不到画面。
- 任何结束方式（做完、到轮数、出错、被停）最后都会发一次 stop。

没在 Meta 的真服务上跑过，只对着本机的假服务端测过协议。没确认的地方列在 NOTES.md 第 14、15 节。

## 安全层做了什么

- 每条运动指令都有时长，最长 2 s，到时归零。
- bridge 自己以 30 Hz 发速度。上层不用维持，也维持不了。
- `stop` 不排队，任何时候都立刻执行，最多等 0.25 s 就返回。它把速度归零并合上嘴，还没发出去的 skill 一并取消。它不是急停：policy 还在平衡，已经发给鸭子的 skill 会跑完。
- 速度为零的 `move` 等同于 `stop`，任何状态下都不会被拒。
- 5 s 没有新指令后，bridge 什么都不发（头也不再保持，之后只有新的 `look` 才会再动头）。这个 5 s 在配置里只能调短。
- NaN、inf、超大整数、零或负的时长，直接拒绝。
- 摔倒、断链、状态过期、policy 没在走（DISABLED，包括固件报 `held`）、坐着、autonomous 开着、skill 没跑完时，拒绝走路并说明原因。
- 被拿起（`picked_up`）默认**不**拦走路：鸭子放在支架上时这个标记可能一直亮着，拦了就没法在支架上测。这时状态显示 HELD，但走路键照常可用。只有两种情况会拒绝：固件把 policy 切到了 `held`，或者配置里设了 `[safety] refuse_when_picked_up = true`。
- 走到一半摔倒、断链、坐下、autonomous 被打开，立刻中止。被拿起按上一条的规则：默认不中止。bridge 自己卡住超过 0.3 s，醒来后中止而不是接着走。
- skill 从请求那一刻起就占住鸭子，期间的 `move` 和别的 skill 都被拒。
- 面板、全局键或终端 `stop` 的 STOP 同时结束 Muse runner 和语音会话，并让 MCP 来的动作指令停 10 秒。
- 关闭时 bridge 先拒绝一切新指令（只收 stop），再发 stop，然后关各部分。关闭过程中不会有新的动作或 Muse 任务开始。
- 公网来的指令（MCP 公网模式）走更低的一档上限，kick 也一样。
- Ctrl-C、`kill`、关窗口、Cmd-Q，bridge 都会先发 stop 再退出。进程被硬杀时，robotd 自己的 500 ms deadman 会停下鸭子（两种都在仿真里测过）。
- 只发速度、头部目标、嘴、skill 名字。不发关节指令，不碰固件和 policy 配置。UDP 包里 Select 键永远是 0。

从静止起步时，速度太低、后退、原地转这三种情况鸭子迈不开腿（仿真实测）。bridge 会先用 0.4 m/s 前进 0.3 s 把步态带起来，再执行指令。这一小段算在时长和速度上限里，结果里会写明。副作用：转向会前漂 8–10 cm，后退 1 s 净退只有约 2 cm。

## UDP 后端看不到的东西

netpadd 的回包里没有模式信息，所以走 `--target <ip>` 时 bridge 不知道下面三件事。状态里会一直带一条 warning。

- **roller 模式**：鸭子会用更宽的摇杆范围（前进 0.6 m/s），bridge 算出来的满杆就超过 0.4 了。用 UDP 后端前确认不在 roller 模式。
- **soccer 模式**：LB / RB 会变成踢腿，不管绑定的是什么。所以绑在 LB / RB 上的 skill（默认是 `yes`、`no`）默认不可用。确认 soccer 模式关着以后，在配置里设 `[udp_pad] allow_bumpers = true`。
- **autonomous 模式**：bridge 没法拒绝，会和 autod 抢着发速度。用之前在官方 console 里关掉。

`[udp_pad]` 里的 `vx_max` 等是鸭子自己的摇杆范围，不是限速。限速在 `[limits]`。这几个值低于官方值时 bridge 拒绝启动，因为范围写小了摇杆反而推得更满。

## 测试

```bash
uv run pytest           # 单元测试，不需要仿真
uv run pytest -m sim    # 对着 duck-sim 的集成测试，约 30 s
```

界面的按键测试（像 Skydive 那样一下一下按，需要 Node 和 Playwright）：

```bash
uv run duck-bridge --target fake --no-window --port 8771 < /dev/null &
```

```bash
node tests/e2e/panel_e2e.js http://127.0.0.1:8771/
```

这个测试会在 Settings 里改一次速度再改回来，会动到 `duck-bridge.toml` 里数字的写法（`0.30` 变 `0.3`）。它还会用 Playwright 拦掉 `/api/stop` 来模拟 STOP 没送到，改写 `/api/state` 来假装 Muse 在开。

## Mac 上要你验证的

开发环境是 Linux，没有 Mac。下面这些只用替身模块测过流程，没在真的 macOS 上跑过。**这是整个项目里最没把握的一块。**

1. `scripts/make-mac-app.sh` 跑通，`~/Applications/Duck Bridge.app` 能双击启动。
2. Dock 里是鸭子图标，只有一个图标，菜单栏写 Duck Bridge 而不是 Python。
3. 窗口界面完整，没有白边和滚动条。按 `W`、`空格`、`Enter` 后打字都正常。点右上角 Settings 能进去，`‹ Controls` 能回来。
4. 退出：关窗口、`Cmd+Q`、Dock 里右键退出，三种都试。鸭子在走的时候退出，它应该马上停（日志里有 stop）。
5. 全局 STOP 键：给权限后右上角出现组合键；切到别的 app 按它，Last 变成 `STOP (hotkey)`。没给权限时显示 `off`。权限是加给 `Duck Bridge` 还是 `python`，以系统弹出来的名字为准；只加 Duck Bridge 不行时，再加 Settings 里写的那个 Python 路径，记下哪种管用。
5b. 终端里 `uv run duck-bridge --target fake`：全局键走 Quartz event tap。给终端 app 权限后能用，切到别的 app 按它能停。
5c. 把仓库放进带空格、引号、`$` 的目录（比如 `~/Bob's "duck" $x`），重新生成 app，双击能启动；再把目录挪走，双击应该弹出"找不到目录"的提示，路径原样显示。
6. Settings 里换 target、开关 MCP，`duck-bridge.toml` 跟着变，注释还在。
7. `~/.duck-bridge.env` 里的 key 被读到：Muse 卡片右上角不再是 `no key`。
8. 语音：点 Start voice，系统问麦克风权限，能听到 Muse 说话。
9. `--target sim` 加 `DUCK_SIM_CAMERAS=a` 起的仿真：左边有画面，按 `V` 有深度格。

哪一条不对，把 `~/Library/Logs/duck-bridge.log` 发给我。

## 真机首测

鸭子没到，下面这些都没在真机上验证过。**首测时鸭子放在支架上，脚离地。**

连接

1. `robotctl configure` 里开 `[netpadd] enabled`。注意：开了以后蓝牙手柄会停用。确认 roller、soccer、autonomous 三个模式都关着。
2. `uv run duck-bridge --target <ip> -c state`，确认 connected、policy、电量有值。
3. 记下链路延迟（`link_rtt_ms`）。netpadd 300 ms 收不到包就停步，延迟抖动接近这个数就会走走停停。

在支架上

先看 `state`。脚离地时固件的拿起检测可能一直亮着（NOTES.md 第 6 节，没确认）。只是 `picked_up` 亮着时，状态显示 HELD，但 bridge 照常走路（默认 `refuse_when_picked_up = false`）。如果固件把 policy 切成了 `held`，bridge 会拒绝走路，腿不会动。这时 4–8 做不了，改成：人扶着鸭子站在地上，手不离开。

4. `fwd`：腿动 1 s 后自己停。
5. `move 0.3 0 2`，中途 `stop`：立刻停。
6. 走的时候拔掉 Mac 的 Wi-Fi：300 ms 内停步，约 2 s 后坐下。
7. 走的时候 Ctrl-C 杀掉 bridge：同上。
8. `left` / `right`：方向对不对（正 = 左转）。
9. `mouth open` / `mouth close`。
10. `sit` 两次：坐下、站起。坐着时 `fwd` 被拒。
11. `do excited`、`pick`。确认 soccer 模式关着后开 `allow_bumpers`，再试 `do yes`、`do no`。
12. 把鸭子从支架上拿起来：状态变 HELD。记下 policy 有没有变成 `held`。变了，`fwd` 被拒；没变，`fwd` 照走（默认规则）。想让拿起就拒绝走路，设 `refuse_when_picked_up = true`。

经 MCP 和 Muse（还在支架上，或人扶着）

- 本地 MCP：用 MUSE.md 里的 Python 例子调 `get_state`、`move`、`stop`。
- 面板上按 STOP 后，MCP 的 `move` 10 秒内被拒。
- Muse runner：给一句很小的指令（"张嘴再闭上"），看日志里的工具调用。确认图片格式 Meta 收不收（日志里没有 "without pictures" 的 note 就是收了）。
- 公网模式：`fwd` 等价的 `move` 在 0.2 m/s 的 kick 下能不能起步。起不了步就只在本地模式用，或者接受公网模式下只能前进。

落地以后（周围留 1 m 空地，手放在鸭子旁边）

13. 重新量起步门槛：`fwd 0.15 2`、`fwd 0.2 2`、`back 0.3 2`、`left 1.0 2`，不带助推各走一次（`[kick] enabled = false`）。仿真里 0.2 以下不走、后退和原地转不动，真机可能不一样。
14. 按量出来的结果调 `[kick]` 和 `[defaults]`。
15. 量按钮默认动作的实际位移：前进 1 s 走多远，转 1 s 转多少度，转向时前漂多少。
16. 推倒（在软垫上）：状态变 FALLEN，运动被拒。

还没有的

- 真机的摄像头画面和 ToF：要等 WebRTC 后端（走 duck-gateway 9443，Noise 握手）。UDP 后端拿不到。
- 真机的转头：同上。
