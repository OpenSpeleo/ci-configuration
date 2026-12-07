& {
    $ErrorActionPreference = 'Stop'
    $kit = Join-Path (Get-Location -PSProvider FileSystem).ProviderPath 'ospl-worker'
    $null = [IO.Directory]::CreateDirectory($kit)
    $zip = Join-Path $kit ("ospl-worker-" + [Guid]::NewGuid() + ".zip")
    try {
        $login = Get-Credential -Message 'Sign in to the worker dashboard'
        $pair = $login.UserName + ':' + $login.GetNetworkCredential().Password
        $auth = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($pair))
        Invoke-WebRequest -UseBasicParsing -Uri '{{ origin }}/setup/download/windows' -Headers @{Authorization = "Basic $auth"} -OutFile $zip
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $archive = [IO.Compression.ZipFile]::OpenRead($zip)
        try {
            foreach ($entry in $archive.Entries) {
                $path = Join-Path $kit $entry.FullName
                if (Test-Path -LiteralPath $path) {
                    throw "File already exists: $path. To retry from the parent folder, run .\ospl-worker\ospl-worker.exe install."
                }
            }
        } finally {
            $archive.Dispose()
        }
        Expand-Archive -LiteralPath $zip -DestinationPath $kit
    } finally {
        if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip }
    }
    $worker = Join-Path $kit 'ospl-worker.exe'
    Write-Host "Worker extracted to $worker"
    & $worker install
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
