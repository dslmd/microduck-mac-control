# 用 Skydive 开鸭子

Skydive 只会看屏幕、点鼠标、按键。它开的不是鸭子，是 duck-bridge 的面板：一个本地网页。每个按钮是一个带时长的动作，点一下或按一下键就够，不需要按住。

## 准备

1. 起 bridge：

   ```bash
   uv run duck-bridge --target sim
   ```

   在 Mac 上会直接弹出 Duck Bridge 窗口。也可以先跑一次 `scripts/make-mac-app.sh`，以后双击 `Duck Bridge.app` 启动。终端里同时会打印面板地址（默认 `http://127.0.0.1:8765/`），用浏览器打开是同一个界面。

2. 窗口至少 1280×800，越大越好。界面不滚动、不弹窗，整体按窗口大小等比缩放。先自己按一下 `W` 确认鸭子动。

3. 让 Skydive 看到这个窗口，把下面"给 Skydive 的说明"整段贴给它，后面接你的任务。

## 你自己手里的停止键

| 方式 | 什么时候能用 |
|---|---|
| 面板上的红色 STOP，或 `空格` / `Esc` | Duck Bridge 窗口在前台时 |
| 全局热键 `Ctrl+Option+Cmd+S` | 任何窗口在前台时 |
| 关掉 Duck Bridge 窗口，或 `Cmd+Q` | 任何时候。bridge 先发 stop 再退出 |

全局热键在 macOS 上要给 Duck Bridge（或运行它的终端）两项权限：系统设置 › 隐私与安全性 › **辅助功能** 和 **输入监控**，然后重开。加了还不生效，就把 Settings 的 Keys 卡片里写的那个 Python 程序路径也加进去。生效时窗口右上角显示 `Global stop ⌃⌥⌘S`。显示橙色的 `Global stop off` 就是没生效，原因在 Settings 里。bridge 会向系统确认权限，不会在没权限时显示成生效。让 Skydive 开之前，自己先切到别的窗口按一次试试。

空格在输入框里也能停：框是空的，或者有东西在开（鸭子在动、页面在等一条指令的结果、Muse 或语音在开），空格就是 STOP。只有什么都没在开、框里已经有字时，空格才是普通空格。这时 STOP 按钮上的 `SPACE` 键帽会被划掉。`Esc` 任何时候都是 STOP。

你按了 STOP 之后，经 MCP 来的动作指令 10 秒内被拒，自带的 Muse runner 和语音直接结束。

STOP 没送到时，页面会再发两次（一共三次）。每次只等 0.6 秒，按下后 STOP 的小字先变成 `sending STOP…`。三次都没回音（约 2 秒），状态大字变成 `STOP FAILED`，旁边出现一条红底白字：`STOP NOT DELIVERED. Use the global stop key ⌃⌥⌘S or switch the robot off.`（全局键没生效时不写那个组合键）。这时别等，用全局键或鸭子自己的开关。之后有一次 STOP 送到了，或者 bridge 报告了一条更新的 STOP 结果，或者鸭子明显静止 10 秒，这条才会消失。

STOP 按钮永远不会画成不可用。它下面的小字说明现在的情况：`stands still at once`；skill 在跑时 `a running skill finishes first`；STOP 没送到时 `not delivered · press again`；连不上鸭子时 `cannot reach the robot`；bridge 没响应时 `the bridge is not answering`。

STOP 不是急停。它把速度归零，鸭子继续站着平衡。已经开始的 skill（比如翻滚）会做完。真要断电，用鸭子自己的开关。

## 面板上有什么

最上面一条：连接对象（Target）、警告、有没有别的"大脑"在开（Muse、语音）、MCP（`off`、`on`、`on · public`，你按 STOP 之后的 10 秒里是 `paused N s`）、全局热键、链路延迟、电量、Settings。app 启动时连不上鸭子，警告里第一条是 `FAKE ROBOT · <地址> unreachable`：现在开的是假鸭子，什么真东西都不会动。左边是鸭子摄像头的画面（已转正）。右边从上到下：

