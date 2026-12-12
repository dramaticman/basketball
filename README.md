# 黑子的篮球：街头对决 — 每日任务脚本

基于 ADB + 图像识别的 MuMu 模拟器每日任务自动化脚本。

## 环境

- Python 3.10+（依赖：numpy、pillow、pyyaml）
- MuMu 模拟器（ADB 已开启），游戏横屏渲染 1600×900
- 已从本机探测：设备 `127.0.0.1:7555`，ADB 路径 `C:\MyApp\MuMuPlayer\nx_device\15.0\shell\adb.exe`

## 安装

```bash
cd game_bot
python -m pip install numpy pillow pyyaml
```

## 使用

```bash
# 查看执行计划（不操作设备）
python main.py --dry-run

# 运行全部任务
python main.py

# 只跑某个任务（调试用）
python main.py --only T1
python main.py --only T3,T5

# 清空当日断点重新跑
python main.py --reset

# 详细日志
python main.py -v
```

## 任务清单

| ID | 任务 | 完成判定 |
|---|---|---|
| T1 | 每日免费礼物 | "免费"变"已领取"（绿色对勾） |
| T2 | 每日签到 | 弹出"恭喜获得"，固定第一个执行 |
| T3 | 每日抽奖（心愿扭蛋） | 下滑匹配"心愿扭蛋"→免费抽→弹窗 |
| T4 | 每日消费1000金币 | 蜂蜜柠檬买5个（200×5） |
| T5 | 潜力抽奖 | 潜力获取→免费抽1次→弹窗 |
| T6 | 每日集训营训练 | 托管计时出现即完成 |

## 核心机制

1. **弹窗登记表**（`config.yaml` 的 `popups`）：每个弹窗配识别信号 + 关闭方式 + 是否自动关
   - 签到弹窗 → 右上角 X（关本体）
   - 恭喜获得 → 顶部正中（避开"再抽1次"等危险按钮）
   - 加入赛区 → 右上角 X；托管结果 → 底部"点击屏幕继续"
   - 赛季重置 → "点击屏幕继续"；玩法介绍 → "下一步"；战术介绍 → "确认"（新号必经流程，自动逐个关闭）
   - 购买弹窗 → `auto_close: false`，保留给任务流程
   - **陌生弹窗** → `unknown_policy: abort`，检测到未登记面板直接抛异常截图
2. **主界面双条件**：底部菜单栏模板 + 无任何登记表弹窗。签到弹窗虽露出底部菜单栏，也不会被误判为主界面
3. **界面断言**：入口步骤配 `expect_not: at_main`，点击后仍在主界面即抛异常，防止在错误界面乱点
4. **幂等跳过**：T1 检测"已领取"自动跳过，避免重复消费
5. **断点续跑**：进度写 `state/progress.json`，按日期重置
6. **异常保护**：
   - 下滑最多 12 次找不到目标 → 抛异常（活动到期/界面变化）
   - 游戏不在前台 → 抛异常（掉线/切走）
   - 异常自动截图到 `logs/error_*.png`
5. **防封号节奏**：操作间隔带随机抖动

## 配置

所有坐标、延时、信号阈值都在 `config.yaml`。界面改版后只需改配置，不用动代码。

- `common`：返回按钮、弹窗关闭坐标
- `signals`：界面状态检测特征（模板匹配/颜色/亮度/绿色占比）

模板库在 `templates/`：
- `main_menu.png` — 主界面底部菜单栏，判断"已回主界面"（亮度判断会误判浅色二级页）
- `congrats_banner.png` — "恭喜获得"蓝色横幅，位置随弹窗类型变化，在左上角区域搜索
- `signin_button.png` — 签到弹窗右下"签到"按钮（该弹窗顶部不暗，不能用恭喜获得信号）
- `purchase_dialog.png` — 商城"购买商品"标题（弹窗默认数量1，脚本点+号4次调到5）
- `wish_gacha.png` — 下滑列表中的目标项
- `honey_icon.png` — 蜂蜜柠檬×10 的纯瓶身图标（刻意避开"日限购 x/100"动态数字，购买后数字变化不影响识别；配 `reset_swipe` 先回顶部再找第3行第3列）
- `camp_timer.png` — 托管中的正向计时面板（托管前同区域蓝色按钮会被颜色判断误判）
- `tasks`：每个任务的步骤序列

