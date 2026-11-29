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