- **状态**：一个大字。`IDLE` 可以下指令；`MOVING` / `BUSY` 正在执行，小字最后是 `· wait`，等；`SITTING` 坐着，按 `T` 站起；`HELD` 被拿起（小字写着能不能走：`walking still allowed` 或 `put it down first`）；`DISABLED` policy 没开，按 `E`；`FALLEN` 摔倒了，要人扶，深红色；`OFFLINE` 连不上鸭子；`NO BRIDGE` bridge 没在跑。
- **Last #n**：上一条指令和结果。n 每条指令加一，用来确认"我刚才那一下生效了"。执行中这一行变成 `Now: … running`，下面写 `Wait for IDLE. STOP halts it at once.`（走路）或 `Wait for IDLE. STOP cannot cut a skill short.`（skill）。`OFFLINE`、`FALLEN` 时，出事之前的那条结果是灰色的，比如 `ok (before OFFLINE)`，不再是绿色的 OK。
- **提示行**（Last 下面那行）：
  - 按了一个当前不能用的键或按钮：`Not sent: <指令> · <原因>`，红色。比如 `Not sent: up · busy with lookleft. Wait for IDLE.`、`Not sent: enable · the policy is already running.`
  - 指令发出去了但 bridge 没及时回答：`No answer: <指令> may still run. Watch the state.`，橙色。它可能还是执行了，看状态。
  - 提示 6 秒后自己消失；状态大字变了、或者有了更新的结果，也会立刻消失。所以旧提示不会盖住后来的 FALLEN 或 OFFLINE 说明。
- Policy 标签、嘴。头的角度在 Head 那一格里（`centered` 或 `left 15° · up 5°`，转动中标签从 `HEAD IS` 变成 `HEAD TURNING TO`）。`OFFLINE` 时 policy、嘴、头、电量都显示 `?`，因为鸭子上一次说的已经不算数。`NO BRIDGE` 时 MCP 和全局键也显示 `?`。
- **按钮**，每个上面的白色键帽写着它的键。不能用的按钮是实心的深色块，带斜纹，字和键帽都变暗。它还能点：点一下或按它的键不会发任何指令，只在提示行写出 `Not sent: … · 原因`。卡片标题旁边也会用橙色写原因，比如 `stand up first (T) to walk`、`the robot has fallen`、`autonomous mode is on and would fight the bridge`。
  - 执行中除了 STOP 和 Depth Grid 都不能用。
  - 坐着时不能走、不能跑 skill，`T` 写着 `then walk and skills`。
  - 走路键和 skill 能不能用，由 bridge 判断，和它真会不会拒绝一致。被拿起本身默认不挡走路。
  - `E` 只在 `DISABLED` 和 `FALLEN` 时能用。摔倒时它下面写着橙色的 `only after a person has lifted it`。
  - 断链时除了 STOP 和 Depth Grid 全部不能用。
- 画面：断链时画面变暗，写着 `Old picture`，左下角是 `Stale · last frame, not live`。画面停了不更新时写 `Camera frozen`。
- **Skills**：最多 18 个，每个一个键。更多的没有按钮，顶上会有一条警告，用输入框 `do NAME`。
- **输入框**：要按钮没有的速度或时长时用。

Settings 是给你用的，不是给 Skydive 用的。说明里已经告诉它不要点。

| 键 | 动作 | 默认 |
|---|---|---|
| `W` | 前进 | 0.3 m/s，1 s，约 10 cm |
| `S` | 后退 | 1 s，只退约 2 cm |
| `A` / `D` | 左转 / 右转 | 1 s，约 25°，同时前漂约 8–10 cm |
| `I` `K` `J` `L` | 头：上、下、左、右 | 每次 15° |
| `U` | 头回正 | |
| `O` / `P` | 张嘴 / 闭嘴 | |
| `G` | 地面拾取 | 约 3 s |
| `T` | 坐下 / 站起 | |
| `E` | 启动 policy | DISABLED 时用 |
| `V` | 深度格开关 | 8×8，单位 cm，叠在画面中间。上面一行是远处，下面一行是脚前的地面。数字本身带颜色：红近、绿远。`∞` 是量程内没东西，空格是没读数。画面顶上有一行说明；数据超过 1 s 没更新时会写 `N s old` |
| `1`–`0`，再往后是字母 | 各个 skill | 键写在按钮上 |
| `空格` / `Esc` | STOP | |
| `Enter` | 光标进输入框；再按一次发送 | 光标在框里时按钮上的键帽变淡，框的标题变成黄色的 `Typing`，后面写着这时哪些键做什么（比如 `keys go into the box · ESC stops the robot`） |

位移和角度是仿真里量的，真机要重新量。

输入框的写法：

