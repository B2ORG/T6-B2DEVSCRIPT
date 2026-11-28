<#
.SYNOPSIS
    Sets up the B2 patch development environment on Windows.

.DESCRIPTION
    - Checks that Python 3.11+ (with tkinter) is available.
    - Checks for gsc-tool.exe (warning only).
    - Links the T6-B2CORE checkout into the patch as a "core" directory junction.
    - Optionally records the in-game Plutonium scripts folder.
    - Writes core_checkout / game_scripts_dir into .b2local.json, keeping all other fields.

    Lives in the T6-B2DEVSCRIPT submodule. The patch it sets up is the nearest directory
    holding b2build.json: above this script first, then above the working directory.

.PARAMETER RepoRoot
    Patch directory holding b2build.json. Skips the search.

.PARAMETER CorePath
    Path to the T6-B2CORE checkout. Skips the prompt.

.PARAMETER GameScriptsDir
    Path to the in-game scripts folder (default: %LOCALAPPDATA%\Plutonium-oldstable\storage\t6\raw\scripts\zm). Skips the prompt.

.PARAMETER Unattended
    Never prompt. Uses flags, existing .b2local.json values and auto-detected defaults.
    Also enabled automatically when stdin is redirected or PowerShell runs with -NonInteractive.

.EXAMPLE
    .\devscript\setup_dev.ps1
.EXAMPLE
    .\devscript\setup_dev.ps1 -CorePath ..\T6-B2CORE -GameScriptsDir "$env:LOCALAPPDATA\Plutonium-oldstable\storage\t6\raw\scripts\zm"
#>
[CmdletBinding()]
param(
    [string]$RepoRoot,
    [string]$CorePath,
    [string]$GameScriptsDir,
    [switch]$Unattended
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Continue'

$MinPython = [version]'3.11'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BuildConfigName = 'b2build.json'

# ---------------------------------------------------------------- helpers

function Write-Step([string]$Text) { Write-Host ''; Write-Host "==> $Text" -ForegroundColor Cyan }
function Write-Ok([string]$Text) { Write-Host "    [ok]   $Text" -ForegroundColor Green }
function Write-Warn2([string]$Text) { Write-Host "    [warn] $Text" -ForegroundColor Yellow }
function Write-Info([string]$Text) { Write-Host "           $Text" }
function Exit-WithError([string]$Text) {
    Write-Host ''
    Write-Host "[error] $Text" -ForegroundColor Red
    exit 1
}

function Test-Interactive {
    if ($Unattended) { return $false }
    if (-not [Environment]::UserInteractive) { return $false }
    try { if ([Console]::IsInputRedirected) { return $false } } catch { }
    foreach ($arg in [Environment]::GetCommandLineArgs()) {
        if ($arg -match '^-NonI') { return $false }
    }
    return $true
}

# Turns user input into an absolute path: strips quotes, expands ~ and %VARS%,
# resolves relative paths against the current location.
function ConvertTo-FullPath([string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Path)) { return $null }
    $p = $Path.Trim().Trim('"').Trim("'").Trim()
    if ($p -eq '') { return $null }
    $p = [Environment]::ExpandEnvironmentVariables($p)
    if ($p -eq '~' -or $p.StartsWith('~\') -or $p.StartsWith('~/')) {
        $p = $HOME + $p.Substring(1)
    }
    if (-not [IO.Path]::IsPathRooted($p)) {
        $p = Join-Path (Get-Location).ProviderPath $p
    }
    $full = [IO.Path]::GetFullPath($p)
    if ($full.Length -gt 3) { $full = $full.TrimEnd('\', '/') }
    return $full
}

function Read-Answer([string]$Prompt, [string]$Default) {
    if ($Default) { $text = "$Prompt [$Default]" } else { $text = $Prompt }
    $answer = Read-Host $text
    if ([string]::IsNullOrWhiteSpace($answer)) { return $Default }
    return $answer
}

# Returns the attributes of a path even if it is a dangling junction/symlink, or $null.
function Get-PathAttributes([string]$Path) {
    try { return [IO.File]::GetAttributes($Path) } catch { return $null }
}

function Invoke-Python([string[]]$PyArgs) {
    $all = @($script:PythonPrefix) + $PyArgs
    & $script:PythonExe @all
}

# ---------------------------------------------------------------- 1. Python

function Find-Python {
    $candidates = @(
        @{ Exe = 'python';  Prefix = @() },
        @{ Exe = 'python3'; Prefix = @() },
        @{ Exe = 'py';      Prefix = @('-3') }
    )
    $tooOld = @()
    foreach ($c in $candidates) {
        $cmd = Get-Command $c.Exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $cmd) { continue }
        $args2 = @($c.Prefix) + @('-c', 'import sys; print(*sys.version_info[:3], sep=chr(46))')
        $out = $null
        try { $out = & $cmd.Source @args2 2>$null } catch { $out = $null }
        if ($LASTEXITCODE -ne 0 -or -not $out) { continue }  # e.g. Microsoft Store stub
        $verText = ([string]($out | Select-Object -First 1)).Trim()
        $ver = $null
        if (-not [version]::TryParse($verText, [ref]$ver)) { continue }
        $label = (@($c.Exe) + $c.Prefix) -join ' '
        if ($ver -ge $MinPython) {
            return @{ Exe = $cmd.Source; Prefix = $c.Prefix; Version = $ver; Label = $label; TooOld = @() }
        }
        $tooOld += "$label -> $verText"
    }
    return @{ Exe = $null; TooOld = $tooOld }
}

# ---------------------------------------------------------------- 0. Patch root

# Nearest directory at or above $Start holding b2build.json, or $null.
function Find-PatchRoot([string]$Start) {
    $dir = $Start
    while ($dir) {
        if (Test-Path -LiteralPath (Join-Path $dir $BuildConfigName) -PathType Leaf) { return $dir }
        $parent = Split-Path -Parent $dir
        if (-not $parent -or $parent -eq $dir) { break }
        $dir = $parent
    }
    return $null
}

if ($RepoRoot) {
    $RepoRoot = ConvertTo-FullPath $RepoRoot
    if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot $BuildConfigName) -PathType Leaf)) {
        Exit-WithError "-RepoRoot has no $BuildConfigName`: $RepoRoot"
    }
} else {
    $RepoRoot = Find-PatchRoot $ScriptDir
    if (-not $RepoRoot) { $RepoRoot = Find-PatchRoot (Get-Location).ProviderPath }
    if (-not $RepoRoot) {
        Exit-WithError "No $BuildConfigName found above $ScriptDir or the current folder. Run this from a patch's devscript submodule, or pass -RepoRoot."
    }
}
$LocalJson = Join-Path $RepoRoot '.b2local.json'
$CoreLink = Join-Path $RepoRoot 'core'

