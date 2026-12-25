"""Live consent and intent routing, without Tk, hotkeys or desktop access."""

import threading
from unittest import TestCase
from unittest.mock import MagicMock, Mock, call, patch

from app.mcp.computer_use import live_bar as live
from app.mcp.computer_use.windows import WindowInfo


def _window(pid=42):
    return WindowInfo(17, "Editor", "Editor", "editor.exe", pid, "normal", True, (1, 2, 3, 4), 1)


class LivePanelTests(TestCase):
    def setUp(self):
        self.events = []
        self.bar = live.Bar(lambda name, payload: self.events.append((name, payload)))
        self.native = Mock(bar=99, pending=None)
        self.ui = live._Panel(self.bar, self.native)
        tk = self.tk = MagicMock()
        tk.Text.return_value.count.return_value = (4,)
        root = MagicMock()
        root.winfo_screenwidth.return_value = 1000
        root.winfo_fpixels.return_value = 560
        self.ui.build(tk, root, MagicMock())
        self.info = _window()
        self.state = {
            "phase": "pick",
            "revision": 1,
            "target": "Editor",
            "mode": "guide",
            "model": "selected model",
            "source": "Paired worker",
            "message": "Choose your app",
            "mark": None,
            "approval": "",
        }
        self.foreground = self.enterContext(patch.object(live.windows, "foreground_window"))
        self.foreground.return_value = self.info.id
        self.find = self.enterContext(
            patch.object(live.windows, "find_window", return_value=self.info)
        )
        self.enterContext(patch.object(live.scaling, "enumerate_displays", return_value=[]))

    def render(self, **changes):
        self.state.update(changes)
        self.bar.render(self.state)
        self.ui.tick()

    def test_local_consent_explains_exact_names_without_promising_admin_privacy(self):
        self.render(model="Local controls")
        consent = self.tk.Label.call_args.kwargs["text"]
        self.assertNotIn("ChatGPT", consent)
        self.assertIn("exact control names only", consent)
        self.assertIn("Nothing is uploaded to a model", consent)
        self.assertIn("opening admin (Paired worker)", consent)
        self.assertIn("Assist asks before each input", consent)

    def test_only_a_fresh_hotkey_after_visible_consent_can_pin(self):
        self.native.pending = self.info.id
        self.render()
        self.find.assert_not_called()
        consent = self.tk.Label.call_args.kwargs["text"]
        for fragment in (
            live.SHORTCUT,
            "ChatGPT",
            "selected model",
            "visible window",
            "typed or voice",
            "opening admin",
            "Paired worker",
            "again afterward",
        ):
            self.assertIn(fragment, consent)
        self.tk.Text.return_value.insert.assert_called_once_with("1.0", "Choose your app")
        self.foreground.return_value = 123  # focus moved while describing the HWND
        self.native.pending = self.info.id
        self.ui.tick()
        self.assertFalse(self.events)
        self.foreground.return_value = self.info.id
        self.native.pending = self.info.id
        self.ui.tick()
        self.assertEqual(self.events, [("pick", {"window": self.info, "revision": 1})])
        self.native.user.SetForegroundWindow.assert_not_called()

    def test_stop_hint_needs_a_keyboard_hook(self):
        self.ui.pinned = self.info
        with patch("app.mcp.computer_use.safety.escape_available", return_value=False):
            self.render(phase="thinking")
        self.assertNotIn("Esc", self.ui.hint.config.call_args.kwargs["text"])

    def test_active_shortcut_edits_without_repicking_and_enter_restores_before_send(self):
        self.ui.pinned = self.info
        self.render(phase="thinking")
        self.native.pending = self.info.id
        self.foreground.return_value = self.native.bar
        self.ui.tick()
        self.ui.entry.focus_force.assert_called_once()
        self.assertEqual(self.events, [("editing", {})])
        self.find.assert_not_called()
        self.ui._begin_edit()
        self.ui._begin_edit()
        self.ui._mode()
        self.ui.entry.get.return_value = "x" * 1501
        self.ui._ask()
        self.native.restore.assert_not_called()
        self.ui.entry.get.return_value = "x" * 1500
        self.native.restore.side_effect = lambda win: self.events.append(("focus", win)) or True
        enter = dict(args.args for args in self.ui.entry.bind.call_args_list)["<Return>"]
        enter(None)
        self.assertEqual(
            self.events,
            [
                ("editing", {}),
                ("focus", self.info),
                ("ask", {"prompt": "x" * 1500, "mode": "assist"}),
            ],
        )

    def test_exact_approval_is_isolated_mouse_only_revision_bound_and_one_shot(self):
        self.ui.pinned = self.info
        literal = 'Set value in Editor (1, 2, 3, 4): "' + "<x> " * 64 + '"'
        self.render(
            phase="approval", mode="assist", approval=literal, message="untrusted", revision=2
        )
        self.tk.Text.return_value.insert.assert_called_once_with("1.0", literal)
        allow = self.tk.Button.call_args.kwargs
        self.assertFalse(allow["takefocus"])
        self.assertEqual(allow["text"], "Allow once")
        self.ui.entry.get.return_value = ""
        self.ui._ask()
        self.bar.render(dict(self.state, revision=3))
        allow["command"]()  # UI has not even painted the new revision yet
        self.assertFalse(self.events)
        self.ui.tick()
        self.native.restore.return_value = False
        current = self.tk.Button.call_args.kwargs["command"]
        current()
        self.assertFalse(self.events)
        self.native.restore.return_value = True
        current()
        current()
        self.assertEqual(self.events, [("approve", {"revision": 3})])

    def test_decline_and_editing_never_allow_a_second_decision(self):
        self.ui.pinned = self.info
        self.render(phase="approval", approval="Scroll down once", revision=1, mode="guide")
        self.ui._decide(self.ui.state, "approve")
        self.assertFalse(self.events)
        self.render(revision=2, mode="assist")
        self.ui._decide(self.ui.state, "decline")
        self.ui._decide(self.ui.state, "approve")
        self.render(revision=3)
        self.ui._begin_edit()
        self.ui._end_edit(None)
        self.ui._decide(self.ui.state, "approve")
        self.ui._clear()
        self.ui._stop()
        self.ui._close()
        self.ui._decide(self.ui.state, "approve")
        self.assertEqual(
            self.events,
            [
                ("decline", {"revision": 2}),
                ("editing", {}),
                ("clear", {}),
                ("stop", {}),
                ("close", {}),
            ],
        )

    def test_mark_is_click_through_on_its_own_viewport_and_clears_on_focus_loss(self):
        self.ui.pinned = self.info
        self.ui.canvas.bbox.return_value = (50, 50, 80, 80)
        for kind, primitive in (
            ("point", "oval"),
            ("circle", "oval"),
            ("arrow", "line"),
            ("highlight", "rectangle"),
        ):
            self.ui.canvas.reset_mock()
            self.render(
                phase="answer", mark={"kind": kind, "rect": [-800, 0, 2, 2], "label": "Here"}
            )
            self.assertTrue(getattr(self.ui.canvas, f"create_{primitive}").called)
            self.native.place.assert_called_with(self.native.overlay, -814, -14, 30, 30)
        self.foreground.return_value = 123
        self.ui.tick()
        self.native.place.assert_called_with(self.native.overlay, 0, 0, 1, 1)


