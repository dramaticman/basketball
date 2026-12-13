"""账号切换：MuMu 个人中心 → 切换帐号 → 密码登录 → 进入游戏。

所有坐标基于 1600x900 实测（2026-12-11）：
  悬浮球       位置可变 → 模板搜索（mumu_float_ball.png）
  ID 右侧 ">"  (330, 95)
  切换帐号      (809, 285)
  添加账号      (800, 755)
  登录其他账号  (796, 617)
  其他登录方式  (759, 621)
  账号输入框    (800, 402)
  密码输入框    (800, 454)
  勾选协议      (638, 527)
  登录按钮      (800, 574)
  登录页点击开始 (800, 470)

要点：
- 密码不能一次 input text 灌进去（实测 11 位只进 4 位），必须分段 + 停顿。
- 切号前后都要清场：主界面可能被活动层（右上角 ×）或签到弹窗挡住。
"""

from __future__ import annotations

import time
from pathlib import Path

from .adb import ADB
from .engine import Engine, GameAborted
from .image import mean_brightness


# 悬浮球模板匹配下限：亮色大厅背景下实测 0.75~0.79，0.9 会误判"找不到"
FLOAT_BALL_MIN = 0.62
# 个人中心面板区域（左侧），用于校验面板是否已打开/收起
PANEL_PROBE_BOX = (10, 300, 300, 560)


