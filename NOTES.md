# duck-bridge NOTES（阶段 1：读文档和源码）

对照的 HEAD：

- `pollen-robotics/microduck` @ `73e7e31`（2026-12-17），`API_VERSION = 79`，workspace 版本 0.25.0
- `pollen-robotics/microduck_rl` @ `5cb94ac`（2026-12-08）

方法：6 个主题各一个 reader 读源码，再各配一个 verifier 逐条对 file:line 复核。245 条事实里 202 条原样确认，42 条细节修正，1 条错误（已改）。下面只写修正后的结论。标 **[未确认]** 的是源码里查不到或者必须跑起来才知道的。

路径都是 microduck repo 内的相对路径。

---

## 0. 先看这几条（会改设计）

1. **真机上 `GET /frame` 从局域网访问不到。** mediad 的 8080（console + /frame）和 8443（signalling）默认都绑 `127.0.0.1`，出厂 unit 不带 `--host`（`mediad/src/main.rs:24-34`，有单元测试钉住这个默认值）。局域网只能到 duck-gateway 的 9443，要用 setup code 做 Noise 握手，而且只转发 signalling。`duckctl open` 对 /frame 直接回 404（`duckctl/src/console.rs:220-238`）。"画面用 GET /frame"只在仿真里成立。
2. **UDP pad 要在机器人上手动开，而且会关掉蓝牙手柄。** `[netpad] enabled` 只能用 `sudo robotctl configure` 在机器人上改（要 ssh），duckctl / BLE / WebRTC 都没有能写它的方法。padd 和 netpadd 二选一运行，开了 netpad 实体手柄就不能用。
3. **duckctl 只走 BLE，连不上仿真。** 没有 `--host`，没有 wifi RPC。每条命令是一次完整的 BLE 扫描加连接加握手，秒级延迟。仿真里没有 btd，所以 duckctl 在仿真阶段完全用不上。
4. **仿真脚本默认不起 netpadd，也不起摄像头。** `scripts/duck-sim` 不启动 padd / netpadd / btd / duck-gateway。mediad 只在 `DUCK_SIM_CAMERAS=a` 时启动。
5. **robotd 不对速度做任何限幅。** `robot.move` 的值原样进 policy，只过一个 EMA。`[pad_drive]` 只限制手柄。速度上限必须 bridge 自己做，非有限值（inf）也要 bridge 自己拒。
6. **WebRTC 的 `control` datachannel 能做所有事。** move / head / look / mouth / do / stop / enable / subscribe / health / tof.stream 都允许（`mediad/src/route.rs`）。仿真里 `ws://127.0.0.1:8443` 无认证直连。repo 的官方立场也是"消费者用 WebRTC"。`teleop` channel 只存在于设计文档里，没实现。
7. **仿真里 robotd 的 unix socket 可以直接说 JSON-RPC**（`~/.cache/duck-sim/duck-a.sock`），消息和 WebRTC control channel 上的完全一样。
8. **0.15 m/s 可能走不起来。** 指令模长 ≤ 0.05 时 robotd 选 standing 网络；站着的鸭子起步门槛文档说 0.25、autod 源码注释说约 0.14；仿真里指令 0.15 m/s 实际只走 0.06 m/s。要在仿真里校准。

**建议的后端方案见第 9 节，需要你拍板。**

---

## 1. 和 11 月"已知事实"的差异

| 11 月事实 | HEAD |
|---|---|
| mediad 8080 提供 console 和 GET /frame | 端口没变，但默认只绑 loopback。真机局域网访问不到，仿真本机可以。 |
| 8443 是 WebRTC signalling | 同上，loopback。局域网入口是 duck-gateway `0.0.0.0:9443`（Noise + setup code），另有 `9444` 是 btd 的 "wifi lane"。 |
| UDP pad 没有回包 | 有。每个数据包回一个 24 字节 `DKST`（可算 RTT 和丢包），每秒一个 `DKRB` + JSON（health、posture、最近一次拒绝）。 |
| 没有认证 | 确认没有。唯一的门是"先到先得"的源 IP:port 锁。`duckctl/src/udp_pad/claim.rs` 只是笔记本本地的文件锁，不上网络。 |
| timeout_ms 1000 超时释放并坐下 | 1000 ms 释放锁。再过 1 s 播 `inquire` 声音，然后才 `robot.do sit_toggle`（已坐就不发）。实际是最后一个包之后约 2 s 坐下，被拒会重试到约 7 s。 |
| `[netpad]` 的键 | 还有 `port`（4210）和 `max_hz`（30，范围 10-100）。`stale_ms` 必须小于 `safety.deadman_ms`（500）。 |
| D-pad 切 move / head 模式 | 四个模式，按哪个方向选哪个（不是 toggle）：Left = Drive（默认），Up = Head（身体不动），Right = HeadDrive，Down = BodyPose。 |
| Start 站起并开关 policy | 第一次按 `robot.init`，之后每次 toggle policy。按住 1.5 s 是 policy off + 回 home。"第一次"靠 netpadd 内部的一个标志，客户端断开不重置。 |
| A 坐/站，B 地面拾取 | 是 `[pad]` 的默认绑定，可改：a=`sit_toggle`，b=`ground_pick`，x 空，y=`excited`，lb=`yes`，rb=`no`。 |
| RT/LT 嘴 | mouth = max(lt, rt)。RT 过 0.3 会叫一声，LT ≥ 0.3 是 wheee。flags bit0 置位时机器人只张嘴不出声。 |
| 没提到 | **Select 按住 2 s = `robot.rest`，4 s = 关机。** bridge 里要把 bit 7 屏蔽掉。Home 短按 = 手电筒。 |
| console W/A/S/D + Q/E，0.3 m/s，1.5 rad/s | 速度对。但 A/D 是横移（vy ±0.3），Q/E 和左右方向键才是转向。10 Hz 重发，松开发一次零。1.5 rad/s 超过 policy 训练范围（±1.0）。 |
| `duckctl open` 打开官方 console | 是 duckctl 自己内嵌的一份页面，在 127.0.0.1 起服务，signalling 走 Noise 隧道到 9443。 |
| BLE 下 move/head/look/mouth 被拒 | 对，被拒的更多：pose、**stop**、relax、shutdown、**subscribe** 也拒（错误码 14）。允许的有 enable、init、rest、do、health、policies、skills。 |
| `duckctl do <skill>` | 入队就返回，不等动作完成。没有 `--list`。被拒时退出码仍是 0，要看 stdout 里的 `result.accepted`。 |
| 仿真 console 在 127.0.0.1:8080 | 只有 `DUCK_SIM_CAMERAS=a` 时才有。多只鸭子是 8080+i / 8443+i。 |
| 仿真没说支持 macOS | 脚本里有明确的 macOS 分支（mjpython、.dylib、没有 setsid、`brew install gstreamer libnice-gstreamer`）。但 CI 从不运行 duck-sim，只做 shellcheck。 |

repo 自己的文档也有几处过时（`robotd-design.md` 里的 `max_velocity` 和 state 里的 battery、`remote-webrtc.md` 的"绑所有网卡"、`simulation.md` 的"`duckctl open duck-a` 可以看仿真"、cheatsheet 的 `fall_limp`）。以源码为准。

---

## 2. IPC 和 robot.* 接口（已确认）

**传输**：JSON-RPC 2.0，NDJSON（一行一个对象）。没有 `id` 的是 notification。带参数的方法 `params` 必须是对象，至少 `{}`。几乎所有 params 都 `deny_unknown_fields`。

**坑**：notification 里方法名或参数写错，robotd 静默丢弃，没有任何反馈（`robotd/src/main.rs:5726-5731`）。开发时先用带 `id` 的 request 验证。

