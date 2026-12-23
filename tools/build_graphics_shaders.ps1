# Build-time only. Use the ARM64 Windows SDK compiler, not a PATH lookup.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$OutputDirectory,
    [ValidatePattern('^10\.0\.\d+\.\d+$')][string]$SdkVersion = '10.0.26100.0'
)
$ErrorActionPreference = 'Stop'
function Get-BuildDigest([string]$file) {
    $sha = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($file)
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLowerInvariant() }
    finally { $stream.Dispose(); $sha.Dispose() }
}
$compiler = Join-Path ${env:ProgramFiles(x86)} "Windows Kits\10\bin\$SdkVersion\arm64\fxc.exe"
$source = Join-Path $PSScriptRoot 'shaders\morph_present.hlsl'
if (!(Test-Path -LiteralPath $compiler -PathType Leaf)) { throw "Missing Windows SDK FXC: $compiler" }
if (Test-Path -LiteralPath $OutputDirectory) { throw 'Choose a new shader output directory' }
$directory = (New-Item -ItemType Directory -Path $OutputDirectory).FullName
$hashes = [ordered]@{
    sdk = $SdkVersion
    fxc_sha256 = Get-BuildDigest $compiler
    source_sha256 = Get-BuildDigest $source
}
foreach ($stage in 'vs', 'ps') {
    $output = Join-Path $directory "morph_$stage.cso"
    & $compiler /nologo /T "${stage}_4_0" /E "${stage}_main" /O3 /Fo $output $source
    if ($LASTEXITCODE -ne 0) { throw "FXC failed for $stage" }
    $hashes["${stage}_sha256"] = Get-BuildDigest $output
}
$hashes | ConvertTo-Json | Set-Content -Encoding Ascii -LiteralPath (Join-Path $directory 'shaders.json')