class AccountSwitcher:
    # 界面元素坐标（1600x900）
    ID_ARROW = (330, 95)
    SWITCH_ACCOUNT = (809, 285)
    ADD_ACCOUNT = (800, 755)
    OTHER_LOGIN = (796, 617)
    OTHER_METHOD = (759, 621)
    ID_INPUT = (800, 402)
    PWD_INPUT = (800, 454)
    AGREE_BOX = (638, 527)
    LOGIN_BUTTON = (800, 574)
    LOGIN_PAGE_TAP = (800, 470)

    def __init__(self, adb: ADB, engine: Engine):
        self.adb = adb
        self.engine = engine
        self.log = engine.log

    # ---------- 当前登录号识别 ----------

    def current_id(self) -> str | None:
        """读当前登录账号的 ID（MuMu 个人中心里那串数字）。

        识别不出返回 None —— 调用方必须按"需要切号"处理，绝不猜。

        【安全约束】这里绝不能调 dismiss_popups / ensure_main：
        此刻设备还登录着"上一个号"，而清场规则里有带副作用的动作
        （签到弹窗的关闭序列就包含"点签到"）。在旧号上执行、却记到目标账号名下，
        会造成"旧号被静默操作、新号被误标完成"。所以只做只读检查 + 按返回键退出。
        """
        from .digitocr import DigitReader

        reader = DigitReader(self._digit_dir(),
                             threshold=float(self.engine.cfg.get("vision", {})
                                            .get("digit_threshold", 0.72)))
        try:
            # 不需要先回主界面：悬浮球在任何游戏内页面都能点开面板，
            # 每号省下 3 次返回键 + 3 次主界面判定（约 7 秒）
            res = self._open_panel_and_read(reader)
        finally:
            self._close_mumu_panel()
        if res is None:
            self.log.info("当前账号 ID 识别失败（按需要切号处理）")
            return None
        self.log.info("当前登录 ID: %s（置信 %.3f）", res.text, res.confidence)
        return res.text

    def _at_main_quiet(self) -> bool:
        return self.engine.check_signal(self.engine.shot(), "at_main")

    def _back_out_quiet(self, tries: int = 3) -> None:
        """只按返回键退出二级页面，不点任何游戏按钮（不清场、不签到、不领奖）。"""
        for _ in range(tries):
            self.adb.tap(*self.engine.common["back_button"])
            time.sleep(1.2)
            if self._at_main_quiet():
                return

    def _digit_dir(self):
        return self.engine.base_dir / "templates" / "digits"

    # ---------- 切号 ----------

    def switch(self, login_id: str, password: str) -> None:
        """切到指定账号并进入游戏主界面。

        全程在 MuMu 面板里操作，不碰游戏 UI —— 面板是系统级悬浮层，
        即使底下压着活动页/弹窗也不影响点击，所以不需要先清场。
        """
        if not login_id or not password:
            raise GameAborted("账号或密码为空，无法切换")
        self.log.info("开始切换账号: %s", login_id)

        try:
            self._open_mumu_panel()
        except GameAborted:
            # 面板打不开多半是卡在二级页面，按返回键退出来再试一次
            self._back_out_quiet()
            self._open_mumu_panel()
        self._open_account_settings()
        self._open_switch_account()
        self._fill_credentials(login_id, password)
        self._enter_game()

        self.log.info("账号切换完成: %s", login_id)

    # ---------- 各步骤 ----------

    # 说明：清场动作（dismiss_popups / ensure_main）只能在"确认当前账号就是目标账号"
    # 之后执行，否则会拿旧账号的真实操作去记新账号的账。切号/读号流程里一律禁用。

    def _open_panel_and_read(self, reader):
        """点候选位置打开个人中心，并以"能否读出 ID"判定成功。

        为什么不用区域亮度判断：个人中心的几个子页亮度差异很大
        （主页偏暗、账号设置页有亮色卡片），会把"已打开"误判成"没打开"，
        接着继续点别的候选点，反而把面板关掉了。
        用"能不能读到 ID"判定，正好等于我们真正关心的事。
        """
        if self._panel_open():
            # 已经是打开状态，直接读，不要再点（点一下会关掉）
            time.sleep(0.8)
            res = reader.read(self.engine.shot())
            if res is not None:
                return res

        cached = self._load_ball()
        candidates: list[tuple[int, int]] = []
        if cached:
            candidates.append(cached)
        for y in (475, 300, 200, 650, 400, 560, 760, 120):
            for x in (32, 1568, 20):
                if (x, y) not in candidates:
                    candidates.append((x, y))

        for i, (x, y) in enumerate(candidates[:12]):
            self.adb.tap(x, y)
            time.sleep(2.0 if i == 0 else 1.8)
            res = reader.read(self.engine.shot())
            if res is None:
                # 可能刚才那一下把已打开的面板关掉了，再点一次同一个位置
                self.adb.tap(x, y)
                time.sleep(1.8)
                res = reader.read(self.engine.shot())
            if res is not None:
                if cached != (x, y):
                    self._save_ball(x, y)
                    self.log.info("悬浮球位置已记录: (%d,%d) -> %s", x, y, self._ball_path().name)
                return res
        return None

    def _panel_open(self) -> bool:
        """左侧个人中心面板是否已滑出：面板底色是深色，实测亮度 47 vs 大厅 189。"""
        return mean_brightness(self.engine.shot(), PANEL_PROBE_BOX) < 90

    def _ball_path(self):
        inst = (self.engine.cfg.get("device") or {}).get("instance_id") or "default"
        return self.engine.base_dir / "state" / f"ball_{inst}.json"

    def _load_ball(self) -> tuple[int, int] | None:
        import json

        p = self._ball_path()
        if not p.exists():
            return None
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return int(d["x"]), int(d["y"])
        except Exception:  # noqa: BLE001 损坏就重新探测
            return None

    def _save_ball(self, x: int, y: int) -> None:
        import json

        p = self._ball_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"x": x, "y": y, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}),
                     encoding="utf-8")

    def _open_mumu_panel(self) -> None:
        """打开 MuMu 个人中心。

        【为什么不再用模板匹配】实测那个"悬浮球"不出现在截图里（属于系统层悬浮窗，
        截屏拿不到），`mumu_float_ball.png` 实际上是误采的游戏画面碎片——
        它在 0 号实例凑巧 0.7 分、1 号实例只有 0.49，点上去毫无反应。
        而且每个实例球的位置都不一样（0 号 y=475、1 号 y=300）。

        所以改成：先试缓存位置 → 不行就按候选点试位 →
        每次点击后用"面板区亮度"（面板打开约 47，大厅约 190）判定是否真打开，
        成功后把坐标按实例存下来，后续直接命中。
        """
        if self._panel_open():      # 已经是打开状态就别再点，否则会把它关掉
            return
        cached = self._load_ball()
        candidates: list[tuple[int, int]] = []
        if cached:
            candidates.append(cached)
        for y in (300, 475, 200, 650, 400, 560, 760, 120):
            for x in (32, 1568, 20):
                if (x, y) not in candidates:
                    candidates.append((x, y))

        for i, (x, y) in enumerate(candidates[:16]):
            self.adb.tap(x, y)
            time.sleep(1.8 if i else 2.2)
            if self._panel_open():
                if cached != (x, y):
                    self._save_ball(x, y)
                    self.log.info("悬浮球位置已记录: (%d,%d) -> %s", x, y, self._ball_path().name)
                return
        raise GameAborted("试遍候选位置仍未打开 MuMu 个人中心（悬浮球可能被隐藏或位置特殊）")

    def _close_mumu_panel(self) -> None:
        """用返回键收起 MuMu 面板/弹窗。

        【为什么不用点屏幕】面板会向下钻出"账号设置""切换帐号""添加账号"等多层页面，
        按固定坐标点空白处很容易点到这些按钮（实测把实例1点进了"切换帐号"弹窗，
        卡住后续所有返回）。返回键不会误触业务按钮，逐层退出即可。
        """
        # 依次尝试：弹窗右上角 X → "取消"按钮 → 点面板外空白
        # 绝不用返回键：MuMu SDK 里连续返回会一层层退到"退出游戏"确认框，
        # 再按一下就把游戏退了，任务全废。
        for pt in ((1180, 136), (980, 650), (1250, 200)):
            if not self._panel_open():
                return
            self.adb.tap(*pt)
            time.sleep(1.0)
        if self._panel_open():
            self.log.warning("MuMu 面板未能收起，后续由 ensure_main 兜底")

    def _open_account_settings(self) -> None:
        """点个人中心里 ID 右侧的 ">" 进入账号设置。"""
        self.adb.tap(*self.ID_ARROW)
        time.sleep(1.8)

    def _open_switch_account(self) -> None:
        self.adb.tap(*self.SWITCH_ACCOUNT)
        time.sleep(1.8)
        self.adb.tap(*self.ADD_ACCOUNT)
        time.sleep(1.8)
        self.adb.tap(*self.OTHER_LOGIN)
        time.sleep(1.8)
        self.adb.tap(*self.OTHER_METHOD)
        time.sleep(1.8)

    def _fill_credentials(self, login_id: str, password: str) -> None:
        # 账号框：先清再输
        self.adb.tap(*self.ID_INPUT)
        time.sleep(0.7)
        self._clear_field()
        self._type_chunked(str(login_id))
        time.sleep(0.6)

        # 密码框
        self.adb.tap(*self.PWD_INPUT)
        time.sleep(0.7)
        self._clear_field()
        self._type_chunked(str(password))
        time.sleep(0.8)

        # 勾选协议
        self.adb.tap(*self.AGREE_BOX)
        time.sleep(0.6)

        # 登录
        self.adb.tap(*self.LOGIN_BUTTON)
        self.log.info("已提交登录，等待加载")

    def _clear_field(self) -> None:
        """清空当前输入框：移到末尾后连按退格。"""
        self.adb._run(["shell", "input", "keyevent", "123"])  # MoveEnd
        for _ in range(24):
            self.adb._run(["shell", "input", "keyevent", "67"])  # DEL

    def _type_chunked(self, text: str) -> None:
        """逐字符输入。

        实测：一次性 input text 会丢字符（11 位只进 4 位），分 3~4 字符一段仍会丢；
        只有逐字符 + 0.35s 间隔才能把 11 位完整灌进游戏的输入框。
        """
        for ch in text:
            self.adb._run(["shell", "input", "text", ch])
            time.sleep(0.35)

    def _enter_game(self) -> None:
        """登录后必然是"帝光"开屏页；点屏幕进入游戏，等主界面。

        注意：登录成功一定经过开屏页。若没等到开屏页却已经在主界面，
        说明登录没生效、游戏用缓存账号进去了——这种情况必须报错，
        否则会"静默切错号"，后续任务全跑在错误的账号上。
        """
        deadline = time.time() + 45
        reached_login_page = False
        while time.time() < deadline:
            time.sleep(3)
            img = self.engine.shot()
            if self.engine.check_signal(img, "login_page"):
                reached_login_page = True
                self.log.info("已到登录开屏页，点击进入")
                break
        if not reached_login_page:
            if self.engine.check_signal(self.engine.shot(), "at_main"):
                raise GameAborted("登录未生效：直接落在主界面（多为密码没输全），账号未切换")
            raise GameAborted("登录后未出现开屏页，可能密码错误或被风控")

        self.adb.tap(*self.LOGIN_PAGE_TAP)
        deadline = time.time() + 80
        while time.time() < deadline:
            time.sleep(4)
            img = self.engine.shot()
            if self.engine.check_signal(img, "at_main"):
                self.log.info("已进入游戏主界面")
                return
            # 登录后常直接弹"活动大厅"或活动横幅，不是主界面。
            # 直接交给 ensure_main 兜底：它会一路点返回/关弹窗回到主界面。
            self.log.info("未到主界面，尝试回主界面（可能是活动大厅/活动弹窗）")
            self.engine.ensure_main()
            if self.engine.check_signal(self.engine.shot(), "at_main"):
                self.log.info("已回到主界面")
                return
        raise GameAborted("点击开始后未能进入主界面")
