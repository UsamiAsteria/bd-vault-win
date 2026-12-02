; Inno Setup 6 Script for BD-VAULT Windows Optical Cold-Archive Console
#define MyAppName "BD-VAULT"
#define MyAppDisplayName "BD-VAULT 蓝光冷备控制台"
#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif
#define MyAppPublisher "UsamiAsteria"
#define MyAppURL "https://github.com/UsamiAsteria/bd-vault-win"
#define MyAppExeName "BD-VAULT.exe"

[Setup]
AppId={{8E9D5C42-4B7A-4F63-9C18-2D7B615A0E11}
AppName={#MyAppDisplayName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppDisplayName} v{#MyAppVersion}
VersionInfoVersion={#MyAppVersion}.0
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription={#MyAppDisplayName} Windows Setup
VersionInfoProductName={#MyAppName}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppDisplayName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
AppMutex=Local\BDVaultDesktopAppMutex
CloseApplications=yes
WizardStyle=modern
ShowLanguageDialog=auto
SetupIconFile=..\app\bdvault.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppDisplayName}
OutputDir=..\dist\release
OutputBaseFilename=BD-VAULT-Setup-v{#MyAppVersion}-win64
Compression=lzma2/ultra64
SolidCompression=yes

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Default.isl,ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
chinesesimplified.CreateDesktopShortcut=创建桌面快捷方式(&D)
english.CreateDesktopShortcut=Create a &desktop shortcut
chinesesimplified.LaunchApp=启动 BD-VAULT 蓝光冷备控制台
english.LaunchApp=Launch BD-VAULT Optical Cold-Archive Console

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopShortcut}"; Flags: checkedonce

[Files]
Source: "..\dist\BD-VAULT\*"; DestDir: "{app}"; Excludes: "portable.flag,state\*"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppDisplayName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\bdvault.ico"
Name: "{autodesktop}\{#MyAppDisplayName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\bdvault.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchApp}"; Flags: nowait postinstall skipifsilent