# How to start the builder, as typed from the patch root (devscript\compile.pyw).
$Builder = Join-Path $ScriptDir 'compile.pyw'
if ($Builder.StartsWith($RepoRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
    $Builder = $Builder.Substring($RepoRoot.Length + 1)
}

Write-Host 'B2 patch development environment setup' -ForegroundColor White
Write-Host "Patch: $RepoRoot"

$Interactive = Test-Interactive

Write-Step 'Checking Python'
$py = Find-Python
if (-not $py.Exe) {
    Write-Host ''
    if ($py.TooOld.Count -gt 0) {
        Write-Host "[error] Python $MinPython or newer is required. Found only:" -ForegroundColor Red
        foreach ($t in $py.TooOld) { Write-Host "          $t" -ForegroundColor Red }
    } else {
        Write-Host "[error] Python $MinPython or newer was not found (tried python, python3, py -3)." -ForegroundColor Red
    }
    Write-Host '        Install it with one of:'
    Write-Host '          winget install --id Python.Python.3.13 -e'
    Write-Host '          https://www.python.org/downloads/windows/'
    Write-Host '        In the installer, keep "tcl/tk and IDLE" checked and enable "Add python.exe to PATH".'
    Write-Host '        Then open a new terminal and run this script again.'
    exit 1
}
$script:PythonExe = $py.Exe
$script:PythonPrefix = $py.Prefix
Write-Ok "Python $($py.Version) ($($py.Label) -> $($py.Exe))"

$TkOk = $false
try { Invoke-Python @('-c', 'import tkinter') 2>$null | Out-Null } catch { }
if ($LASTEXITCODE -eq 0) {
    $TkOk = $true
    Write-Ok 'tkinter is available'
} else {
    Write-Warn2 "tkinter is not available, so $Builder (GUI) will not start."
    Write-Info  'Re-run the Python installer, choose "Modify" and enable "tcl/tk and IDLE".'
    Write-Info  "The CLI (python $Builder --cli) still works without it."
}

# ---------------------------------------------------------------- 2. Compiler

Write-Step 'Checking gsc-tool'
$GscTool = $null
$repoGsc = Join-Path $RepoRoot 'gsc-tool.exe'
if (Test-Path -LiteralPath $repoGsc -PathType Leaf) {
    $GscTool = $repoGsc
} else {
    $onPath = Get-Command 'gsc-tool.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($onPath) { $GscTool = $onPath.Source }
}
if ($GscTool) {
    Write-Ok "gsc-tool found: $GscTool"
} else {
    Write-Warn2 'gsc-tool.exe was not found in the patch root or on PATH.'
    Write-Info  "Download it from https://github.com/xensik/gsc-tool/releases (1.6.1+) and put it at:"
    Write-Info  "  $repoGsc"
    Write-Info  'Setup continues; you only need it to compile.'
}

# ---------------------------------------------------------------- existing local config

$Existing = $null
if (Test-Path -LiteralPath $LocalJson -PathType Leaf) {
    try {
        $Existing = Get-Content -LiteralPath $LocalJson -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        Write-Warn2 '.b2local.json exists but is not valid JSON; it will be backed up and rewritten.'
    }
}
function Get-ExistingValue([string]$Name) {
    if ($null -eq $Existing) { return $null }
    $prop = $Existing.PSObject.Properties[$Name]
    if ($null -eq $prop -or $null -eq $prop.Value) { return $null }
    $v = [string]$prop.Value
    if ([string]::IsNullOrWhiteSpace($v)) { return $null }
    return $v
}

# ---------------------------------------------------------------- 3. Core checkout

# Returns the junction target for a valid core checkout, or $null.
function Get-CoreTarget([string]$Checkout) {
    if (-not $Checkout) { return $null }
    if (-not (Test-Path -LiteralPath $Checkout -PathType Container)) { return $null }
    if ($Checkout -ieq $CoreLink) { return $null }  # the link itself is never a valid checkout
    $nested = Join-Path $Checkout 'core'
    if (Test-Path -LiteralPath (Join-Path $nested 'b2core.gsc') -PathType Leaf) { return $nested }
    if (Test-Path -LiteralPath (Join-Path $Checkout 'b2core.gsc') -PathType Leaf) { return $Checkout }
    return $null
}

function Write-CoreHint([string]$Checkout) {
    if ($Checkout -ieq $CoreLink) {
        Write-Warn2 "That is the repo's own core link; point at the T6-B2CORE checkout instead."
    } elseif (-not (Test-Path -LiteralPath $Checkout -PathType Container)) {
        Write-Warn2 "Directory not found: $Checkout"
    } else {
        Write-Warn2 "No b2core.gsc in $Checkout or $(Join-Path $Checkout 'core')"
    }
}

Write-Step 'Locating the T6-B2CORE checkout'
$CoreDefault = $null
$fromConfig = Get-ExistingValue 'core_checkout'
if ($fromConfig) {
    $cfgPath = $fromConfig
    if (-not [IO.Path]::IsPathRooted($cfgPath)) { $cfgPath = Join-Path $RepoRoot $cfgPath }
    $cfgPath = ConvertTo-FullPath $cfgPath
    if (Get-CoreTarget $cfgPath) { $CoreDefault = $cfgPath }
}
if (-not $CoreDefault) {
    $sibling = ConvertTo-FullPath (Join-Path (Split-Path -Parent $RepoRoot) 'T6-B2CORE')
    if (Get-CoreTarget $sibling) { $CoreDefault = $sibling }
}

$CoreCheckout = $null
$CoreTarget = $null
if ($CorePath) {
    $CoreCheckout = ConvertTo-FullPath $CorePath
    $CoreTarget = Get-CoreTarget $CoreCheckout
    if (-not $CoreTarget) {
        Write-CoreHint $CoreCheckout
        Exit-WithError "-CorePath does not point at a T6-B2CORE checkout (needs core\b2core.gsc or b2core.gsc)."
    }
} elseif ($Interactive) {
    if ($CoreDefault) { Write-Info "Detected: $CoreDefault (press Enter to use it)" }
    else { Write-Info 'No checkout detected. Clone https://github.com/B2ORG/T6-B2CORE and enter its path.' }
    while (-not $CoreTarget) {
        $answer = Read-Answer '    Path to T6-B2CORE checkout' $CoreDefault
        if (-not $answer) { Write-Warn2 'A path is required (Ctrl+C to abort).'; continue }
        $CoreCheckout = ConvertTo-FullPath $answer
        $CoreTarget = Get-CoreTarget $CoreCheckout
        if (-not $CoreTarget) { Write-CoreHint $CoreCheckout }
    }
} elseif ($CoreDefault) {
    $CoreCheckout = $CoreDefault
    $CoreTarget = Get-CoreTarget $CoreCheckout
    Write-Info "Using detected checkout (unattended): $CoreCheckout"
} else {
    Exit-WithError 'No T6-B2CORE checkout found. Pass -CorePath <path> or run the script interactively.'
}
Write-Ok "Core checkout: $CoreCheckout"

# ---------------------------------------------------------------- 4. core junction

Write-Step 'Linking core'
$attrs = Get-PathAttributes $CoreLink
if ($null -ne $attrs) {
    $isReparse = ($attrs -band [IO.FileAttributes]::ReparsePoint) -ne 0
    $isDir = ($attrs -band [IO.FileAttributes]::Directory) -ne 0
    if ($isReparse) {
        # Removes only the link, never the files it points to.
        try {
            if ($isDir) { [IO.Directory]::Delete($CoreLink, $false) } else { [IO.File]::Delete($CoreLink) }
            Write-Info 'Removed the previous core link.'
        } catch {
            Exit-WithError "Could not remove the existing core link: $($_.Exception.Message)"
        }
    } elseif ($isDir) {
        $hasItems = @(Get-ChildItem -LiteralPath $CoreLink -Force -ErrorAction SilentlyContinue).Count -gt 0
        if ($hasItems) {
            Exit-WithError "$CoreLink is a real directory with files in it. Move or delete it yourself, then run setup again."
        }
        [IO.Directory]::Delete($CoreLink, $false)
        Write-Info 'Removed an empty core directory.'
    } else {
        Exit-WithError "$CoreLink is a file. Move or delete it, then run setup again."
    }
}

$mk = & cmd.exe /d /c mklink /J $CoreLink $CoreTarget 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-Warn2 "mklink /J failed: $mk"
    Write-Info  'Retrying with New-Item -ItemType Junction...'
    try {
        New-Item -ItemType Junction -Path $CoreLink -Target $CoreTarget -ErrorAction Stop | Out-Null
    } catch {
        Exit-WithError "Could not create the core junction: $($_.Exception.Message)"
    }
}
if (-not (Test-Path -LiteralPath (Join-Path $CoreLink 'b2core.gsc') -PathType Leaf)) {
    Exit-WithError "Junction created but $CoreLink\b2core.gsc is not reachable."
}
Write-Ok "core -> $CoreTarget"

