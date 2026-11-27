// 课程书架的启动程序（LectureAnalyzer.exe）：用随附的 Python 运行时启动桌面程序，然后自己退出。
// 由 build.ps1 用系统自带的 csc.exe 编译：csc /target:winexe /codepage:65001 /win32icon:app.ico launcher.cs
using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

static class Launcher
{
    [STAThread]
    static int Main()
    {
        string home = AppDomain.CurrentDomain.BaseDirectory;
        string python = Path.Combine(home, "runtime", "pythonw.exe");
        if (!File.Exists(python))
        {
            MessageBox.Show("找不到随附的 Python 运行时：\n" + python + "\n\n请重新安装课程书架。", "课程书架",
                            MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        // -E -s 屏蔽宿主 PYTHONPATH / PYTHONHOME 与用户 site-packages；-X utf8 在 -E 下稳定启用 UTF-8 模式
        ProcessStartInfo start = new ProcessStartInfo(python, "-E -s -X utf8 -m lecture_analyzer.desktop");
        start.WorkingDirectory = home;
        start.UseShellExecute = false;
        // 清理宿主 PYTHONPATH / PYTHONHOME，确保桌面进程及其拉起的后台 worker 子进程都不受宿主环境污染
        start.EnvironmentVariables.Remove("PYTHONPATH");
        start.EnvironmentVariables.Remove("PYTHONHOME");
        start.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";  // 同时传给后续拉起的子进程
        start.EnvironmentVariables["PYTHONUTF8"] = "1";
        Process.Start(start);
        return 0;
    }
}