**robotd 没有任何调用者鉴权，也没有仲裁**。每个 intent 槽都是 last-writer-wins。

### 连续 intent（notification，带 id 也行，会回 `{accepted:true}`）

| 方法 | 参数 | 备注 |
|---|---|---|
| `robot.move` | `{vx, vy, vyaw}`，m/s、m/s、rad/s。躯干系：x 前，y 左，vyaw 正 = 左转。缺省 0 | **不 latch**。500 ms 没刷新（`[safety] deadman_ms`）twist 归零，机器人站住不瘫。不限幅。 |
| `robot.head` | `{neck_pitch, head_pitch, head_yaw, head_roll, alpha?}`，rad | 是相对 HOME 的增量，进 policy 的 observation。**没有 deadman**。约 2 s 没有 head 指令且静止时，idle look-around 接管头部。 |
| `robot.mouth` | `{open}`，0..1 | **永不过期**。客户端死了嘴会一直张着。 |
| `robot.pose` | `{z, roll, pitch, active}` | `active` 缺省 true，而且 active 时 twist 被清零。发过一次就走不了，直到发 `{active:false}`。bridge 不用它。 |

### 离散请求（回 `IntentResult {accepted, reason?}`）

| 方法 | 参数 | 备注 |
|---|---|---|
| `robot.look` | `{x, y, z, neck_pitch}`，躯干系里的一个点，米 | 机器人上做 IK，回 `{head:{...}, clamped}`。从不拒绝。写的是和 `robot.head` 同一个槽。 |
| `robot.stop` | 无 | **只把 twist 归零**。不停 skill，不动头和嘴，policy 继续开着。 |
| `robot.enable` | `{on: bool（必填）, toggle?: bool}` | 从不拒绝。`{"toggle":true}` 单独发会解析失败，要带 `on`。 |
| `robot.init` | 无 | 上力矩，2 s 回 home。 |
| `robot.do` | `{skill, command?: [3]}` | 见第 5 节。 |
| `robot.relax` | 无 | 断力矩，机器人瘫倒。BLE 下拒绝。 |
| `robot.rest` / `robot.shutdown` | 无 | 坐下休息 / 坐下并关机。bridge 不暴露。 |
| `robot.autonomous` | `{active}` | 开关 autod。 |

### 状态

| 方法 | 结果 |
|---|---|
| `robot.subscribe {hz?}` | 之后推 `robot.state` notification。ack 里的 `skills` 是配置的 skill 加 emotion 名。 |
| `robot.state` | `t`、`move{requested[3], applied[3], source?, limited_by[]}`、`head[4]`、`policy`、`safety{fallen, limp, gravity[3], gain?, picked_up}`、`loop{hz, missed}`、`joints[15]`、`odom{position, yaw}`、`imu?`、`frames?`、`autonomous?`、`t_ns`。**没有电量。** |
| `robot.health` | `healthy`、`degraded?`、`reason?`、`battery?{volts, percent}`、`motors?{hottest, max_c, mean_c}`、`cpu_temp_c?`、`control_loop?`、`bus`、`imu?`。电量只在这里。 |
| `robot.policies` | `mode`、`enabled`、`slots[]`、`skills[]`、`homed?`、`sitting?`。注意 `enabled` 是配置项 `[policy] enabled`，**不是** policy 当前是否在驱动。 |
| `robot.mode` | `mode`（walk / roller）、`autonomous`、`laser`、`soccer?` 等。 |

`robot.state.policy` 的取值：`walk`、`stand`、`sit`（坐下过程和坐着都是它）、`rise`、`ground_pick`、`<skill>`、`<skill>:unwind`、`held`、`homing`、`rest`、`limp_fall`、`limp_pose`。判断 policy 是否在驱动只能看这个标签。标签是 `walk` 不代表在走。

`limited_by` 只有三个值：`deadman`、`joint_range`、`not_finite`。

电量：舵机总线电压的约 10 s 滑动平均，6.6 V = 0%，8.2 V = 100%，线性。低于 30 算 LOW，低于 15 算 CRITICAL。到 6.6 V 机器人自己坐下并关机。

---

## 3. UDP pad（已确认）

实现在 `pad-map/src/wire.rs`，映射在 `pad-map/src/mapper.rs`，padd 和 netpadd 共用。

### 上行包 DKPD，28 字节 little-endian

| 偏移 | 长度 | 字段 |
|---|---|---|
| 0 | 4 | magic `"DKPD"` |
| 4 | 1 | version = 1 |
| 5 | 1 | flags。bit0 = SENDER_SOUNDS |
| 6 | 4 | seq u32 |
| 10 | 4 | t_ms u32，发送端单调时钟毫秒。**0 表示没有时钟** |
| 14 | 12 | 6 × i16：lx, ly, rx, ry（±32767 = ±1，**上和右为正**），lt, rt（0..32767 = 0..1） |
| 26 | 2 | buttons u16。bit 0-12：A B X Y LB RB Start Select Up Down Left Right Home。13-15 保留 |

- seq 每包必须比上一个大 1 到 1000，否则算 stale。**stale 和 late 的包不刷新存活计时**：seq 乱了以后一直发也会被判超时。看 `DKST.stale` 计数能发现。
- t_ms 非 0 时做迟到检测，比这条流上最快的一次送达慢 `stale_ms` 以上就丢。
- 锁是完整的源 IP:port。重开 socket 换了端口，会被自己的旧会话挡最多 `timeout_ms`。全程用一个 socket。
- 新客户端的第一个包不触发任何按键沿。按键要保持几帧再松开。

### 下行

- `DKST`，24 字节：`"DKST"`、version 1、verdict u8（1 driving，2 busy）@5、seq u32 @6、accepted u32 @10、stale u32 @14、malformed u32 @18、2 字节 0。
- `DKRB`：`"DKRB"` + 0x01 + JSON `{health?, health_error?, posture?:{policy, fallen, limp, picked_up}, posture_error?, refused?:{method, reason, ago_ms}}`。每秒一次，只发给当前驾驶者。

### 摇杆到速度

1. `n = i16 / 32767`
2. `|n| < 0.1`（deadzone）时为 0，不重新缩放
3. Drive 模式默认绑定：`vx = ly`，`vy = -lx`，`vyaw = -rx`
4. 正向乘 max，负向乘 |min|。`[pad_drive]` 默认：vx +0.4 / -0.3 m/s，vy ±0.3，vyaw ±1.0 rad/s
5. robotd 里再过 EMA：`cmd_alpha = 0.2`，50 Hz，时间常数约 90 ms

反过来：`ly = vx / 0.4`（前进）或 `vx / 0.3`（后退），`rx = -wz / 1.0`。

这就是"官方手柄速度"：**前进 0.4，后退 0.3，转向 1.0 rad/s**。和 policy 训练范围（vx ±0.4，vy ±0.3，wz ±1.0）一致。

Head 模式是**位置控制**：`joint = shape(x) × 2.5 rad`，`shape(x) = 0.4x + 0.6x³`，限速 10 rad/s。松开摇杆头回中。

### 对 bridge 不友好的地方

- 模式（Drive / Head / …）和 Start 的状态藏在 netpadd 里，读不回来。
- look 要一直压着摇杆才保持，而且角度是经过 expo 的。
- skill 只能触发 6 个绑定键。任意 skill 要先 `pad.bind` 改绑定，这会写机器人配置。
- netpadd 不发 `hello`，autod 不会让它。开了 autonomous 会抢。
- 停发 300 ms 停步，约 2 s 坐下。整个会话期间必须一直发中立包。

---

## 4. mediad、WebRTC、duck-gateway（已确认）

### HTTP

