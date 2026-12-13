// magnetifier.exe: starts magnetifier's tray with the Python that comes with it.
//
//     magnetifier.exe              the tray (python\pythonw.exe windows\tray.pyw); a second start opens the page
//     magnetifier.exe --quit       stops a running tray in order and waits (the setup uses it)
//     magnetifier.exe --selftest   shows and removes the icon; the exit code says whether that worked
//
// Nothing else: everything the tray does is in windows\tray.pyw and windows\traycore.py.
// windows\build.py compiles this with the C# compiler of Windows' .NET Framework 4 (csc.exe),
// with the version in a second file it writes and the icon from windows\make_icons.py.
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using System.Windows.Forms;

static class Launcher
{
    static string Quote(string s)
    {
        // The rules CommandLineToArgvW reads arguments by: backslashes before a quote are doubled.
        if (s.Length > 0 && s.IndexOfAny(new[] { ' ', '\t', '"' }) < 0) return s;
        var sb = new StringBuilder("\"");
        int slashes = 0;
        foreach (char c in s)
        {
            if (c == '\\') { slashes++; continue; }
            if (c == '"') sb.Append('\\', slashes * 2 + 1);
            else sb.Append('\\', slashes);
            slashes = 0;
            sb.Append(c);
        }
        sb.Append('\\', slashes * 2);
        return sb.Append('"').ToString();
    }

    [STAThread]
    static int Main(string[] args)
    {
        string root = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        string pythonw = Path.Combine(root, "python", "pythonw.exe");
        string tray = Path.Combine(root, "windows", "tray.pyw");
        if (!File.Exists(pythonw) || !File.Exists(tray))
        {
            MessageBox.Show("magnetifier is not complete in " + root + ": " + (File.Exists(pythonw) ? tray : pythonw)
                            + " is missing. Run the setup again.", "magnetifier", MessageBoxButtons.OK,
                            MessageBoxIcon.Error);
            return 2;
        }
        var line = new StringBuilder(Quote(tray));
        bool wait = false;
        foreach (string a in args)
        {
            line.Append(' ').Append(Quote(a));
            if (a == "--quit" || a == "--selftest") wait = true;
        }
        var psi = new ProcessStartInfo(pythonw, line.ToString());
        psi.UseShellExecute = false;
        psi.WorkingDirectory = root;
        using (Process p = Process.Start(psi))
        {
            if (!wait) return 0;
            p.WaitForExit();
            return p.ExitCode;
        }
    }
}
