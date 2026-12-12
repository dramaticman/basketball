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
from .image import template_match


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

    # ---------- 公共入口 ----------

    def switch(self, login_id: str, password: str) -> None:
        """切到指定账号并进入游戏主界面。"""
        if not login_id or not password:
            raise GameAborted("账号或密码为空，无法切换")
        self.log.info("开始切换账号: %s", login_id)

        self._dismiss_main_overlays()
        self._open_mumu_panel()
        self._open_account_settings()
        self._open_switch_account()
        self._fill_credentials(login_id, password)
        self._enter_game()

        self.log.info("账号切换完成: %s", login_id)

    # ---------- 各步骤 ----------

    def _dismiss_main_overlays(self) -> None:
        """主界面上可能盖着活动层/签到弹窗，先清掉，否则后续点击全被吃掉。"""
        self.engine.ensure_main()
        for _ in range(3):
            img = self.engine.shot()
            if self.engine.check_signal(img, "at_main"):
                break
            self.engine.dismiss_popups()

    def _open_mumu_panel(self) -> None:
        """点 MuMu 悬浮球打开个人中心。球位置可自定义，用模板全屏搜索。"""
        img = self.engine.shot()
        tpl = self.engine.load_template("mumu_float_ball.png")
        # 必须 step=1：step=2 采样太粗，同一颗球的分数会从 0.947 掉到 0.886，导致误判找不到。
        hit = template_match(img, tpl, threshold=0.5, step=1, search_box=(0, 0, 1600, 900))
        if not hit or hit[2] < 0.9:
            raise GameAborted(f"找不到 MuMu 悬浮球（最佳匹配 {hit}），无法切号")

        # 模板只含球的可见部分，点击点取模板中心，落在球体上
        x, y = hit[0], hit[1]
        tx, ty = x + tpl.width // 2, y + tpl.height // 2
        self.log.info("悬浮球命中 @ (%d,%d)，点击 (%d,%d)", x, y, tx, ty)
        self.adb.tap(tx, ty)
        time.sleep(2.5)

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
