// State file and command channel shared by the WinForms and WPF targets
// (C# 5, built with the csc.exe that ships with Windows).
using System;
using System.Collections.Generic;
using System.IO;
using System.Web.Script.Serialization;

static class Probe
{
    static string dir, last = "";
    static int ack;
    public static readonly Dictionary<string, object> S = new Dictionary<string, object>();

    public static void Init(string d)
    {
        dir = d;
        foreach (var k in new[] { "presses", "saves", "downs", "ups", "moves", "wheels", "rclicks", "picks",
                                  "ole_starts", "ole_ends", "drops" })
            S[k] = 0;
        S["color"] = "c81e64";
    }

    public static void Inc(string k) { S[k] = (int)S[k] + 1; Save(); }

    public static void Save()
    {
        S["ack"] = ack;
        var j = new JavaScriptSerializer().Serialize(S);
        if (j == last) return;
        try { File.WriteAllText(Path.Combine(dir, "state.json"), j); last = j; }
        catch (IOException) { }
    }

    public static string[] Next()
    {
        try
        {
            var t = File.ReadAllText(Path.Combine(dir, "cmd.txt")).Split('|');
            int n = int.Parse(t[0]);
            if (n <= ack) return null;
            ack = n;
            return new[] { t[1], t[2] };
        }
        catch (Exception) { return null; }
    }

    public static int Rgb(string c) { return Convert.ToInt32(c, 16); }
}
