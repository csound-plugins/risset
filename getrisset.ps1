#Requires -Version 5.1
<#
.SYNOPSIS
    Bootstrap installer for risset on Windows.

.DESCRIPTION
    Installs uv if it is not already available, then installs risset with
    `uv tool install risset`.

    One-line usage:
        irm https://csound-plugins.github.io/getrisset.ps1 | iex

    With verbose output:
        & ([scriptblock]::Create((irm https://csound-plugins.github.io/getrisset.ps1))) --verbose

    Quiet mode (no output unless an error occurs):
        & ([scriptblock]::Create((irm https://csound-plugins.github.io/getrisset.ps1))) --quiet
#>

$ErrorActionPreference = 'Stop'

# --- Output helpers ------------------------------------------------
$VerboseOutput = $false
$Quiet = $false

function Write-Info {
    param([string]$Message)
    if (-not $Quiet) { Write-Host "Info: $Message" }
}

function Write-Ok {
    param([string]$Message)
    if (-not $Quiet) { Write-Host "OK: $Message" }
}

function Write-Warn {
    param([string]$Message)
    if (-not $Quiet) { Write-Host "Warning: $Message" }
}

function Write-Err {
    param([string]$Message)
    [Console]::Error.WriteLine("Error: $Message")
}

function Write-VerboseLine {
    param([string]$Message)
    if ($VerboseOutput) { Write-Host "[verbose] $Message" }
}

# --- Argument parsing ----------------------------------------------
# Parse manually so both `--verbose` / `--quiet` (matching getrisset.sh) and
# the PowerShell-style aliases are accepted.
foreach ($arg in $args) {
    switch ([string]$arg) {
        { $_ -in '--verbose', '-verbose', '-v' } { $VerboseOutput = $true }
        { $_ -in '--quiet', '-quiet', '-q' }     { $Quiet = $true }
        default {
            Write-Err "Unknown option: $arg"
            [Console]::Error.WriteLine('Usage: getrisset.ps1 [--verbose] [--quiet]')
            exit 1
        }
    }
}

if ($VerboseOutput -and $Quiet) {
    Write-Err 'Options --verbose and --quiet are mutually exclusive.'
    exit 1
}

# --- uv resolution -------------------------------------------------
function Resolve-Uv {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Path) { return $cmd.Path }

    $candidates = @()
    if ($env:UV_INSTALL_DIR) {
        $candidates += (Join-Path $env:UV_INSTALL_DIR 'uv.exe')
    }
    if ($env:XDG_BIN_HOME) {
        $candidates += (Join-Path $env:XDG_BIN_HOME 'uv.exe')
    }
    if ($env:XDG_DATA_HOME) {
        $candidates += (Join-Path $env:XDG_DATA_HOME '..\bin\uv.exe')
    }
    if ($HOME) {
        $candidates += (Join-Path $HOME '.local\bin\uv.exe')
        $candidates += (Join-Path $HOME '.cargo\bin\uv.exe')
    }

    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    return $null
}

function Resolve-ToolBinDir {
    param([string]$Uv)
    try {
        $dir = & $Uv tool dir --bin 2>$null
        if ($LASTEXITCODE -eq 0 -and $dir) {
            return ([string]($dir | Select-Object -First 1)).Trim()
        }
    } catch {
    }
    if ($env:UV_TOOL_BIN_DIR) { return $env:UV_TOOL_BIN_DIR }
    return (Join-Path $HOME '.local\bin')
}

Write-VerboseLine "PowerShell version: $($PSVersionTable.PSVersion)"

# --- Ensure uv is installed ----------------------------------------
$UV = Resolve-Uv
if (-not $UV) {
    Write-Info 'uv not found. Installing uv...'
    Write-VerboseLine 'Downloading installer from https://astral.sh/uv/install.ps1'
    try {
        if ($Quiet) {
            & {
                Invoke-RestMethod -Uri 'https://astral.sh/uv/install.ps1' | Invoke-Expression
            } *> $null
        } else {
            $oldVerbosePreference = $VerbosePreference
            if ($VerboseOutput) { $VerbosePreference = 'Continue' }
            try {
                Invoke-RestMethod -Uri 'https://astral.sh/uv/install.ps1' | Invoke-Expression
            } finally {
                $VerbosePreference = $oldVerbosePreference
            }
        }
    } catch {
        Write-Err "Failed to install uv: $($_.Exception.Message)"
        exit 1
    }

    $UV = Resolve-Uv
    if (-not $UV) {
        Write-Err 'uv was installed but could not be located.'
        Write-Err 'Add the uv install directory to PATH and try again.'
        exit 1
    }
    Write-Ok 'uv installed.'
} else {
    Write-VerboseLine "Using uv at $UV"
}

try {
    $uvVersion = & $UV --version 2>$null
    if ($LASTEXITCODE -eq 0 -and $uvVersion) {
        Write-VerboseLine "uv version: $uvVersion"
    }
} catch {
}

# --- Install risset ------------------------------------------------
Write-Info 'Installing risset...'
Write-VerboseLine "Running: $UV tool install risset"
try {
    if ($Quiet) {
        & $UV tool install risset *> $null
    } else {
        & $UV tool install risset
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Err "Failed to install risset (exit code $LASTEXITCODE)."
        exit 1
    }
} catch {
    Write-Err "Failed to install risset: $($_.Exception.Message)"
    exit 1
}

$ToolBinDir = Resolve-ToolBinDir -Uv $UV
$RissetBin = Join-Path $ToolBinDir 'risset.exe'
Write-VerboseLine "uv tool bin directory: $ToolBinDir"

if (Test-Path -LiteralPath $RissetBin -PathType Leaf) {
    Write-VerboseLine "risset executable: $RissetBin"
    try {
        $rissetVersion = & $RissetBin --version 2>$null | Select-Object -First 1
        if ($LASTEXITCODE -eq 0 -and $rissetVersion) {
            Write-VerboseLine "risset version: $rissetVersion"
        }
    } catch {
    }
}

if ((Test-Path -LiteralPath $RissetBin -PathType Leaf) -and
    -not (Get-Command risset -ErrorAction SilentlyContinue)) {
    Write-Warn "$ToolBinDir is not on your PATH."
    Write-Info "Open a new terminal, or add $ToolBinDir to PATH, to run risset."
}

if (-not $Quiet) {
    Write-Ok 'risset installed.'
    Write-Host ''
    Write-Host 'To update risset later, run:'
    Write-Host ''
    Write-Host '    uv tool upgrade risset'
    Write-Host ''
}