```
fwd 0.2 1.0      前进 0.2 m/s，1 s
back 0.3 2       后退，2 s（约 10 cm）
left 0.8 0.5     左转 0.8 rad/s，0.5 s
move 0.3 0.5 2   边走边转：线速度 角速度 时长
look 30 10       头转到左 30°、上 10°
do yes           跑一个 skill
```

超出上限的数会被压到上限（前进 0.4 m/s，后退 0.3 m/s，转向 1.0 rad/s，时长 2 s），结果里会写 `capped`。

## 给 Skydive 的说明

下面这段是给模型看的，用英文写，因为面板上的字是英文。

```
You are driving a small walking robot (a duck) through a window called Duck Bridge.
The left side of the window is the robot's camera. The right side is the controls.

How to act:
- One key press or one click is one complete action. Never hold a key. Never press two keys at once.
- Before each action, read the big status word. Act only when it says IDLE.
  MOVING or BUSY means wait and look again.
- A button drawn as a dark, striped tile with dim text is not available right now.
  Pressing it sends nothing. A red line "Not sent: <command> · <reason>" appears under "Last",
  and the card title next to it says the reason in orange. Do what the reason says, or wait.
- A red line goes away by itself after about 6 seconds, or as soon as the status changes.
- An orange line "No answer: <command> may still run. Watch the state." means the press may
  still have worked. Do not press again. Wait and read the status.
- After each action, wait until the status is IDLE again, then read the line "Last #n".
  The number goes up by one for every action. "OK" means it ran. "FAILED" comes with the reason.
  Then look at the camera again before deciding the next action. The picture has changed.

Other status words:
  SITTING   press T once to stand up, then wait for IDLE.
  DISABLED  press E once, then wait for IDLE.
  HELD      someone is holding the robot. Do nothing and tell the user.
  FALLEN, OFFLINE, NO BRIDGE   press ESC once, stop acting, and tell the user.
  When the status is OFFLINE or NO BRIDGE, values shown as "?" are unknown, and the camera
  picture is old. Do not decide anything from it.

If the status word reads "STOP FAILED" and a white-on-red line "STOP NOT DELIVERED" appears, the robot may still be moving.
Stop acting at once and tell the user. Do not press anything else.

Keys (also printed on every button, on its white key cap):
  W forward   S back   A turn left   D turn right      (each is one short move, about 1 second)
  I look up   K look down   J look left   L look right   U head to center
  O open mouth   P close mouth   G pick up from the ground   T sit down / stand up   E enable
  V depth grid on/off (numbers are centimetres to whatever is ahead; top rows are far,
    bottom rows are the floor just ahead; red is near, green is far; "∞" means nothing in range)
  Number and letter keys shown under Skills run that skill once.
  ESC: STOP. It always works. SPACE also stops, except while you are typing a command
  and nothing is moving: then SPACE types a space. To be sure, use ESC.

What the moves really do:
- W moves about 10 cm forward. To go further, press W again after IDLE.
- A and D turn about 25 degrees and also drift about 10 cm forward. Do not turn when something is close ahead.
- S only backs up about 2 cm. To back up about 10 cm, press ENTER, type: back 0.3 2  and press ENTER.
- The head keys move the camera, not the body. Press U to look straight again before walking.

Typing a command: press ENTER, type it, press ENTER. While the cursor is in the box, letter keys do not drive.
  fwd SPEED SECONDS    back SPEED SECONDS    left SPEED SECONDS    right SPEED SECONDS    look YAW PITCH
  Example: fwd 0.2 1.5

Safety rules:
- If the camera shows an edge, a drop, a person's hand, or anything closer than 20 cm ahead, press ESC and do not walk forward.
- If the camera area says "No camera", "Camera frozen" or "Old picture", do not walk. Tell the user.
- If the top bar says "FAKE ROBOT", you are driving a practice robot, not the real one. Tell the user.
- A skill cannot be interrupted once it starts. Use skills only when asked to.
- Never click "Settings". Do not click outside the Duck Bridge window.
```

## 已知的限制

- 画面每秒刷新约 5 次。Skydive 每个动作约 200 ms，所以它看到的画面可能比鸭子的实际位置晚一点。动作结束、状态回到 IDLE 后再看画面，就是最新的。
- 深度格在画面上的位置是估的（放在正中间）。它能说明前方多远有东西，不能说明东西在画面的哪一格。
- 走 UDP 备用后端（`--target <ip>`）时没有摄像头，也不能转头。面板会显示 NO CAMERA。真机的画面要等 WebRTC 后端。
- 面板没有登录，只监听本机。配置里写别的地址会拒绝启动。
