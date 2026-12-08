# 大肥鱼 Talk · 上线提示条（独立进程）
#
# 由外壳 main.py 以「无窗口」方式拉起，靠环境变量传参：
#   DFY_TOAST_TEXT / DFY_TOAST_SUB   主文案、小字
#   DFY_TOAST_LIFE   0=常驻（等外壳写 toast.stop）  >0=到点自己淡出
#   DFY_TOAST_STOP   停止标记文件路径
#   DFY_TOAST_ICON   用来找同目录的大肥鱼 Talk.ico
#   DFY_TOAST_LOG    日志文件
#
# 内容与旧版启动脚本里的 #TOAST# 段完全一致（WPF 原生抗锯齿圆角 + DPI 原生文字）。

# 独立的小提示条进程（WPF）：蓝底圆角矩形（CornerRadius 固定 16），圆角是原生
# 抗锯齿，文字按 DPI 原生渲染。以前用 CornerRadius=框高 做「胶囊」，两头是尖的
# 半圆，看着像尖角，所以改成普通圆角矩形。
#   DFY_TOAST_LIFE = 0  -> 常驻，直到主脚本写出 toast.stop
#   DFY_TOAST_LIFE > 0  -> 到点自己淡出
$ErrorActionPreference = 'Stop'

$script:tText = [string]$env:DFY_TOAST_TEXT
$script:tSub  = [string]$env:DFY_TOAST_SUB
$script:tLife = 0
try { if ($env:DFY_TOAST_LIFE) { $script:tLife = [int]$env:DFY_TOAST_LIFE } } catch { }
$script:tStop = [string]$env:DFY_TOAST_STOP
$script:tIcon = [string]$env:DFY_TOAST_ICON
$script:tLog  = [string]$env:DFY_TOAST_LOG
if (-not $script:tText) { exit 0 }

function Write-ToastLog([string]$m) {
  if (-not $script:tLog) { return }
  try { Add-Content -LiteralPath $script:tLog -Value ((Get-Date -Format 'HH:mm:ss') + ' ' + $m) -Encoding UTF8 } catch { }
}
# 隐藏进程，出错没人看得见 —— 一律落日志
trap {
  Write-ToastLog ('[错误] ' + $_.Exception.Message)
  break
}

Write-ToastLog ('显示「' + $script:tText + '」 life=' + $script:tLife)

# 进程级 DPI 感知：不设的话 150% 缩放下整个窗口被系统拉伸，字会发虚
try {
  Add-Type -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
'@ -Name Dpi -Namespace DFYToast
  [void][DFYToast.Dpi]::SetProcessDPIAware()
} catch { }

Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase

function XEsc([string]$s) {
  if ([string]::IsNullOrEmpty($s)) { return '' }
  return ($s -replace '&', '&amp;' -replace '<', '&lt;' -replace '>', '&gt;' -replace '"', '&quot;')
}

$xaml = @"
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        WindowStyle="None" AllowsTransparency="True" Background="Transparent"
        Topmost="True" ShowInTaskbar="False" ResizeMode="NoResize"
        SizeToContent="WidthAndHeight" WindowStartupLocation="Manual"
        Focusable="False" ShowActivated="False">
  <Border CornerRadius="16" Background="#006CDC" Padding="18,11">
    <StackPanel Orientation="Horizontal">
      <Image x:Name="ico" Width="30" Height="30" VerticalAlignment="Center"
             RenderOptions.BitmapScalingMode="HighQuality"/>
      <StackPanel Margin="12,0,2,0" VerticalAlignment="Center">
        <TextBlock x:Name="t1" Foreground="#FFFFFF" FontFamily="Microsoft YaHei UI"
                   FontSize="14" FontWeight="Bold" TextOptions.TextFormattingMode="Ideal"/>
        <TextBlock x:Name="t2" Foreground="#D8E9FF" FontFamily="Microsoft YaHei UI"
                   FontSize="10.5" Margin="0,2,0,0" TextOptions.TextFormattingMode="Ideal"/>
      </StackPanel>
    </StackPanel>
  </Border>
</Window>
"@

$script:w = [System.Windows.Markup.XamlReader]::Parse($xaml)
$script:w.FindName('t1').Text = $script:tText
$script:w.FindName('t2').Text = $script:tSub

# 图标：优先从同目录的 .ico 里直接抠出一帧。
# 注意：这个 .ico 的每一帧都是 PNG 压缩（Vista 之后的格式），GDI+ 的
# System.Drawing.Icon 解不了 —— 会画出一块彩色噪点。所以自己读 ICO 目录表，
# 把需要的尺寸的 PNG 字节原样倒出来，交给 WIC 解，颜色和抗锯齿都是原生的。
function Save-IcoFrame([string]$icoPath, [int]$want, [string]$outPng) {
  $fs = [System.IO.File]::OpenRead($icoPath)
  try {
    $br = New-Object System.IO.BinaryReader($fs)
    [void]$br.ReadUInt16(); [void]$br.ReadUInt16()
    $n = $br.ReadUInt16()
    $pickOff = 0; $pickSize = 0; $pickW = 0; $bestDelta = [int]::MaxValue
    for ($i = 0; $i -lt $n; $i++) {
      $bw = [int]$br.ReadByte(); [void]$br.ReadByte(); [void]$br.ReadByte(); [void]$br.ReadByte()
      [void]$br.ReadUInt16(); [void]$br.ReadUInt16()
      $sz  = [int]$br.ReadUInt32()
      $off = [int]$br.ReadUInt32()
      if ($bw -eq 0) { $bw = 256 }
      $delta = [Math]::Abs($bw - $want)
      if ($delta -lt $bestDelta) { $bestDelta = $delta; $pickOff = $off; $pickSize = $sz; $pickW = $bw }
    }
    if ($pickSize -le 0) { return $false }
    [void]$fs.Seek($pickOff, 'Begin')
    $buf = New-Object byte[] $pickSize
    $read = $fs.Read($buf, 0, $pickSize)
    if ($read -ne $pickSize) { return $false }
    [System.IO.File]::WriteAllBytes($outPng, $buf)
    return $true
  } finally {
    $fs.Close(); $fs.Dispose()
  }
}