class LiveNativeTests(TestCase):
    def test_return_focus_only_from_the_bar_to_the_same_process(self):
        native = live._Native.__new__(live._Native)
        native.bar, native.user = 99, Mock()
        with (
            patch.object(live.windows, "foreground_window") as fg,
            patch.object(live.windows, "find_window") as find,
        ):
            fg.return_value = 22
            self.assertFalse(native.restore(_window()))
            find.assert_not_called()
            fg.return_value = native.bar
            find.return_value = _window(pid=777)
            self.assertFalse(native.restore(_window()))
            native.user.SetForegroundWindow.assert_not_called()
            fg.side_effect = [native.bar, native.bar, 17]
            find.return_value = _window()
            self.assertTrue(native.restore(_window()))
            native.user.SetForegroundWindow.assert_called_once_with(17)

    def test_protect_both_windows_and_fail_closed_if_exclusion_fails(self):
        api = Mock()
        api.GetParent.side_effect = [17, 18, 19]
        api.GetWindowLongW.return_value = 0x080800A0
        with patch.object(live.ctypes, "WinDLL", create=True, return_value=api):
            native = live._Native(Mock(), Mock())
            self.assertEqual(
                api.SetWindowDisplayAffinity.call_args_list, [call(17, 17), call(18, 17)]
            )
            api.SetWindowDisplayAffinity.return_value = 0
            with self.assertRaisesRegex(ValueError, "exclude"):
                native._protect(Mock(), True)
            api.GetWindowLongW.return_value = 0
            api.GetParent.side_effect = [20]
            with self.assertRaisesRegex(ValueError, "input"):
                native._protect(Mock(), True)

    def test_hotkey_register_dispatch_and_release(self):
        native = live._Native.__new__(live._Native)
        native.bar, native.user = 99, Mock()
        com = Mock()
        with (
            patch.object(live.ctypes, "WinDLL", create=True, return_value=com),
            patch.object(live.ctypes, "WINFUNCTYPE", create=True, return_value=lambda fn: fn),
            patch.object(live.windows, "foreground_window", return_value=17),
        ):
            native.register()
            native.user.RegisterHotKey.assert_called_once_with(99, 1, 0x4003, 0x20)
            native.proc(99, 0x0312, 1, 0, 0, 0)
            self.assertEqual(native.pending, 17)
            native.release()
            native.user.UnregisterHotKey.assert_called_once_with(99, 1)
            native.user.RegisterHotKey.return_value = 0
            with self.assertRaisesRegex(ValueError, "unavailable"):
                native.register()
            self.assertEqual(com.RemoveWindowSubclass.call_count, 2)

    def test_latest_snapshot_start_failure_and_nonblocking_close_then_reopen(self):
        first, second = live.Bar(Mock()), live.Bar(Mock())
        data = {"mark": {"rect": [10, 20, 30, 40]}}
        first.render({"message": "old"})
        first.render(data)
        data["mark"]["rect"].clear()
        self.assertEqual(first._snapshot(), {"mark": {"rect": [10, 20, 30, 40]}})
        released = threading.Event()
        done = threading.Event()

        def session(bar):
            bar._ready.set()
            bar._closed.wait(2)
            if bar is first:
                released.wait(2)
            else:
                done.set()

        with patch.object(live, "_run_tk", session):
            first.start()
            first.close()
            first.close()
            released.set()
            second.start()
            second.close()
            self.assertTrue(done.wait(1))
        with (
            patch.object(live, "_run_tk", side_effect=ValueError("shortcut unavailable")),
            self.assertRaisesRegex(ValueError, "shortcut unavailable"),
        ):
            live.Bar(Mock()).start()