## 坐标采集

坐标基于真实 1600×900 画面，已从现场采集。如需重新采集：

1. 用 ADB 截图：`adb -s 127.0.0.1:7555 exec-out screencap -p > screen.png`
2. 用看图工具确定坐标
3. 修改 `config.yaml` 对应步骤的 `at` 字段

## 定时任务（Windows）

用任务计划程序，设置每天固定时间执行：

```
操作：启动程序
程序：C:\Users\haife\.workbuddy\binaries\python\versions\3.13.12\python.exe
参数：C:\Users\haife\WorkBuddy\2026-12-06-23-12-54\game_bot\main.py
起始于：C:\Users\haife\WorkBuddy\2026-12-06-23-12-54\game_bot
```

## 已知限制

- 游戏 UI 改版后需重新采集坐标/模板
- "恭喜获得"弹窗检测依赖横幅模板，若横幅样式改动需重录 `congrats_banner.png`
- T4 购买弹窗默认数量为1，脚本点+号4次调到5（200×5=1000金币）后确定；若游戏改默认值需调整 `tap_repeat.times`
- 掉线/更新公告/活动到期会抛异常停止，不会自动恢复（按需求设计）

## 验证记录

- T1 每日礼包：通过（已领取状态正确跳过）
- T3 心愿扭蛋：导航+下滑匹配+抽奖通过；弹窗检测修复后已验证真实弹窗可识别关闭
- T4 商城消费：端到端通过（EXIT=0）。蜂蜜柠檬×10 在列表第3行第3列，用纯瓶身图标模板识别（避开动态限购数字）；购买弹窗点+号4次到5，金币扣减 200×5=1000 已核对；`scroll_until` 连续3次命中测试通过
- T5 潜力抽奖：通过（全流程含弹窗识别与关闭）
- T6 集训营：新号实机托管成功（右侧显示"托管中(1/7) 01:20"）。`camp_result` 模板曾误裁为球员画面致正常页误判，已重裁为"点击空白区域继续"文字（真弹窗0.85/正常页0.38）；`camp_no_times` 模板实为"剩余次数("文字无判别力，已移除该跳过判据；步骤6 加 `wait_until:10` 兼容托管面板延迟
- T2 签到：修复了两个逻辑 bug——① `skip_task` 语义反了（检测到弹窗反而跳过），改用 `skip_if_absent`；② 点签到后 `tap` 提前关闭"恭喜获得"导致被标跳过，改用 `no_dismiss`。新号实机已验证"点签到→弹恭喜获得"，但签名当日已签，全链路待次日验证
- T4 新号复验：步骤3 去掉不可靠的 `daily_shop_page` 强校验（左侧菜单随展开上下移动、商品随号变化），由找蜂蜜柠檬兜底；蜂蜜柠檬一次下滑命中（score0.765），购买成功
- **新号全量复跑结果**：`完成 4 | 跳过 0 | 失败 0 | 全部完成 ✅`（T3/T4/T5/T6）

所有模板均来自真实 1600×900 画面或用户截图等比缩放，误报测试通过。

## T4 防重复消费（已购跳过）

蜂蜜柠檬×10 的"日限购: X/100"里，X 是今日已购数量。任务目标是消费满 1000 金币（5 个），所以 **X 已经 ≥5 就说明今天做过了，再买纯属浪费**。

实现：`scroll_until` 找到蜂蜜柠檬后，先用 `gate` 在其**相对位置**（卡片内"日限购"处）检测 `honey_unsold` 信号（模板为 `日限购: 0/100`）：
- 命中（仍是 0/100）→ 正常双击购买
- 不命中（5/100、10/100 等）→ `TaskSkipped` 跳过整个任务，日志记"日限购已非0/100，跳过以免重复消费1000金币"

