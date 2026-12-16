# DSH 息屏守护（dsh-keep-awake）

一个 Windows 桌面小工具：**有任务在跑，屏幕就不睡；任务跑完，人走了电脑才休息。**

它盯着 DeepSeek Harness（DSH）和「大肥鱼工作台」的会话缓存：只要还有任务在跑，就用系统接口阻止息屏和睡眠；等所有任务结束、键鼠也没人动，空闲满设定分钟数后自动锁屏并按配置进入睡眠 / 休眠。

当前版本：**v1.1.0** · 适用：Windows 10 / 11 · Python 3.10+

![DSH 息屏守护界面预览](docs/screenshot.png)

> 截图中的会话数量为演示数据。

## 它解决什么问题

- 挂着 AI 长任务时，人不在电脑前，Windows 却到点息屏 / 睡眠，任务被掐断；
- 或者反过来，为了跑任务手动改电源计划、临时搬一堆"防止睡眠"脚本，用完忘了恢复；
- 任务早就结束了，电脑却整夜亮着屏幕、浪费电。

这个工具把两件事自动接起来：**忙时守住亮屏，闲时准点休息。**

## 功能特性

- **任务在跑，保持亮屏**：调用 `SetThreadExecutionState` 阻止息屏与睡眠。
- **任务结束，自动休息**：空闲满设定分钟数后自动锁屏，并按配置进入睡眠 / 休眠。
- **空闲到点才锁屏**：用 `GetLastInputInfo` 每秒做一次极廉价检查，检测到键鼠操作就重置空闲倒计时；你在用电脑时始终不触发休眠。
- **低频扫描会话**：默认每 5 分钟才读一次会话缓存，平时每秒只做输入检测，不读磁盘。
- **唤醒自动重来**：从睡眠 / 休眠唤醒后自动重新开始空闲计时，并尽快重新扫描。
- **同时看护 DSH 与大肥鱼工作台**：两个来源各自统计活跃任务数，可分别开关。
- **系统托盘常驻**：关闭窗口 = 收起到托盘，守护仍在后台运行；托盘菜单可显示主界面、立即扫描、暂停 / 恢复守护、退出；同一时间只运行一个实例。
- **临时暂停 30 分钟**：主界面按钮或托盘菜单一键暂停，到点自动恢复守护，不用改任何设置。
- **开机自启动**：界面里一键开关，只写入当前用户的启动项（`HKCU\...\Run`），不需要管理员权限，可随时关闭。
- **深色高 DPI 界面**：按系统 DPI 自动缩放，规则改动即时生效并自动保存。
- **状态一目了然**：保持亮屏 / 等待空闲 / 等待任务等状态、活跃任务数、空闲计时、下次扫描倒计时、最近日志都在主界面。
- **手动动作**：「立即扫描」「重置计时」「立即锁屏休眠」（带确认）。
- **命令行诊断**：`--check` 输出各来源的活跃与扫描统计 JSON；`--version`、`--help` 便于脚本化。

## 环境要求

