; ============================================================================
; Inno Setup 6 Installer Script — 抖韵直播看板 (Douyin Live Pulse)
; Builds: release\DouyinLivePulse_Setup_v5.0.1.exe
; Override version from CLI/CI: iscc /DMyAppVersion=5.0.1 build\installer.iss
; ============================================================================

#define MyAppName "抖韵直播看板"
#define MyAppEnName "DouyinLivePulse"
#ifndef MyAppVersion
  #define MyAppVersion "5.0.1"
#endif
#define MyAppPublisher "Douyin Live Pulse"
#define MyAppExeName "DouyinLivePulse.exe"

[Setup]
AppId={{9B2E67C1-5D12-4F8B-A876-9E0C47F1B201}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} v{#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppEnName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=..\release
OutputBaseFilename={#MyAppEnName}_Setup_v{#MyAppVersion}
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no

[Languages]
; Always keep English fallback safe across any Inno Setup installation
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式 / Create a desktop shortcut"; GroupDescription: "附加任务 / Additional tasks:"

[InstallDelete]
; Clean stale PyInstaller _internal binaries/DLLs on upgrade over an older installation
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\DouyinLivePulse\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即启动 {#MyAppName} / Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{localappdata}\{#MyAppEnName}\webview_cache"
Type: filesandordirs; Name: "{localappdata}\{#MyAppEnName}\logs"
Type: files; Name: "{localappdata}\{#MyAppEnName}\.cloud_session"
