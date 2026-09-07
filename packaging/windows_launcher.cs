using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Windows.Forms;

internal static class Program
{
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool SetEnvironmentVariable(string name, string value);

    [STAThread]
    private static int Main()
    {
        string applicationDirectory = AppDomain.CurrentDomain.BaseDirectory;
        string applicationPath = Path.Combine(applicationDirectory, "视频下载工具.exe");

        if (!File.Exists(applicationPath))
        {
            MessageBox.Show(
                "应用程序文件不完整，请重新解压或重新安装后再试。",
                "视频下载工具",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error);
            return 1;
        }

        try
        {
            SetEnvironmentVariable("PYTHONHOME", null);
            SetEnvironmentVariable("PYTHONPATH", null);

            var startInfo = new ProcessStartInfo
            {
                FileName = applicationPath,
                WorkingDirectory = applicationDirectory,
                UseShellExecute = false,
                CreateNoWindow = true,
            };
            startInfo.EnvironmentVariables.Remove("PYTHONHOME");
            startInfo.EnvironmentVariables.Remove("PYTHONPATH");
            Process.Start(startInfo);
            return 0;
        }
        catch (Exception error)
        {
            MessageBox.Show(
                "无法启动应用程序：" + error.Message,
                "视频下载工具",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error);
            return 1;
        }
    }
}
