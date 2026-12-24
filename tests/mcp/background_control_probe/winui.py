"""Builds an unpackaged, self-contained WinUI 3 target with the .NET SDK."""

from __future__ import annotations

import subprocess
from pathlib import Path

PROJECT = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>WinExe</OutputType>
    <TargetFramework>net8.0-windows10.0.19041.0</TargetFramework>
    <Platforms>x64</Platforms>
    <RuntimeIdentifier>win-x64</RuntimeIdentifier>
    <UseWinUI>true</UseWinUI>
    <WindowsPackageType>None</WindowsPackageType>
    <WindowsAppSDKSelfContained>true</WindowsAppSDKSelfContained>
    <SelfContained>true</SelfContained>
    <Nullable>disable</Nullable>
    <EnableMsixTooling>true</EnableMsixTooling>
    <RootNamespace>BgProbe</RootNamespace>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Microsoft.WindowsAppSDK" Version="1.6.250205002" />
    <PackageReference Include="Microsoft.Windows.SDK.BuildTools" Version="10.0.26100.1742" />
  </ItemGroup>
</Project>
"""

APP_XAML = """<Application x:Class="BgProbe.App"
  xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
  xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml">
  <Application.Resources><ResourceDictionary><ResourceDictionary.MergedDictionaries>
    <XamlControlsResources xmlns="using:Microsoft.UI.Xaml.Controls" />
  </ResourceDictionary.MergedDictionaries></ResourceDictionary></Application.Resources>
</Application>
"""

WINDOW_XAML = """<Window x:Class="BgProbe.MainWindow"
  xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
  xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml" Title="BGPROBE winui">
  <Canvas x:Name="root" Background="White" RequestedTheme="Light">
    <TextBox x:Name="a" Canvas.Left="20" Canvas.Top="15" Width="250" AutomationProperties.Name="Field A" />
    <TextBox x:Name="b" Canvas.Left="20" Canvas.Top="55" Width="250" AutomationProperties.Name="Field B" />
    <Button x:Name="button" Canvas.Left="300" Canvas.Top="15" Width="100" Content="Press" />
    <CheckBox x:Name="check" Canvas.Left="300" Canvas.Top="55" Content="Tick" />
    <ListView x:Name="list" Canvas.Left="20" Canvas.Top="100" Width="250" Height="150" />
    <Border x:Name="canvas" Canvas.Left="300" Canvas.Top="100" Width="300" Height="250" />
  </Canvas>
</Window>
"""

CODE = r"""
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text.Json;
using Microsoft.UI.Input;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;

namespace BgProbe;

public partial class App : Application
{
    Window window;
    public App() { InitializeComponent(); }
    protected override void OnLaunched(LaunchActivatedEventArgs args)
    { window = new MainWindow(Environment.GetCommandLineArgs()[1]); window.Activate(); }
}

public sealed partial class MainWindow : Window
{
    [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr h, ref System.Drawing.Point p);
    readonly Dictionary<string, object> S = new();
    readonly string dir;
    string last = "";
    int ack;
    ScrollViewer view;
    readonly IntPtr hwnd;

