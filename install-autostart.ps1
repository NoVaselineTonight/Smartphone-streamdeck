# Makes the deck server start (without a window) every time you sign in to Windows.
# Run again after moving the folder. To undo: delete "Phone Deck.lnk" from shell:startup.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$pythonw = (Get-Command pythonw -ErrorAction Stop).Source
$link = Join-Path ([Environment]::GetFolderPath('Startup')) 'Phone Deck.lnk'

$s = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
$s.TargetPath = $pythonw
$s.Arguments = '"' + (Join-Path $here 'server.py') + '"'
$s.WorkingDirectory = $here
$s.Save()

Start-Process $pythonw -ArgumentList $s.Arguments -WorkingDirectory $here
"Installed: $link"
"Deck server started. It will now start with Windows."