只有 `GET /` 和 `GET /frame`。/frame：PNG，已转正，不缓存，采集分辨率原样输出（真机默认 720p，转正后 720×1280；仿真 360×640）。最多 4 个并发，超了回 503。等下一帧，最多 500 ms。没有 MJPEG，没有 ToF / 电量 / 状态的 HTTP 接口。每次请求会让机器人的 vet-book 照片计数加一。

### Signalling（gst-plugins-rs 的 webrtcsink 协议，明文 WebSocket）

```
server → {type:"welcome", peerId}
client → {type:"list"}
server → {type:"list", producers:[{id, meta}]}        meta 的值全是字符串
client → {type:"startSession", peerId:<producer id>}  不带 offer
server → {type:"sessionStarted", peerId, sessionId}
server → {type:"peer", sessionId, sdp:{type:"offer", sdp}}
client → {type:"peer", sessionId, sdp:{type:"answer", sdp}}
双向   → {type:"peer", sessionId, ice:{candidate, sdpMLineIndex}}
结束   → {type:"endSession", sessionId}
```

- 视频只有 H.264，没有音频。**WebRTC 视频没有转正**，要按 `media.video.rotate`（Zero3 和仿真都是 90）自己转。
- datachannel 只有一个，label `control`，**由机器人创建**，reliable + ordered。客户端用 `ondatachannel` 接，自己建的不会被路由。
- 一条消息一个 JSON-RPC 对象。mediad 会先按类型解析 params，字段错了在 mediad 这层就被拒。回复不做关联，客户端按 `id` 配对。
- 被路由表拒绝是 JSON-RPC 错误 METHOD_NOT_FOUND（"… is not available over WebRTC"），和 `IntentResult {accepted:false}` 是两回事。
- **发完 SDP answer 后马上断 signalling WebSocket 会让 webrtcsink 死锁**，mediad 10 s 后自杀（`mediad/src/wedge.rs`）。仿真里没有 systemd 拉起它。整个会话期间 WS 要保持，用 `endSession` 收尾。
- datachannel 上的 `hello` 被路由到 updaterd，不到 robotd，所以 WebRTC 来的 `robot.move` 没有 `move.source`。

### duck-gateway（真机局域网入口）

- `0.0.0.0:9443` → mediad signalling。`0.0.0.0:9444` → btd wifi lane（NDJSON JSON-RPC，用 BLE 的路由表，60 s 空闲断开）。
- 握手：`Noise_NNpsk0_25519_ChaChaPoly_SHA256`，psk 是 setup code 里的 32 字节，prologue `"microduck-ble-auth-v1:<机器人 first name>"`。每条记录 u16 big-endian 长度前缀，1..16384 字节。握手后互发一条加密确认串（`"microduck client confirmed v1"` / `"microduck robot confirmed v1"`），之后是 Noise transport 密文包着的原始 TCP 字节。
- setup code 格式 `md1:<first name>:<64 hex>`，`duckctl setup-code add` 存到 `~/.config/duckctl/setup-codes`。机器人上用 `sudo robotctl system setup-code` 打印。
- 最多 8 个并发会话。没有 setup code 的机器人 gateway 不服务。
- duckctl 内部有个 `program_tunnel()`（给 `duckctl record` 用）能给程序开本地 ws 隧道，但没有通用的 CLI 子命令暴露它。

### media.stream

通过 control channel 启动，机器人主动连你给的 `ws://` 地址推 JPEG / H.264 帧（已转正）。只有帧，没有回程。官方定位是 fallback。

### aiortc 兼容性

repo 历史里验证过 aiortc 能解 duck 的视频（`docs/design/remote-access-design.md:745-752`），但需要一个 DTLS cipher shim，aiortc 的 TURN 客户端不能用。局域网和仿真只用 host candidate，TURN 无所谓。**[未确认]** aiortc 能不能正常收机器人创建的 `control` channel，那次验证里是忽略掉的。

---

## 5. skill

`robot.do` 接受三类名字：

- 内置：`ground_pick`、`sit_toggle`（对应 policy 加载了才有）
- 配置的 `[[policy.skill]]`：没配置时取 policy 集 manifest 里的，再没有就是 `roulade`（1.0 s）、`kick_left`、`kick_right`（各 0.5 s）
- 13 个 emotion：`angry curious defiant devastated excited impatient laugh mmh mock no sad yes yes_fast`。时长 1.4 s（yes）到 8.5 s（devastated）。`devastated` 会让机器人坐下并留在坐姿。

拒绝顺序：policy 没在驱动（"the policy is not driving — press Start on the pad"）→ 没 homed → 姿态不对（坐着做站立 skill 等）→ command 越界 → policy 没加载成功 → 名字不存在（回复里会列出全部可用名字）。倒地不拒绝。

`accepted:true` 不保证执行：emotion 播放中再请求会被丢。

**没有一个调用能列全三类。** `robot.skills` 给配置的 + built_in；`robot.subscribe` 的 ack 给配置的 + emotion。两者合并才全。

skill 和 emotion 执行期间 twist 被替换，`robot.stop` 停不了它。结束后如果槽里的 twist 还在 500 ms 内，会接着走。

---

## 6. 安全相关行为

- **摔倒**：`safety.fallen`（重力 z > -0.5 持续 200 ms）只是报告，不拦任何指令。`limp_fall`（默认开）会提前预测，降增益，等落地，0.6 s 摆回姿态，再交给 standing policy，最多重试 3 次，之后保持僵直等人来扶。
- **拿起检测**：`safety.picked_up = true`，`policy = "held"`，policy 暂停。**首测放支架上时很可能一直是 held，腿不会动。[未确认]**
- **起步**：robotd 启动后是 limp，自己不动。`robot.enable {on:true}` 或 `robot.init` 才上力矩。
- **站立阈值**：EMA 后的 `sqrt(vx² + vy² + vyaw²) ≤ 0.05` 时跑 standing 网络（m/s 和 rad/s 混在一个范数里）。
- **autod**：默认关。开着时只让 `source == "padd"` 的手柄，其他客户端都会和它抢。
- laser / soccer / follow 只对**非零**的新鲜 twist 让路，连续发零 `robot.move` 抢不过它们。
- 外部没有任何关节级写入的路径，这一点 repo 自己保证了。
- `policy.allow_community` 默认 false，只能在机器人上 `robotctl configure` 改。bridge 不碰。

各家的速度上限，供参考：

| 来源 | vx | vyaw |
|---|---|---|
| policy 训练范围 | ±0.4 | ±1.0 |
| 官方手柄 `[pad_drive]` | +0.4 / -0.3 | ±1.0 |
| 官方 console | ±0.3 | ±1.5 |
| autod | 0.4，最低 0.15，起步先全速 0.6 s | 1.0 |
| follow / soccer | 0.2 | 0.8 |

---

## 7. ToF

VL53L5CX 或 L8CX，8×8，45°×45°，15 Hz，一直在测。

`tof.stream`（tofd）→ 推 `tof.frame {seq, at_us, t_ns, rows, cols, distance_mm: i16[64], status: u8[64]}`，行优先。status 5 或 9 且距离 > 0 是有效测距，255 是"测了，范围内没东西"，其他不可用。

方向：row 0 是上，col 0 是传感器的左边，对应转正后图像的左侧。精确叠加要用 `robot.model` 的 `tof_beams` 和 `media.video` 的内参。

机器人外只能通过 WebRTC control channel 拿（BLE 拒绝）。仿真里可以直连 `~/.cache/duck-sim/duck-a-tof.sock`。

---

## 8. 仿真

### duck-sim 实际做的事（`up` 模式）

