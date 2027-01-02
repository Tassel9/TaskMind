# Requires the normal source dependencies (npm ci and backend/.venv).
$ErrorActionPreference = 'Stop'
$electron = Join-Path $PSScriptRoot 'node_modules\electron\dist\electron.exe'
$entry = Join-Path $PSScriptRoot 'live.cjs'
$icon = Join-Path $PSScriptRoot 'design\taskmind.ico'
$python = Join-Path (Split-Path -Parent $PSScriptRoot) 'backend\.venv\Scripts\python.exe'
foreach ($file in @($electron, $entry, $icon, $python)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw "Missing development dependency: $file"
    }
}
$desktop = [Environment]::GetFolderPath('DesktopDirectory')
$path = Join-Path $desktop 'TaskMind 开发版.lnk'
$link = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
if ((Test-Path -LiteralPath $path) -and $link.TargetPath -ne $electron) {
    throw "Another application already uses $path"
}
$link.TargetPath = $electron
$link.WorkingDirectory = $PSScriptRoot
$link.Arguments = '"' + $entry + '"'
$link.IconLocation = $icon + ',0'
$link.Description = 'TaskMind 开发版 · 从当前源码启动'
$link.Save()
Write-Output $path
