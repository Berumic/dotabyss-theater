using System;
using System.IO;
using System.Diagnostics;
using System.Windows.Forms;
using Microsoft.Win32;

static class Launcher
{
    private static string FindOnPath(string exeName)
    {
        string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
        foreach (string raw in pathEnv.Split(';'))
        {
            string dir = raw.Trim().Trim('"');
            if (string.IsNullOrEmpty(dir)) continue;
            try
            {
                string full = Path.Combine(dir, exeName);
                if (File.Exists(full)) return full;
            }
            catch { }
        }
        return null;
    }

    private static string FindPython(string theaterDir)
    {
        // 1) Bundled portable Python runtime inside Theater\python\ (zero install needed)
        string bundled = Path.Combine(theaterDir, "python", "pythonw.exe");
        if (File.Exists(bundled)) return bundled;

        // 2) Standard per-user Python 3.12 installation
        string localPy = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            @"Programs\Python\Python312\pythonw.exe");
        if (File.Exists(localPy)) return localPy;

        // 3) Registry Python 3.12 InstallPath (HKCU / HKLM)
        string[] regKeys = new[]
        {
            @"HKEY_CURRENT_USER\Software\Python\PythonCore\3.12\InstallPath",
            @"HKEY_LOCAL_MACHINE\SOFTWARE\Python\PythonCore\3.12\InstallPath",
        };
        foreach (string rk in regKeys)
        {
            try
            {
                string val = Registry.GetValue(rk, "WindowedExecutablePath", null) as string;
                if (!string.IsNullOrEmpty(val) && File.Exists(val)) return val;
                string ip = Registry.GetValue(rk, "", null) as string;
                if (!string.IsNullOrEmpty(ip))
                {
                    string cand = Path.Combine(ip, "pythonw.exe");
                    if (File.Exists(cand)) return cand;
                }
            }
            catch { }
        }

        // 4) Fallback to pythonw.exe / pyw.exe on PATH or Windows dir
        string onPath = FindOnPath("pythonw.exe");
        if (!string.IsNullOrEmpty(onPath)) return onPath;

        string winPyw = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "pyw.exe");
        if (File.Exists(winPyw)) return winPyw;

        return FindOnPath("pyw.exe");
    }

    [STAThread]
    static void Main()
    {
        string baseDir = AppDomain.CurrentDomain.BaseDirectory;
        string dir = Path.Combine(baseDir, "Theater");
        string script = Path.Combine(dir, "main.pyw");
        if (!File.Exists(script))
        {
            MessageBox.Show("请确认 Theater 文件夹与 深渊剧场.exe 在同一目录。", "深渊剧场");
            return;
        }

        string py = FindPython(dir);
        if (string.IsNullOrEmpty(py) || !File.Exists(py))
        {
            MessageBox.Show("未找到可用的 Python 运行环境（Theater\\python\\pythonw.exe 或本机 Python 3.12 x64）。", "深渊剧场");
            return;
        }

        string args = Path.GetFileName(py).Equals("pyw.exe", StringComparison.OrdinalIgnoreCase)
            ? "-3.12 -X utf8 -E -s -B \"" + script + "\""
            : "-X utf8 -E -s -B \"" + script + "\"";

        try
        {
            Process.Start(new ProcessStartInfo(py, args)
            {
                WorkingDirectory = dir,
                UseShellExecute = false
            });
        }
        catch (Exception ex)
        {
            MessageBox.Show("启动失败：" + ex.Message, "深渊剧场");
        }
    }
}
