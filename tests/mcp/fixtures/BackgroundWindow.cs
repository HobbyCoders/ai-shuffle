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

    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern bool SetProp(IntPtr hwnd,string key,IntPtr value);
    static void Stamp(IntPtr h,string key) {
        SetProp(h,key,(IntPtr)System.Diagnostics.Stopwatch.GetTimestamp());
    }
    sealed class Stall : F.NativeWindow {
        public Stall(IntPtr handle) { AssignHandle(handle); }
        protected override void WndProc(ref F.Message msg) {
            if (msg.Msg==0x8123) {
                Stamp(Handle,"Stall");
                System.Threading.Thread.Sleep(msg.WParam.ToInt32());
                return;
            }
            base.WndProc(ref msg);
        }
    }
    sealed class Commands : F.NativeWindow {
        readonly IntPtr button;
        readonly Action clicked;
        public Commands(IntPtr parent,IntPtr button,Action clicked) {
            this.button=button; this.clicked=clicked; AssignHandle(parent);
        }
        protected override void WndProc(ref F.Message msg) {
            if (msg.Msg==0x111 && msg.LParam==button && (msg.WParam.ToInt32()>>16)==0) clicked();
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
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hwnd,int mode);
    static void ValidationDialog(IntPtr owner) {
        int count=0;
        IntPtr apply=IntPtr.Zero, label=IntPtr.Zero, custom=IntPtr.Zero;
        Commands pageCommands=null;
        // WS_POPUP | WS_CAPTION | WS_SYSMENU | DS_MODALFRAME, no resources.
        ushort[] template={0x80,0x80c8, 0,0, 0, 40,40,190,120, 0,0,0};
        DialogBoxIndirectParamW(IntPtr.Zero,template,owner,delegate(IntPtr h,uint msg,IntPtr wp,IntPtr lp) {
            if (msg==0x110) { // WM_INITDIALOG
                SetWindowText(h,"Validation");
                label=CreateWindowEx(0,"Static","",0x50000000,10,10,200,25,h,(IntPtr)55,IntPtr.Zero,IntPtr.Zero);
                apply=CreateWindowEx(0,"Button","Apply",0x50010001,10,50,80,30,h,(IntPtr)42,IntPtr.Zero,IntPtr.Zero);
                CreateWindowEx(0,"Button","Cancel",0x50010000,110,50,80,30,h,(IntPtr)2,IntPtr.Zero,IntPtr.Zero);
                custom=CreateWindowEx(0,"Button","Custom",0x5001000b,110,95,80,30,h,(IntPtr)43,IntPtr.Zero,IntPtr.Zero);
                IntPtr page=CreateWindowEx(0,"Static","",0x50000100,10,95,90,40,h,(IntPtr)60,IntPtr.Zero,IntPtr.Zero);
                IntPtr nested=CreateWindowEx(0,"Button","Nested",0x50010000,0,0,80,30,page,(IntPtr)42,IntPtr.Zero,IntPtr.Zero);
                pageCommands=new Commands(page,nested,delegate { outcome=":Nested"; });
                return (IntPtr)1;
            }
            if (msg!=0x111) return IntPtr.Zero;
            if (wp==(IntPtr)43 && lp==custom) { outcome=":Custom"; return (IntPtr)1; }
            if (wp==(IntPtr)42 && lp==apply) {
                outcome=":validation:"+(++count);
                SetWindowText(label,"Enter a name first");
                return (IntPtr)1;
            }
            if (wp==(IntPtr)2) {
                if (count==0) { // Cancel without Apply: simulate a slow modal teardown.
                    ShowWindow(h,0);
                    var close = new F.Timer { Interval=150 };
                    close.Tick += delegate { close.Dispose(); EndDialog(h,IntPtr.Zero); };
                    close.Start();
                    return (IntPtr)1;
                }
                EndDialog(h,IntPtr.Zero);
                return (IntPtr)1;
            }
            return IntPtr.Zero;
        },IntPtr.Zero);
        GC.KeepAlive(pageCommands);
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
        if (args[0] == "wpf") {
            var root = new C.StackPanel();
            var check = new C.CheckBox { Content="Check", Height=40 };
            var edit = new C.TextBox { Height=40 };
            var scroll = new C.ScrollViewer { Height=180, Content=new C.TextBlock { Text="Scroll here", Height=2000 } };
            root.Children.Add(check); root.Children.Add(edit); root.Children.Add(scroll);
            var probe=new C.Button { Content="Probe", Height=30 };
            probe.Click += delegate { edit.Text="probe"; };
            root.Children.Add(probe);
            var layout = new C.Grid();
            layout.Children.Add(root);
            var pad = new C.Canvas { Width=100,Height=100,Background=W.Media.Brushes.Blue,
                HorizontalAlignment=W.HorizontalAlignment.Left, VerticalAlignment=W.VerticalAlignment.Top,
                Margin=new W.Thickness(310,100,0,0) };
            layout.Children.Add(pad);
            var menu = new C.ContextMenu();
            var choice = new C.MenuItem { Header="Pick" };
            int picked=0;
            choice.Click += delegate { outcome=":picked"+(++picked); };
            menu.Items.Add(choice); pad.ContextMenu=menu;
            double down=-1;
            pad.MouseLeftButtonDown += (s,e) => down=e.GetPosition(pad).X;
            pad.MouseLeftButtonUp += (s,e) => { if (down>=0 && e.GetPosition(pad).X-down>25) outcome=":dragged"; };
            var window = new W.Window { Top=100, Left=100, Width=450, Height=360, Content=layout };
            window.PreviewKeyDown += (s,e) => {
                if (e.Key==W.Input.Key.F8) {
                    W.MessageBox.Show(window,"Answer","Question"); outcome=":answered";
                }
            };
            var timer = new System.Windows.Threading.DispatcherTimer { Interval=TimeSpan.FromMilliseconds(20) };
            timer.Tick += delegate { window.Title=Report(check.IsChecked==true, edit.Text, scroll.VerticalOffset); };
            timer.Start(); new W.Application().Run(window); return;
        }
        var form = new F.Form { Width=450, Height=360, Location=new Point(100,100),
                                StartPosition=F.FormStartPosition.Manual };
        var tick = new F.Timer { Interval=20 };
        if (args[0] == "cover") {
            form.Text="QuietCover";
            if (args.Length>1 && args[1]=="busy") {
                int n=0;
                // Busy *after* deactivation: no sleep in a synchronous
                // callback on the attached thread during activation.
                var busy = new F.Timer { Interval=10 };
                busy.Tick += delegate { busy.Stop(); System.Threading.Thread.Sleep(101); };
                form.Deactivate += delegate { if (++n%2==0) busy.Start(); };
            }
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
            IntPtr probe=CreateWindowEx(0,"Button","Probe",0x50000000,300,55,90,36,form.Handle,(IntPtr)4,IntPtr.Zero,IntPtr.Zero);
            var commands=new Commands(form.Handle,probe,delegate { SetWindowText(e,"probe"); });
            tick.Tick += delegate { GC.KeepAlive(commands); };
            var block=new F.Button { Text="Block", TabStop=false, Left=15, Top=270, Width=90, Height=36 };
            block.Click += delegate { System.Threading.Thread.Sleep(2000); outcome=":unblocked"; };
            form.Controls.Add(block);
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
            var probe=new F.Button { Text="Probe", Left=300, Top=55, Width=90, Height=36 };
            probe.Click += delegate { edit.Text="probe"; };
            form.Controls.AddRange(new F.Control[]{check,edit,list,probe});
            tick.Tick += delegate { form.Text=Report(check.Checked,edit.Text,list.TopIndex); };
        }
        if (args[0]!="cover") {
            var surface=new F.Panel { Left=310,Top=100,Width=100,Height=100,BackColor=Color.Blue };
            var popup=new F.ContextMenuStrip();
            popup.Items.Add("Pick",null,delegate { outcome=":picked"; });
            var stall=new Stall(form.Handle);
            var h=form.Handle;
            surface.MouseDown += (s,ev) => { if(ev.Button==F.MouseButtons.Right) Stamp(h,"Down"); };
            surface.MouseUp += (s,ev) => { if(ev.Button==F.MouseButtons.Right) Stamp(h,"Up"); };
            popup.Opening += delegate {
                Stamp(h,"Opening");
                if (args.Length>1 && args[1]!="0") System.Threading.Thread.Sleep(int.Parse(args[1]));
            };
            popup.Opened += delegate {
                SetProp(h,"Popup",popup.Handle);
                SetProp(h,"PopupFront",GetForegroundWindow());
                Stamp(h,"Opened");
            };
            popup.Closed += delegate { Stamp(h,"Closed"); };
            form.Disposed += delegate { GC.KeepAlive(stall); };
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
