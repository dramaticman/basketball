"""任务引擎：原子步骤执行、弹窗守门、界面断言、重试、断点、异常。

设计原则：
  1) 每步 = 前置清场 + 动作 + 后置断言，失败可恢复
  2) 弹窗登记表驱动：每个弹窗配识别信号 + 关闭方式，循环清场
  3) 陌生弹窗：检测到可疑面板但登记表未命中 → 抛异常截图，不硬闯
  4) 界面断言：expect_not / expect 校验步骤后界面，防止在错误界面乱点
  5) 掉线/公告/活动到期 → 抛异常；断点续跑按日期重置
"""

from __future__ import annotations

import json
import logging
import random
import time
from datetime import date
from pathlib import Path

from .adb import ADB, ADBError
from .collector import Collector
from .image import (
    Image, decode_png, decode_raw, load_png, region_matches, template_match,
    template_match_fast, green_ratio, mean_brightness,
)


class DryRunStop(RuntimeError):
    """干跑模式到达花钱步骤，正常终止（不算失败）。"""


class GameAborted(RuntimeError):
    """任务异常中止（掉线/公告/活动到期/陌生弹窗/超出重试）。"""


class TaskSkipped(RuntimeError):
    """任务前置条件不满足，安全跳过（如"今日已购买，无需再买"）。不算失败。"""


class StepResult:
    def __init__(self, ok: bool, reason: str = ""):
        self.ok = ok
        self.reason = reason