$script:tmpPng = Join-Path $env:TEMP ('dfy_toast_' + $PID + '.png')
$script:icoOk = $false
try {
  $icoFile = Join-Path (Split-Path -Parent $script:tIcon) '大肥鱼 Talk.ico'
  if (Test-Path -LiteralPath $icoFile) {
    $script:icoOk = Save-IcoFrame $icoFile 128 $script:tmpPng
  }
} catch {
  Write-ToastLog ('读 ico 失败：' + $_.Exception.Message)
}
if (-not $script:icoOk) {
  # 退路：从 exe 抠图标（ExtractAssociatedIcon 走 shell，PNG 帧也能解）
  try {
    Add-Type -AssemblyName System.Drawing
    $ico = [System.Drawing.Icon]::ExtractAssociatedIcon($script:tIcon)
    if ($null -ne $ico) {
      $bmp = $ico.ToBitmap()
      $bmp.Save($script:tmpPng, [System.Drawing.Imaging.ImageFormat]::Png)
      $bmp.Dispose(); $ico.Dispose()
      $script:icoOk = $true
    }
  } catch {
    Write-ToastLog ('备用图标失败：' + $_.Exception.Message)
  }
}
if ($script:icoOk) {
  try {
    $bi = New-Object System.Windows.Media.Imaging.BitmapImage
    $bi.BeginInit()
    $bi.UriSource = New-Object System.Uri($script:tmpPng)
    $bi.CacheOption = [System.Windows.Media.Imaging.BitmapCacheOption]::OnLoad
    $bi.EndInit()
    $script:w.FindName('ico').Source = $bi
  } catch {
    Write-ToastLog ('图标加载失败：' + $_.Exception.Message)
  }
}

$script:w.Opacity = 0
$script:w.Show()
$script:w.UpdateLayout()

$wa = [System.Windows.SystemParameters]::WorkArea
$script:w.Left = $wa.Left + ($wa.Width - $script:w.ActualWidth) / 2
$script:w.Top  = $wa.Top + ($wa.Height * 0.88)
Write-ToastLog ('窗已显示 ' + [int]$script:w.ActualWidth + 'x' + [int]$script:w.ActualHeight + ' @' + [int]$script:w.Left + ',' + [int]$script:w.Top)

# WPF 窗口必须有消息泵才会渲染，用 DispatcherFrame 跑自己的循环
$script:done    = $false
$script:closing = $false
$script:fadeFrom = 0
$script:sw = [System.Diagnostics.Stopwatch]::StartNew()

$script:tick = New-Object System.Windows.Threading.DispatcherTimer
$script:tick.Interval = [TimeSpan]::FromMilliseconds(30)
$script:tick.Add_Tick({
  $ms = $script:sw.ElapsedMilliseconds
  if (-not $script:closing) {
    if ($ms -lt 260) { $script:w.Opacity = $ms / 260.0 } else { $script:w.Opacity = 1.0 }
    $byTime = ($script:tLife -gt 0 -and $ms -gt ($script:tLife - 520))
    $bySignal = $false
    if ($script:tStop) { try { $bySignal = Test-Path -LiteralPath $script:tStop } catch { } }
    if ($byTime -or $bySignal) {
      Write-ToastLog ('收到停止信号（byTime=' + $byTime + ' bySignal=' + $bySignal + '）')
      $script:closing = $true
      $script:fadeFrom = $ms
    }
  } else {
    $k = 1.0 - (($ms - $script:fadeFrom) / 380.0)
    if ($k -le 0.02) {
      $script:tick.Stop()
      $script:done = $true
      return
    }
    $script:w.Opacity = $k
  }
})
$script:tick.Start()

$script:frame = New-Object System.Windows.Threading.DispatcherFrame
$script:guard = New-Object System.Windows.Threading.DispatcherTimer
$script:guard.Interval = [TimeSpan]::FromMilliseconds(50)
$script:guard.Add_Tick({
  if ($script:done) { $script:guard.Stop(); $script:frame.Continue = $false }
})
$script:guard.Start()

[System.Windows.Threading.Dispatcher]::PushFrame($script:frame)

Write-ToastLog ('收起「' + $script:tText + '」')
try { $script:w.Close() } catch { }
try { if ($script:tmpPng) { Remove-Item -LiteralPath $script:tmpPng -Force -ErrorAction SilentlyContinue } } catch { }