要点：
- 用**相对位置**（`offset: [19,90]`）而非固定坐标，商品列表怎么滚都不影响
- 模板必须 `step: 1`：限定小区域时 step2 会错位 1px，分数从 1.00 掉到 0.81
- 阈值 0.9：0/100=1.000，5/100≈0.83、10/100≈0.69
- 已知局限：5/100 的余量较小（0.83 vs 0.9），极端渲染差异下**可能漏判导致多买一次**；宁可漏判不多买是当前取舍（实测 10/100 已稳定跳过）

## 复盘素材采集（未知画面自动留证）

遇到不认识的画面时自动截图 + 记录上下文，方便事后补模板。

**目录（按账号隔离）**：
```
logs/unknown/<account>/<日期>/
  <时间戳>_<任务>_s<步骤>_<原因>.png
  index.jsonl
```

**触发时机**：
| reason | 触发点 |
|---|---|
| `unknown_popup` | 检测到未登记的陌生弹窗（abort 前） |
| `task_failed` | 任务步骤最终失败 |
| `required_missing` | 必需信号未出现（同时补算分数，看是否"擦线"） |

**index.jsonl 示例**：
```json
{"ts":"2026-12-08T23:28:32","account":"acc01","task":"T99","step":"3",
 "reason":"required_missing","signal":"camp_timer","score":0.399,"threshold":0.8,
 "shot":"1796743712_T99_s3_required_missing.png"}
```
复盘时按 `reason`/`signal` 分组看，`score` 接近 threshold 的就是"将信将疑"、最该重裁模板的。

**其他**：
- 去重：同 任务/步骤/原因/信号 且画面 pHash 相近（≤6）10 分钟内只存一张
- 保留 7 天（`state.unknown_keep_days`），启动时自动清理
- 账号维度靠 `device.account` 区分，多开时每个号填不同值

### 已知未覆盖场景
- 比赛结算页"点击屏幕继续"：托管比赛结束后出现，目前未登记为弹窗，会让 ensure_main 卡住；需待托管结束补录模板
- 误触"开始匹配"会进入 VS 准备/比赛流程，消耗次数（T6 托管按钮坐标需确保准确）
- 全量约 15 分钟（纯 Python 模板匹配较慢），可装 opencv 提速
- 封号风险由使用者自行承担，游戏协议通常禁止第三方自动化脚本

---

## 多开（多账号并行）

单个实例同一时刻只能登一个号，所以多开 = 每个实例一个 worker 常驻，从队列里不断取号。

```bash
python tools/setup_instances.py --count 3   # 建实例 + 统一 1600x900/dpi240 + 下行 2C/2G/30fps + 机型指纹
python tools/import_accounts.py a.csv      # 批量导入账号（csv/txt，去重，自动备份）
python run_all.py --no-launch              # 正式跑（模拟器已开好）
python run_all.py                          # 正式跑（自动开实例并拉起游戏）
python run_all.py --status                 # 今日进度
```

### 配置
```yaml
instances:                       # 几开就写几项；adb 端口自动发现，不用手填
  - { id: inst0, muum_index: 0 }
  - { id: inst1, muum_index: 1 }
max_parallel: 3                  # 同时跑几个实例
```

`MuMuManager info -v all` 是端口的唯一可靠来源——本机 0 号实例实际是 **16384**，
配置文件里历史值 7555 是旧版规则，写死端口会连到不存在的设备。

### 切号判定（为什么能省时间）
worker 每取一个号，先读 MuMu 个人中心里的账号 ID：

- 读出的 ID 等于目标号 → **不切号**，直接跑（省 1.5~2 分钟）
- 读不出 / 不等于 → 强制切号

ID 识别用 0-9 字形模板做滑动匹配（`core/digitocr.py`）。
不能用等宽切格：实测 `1` 墨迹只有 4px 宽、`0` 有 10~11px，切格会在第 5 位后整体错位。
识别不确定时返回 None，调用方降级为强制切号——**绝不猜**，避免跑在错误账号上。

