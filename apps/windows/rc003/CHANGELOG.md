# Changelog — Remote Mic RC003 (Windows)

内部构建版本号来自 `installer/RemoteMicRC003Setup.iss` 的 `AppVersion`
（当前 `0.1.0-candidate.5`），仓库级 tag 只作为发布编号，两者对应关系以每条
发布说明为准。正式版 tag 格式：`v<内部版本>-windows`；候选版为
`v<内部版本>-windows-rc003-candidate.<序号>`。候选序号通常只在 tag 里，但
**本地构建没有 tag**，序号就无处可放 —— 于是直接写进内部版本号，好让新旧两个
构建在文件名上就能分辨。见下方 `[Unreleased]` 的第一条。

## [Unreleased]

**内部构建版本号：`0.1.0-candidate.5`**（上一版 `0.1.0-candidate`）。这是一次**本地构建**：
没有发布、没有 tag，也**没有安装** —— 现有的 `0.1.0-candidate` 安装保持原样，新构建只落在
`dist\RemoteMicRC003\`，并排放在旁边。构建步骤与实测状态见仓库外的 `_live/README.md`。

输入缝（input seam）的桥接侧：麦克风键的决策不再只能是合成按键，也可以作为消息走本地
命名管道。设计说明与全部实测证据在仓库外的 `docs/input-seam.md`，此处只记录对使用者与
维护者可见的变化。

### 新增

- **`voice_trigger` 传输选择**：新增 `voice_trigger` 配置项（`keyboard` / `ipc`，**默认
  `keyboard`**），已有安装的行为不变。`ipc` 把按下/释放作为消息发给 VoiceTyper，于是
  “主机当时是否在线”成为一个日志字段，而不再只能是沉默。动机是实测出来的
  2026-09-18：205 次桥接会话发出和弦，主机只接收 70 次，两边日志都无法说出另外 135 次
  去了哪里。
- **`ipc` 永不回退成合成按键**：主机不在、握手失败、管道中途断开，都只上报结果。静默回退
  会重新制造这条缝要消除的那个缺陷——一次打进空气、日志里没有任何痕迹的按键。
- **可选的 `voice_mirror_chord`（默认 `false`）**：`ipc` 下帧被主机接受后，再把配置的
  和弦（如 `ralt+f5`，即遥控器麦克风键绑定的同一组键）作为真实按键注入一次，让只监听
  热键的宿主（旧版 VoiceTyper，或任何绑定同一按键的应用）也能收到这次按下。管道仍是
  主通道；主机不在时不会注入。镜像按键**保持“注入”标记**（不携带 `VOICE_EVENT_EXTRA_INFO`，
  桥接自己的钩子不会把它改写成物理按键）：当前 VoiceTyper 会忽略注入事件，只走管道，
  不会重复录音；没有该判断的旧版 VoiceTyper 仍会照常匹配这个和弦。
  启动日志会写明是否启用，每次镜像有独立的 `voice chord mirrored after frame: …` 行。

### 修复

- **开机后前 30–40 秒遥控器无响应（2026-12-25）**：链路断开时遥控器的唤醒是一串
  **定向可连接**广播（`advertisement_type == 1`），`local_name` 为空且不发扫描响应，
  旧的名字过滤一条也匹配不到，只能等 60 s 退避计时器走完。现在唤醒观察器同时接受
  “广播地址 == 当前配对遥控器的地址”（地址仅在内存中，由每次发现的
  `DeviceInformation.id` 解析，不写入配置）；唤醒 burst 仍只触发一次，不破坏退避防抖。
- **勾选“关闭开机后自动关闭设置窗口”后，登录时窗口仍然弹出**：旧版本注册的登录计划任务
  动作是不带 `--autostart` 的裸 `RemoteMicRC003.exe`，程序因此把登录启动误判为手动启动。
  现在设置窗口启动前会在冻结且已提权的进程里检查并原地修复旧任务动作（只改指向自身
  可执行文件、且缺少 `--autostart` 的任务，用 `Set-ScheduledTask -Action` 保留触发器与
  权限设置）；修复成功的这一次启动按登录启动处理，桥接就绪后窗口立刻隐藏到托盘。
- **连接几乎从不成功：99% 的尝试死在同一个 GATT 调用上，而那里本来就有过一个能用的回退**：
  六个轮转日志（2026-09-27 → 10-29）里 `ATVV characteristic not found … (UNREACHABLE (1))`
  **4,714 次**，`voice capabilities received`（即真正连上）**45 次**；10-06、10-08、10-13
  三天一次都没连上（654 / 708 / 186 次失败）。10-29 当天 10:12:58 登录、13:33:56 才第一次
  连上，中间 3 小时 21 分钟里遥控器是死的。

  失败形状每次都一样，而且**不是设备不在**：同一次尝试里 `populate step` 用
  `get_gatt_services_async()`（未缓存的完整枚举）在 ~110 ms 内 `SUCCESS` 拿到 9 个服务；
  随后 `service step` 的 UUID 过滤查询 `UNREACHABLE` 7.7 s，紧接着
  `service step fallback` 从同一次枚举里 0 ms 找回服务；再随后 `characteristic step`
  `UNREACHABLE` 7.7 s、`found=[]`，**这里没有回退**，于是整次尝试被丢弃。三个特征 + 两次
  CCCD 重试各 7.7 s，约 38 s，而一次尝试的预算只有 20 s——这正是
  `exceeded its 20s budget at stage=before-characteristics` 那 10 行的来历。

  现在 `_require_characteristic` 在 UNCACHED 查询失败后回退到 CACHED 表（`5ec443c` 的做法），
  但**比 5ec443c 更窄**：只在 `UNREACHABLE`（传输没起来）或 `SUCCESS` 但表里没有该 UUID
  （缓存不完整）时回退；`ACCESS_DENIED` / `PROTOCOL_ERROR` 是权限与协议的判决，缓存读不出
  答案，从缓存里答会把一个清楚的失败变成一个以后才浮现的糊涂失败。

  **2026-09-29 撤销它的理由，逐条都不成立了。** 当时的理由是「陈旧缓存可能悄悄给错特征表，
  于是静默地订阅错对象，比它省下的慢更糟」。三点回应，只有第三点是新证据：
  ① 这里的缓存不是几天前的——`connect()` 在它之前刚刚用未缓存的全量枚举刷新过，而日志显示
  每一次失败尝试里那一步都成功；
  ② 订阅错不可能静默——`atvv_session.handle_control` 对非 16 kHz 的 CAPS 直接抛
  `UnsupportedSampleRateError`，而 `GET_CAPABILITIES_V10` 就在 `connect()` 末尾写出，
  错的表会让连接当场失败。这条依赖现在**写在测试文件里**，删掉那道闸门会立刻让测试红；
  ③ 不装它的代价是量出来的：4,714 比 45，和三天零连接。

  测试：新增 10 个（回退生效、健康连接不碰缓存、缓存不完整也回退、两边都没有仍抛错、
  `ACCESS_DENIED` 不许走缓存、冷线先读缓存并跳过线、冷线在缓存答不出时仍问线、
  `UNREACHABLE` 把这次尝试标记为冷、健康线路不置冷标志、16 kHz 闸门仍在），删掉原来的
  `test_the_cached_gatt_fallback_is_absent_from_the_source` 墓碑——它存在的目的就是不让人
  做这件事，现在决定反过来了，所以它必须变成正面断言而不是被删掉。变异 8 个全部按预期：
  7 个被对应测试抓到，第 8 个是**对照**（只改日志标签，无断言引用它），必须存活——它存活
  才说明这套变异检查不是一律报「抓到」。全模块 `Ran 16 tests — OK`；全套
  `Ran 1399 tests — OK (skipped=9)`，144.7 s。

  **已在真实硬件上跑过，并且已经是登录路径**：2026-10-29 14:22 一次按键走通整条缝
  （`capture source: remote (RC003)` → `CABLE Output` → 2,099 ms）；14:49 用
  `OVB_FORCE_COLD_WIRE=1` 强制冷线，特征全部取自 CACHED 表，按键仍然打出 **22 个字**
  （ASR 495 ms + 注入 135 ms）——撤销理由里「静默订阅错对象」这条因此是量出来的否定。
  15:06 起 `RC003SeamSettingsWork` 指向这棵工作副本并带登录触发器，`RC003SeamSettings`
  被停用但定义原样保留；两套并存，`switch_seam.cmd original` 一条命令即可回滚。
  仍未测到的是**真实 7.7 s `UNREACHABLE`** 那一段：14:49 是模拟冷线，不是等出来的超时。

- **开机后第一次按键要等约 20 秒才有反应**：桥接进程是在设置窗口把整套 Qt/QML 界面建好
  **之后**才启动的。实测 2026-10-04：`RC003SeamSettings` 与 `VoiceTyper` 两个登录任务相差
  **1 ms** 同时触发（`pythonw` 12:11:40.965，`voicetyper` 12:11:40.966），但桥接进程直到
  **19.8 s** 后才存在（12:12:00.789）——这 19.8 s 全部花在 `run_settings_window()` 构建
  界面上：`_auto_launch_bridge()` 位于 `apply_runtime` 内部，而 `apply_runtime` 在
  `engine.load()` 之后才被调用。桥接自身从进程启动到第一行日志只要 ~0.43 s
  （12:12:00.789 → `startup: voice trigger transport ipc` 12:12:01.217），再花 4–5 s 完成
  一次正常的 BLE 连接。

  于是这段时间里按下麦克风键，**两边日志都不会留下任何痕迹**：桥接还没起来，`MIC_DOWN`
  从未发出，VoiceTyper 自然什么都不记。**没有日志行不等于按键被忽略，只等于它从未被送达**——
  这正是这条缝要消除的那种沉默。

  现在在 `SettingsController` 构造之后、QML 引擎建立之前就启动桥接
  （`qt_settings_app.py:2816`），让桥接的启动与界面构建**重叠**，而不是排在它后面。
  `_auto_launch_bridge()` 因此改为幂等，`apply_runtime` 里原有的那次调用成为空操作；
  “保存并启动桥接”按钮仍**直接**调用 `launch_bridge()`，不受该幂等守卫影响，否则用户手动
  重启桥接的杠杆会被自己的守卫吞掉。

  **实测（2026-10-04 17:34，热重启）**：设置进程启动 → 桥接进程启动，从 **17.8 s 降到
  2.13 s**（设置进程 12:11:43 → 桥接 12:12:00.789；重启后 17:34:31.507 → 17:34:33.635）。
  仍排在启动之前的是 `QApplication` 构造与两个模型的构造，约 2.1 s——这是这个做法的地板，
  要再低就只能赶在 `QApplication` 存在之前启动。桥接之后还要 4–5 s 完成 BLE 连接，所以
  “开机后第一次按键”从约 22 s 降到约 6–7 s，**不是瞬时**。

  这条是**热重启**，不是登录。登录已补测（2026-10-05 07:56，开机 07:55:24 之后的冷启动）：
  同一对锚点、两次都是开机后的登录，**设置进程 banner → 桥接第一行日志从 17.79 s 降到
  4.30 s**（10-04 12:11:43 → 12:12:00.789 对 10-05 07:56:36.635 → 07:56:40.938），−76%。

  但**登录总时长没有变好**：进程启动到进程启动是 19.82 s → 24.42 s（10-04 的 pythonw
  12:11:40.965 → 桥接 12:12:00.789，对 10-05 的 pythonw 07:56:16.154 → 桥接 07:56:40.571）。
  差别不在这一步——同一次登录里，设置进程从进程启动到自己第一行日志（`run_settings.py:52`，
  **在那些重导入之前**）花了 **19.1 s**，而 10-04 那次只要 **2.0 s**；作为对照，同一台机器上
  完全不受本次改动影响的 `voicetyper.exe`，同一指标也从 3.33 s 变成 8.43 s。也就是说这次登录
  整体更冷更挤，而设置进程自己的冷启动现在是**新的最大项**，本次改动够不着它。真实登录的比例
  因此**仍未测准**。

  单元层另有 4 个测试，各自用一个能失败的变异证明过；全模块 `Ran 144 tests — OK`。
  **无需重新构建或安装**：`RC003SeamSettings` 的动作是 `runtime\run_settings.py`，它把
  `PYTHONPATH` 与 `sys.path` 都钉死在本仓库的 `src` 上，并在导入到别的树时拒绝启动——
  所以下一次登录跑的就是这份源码。

- **开机后第一次按键要多等约 1.7 秒**：桥接的播放端点是**第一次按键时**才打开的，而且按
  fail-closed 顺序排在主机快捷键**之前**（`app.py:_handle_mic_button_pressed`）——于是这次
  打开花掉的每一毫秒，都变成“已经按下、但主机还没开始录音”的空白。

  实测 2026-10-04，取自桥接自己的日志、22 次启动（`_live/_bridge_first_press_cost.py`）：
  这次打开耗时 **最小 92 ms / 最大 8031 ms / 均值 1723 ms**，且主机快捷键紧跟其后发出
  （三次样本：触发 → 打开 8031 ms、6192 ms、1814 ms，打开 → 快捷键各 +3/+3/+4 ms）。
  作为对照，同一次运行里之后每一次按键的“触发 → 第一帧 PCM”是 **n=482，均值 102 ms**。

  归因（`_live/_playback_open_cost_cold.py`，三个全新进程，总计 **1591 / 1643 / 1664 ms**）：
  其中约 **1.35 s** 花在 `audio_output.enumerate_output_endpoints()`——这是进程里**第一次**
  调用 `sounddevice`，`import sounddevice`、PortAudio 的 `Pa_Initialize` 与全设备枚举都发生在
  这里，因为 `audio_playback` 把那个 import 推迟到了 `open()` 内部。同一进程里第二次打开只要
  **7 ms**，所以这是一次性开销，不是每次按键都要付。

  现在改为在 `_connect_once()` 末尾打开，即**每次连接成功时**：开机时这笔开销被挪到 BLE 连接
  那一步，按键路径上不再有它。失败不影响连接、也不上锁——`_open_playback_for_new_session()`
  自己吞掉异常、把 `self._playback` 留成 `None`，按键时仍会重试并按 fail-closed 处理；连接处
  另有一层 try/except，因为一个“顺手做的”动作不该能把一次成功连接变成失败连接。也没有引入
  新状态：第一次按键之后这个 sink 本来就一直开着，`_cleanup_once()` 在每次断连时关闭它，
  所以重连会在这里重新预开。

  **尚未在真实登录中生效过**：2026-10-05 07:56 那次登录确实加载了这份改动（`app.py` 的
  mtime 是 00:57，早于 07:55:24 的开机），但 RC003 从登录起就一直连不上
  （`ATVV characteristic not found`；登录后 10 次尝试、0 次成功），而预开在 `_connect_once()`
  的**末尾**、连接成功之后，所以那次登录根本没走到它。这个失败是每天都有的常态（10-01 至
  10-05 分别为 68 / 7 / 174 / 59 / 10 次），不是本次改动引入的。上面 1723 ms 的样本里既有
  登录也有手动重启，登录后第一次按键的实际收益仍只是推测。单元层 2 个测试，各自用一个能
  失败的变异证明过（删掉调用 → `0 != 1`；删掉 try/except → `RuntimeError` 逃出
  `_connect_once`）；全模块 `Ran 69 tests — OK`。
- **投递日志对 `ipc` 说了假话**：`voice host shortcut sent: key_up ralt+f5 via ipc` 里那个
  和弦从未上线——`IpcTrigger.notify` 只发送 kind 与 `seq`，热键由主机自己解析。现在两种
  传输各自声明 `delivers_tokens`，`ipc` 行改为
  `voice host shortcut sent: key_up via ipc - frame, not a chord (seq=3)`。
- **启动日志从不说当前传输是哪一个**：`voice_trigger` 决定麦克风键走合成按键还是走命名
  管道，而这条缝依赖的正是这个值。它此前只能靠按一次键来确认，而会去问这个问题的时候，
  麦克风键往往已经不出声了。`app.py` 现在每次启动都打印一行，两个半边都写出来——`kind`
  是 `build_trigger` 实际构造的传输，`voice_trigger=` 是配置文件里的值——因为二者可能不
  一致：`0.1.0-candidate` 安装的 `config.json` 里根本没有这个键，生效的是 `keyboard`
  这个兜底值。
- **设置窗口里两个开关从来没生效过**：`setTrayEnabled` 与 `setClosePanelAfterBoot` 声明成
  裸 `@Slot()`，即注册为零参数的元方法，于是 QML 的
  `SettingsController.setClosePanelAfterBoot(checked)` 交给了一个什么都收不到的 Python
  函数：

  ```
  TypeError: SettingsController.setClosePanelAfterBoot()
             missing 1 required positional argument: 'value'
  ```

  托盘开关与“开机启动后自动关闭设置窗口”开关因此从上线起就是死的——点击无效，只往日志
  里写一条 traceback。两者都改为 `@Slot(bool)`。原有的 Python 层测试看不见这个问题，
  因为它们直接调用方法、从不经过 QML 所走的元对象；新增的契约测试改为比较“QML 传几个
  参数”与“Qt 注册成收几个参数”。
- **托盘图标点开设置窗口时，窗口不会浮到最前**：`_on_tray_show_window` 无条件调用
  `window.activateWindow()`，而 `_runtime_window` 是
  `QQmlApplicationEngine.rootObjects()[0]`——`main.qml` 的根是 `Window`，所以它是
  `QQuickWindow`，也就是 `QWindow`；`activateWindow()` 是 **QWidget** 的方法，`QWindow` 上
  根本不存在（PySide6 6.11.2 实测：`QQuickWindow.requestActivate=True`、
  `activateWindow=False`）。因此每次点击托盘都抛：

  ```
  AttributeError: 'PySide6.QtQuick.QQuickWindow' object has no attribute 'activateWindow'
  ```

  关键在于**抛出时 `show()` 与 `raise_()` 已经成功**：窗口确实出现了，只是没有浮到最前——
  当它开在你正在看的窗口后面时，这与“什么都没发生”无法区分。而日志行写的是
  `tray: failed to show settings window`，把失败归给了 show，那句话是错的。现在按窗口种类
  选择：有 `requestActivate()` 就用它（`QWindow` 的写法，注意它是**请求**，窗口管理器可以
  拒绝，所以不单独包 try/except——被拒绝不是错误），否则退回 `activateWindow()`。

  这条路径重要，是因为开机链路依赖它：`close_panel_after_boot` 会在登录后把窗口隐藏到托盘，
  而点击托盘图标是 QML 里写明的唯一回去的路。此前 `test_tray_icon.py` 只验证了图标会
  **发出** `show_window_requested`，接收它的那个槽从来没有测试——测试停在了出问题的那一层
  之前。

- **“开机时自动启动”这一行在说反话，而且它上面那个开关是死的**：这一行标题是开机自启动，
  但状态行读的是 `elevated_autostart.get_state_dict()`，它只报告
  `RemoteMicRC003-Elevated`——正是本构建特意禁用的那个任务（两个登录任务会争抢同一个单
  消费者 BLE 设备）。所以在正常运行的机器上，这一行显示的是：

  ```
  已注册，但当前已关闭。开启后下次登录会以管理员权限自动启动。
  ```

  也就是**开机自启是关的**，而同一时刻 `RC003SeamSettings` 正在每次登录时把本程序拉起来
  （实测 `Running`，1 个登录触发器，用户 `GAMER\absolut`）。一行标题为“开机时自动启动”的
  状态，却在开机这件事上笃定地说错，比没有这一行更糟。

  它上面那个开关同样是死的（裸 `@Slot()`，QML 的 `setStartWithWindows(checked)` 交给了一个
  什么都收不到的函数），而且指向的正是那个必须保持禁用的任务：点击既到不了 Python，它指向
  的任务也不该被打开。**删除它没有移除任何能力**——删除之前它也什么都做不了。之前把它留着
  并写进“已知问题”，是把它当成一个待决策项；它不是决策，是一个可修的缺陷。

  现在这一行只读、无控件，由新增的 `get_autostart_report()` 驱动：主状态取自
  `RC003SeamSettings`，旧任务的状态作为上下文；旧任务若被启用则按**错误**上报——那是活故障
  （两个登录任务、一个设备），不是外观差异。两个任务在**一次** PowerShell 调用里读完，且
  解析的是**带标签**的输出（`RC003SeamSettings=READY`），不是两行裸值：`query_state` 取的是
  最后一行，对一个任务是对的，对两个任务会静默错位，而 PowerShell 可能在值之前输出警告行。
  `get_state_dict()` 与它背后的写入路径保持原样未动——那是关于旧任务的正确函数，只是它回答
  的不是这一行的问题。钉住它的是 `test_the_autostart_row_offers_no_switch` 与
  `test_the_autostart_row_reads_the_task_that_actually_fires`，另有 10 条测试覆盖新报告，
  含“回复没有标签”与“只回来一半”两种降级为 UNKNOWN 的情形。全套 **1322 条、0 红、9 跳过**
  （`OK`）。

  三处验证方式在这一轮被**加强**，因为原先的写法只能证明“文本里没有这个词”：

  - `test_the_autostart_row_reads_the_task_that_actually_fires` 改为走 **AST** 统计
    `elevated_autostart.<name>(...)` 的**调用**，并把范围限定在
    `_refresh_start_with_windows_status` 内。原先的 `source.count(...) == 1` 数的是字符串，
    所以一个**文档字符串**提到这个函数名就会让它变红——测试的是散文而不是代码。限定范围也是
    必需的：模块级的计数无法区分读路径与刻意保留（且已不可达）的写路径，两者调用的正是不同的
    函数。
  - 离屏加载探针 `_QML_LOAD_PROBE_SCRIPT` 现在会遍历**已实例化的对象树**并报告名为
    `startWithWindowsSwitch` 的对象，
    `test_main_qml_loads_with_zero_warnings_and_a_reasonable_window_size` 断言该列表为空。
    原来只有一条读 `GeneralPage.qml` **文本**的断言，而文本无法区分一个真实控件与一行注释。
  - `_emit_autostart_state` 的文档字符串还写着 `get_state_dict()`（现在收到的是
    `get_autostart_report()`）。两者的键相同，这正是当初切换函数时这里毫无痕迹、而这一行继续
    报错任务的原因。
- **`_PipeClient` 的文档字符串承诺了一件实测做不到的事**：它写着写入“落进那个缓冲区就返回，
  即使监听端正忙”，理由是主机输入缓冲区有 64 KiB 而一帧只有几十字节。这对**正常情况**成立，
  写成无条件就不成立。实测（对端占满缓冲后不再读取）：写入先吸收 2666 帧，随后在
  65543/65536 字节未消化时阻塞 **1478.6 ms**，5 次 5 中；而 `send` 既没有传 overlapped
  结构也没有超时，所以那次停顿是无界的。

  真正让它不可达的是**调用图**，不是传输层：`notify` 只有一个调用点、本模块内没有循环、
  ping 帧定义了但从不发送、该按键按名字排除在自动重复之外——即约 1333 次按下才会遇到一个
  永不读取的对端。文档字符串现在把这一点写成**条件**而不是保证：加一个心跳、失败重试、或
  恢复自动重复条目，都会让满缓冲变得可达，而这三者都不会碰到这个文件，也不会让任何测试
  变红。
- **重连等待期间对设备视而不见，于是「它醒过来了」这件事无人知晓**：`ConnectionSupervisor`
  在两次尝试之间只是 `sleep`，期间**没有任何东西观察设备**。实测 2026-09-25：一次失败尝试
  耗时 **15.65 s**（两次 GATT 超时），其后的睡眠是 **60.017 s**（正好是 `max_retry_delay`），
  于是桥接在 `13:29:10.366`–`13:30:12.940` 之间**失明 62 s**，这期间按下的每一次键在两边
  日志里都**没有留下任何痕迹**——这正是使用者报的「前几次按键没有反应，也不出 Voice 面板」。

  新增 `advertisement_watcher.py`：订阅 `BluetoothLEAdvertisementWatcher`，遥控器重新广播时
  提前结束睡眠。四点刻意如此，每一点都对应一种写错的方式：

  - **过滤用 `identity.matches_rc003_name`**，与连接路径**同一个判断**。两份拷贝迟早会各说
    各话，而那时的症状是「watcher 为某个设备报警、连接路径却拒绝它」。
  - **扫描用 `ACTIVE`**：名字通常在 scan response 里，`PASSIVE` 不索取它——名字过滤会静默
    匹配不到任何东西，而这与「设备在睡觉」在日志上完全一样。
  - **唤醒是边沿触发的**：刚醒来的设备是**连发**广播，逐条转发会让每一条都缩短一次睡眠，
    指数退避恰好在无线电最连不上的时候被打穿。只有静默 `5 s` 后的**第一条**匹配才转发，
    于是一次醒来最多缩短一次睡眠。
  - **扫描只在等待期间运行**（`ScanningWake`）：链路已建立时不动无线电，免得与 ATVV 音频流
    抢同一个适配器。

  **它是加法，不是替代。** watcher 起不来时（没有 winrt 包、无线电拒绝、设备广播不带名字）
  `ScanningWake` 退化为普通 `sleep`，连接仍完全由原来的定时器负责——最坏情况就是今天的行为，
  这也是它能不靠硬件验证就落地的原因。测试在 `tests/test_advertisement_watcher.py`（24 项）
  与 `test_connection_supervisor.py` 新增的 2 项，全部不依赖无线电。
- **两个预算守卫都比它们守的东西小，于是守卫本身变成了故障**：`tests/test_qt_lifecycle_cleanup.py`
  用 300 s 的子进程超时跑一遍完整套件（带递归哨兵，不会无限嵌套），CI 的
  `windows-rc003-ci.yml` 给「Run test suite」这一步的预算是 10 分钟。实测 2026-09-25：单次
  套件 **322.9 s / 1350 项**，而这一步要跑约 **646 s**——因为它包含的那个测试会把整套**再跑
  一遍**（两次都是 322.9 s，正好对上）。于是 CI 的 10 分钟会在同一个 step 里那句
  `ResourceWarning:` 子串检查**执行之前**就取消这一步，把一道**内容闸门**变成一次超时。
  子进程预算改为 600 s，步骤预算改为 15 分钟。

  两处改的都只是**预算**，不是闸门本身：真正的闸门是 CI 里对 `"ResourceWarning:"`、
  `"unclosed event loop"`、`"unclosed <socket.socket"` 的子串匹配，放宽超时不会削弱它。
  而且预算小于被守对象时，失败形态是 **timeout**——粗看与它要抓的那条警告无法区分。

  **根因不在这两处，而在套件变慢了**：`test_voice_trigger.py`、`test_app_wiring.py`、
  `test_qt_settings_app.py`、`test_elevated_autostart.py`、`test_tray_icon.py` 五个模块合计
  **322 项 / 198 s**（约 0.61 s 一项，像是真实等待而非纯逻辑），占了整个套件六成。调预算只是
  让闸门重新可达；把这段时间降下来是另一件事，且属于这五个模块的改动范围。

## [0.1.0] — 2026-07-31

标签：`v0.1.0-windows`（基于 `271ed79`）

正式发布。本版本在真实 RC003 遥控器上完成逐键、语音链路验收（方向/OK/Home/
Menu/TV/Power/返回/音量± 单次触发，麦克风键启动豆包输入法并识别语音），
内容与候选版 `v0.1.0-windows-rc003-candidate.1` 相同。

## [0.1.0-candidate] — 2026-07-31

标签：`v0.1.0-windows-rc003-candidate.1`（基于 `6c33fcc`）

首个 Windows RC003 候选发布。本版本已在真实 RC003 遥控器上完成逐键、
语音链路验收（详见 README“真机验收”部分）。CI 与自动构建仍然不能
替代真机验证。

### 新增

- **Frida HID tap 旁路**：对 Windows 普通输入链路拿不到的返回、音量+、
  音量- 缺失 usages（`0xF1`、`0x80`、`0x81`），复用上游
  `remote-bridge-hub` 的 Frida Gadget WUDFHost tap 读取；扩展为上报
  遥控器全部键盘 usage，作为所有普通按键的输入旁路。Gadget 是可选的
  第三方二进制，需显式获取（`build/fetch-frida-gadget.ps1`）且验证
  固定 SHA-256 后才会启用。
- **豆包语音触发（DoubaoPhysicalizer）**：注入的右 Alt 合成事件此前被
  豆包输入法 `ImeService` 的低层键盘钩子以 `LLKHF_INJECTED` 标志忽略；
  现在附加到 `ImeService.exe` 的低层回调，只对该标记事件清除 injected /
  lower-integrity 标志并清空 `dwExtraInfo`，使豆包看到的按键形状与
  实体右 Alt 一致。默认按住模式 `ralt`、切换模式 `ralt+space`。
- **设置页独立入口**：`RemoteMicRC003Settings.exe` 与桥接 EXE 分离
  （后合并为单个 EXE，见下）。
- **按键采集/回放工具**：`src/rc003_key_test.py`、`rc003_key_probe.py`
  等诊断工具，被动记录真实物理签名，不执行映射动作。

### 修复

- **普通按键双触发**：方向键、OK 等按键按下时一次动作被触发两次。
  根因是低层键盘钩子阻塞了 `WM_INPUT` 派发，导致“先 arm 后吞键”的
  等待式方案永远慢半拍。改为由 Frida GATT tap 的独立 socket 线程在
  `NtDeviceIoControlFile` 报告到达时 arm，低层钩子零等待匹配并吞掉
  原生按键，只注入一次映射动作。方向/OK/Home/Menu/TV/Power/返回/
  音量键全部实测通过。
- **F5 语音键重复替换刷屏**：按住麦克风键期间键盘 auto-repeat 会让
  “替换为右 Alt”逻辑反复触发；为 transform 增加已按下/已发送守卫，
  只在真实按下/释放边沿各发送一次。
- **BLE GATT 特征找不到**：修复后反复出现
  `ATVV characteristic not found`；改用 `BluetoothCacheMode.UNCACHED`
  读取服务与特征，避免 Windows 缓存旧枚举结果。
- **设置保存失败且映射不生效**：配置文件改为临时文件 + fsync +
  `os.replace` 原子写入；Qt 设置保存捕获一切持久化/回读异常并在界面
  显示错误；桥接进程在按键前按 mtime 热加载新的按键映射，磁盘数据
  损坏时保留最后一份有效映射。
- **启动闪黑色命令行窗口**：桥接启动子进程与打包运行时的控制台子进程
  均使用 `CREATE_NO_WINDOW` 隐藏。
- **语音识别无声/不稳定**：语音输出改为按端点能力输出立体声并复制
  声道；解码后增加 20 Hz 一阶高通 DC 阻挡；默认增益提高到 +10 dB；
  16 kHz → 48 kHz 改有状态连续插值（对齐上游）。实机验收：豆包输入法
  能识别遥控器语音。

### 变更

- **单 EXE 行为**：合并为同一个 `RemoteMicRC003.exe`。双击（无参数）或
  `--settings` 打开设置窗口；`--bridge` 显式启动桥接进程。安装器/便携版
  的启动快捷方式统一使用 `--bridge`。
- **设置保存原子化**：`save_config` / `save_key_bindings` 走原子写入，
  不暴露半写的 JSON。
- **返回键默认映射**：保持 `delete_backward`（退格）语义；新增可选的
  “浏览器后退”动作供用户在设置页手动绑定。
- 普通按键仍通过 `SendInput` 注入映射动作；语音快捷键通过物理化的
  右 Alt 事件；两者互不混用。

### 已知限制

- 未签名，首次运行会触发 SmartScreen 提示，属预期行为。
- Frida Gadget 与 VB-CABLE 均为可选第三方组件；未显式获取/安装时，
  缺失 usages 不会被猜测伪造，语音默认没有虚拟麦克风路由。
- 遥控器没有独立物理静音键；“系统静音”只是可选手动绑定。
- 安装器与便携版运行期配置都写入 `%LOCALAPPDATA%\RemoteMic\RC003`，
  卸载不会自动删除。