1. 检查 `$DUCK_SIM_RL`（**默认 `~/Pollen/microduck_rl`**，不是"旁边"）下有 `.venv`，里面有 libonnxruntime
2. `cargo build -p robotd -p robotctl -p tof -p sounds -p configd -p updater`
3. 拿 policy：`policies/velstand.onnx`，没有就跑 `scripts/seed-policies.sh` 下载（要联网一次）
4. 起 body：`python -m mjlab_microduck.sim.body_server`，TCP `127.0.0.1:7801+i`
5. 每只鸭子起 tofd `--sim`、configd `--fake-net --fake-pads`、updaterd、robotd `--sim`
6. `DUCK_SIM_CAMERAS=a` 时起 mediad `--sim-camera 127.0.0.1:7901`，console 8080，signalling 8443

状态目录 `~/.cache/duck-sim`：`duck-a.sock`（robotd，另有软链 `duck.sock`）、`duck-a-tof.sock`、`duck-a-frame.sock`。

常用：`scripts/duck-sim up | down | status | stand | drive [vx vyaw] | ctl <robotctl 参数>`。`DUCK_SIM_VIEWER=0` 无头。

### 依赖

- Rust ≥ 1.89
- microduck_rl：Python 3.12（uv），mujoco 3.10.0，onnxruntime 1.24.4（macOS wheel 要 macOS 14+）。lockfile 里 macOS arm64 和 Linux aarch64 的 wheel 都有。body server 运行时只 import mujoco 和 numpy。
- 摄像头（mediad）：GStreamer ≥ 1.22，加 `webrtcsink`、`nice`、`x264enc`。macOS 上 `brew install gstreamer libnice-gstreamer`，mediad 用 `--features gstreamer` 编译。Linux 上没有任何发行版打包 webrtcsink，官方只给了 Debian trixie arm64 的预编译包。

### 平台判断

| 平台 | 判断 |
|---|---|
| macOS arm64，不带摄像头 | 大概率能跑。脚本有专门分支，CI 在 macOS 上跑 clippy 和测试。**[未确认]** 没人在 CI 里实际跑过 duck-sim。 |
| macOS arm64，带摄像头 | 多一层 brew GStreamer 的风险。**[未确认]** |
| Linux aarch64（GB10），不带摄像头 | 应该能跑，所有 Linux 专属依赖都有 target gate。**[未确认]** |
| GB10，带摄像头 | 卡在 webrtcsink：预编译包是给 Debian trixie 的，Ubuntu / DGX OS 上能不能加载没人试过。无头渲染可能要 `MUJOCO_GL=egl`，duck-sim 不设。**[未确认]** |
| Docker | repo 里没有仿真的 Dockerfile。所谓容器是 systemd-nspawn，只限 Linux，而且那个模式不起 mediad。 |

仿真跑在 GB10、Mac 走局域网时：body、mediad、各 unix socket 全绑 loopback。要么 `ssh -L`（支持转发 unix socket），要么在 GB10 上手动起 netpadd（它绑 `0.0.0.0:4210`）。

### 不起 mediad 也能拿到仿真画面

body server 在 TCP `7901+i` 直接吐原始帧：u32 LE 长度 + UYVY 640×360（460800 字节），侧躺的（和真机 90° 安装一致）。渲染实际约 16.7 Hz。只在仿真里有。

### netpadd 可以手动对着仿真跑

`cargo build -p netpadd`，然后 `target/debug/netpadd --socket ~/.cache/duck-sim/duck-a.sock`。`enabled` 只有 `--should-run` 才看，手动跑不检查。**[未确认]** 没人在 macOS 上编过 netpadd，源码里没看到 Linux 专属的东西。

### 保真度

- 一致：控制环、policy、安全、摔倒检测、IPC
- 建模：执行器、IMU、ToF、摄像头画面
- 没有：BLE、电池（恒定 7.4 V = 50%）、温度（恒定 32 °C）、实体手柄
- 仿真走得比指令慢：0.15 m/s → 0.06 m/s，0.8 rad/s → 约 50°/s
- velstand 只在 `backlash` 场景（duck-sim 默认）里能走
- 环是墙上时钟。仿真低于 1.0x 实时，policy 站不住
- 关掉 MuJoCo viewer 窗口，body 进程就退出

---

## 9. 对 duck-bridge 设计的影响和建议

### 后端

原计划是"运动走 UDP pad，画面走 GET /frame，skill 走 duckctl 子进程"。读完源码，这三条在仿真里**一条都不通**（没有 netpadd，默认没有 mediad，duckctl 连不上），在真机上 /frame 也不通。

建议把 DuckLink 分成"JSON-RPC intent 核心"加可换的传输：

| 后端 | 传输 | 用在 | 能力 |
|---|---|---|---|
| `rpc-unix` | robotd / tofd 的 unix socket，画面读 7901 或 /frame | 仿真（同机，或 ssh 转发） | 全部 |
| `rpc-webrtc` | signalling + `control` datachannel + H.264 | 仿真（8443 直连）和真机（经 9443 Noise 隧道） | 全部 |
| `udp-pad` | DKPD / DKST / DKRB | 真机，备用 | move、粗略的 look、mouth、6 个绑定 skill、DKRB 状态。没有画面，没有 ToF |

前两个说的是同一套消息，move / look / mouth / do / stop / state 的逻辑只写一遍。UDP pad 的包格式和安全层单元测试照做，但它不再是主路径。

理由：UDP pad 拿不到画面和 ToF，look 和 skill 都要绕；它要 ssh 上去改配置并且停掉实体手柄；真机的画面无论如何都得走 WebRTC。既然 WebRTC 躲不掉，control channel 顺手把其余的都解决了。

代价：WebRTC 后端要用 aiortc，真机还要用 Python 实现 Noise 握手。这两块是主要风险，放在第 3 阶段之后单独验证。

### 各接口怎么落

- `move(vx, wz, duration_s)`：bridge 以 30 Hz 重发 `robot.move {vx, vy:0, vyaw:wz}`，到时发一次零加 `robot.stop`。bridge 挂了 robotd 的 deadman 500 ms 内停。
- `look(yaw, pitch)`：`robot.head` 是相对 HOME 的增量，`robot.look` 的 IK 输出是绝对角，两者在 pitch 上差 0.3491 rad。yaw 两边一致。倾向于用 `robot.look`（算一个躯干系的点），仿真里校准。保持视线要每 1.5 s 左右重发一次，不然 idle look-around 会接管。
- `mouth(open)`：`robot.mouth`。bridge 要自己负责关嘴（stop 时、退出时）。
- `do_skill(name)`：先确认 `policy` 标签在驱动、`homed`，再发 `robot.do`，按 skill 时长加 `policy` 标签回到 walk / stand 判断完成。
- `list_skills()`：合并 `robot.skills` 和 `robot.subscribe` ack。
- `stop()`：零 `robot.move` + `robot.stop` + `robot.mouth {open:0}`，取消 bridge 内所有计时动作。**停不了正在执行的 skill。**
- `get_frame()`：仿真读 7901 或 /frame；WebRTC 后端取最新解码帧并按 `rotate` 转正。
- `get_state()`：`robot.subscribe {hz: 10}` 存最新一帧，`robot.health` 每 5 s 轮询一次拿电量。
- 状态区的 FALLEN = `safety.fallen || safety.limp`；MOVING = bridge 有动作在执行，或 `policy` 是 skill 标签。
- 链路延迟：没有专门的 ping。用一个 request 的往返时间（unix / datachannel），UDP 后端用 DKST 的 seq 回显。

### 安全层要加的

- 拒绝非有限值。robotd 对 inf 的处理是"保持上一个速度"而不是停。
- 硬上限：vx 前 0.4 / 后 0.3，wz 1.0。console 的 1.5 rad/s 不算数，它超出训练范围。
- 默认 0.15 m/s 的问题见 0.8。可能需要一个"最小有效速度"配置，低于它的 move 直接报告"太小，不会动"而不是假装执行。校准后定。
- UDP 后端屏蔽 Select（bit 7）。
- 不发 `robot.pose`、`robot.relax`、`robot.rest`、`robot.shutdown`、`robot.setSkill`、`pad.bind`、`robot.loadPolicy`、`policy.*`。

