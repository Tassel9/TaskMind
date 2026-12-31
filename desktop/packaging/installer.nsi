Unicode true
RequestExecutionLevel user
SetCompressor /SOLID lzma
SetCompressorDictSize 16
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "${STAGE}\..\uninstall.nsh"

!define APPDIR "$LOCALAPPDATA\Programs\TaskMind"
!define KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\TaskMind"
!define MUI_ICON "..\design\taskmind.ico"
!define MUI_UNICON "..\design\taskmind.ico"

Name "TaskMind"
OutFile "${OUTPUT}"
InstallDir "${APPDIR}"
BrandingText "TaskMind ${VERSION}"
VIProductVersion "${VERSION}.0"
VIAddVersionKey /LANG=2052 "ProductName" "TaskMind"
VIAddVersionKey /LANG=2052 "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "FileDescription" "TaskMind 安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "LegalCopyright" "TaskMind"

!define MUI_WELCOMEPAGE_TITLE "安装 TaskMind"
!define MUI_WELCOMEPAGE_TEXT "将为当前用户安装 TaskMind ${VERSION}，并在桌面和开始菜单创建快捷方式。$\r$\n$\r$\n安装目录$\r$\n$INSTDIR$\r$\n$\r$\n如果已经安装，请先退出 TaskMind。更新会保留你的会话和设置。"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_TITLE "TaskMind 已安装"
!define MUI_FINISHPAGE_TEXT "你可以通过桌面或开始菜单打开 TaskMind。"
!define MUI_FINISHPAGE_RUN "$INSTDIR\TaskMind.exe"
!define MUI_FINISHPAGE_RUN_TEXT "打开 TaskMind"
!insertmacro MUI_PAGE_FINISH
!define MUI_UNCONFIRMPAGE_TEXT_TOP "将移除 TaskMind 应用程序和快捷方式。你的会话和设置会保留在本机。"
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

!macro SetupCommon PREFIX INIT
  Function ${INIT}
    ; Never accept an alternate target from /D or _?=.
    SetShellVarContext current
    StrCpy $INSTDIR "${APPDIR}"
  FunctionEnd

  Function ${PREFIX}CheckDirectory
    Pop $0
    System::Call 'kernel32::GetFileAttributesW(w r0)i.r1'
    ${If} $1 != -1
      IntOp $1 $1 & 0x400
      ${If} $1 != 0
        MessageBox MB_ICONSTOP|MB_OK "安装目录含有链接。请检查 $0 后重试。" /SD IDOK
        SetErrorLevel 2
        Quit
      ${EndIf}
    ${EndIf}
  FunctionEnd

  Function ${PREFIX}CheckTarget
    Push "$LOCALAPPDATA\Programs"
    Call ${PREFIX}CheckDirectory
    Push "$INSTDIR"
    Call ${PREFIX}CheckDirectory
    !insertmacro CheckDirectories "${PREFIX}"
    retry:
    IfFileExists "$INSTDIR\TaskMind.exe" 0 done
    ; GENERIC_WRITE, no sharing, OPEN_EXISTING. Never terminate a running app.
    System::Call 'kernel32::CreateFileW(w "$INSTDIR\TaskMind.exe",i 0x40000000,i 0,p 0,i 3,i 0,p 0)p.r0'
    ${If} $0 == -1
      MessageBox MB_ICONEXCLAMATION|MB_RETRYCANCEL "请退出正在运行的 TaskMind，然后点击“重试”。" /SD IDCANCEL IDRETRY retry
      SetErrorLevel 2
      Quit
    ${EndIf}
    System::Call 'kernel32::CloseHandle(p r0)'
    done:
  FunctionEnd
!macroend

!insertmacro SetupCommon "" ".onInit"
!insertmacro SetupCommon "un." "un.onInit"

Section "TaskMind"
  Call CheckTarget
  ReadRegStr $0 HKCU "${KEY}" "InstallLocation"
  ReadRegDWORD $1 HKCU "${KEY}" "TaskMindInstaller"
  ${If} $0 == $INSTDIR
  ${AndIf} $1 == 1
  ${AndIf} ${FileExists} "$INSTDIR\Uninstall.exe"
    ; The previous build knows which obsolete files belong to it.
    ClearErrors
    ExecWait '"$INSTDIR\Uninstall.exe" /S _?=$INSTDIR' $2
    ${If} ${Errors}
    ${OrIf} $2 != 0
      MessageBox MB_ICONSTOP|MB_OK "无法更新旧版本。请退出 TaskMind 后重试。" /SD IDOK
      SetErrorLevel 2
      Quit
    ${EndIf}
  ${ElseIf} ${FileExists} "$INSTDIR\TaskMind.exe"
  ${OrIf} ${FileExists} "$INSTDIR\Uninstall.exe"
    MessageBox MB_ICONSTOP|MB_OK "安装目录中已有其他程序。请先检查 $INSTDIR。" /SD IDOK
    SetErrorLevel 2
    Quit
  ${EndIf}

  ClearErrors
  SetOutPath "$INSTDIR"
  File /r "${STAGE}\*.*"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  CreateShortcut "$DESKTOP\TaskMind.lnk" "$INSTDIR\TaskMind.exe"
  CreateShortcut "$SMPROGRAMS\TaskMind.lnk" "$INSTDIR\TaskMind.exe"
  WriteRegStr HKCU "${KEY}" "DisplayName" "TaskMind"
  WriteRegStr HKCU "${KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${KEY}" "Publisher" "TaskMind"
  WriteRegStr HKCU "${KEY}" "DisplayIcon" "$INSTDIR\TaskMind.exe"
  WriteRegStr HKCU "${KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${KEY}" "TaskMindInstaller" 1
  WriteRegDWORD HKCU "${KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${KEY}" "NoRepair" 1
  ${If} ${Errors}
    SetErrorLevel 2
    Abort "安装未完成。请检查目录权限和剩余空间。"
  ${EndIf}
SectionEnd

Section "Uninstall"
  Call un.CheckTarget
  SetOutPath "$TEMP"
  ClearErrors
  !insertmacro RemoveTaskMindFiles
  ${If} ${Errors}
    SetErrorLevel 2
    Abort "部分文件仍在使用中。请退出 TaskMind 后重试。"
  ${EndIf}
  !insertmacro RemoveEmptyDirectories
  Delete "$SMPROGRAMS\TaskMind.lnk"
  Delete "$DESKTOP\TaskMind.lnk"
  DeleteRegKey HKCU "${KEY}"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
SectionEnd
