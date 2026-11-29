"""2026-11-29 提速改动回归: 代码直写、确认框只扫顶层 sheet、确认后盯按钮句柄。不碰真实同花顺。"""
from __future__ import annotations

import logging
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import auto_trade.ax as A                                            # noqa: E402
from auto_trade import Config                                        # noqa: E402
from auto_trade.trader import Status, Trader                         # noqa: E402

logging.getLogger("auto_trade").setLevel(logging.CRITICAL)


class Node:
    def __init__(self, role, text=None, children=None):
        self.role, self.text, self.children = role, text, children or []
        self.alive = True

    def __hash__(self):
        return id(self)

    def __eq__(self, other):
        return self is other


def fake_attr(el, name):
    if not getattr(el, "alive", True):
        return None
    return {"AXRole": el.role, "AXValue": el.text, "AXTitle": el.text,
            "AXDescription": el.text, "AXChildren": el.children}.get(name)


class AttrPatch(unittest.TestCase):
    def setUp(self):
        self._attr = A.attr
        A.attr = fake_attr

    def tearDown(self):
        A.attr = self._attr


def confirm_sheet(code="600303"):
    ok, cancel = Node("AXButton", "确认"), Node("AXButton", "取消")
    sheet = Node("AXSheet", None, [
        Node("AXStaticText", "买入委托"),
        # 真实确认框的正文以"您是否确认以上买入委托?"结尾, 含"委托"
        Node("AXStaticText", f"股东账号:x\n证券代码:{code}\n当前价格:2.70\n买入数量:100"
                             "\n您是否确认以上买入委托?"),
        cancel, ok])
    return sheet, ok, cancel


class TestSheetLookup(AttrPatch):
    def test_finds_dialog_in_top_level_sheet(self):
        sheet, ok, cancel = confirm_sheet()
        win = Node("AXWindow", None, [Node("AXGroup")] * 3 + [sheet])
        ax = A.ThsAX()
        ax.window = lambda: win
        dlg = ax.find_confirm_dialog()
        self.assertIs(dlg["confirm"], ok)
        self.assertIs(dlg["cancel"], cancel)
        self.assertIn("证券代码:600303", dlg["text"])

    def test_falls_back_to_full_tree_without_sheet(self):
        # 同花顺改版后确认框不在 sheet 里: 仍要找得到
        _sheet, ok, _c = confirm_sheet()
        grp = Node("AXGroup", None, _sheet.children)
        win = Node("AXWindow", None, [Node("AXGroup", None, [grp])])
        ax = A.ThsAX()
        ax.window = lambda: win
        self.assertIs(ax.find_confirm_dialog()["confirm"], ok)

    def test_error_dialog_none_without_sheet(self):
        win = Node("AXWindow", None, [Node("AXButton", "确认"),
                                      Node("AXStaticText", "[260200][可用资金不足]")])
        ax = A.ThsAX()
        ax.window = lambda: win
        self.assertIsNone(ax.find_error_dialog())

    def test_error_dialog_found_in_sheet(self):
        ok = Node("AXButton", "确认")
        sheet = Node("AXSheet", None, [Node("AXStaticText", "[260200][可用资金不足]"), ok])
        win = Node("AXWindow", None, [sheet])
        ax = A.ThsAX()
        ax.window = lambda: win
        dlg = ax.find_error_dialog()
        self.assertIs(dlg["confirm"], ok)
        self.assertIn("可用资金不足", dlg["text"])


class TestConfirmWaitsOnButton(AttrPatch):
    def test_returns_when_button_handle_dies(self):
        sheet, ok, cancel = confirm_sheet()
        ax = A.ThsAX()
        ax.press = lambda el: setattr(el, "alive", False)
        ax.find_confirm_dialog = lambda: (_ for _ in ()).throw(
            AssertionError("should not full-scan when handle is gone"))
        dlg = {"text": "t", "confirm": ok, "cancel": cancel}
        self.assertEqual(ax.confirm_order(dlg), "t")

    def test_full_scan_fallback_when_handle_stays(self):
        sheet, ok, cancel = confirm_sheet()
        ax = A.ThsAX()
        ax.press = lambda el: None              # 句柄一直有效
        scans = []
        ax.find_confirm_dialog = lambda: scans.append(1)  # 返回 None = 已消失
        orig = A.wait_until
        A.wait_until = lambda cond, timeout=3.0, **k: orig(cond, timeout=0.05, **k)
        try:
            ax.confirm_order({"text": "t", "confirm": ok, "cancel": cancel})
        finally:
            A.wait_until = orig
        self.assertTrue(scans)