---

## 10. 没确认的问题

需要跑仿真才知道：

1. duck-sim 在 macOS arm64 上实际能不能起来，带和不带摄像头。
2. duck-sim 在 GB10 上能不能起来；webrtcsink 预编译包在 DGX OS 上能不能加载；无头渲染要不要 `MUJOCO_GL=egl`。
3. 仿真的实时倍率（Mac 和 GB10 上都没有数据）。
4. 从静止起步的最小 vx 和 wz；0.5 s 脉冲在 EMA 和步态启动之后实际走多远。
5. head 的符号：正 pitch 是抬头还是低头（emotion 约定 head_pitch > 0 是喙朝下，手柄映射里又有一次取反）。
6. `robot.look` 在行走时视线能不能保持（head 指令只是 policy 的输入）。
7. `robot.init` 打到一只正在走的鸭子上会怎样。duck-sim 的注释说仿真里 init 会把鸭子弄倒，所以它用 enable。
8. aiortc 能不能接 webrtcsink 的 offer 并收到机器人创建的 `control` channel；DTLS shim 具体要什么。
9. `tof.stream` 经 datachannel 的实际吞吐。
10. netpadd 在 macOS 上能不能编译运行。

需要真机才知道：

11. 放在支架上时拿起检测会不会一直判 `picked_up`，以及这时 move 指令的表现。
12. 真机 policy 集的 manifest 实际声明了哪些 skill（manifest 不在这个 repo 里）。
13. 真机上 0.15 m/s 能不能起步（文档 0.25 和源码注释 0.14 两个说法）。
14. Python 实现的 Noise 握手能不能过 duck-gateway。
15. 真机是否已经有 setup code（没有的话 gateway 不服务，9443 / 9444 都不通）。
16. 真机的 daemon 版本。loopback 绑定是 0.19 之后的行为。

和 repo 无关、后面阶段要查的：

17. Skydive 的动作表、按键名、每步延迟：我没有可靠资料，按你给的描述设计，写 SKYDIVE.md 前需要你给一份它的动作说明或者让我查文档。
18. Meta Model API 的 function tools 格式、`muse-realtime-voice-1.0` 的 server-side delegation 协议、Muse custom connector 的创建流程：同上，第 5、6 阶段开始前查官方文档，查不到的会记在这里。
19. macOS 全局热键的实现方式（要辅助功能权限），第 4 阶段定。

---

## 11. 阶段 2 实测（仿真，Linux x86_64 容器，无头）

环境：Ubuntu 24.04，4 核，没有 GPU，Rust 1.97，uv 0.11。policy 集 v11。**macOS 和 GB10 上都还没跑过。**

### 怎么起来的

```
git clone microduck 和 microduck_rl
cd microduck_rl && uv sync                      # 约 4 分钟
apt-get install libegl1 libosmesa6              # 容器里没有 libEGL，import mujoco 直接崩
DUCK_SIM_RL=<microduck_rl 路径> DUCK_SIM_VIEWER=0 MUJOCO_GL=egl scripts/duck-sim up
```

- cargo 编译约 2 分钟，Rust 1.97 能编过（官方上限写的是 1.94.1）。
- Linux 无头必须设 `MUJOCO_GL=egl`，duck-sim 自己不设。不设时 mujoco 按 GLFW 路径 import。这条 macOS 不涉及。
- 不带摄像头：1.00x 实时，50 Hz 环 0 丢帧。
- 带摄像头（`DUCK_SIM_CAMERAS=a`）：body 的 7901 端口能读到 640×360 UYVY 帧。但这台机器是软件渲染，仿真掉到 **0.22x 实时**，policy 站不稳。有 GPU 的机器（Mac、GB10）应该没这个问题，没验证。
- Linux 上带摄像头时 duck-sim 会去编 mediad，没装 GStreamer dev 包就编译失败，脚本在站起之前退出。body 和 robotd 已经起来了，补一句 `scripts/duck-sim stand` 能用。
- 默认的 `backlash` 场景是光地板，摄像头画面里什么都没有。有墙的 `apartment` 场景里鸭子不会走。**给视觉模型做测试需要一个既能走又有东西看的场景，目前没有。**

### 接口核对

第 2 节的方法名、参数、返回结构实测全部对得上。补充：

- `hello` 回 `{api_version: 79, daemon_version: "0.25.0", revision: null}`，request 往返 0.1 到 2 ms。
- `robot.do` 发一个不存在的名字，拒绝信息里列出全部 18 个可用名字，可以直接当 `list_skills()` 的兜底。
- 仿真里的 skill：`ground_pick`、`sit_toggle`、`roulade`、`kick_left`、`kick_right`，加 13 个 emotion。
- `tof.stream` 直连 `duck-a-tof.sock` 可用，ack `{rows:8, cols:8, hz:15, sensor:"sim"}`。第 0 行（上）远，第 7 行（下）约 0.33 到 0.39 m，是地板。
- **emotion 播放时 `policy` 标签不变，还是 `walk`。** 只能按时长判断结束。`sit_toggle`（`sit` / `rise`）和 `ground_pick` 会改标签。
- 实测时长：`ground_pick` 2.8 s，坐下后站起（`rise`）约 1 s。

### 头部方向（解决第 10 节第 5 条）

从 `robot.state.frames.camera` 的位置变化判断：

- `head_yaw` 正 = 向左
- `head_pitch` 正 = 低头
- `robot.look {x:1, y:0.5, z:0.2}` 回 `head_yaw 0.472`（atan(0.5) = 0.464），`head_pitch -0.07`。看向和相机等高的点，pitch 约等于 0。
- 所以 `robot.look` 的输出和 `robot.head` 的增量实际上对得上，NOTES 第 9 节担心的 0.3491 rad 偏差没有出现。**[未确认]** `neck_pitch` 非零时是否仍然成立。

### 行走校准（位移取自仿真的真实位置，不是里程计）

从静止开始，单独一条指令：

| 指令 | 结果 |
|---|---|
| vx 0.15，6 s | **不走**，身体前倾不到 1 cm |
| vx 0.20，4 s | 约 0.7 s 后起步，4 s 走 36 cm |
| vx 0.30，4 s | 0.5 s 走 3 cm，4 s 走 54 cm |
| vx 0.40，4 s | 0.5 s 走 5 cm，1 s 走 15 cm，2 s 走 34 cm，4 s 走 71 cm |
| vx -0.30，4 s | **不走** |
| wz ±1.0，6 s | **不转**，身体扭 10 到 15 度，松开弹回去 |
| vx 0.20 + wz ±0.8，4 s | 走 30 到 35 cm，转 54 到 58 度 |
| vx 0.15 + wz 1.0，4 s | 走 19 cm，转 76 度（合起来够得着起步门槛） |

先用 vx 0.4 走 0.6 s 把步态带起来，再接：

| 后续指令（3 s） | 结果 |
|---|---|
| wz ±1.0 | 转 72 到 77 度，同时往前漂 11 到 15 cm |
| vx -0.30 | 后退 22 cm |
| vx 0.15 | 前进 28 cm |
| vx -0.15 | 基本不动 |

停下之后会再滑 2 到 4 cm。

结论：

