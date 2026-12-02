param(
    [Parameter(Mandatory)][string]$Session,
    [Parameter(Mandatory)][string]$Directory,
    [string]$Assembly,
    [switch]$Check
)
$ErrorActionPreference = 'Stop'
try {
    $registry = & code agent endpoints
    if ($LASTEXITCODE -ne 0) { exit 1 }
    $source = Join-Path $PSScriptRoot 'copilot-agent-host.cs'
    if (!$Assembly) {
        Add-Type -Path $source
    } else {
        if (!(Test-Path -LiteralPath $Assembly -PathType Leaf)) {
            $compiled = "$Assembly.$([Guid]::NewGuid().ToString('N')).dll"
            try {
                Add-Type -Path $source -OutputAssembly $compiled
                Move-Item -LiteralPath $compiled -Destination $Assembly
            } finally {
                if (Test-Path -LiteralPath $compiled -PathType Leaf) {
                    Remove-Item -LiteralPath $compiled
                }
            }
        }
        Add-Type -Path $Assembly
    }
    if ($Check) {
        $notice = [System.Management.Automation.Language.NullString]::Value
    } else {
        [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
        $notice = [Console]::In.ReadToEnd()
    }
    exit [PostMqCopilotAgentHost]::CheckOrQueue(($registry -join "`n"), $Session, $Directory, $notice).GetAwaiter().GetResult()
} catch {
    # An exception may contain the local socket URL and capability.
    [Console]::Error.WriteLine('PostMQ could not confirm the VS Code wake target.')
}
exit 1
