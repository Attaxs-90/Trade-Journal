# Legt "Trade Journal"-Verknuepfungen mit eigenem Icon an (Desktop + Startmenue).
# Eine .bat kann selbst kein Icon tragen, daher der Umweg ueber .lnk.
# Muss vom Nutzer selbst gestartet werden (Verknuepfungen_erstellen.bat): aus
# der Claude-App (MSIX) heraus landet das Startmenue in einer privaten Kopie.
param([string[]]$Dirs = @([Environment]::GetFolderPath("Desktop"), [Environment]::GetFolderPath("Programs")))

$root = Split-Path $PSScriptRoot -Parent
$shell = New-Object -ComObject WScript.Shell
foreach ($dir in $Dirs) {
    $lnk = $shell.CreateShortcut((Join-Path $dir "Trade Journal.lnk"))
    # cmd.exe statt start.bat als Ziel: nur so laesst sich die Verknuepfung an die Taskleiste anheften
    $lnk.TargetPath = $env:ComSpec
    $lnk.Arguments = "/c `"`"$root\start.bat`"`""
    $lnk.WorkingDirectory = $root
    $lnk.IconLocation = "$PSScriptRoot\static\img\trade-journal.ico,0"
    $lnk.WindowStyle = 7  # minimiert - das Serverfenster laeuft in der Taskleiste mit
    $lnk.Description = "Trade Journal starten"
    $lnk.Save()
    Write-Host "Verknuepfung angelegt: $dir"
}