class TestDirectCodeFill(unittest.TestCase):
    def _trader(self, *, fast, residue=""):
        tr = Trader(Config(dry_run=True, fast_fill=fast, recognize_timeout=0.3))
        panel = type("P", (), {})()
        panel.code, panel.price, panel.amount = object(), object(), object()
        panel.submit, panel.direction, panel.submit_title = object(), "买入", "确定买入"
        vals = {panel.code: residue, panel.price: "", panel.amount: ""}
        calls = []
        ax = tr.ax
        ax.dismiss_error_dialog = lambda: None
        tr.switch = lambda side: panel
        ax._linkage_left = lambda p: False
        ax.read = lambda el: vals.get(el, "")
        ax.set_code = lambda el, c: (calls.append("set_code"), vals.__setitem__(el, c))
        ax.type_text = lambda el, c: (calls.append(("type", c)), vals.__setitem__(el, c))
        ax.set_value = lambda el, v: vals.__setitem__(el, v)
        self.stale = {"on": True}

        def state(_p):
            # 直写后头几次读到的是上一只票的名称(残留联动)
            st = A.PanelState(code=vals[panel.code], price=vals[panel.price],
                              amount=vals[panel.amount], stock_name="旧票",
                              limit_up="9.99", limit_down="8.00", available="可买:900股")
            if self.stale["on"]:
                st.code = "000000"
                self.stale["on"] = False
            return st
        ax.read_state = state
        return tr, calls

    def test_fast_fill_uses_set_code_on_blank_box(self):
        tr, calls = self._trader(fast=True)
        r = tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        self.assertEqual(calls, ["set_code"])
        self.assertEqual(r.status, Status.FILLED_ONLY)

    def test_residue_falls_back_to_keyboard(self):
        tr, calls = self._trader(fast=True, residue="002584")
        tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        self.assertEqual(calls, [("type", "600303")])

    def test_recognition_waits_for_matching_code(self):
        # 第一次读到 code 不匹配(残留联动)不能放行, 要等代码一致
        tr, _ = self._trader(fast=True)
        r = tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        self.assertEqual(r.state.code, "600303")

    def test_keyboard_when_fast_fill_off(self):
        tr, calls = self._trader(fast=False)
        tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        self.assertEqual(calls[0], ("type", "600303"))
        self.assertNotIn("set_code", calls)


if __name__ == "__main__":
    unittest.main()


class TestPanelReuse(unittest.TestCase):
    """批次内第 2、3 笔复用上一笔的面板(直写清空), 不再点[重填]/重新找面板。"""

    def _trader(self):
        tr = Trader(Config(dry_run=True, fast_fill=True, recognize_timeout=0.3))
        panel = type("P", (), {})()
        panel.code, panel.price, panel.amount = object(), object(), object()
        panel.submit, panel.direction, panel.submit_title = object(), "买入", "确定买入"
        vals = {panel.code: "", panel.price: "", panel.amount: ""}
        ax, calls = tr.ax, []
        ax.dismiss_error_dialog = lambda: None
        tr.switch = lambda side: (calls.append(("switch", side)), panel)[1]
        ax.clear_panel = lambda p: (calls.append("clear"),
                                    [vals.__setitem__(k, "") for k in vals], True)[2]
        ax._sheets = lambda: []
        ax._linkage_left = lambda p: not vals[panel.code] and False
        ax.read = lambda el: vals.get(el, "")
        ax.set_code = lambda el, c: vals.__setitem__(el, c)
        ax.set_value = lambda el, v: vals.__setitem__(el, v)
        ax.read_state = lambda _p: A.PanelState(
            code=vals[panel.code], price=vals[panel.price], amount=vals[panel.amount],
            stock_name="X", limit_up="99", limit_down="1", available="可买:9999股")
        return tr, calls

    def test_second_order_reuses_panel(self):
        tr, calls = self._trader()
        tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        tr._place_once("buy", "002584", 8.0, 100, submit=False, verify=False)
        self.assertEqual(calls, [("switch", "buy"), "clear"])

    def test_side_change_goes_full_reset(self):
        tr, calls = self._trader()
        tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        tr._place_once("sell", "002584", 8.0, 100, submit=False, verify=False)
        self.assertEqual(calls, [("switch", "buy"), ("switch", "sell")])

    def test_failed_order_drops_cached_panel(self):
        tr, calls = self._trader()
        tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        tr.ax.read_state = lambda _p: A.PanelState()        # 下一笔识别失败
        r = tr._place_once("buy", "002584", 8.0, 100, submit=False, verify=False)
        self.assertEqual(r.status, Status.UNRECOGNIZED)
        tr._place_once("buy", "000001", 8.0, 100, submit=False, verify=False)
        self.assertEqual(calls[-1], ("switch", "buy"))       # 不复用失败那笔的面板

    def test_clear_failure_falls_back(self):
        tr, calls = self._trader()
        tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        tr.ax.clear_panel = lambda p: False
        tr._place_once("buy", "002584", 8.0, 100, submit=False, verify=False)
        self.assertEqual(calls[-1], ("switch", "buy"))

    def test_leftover_sheet_forces_full_reset(self):
        # 上一笔的确认框/警告框还在: 不能复用面板, 必须走完整归位去取消它
        tr, calls = self._trader()
        tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        tr.ax._sheets = lambda: [object()]
        tr._place_once("buy", "002584", 8.0, 100, submit=False, verify=False)
        self.assertEqual(calls[-1], ("switch", "buy"))
        self.assertNotIn("clear", calls)

    def test_prime_caches_panel(self):
        tr, calls = self._trader()
        tr.ensure_ready = lambda: (True, "ok")
        self.assertEqual(tr.prime("buy"), (True, "ok"))
        tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        self.assertEqual(calls, [("switch", "buy"), "clear"])


