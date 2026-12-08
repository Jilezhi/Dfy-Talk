; 大肥鱼 Talk · 轻量版安装脚本
; 用法：Inno Setup 6 编译本 .iss
; 特性：可自定义安装目录、开始菜单 + 桌面快捷方式、卸载器、注册开机自启选项

#define MyAppName "大肥鱼 Talk"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "大肥鱼"
#define MyAppExeName "大肥鱼 Talk.exe"

[Setup]
AppId={{D7F4B2E8-3A1C-4F5E-9B7D-6C2A8E4F1D3A}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\大肥鱼 Talk
DefaultGroupName={#MyAppName}
; 允许用户选安装位置
DirExistsWarning=auto
DisableProgramGroupPage=yes
; 默认允许改目录；不要 "只有当前用户" 限制（开机自启需要）
PrivilegesRequired=admin
OutputDir=..\输出
OutputBaseFilename=大肥鱼 Talk_轻量版_安装包
SetupIconFile=..\资源\大肥鱼 Talk.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; 关闭自动下载更新（本程序自身不带更新器，也无此功能）
ChangesAssociations=no
UninstallDisplayIcon={app}\资源\大肥鱼 Talk.ico

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: checkedonce
Name: "startmenu"; Description: "创建开始菜单快捷方式"; GroupDescription: "附加任务："; Flags: checkedonce
Name: "autostart"; Description: "开机自动启动（后台静默运行，托盘可打开面板）"; GroupDescription: "附加任务："; Flags: unchecked
Name: "doubaodraw"; Description: "启用豆包绘图（网页版生图，装完扫码登录一次）"; GroupDescription: "附加任务："; Flags: unchecked

[Files]
; 主程序（PyInstaller 单文件 exe）
Source: "..\dist\大肥鱼 Talk.exe"; DestDir: "{app}"; Flags: ignoreversion
; agent 目录（代码 + 三个模型，已排除个人数据与 NapCat）
Source: "build_full\agent\*"; DestDir: "{app}\agent"; Flags: ignoreversion recursesubdirs createallsubdirs
; 提示条 / 静默启动脚本
Source: "..\系统\提示条.ps1"; DestDir: "{app}\系统"; Flags: ignoreversion
Source: "..\系统\隐藏启动NapCat.vbs"; DestDir: "{app}\系统"; Flags: ignoreversion
Source: "..\资源\大肥鱼 Talk.ico"; DestDir: "{app}\资源"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\资源\大肥鱼 Talk.ico"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\资源\大肥鱼 Talk.ico"; Tasks: desktopicon

[Run]
; 安装完成后询问是否立即启动
Filename: "{app}\{#MyAppExeName}"; Description: "立即启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[Registry]
; 开机自启（勾选了 autostart 任务才写）
; 值名必须和程序里一致（main.py / app.py 用的是「大肥鱼 Talk·发行版」），
; 用 {#MyAppName} 会写成「大肥鱼 Talk」——面板那个开关就管不到它，关不掉。
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "大肥鱼 Talk·发行版"; ValueData: """{app}\{#MyAppExeName}"" --tray"; Flags: uninsdeletevalue; Tasks: autostart

[UninstallDelete]
; 卸载时清理运行时生成的数据目录（用户数据、日志）
Type: filesandordirs; Name: "{app}\agent\data"
Type: filesandordirs; Name: "{app}\agent\memory\notes"
Type: filesandordirs; Name: "{app}\agent\__pycache__"


[Code]
; 把「豆包绘图」这个选择写进 agent\data\state\install.json，
; 程序读到 false 就把绘图入口整块藏起来（代码不删，以后重装可再打开）。
procedure CurStepChanged(CurStep: TSetupStep);
var
  D, Flag: String;
begin
  if CurStep = ssPostInstall then
  begin
    D := ExpandConstant('{app}\agent\data\state');
    ForceDirectories(D);
    if WizardIsTaskSelected('doubaodraw') then
      Flag := 'true'
    else
      Flag := 'false';
    SaveStringToFile(D + '\install.json', '{"doubao_draw": ' + Flag + '}', False);
  end;
end;