1. 仿真里步态有明显的起步门槛和滞后。静止时 vx 低于 0.2 不走，后退和原地转向都起不来；步态起来之后低速、后退、原地转向才有效。这和 autod 的做法一致（每次从静止起步先全速 0.6 s）。
2. 默认上限 0.15 m/s 在仿真里等于不能动。**"前进 0.5 s"按钮在 0.15 下位移为零，0.4 下也只有 5 到 8 cm。**
3. 里程计（`robot.state.odom`）在 2 s 以内的短脉冲上和真实位置差得多，不能拿来报告"走了多远"。
4. 这些都是仿真的数。仿真用的是 MJCF 位置执行器，官方文档自己说仿真走得比真机慢。真机的门槛要首测时重新量。

### 对设计的影响

- `move` 需要可配置的起步助推：从静止发起、且指令够不着起步门槛时，先用一小段前进把步态带起来，再执行指令。助推计入时长上限和速度上限。原地左转在仿真里做不到纯原地，会带一点前移。
- 速度配置分成两层：`cap`（硬上限，不超过官方手柄）和按钮的默认值。按钮默认值要高于起步门槛，否则按钮没用。这和"默认 0.15 m/s"的要求冲突，**需要你定**（见汇报）。
- 状态区的"上一条指令结果"不能用里程计算位移，只报"已执行 / 被拒 / 被 STOP 打断"和姿态标签。
- skill 完成判断：有标签的（sit、rise、ground_pick、配置的 skill）看标签，emotion 按时长表。

### 第 10 节的更新

- 第 4、5 条已测（见上）。
- 第 7 条没测，bridge 不发 `robot.init`，用 `robot.enable {on:true}`。
- 第 1、2、3 条在 macOS 和 GB10 上仍然没验证。
- 新增：Linux 上 mediad 需要自己编 `gst-plugin-webrtc`（webrtcsink），WebRTC 后端开发前要先解决，或者在 Mac 上用 brew 的 GStreamer 开发。

## 12. 阶段 3 实测（DuckLink + 安全层）

环境同第 11 节。位移和角度都取自仿真的真实位置。

### 起步助推（kick）定为 0.4 m/s × 0.3 s

助推用 0.6 s 时，"后退 1 s"净位移是正的（+1.9 cm），助推走出去的比后退退回来的多。改成 0.3 s 后重测：

| 指令 | 结果 |
|---|---|
| `fwd`（0.3 m/s，1 s，不需要助推） | 前进约 10 cm |
| `back`（-0.3 m/s，1 s） | 净后退约 2 cm |
| `back 0.3 2` | 净后退约 10.5 cm |
| `left`（0.8 rad/s，1 s） | 左转约 23°，前漂约 8 cm |
| `right` | 右转约 28°，前漂约 10 cm |
| `fwd 0.15 2` | 前进约 18 cm |

结论：

- 后退一步很小。要退得多，用 2 s，或者连按（0.4 s 内的下一条指令不再助推，见 `gait_memory_s`）。
- 转向做不到纯原地，每次带 8–10 cm 前漂。面板和 MCP 的说明里要写明，贴着桌边时不要转。
- 这些是仿真的数，真机要重新量（列在 README 的真机首测里）。

### UDP pad 后端对着真的 netpadd

手动起 `target/debug/netpadd --socket ~/.cache/duck-sim/duck-a.sock --config ~/.cache/duck-sim/robotd-duck-a.toml`，bridge 用 `--target 127.0.0.1`：

- 前进、左转、`mouth open`、`do yes`、坐下、站起都通。DKST 回包能读到 policy 和电量，链路延迟由 DKST 的回显时间算。
- 没绑按键的 skill（如 roulade）和 `look` 被 bridge 自己拒绝，原因写在结果里。
- netpadd 进程退出后约 2 s 鸭子自己坐下（和第 3 节一致）。之后再连要先站起。

### robotd 的 deadman 实测

集成测试 `test_robot_stops_when_the_bridge_dies_mid_move`：走到一半直接掐掉 bridge 的 keepalive，不发 halt。1.5 s 后量 1 s，位移小于 2 cm。

### 测试

- `uv run pytest`：单元测试，不需要仿真。
- `uv run pytest -m sim`：7 个集成测试，需要 duck-sim 在跑，约 30 s。

### 对抗性 review（3 个 reviewer + 3 个 verifier，再加 2 个复核）

找到 17 条，16 条确认，1 条可能。全部已修，每条在 `tests/test_review.py` 里有回归测试。要紧的几条：

- 零速度的 `move` 以前会被状态检查拒掉（比如 autonomous 被打开时），停不下来。现在零速度等同 stop，先于一切检查。
- `do_skill` 在发出之前有几个 await，期间 `move` 能插进来，stop 也取消不了它。现在第一个 await 之前就占位，stop 会让还没发出的 skill 作废。
- UDP 后端的 stop 只清摇杆，不清排队的按键帧，stop 之后还会按下 skill 键。现在一并清掉；连接时切 drive 模式的那几帧单独存放，不受影响。
- stop 会等 `robot.stop` 的回包（最多 1 s），robotd 卡住时 stop 也卡住，30 Hz 循环一起卡。现在只等零速度发出去（上限 0.25 s），`robot.stop` 不等回包。
- 走路途中 autonomous 被打开或 policy 离开 walk，以前不会中止。现在每个 tick 都查。
- `[udp_pad]` 的摇杆范围写小了会让鸭子超速。现在低于官方值拒绝启动。
- `idle_timeout_s`、`state_stale_s` 以前没有上限。现在只能调紧。
- 进程收到 SIGTERM / SIGHUP 时以前不发 stop。现在发。

改不了、只能写明的三条（都在 UDP 后端）：roller 模式、soccer 模式、autonomous 模式 bridge 看不到。处理方式见 README "UDP 后端看不到的东西"。这三条在 WebRTC 后端里没有（`robot.mode` 可读）。

要向固件方提的需求（记着，不是现在做）：DKRB 的 posture 里带上 `robot.mode`。

复核又找到 4 条（都是修复带出来的或 CLI 的退出顺序），也已修并加了测试：一次粘贴多行时 `stop` 会跑到它前面那条 `fwd` 的前头；EOF 退出时排队的命令会在最后一个 stop 之后才开始；启动途中收到信号不走 close；UDP 后端在别人松开手柄后不会重发"切到 drive 模式"的按键。


## 13. 阶段 4（Duck Bridge 窗口 / Skydive 面板）

### 做法

- 界面是一个 HTML 文件（`src/duck_bridge/panel/index.html`），由 bridge 自己的小 HTTP 服务提供，只监听 loopback。没用任何 web 框架。
- Mac 上用 pywebview 把它放进原生窗口（WebKit）。窗口工具包要占主线程，所以 bridge 本体跑在第二个线程。
- `scripts/make-mac-app.sh` 生成 `Duck Bridge.app`，是当前目录的启动器。
- 全局 STOP 键用 pynput（后来改了，见第 15 节）。pywebview 和 pynput 只在 macOS 上装。

### 界面上的决定

- 一次一个动作：执行中除 STOP 外都变灰，服务端也拒绝第二条。按住不放只算一次。
- 结果带递增编号（`LAST #n`），让看屏幕的模型能确认刚才那一下生效了。STOP 的结果不会被它打断的那条动作的结果盖掉。
- 打字时字母键不驱动鸭子。`Esc` 在哪都是 STOP。
- skill 的键一旦分配就不变。格子固定 20 个，不够不滚动。
- 所有尺寸跟着窗口等比缩放，1024×768 到 1920×1080 是同一张图。
- 深度格放在画面正中的正方形里。ToF 和摄像头的相对位置 bridge 不知道（要 `robot.model` 的 `tof_beams` 和相机内参，见第 7 节），所以它只表示"前方多远"，不表示"画面哪一格"。

### 安全

面板没有登录，所以：Host 必须是本机 loopback 加面板端口（挡 DNS rebinding）；POST 必须是 `application/json`，Origin 存在时必须是面板自己，`Sec-Fetch-Site` 不能是跨站（挡别的网页往 localhost 发请求）；`panel.host` 写成非 loopback 地址直接拒绝启动。

