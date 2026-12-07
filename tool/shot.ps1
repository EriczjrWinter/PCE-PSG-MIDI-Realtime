# tool/shot.ps1 —— 用 PrintWindow 抓指定标题的窗口（被遮挡也能抓）
#   pwsh -File tool/shot.ps1 -Title "PCE PSG HUD" -Out _hud.png
param(
    [string]$Title = "PCE PSG HUD",
    [string]$Out = "D:\music\PCEPSG-RT\_hud.png"
)
Add-Type @"
using System;
using System.Runtime.InteropServices;
using System.Text;
public class Shot {
  public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr lParam);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT r);
  [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr hWnd, IntPtr hdc, uint flags);
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
}
"@
Add-Type -AssemblyName System.Drawing

$script:found = [IntPtr]::Zero
$cb = [Shot+EnumWindowsProc]{
    param($h, $l)
    if ([Shot]::IsWindowVisible($h)) {
        $sb = New-Object System.Text.StringBuilder 260
        [Shot]::GetWindowText($h, $sb, 260) | Out-Null
        if ($sb.ToString() -like "*$Title*") { $script:found = $h; return $false }
    }
    return $true
}
[Shot]::EnumWindows($cb, [IntPtr]::Zero) | Out-Null
if ($script:found -eq [IntPtr]::Zero) { "window not found: $Title"; exit 1 }

$r = New-Object Shot+RECT
[Shot]::GetWindowRect($script:found, [ref]$r) | Out-Null
$w = $r.Right - $r.Left
$h = $r.Bottom - $r.Top
$bmp = New-Object System.Drawing.Bitmap $w, $h
$g = [System.Drawing.Graphics]::FromImage($bmp)
$hdc = $g.GetHdc()
$ok = [Shot]::PrintWindow($script:found, $hdc, 2)
$g.ReleaseHdc($hdc)
$g.Dispose()
$bmp.Save($Out, [System.Drawing.Imaging.ImageFormat]::Png)
$bmp.Dispose()
"PrintWindow=$ok  ${w}x${h} -> $Out"
