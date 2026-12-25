// Disposable runner target. Publish control state, not automation return codes.
using System;
using System.Drawing;
using System.Runtime.InteropServices;
using F = System.Windows.Forms;
using W = System.Windows;
using C = System.Windows.Controls;

class BackgroundWindow {
    [DllImport("user32.dll")] static extern void keybd_event(byte key, byte scan, uint flags, UIntPtr extra);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern IntPtr CreateWindowEx(int style, string cls, string title, uint flags,
        int x, int y, int width, int height, IntPtr parent, IntPtr id, IntPtr inst, IntPtr data);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern int SendMessage(IntPtr h, int m, int w, string text);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern int GetWindowText(IntPtr h, System.Text.StringBuilder value, int size);

    // Fixture-local events only. Share the performance counter clock with
    // the runner and flush outside the message handlers.
    static string output;
    static System.Text.StringBuilder log=new System.Text.StringBuilder();
    static void Mark(string name) {
        if (output!=null) log.AppendLine((System.Diagnostics.Stopwatch.GetTimestamp()*1000000.0 /
            System.Diagnostics.Stopwatch.Frequency).ToString("F0")+" "+name);
    }
    static void Flush() {
        if (output!=null && log.Length>0) {
            System.IO.File.AppendAllText(output,log.ToString()); log.Clear();
        }
    }
    sealed class Watch : F.NativeWindow {
        public Watch(IntPtr handle) { AssignHandle(handle); }
        protected override void WndProc(ref F.Message msg) {
            switch(msg.Msg) {
                case 7: Mark("focus"); break;
                case 8: Mark("blur"); break;
                case 0x201: Mark("down"); break;
                case 0x202: Mark("up"); break;
                case 0x100: Mark("edit:"+(F.Keys)msg.WParam.ToInt32()); break;
                case 0x102: Mark("text:"+(char)msg.WParam.ToInt32()); break;
            }
            base.WndProc(ref msg);
        }
    }
    // DLGTEMPLATE for a custom modal #32770. Reject Apply so the test can
    // distinguish one command from a duplicate, with the window still open.
    delegate IntPtr DialogProc(IntPtr hwnd,uint msg,IntPtr wp,IntPtr lp);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern IntPtr DialogBoxIndirectParamW(IntPtr module,ushort[] template,IntPtr owner,DialogProc proc,IntPtr data);
    [DllImport("user32.dll")] static extern bool EndDialog(IntPtr hwnd,IntPtr result);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern bool SetWindowText(IntPtr hwnd,string text);
    static void ValidationDialog(IntPtr owner) {
        int count=0;
        IntPtr apply=IntPtr.Zero, label=IntPtr.Zero;
        // WS_POPUP | WS_CAPTION | WS_SYSMENU | DS_MODALFRAME, no resources.
        ushort[] template={0x80,0x80c8, 0,0, 0, 40,40,170,80, 0,0,0};
        DialogBoxIndirectParamW(IntPtr.Zero,template,owner,delegate(IntPtr h,uint msg,IntPtr wp,IntPtr lp) {
            if (msg==0x110) { // WM_INITDIALOG
                SetWindowText(h,"Validation");
                label=CreateWindowEx(0,"Static","",0x50000000,10,10,200,25,h,(IntPtr)55,IntPtr.Zero,IntPtr.Zero);
                apply=CreateWindowEx(0,"Button","Apply",0x50010001,10,50,80,30,h,(IntPtr)42,IntPtr.Zero,IntPtr.Zero);
                CreateWindowEx(0,"Button","Cancel",0x50010000,110,50,80,30,h,(IntPtr)2,IntPtr.Zero,IntPtr.Zero);
                return (IntPtr)1;
            }
            if (msg!=0x111) return IntPtr.Zero;
            if (wp==(IntPtr)42 && lp==apply) {
                outcome=":validation:"+(++count);
                SetWindowText(label,"Enter a name first");
                return (IntPtr)1;
            }
            if (wp==(IntPtr)2) {
                EndDialog(h,IntPtr.Zero);
                return (IntPtr)1;
            }
            return IntPtr.Zero;
        },IntPtr.Zero);
    }
    sealed class Shortcuts : F.IMessageFilter {
        public F.Form Owner;
        private F.Form palette;
        public bool PreFilterMessage(ref F.Message msg) {
            if (msg.Msg!=0x100) return false;
            if (msg.WParam.ToInt32()==(int)F.Keys.F7) {
                palette=new F.Form { Text="Find", Width=180, Height=90, Location=new Point(340,180),
                    StartPosition=F.FormStartPosition.Manual, ShowInTaskbar=false };
                palette.Show(Owner);
                return true;
            }
            if (msg.WParam.ToInt32()==(int)F.Keys.F6) {
                palette.Close(); outcome=":closed"; return true;
            }
            if (msg.WParam.ToInt32()==(int)F.Keys.F9) {
                ValidationDialog(Owner.Handle); return true;
            }
            if (msg.WParam.ToInt32()!=(int)F.Keys.F8) return false;
            outcome=":question";
            F.MessageBox.Show(Owner,"Answer","Question"); outcome=":answered";
            return true;
        }
    }
    static string outcome="";
    static string Report(bool check, string text, double scroll) {
        return "QuietTest:" + (check ? "Y" : "N") + ":" + text + ":" + (scroll > 0 ? "Y" : "N") + outcome;
    }
    [STAThread] static void Main(string[] args) {
        if (args.Length>1) output=args[1];
        if (args[0] == "wpf") {
            var root = new C.StackPanel();
            var check = new C.CheckBox { Content="Check", Height=40 };
            var edit = new C.TextBox { Height=40 };
            var scroll = new C.ScrollViewer { Height=180, Content=new C.TextBlock { Text="Scroll here", Height=2000 } };
            root.Children.Add(check); root.Children.Add(edit); root.Children.Add(scroll);
            var layout = new C.Grid();
            layout.Children.Add(root);
            var pad = new C.Canvas { Width=100,Height=100,Background=W.Media.Brushes.Blue,
                HorizontalAlignment=W.HorizontalAlignment.Left, VerticalAlignment=W.VerticalAlignment.Top,
                Margin=new W.Thickness(310,100,0,0) };
            layout.Children.Add(pad);
            var menu = new C.ContextMenu();
            var choice = new C.MenuItem { Header="Pick" };
            int picked=0;
            menu.Opened += delegate { Mark("menu-open"); };
            menu.Closed += delegate { Mark("menu-closed"); };
            choice.Click += delegate { Mark("picked"); outcome=":picked"+(++picked); };
            menu.Items.Add(choice); pad.ContextMenu=menu;
            double down=-1;
            pad.MouseLeftButtonDown += (s,e) => down=e.GetPosition(pad).X;
            pad.MouseLeftButtonUp += (s,e) => { if (down>=0 && e.GetPosition(pad).X-down>25) outcome=":dragged"; };
            var window = new W.Window { Top=100, Left=100, Width=450, Height=360, Content=layout };
            window.Activated += (s,e) => Mark("active");
            window.Deactivated += (s,e) => Mark("inactive");
            window.PreviewMouseDown += (s,e) => Mark("down");
            window.PreviewMouseUp += (s,e) => Mark("up");
            edit.GotKeyboardFocus += (s,e) => Mark("focus");
            edit.LostKeyboardFocus += (s,e) => Mark("blur");
            edit.PreviewTextInput += (s,e) => Mark("text:"+e.Text);
            window.PreviewKeyDown += (s,e) => {
                Mark((edit.IsKeyboardFocused ? "edit:" : "other:")+e.Key);
                if (e.Key==W.Input.Key.F8) {
                    W.MessageBox.Show(window,"Answer","Question"); outcome=":answered";
                }
            };
            var timer = new System.Windows.Threading.DispatcherTimer { Interval=TimeSpan.FromMilliseconds(20) };
            timer.Tick += delegate { window.Title=Report(check.IsChecked==true, edit.Text, scroll.VerticalOffset); Flush(); };
            timer.Start(); new W.Application().Run(window); return;
        }
        var form = new F.Form { Width=450, Height=360, Location=new Point(100,100),
                                StartPosition=F.FormStartPosition.Manual };
        var tick = new F.Timer { Interval=20 };
        if (args[0] == "cover") {
            form.Text="QuietCover";
            form.WindowState=F.FormWindowState.Maximized;
            form.KeyDown += (sender, ev) => {
                if (ev.KeyCode == F.Keys.F24) form.Text = "QuietCover:input";
                else form.Text = "Unexpected key";
            };
            tick.Tick += delegate {
                if (GetForegroundWindow() == form.Handle && form.Text == "QuietCover") {
                    keybd_event(0x87, 0, 0, UIntPtr.Zero);
                    keybd_event(0x87, 0, 2, UIntPtr.Zero);
                }
            };
        } else if (args[0] == "win32") {
            IntPtr c=CreateWindowEx(0,"Button","Check",0x50000003,10,10,240,40,form.Handle,(IntPtr)1,IntPtr.Zero,IntPtr.Zero);
            IntPtr e=CreateWindowEx(0,"Edit","",0x50800000,10,60,240,40,form.Handle,(IntPtr)2,IntPtr.Zero,IntPtr.Zero);
            IntPtr s=CreateWindowEx(0,"ListBox","",0x50200000,10,110,300,150,form.Handle,(IntPtr)3,IntPtr.Zero,IntPtr.Zero);
            var watch=new Watch(e);
            form.Activated += (sender,ev)=>Mark("active");
            form.Deactivate += (sender,ev)=>Mark("inactive");
            tick.Tick += delegate { Flush(); GC.KeepAlive(watch); };
            var ask=new F.Button { Text="Ask", Left=300, Top=12, Width=90, Height=36 };
            ask.Click += delegate {
                var result=F.MessageBox.Show(form,"Choose","Answer",F.MessageBoxButtons.YesNoCancel);
                outcome=":choice:"+result;
            };
            form.Controls.Add(ask);
            for (int i=0;i<100;i++) SendMessage(s,0x180,0,"Row "+i);
            tick.Tick += delegate {
                var t=new System.Text.StringBuilder(64); GetWindowText(e,t,64);
                form.Text=Report(SendMessage(c,0xf0,0,null)==1,t.ToString(),SendMessage(s,0x18e,0,null));
            };
        } else {
            var check=new F.CheckBox { Text="Check", Top=10, Height=40, Width=240 };
            var edit=new F.TextBox { Top=60, Width=240 };
            var list=new F.ListBox { Top=110, Height=150, Width=300 };
            for (int i=0;i<100;i++) list.Items.Add("Row "+i);
            form.Controls.AddRange(new F.Control[]{check,edit,list});
            tick.Tick += delegate { form.Text=Report(check.Checked,edit.Text,list.TopIndex); };
        }
        if (args[0]!="cover") {
            var surface=new F.Panel { Left=310,Top=100,Width=100,Height=100,BackColor=Color.Blue };
            var popup=new F.ContextMenuStrip();
            popup.Items.Add("Pick",null,delegate { outcome=":picked"; });
            surface.ContextMenuStrip=popup;
            int start=-1;
            surface.MouseDown += (s,ev) => start=ev.X;
            surface.MouseUp += (s,ev) => { if(start>=0 && ev.X-start>25) outcome=":dragged"; };
            form.Controls.Add(surface);
            F.Application.AddMessageFilter(new Shortcuts { Owner=form });
            var wheel=new F.Panel { Left=310,Top=210,Width=100,Height=70 };
            wheel.MouseWheel += (s,ev) => { if(ev.Delta<0) outcome=":wheeled"; };
            form.Controls.Add(wheel);
        }
        tick.Start(); F.Application.Run(form);
    }
}