- Windows 10 / 11
- Python 3.10 及以上（实测 3.13，需带 `tkinter`）
- 依赖见 `requirements.txt`：[Pillow](https://pypi.org/project/Pillow/)、[pywin32](https://pypi.org/project/pywin32/)

## 快速开始

### 方式一：克隆仓库运行

```powershell
git clone https://github.com/junebaiyi/dsh-keep-awake.git
cd dsh-keep-awake
pip install -r requirements.txt
python dsh_keep_awake.py
```

### 方式二：双击启动脚本

装好依赖后，双击 `启动DSH息屏守护.bat`。脚本优先使用项目内 `.venv\Scripts\pythonw.exe`，否则要求 `pythonw` 在 PATH 中；找不到时会给出提示。

### 方式三：使用虚拟环境（推荐，不污染全局）

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\pythonw.exe dsh_keep_awake.py
```

首次运行会在脚本同目录生成 `dsh_keep_awake.config.json`（默认配置）和 `dsh_keep_awake.log`。这两个文件含本机路径，已被 `.gitignore` 忽略，请不要提交。

### 首次使用检查清单

1. 打开主界面，确认右上角「启用守护」已打开。
2. 确认两个会话目录正确（界面下方可直接修改路径，「浏览」选目录，「默认」恢复默认值）。默认路径：
   - DSH：`%USERPROFILE%\.dsh\storages\session_projcache\sessions`
   - 大肥鱼工作台：脚本目录下 `大肥鱼工作台\引擎数据\.dsh\storages\session_projcache\sessions`，也可以手动改成你的实际位置。
3. 按自己的习惯设置「空闲等待时长」（默认 10 分钟）和「锁屏后的动作」（睡眠 / 休眠 / 仅锁屏）。
4. 想让它开机自动运行，打开「开机自动启动」开关即可。

## 界面怎么用

### 顶部状态栏

- 左侧显示应用名与当前版本。
- 右侧「保持亮屏中」/ 其他状态药丸，以及「启用守护」总开关。总开关关闭后，所有自动行为都停止，窗口显示「已暂停」。

### 顶部信息卡片

- **守护状态**：环形状态图 + 当前动作说明（保持亮屏 / 空闲倒计时 / 暂停中等），标注当前活跃的会话。
- **活跃任务**：活跃会话总数，以及 DSH / 大肥鱼各自的「活跃 / 总数」。
- **用户状态**：使用中 / 空闲，并显示最近一次输入距今多少秒。
- **空闲计时**：空闲倒计时；任务结束才开始计时。
- **下次扫描**：距离下一次读取会话缓存的倒计时和上次扫描时间。

### 守护规则

| 选项 | 说明 |
|---|---|
| 任务运行时保持屏幕常亮 | 有活跃会话时阻止息屏与睡眠 |
| 任务结束后自动锁屏休眠 | 任务结束后，空闲到点自动执行锁屏动作 |
| 空闲等待时长 | 空闲多少分钟（1–600）后执行锁屏动作 |
| 锁屏后的动作 | 睡眠 / 休眠 / 仅锁屏 |
| 会话扫描间隔 | 每几分钟读一次会话缓存（1–30） |
| 会话陈旧阈值 | 会话文件多久没改动就不再视为活跃（1–240 分钟） |
| 同时看护大肥鱼工作台 | 是否同时统计大肥鱼工作台的任务 |
| 开机自动启动 | 写入 / 删除当前用户启动项 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 的 `DSHKeepAwake` |
| 大肥鱼会话目录 / DSH 会话目录 | 会话缓存目录，可点「浏览」选择或点「默认」恢复 |

「键鼠操作自动重置计时，用户在用电脑时始终不触发休眠」始终生效，无需额外设置。设置改动即时生效并自动保存。

### 快捷操作

- **立即扫描**：马上读取一次会话缓存，刷新活跃判断。
- **重置计时**：把空闲计时清零，重新开始。
- **立即锁屏休眠**：按当前「锁屏后的动作」立刻执行（会弹确认，避免误触）。
- **暂停 30 分钟**：临时暂停守护 30 分钟，期间不保持亮屏也不触发自动锁屏；到点自动恢复。暂停中按钮变成「恢复守护」，可随时手动提前恢复；暂停期间托盘菜单也有对应项。
- **使用说明 ↗**：打开本仓库主页（README）。

### 运行日志

显示最近几条日志（启动、扫描到活跃任务、已执行的锁屏动作、临时暂停与恢复、开机自启动变更等），点「打开日志 ↗」用系统默认程序打开完整日志文件。

### 系统托盘

- 关闭窗口 = 收起到系统托盘，守护仍在后台继续。
- **双击**托盘图标或右键菜单「显示主界面」可重新打开窗口。
- 托盘右键菜单：显示主界面、立即扫描、暂停 / 恢复守护、退出。
- 托盘图标为蓝色月牙样式；鼠标悬停可看到当前守护状态。

## 判定规则

- **活跃会话**：会话 JSON 中满足以下任一条件即视为活跃：
  - `rows.turnBoundary.val.openTurnStartSeq` 非空（进行中的回合）；
  - `rows.inbox.val.queues.next-turn` / `next-step` 非空（排队消息）；
  - `rows.claim.val.pending` 非空（待处理认领）。
- 只把最近 `stale_minutes` 分钟内改动过的会话视为活跃，避免历史残留让状态一直卡在「忙」。
- 只要 DSH 或大肥鱼任一来源有活跃会话，就保持亮屏。
- 若 DSH 会话目录不存在，界面显示「目录异常」并写入警告日志，同时停止空闲倒计时，不会自动锁屏；若只是大肥鱼目录缺失，界面会记录警告，仍按 DSH 的活跃状态正常守护。

## 配置说明

配置文件 `dsh_keep_awake.config.json` 与脚本放在同一目录，字段示例见 `dsh_keep_awake.config.example.json`：

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 守护总开关 |
| `keep_busy` | `true` | 任务运行时保持屏幕常亮 |
| `auto_sleep` | `true` | 任务结束后自动锁屏 / 休眠 |
| `minutes` | `10` | 空闲等待分钟数（1–600） |
| `scan_minutes` | `5` | 会话缓存扫描间隔分钟数（1–30） |
| `stale_minutes` | `15` | 会话文件多久没改动就不再视为活跃（1–240） |
| `action` | `"睡眠"` | 到点动作：`睡眠` / `休眠` / `仅锁屏` |
| `reset_on_input` | `true` | 键鼠操作是否重置空闲计时（始终重置） |
| `dir` | `%USERPROFILE%\.dsh\storages\session_projcache\sessions` | DSH 会话缓存目录 |
| `fish_enabled` | `true` | 是否同时看护大肥鱼工作台 |
| `fish_dir` | 脚本目录下 `大肥鱼工作台\引擎数据\.dsh\storages\session_projcache\sessions` | 大肥鱼会话缓存目录 |
| `autostart` | `false` | 开机自动启动（由界面开关维护） |

> `dsh_keep_awake.config.json` 与 `dsh_keep_awake.log` 含本机路径，已加入 `.gitignore`，不要提交到仓库。

## 命令行参数

| 参数 | 作用 |
|---|---|
| `python dsh_keep_awake.py` | 启动守护（图形界面 + 托盘） |
| `python dsh_keep_awake.py --check` | 不启动界面，打印各来源的活跃 / 扫描统计 JSON 后退出 |
| `python dsh_keep_awake.py --version`（`-V`） | 打印版本号后退出 |
| `python dsh_keep_awake.py --help`（`-h`） | 打印帮助后退出 |
| `python dsh_keep_awake.py --make-icon` | 重新生成同目录的 `dsh_keep_awake.ico` |

`--check` 的 JSON 中包含 `_version`、各来源是否可用、活跃会话数与总数、扫描间隔与陈旧阈值、当前动作等，便于排查环境问题。

## 常见问题（FAQ）

**Q：任务明明结束了，为什么还没锁屏？**
A：检查三个地方：① 「任务结束后自动锁屏休眠」和「启用守护」是否开启；② 「空闲等待时长」还没走完；③ 最近还在用键鼠，键鼠操作会重置倒计时；④ 刚做的日志扫描可能还没到下一个 `扫描间隔`（可点「立即扫描」）。另外，会话文件在 `stale_minutes` 内改动过且存在未结束的回合时仍会被视为活跃。

**Q：开了开机自动启动，怎么取消？**
A：在界面把「开机自动启动」关掉即可；它会删除 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 下的 `DSHKeepAwake` 值。失败时界面开关会自动恢复原状并在日志中记录「开机自启动设置失败」。

**Q：求助，界面提示「目录异常」怎么办？**
A：说明配置的设备目录不存在。点击对应目录行的「浏览」重新选择会话缓存目录，或点「默认」恢复默认路径；确认 DSH 或大肥鱼已经至少运行过一次并生成了 `.dsh\storages\session_projcache\sessions`。

**Q：关闭窗口后程序去哪了？**
A：程序缩到了系统托盘，守护还在。双击托盘图标重新打开主界面；右键菜单「退出」才是真正退出。重复启动会提示已在运行，只有一个实例。

**Q：临时暂停和关闭「启用守护」有什么区别？**
A：临时暂停 30 分钟到点自动恢复；关闭「启用守护」是持久的，需要你手动再打开。

**Q：会用到管理员权限吗？**
A：不需要。锁屏 / 睡眠使用当前登录会话权限；开机自启动写在当前用户注册表项。需要管理员权限的场景（例如修改系统级电源计划）本工具没有做。

**Q：报错缺少 `win32api` / `PIL`？**
A：在运行环境中执行 `pip install -r requirements.txt`；使用 `.venv` 时注意用 `.venv\Scripts\python.exe` 安装和运行。

**Q：支持 macOS / Linux 吗？**
A：不支持，只面向 Windows（依赖 Win32 API 与 tkinter）。

## 项目结构

```
dsh-keep-awake/
├── dsh_keep_awake.py                  # 主程序（Windows 托盘 + tkinter 界面 + 守护逻辑）
├── dsh_keep_awake.ico                 # 界面与托盘图标
├── dsh_keep_awake.config.example.json # 配置示例
├── 启动DSH息屏守护.bat                 # Windows 启动脚本
├── requirements.txt                   # Python 依赖
├── docs/
│   └── screenshot.png                 # 界面预览截图
├── CHANGELOG.md                       # 版本更新记录
├── LICENSE                            # MIT 许可
└── README.md
```

运行时会在脚本同目录生成 `dsh_keep_awake.config.json`、`dsh_keep_awake.log`（已在 `.gitignore` 中忽略）。

## 开发与验证

- 主程序单文件、仅依赖 Pillow 与 pywin32，克隆即可运行。
- 修改后可做基础检查：`python -m py_compile dsh_keep_awake.py`，以及 `python dsh_keep_awake.py --check` 查看扫描结果。
- 改动后请用虚拟环境或临时目录测试，避免把本机配置提交进仓库。

## 版本记录

见 [CHANGELOG.md](CHANGELOG.md)。当前版本 **v1.1.0**：新增临时暂停 30 分钟并自动恢复、开机自启动开关、使用说明入口、界面布局与版本展示优化，补充完整文档与截图。

## 许可

[MIT](LICENSE)
