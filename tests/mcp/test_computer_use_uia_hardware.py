"""Hardware smoke test for UI Automation element targeting (Windows only, opt-in).

Set COMPUTER_USE_UIA_SMOKE=1 on a Windows desktop session with comtypes
installed. It opens its own small WinForms window (shown without taking focus)
with two fields that share a name, a checkbox, a password field and a button,
then drives the real comtypes backend and the real tool server against it.
Pointer and keyboard are fakes: nothing moves the mouse or types, and only
pattern actions (Value, Toggle, Invoke) reach the window. Other windows are
only read, to time tree reads against the budget. Everything it starts is
closed again.
"""

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("COMPUTER_USE_UIA_SMOKE") != "1",
    reason="hardware smoke test: Windows with COMPUTER_USE_UIA_SMOKE=1 only")

FORM = r"""
param([string]$Title, [int]$Rows = 0)
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type -ReferencedAssemblies System.Windows.Forms, System.Drawing -TypeDefinition @"
using System.Windows.Forms;
public class QuietForm : Form {
    protected override bool ShowWithoutActivation { get { return true; } }
}
"@
$f = New-Object QuietForm
$f.Text = $Title; $f.Width = 380; $f.Height = 240
$f.StartPosition = 'Manual'; $f.Location = New-Object Drawing.Point(60, 60)
function Add-Box($y) {
  $t = New-Object Windows.Forms.TextBox
  $t.AccessibleName = 'Amount'; $t.Location = New-Object Drawing.Point(20, $y); $t.Width = 200
  $f.Controls.Add($t); $t
}
$t1 = Add-Box 15
$t2 = Add-Box 45
$c = New-Object Windows.Forms.CheckBox; $c.Text = 'Agree'; $c.Location = New-Object Drawing.Point(20, 80)
$s = New-Object Windows.Forms.TextBox; $s.AccessibleName = 'PIN'; $s.UseSystemPasswordChar = $true
$s.Text = 'hunter2'; $s.Location = New-Object Drawing.Point(20, 110); $s.Width = 100
$l = New-Object Windows.Forms.Label; $l.Text = 'idle'; $l.Name = 'status'; $l.Location = New-Object Drawing.Point(140, 145)
$b = New-Object Windows.Forms.Button; $b.Text = 'Submit'; $b.Location = New-Object Drawing.Point(20, 140)
$b.Add_Click({ $l.Text = 'clicked' })
$z = New-Object Windows.Forms.Button; $z.Text = 'Freeze'; $z.Location = New-Object Drawing.Point(20, 170)
$z.Add_Click({ Start-Sleep -Seconds 6 })
$f.Controls.AddRange(@($c, $s, $l, $b, $z))
if ($Rows -gt 0) {
  $tv = New-Object Windows.Forms.TreeView; $tv.Location = New-Object Drawing.Point(240, 10)
  $tv.Width = 120; $tv.Height = 180
  for ($i = 0; $i -lt $Rows; $i++) {
    $n = $tv.Nodes.Add("group $i")
    for ($j = 0; $j -lt 20; $j++) { [void]$n.Nodes.Add("item $i.$j") }
  }
  $tv.ExpandAll(); $f.Controls.Add($tv)
}
[Windows.Forms.Application]::Run($f)
"""


def payload(result):
    return json.loads(result["content"][0]["text"])


def _open_form(tmp_path, rows=0):
    from app.mcp.computer_use import scaling, windows
    script = tmp_path / "form.ps1"
    script.write_text(FORM, encoding="utf-8")
    title = f"UIA smoke {os.getpid()} {time.time_ns()}"
    proc = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                             "-File", str(script), title, str(rows)],
                            creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        win = None
        for _ in range(150):
            time.sleep(0.2)
            found = [w for w in windows.list_windows(scaling.enumerate_displays())
                     if w.title == title]
            if found:
                win = found[0]
                break
        assert win is not None, "the test window did not appear"
        time.sleep(0.3)
        yield SimpleNamespace(win=win, proc=proc)
    finally:
        proc.kill()
        proc.wait(10)


@pytest.fixture
def form(tmp_path):
    yield from _open_form(tmp_path)


@pytest.fixture
def big_form(tmp_path):
    yield from _open_form(tmp_path, rows=60)  # 60 groups of 20 items: 1,260 tree nodes


def test_backend_reads_and_acts_on_its_own_window(form):
    from app.mcp.computer_use import uia
    backend = uia.Backend()
    check = lambda: None  # noqa: E731
    try:
        start = time.perf_counter()
        els, why = uia.read_tree(backend, form.win.id, check)
        print(f"\ntree: {len(els)} elements in {time.perf_counter() - start:.3f} s (cold)")
        assert why is None
        left, top, width, height = form.win.bounds
        for el in els:
            if el.rect:
                x0, y0, x1, y1 = el.rect
                assert left - 2 <= x0 < x1 <= left + width + 2, el
                assert top - 2 <= y0 < y1 <= top + height + 2, el
        fields = [e for e in els if e.control_type == "Edit" and e.name == "Amount"]
        assert len(fields) == 2 and fields[0].rect[1] < fields[1].rect[1]
        pin = next(e for e in els if e.name == "PIN")
        assert pin.password and pin.value is None
        result = uia.act(backend, form.win.id, fields[1], route_for=lambda e: "set_value",
                         value="42.50", check=check, on_dispatch=lambda: None)
        assert result.after.value == "42.50"
        now = [e.value for e in uia.read_tree(backend, form.win.id, check)[0] if e.name == "Amount"]
        assert now == ["", "42.50"]
        box = next(e for e in els if e.control_type == "CheckBox")
        result = uia.act(backend, form.win.id, box, route_for=uia.choose_route, value=None,
                         check=check, on_dispatch=lambda: None)
        assert result.route == "toggle" and result.after.toggle_state == "on"
        button = next(e for e in els if e.name == "Submit")
        result = uia.act(backend, form.win.id, button, route_for=uia.choose_route, value=None,
                         check=check, on_dispatch=lambda: None)
        assert result.route == "invoke"
        time.sleep(0.2)
        labels = [e.name for e in uia.read_tree(backend, form.win.id, check)[0]
                  if e.control_type == "Text"]
        assert "clicked" in labels
        # The window was shown without focus, so another app may cover it.
        hit = uia.window_at(backend, *button.center(), check)
        print(f"window under the button: {hit} (test window {form.win.id})")
        assert isinstance(hit, int)
        form.proc.kill()
        form.proc.wait(10)
        time.sleep(0.5)
        with pytest.raises(uia.ActionError) as err:
            uia.act(backend, form.win.id, button, route_for=uia.choose_route, value=None,
                    check=check, on_dispatch=lambda: None)
        assert err.value.code == "TARGET_CHANGED"
    finally:
        backend.shutdown()