# ---------------------------------------------------------------- 5. In-game scripts folder

Write-Step 'In-game scripts folder (optional)'
$GameDefault = Get-ExistingValue 'game_scripts_dir'
if (-not $GameDefault -and $env:LOCALAPPDATA) {
    $GameDefault = Join-Path $env:LOCALAPPDATA 'Plutonium-oldstable\storage\t6\raw\scripts\zm'
}

# Mode: set = write $GameDir, clear = write null, keep = leave whatever is in the file.
$GameMode = 'keep'
$GameDir = $null
if ($GameScriptsDir) {
    $GameDir = ConvertTo-FullPath $GameScriptsDir
    $GameMode = 'set'
} elseif ($Interactive) {
    Write-Info 'Used by the builder to link built scripts into the game. Enter = accept, "-" = skip.'
    if ($GameDefault) { Write-Info "Detected: $GameDefault" }
    while ($true) {
        $answer = Read-Answer '    In-game scripts folder' $GameDefault
        if (-not $answer -or $answer.Trim() -eq '-') {
            $GameDir = $null
            if ($answer) { $GameMode = 'clear' } else { $GameMode = 'keep' }
            break
        }
        $GameDir = ConvertTo-FullPath $answer
        if (Test-Path -LiteralPath $GameDir -PathType Container) { $GameMode = 'set'; break }
        $create = Read-Host "    $GameDir does not exist. Create it? [y/N]"
        if ($create -match '^(y|yes)$') {
            New-Item -ItemType Directory -Path $GameDir -Force | Out-Null
            $GameMode = 'set'
            break
        }
    }
} elseif ($GameDefault) {
    $GameDir = $GameDefault
    $GameMode = 'set'
}
if ($GameDir) {
    if (-not (Test-Path -LiteralPath $GameDir -PathType Container)) {
        Write-Warn2 "Folder does not exist yet: $GameDir"
    }
    Write-Ok "In-game scripts folder: $GameDir"
} else {
    Write-Info 'Skipped; you can set it later in the builder.'
}

