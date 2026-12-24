using System;
using System.Collections.Generic;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Threading;

class Pad : FrameworkElement
{
    public Brush Fill = Brushes.Crimson;
    protected override void OnRender(DrawingContext d) { d.DrawRectangle(Fill, null, new Rect(RenderSize)); }
    static int[] At(MouseEventArgs e, IInputElement el) { var p = e.GetPosition(el); return new[] { (int)p.X, (int)p.Y }; }
    protected override void OnMouseLeftButtonDown(MouseButtonEventArgs e)
    { Probe.S["down_at"] = At(e, this); Probe.Inc("downs"); CaptureMouse(); }
    protected override void OnMouseMove(MouseEventArgs e)
    { if (e.LeftButton == MouseButtonState.Pressed) Probe.Inc("moves"); }
    protected override void OnMouseLeftButtonUp(MouseButtonEventArgs e)
    { Probe.S["up_at"] = At(e, this); Probe.Inc("ups"); ReleaseMouseCapture(); }
    protected override void OnMouseWheel(MouseWheelEventArgs e) { Probe.Inc("wheels"); }
}

class App_ : Window
{
    TextBox a = new TextBox(), b = new TextBox();
    Button button = new Button { Content = "Press" };
    CheckBox check = new CheckBox { Content = "Tick" };
    ListBox list = new ListBox();
    Pad canvas = new Pad();
    Label src = new Label { Content = "Drag me", Background = Brushes.Khaki };
    Label dst = new Label { Content = "Drop here", Background = Brushes.LightBlue, AllowDrop = true };
    Dictionary<string, FrameworkElement> parts;

    static Brush Hex(string c)
    {
        int v = Probe.Rgb(c);
        return new SolidColorBrush(Color.FromRgb((byte)(v >> 16), (byte)(v >> 8), (byte)v));
    }

    App_(bool off)
    {
        Title = "BGPROBE wpf";
        WindowStartupLocation = WindowStartupLocation.Manual;
        Left = off ? -4000 : 30; Top = off ? -4000 : 10; Width = 720; Height = 620;
        ShowActivated = !off;
        var root = new Canvas { Background = Brushes.White };
        Content = root;
        System.Windows.Automation.AutomationProperties.SetName(a, "Field A");
        System.Windows.Automation.AutomationProperties.SetName(b, "Field B");
        button.Click += delegate { Probe.Inc("presses"); };
        for (int i = 0; i < 100; i++) list.Items.Add("Row " + i);
        canvas.Fill = Hex("c81e64");
        var menu = new ContextMenu();
        var item = new MenuItem { Header = "Ctx item" };
        item.Click += delegate { Probe.Inc("picks"); };
        menu.Items.Add(item);
        menu.Opened += delegate { Probe.Inc("rclicks"); };
        canvas.ContextMenu = menu;
        src.MouseMove += delegate(object o, MouseEventArgs e)
        {
            if (e.LeftButton != MouseButtonState.Pressed) return;
            Probe.Inc("ole_starts");
            Probe.S["ole_result"] = DragDrop.DoDragDrop(src, "payload", DragDropEffects.Copy).ToString();
            Probe.Inc("ole_ends");
        };
        dst.DragEnter += delegate(object o, DragEventArgs e) { e.Effects = DragDropEffects.Copy; e.Handled = true; };
        dst.Drop += delegate { Probe.Inc("drops"); };
        Put(root, a, 20, 20, 250, 26); Put(root, b, 20, 60, 250, 26);
        Put(root, button, 300, 20, 100, 30); Put(root, check, 300, 60, 100, 24);
        Put(root, list, 20, 100, 250, 150); Put(root, canvas, 300, 100, 300, 250);
        Put(root, src, 20, 270, 100, 40); Put(root, dst, 150, 270, 120, 40);
        parts = new Dictionary<string, FrameworkElement> { { "a", a }, { "b", b }, { "button", button },
            { "check", check }, { "list", list }, { "canvas", canvas }, { "src", src }, { "dst", dst } };
        var save = new RoutedCommand();
        CommandBindings.Add(new CommandBinding(save, delegate { Probe.Inc("saves"); }));
        InputBindings.Add(new KeyBinding(save, Key.S, ModifierKeys.Control));
        var t = new DispatcherTimer(DispatcherPriority.Normal) { Interval = TimeSpan.FromMilliseconds(10) };
        t.Tick += delegate { Tick_(menu); };
        Loaded += delegate { if (!off) a.Focus(); t.Start(); };
    }

    static void Put(Canvas root, FrameworkElement e, int x, int y, int w, int h)
    { Canvas.SetLeft(e, x); Canvas.SetTop(e, y); e.Width = w; e.Height = h; root.Children.Add(e); }

    static ScrollViewer Viewer(DependencyObject d)
    {
        for (int i = 0; i < VisualTreeHelper.GetChildrenCount(d); i++)
        {
            var c = VisualTreeHelper.GetChild(d, i);
            var v = c as ScrollViewer ?? Viewer(c);
            if (v != null) return v;
        }
        return null;
    }

    void Tick_(ContextMenu menu)
    {
        var c = Probe.Next();
        var view = Viewer(list);
        if (c != null)
        {
            if (c[0] == "reset") { a.Text = ""; b.Text = ""; if (view != null) view.ScrollToTop(); }
            else if (c[0] == "closemenu") menu.IsOpen = false;
            else if (c[0] == "color") { canvas.Fill = Hex(c[1]); canvas.InvalidateVisual(); Probe.S["color"] = c[1]; }
        }
        Probe.S["a"] = a.Text; Probe.S["b"] = b.Text; Probe.S["sel"] = a.SelectionLength;
        Probe.S["scroll"] = view == null ? 0 : (int)view.VerticalOffset;
        Probe.S["tick"] = check.IsChecked == true;
        Probe.S["hwnd"] = new WindowInteropHelper(this).Handle.ToInt64();
        Probe.S["kbfocus"] = Keyboard.FocusedElement == null ? "none" : Keyboard.FocusedElement == a ? "a" : "other";
        var r = new Dictionary<string, object>();
        foreach (var kv in parts)
        {
            var p = kv.Value.PointToScreen(new Point(0, 0));
            var q = kv.Value.PointToScreen(new Point(kv.Value.ActualWidth, kv.Value.ActualHeight));
            r[kv.Key] = new[] { (int)p.X, (int)p.Y, (int)q.X, (int)q.Y };
        }
        Probe.S["rects"] = r;
        Probe.Save();
    }

    [STAThread]
    static void Main(string[] args)
    {
        Probe.Init(args[0]);
        new Application().Run(new App_(args.Length > 1 && args[1] == "offscreen"));
    }
}