### 实测

- 仿真带摄像头（`DUCK_SIM_CAMERAS=a`）：画面转正正确，ToF 数值地面由近到远，和画面一致。这台机器上软件渲染太慢，其余测试不带摄像头。
- 按键端到端测试（Playwright，200 ms 一下）：fake 和仿真都是 22/22。
- `roulade`（翻滚）在状态标签回到 walk 时身体还是歪的（重力 z -0.49）。现在有标签的 skill 结束后多等 0.8 s 才报完成。

### 没验证

- pywebview 窗口、pynput 热键、.app 打包，都没在 Mac 上跑过。清单在 README 的"Mac 上要你验证的"。
- Skydive 本身没有可靠资料。面板按任务书里的描述设计（只有单击和单次按键，每个动作约 200 ms）。

## 14. Meta 这边查到的（2026-12-21 查）

来源分两类：官方文档 dev.meta.ai/docs，和第三方博客。下面标了出处。没查到的写"没写"，不猜。

### Model API（官方：/docs/quickstart、/docs/models、/docs/cookbook/tool-function-calling）

- base_url `https://api.meta.ai/v1`，OpenAI SDK 可直接用。密钥环境变量文档里叫 `MODEL_API_KEY`，OpenAI SDK 不会自动读它，要显式传 `api_key`。
- 模型：`muse-spark-1.3`（推荐）、`1.2`、`1.1`；`muse-wonder-1.0`（preview）；`muse-ember-1.1`、`1.0`；`muse-realtime-voice-1.0`。Spark / Wonder / Ember 都收图片。context 1,048,576。
- tool calling 用 Chat Completions。工具格式 `{"type":"function","function":{name, description, parameters}}`。`finish_reason == "tool_calls"` 时读 `message.tool_calls`，把整条 assistant message 追加回去，再每个 call 追加一条 `{"role":"tool","tool_call_id":..., "content": ...}`。漏掉 assistant 那条会 400。
- `tool_choice` 只支持 `"auto"`，别的值 400。一轮里可能有多个 tool call（并行）。
- Chat Completions 只收 function 工具；`web_search` 只在 Responses API 里。
- 错误：401 `invalid_api_key`，404 `model_not_found`，400 协议错误。限速数值没查（在 /docs/pricing-rate-limits）。
- **图片怎么传没查到**：这三页都没有图片输入的例子（在 /docs/media-understanding，没读）。runner 里按 OpenAI 的 `image_url` + base64 data URL 写，这是"OpenAI 兼容"的常规形式，但没对着 Meta 文档确认。**[未确认]**

### Realtime Voice（官方：/docs/muse-realtime-voice）

- `wss://api.meta.ai/v1/voice/realtime`，可选 query `session_id`（≤256 字符）。
- 鉴权不走 HTTP header：连上后 30 s 内发第一帧（握手），裸 JSON `{model, authorization:{access_token:<key，不带 Bearer>}, session:{...}}`。第一条回复必须是 `session.created`。
- 其他事件都是 `{"event_id", "type", "message": {"type": 同上, ...}}`。
- 音频：16-bit PCM 24 kHz，base64。发 `input_audio_buffer.append`（`message.audio`），收 `response.output_audio.delta`（`message.delta`）。官方例子单声道、40 ms 一帧。必须按实时速度发，发太快 1008 断开；约 2 分钟没有客户端消息会被断，轮次之间要发静音。
- `session` 字段：`instructions`、`audio.input.format` / `audio.output.format` `{type:"audio/pcm", rate:24000}`、`audio.output.voice`（默认 jade）、`audio.input.turn_detection`（`native_vad` + `endpointing_delay_ms`，或 `manual_endpointing`）、`delegation`、`delegation_instructions`、`preseeded_history`。没有 `session.update`，会话内不能改。
- **server-side delegation**（`session.delegation = {type:"RESPONSES", responses:{model, instructions, reasoning, tools}}`）：语音模型自己不调工具，交给 `responses.model`（如 `muse-spark-1.3`）。function 工具格式是扁平的 `{type:"function", name, description, parameters}`（和 Chat Completions 的嵌套格式不一样）。流程：服务端发 `delegation.tool_call {delegation_id, call_id, name, arguments(JSON 字符串)}` → 客户端执行 → 每个 call 发 `delegation.item.create`，`item = {type:"function_call_output", call_id, output:{type:"text", value}}` → 这一步的 call 都回完后发 `delegation.response.create` → 服务端 `delegation.response.done`。
- 也有 CLIENT delegation（`conversation.delegation.created` → 自己的 agent 处理 → `conversation.item.create` 回 `delegation_output` + `response.create`）。没用。
- 打断：收到 `input_audio_buffer.speech_started` 要停止播放并丢掉缓冲。
- 限制：会话 60 分钟；单条文本 1,024 tokens（含工具结果）；工具调用超时没写。关闭码 1008 / 1011 / 1013。$0.02 / 分钟。
- 工具结果只能是文本，所以语音模式下模型看不到画面，只能拿到文字状态。**这是协议限制。**

### Muse app 的 custom connector（**没有可读的官方文档**）

- 官方只有 Muse Code CLI 的 MCP 文档（`mcp_servers`，`stdio` 或 `streamable_http`，HTTP 可带 `headers`）。Muse app 的帮助页（meta.com/help/artificial-intelligence/1687253048996149）正文读不出来。
- 第三方（sprites.ai、parallel.ai、shipwithmuse.live）说法一致：app 里没有填 URL 的设置页，是在聊天里让 Muse 创建 connector，给它 server URL，它问传输方式和鉴权，token 在"安全凭据提示"里输入，不要贴进聊天。anythingmcp.com 说有 Settings → Connectors → Add custom connector。两种说法冲突，都没验证。
- 一致的要求：公网 HTTPS，Meta 的云要能访问到（localhost 不行）；Streamable HTTP；鉴权可以是 Bearer token。例子里路径都是 `/mcp`。
- 工具结果里的图片 Muse 认不认：没有任何来源提到。**[未确认]**


## 15. 阶段 5、6 和 app 收尾

### 做了什么选择