class Engine:
    def __init__(self, adb: ADB, cfg: dict, base_dir: Path):
        self.adb = adb
        self.cfg = cfg
        self.base_dir = base_dir
        self.runtime = cfg["runtime"]
        self.common = cfg["common"]
        self.signals = cfg["signals"]
        self.popup_cfg = cfg.get("popups", {})
        self.popup_items = self.popup_cfg.get("items", [])
        self.templates_dir = base_dir / "templates"
        # 账号标识：优先 config/命令行（--account），否则从 serial 派生。
        # 断点、每日标记、复盘素材都必须按账号隔离——否则换号后 B 号会被 A 号的
        # "今日已完成" 断点整体跳过，或复用 A 号的"已购买"标记而不买。
        dev = cfg["device"]
        self.account = (
            dev.get("account")
            or str(dev.get("serial", "default")).replace(":", "_").replace(".", "_")
        )
        state_dir = base_dir / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = state_dir / f"progress_{self.account}.json"
        self.log = logging.getLogger("engine")
        self._template_cache: dict[str, Image] = {}
        self._popup_count = 0
        # 第一层去重：dismiss_popups 返回前记下"最后一帧 + find_popup 结果"，
        # ensure_main 直接复用这一帧做 at_main 判定，不再"清场扫一遍、马上再截一张再扫一遍"。
        # 只存活到下一次截图/动作前；任何动作或新 shot 都会让调用方重新取帧。
        self._dismiss_frame: tuple[Image, dict | None, set] | None = None
        # 验证期：每步执行前后自动截图归档（同进程顺序截图，不会与他人抢 ADB）
        self.debug_shots = bool(cfg.get("state", {}).get("debug_shots", False))
        # raw 截图开关（默认开）；无 numpy 时 decode_raw 返回 None 自动退回 PNG
        self.use_raw = bool(cfg.get("vision", {}).get("raw_screenshot", True))
        self.dry_run = bool(cfg.get("_dry_run", False))
        self.shots_dir = base_dir / "logs" / "steps"
        self._shot_seq = 0
        # 未知/异常画面采集（按账号隔离，供复盘补素材）
        self.collector = Collector(
            base_dir / "logs" / "unknown",
            self.account,
            keep_days=int(cfg.get("state", {}).get("unknown_keep_days", 7)),
            low_score=float(cfg.get("vision", {}).get("low_score", 0.6)),
        )
        self._last_png: bytes | None = None
        self._ctx = {"task": "", "step": ""}

    def save_step_shot(self, tag: str) -> None:
        if not self.debug_shots:
            return
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        self._shot_seq += 1
        name = f"{self._shot_seq:04d}_{tag}_{int(time.time())}.png"
        try:
            self.adb.screenshot_to(self.shots_dir / name)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("步骤截图失败: %s", exc)

    # ---------- 截图与检测 ----------

    def shot(self) -> Image:
        # raw 截图优先：PNG 解码是纯 Python 实现，实测 1.8s/张，是单号耗时的大头。
        # 拿不到 raw（无 numpy / 格式不符）再退回 PNG，行为不变。
        if self.use_raw:
            img = decode_raw(self.adb.screenshot_raw())
            if img is not None:
                self._last_png = None
                return img
        data = self.adb.screenshot()
        self._last_png = data  # 供采集器落盘，避免二次截图
        return decode_png(data)

    def check_signal(self, img: Image, name: str, box: tuple | None = None) -> bool:
        sig = self.signals.get(name)
        if not sig:
            self.log.warning("未定义信号: %s", name)
            return False
        return self._check(img, sig, box)

    def _check(self, img: Image, sig: dict, box: tuple | None = None) -> bool:
        kind = sig.get("kind", "color")
        # box 可被调用方覆盖（scroll_until 的 gate 需要按目标相对位置动态框区域）
        box = tuple(box) if box else tuple(sig["box"])

        if kind == "green":
            return green_ratio(img, box, int(sig.get("dominance", 15))) >= float(sig["min_ratio"])
        if kind == "template":
            # 小搜索框（如卡片内的价格行/限购行）直接用全精度：
            # 粗搜步长 6 会直接跨过 60x44 这种小目标，两级匹配在这里反而漏检。
            bw, bh = box[2] - box[0], box[3] - box[1]
            if bw * bh <= 40000:
                return template_match(img, self.load_template(sig["template"]),
                                      threshold=float(sig.get("threshold", 0.9)),
                                      step=1, search_box=box) is not None
            # 弹窗信号每步都要扫一遍，用两级匹配（粗搜+精修）代替全精度扫描：
            # 大模板全精度要 2s，两级后 0.2s，精度不变（命中点仍在 1px 网格上精修）。
            hit = template_match_fast(
                img,
                self.load_template(sig["template"]),
                threshold=float(sig.get("threshold", 0.9)),
                search_box=box,
                coarse=int(sig.get("coarse", 6)),
            )
            return hit is not None
        if kind == "brightness_below":
            return mean_brightness(img, box) <= float(sig["max"])
        if kind == "brightness_above":
            return mean_brightness(img, box) >= float(sig["min"])
        if kind == "composite":
            op = sig.get("op", "all")
            checks = [self._check(img, sub) for sub in sig.get("all", [])]
            return all(checks) if op == "all" else any(checks)
        return region_matches(
            img,
            box,
            tuple(sig["color"]),
            int(sig.get("tolerance", 45)),
            float(sig.get("min_ratio", 0.35)),
        )

    def load_template(self, name: str) -> Image:
        if name not in self._template_cache:
            path = self.templates_dir / name
            if not path.exists():
                raise GameAborted(f"缺少模板图片: {path}")
            self._template_cache[name] = load_png(path)
        return self._template_cache[name]

    @staticmethod
    def _relative_box(hit, offset, size):
        """把命中的中心点 + 偏移 + 尺寸 换算成搜索框。"""
        cx, cy = int(hit[0] + offset[0]), int(hit[1] + offset[1])
        w, h = size
        return (cx - w // 2, cy - h // 2, cx + w // 2, cy + h // 2)

    def _frame_diff(self, a: Image, b: Image) -> float:
        """两帧灰度平均绝对差，用于判断"滑到底/到顶后画面不再变化"。"""
        ga, gb = a.grayscale(), b.grayscale()
        n = min(len(ga.pixels), len(gb.pixels))
        if n == 0:
            return 999.0
        step = max(1, n // 20000)      # 抽样，够用且快
        total = 0
        cnt = 0
        for i in range(0, n, step):
            total += abs(ga.pixels[i] - gb.pixels[i])
            cnt += 1
        return total / max(1, cnt)

    def _wait_settled(self, min_wait: float = 0.0, stable_px: float = 3.0,
                      confirm: int = 2, interval: float = 0.25,
                      timeout: float = 3.5) -> tuple[Image, bool]:
        """等滚动惯性/回弹真正停下来：连续 confirm 次相邻帧差 <= stable_px。

        为什么不能只比较"滑动前后的两帧"：列表在顶部被下拉会回弹、滑动后还有
        惯性，某一瞬间的画面可能恰好回到与之前相同的位置（相位巧合），单次比较
        会提前判"静止"，之后列表继续滑动，导致模板命中点漂移、相对位置上的
        日限购读数错位。这里改成滑动后再连续确认。
        返回 (最后一帧, 是否确认为静止)。
        """
        if min_wait > 0:
            time.sleep(min_wait)
        deadline = time.time() + timeout
        prev = self.shot()
        quiet = 0
        while time.time() < deadline:
            time.sleep(interval)
            cur = self.shot()
            diff = self._frame_diff(prev, cur)
            prev = cur
            if diff <= stable_px:
                quiet += 1
                if quiet >= confirm:
                    return cur, True
            else:
                quiet = 0
        return prev, False

    @staticmethod
    def _tpl_name(step, tpl) -> str:
        return getattr(tpl, "name", "?")


    def _find_anchor(self, tpls, threshold: float, box):
        """按顺序尝试多个锚点模板（同一行"选中/未选中"外观可能不同）。"""
        img = self.shot()
        for _name, tpl in tpls:
            hit = template_match_fast(img, tpl, threshold=threshold, search_box=box)
            if hit:
                return hit
        return None

    # ---------- 弹窗守门（登记表驱动） ----------

    def find_popup(self, img: Image, skip: set[str] | None = None) -> dict | None:
        """按登记表顺序识别弹窗，返回第一个命中且未被跳过的条目。"""
        skip = skip or set()
        for item in self.popup_items:
            signal = item.get("signal")
            if not signal or item.get("id") in skip:
                continue
            if self.check_signal(img, signal):
                return item
        return None

    def has_unknown_popup(self, img: Image, confirm: bool = True,
                          skip_popup_scan: bool = False) -> bool:
        """陌生弹窗兜底：中央大面板整体高亮，且登记表未命中。

        confirm=True 时命中后隔 0.6s 再拍一张复检，两次都命中才算——
        避免点击瞬间的白色过渡画面被误判为陌生弹窗（T4 进商城曾因此误报中止）。
        """
        detect = self.popup_cfg.get("unknown_detect")
        if not detect:
            return False
        # 调用方刚扫过登记表时跳过重复扫描（每次扫描约 2~7s，不能白跑两遍）
        if not skip_popup_scan and self.find_popup(img) is not None:
            return False
        # 已知的浅色业务页面（如小助手任务页）不能被亮面兜底误判成陌生弹窗，
        # 否则各任务的 clean 会把整页当成弹窗去"关闭"，把正常页面点乱。
        for sig in self.popup_cfg.get("unknown_ignore") or []:
            if self.check_signal(img, sig):
                return False
        if not self._check(img, detect):
            return False
        if not confirm:
            return True
        time.sleep(0.6)
        img2 = self.shot()
        if self.find_popup(img2) is not None:
            return False
        return self._check(img2, detect)

    def _close_one(self, img: Image, item: dict) -> bool:
        """按登记规则关闭一个弹窗，返回是否真正执行了关闭动作。"""
        close = item.get("close")
        if not close:
            return False
        ctype = close.get("type", "tap")
        if ctype == "back":
            self.adb.tap(*self.common["back_button"])
            label = "返回键"
        elif ctype == "sequence":
            # 多步关闭：如活动弹窗"先勾今日不再提示，再点关闭"
            pts = close.get("steps") or []
            if not pts:
                return False
            for pt in pts:
                self.adb.tap(int(pt[0]), int(pt[1]))
                time.sleep(float(close.get("interval", 0.6)))
            label = "顺序点 " + " -> ".join(str(p) for p in pts)
        else:
            at = close.get("at")
            if not at:
                return False
            self.adb.tap(int(at[0]), int(at[1]))
            label = f"点 {at}"
        self._popup_count += 1
        self.log.info("关闭弹窗 [%s] %s（%s）", item.get("id"), item.get("desc", ""), label)
        # 这里是"签到弹窗被清场逻辑顺手处理掉"的情况（切号进入游戏、或别的任务
        # 的 ensure_main 先回主界面时都会遇到）。它确实点了签到，但 T2 自己
        # 后面就再也看不到弹窗了 —— 把 T2 记为已完成，避免"明明签到成功却
        # 记成跳过"的账实不符。
        if item.get("id") == "signin_dialog":
            try:
                self.save_progress("T2")
            except Exception:  # noqa: BLE001 记进度失败不影响主流程
                pass
        time.sleep(self.runtime["popup_delay"] + random.uniform(0, self.runtime["human_jitter"]))
        return True

    # ---------- 每日守卫（防重复消费的硬保险） ----------

    def _guard_path(self, key: str) -> Path:
        # 必须按账号隔离：换号后同一 key 不能串用。
        # 否则 A 号今天买过，B 号会被误判"已买"而跳过（或反过来）。
        return self.base_dir / "state" / f"guard_{self.collector.account}_{key}.json"

    def daily_guard_check(self, key: str) -> bool:
        """今日是否已执行过该动作（跨进程持久化）。"""
        p = self._guard_path(key)
        if not p.exists():
            return False
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return d.get("date") == date.today().isoformat() and bool(d.get("done"))
        except Exception:  # noqa: BLE001
            return False

    def daily_guard_set(self, key: str) -> None:
        p = self._guard_path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({"date": date.today().isoformat(), "done": True}, ensure_ascii=False),
            encoding="utf-8",
        )

    def _try_safe_close(self) -> bool:
        """通用安全关闭：对未登记弹窗依次尝试 X/备用X/底部继续/返回键。

        只用"不会进入游戏内容"的点位，每一步后复检是否已离开陌生弹窗；
        任意一步成功后立即返回 True。全部失败返回 False（由调用方中止）。
        """
        steps = (self.popup_cfg.get("safe_close") or {}).get("steps") or []
        for st in steps:
            try:
                if st.get("type") == "back":
                    self.adb.tap(*self.common["back_button"])
                    label = "返回键"
                else:
                    at = st.get("at")
                    if not at:
                        continue
                    self.adb.tap(int(at[0]), int(at[1]))
                    label = f"点{at}"
                time.sleep(float(st.get("wait", 1.2)))
                self.log.info("通用关闭尝试: %s", label)
                img = self.shot()
                still = self.has_unknown_popup(img, confirm=False) or self.find_popup(img) is not None
                if not still:
                    self.log.info("通用关闭成功: %s", label)
                    return True
            except ADBError as exc:
                self.log.debug("通用关闭步骤异常(%s): %s", st, exc)
        return False

    def dismiss_popups(
        self,
        max_count: int = 12,
        require: bool = False,
        keep: set[str] | None = None,
    ) -> None:
        """循环扫描并关闭登记表里所有可自动关闭的弹窗。

        - auto_close=false 的弹窗（如购买弹窗）保留给任务流程处理
        - keep: 本次例外保留的弹窗 id 集合（如签到未关完时保留本体）
        - 检测到陌生弹窗 → 按 unknown_policy 处理（abort=抛异常）
        """
        self._dismiss_frame = None
        keep = keep or set()
        for _ in range(max_count):
            img = self.shot()
            # 异地登录强制下线：立即中止，绝不点"重新登录"。
            # 该提示常盖在恭喜/奖励弹窗之上，若继续按常规点关闭会点在提示框上形成死循环。
            if self.check_signal(img, "login_kicked"):
                raise GameAborted(
                    "检测到'账号其它地方登录'：该账号已在其他设备登录，脚本已停止。"
                    "请先在其它设备退出游戏、本机重新登录后再运行。"
                )
            item = self.find_popup(img, skip=keep)
            if item is None:
                if self.has_unknown_popup(img, skip_popup_scan=True):
                    self._collect(img, "unknown_popup")
                    policy = self.popup_cfg.get("unknown_policy", "abort")
                    if policy == "safe_close":
                        # 先尝试通用安全关闭；成功则重新扫描，失败才中止
                        if self._try_safe_close():
                            continue
                        raise GameAborted(
                            "陌生弹窗通用关闭失败，已停止（截图已存档，可据此补登记）"
                        )
                    if policy == "abort":
                        raise GameAborted("检测到未登记的陌生弹窗，已停止（避免误操作）")
                    self.log.warning("检测到陌生弹窗，按配置忽略")
                if require and self._popup_count == 0:
                    raise GameAborted("未检测到预期的弹窗")
                self._dismiss_frame = (img, item, keep)
                return
            if item.get("id") in keep:
                if require:
                    self._popup_count += 1
                self._dismiss_frame = (img, item, keep)
                return
            if item.get("abort", False):
                raise GameAborted(f"遇到需人工处理的弹窗：{item.get('desc', item['id'])}")
            if not item.get("auto_close", True):
                # 任务流程需要的弹窗：保留，不参与清场
                if require:
                    self._popup_count += 1
                self._dismiss_frame = (img, item, keep)
                return
            if not self._close_one(img, item):
                break

        final = self.shot()
        kept = [p for p in self.popup_items if p.get("id") in keep and self.check_signal(final, p["signal"])]
        # 上面已确认 find_popup(final) 为 None，这里不再让 has_unknown_popup 重扫登记表
        if not kept and self.find_popup(final) is None and not self.has_unknown_popup(final, skip_popup_scan=True):
            self._dismiss_frame = (final, None, keep)
            return
        raise GameAborted(f"弹窗超过 {max_count} 次仍未关闭，疑似界面异常")

    def close_popup(self, popup_id: str) -> None:
        """显式关闭指定弹窗（用于任务流程中的额外关闭步骤）。"""
        for item in self.popup_items:
            if item.get("id") == popup_id:
                img = self.shot()
                if self.check_signal(img, item["signal"]):
                    self._close_one(img, item)
                    self.dismiss_popups()
                    return
                self.log.debug("弹窗 %s 当前未出现，无需关闭", popup_id)
                return
        raise GameAborted(f"弹窗登记表中没有: {popup_id}")

    # ---------- 基础动作 ----------

    def tap(self, at: list[int], wait: float | None = None) -> None:
        x, y = at
        self.adb.tap(x, y)
        delay = wait if wait is not None else self.runtime["action_delay"]
        time.sleep(delay + random.uniform(0, self.runtime["human_jitter"]))

    def swipe(self, coords: list[int], duration_ms: int | None = None) -> None:
        # 兼容 4 元素 [x1,y1,x2,y2] 与 5 元素 [x1,y1,x2,y2,duration] 两种写法
        if duration_ms is None and len(coords) >= 5:
            duration_ms = int(coords[4])
        self.adb.swipe(coords[0], coords[1], coords[2], coords[3],
                       duration_ms or self.runtime["scroll_duration_ms"])
        time.sleep(self.runtime["action_delay"])

    def back(self) -> None:
        self.tap(self.common["back_button"], wait=self.runtime["page_delay"])

    def ensure_main(self, max_back: int = 8) -> None:
        """确保回到主界面：先清场，再逐级返回直到主界面特征出现。

        主界面判定为双条件：底部菜单栏模板命中 + 无任何登记表弹窗。
        这样签到弹窗（底部菜单栏仍可见）不会被误判为主界面。
        """
        self.dismiss_popups(max_count=12)
        for i in range(max_back):
            # 刚清完场时直接复用那次扫描的帧和结果（同一帧只扫一次弹窗登记表）；
            # 没有缓存（异常分支/兜底）才新截一张。
            cached = self._dismiss_frame
            self._dismiss_frame = None
            if cached is not None:
                img, item, _keep = cached
            else:
                img = self.shot()
                item = self.find_popup(img)
            if self.check_signal(img, "at_main") and item is None:
                self.log.debug("已在主界面")
                return
            if item and item.get("abort", False):
                raise GameAborted(f"遇到需人工处理的弹窗：{item.get('desc', item['id'])}")
            if item and item.get("auto_close", True):
                self._close_one(img, item)
                continue
            # 走到这里 item 只可能是 None（非自动关闭的弹窗如购买弹窗直接走返回流程）；
            # 已知 find_popup 为 None，不再让 has_unknown_popup 重复扫登记表。
            if item is None and self.has_unknown_popup(img, skip_popup_scan=True):
                raise GameAborted("返回主界面途中遇到陌生弹窗，已停止")
            self.back()
            # 新号/回归号的弹窗可能成串出现（签到→赛季热区→热区引导4页→重置说明），
            # 上限太小会在中途抛"弹窗超过 N 次"导致整个任务失败（12-22 T1 实测）。
            self.dismiss_popups(max_count=12)
        raise GameAborted(f"返回 {max_back} 次仍未到主界面，可能卡在异常页面")

    # ---------- 界面断言 ----------

    def assert_view(self, step: dict) -> None:
        """校验步骤后的界面状态，防止在错误界面继续乱点。"""
        expect_not = step.get("expect_not")
        expect = step.get("expect")
        if not expect_not and not expect:
            return
        time.sleep(0.3)
        img = self.shot()
        if expect_not and self.check_signal(img, expect_not):
            raise GameAborted(f"界面断言失败：仍在「{expect_not}」，可能被弹窗挡住或点击未生效")
        if expect and not self.check_signal(img, expect):
            raise GameAborted(f"界面断言失败：未出现「{expect}」")

    # ---------- 复合动作 ----------

    def scroll_until(self, step: dict) -> bool:
        """持续下滑直到模板匹配成功并点击。找不到抛异常（不无限下滑）。

        reset_swipe: 搜索前先反向滑动 N 次回到列表顶部，保证起点固定，
        避免上次残留滚动位置导致把目标滑过头。
        """
        tpl = self.load_template(step["template"])
        box = tuple(step.get("search_box", (0, 0, 1600, 900)))
        swipe = step["swipe"]
        threshold = float(step.get("threshold", self.cfg.get("vision", {}).get("threshold", 0.88)))
        max_scroll = int(step.get("max_scroll", self.runtime["max_scroll"]))
        match_step = int(step.get("step", 2))
        swipe_dur = step.get("swipe_duration")  # 单步滑动时长(ms)，越长越慢越不易滑过头
        post_delay = float(step.get("post_swipe_delay", 0.35))  # 滑动后等列表停稳再检测

        # 先回到列表顶部（固定起点）
        # 老做法：固定拖 reset_count 次。问题是不知道到底到没到顶——
        # 列表比 N 屏长就归不了顶，起点偏一行，后面整体偏位、模板全失配。
        # 新做法：拖到画面连续静止才停（stable_px 像素差阈值 + 连续 confirm 次确认）。
        # 只比较"滑动前后两帧"不够：顶部下拉的回弹/惯性可能恰好回到同一相位，
        # 单次判定会提前结束，等真正要找商品时列表还在动，命中位置漂移、读数错位。
        reset_swipe = step.get("reset_swipe")
        if reset_swipe:
            n = int(step.get("reset_count", 12))
            stable_px = float(step.get("reset_stable_px", 3.0))
            confirm = int(step.get("reset_confirm", 2))
            confirm_delay = float(step.get("reset_confirm_delay", 0.3))
            for i in range(n):
                before = self.shot()
                self.swipe(reset_swipe)
                after, still = self._wait_settled(
                    min_wait=0.45, stable_px=stable_px,
                    confirm=confirm, interval=confirm_delay,
                )
                diff = self._frame_diff(before, after)
                moved = i + 1
                if still and diff <= stable_px:
                    self.log.info("归顶完成：拖 %d 次后画面连续静止（差 %.1f）", moved, diff)
                    break
                if diff <= stable_px:
                    self.log.info("归顶拖 %d 次：滑动前后看似没变（差 %.1f）但还没停稳，继续拖", moved, diff)
            else:
                self.log.warning("归顶：拖满 %d 次画面仍在动（可能列表很长）", n)

        fast_match = bool(step.get("fast_match"))
        coarse = int(step.get("coarse", 4))
        for i in range(max_scroll + 1):
            img = self.shot()
            if fast_match:
                # 小模板（如 117x90 的商品卡）用 step=2 采样会把 0.97 打成 0.80，
                # 再配高阈值就会漏检。改成"粗搜定位 + 原地 1px 精修"，既快又不掉分。
                hit = template_match_fast(img, tpl, threshold=threshold,
                                          search_box=box, coarse=coarse)
            else:
                hit = template_match(img, tpl, threshold=threshold, step=match_step, search_box=box)
            if hit:
                self.log.info("模板匹配成功: %s @ %s score=%.3f", step["template"], hit[:2], hit[2])
                # require：命中后必须同时成立的旁证（如"价格行是金币图标"）。
                # 不成立说明命中到了"长得像但不同"的商品（如蜂蜜柠檬×1 用券版），
                # 这时不能点、也不该判失败，继续往下找真正的目标。
                reqs = step.get("require") or []
                rejected = False
                for req in reqs:
                    rbox = self._relative_box(hit, req.get("offset", [0, 0]), req.get("size", [80, 40]))
                    sig = req.get("signal")
                    ok = self.check_signal(img, sig, box=rbox) if isinstance(sig, str) else \
                        template_match(img, self.load_template(req["template"]),
                                       threshold=float(req.get("threshold", 0.9)),
                                       step=1, search_box=rbox) is not None
                    self.log.info("require %s @ %s => %s", req.get("signal") or req.get("template"), rbox, ok)
                    if not ok:
                        rejected = True
                        break
                if rejected:
                    if i < max_scroll:
                        self.swipe(swipe, int(swipe_dur) if swipe_dur else None)
                        time.sleep(post_delay)
                        continue
                    raise GameAborted(f"命中同名商品但旁证不符（{step.get('require_note', 'require 校验失败')}）")

                # gate：命中目标后还需满足额外条件才允许点击。
                gate = step.get("gate")
                if gate:
                    gbox = self._relative_box(hit, gate.get("offset", [0, 0]),
                                              gate.get("size", [140, 44]))
                    ok = self.check_signal(img, gate["signal"], box=gbox)
                    self.log.info("gate %s @ %s => %s", gate["signal"], gbox, ok)
                    if not ok:
                        # 有"已购买"参考串时三态判定：
                        #   0/100 命中 -> 可买；5/100 命中 -> 确定已买（跳过）；
                        #   都不中 -> 读数异常（判失败，绝不谎报"已购买"）
                        sold_sig = gate.get("signal_sold")
                        sold_ok = False
                        if sold_sig:
                            try:
                                sold_ok = self.check_signal(img, sold_sig, box=gbox)
                            except (FileNotFoundError, KeyError):
                                sold_ok = False
                                self.log.warning("缺少已购买参考模板 %s，无法区分'已购买'与'读数异常'", sold_sig)
                        if sold_ok:
                            self.log.info("gate 命中已购买参考 %s", sold_sig)
                            raise TaskSkipped(gate.get("skip_reason", "已购买，跳过避免重复消费"))
                        raise GameAborted(
                            gate.get("unknown_reason", "限购读数无法识别（界面变化或位置偏移）")
                        )
                if step.get("click", True):
                    # 命中后等列表惯性完全停稳再点，否则 tap 会被游戏当成"停止滚动"而丢失
                    pre_click = float(step.get("pre_click_delay", 0.0))
                    if pre_click > 0:
                        time.sleep(pre_click)
                    # click_offset: 模板中心 -> 实际点击点的偏移，用于模板比卡片大时点到图标区
                    off = step.get("click_offset", [0, 0])
                    pos = [hit[0] + int(off[0]), hit[1] + int(off[1])]
                    if step.get("double_click"):
                        # 商城商品需双击打开购买窗；必须用底层 adb.tap 连点（不带 0.8s 等待），
                        # 否则两次点击间隔过大会被当成两次单击而无效。
                        self.adb.tap(pos[0], pos[1])
                        time.sleep(float(step.get("double_click_interval", 0.12)))
                        self.adb.tap(pos[0], pos[1])
                        time.sleep(self.runtime["page_delay"])
                    else:
                        self.tap(pos, wait=self.runtime["page_delay"])
                return True
            if i < max_scroll:
                self.swipe(swipe, int(swipe_dur) if swipe_dur else None)
                self.log.debug("下滑 %d/%d", i + 1, max_scroll)
                # 等惯性滚动停稳再检测：固定 post_delay 遇到滚动阻尼变化时会
                # 在滑动途中截图（命中点漂移、日限购读数错位），改为等画面连续静止
                self._wait_settled(min_wait=min(post_delay, 0.6),
                                   stable_px=float(step.get("post_swipe_stable_px", 3.0)),
                                   confirm=int(step.get("post_swipe_confirm", 2)),
                                   interval=float(step.get("post_swipe_confirm_delay", 0.25)))

        raise GameAborted(
            f"下滑 {max_scroll} 次仍未找到模板 {step['template']}，可能活动已到期或界面变化"
        )

    def navigate_until(self, step: dict) -> bool:
        """导航闭环：滚动找模板→点击→校验到达信号；没到就重找重试。

        解决抽屉菜单点击后重排/滚动导致的位置偏移问题。
        - template: 要找并点击的菜单项模板
        - search_box: 模板搜索区域
        - swipe: 找不到时的滚动坐标
        - expect: 点击后应出现的信号（判定导航成功）
        """
        # 同一个按钮在"未选中/已选中"下外观可能完全不同（如任务行白底 vs 蓝底），
        # 单个模板必然顾此失彼，所以支持 templates 列表：任一命中即可。
        names = step.get("templates") or [step["template"]]
        tpls = [(n, self.load_template(n)) for n in names]
        box = tuple(step.get("search_box", (0, 0, 1600, 900)))
        swipe = step.get("swipe")
        expect = step.get("expect")
        threshold = float(step.get("threshold", 0.85))
        max_scroll = int(step.get("max_scroll", self.runtime["max_scroll"]))
        max_tries = int(step.get("max_tries", 3))

        for attempt in range(1, max_tries + 1):
            # 1) 滚动寻找目标项
            hit = None
            hit_name = ""
            for i in range(max_scroll + 1):
                img = self.shot()
                for name, tpl in tpls:
                    hit = template_match(img, tpl, threshold=threshold, step=2, search_box=box)
                    if hit:
                        hit_name = name
                        break
                if hit:
                    self.log.info("导航目标命中: %s @ %s (第%d次尝试)", hit_name, hit[:2], attempt)
                    break
                if i < max_scroll and swipe:
                    self.swipe(swipe)
                    self.log.debug("导航滚动 %d/%d", i + 1, max_scroll)

            if not hit:
                raise GameAborted(f"导航失败：滚动 {max_scroll} 次仍未找到 {step['template']}")

            # 2) 点击目标
            self.tap([hit[0], hit[1]], wait=self.runtime["page_delay"])
            self.dismiss_popups()

            # 3) 校验是否到达预期界面
            if not expect:
                return True
            time.sleep(0.3)
            if self.check_signal(self.shot(), expect):
                self.log.info("导航到达预期界面: %s", expect)
                return True

            self.log.warning("点击后未到达 %s，第%d/%d次重试", expect, attempt, max_tries)
            time.sleep(self.runtime["retry_backoff"] * attempt)

        raise GameAborted(f"导航失败：点击 {step['template']} {max_tries} 次仍未到达 {expect}")

    # ---------- 步骤执行 ----------

    def execute_step(self, step: dict) -> StepResult:
        # 干跑：花钱的步骤（+号/确定购买）一律不执行，并立即结束本任务
        if getattr(self, "dry_run", False) and step.get("danger"):
            self.log.info("[DRY-RUN] 已到花钱步骤，停止（不点击）: %s", step.get("desc", ""))
            raise DryRunStop(step.get("desc", ""))
        action = step["action"]
        desc = step.get("desc", action)

        if action == "tap":
            self.tap(step["at"], step.get("wait"))
            if step.get("no_dismiss"):
                # 不清场：保留点击后出现的弹窗，交给后续 verify/dismiss 步骤处理
                pass
            else:
                keep = {step["keep_popup"]} if step.get("keep_popup") else None
                self.dismiss_popups(keep=keep)

        elif action == "tap_if":
            # 切换页签后按钮要等一帧才渲染出来，一次判定会误判"没有"。
            # 实测：每日任务页的"一键领取"在切 tab 后约 0.4s 才出现，
            # 立即检查拿到的是 0 分，等 0.6s 后是 0.93。
            wait = float(step.get("wait_until", 2.0))
            deadline = time.time() + wait
            hit = self.check_signal(self.shot(), step["signal"])
            while not hit and time.time() < deadline:
                time.sleep(0.4)
                hit = self.check_signal(self.shot(), step["signal"])
            if not hit:
                # 再全精度复核一次：粗搜(coarse=6)会漏掉按钮类小模板
                sig = self.signals.get(step["signal"]) or {}
                if sig.get("kind") == "template":
                    tpl = self.load_template(sig["template"])
                    hit = template_match(self.shot(), tpl, threshold=float(sig.get("threshold", 0.8)),
                                         step=1, search_box=tuple(sig["box"])) is not None
            if hit:
                self.log.info("条件命中，点击: %s", desc)
                self.tap(step["at"], step.get("wait"))
                # verify_gone：点完按钮应当消失（被领取/被消费）。若 1.2s 后还在，
                # 说明这一下被页面切换动画/过渡吃掉了 —— 再点，最多 N 次。
                # 实测 12-15 新号：同一坐标手动点成功，T7 脚本点却没领到。
                for _try in range(int(step.get("verify_gone", 0))):
                    time.sleep(1.2)
                    if not self.check_signal(self.shot(), step["signal"]):
                        self.log.info("按钮已消失（点击生效）")
                        break
                    self.log.info("按钮仍在，补点第 %d 次", _try + 1)
                    self.tap(step["at"], step.get("wait"))
            else:
                self.log.info("条件未命中（已等待 %.1fs），跳过: %s", wait, desc)
            # no_dismiss：保留点击后弹出的"恭喜获得"，交给后续 check_popup 当完成标志
            if not step.get("no_dismiss", False):
                self.dismiss_popups()

        elif action == "tap_repeat":
            # 同一坐标重复点击 N 次（如购买弹窗点+号调数量）
            times = int(step.get("times", 1))
            interval = float(step.get("interval", 0.4))
            self.log.info("重复点击 %d 次 @ %s: %s", times, step["at"], desc)
            for _ in range(times):
                self.adb.tap(*step["at"])
                time.sleep(interval)
            time.sleep(self.runtime["human_jitter"])

        elif action == "verify_buy_total":
            # 购买弹窗的合计三态：ok(1000) -> 继续；short(200) -> 数量加不上去，
            # 最常见原因是金币余额 < 1000（实测金币 139 时点 + 完全无响应）
            # -> 记为 TaskSkipped 并写进进度文件，而不是当失败重试到崩。
            img = self.shot()
            if self.check_signal(img, step["ok"]):
                self.log.info("合计校验通过: %s", step["ok"])
                return StepResult(True)
            # 跳过前先把购买弹窗关掉，否则弹窗会留在屏幕上卡住后续任务
            close_at = step.get("close_at") or [1379, 123]
            self.adb.tap(*close_at)
            time.sleep(0.8)
            if step.get("short") and self.check_signal(img, step["short"]):
                raise TaskSkipped(step.get("short_reason", "数量不足/余额不足"))
            # 其它非 1000 的合计（如余额只能买 2 个 -> 合计 400）也属"买不满 5 个"，
            # 是资源不足不是程序错误：跳过并记原因，不要当失败反复重试。
            # 实测 12-16 acc08：金币 439，+4 后数量只到 2、合计 400。
            raise TaskSkipped(step.get("partial_reason",
                "金币不足/数量受限：合计非 1000（数量加不到 5 个），已跳过以免误购少于 5 个"))

        elif action == "warmup_signin":
            # 签到弹窗只会在"从别的页面首次回到主界面"时弹出（实测：登录开屏 →
            # 活动大厅 → 返回主界面时出现）。而 T2 是第一个任务、又必须跳过
            # ensure_main（否则清场会把弹窗顺手点掉、还记不到 T2 名下），
            # 所以这里自己把"进入游戏 → 返回主界面"走掉，但绝不调用 dismiss_popups。
            login_tap = step.get("login_tap", [800, 470])
            deadline = time.time() + float(step.get("timeout", 35))
            backs = 0
            grace_until = 0.0
            loading_logged = False
            while time.time() < deadline:
                img = self.shot()
                # 系统通知权限弹窗在登录开屏点击后弹出，会挡住后续所有判断，
                # 必须先点"不允许"关掉（否则会落入下面的按返回分支）
                if self.check_signal(img, "sys_notify_permission"):
                    self.log.info("检测到系统通知权限弹窗 → 点不允许")
                    self.adb.tap(800, 574)
                    time.sleep(1.5)
                    continue
                if self.check_signal(img, "signin_dialog"):
                    self.log.info("签到弹窗已出现")
                    return StepResult(True)
                if self.check_signal(img, "login_page"):
                    self.log.info("在登录开屏页 → 点屏幕进入游戏")
                    self.adb.tap(*login_tap)
                    grace_until = time.time() + float(step.get("loading_grace", 12))
                    time.sleep(4.0)
                    continue
                if self.check_signal(img, "at_main"):
                    # 已到主界面：签到弹窗是延迟弹出的。12-17 实测两号都在回到
                    # 主界面后约 15s 才出现（原来只等 2.4s → 判"没有弹窗"，然后
                    # T1 的 ensure_main 清场把它顺手点掉，T2 永远记成"未检测到"）。
                    # 新号/回归号进入主界面后还会自动跳到"活动大厅"，等在这里只查
                    # 签到弹窗会空等到超时（12-22 实测 T2 因此漏签），所以离开主界面
                    # 就按返回把它拉回来，返回主界面时签到弹窗才会弹出。
                    main_wait = float(step.get("main_wait", 20))
                    deadline2 = time.time() + main_wait
                    while time.time() < deadline2:
                        time.sleep(0.8)
                        cur = self.shot()
                        if self.check_signal(cur, "sys_notify_permission"):
                            self.log.info("检测到系统通知权限弹窗 → 点不允许")
                            self.adb.tap(800, 574)
                            time.sleep(1.0)
                            continue
                        if self.check_signal(cur, "signin_dialog"):
                            self.log.info("签到弹窗已出现")
                            return StepResult(True)
                        if not self.check_signal(cur, "at_main"):
                            # 先关掉挡在主界面上的已登记弹窗（如全屏圣诞活动弹窗）：
                            # 这类弹窗按返回无效，只会空耗 20s 等待并导致 T2 漏签。
                            item = self.find_popup(cur, skip={"signin_dialog"})
                            if item and item.get("auto_close", True) and not item.get("abort", False):
                                self.log.info("等签到期间发现弹窗 [%s] → 关闭", item["id"])
                                self._close_one(cur, item)
                                continue
                            if backs < 10:
                                self.log.info("主界面被自动切走（活动大厅等）→ 返回主界面触发签到弹窗")
                                self.back()
                                backs += 1
                                time.sleep(1.0)
                    self.log.info("已在主界面，等待 %.0fs 未出现签到弹窗", main_wait)
                    return StepResult(True)
                if time.time() < grace_until:
                    # 点完开屏后的加载动画期间画面不匹配任何信号，别按返回
                    if not loading_logged:
                        self.log.info("登录加载中，等待进入游戏...")
                        loading_logged = True
                    time.sleep(1.0)
                    continue
                # 主界面上若有已登记的自动关闭弹窗（全屏活动弹窗等），先关掉再判断
                item = self.find_popup(img, skip={"signin_dialog"})
                if item and item.get("auto_close", True) and not item.get("abort", False):
                    self.log.info("预热期间发现弹窗 [%s] → 关闭", item["id"])
                    self._close_one(img, item)
                    continue
                # 活动大厅等二级页：按返回（不碰弹窗）触发主界面弹窗
                if backs < 6:
                    self.back()
                    backs += 1
                    time.sleep(1.8)
                else:
                    break
            self.log.info("预热结束：未见到签到弹窗（切页 %d 次）", backs)
            return StepResult(True)

        elif action == "collapse_drawers":
            # 商城左侧是"手风琴"抽屉：展开哪一项会改变其余项的行高，
            # 固定坐标/固定模板都会错位。所以先全部收起，再按折叠态导航。
            # 子项标记可见 = 该父项处于展开态 -> 再点父项收起。
            # children: 同一子项的多种状态模板（如"养成特惠"选中时是白底、未选中是蓝底），
            # 任一命中即视为展开；child 为旧配置的单项写法，保持兼容。
            pairs = []
            for d in step["drawers"]:
                names = d.get("children") or [d["child"]]
                pairs.append((self.load_template(d["parent"]),
                              [self.load_template(n) for n in names],
                              tuple(d.get("child_box", (0, 60, 320, 900)))))
            for rnd in range(4):
                expanded = False
                for parent, children, cbox in pairs:
                    img = self.shot()
                    if not any(template_match(img, child, threshold=0.9, step=1, search_box=cbox)
                               for child in children):
                        continue
                    ph = template_match(img, parent, threshold=0.85, step=2, search_box=cbox)
                    if ph is None:
                        continue
                    self.log.info("收起抽屉 %s @ %s（第%d轮）", self._tpl_name(step, parent), ph[:2], rnd + 1)
                    self.adb.tap(ph[0], ph[1])
                    time.sleep(1.2)
                    expanded = True
                    break
                if not expanded:
                    self.log.info("左侧抽屉已全部收起")
                    return StepResult(True)
            self.log.warning("抽屉可能未完全收起，继续后续导航")

        elif action == "goto_task_page":
            # 页面标记驱动切页：先认目标页标记；不在就点目标页签（用模板命中点，
            # 不用固定坐标）；看不到页签就点"任务"一级菜单（白底=快捷领奖页折叠态，
            # 点它切回任务；蓝底=已展开，点它展开/收起子菜单）。每轮都复核标记。
            # 解决：小助手记住上次页签导致"以为在每日任务、实际在快捷领奖"。
            marker_name = step["marker"]
            marker = self.load_template(marker_name)
            mbox = tuple(step.get("marker_box", (0, 0, 1600, 900)))
            mth = float(step.get("marker_threshold", 0.85))
            row_names = list(step.get("rows") or ([step["row"]] if step.get("row") else []))
            row_tpls = [(n, self.load_template(n)) for n in row_names]
            rbox = tuple(step.get("row_box", (0, 60, 300, 900)))
            rth = float(step.get("row_threshold", 0.88))
            anchor_names = list(step.get("anchors") or ["task_menu_blue.png", "task_menu.png"])
            abox = tuple(step.get("anchor_box", (0, 60, 300, 900)))
            ath = float(step.get("anchor_threshold", 0.82))
            wait = float(step.get("wait", 1.5))
            max_tries = int(step.get("max_tries", 5))
            for attempt in range(1, max_tries + 1):
                img = self.shot()
                if template_match_fast(img, marker, threshold=mth, search_box=mbox, coarse=2) is not None:
                    self.log.info("已在目标页 [%s]（%s）", marker_name, desc)
                    return StepResult(True)
                hit = None
                hit_name = ""
                for rn, rt in row_tpls:
                    h = template_match_fast(img, rt, threshold=rth, search_box=rbox, coarse=2)
                    if h:
                        hit, hit_name = h, rn
                        break
                if hit:
                    self.log.info("点击页签 %s @ (%d,%d)（第%d次，%s）", hit_name, hit[0], hit[1], attempt, desc)
                    self.adb.tap(hit[0], hit[1])
                    time.sleep(wait)
                    continue
                anchor_hit = None
                anchor_name = ""
                for an in anchor_names:
                    h = template_match_fast(img, self.load_template(an), threshold=ath, search_box=abox, coarse=2)
                    if h:
                        anchor_hit, anchor_name = h, an
                        break
                if anchor_hit:
                    self.log.info("点击任务菜单锚点 %s @ (%d,%d)（第%d次，%s）",
                                  anchor_name, anchor_hit[0], anchor_hit[1], attempt, desc)
                    self.adb.tap(anchor_hit[0], anchor_hit[1])
                    time.sleep(wait)
                    continue
                self.log.warning("尚未到目标页 [%s] 且找不到可点元素，等待重试（第%d次，%s）",
                                 marker_name, attempt, desc)
                time.sleep(wait)
            if step.get("soft"):
                self.log.warning("未能切到目标页 [%s]，按 soft 继续（%s）", marker_name, desc)
                return StepResult(True)
            raise GameAborted(f"未能切到目标页 [{marker_name}]（{desc}）")

        elif action == "tap_claim":
            # 领取按钮专用：全精度定位按钮真实位置再点（不再用固定坐标）；
            # 按钮存在→必须点到它消失/出现恭喜获得，否则报失败，绝不谎报"已领取"；
            # 按钮一开始就不存在→才判定"已领取，跳过"。require_marker 防止在错页面点。
            tpl_name = step["template"]
            tpl = self.load_template(tpl_name)
            box = tuple(step.get("search_box", (0, 0, 1600, 900)))
            th = float(step.get("threshold", 0.8))
            wait_until = float(step.get("wait_until", 2.0))
            verify_tries = int(step.get("verify_gone", 1))
            click_wait = float(step.get("wait", 1.2))
            req_marker = step.get("require_marker")
            if req_marker:
                mimg = self.shot()
                mbox = tuple(step.get("require_box", (0, 0, 1600, 900)))
                if template_match_fast(mimg, self.load_template(req_marker),
                                       threshold=float(step.get("require_threshold", 0.85)),
                                       search_box=mbox, coarse=2) is None:
                    raise GameAborted(f"不在目标页 [{req_marker}]，拒绝点击（{desc}）")
            deadline = time.time() + wait_until
            hit = None
            while True:
                img = self.shot()
                hit = template_match(img, tpl, threshold=th, step=1, search_box=box)
                if hit is not None or time.time() >= deadline:
                    break
                time.sleep(0.4)
            if hit is None:
                self.log.info("未发现 %s（按钮不存在，按已领取跳过）: %s", tpl_name, desc)
                return StepResult(True)
            clicked = False
            for k in range(verify_tries + 1):
                img = self.shot()
                if self.check_signal(img, "popup_congrats"):
                    self.log.info("已出现恭喜获得，停止补点: %s", desc)
                    break
                hit = template_match(img, tpl, threshold=th, step=1, search_box=box)
                if hit is None:
                    if clicked:
                        self.log.info("按钮已消失（点击生效）: %s", desc)
                    break
                if k > 0:
                    self.log.info("按钮仍在，补点第 %d 次: %s", k, desc)
                self.log.info("点击 %s @ (%d,%d) score=%.3f: %s", tpl_name, hit[0], hit[1], hit[2], desc)
                self.tap([hit[0], hit[1]], click_wait)
                clicked = True
                time.sleep(0.6)
            final = self.shot()
            still = template_match(final, tpl, threshold=th, step=1, search_box=box)
            congrats = self.check_signal(final, "popup_congrats")
            if still is not None and not congrats:
                raise GameAborted(f"点击后按钮仍存在（未领取成功，拒绝当作已领取）: {desc}")
            if still is None:
                self.log.info("确认按钮已消失: %s", desc)
            else:
                self.log.info("恭喜获得已出现（确认领取生效）: %s", desc)
            return StepResult(True)

        elif action == "tap_anchor":
            # 用"位置稳定、外观唯一"的元素做锚点（如蓝色选中的"任务"行），
            # 再按固定偏移点兄弟行。兄弟行的背景会随抽屉展开/收起变化，
            # 直接给它们做模板会失配（实测整行模板从 1.00 掉到 0.77）。
            names = step.get("anchors") or [step["template"]]
            tpls = [(n, self.load_template(n)) for n in names]
            box = tuple(step.get("search_box", (0, 0, 1600, 900)))
            th = float(step.get("threshold", 0.88))
            hit = self._find_anchor(tpls, th, box)
            if not hit:
                if step.get("optional"):
                    self.log.info("锚点未找到，跳过（可选步骤）: %s", desc)
                    return StepResult(True)
                raise GameAborted(f"锚点未找到: {names}（{desc}）")
            dx, dy = step.get("row_offset") or step.get("offset") or [0, 0]
            tx, ty = int(hit[0] + dx), int(hit[1] + dy)
            self.log.info("锚点 %s @ %s + 偏移(%d,%d) -> 点击(%d,%d)",
                          names[0], hit[:2], dx, dy, tx, ty)
            self.tap([tx, ty], step.get("wait"))
            if not step.get("no_dismiss"):
                self.dismiss_popups()

        elif action == "tap_template":
            # 按模板定位再点：抽屉里每一行的 y 会随"展开/收起/窄条"状态漂移，
            # 固定坐标在某种状态下必然点空（实测点空后停在上一页，导致后续
            # "一键领取"检查不到，整任务静默跳过）。
            tpl = self.load_template(step["template"])
            box = tuple(step.get("search_box", (0, 0, 1600, 900)))
            th = float(step.get("threshold", 0.88))
            deadline = time.time() + float(step.get("wait_until", 1.5))
            hit = None
            while True:
                hit = template_match_fast(self.shot(), tpl, threshold=th, search_box=box)
                if hit or time.time() >= deadline:
                    break
                time.sleep(0.4)
            if not hit:
                raise GameAborted(f"未找到目标模板: {step['template']}（{desc}）")
            self.log.info("模板定位点击: %s @ %s (%.2f)", step["template"], hit[:2], hit[2])
            self.tap([hit[0], hit[1]], step.get("wait"))
            if not step.get("no_dismiss"):
                self.dismiss_popups()

        elif action == "swipe":
            self.swipe(step["swipe"])

        elif action == "detect":
            img = self.shot()
            hit = self.check_signal(img, step["signal"])
            # 通过也要留痕：事后复盘"这道闸到底过没过"只能靠日志，
            # 只有失败才打印的话，成功买入时看不出闸门是否真的执行过。
            if hit:
                self.log.info("detect %s => True（%s）", step["signal"], step.get("desc", ""))
            # wait_until：先给目标出现的宽限时间（如托管刚启动、计时面板有延迟），
            # 等待后再做 required/skip 判定，避免过早误判失败。
            if not hit and step.get("wait_until"):
                deadline = time.time() + float(step["wait_until"])
                while time.time() < deadline:
                    time.sleep(0.4)
                    if self.check_signal(self.shot(), step["signal"]):
                        hit = True
                        break
            if step.get("required") and not hit:
                self._collect_detect_miss(img, step["signal"])
                raise GameAborted(f"必需信号未出现: {step['signal']} ({desc})")
            if step.get("skip_task") and hit:
                return StepResult(False, f"已完成，跳过任务: {desc}")
            # skip_if_absent: 目标不存在时跳过任务（用于"有签到弹窗才签到"这类场景）
            if step.get("skip_if_absent") and not hit:
                return StepResult(False, f"未检测到目标，跳过任务: {desc}")

        elif action == "check_popup":
            # 完成标志检测：出现"恭喜获得"即确认成功并关闭；没出现（已领过）则继续，不判失败。
            # 只认"恭喜获得"横幅，不校验具体奖励——奖励每次不同。
            signal = step.get("signal", "popup_congrats")
            img = self.shot()
            if self.check_signal(img, signal):
                self.log.info("完成标志已确认(%s): %s", signal, desc)
                self.dismiss_popups(require=True)
            else:
                self.log.info("未见完成标志（判定为已领取）: %s", desc)

        elif action == "verify_popup":
            # wait_until + tap_to_skip：抽奖后常先播"角色登场"全屏动画，
            # 必须点一下才继续，之后才弹"恭喜获得"（实测 acc07 免费抽触发）。
            # 直接要求弹窗会判定"未检测到预期的弹窗"而失败。
            if step.get("wait_until"):
                deadline = time.time() + float(step["wait_until"])
                while time.time() < deadline:
                    img2 = self.shot()
                    if self.find_popup(img2) is not None or self.check_signal(img2, "popup_congrats"):
                        break
                    if step.get("tap_to_skip", True):
                        self.log.info("等弹窗中：先点屏幕跳过/推进动画")
                        self.adb.tap(*step.get("skip_tap", [800, 450]))
                    time.sleep(1.6)
            if step.get("optional", False):
                # 可选弹窗：没出现不算失败，返回 false 让任务安全跳过
                img = self.shot()
                if not self.check_signal(img, "popup_congrats"):
                    self.log.info("未出现可选弹窗，任务安全跳过: %s", desc)
                    return StepResult(False, f"未出现可选弹窗，跳过: {desc}")
            self.dismiss_popups(require=True)

        elif action == "dismiss_popup":
            self.dismiss_popups()

        elif action == "close_popup":
            self.close_popup(step["popup"])

        elif action == "scroll_until":
            self.scroll_until(step)
            self.dismiss_popups()

        elif action == "navigate_until":
            # navigate_until 内部点完已经 dismiss_popups 过，外层不再重复清场
            self.navigate_until(step)

        elif action == "back":
            self.back()

        elif action == "daily_guard":
            # 硬性每日一次限制：即使界面判断失误，也绝不重复消费
            key = step.get("guard_key", desc)
            if self.daily_guard_check(key):
                raise TaskSkipped(f"今日已执行过（{key}），跳过以免重复消费")
            self.log.info("每日守卫通过: %s（今日尚未执行）", key)

        elif action == "daily_mark":
            key = step.get("guard_key", desc)
            self.daily_guard_set(key)
            self.log.info("已写入每日执行标记: %s", key)

        else:
            raise GameAborted(f"未知动作: {action}")

        self.assert_view(step)
        return StepResult(True)

    def run_task(self, task: dict) -> bool:
        """执行单个任务，返回是否真正执行（false=跳过）。"""
        tid, name = task["id"], task["name"]
        if not task.get("enabled", True):
            self.log.info("[%s] %s 已禁用，跳过", tid, name)
            return False

        self.log.info("[%s] 开始: %s", tid, name)
        self._popup_count = 0
        self._ctx = {"task": tid, "step": ""}
        for idx, step in enumerate(task["steps"], 1):
            self._ctx["step"] = idx
            self.save_step_shot(f"{tid}_s{idx:02d}_{step['action']}_pre")
            for attempt in range(1, self.runtime["max_retry"] + 1):
                try:
                    self.adb.check_foreground(self.cfg["device"]["package"])
                    result = self.execute_step(step)
                    if not result.ok:
                        self.log.info("[%s] %s", tid, result.reason)
                        return False
                    break
                except DryRunStop:
                    self.log.info("[%s] DRY-RUN 到达花钱步骤，任务结束（未产生消耗）", tid)
                    return False
                except TaskSkipped as exc:
                    # 前置条件不满足（如今日已购买/金币不足），安全跳过，不算失败
                    self.log.info("[%s] 已完成，跳过任务: %s", tid, exc)
                    self.record_skip(tid, str(exc))
                    return False
                except (ADBError, GameAborted) as exc:
                    if attempt == self.runtime["max_retry"]:
                        self.save_error_screenshot(tid, idx)
                        raise GameAborted(f"[{tid}] 步骤{idx}失败: {step.get('desc')} -> {exc}") from exc
                    delay = self.runtime["retry_backoff"] * attempt
                    self.log.warning("[%s] 步骤%d失败(%s)，%.1fs后重试", tid, idx, exc, delay)
                    time.sleep(delay)
            self.save_step_shot(f"{tid}_s{idx:02d}_{step['action']}_post")
        self.log.info("[%s] 完成: %s", tid, name)
        return True

    # ---------- 断点与异常 ----------

    def load_progress(self) -> dict:
        if not self.state_path.exists():
            return {"date": date.today().isoformat(), "done": []}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"date": date.today().isoformat(), "done": []}
        if data.get("date") != date.today().isoformat():
            return {"date": date.today().isoformat(), "done": []}
        return data

    def save_progress(self, task_id: str) -> None:
        data = self.load_progress()
        if task_id not in data["done"]:
            data["done"].append(task_id)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def record_skip(self, task_id: str, reason: str) -> None:
        """把'跳过原因'也落盘（不写进 done），便于次日/人工复盘账实一致。"""
        try:
            data = self.load_progress()
            data.setdefault("skipped", {})[task_id] = reason
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:  # noqa: BLE001 记录失败不影响主流程
            pass

    # ---------- 复盘素材采集 ----------

    def _collect(self, img: Image, reason: str, signal: str = "",
                 score: float | None = None, threshold: float | None = None) -> None:
        """把可疑/失败画面存档，供事后复盘补素材（采集失败绝不影响主流程）。"""
        try:
            p = self.collector.capture(
                img, self._last_png, reason=reason,
                task=self._ctx.get("task", ""), step=str(self._ctx.get("step", "")),
                signal=signal, score=score, threshold=threshold,
            )
            if p:
                self.log.info("已采集待复盘画面: %s", p)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("采集待复盘画面失败: %s", exc)

    def _collect_detect_miss(self, img: Image, signal_name: str) -> None:
        """必需信号缺失时补算一次分数（含"擦线"），连同截图一并存档。"""
        sig = self.signals.get(signal_name) or {}
        score = None
        if sig.get("kind") == "template":
            try:
                tpl = self.load_template(sig["template"])
                best = template_match(
                    img, tpl, threshold=-1,
                    step=int(sig.get("step", 2)),
                    search_box=tuple(sig["box"]),
                )
                score = best[2] if best else None
            except Exception:  # noqa: BLE001
                pass
        self._collect(img, "required_missing", signal=signal_name,
                      score=score, threshold=sig.get("threshold"))

    def save_error_screenshot(self, tag: str, step: int) -> None:
        # config 里可能没有 state 段（历史版本没写），必须用 .get 容错，
        # 否则任何一次任务失败都会在"存异常截图"时再抛 KeyError，整个 worker 崩掉。
        st = self.cfg.get("state") or {}
        if not st.get("screenshot_on_error", True):
            return
        d = self.base_dir / st.get("screenshot_dir", "logs")
        d.mkdir(parents=True, exist_ok=True)
        name = f"error_{tag}_step{step}_{int(time.time())}.png"
        try:
            data = self.adb.screenshot()
            (d / name).write_bytes(data)
            self.log.error("异常截图已保存: %s", d / name)
            self._last_png = data
            self._collect(decode_png(data), "task_failed")
        except ADBError as exc:
            self.log.error("异常截图保存失败: %s", exc)
