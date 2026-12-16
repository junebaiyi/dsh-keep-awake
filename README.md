# DSH 息屏守护（dsh-keep-awake）

Windows 桌面小工具：监视 DSH 与「大肥鱼工作台」的会话进度缓存。有任务在跑就保持屏幕常亮；任务全部结束、且用户没有操作电脑、空闲满设定分钟数后，自动锁屏并按配置进入睡眠 / 休眠。

## 功能

- **任务在跑保持亮屏**：通过 `SetThreadExecutionState` 阻止息屏与睡眠。
- **关闭窗口 = 收起到托盘**：后台继续守护，系统托盘双击 / 右键菜单可重新打开、立即扫描、暂停或退出；单实例运行。
- **键鼠操作自动停表**：每秒只用 `GetLastInputInfo` 做一次极廉价检查，检测到键鼠新操作就重置空闲倒计时。用户在用电脑时不会触发息屏。
- **低频扫描**：每 `scan_minutes` 分钟（默认 5 分钟）才扫描一次会话缓存；平时每秒只做输入检测，不读磁盘。
- **唤醒自动重来**：从睡眠 / 休眠唤醒后自动重新开始空闲计时并尽快重新扫描。
- **高 DPI 深色界面**：缩放按系统 DPI 自动适配，规则改动即时生效并保存。
- **空闲到点动作**：仅锁屏 / 睡眠 / 休眠 可选；手动按钮「立即锁屏休眠」带确认。

## 环境

- Windows 10 / 11
- Python 3.10+（实测 3.13，需带 tkinter）
- 依赖见 `requirements.txt`：`Pillow`、`pywin32`

## 安装与启动

```powershell
git clone https://github.com/junebaiyi/dsh-keep-awake.git
cd dsh-keep-awake
pip install -r requirements.txt
python dsh_keep_awake.py
```

双击 `启动DSH息屏守护.bat` 也可以启动（优先使用项目内 `.venv\Scripts\pythonw.exe`，否则要求 `pythonw` 在 PATH 中）。

## 命令行参数

| 参数 | 作用 |
|---|---|
| `python dsh_keep_awake.py` | 启动守护（图形界面 + 托盘） |
| `python dsh_keep_awake.py --check` | 不启动界面，打印各来源的活跃 / 扫描统计 JSON 后退出 |
| `python dsh_keep_awake.py --make-icon` | 重新生成同目录的 `dsh_keep_awake.ico` |

## 配置

首次运行会在脚本同目录生成 `dsh_keep_awake.config.json`（字段示例见 `dsh_keep_awake.config.example.json`）：

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 守护总开关 |
| `keep_busy` | `true` | 任务运行时保持屏幕常亮 |
| `auto_sleep` | `true` | 任务结束后自动锁屏 / 休眠 |
| `minutes` | `10` | 空闲等待分钟数（1–600） |
| `scan_minutes` | `5` | 会话缓存扫描间隔分钟数（1–30） |
| `stale_minutes` | `15` | 会话文件多久没改动就不再视为活跃（1–240） |
| `action` | `"睡眠"` | 到点动作：`睡眠` / `休眠` / `仅锁屏` |
| `dir` | `%USERPROFILE%\.dsh\storages\session_projcache\sessions` | DSH 会话缓存目录 |
| `fish_enabled` | `true` | 是否同时看护大肥鱼工作台 |
| `fish_dir` | 脚本目录下 `大肥鱼工作台\引擎数据\.dsh\storages\session_projcache\sessions` | 大肥鱼会话缓存目录 |

`dsh_keep_awake.config.json` 与 `dsh_keep_awake.log` 含本机路径，已加入 `.gitignore`，不要提交。

## 判定规则

- 活跃会话：会话 JSON 中 `rows.turnBoundary.val.openTurnStartSeq` 非空（进行中的回合），或 `rows.inbox.val.queues` / `claim.pending` 非空（待处理排队消息）。
- 只把最近 `stale_minutes` 内改动过的会话视为活跃，避免历史残留卡住状态。
- 若目标目录不存在，界面会显示「目录异常」并写入警告日志。

## 说明与限制

- 依赖 DSH / 大肥鱼当前版本的会话缓存结构；版本升级后如字段变化，需要调整 `inspect_sessions` 中的解析逻辑。
- 锁屏与睡眠使用当前登录会话权限（`LockWorkStation` / `SetSuspendState`）。
- 只在 Windows 上可用。