生成/补齐模板：
```bash
python main.py --instance inst0 --capture-id      # 打开个人中心读 ID 并存图
python tools/build_digit_templates.py --shot logs/capture/id_xxx.png:30790421
```
两个号的 ID 合起来覆盖 0-9 即可（30790421 覆盖 0-4/7/9，7187965 覆盖 5/6/8）。

### 去重与失败标记
- **一次启动内**：队列 + 跨进程锁，一个号只会被一个实例跑一次
- **跨批次**：当日已 `ok`/`partial` 的号不再进队列（`--rerun-done` 可强制）
- **失败不重试不静默**：写入 `state/accounts_status.json`、`state/needs_human.json`，并留 `logs/<account>/` 日志与截图
- 进程崩溃：队列里 `running` 的号下次启动自动放回 `pending`

### 性能（15min → 目标 7min/号）
| 优化 | 效果 |
|---|---|
| `vision.raw_screenshot: true` | screencap 原始像素替代 PNG：单张 **2.6s → 0.4s**（PNG 解码是纯 Python） |
| `state.debug_shots: false` | 不再每步前后各存一张（每号约 140 张） |
| 悬浮球两级匹配 | 全屏 step=1 要扫 130 万位置（6s），改粗搜+精修后 1s |

### 已知限制
- 单实例超时保护默认 60 分钟（`--timeout`），不重启实例，失败号进人工清单
- 同机多开仍共享出口 IP，账号存活率由平台风控决定，指纹差异化只能降低关联信号
- 每号都切号时，登录环节是主要风险点：验证码/风控失败会标记 `login_failed` 并跳过该号

---


图像处理是**纯标准库手写**的 PNG 解码 + 模板匹配，**不需要 PIL / opencv**。唯一必需第三方库是 `PyYAML`。

### 1. 环境
```bash
python --version                 # 需要 3.10+（代码用了 list[int] / str | None）
pip install pyyaml               # 唯一必需依赖
pip install numpy                # 可选，模板匹配快数倍
```

### 2. 复制整个 game_bot 目录
`config.yaml`、`templates/`（23 个 png）、`core/`、`main.py` 必须一起复制，**模板不能少**。

### 3. MuMu 模拟器设置（关键）
| 项 | 要求 | 说明 |
|---|---|---|
| **显示分辨率** | **必须是 1600×900（横屏）** | 所有坐标与模板都基于此；不一致会整体错位，这是最常见的坑 |
| ADB 调试 | 开启 | 设置 → 其他 → ADB 调试 |
| 端口 | 默认 7555 | 不同则改 `device.serial` |
| 游戏 | 已安装并登录 | 渠道服包名不同需改 `device.package` |

### 4. 改 config.yaml 的 adb 路径
```yaml
device:
  serial: "127.0.0.1:7555"
  adb_path: "C:\\Program Files\\Netease\\MuMuPlayer-12.0\\shell\\adb.exe"   # 改成新电脑实际路径
```
MuMu 的 adb 一般在安装目录下的 `shell\adb.exe`（便携版可能在其他目录）。

### 5. 自检（推荐第一步就跑）
```bash
python main.py --doctor
```
逐项检查 Python / PyYAML / numpy / adb 路径 / 设备连接 / **渲染分辨率** / 游戏包名 / 模板数量，
未通过项会直接给出修复提示。全部 `OK` 再往下跑。

### 6. 试运行
```bash
python main.py --dry-run    # 只看执行计划
python main.py -v           # 正式运行
```

### 适配注意事项
- **分辨率不一致**（如 1280×720）：不要试图改坐标，直接把 MuMu 改成 1600×900；若必须用其它分辨率，需要重新采集全部坐标和模板
- **Windows 路径**：`config.yaml` 里反斜杠要写双反斜杠 `\\`
- **Python 不在 PATH**：用完整路径调用，如 `C:\Python313\python.exe main.py --doctor`
- **杀软拦截**：部分杀软会拦 adb.exe，需加白名单
- **无需安装**：PIL、opencv、node、浏览器驱动都不需要
