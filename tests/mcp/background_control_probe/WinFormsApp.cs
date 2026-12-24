using System;
using System.Collections.Generic;
using System.Drawing;
using System.Windows.Forms;

class Pad : Control
{
    public Pad() { SetStyle(ControlStyles.Selectable | ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint, true); }
    protected override void OnPaint(PaintEventArgs e) { e.Graphics.Clear(BackColor); }
    protected override void OnMouseDown(MouseEventArgs e)
    {
        if (e.Button == MouseButtons.Left) { Probe.S["down_at"] = new[] { e.X, e.Y }; Probe.Inc("downs"); }
        base.OnMouseDown(e);
    }
    protected override void OnMouseMove(MouseEventArgs e)
    {
        if (e.Button == MouseButtons.Left) Probe.Inc("moves");
        base.OnMouseMove(e);
    }
    protected override void OnMouseUp(MouseEventArgs e)
    {
        if (e.Button == MouseButtons.Left) { Probe.S["up_at"] = new[] { e.X, e.Y }; Probe.Inc("ups"); }
        base.OnMouseUp(e);
    }
    protected override void OnMouseWheel(MouseEventArgs e) { Probe.Inc("wheels"); }
}

class Main_ : Form
{
    TextBox a = new TextBox(), b = new TextBox();
    Button button = new Button();
    CheckBox check = new CheckBox();
    ListBox list = new ListBox();
    Pad canvas = new Pad();
    Label src = new Label(), dst = new Label();
    Dictionary<string, Control> parts;
    bool offscreen;
    protected override bool ShowWithoutActivation { get { return offscreen; } }

    static void Put(Control c, int x, int y, int w, int h) { c.SetBounds(x, y, w, h); }

    Main_(bool off)
    {
        offscreen = off;
        Text = "BGPROBE winforms";
        StartPosition = FormStartPosition.Manual;
        Bounds = off ? new Rectangle(-4000, -4000, 720, 620) : new Rectangle(30, 10, 720, 620);
        a.Name = "a"; b.Name = "b";
        a.AccessibleName = "Field A"; b.AccessibleName = "Field B";
        button.Text = "Press"; check.Text = "Tick";
        button.Click += delegate { Probe.Inc("presses"); };
        for (int i = 0; i < 100; i++) list.Items.Add("Row " + i);
        canvas.BackColor = Color.FromArgb(255, Color.FromArgb(Probe.Rgb("c81e64")));
        var menu = new ContextMenuStrip();
        menu.Items.Add("Ctx item").Click += delegate { Probe.Inc("picks"); };
        menu.Opened += delegate { Probe.Inc("rclicks"); };
        canvas.ContextMenuStrip = menu;
        src.Text = "Drag me"; src.BackColor = Color.Khaki;
        dst.Text = "Drop here"; dst.BackColor = Color.LightBlue; dst.AllowDrop = true;
        src.MouseMove += delegate(object o, MouseEventArgs e)
        {
            if (e.Button != MouseButtons.Left) return;
            Probe.Inc("ole_starts");
            Probe.S["ole_result"] = src.DoDragDrop("payload", DragDropEffects.Copy).ToString();
            Probe.Inc("ole_ends");
        };
        dst.DragEnter += delegate(object o, DragEventArgs e) { e.Effect = DragDropEffects.Copy; };
        dst.DragDrop += delegate { Probe.Inc("drops"); };
        Put(a, 20, 20, 250, 26); Put(b, 20, 60, 250, 26);
        Put(button, 300, 20, 100, 30); Put(check, 300, 60, 100, 24);
        Put(list, 20, 100, 250, 150); Put(canvas, 300, 100, 300, 250);
        Put(src, 20, 270, 100, 40); Put(dst, 150, 270, 120, 40);
        Controls.AddRange(new Control[] { a, b, button, check, list, canvas, src, dst });
        parts = new Dictionary<string, Control> { { "a", a }, { "b", b }, { "button", button }, { "check", check },
            { "list", list }, { "canvas", canvas }, { "src", src }, { "dst", dst } };
        var t = new Timer { Interval = 10 };
        t.Tick += delegate { Tick_(menu); };
        Load += delegate { t.Start(); };
    }

    protected override bool ProcessCmdKey(ref Message msg, Keys keyData)
    {
        if (keyData == (Keys.Control | Keys.S)) { Probe.Inc("saves"); return true; }
        return base.ProcessCmdKey(ref msg, keyData);
    }

    void Tick_(ContextMenuStrip menu)
    {
        var c = Probe.Next();
        if (c != null)
        {
            if (c[0] == "reset") { a.Text = ""; b.Text = ""; list.TopIndex = 0; }
            else if (c[0] == "closemenu") menu.Close();
            else if (c[0] == "color") { canvas.BackColor = Color.FromArgb(255, Color.FromArgb(Probe.Rgb(c[1]))); Probe.S["color"] = c[1]; }
        }
        Probe.S["a"] = a.Text; Probe.S["b"] = b.Text; Probe.S["sel"] = a.SelectionLength;
        Probe.S["scroll"] = list.TopIndex; Probe.S["tick"] = check.Checked;
        Probe.S["hwnd"] = Handle.ToInt64();
        var r = new Dictionary<string, object>();
        foreach (var kv in parts)
        {
            var p = kv.Value.PointToScreen(Point.Empty);
            r[kv.Key] = new[] { p.X, p.Y, p.X + kv.Value.ClientSize.Width, p.Y + kv.Value.ClientSize.Height };
        }
        Probe.S["rects"] = r;
        Probe.Save();
    }

    [System.Runtime.InteropServices.DllImport("user32.dll")]
    static extern bool SetProcessDPIAware();

    [STAThread]
    static void Main(string[] args)
    {
        SetProcessDPIAware();
        Probe.Init(args[0]);
        Application.EnableVisualStyles();
        Application.Run(new Main_(args.Length > 1 && args[1] == "offscreen"));
    }
}