class TestLateErrorDialog(unittest.TestCase):
    def test_dismissed_before_submit(self):
        tr = Trader(Config(dry_run=False, auto_confirm=False, fast_fill=True,
                           recognize_timeout=0.3, max_amount_per_order=1e9,
                           max_turnover_per_day=1e9))
        panel = type("P", (), {})()
        panel.code, panel.price, panel.amount = object(), object(), object()
        panel.submit, panel.direction, panel.submit_title = object(), "买入", "确定买入"
        vals = {panel.code: "", panel.price: "", panel.amount: ""}
        ax, seq = tr.ax, []
        tr.switch = lambda side: panel
        ax._linkage_left = lambda p: False
        ax.read = lambda el: vals.get(el, "")
        ax.set_code = lambda el, c: vals.__setitem__(el, c)
        ax.set_value = lambda el, v: vals.__setitem__(el, v)
        ax.read_state = lambda _p: A.PanelState(
            code=vals[panel.code], price=vals[panel.price], amount=vals[panel.amount],
            stock_name="X", limit_up="99", limit_down="1", available="可买:9999股")
        pending = ["[260200][可用资金不足]", None, None]
        ax.dismiss_error_dialog = lambda: (seq.append("dismiss"), pending.pop(0))[1]
        ax.press = lambda el: seq.append("press")
        ax.find_confirm_dialog = lambda deep=True: None
        ax.find_blocking_window = lambda: None
        tr._place_once("buy", "600303", 9.0, 100, submit=True, verify=False)
        self.assertLess(seq.index("dismiss", 1), seq.index("press"))


class TestStaleLinkageGuard(unittest.TestCase):
    """联动区残留上一只票时, 填代码前必须先清掉 (故障演练 case13)。"""

    def _trader(self, linkage_seq, reset_ok=True):
        tr = Trader(Config(dry_run=True, fast_fill=True, recognize_timeout=0.3))
        panel = type("P", (), {})()
        panel.code, panel.price, panel.amount = object(), object(), object()
        panel.submit, panel.direction, panel.submit_title = object(), "买入", "确定买入"
        vals = {panel.code: "", panel.price: "", panel.amount: ""}
        ax, calls = tr.ax, []
        ax.dismiss_error_dialog = lambda: None
        tr.switch = lambda side: panel
        seq = list(linkage_seq)
        ax._linkage_left = lambda p: seq.pop(0) if seq else False
        ax.reset = lambda p: (calls.append("reset"), reset_ok)[1]
        ax.reset_to_order_page = lambda side: (calls.append("full"), panel)[1]
        ax.read = lambda el: vals.get(el, "")
        ax.set_code = lambda el, c: (calls.append("set_code"), vals.__setitem__(el, c))
        ax.set_value = lambda el, v: vals.__setitem__(el, v)
        ax.read_state = lambda _p: A.PanelState(
            code=vals[panel.code], price=vals[panel.price], amount=vals[panel.amount],
            stock_name="X", limit_up="99", limit_down="1", available="可买:9999股")
        return tr, calls

    def test_clean_panel_no_extra_work(self):
        tr, calls = self._trader([False])
        tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        self.assertEqual(calls, ["set_code"])

    def test_stale_linkage_reset_before_fill(self):
        tr, calls = self._trader([True, False])
        r = tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        self.assertEqual(calls[:2], ["reset", "set_code"])
        self.assertEqual(r.status, Status.FILLED_ONLY)

    def test_unclearable_linkage_refuses(self):
        tr, calls = self._trader([True] * 99, reset_ok=False)
        r = tr._place_once("buy", "600303", 9.0, 100, submit=False, verify=False)
        self.assertEqual(r.status, Status.ERROR)
        self.assertNotIn("set_code", calls)
