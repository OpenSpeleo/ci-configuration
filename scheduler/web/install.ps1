& {
    $ErrorActionPreference = 'Stop'
    $kit = Join-Path ([System.IO.Path]::GetTempPath()) ([Guid]::NewGuid().ToString())
    $null = New-Item -ItemType Directory -Path $kit
    try {
        $zip = Join-Path $kit 'worker.zip'
        $login = Get-Credential -Message 'Sign in to the worker dashboard'
        $pair = $login.UserName + ':' + $login.GetNetworkCredential().Password
        $auth = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($pair))
        Invoke-WebRequest -UseBasicParsing -Uri '{{ origin }}/setup/download/windows' -Headers @{Authorization = "Basic $auth"} -OutFile $zip
        Expand-Archive -LiteralPath $zip -DestinationPath $kit
        Remove-Item -LiteralPath $zip
        & (Join-Path $kit 'ospl-worker.exe') install
        if ($LASTEXITCODE -ne 0) { throw "Worker installation failed (exit $LASTEXITCODE)." }
    } finally {
        Remove-Item -LiteralPath $kit -Recurse -Force
    }
}