    public MainWindow(string d)
    {
        dir = d;
        InitializeComponent();
        hwnd = WinRT.Interop.WindowNative.GetWindowHandle(this);
        AppWindow.MoveAndResize(new Windows.Graphics.RectInt32(30, 10, 720, 620));
        foreach (var k in new[] { "presses", "saves", "downs", "ups", "moves", "wheels", "rclicks", "picks" }) S[k] = 0;
        S["color"] = "c81e64";
        for (int i = 0; i < 100; i++) list.Items.Add("Row " + i);
        canvas.Background = Hex("c81e64");
        button.Click += (_, _) => Inc("presses");
        var item = new MenuFlyoutItem { Text = "Ctx item" };
        item.Click += (_, _) => Inc("picks");
        var menu = new MenuFlyout();
        menu.Items.Add(item);
        menu.Opened += (_, _) => Inc("rclicks");
        canvas.ContextFlyout = menu;
        canvas.PointerPressed += (_, e) => {
            var p = e.GetCurrentPoint(canvas);
            if (!p.Properties.IsLeftButtonPressed) return;
            canvas.CapturePointer(e.Pointer); S["down_at"] = new[] { (int)p.Position.X, (int)p.Position.Y }; Inc("downs"); };
        canvas.PointerMoved += (_, e) => { if (e.GetCurrentPoint(canvas).Properties.IsLeftButtonPressed) Inc("moves"); };
        canvas.PointerReleased += (_, e) => {
            var p = e.GetCurrentPoint(canvas);
            if (p.Properties.PointerUpdateKind != PointerUpdateKind.LeftButtonReleased) return;
            S["up_at"] = new[] { (int)p.Position.X, (int)p.Position.Y }; Inc("ups"); };
        canvas.PointerWheelChanged += (_, _) => Inc("wheels");
        var ks = new KeyboardAccelerator { Key = Windows.System.VirtualKey.S, Modifiers = Windows.System.VirtualKeyModifiers.Control };
        ks.Invoked += (_, e) => { e.Handled = true; Inc("saves"); };
        root.KeyboardAccelerators.Add(ks);
        root.Loaded += (_, _) => {
            a.Focus(FocusState.Programmatic);
            var t = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(10) };
            t.Tick += (_, _) => Tick(menu);
            t.Start(); };
    }

    static SolidColorBrush Hex(string c)
    {
        int v = Convert.ToInt32(c, 16);
        return new SolidColorBrush(Windows.UI.Color.FromArgb(255, (byte)(v >> 16), (byte)(v >> 8), (byte)v));
    }

    void Inc(string k) { S[k] = (int)S[k] + 1; Save(); }

    void Save()
    {
        S["ack"] = ack;
        var j = JsonSerializer.Serialize(S);
        if (j == last) return;
        try { File.WriteAllText(Path.Combine(dir, "state.json"), j); last = j; } catch (IOException) { }
    }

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

    void Tick(MenuFlyout menu)
    {
        view ??= Viewer(list);
        try
        {
            var t = File.ReadAllText(Path.Combine(dir, "cmd.txt")).Split('|');
            int n = int.Parse(t[0]);
            if (n > ack)
            {
                ack = n;
                if (t[1] == "reset") { a.Text = ""; b.Text = ""; view?.ChangeView(null, 0, null, true); }
                else if (t[1] == "closemenu") menu.Hide();
                else if (t[1] == "color") { canvas.Background = Hex(t[2]); S["color"] = t[2]; }
            }
        }
        catch (Exception) { }
        S["a"] = a.Text; S["b"] = b.Text; S["sel"] = a.SelectionLength;
        S["scroll"] = view == null ? 0 : (int)view.VerticalOffset; S["tick"] = check.IsChecked == true;
        S["hwnd"] = hwnd.ToInt64();
        var o = new System.Drawing.Point(0, 0);
        ClientToScreen(hwnd, ref o);
        double s = root.XamlRoot.RasterizationScale;
        S["rects"] = new Dictionary<string, FrameworkElement> { ["a"] = a, ["b"] = b, ["button"] = button,
            ["check"] = check, ["list"] = list, ["canvas"] = canvas }.ToDictionary(kv => kv.Key, kv => {
                var p = kv.Value.TransformToVisual(null).TransformPoint(new Windows.Foundation.Point(0, 0));
                return new[] { o.X + (int)(p.X * s), o.Y + (int)(p.Y * s), o.X + (int)((p.X + kv.Value.ActualWidth) * s),
                               o.Y + (int)((p.Y + kv.Value.ActualHeight) * s) }; });
        Save();
    }
}
"""


def build(work: Path) -> Path:
    src = work / "winui"
    src.mkdir()
    for name, body in (("BgProbe.csproj", PROJECT), ("App.xaml", APP_XAML),
                       ("MainWindow.xaml", WINDOW_XAML), ("Code.cs", CODE)):
        (src / name).write_text(body, encoding="utf-8")
    r = subprocess.run(["dotnet", "build", "-c", "Release", "-p:Platform=x64", "-v", "m"], cwd=src,
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    exes = list(src.glob("bin/**/BgProbe.exe"))
    if r.returncode or not exes:
        raise RuntimeError("WinUI build failed: " + (r.stdout + r.stderr)[-2500:])
    return exes[0]
