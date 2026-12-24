; Compiled by build_installer.py with the same version as the standalone EXE.
[Setup]
AppId=PureViewRemote
AppName=PureView Remote
AppVersion={#ReleaseVersion}
AppPublisher=PureView Remote
AppPublisherURL=https://github.com/youyudehai/PureViewRemote
VersionInfoVersion={#FixedVersion}
VersionInfoProductVersion={#FixedVersion}
VersionInfoProductTextVersion={#ReleaseVersion}
VersionInfoDescription=PureView Remote 安装程序
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DefaultDirName={localappdata}\Programs\PureViewRemote
UsePreviousAppDir=no
DisableDirPage=yes
DefaultGroupName=PureView Remote
DisableProgramGroupPage=yes
AllowNoIcons=yes
CloseApplications=no
RestartApplications=no
WizardStyle=modern
UninstallDisplayName=PureView Remote
UninstallDisplayIcon={app}\PureViewRemote.exe
SetupIconFile=web\icon.ico
OutputDir=dist
OutputBaseFilename=PureViewRemote-Setup
; The PyInstaller executable already contains compressed resources.
Compression=none

[Tasks]
Name: "desktopicon"; Description: "在桌面创建快捷方式"; Flags: unchecked

[Files]
Source: "dist\PureViewRemote.exe"; DestDir: "{app}"

[Icons]
Name: "{group}\PureView Remote"; Filename: "{app}\PureViewRemote.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\PureView Remote"; Filename: "{app}\PureViewRemote.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Messages]
SetupAppTitle=安装
SetupWindowTitle=安装 %1
UninstallAppTitle=卸载
UninstallAppFullTitle=卸载 %1
ButtonNext=下一步(&N) >
ButtonBack=< 上一步(&B)
ButtonInstall=安装(&I)
ButtonFinish=完成(&F)
ButtonCancel=取消
ButtonYes=是(&Y)
ButtonNo=否(&N)
ButtonOK=确定
ConfirmTitle=确认
ExitSetupTitle=退出安装程序
ExitSetupMessage=安装尚未完成，确定退出吗？
WizardSelectTasks=选择快捷方式
SelectTasksDesc=为当前用户安装 PureView Remote
SelectTasksLabel2=安装后可从开始菜单打开 [name]。已有的账号、设备与偏好设置将保留。
WizardReady=准备安装
ReadyLabel1=即将为当前用户安装 [name]。
ReadyLabel2a=如果旧版仍在运行，请先结束远控和文件传输，从系统托盘退出旧版，再点击「安装」。
ReadyLabel2b=请先从系统托盘退出旧版，再点击「安装」。
ReadyMemoDir=安装位置
ReadyMemoGroup=开始菜单文件夹
ReadyMemoTasks=快捷方式
WizardPreparing=正在准备安装
WizardInstalling=正在安装
InstallingLabel=正在安装 [name]，请稍候。
StatusCreateDirs=正在创建文件夹…
StatusExtractFiles=正在复制应用…
StatusCreateIcons=正在创建快捷方式…
StatusSavingUninstall=正在保存卸载信息…
FinishedHeadingLabel=已安装 [name]
FinishedLabel=从开始菜单打开 [name]。请在离开电脑前确认能正常连接。
FinishedLabelNoIcons=已完成安装。请在离开电脑前确认能正常连接。
ConfirmUninstall=确定卸载 %1 吗？账号、设备和偏好设置将保留在本机。
WizardUninstalling=正在卸载
UninstallStatusLabel=正在卸载 %1，请稍候。
UninstalledAll=%1 已卸载。
