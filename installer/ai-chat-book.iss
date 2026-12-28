; Recto —— Inno Setup 安装脚本（per-user，不需要管理员）
;
; 为什么 PrivilegesRequired=lowest
; --------------------------------
; 装到 {localappdata}\Programs 下，用户双击安装即可，不弹 UAC。这对
; "从网上下一个小工具试试"的场景很关键：要求管理员会直接劝退一半人。
;
; 为什么没有指向 %APPDATA% 的 [UninstallDelete]
; -------------------------------------------
; 用户的书、标注、设置都在 %APPDATA%\ai-chat-book。卸载时删掉它们
; 是**数据事故**，不是"清理干净"。升级/卸载都只动程序目录。
;
; 版本号由构建脚本传入：
;     ISCC.exe /DAppVersion=0.3.11 ai-chat-book.iss

#ifndef AppVersion
  #define AppVersion "0.3.11"
#endif

; 固定 AppId —— 升级时靠它认出"这是同一个应用"，改了就变成两个程序。
; 刻意不写花括号：Inno 会把 ``{`` 当常量起始（要写 ``{{`` 来转义）。
; AppId 允许任意稳定字符串，裸 GUID 一样唯一。
#define AppId "8F3C2A4E-9B1D-4E57-A6C8-5D0F2B7E9A31"
#define AppName "Recto"
#define AppExe "ai-chat-book.exe"
#define AppPublisher "Recto"

[Setup]
AppId={#AppId}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={localappdata}\Programs\Recto
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
; 只允许用命令行 /ALLUSERS 覆盖，**不要** dialog：dialog 模式下连
; /VERYSILENT 安装都会弹「为谁安装」的选择框，自动化安装会卡在那里。
PrivilegesRequiredOverridesAllowed=commandline
WizardStyle=modern
SetupIconFile=..\web\icon.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2/max
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist\installer
OutputBaseFilename=Recto-Setup-{#AppVersion}
; 与 run.py 的命名互斥量一致：安装/卸载时若程序在跑，Inno 会提示关闭。
AppMutex=Local\ai-chat-book
; 升级时检测占用中的文件（程序没有窗口，只能靠 Restart Manager）。
CloseApplications=yes

[Languages]
; 只带英文向导：Inno 6 发行版不附带简体中文 .isl，硬塞一个第三方
; 语言文件会引入"未翻译的 %1"这类问题。安装过程选项很少，够用。
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checkedonce

[Files]
; 整个目录版原样装进去：exe + _internal（web、内置教程、KaTeX、字体）。
Source: "..\dist\ai-chat-book\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

; ⚠ 刻意不写 [UninstallDelete]：
;     {userappdata}\ai-chat-book  ——  书、标注、设置、图片、日志
; 卸载 = 删程序，不等于删用户的书。