# ---------------------------------------------------------------- 6. .b2local.json

Write-Step 'Writing .b2local.json'
$MergeScript = @'
import json, os, shutil, sys
path = os.environ['B2_SETUP_LOCAL']
data = {}
if os.path.exists(path):
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError('top level is not an object')
    except (ValueError, OSError) as e:
        shutil.copyfile(path, path + '.bak')
        print('Backed up unreadable .b2local.json to .b2local.json.bak (%s)' % e)
        data = {}
data['core_checkout'] = os.environ['B2_SETUP_CORE']
mode = os.environ.get('B2_SETUP_GAME_MODE', 'keep')
if mode == 'set':
    data['game_scripts_dir'] = os.environ['B2_SETUP_GAME']
elif mode == 'clear' or 'game_scripts_dir' not in data:
    data['game_scripts_dir'] = None
tmp = path + '.tmp'
with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
    json.dump(data, f, indent=4, ensure_ascii=False)
    f.write('\n')
os.replace(tmp, path)
'@
$tmpPy = Join-Path ([IO.Path]::GetTempPath()) ("b2setup_" + [guid]::NewGuid().ToString('N') + '.py')
[IO.File]::WriteAllText($tmpPy, $MergeScript, (New-Object Text.UTF8Encoding($false)))
$env:B2_SETUP_LOCAL = $LocalJson
$env:B2_SETUP_CORE = $CoreCheckout
$env:B2_SETUP_GAME_MODE = $GameMode
if ($GameDir) { $env:B2_SETUP_GAME = $GameDir } else { $env:B2_SETUP_GAME = '' }
try {
    Invoke-Python @('-I', $tmpPy)
    $mergeExit = $LASTEXITCODE
} finally {
    Remove-Item -LiteralPath $tmpPy -Force -ErrorAction SilentlyContinue
    foreach ($n in 'B2_SETUP_LOCAL', 'B2_SETUP_CORE', 'B2_SETUP_GAME_MODE', 'B2_SETUP_GAME') {
        Remove-Item -LiteralPath "Env:$n" -ErrorAction SilentlyContinue
    }
}
if ($mergeExit -ne 0) { Exit-WithError 'Failed to write .b2local.json (see Python output above).' }
Write-Ok $LocalJson

# ---------------------------------------------------------------- 7. Summary

$finalGame = $null
try {
    $finalGame = (Get-Content -LiteralPath $LocalJson -Raw -Encoding UTF8 | ConvertFrom-Json).game_scripts_dir
} catch { }

Write-Host ''
Write-Host 'Setup complete' -ForegroundColor Green
Write-Host "  Python        : $($py.Version) ($($py.Label))$(if (-not $TkOk) { '  - tkinter MISSING' })"
Write-Host "  gsc-tool      : $(if ($GscTool) { $GscTool } else { 'MISSING (see warning above)' })"
Write-Host "  core          : $CoreLink -> $CoreTarget"
Write-Host "  core_checkout : $CoreCheckout"
Write-Host "  game scripts  : $(if ($finalGame) { $finalGame } else { 'not set' })"
Write-Host ''
Write-Host "Next: from the patch root, run `"python $Builder`" (GUI) or `"python $Builder --cli`" (CLI)."
exit 0