- **MCP 用官方 `mcp` SDK**（装到的是 2.4.0），low-level `Server` + `StreamableHTTPSessionManager`，stateless，回复用普通 JSON 不用 SSE（Cloudflare quick tunnel 不带 SSE）。uvicorn 跑在 bridge 自己的 event loop 里，信号处理关掉。
- **工具只定义一次**（`duck_bridge/tools.py`），MCP server、Muse runner、语音三处共用。
- **公网降档在 Controller 里做**：`move(..., limits=)`，`clamp_move` 和 `plan_phases`（kick）都用这组上限。`Config.public_limits()` 取"配置值"和"本地上限的 3/4"里小的那个，所以配置写错也降档。
- **"公网"靠配置声明，不靠猜**：`[mcp] public = true`。反过来，`public = false` 时带 `x-forwarded-for`、`cf-ray`、`tailscale-*` 等头的请求、Host 不是本机的请求一律 403。Tailscale Funnel 具体加哪些头没查到文档，这一条对 Funnel 是否生效**没确认**。
- **人的 STOP 压过远程**：面板、全局键和终端 `stop` 之后 10 秒，MCP 来的 move / look / mouth / do_skill 被拒（`app.Remote`）。速度为零的 move 例外，它就是 stop。自带的 Muse runner 和语音会话直接结束。三条路都走 `Bridge.operator_stop`。开始一个 Muse 任务不清这 10 秒。
- **关闭的顺序**：`Bridge.close()` 先 `Controller.refuse_new()`（之后只收 stop），再发 stop，再关 Muse、语音、MCP、面板，最后 `controller.close()` 发最后一次归零。关闭期间连上的新 controller 也会被 `refuse_new()`。
- **换鸭子**：新地址先连，连上了才写进 toml。连不上回到旧的；旧的也连不上就落到 fake，并在面板顶上出提示（`notice`，短的；`notice_detail`，完整原因）。app 和窗口启动时连不上也落到 fake（`start(fallback=True)`），终端模式照旧报错退出。
- **页面上的"不可用"和 bridge 的拒绝是同一条规则**：`Controller.walk_refusal()` 和 `skill_refusal()` 用的是 `move()` / `do_skill()` 自己的检查，面板据此把走路键和 skill 画成不可用，并显示原因。被拿起（`picked_up`）默认不拦（`refuse_when_picked_up = false`），只有 policy 变成 `held` 才拦。
- **临时 MCP token 一次运行一个**：`Bridge.mcp_temporary_token` 在启动时生成，MCP 开关几次都用它。环境变量里的 token 不经 `/api/mcp-token` 给出去。
- **工具说明按生效的上限生成**：`tools.tool_specs(limits)`。MCP 公网模式用 `public_limits()`，Muse runner 和语音用本地上限。
- **Settings 写回 toml**：`config_edit.py` 只改那几行，注释保留。写之前先用 `Config` 验证，不合法就不写。命令行给的 `--port`、`--mcp` 不写进文件，保存设置也不会冲掉它们。
- **密钥**：只读环境变量。从 Finder 启动的 app 没有 shell 的环境，所以启动器读 `~/.duck-bridge.env`。没有做"在 Settings 里输入 key"，因为那就得把 key 存到某个文件里。

### Mac 部分怎么写的（都没在 Mac 上跑过）

- `.app` 的启动器最后一行是 `exec .venv/bin/python -m duck_bridge.cli --window --app`。这样 macOS 启动的那个进程就是 Python 本身，Dock 图标和窗口属于同一个进程。菜单栏名字靠改 `NSBundle.mainBundle().infoDictionary()`，Dock 图标靠 `setApplicationIconImage_`。**是否真的只有一个图标、名字是否正确，要在 Mac 上看。**
- Cmd-Q、Dock 退出、注销都走 `NSApp terminate:`，进程在 AppKit 里直接结束，不回到 Python。所以注册了 `NSApplicationWillTerminateNotification`，在里面通知 bridge 并等它最多 3 s 把 stop 发出去。
- 信号用 `PyObjCTools.MachSignals`，因为主线程待在 AppKit 的 run loop 里，Python 自己的 signal handler 可能很久不执行。
- 全局热键在 app 里用 AppKit 的 `NSEvent` global + local monitor，装在主线程上，不用 pynput（review 指出 pynput 在后台线程调 TIS API，macOS 14 以后可能直接崩）。终端模式（没有 Cocoa run loop）在 Mac 上用 Quartz event tap（见下），别的系统用 pynput。两条路都先问 `AXIsProcessTrusted()`。
- 即使这些全失效，robotd 自己的 500 ms deadman 仍然会停下鸭子。
- 启动器由 `scripts/make-mac-app.sh` 里的 `write_launcher` 生成：路径用 `printf %q` 写进去，脚本正文是不展开的 heredoc。找不到目录时的提示用 `osascript -e 'on run argv' ... "$REPO"`，路径作为参数传进去，不拼进 AppleScript。Linux 上用替身 python 和替身 osascript 测过 8 种路径（空格、单引号、双引号、`$`、反引号、反斜杠、换行）。
- 终端模式的全局热键在 Mac 上改成 Quartz 的 `CGEventTapCreate`（session tap、只听不拦、key-down），跑在自己的线程和 CFRunLoop 上，不再用 pynput。tap 被系统关掉（超时或用户输入）时回调里重新打开。Quartz 来自 pynput 依赖里的 `pyobjc-framework-quartz`，没加新依赖。按键码用美式 ANSI 键盘的码，标点键不支持，会说明。
- 没权限时的提示 `hotkey.not_trusted()` 会写出 `os.path.realpath(sys.executable)`，也写进日志。

### Mac 上还没验证的（Linux 上只能用替身测）

- **TCC 认的是谁**：app 的启动器最后 `exec` 进 uv 的 Python。macOS 的辅助功能和输入监控权限认的是 `Duck Bridge.app`，还是那个 Python 程序，还是两者都要，没确认。提示里两个都写了。
- **Quartz event tap**：pyobjc 的真实调用签名是照 pynput 的写法抄的，没在 Mac 上调过。tap 是否真能在终端里收到全局按键、被系统关掉后能否重开，都没确认。
- **终端模式下 macOS 认的是终端 app**：这是按文档推的，没确认。
- **`osascript` 的提示**：`display alert` 拼接的写法和真实 osascript 的表现没跑过，只用替身检查了参数。
- **一个图标、菜单栏名字、Cmd-Q 的 3 s 等待**：同上一节，都要在 Mac 上看。
- **pynput 的旧路径**（非 Mac 的终端模式）还在，Mac 上不再走它。
- Settings 里很长的 Python 路径在 1280×828 下会换行，不会撑出滚动条（Linux 的 Chromium 上看过）。Mac 的 WebKit 没看过。⌃ 在 Linux 的字体里画得像 `^`，Mac 上应该正常。

### Muse 协议里自己定的、没法确认的

- Chat Completions 的图片格式：`image_url` + data URL。有 400 回退。
- 语音 delegation "一步里的调用都回完"没有明确标记。现在的做法：最后一个结果发出后 0.25 s 内没有同一个 delegation 的新调用，就发 `delegation.response.create`（`voice.py` 的 `STEP_DEBOUNCE_S`）。
- `turn_detection` 发的是 `{"type": "native_vad"}`；`delegation.item.create` 和 `delegation.response.create` 里都带了 `delegation_id`。服务端错误事件的形状是猜的，读不出来时原样显示。
- sounddevice 的真实收放音没跑过（这台机器没有 PortAudio）。

### 环境

- 这台 Linux 上 uv 默认选了 Python 3.13，已加 `.python-version` 固定到 3.12。
- 仿真（无摄像头）下跑过：单元测试、`-m sim`、面板按键测试、MCP 客户端走一遍 8 个工具中的 7 个（`get_frame` 在 fake 上测）。
- 面板按键测试现在还包括：点不可用的按钮会写原因、提示 6 秒后消失、拦掉 `/api/stop` 时出现 `STOP NOT DELIVERED` 并在 STOP 送到后消失、改写 `/api/state` 假装 Muse 在开时框里的空格也是 STOP、Settings 三种尺寸不滚动、Settings 里 BACKSPACE 回主界面。
- 没做到的：子网广播地址（如 `192.168.1.255`）认不出来，要子网掩码。Head step 没有硬上限，Settings 里它旁边不写 limit。
- fake 后端的 ToF 数据改成和真机、仿真同方向：第 0 行是远处，第 7 行是脚前的地面。

### 最后一轮复核后又改的

- 按下按钮后，页面一直不可用到这次请求有回音（之前固定 500 ms，bridge 慢的时候会连发两条）。
- STOP 每次只等 0.6 秒，三次没回音就把状态大字换成 `STOP FAILED`。Settings 页的 STOP 也照这个做。
- 关停时等 Settings 里还在进行的换鸭子操作结束，再关最后一个 controller。
- 启动回落到 fake 的原因写在 Settings 的 Connection 卡片里，不只放在 tooltip。
- 没做：子网广播地址（比如 192.168.1.255）还是会被接受，判断它要知道掩码。顶栏同时出现 Muse、MCP 和警告三个 chip 时，1280 宽下警告会被截断，完整原因在 Settings。
