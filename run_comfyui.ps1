param(
    [string]$ConfigPath,
    [string]$OutPath,
    [string]$VenvName
)

$ErrorActionPreference = "Stop"

# Launch options: flags and environment variables. "current" lists those ticked for all venvs, "venvs" the extra ones of single venvs.

function ConvertTo-VarText {
    param([System.Collections.IDictionary]$Vars)
    return (@($Vars.Keys | ForEach-Object { "{0}={1}" -f $_, $Vars[$_] }) -join "; ")
}

function ConvertFrom-VarText {
    param([string]$Text)
    $vars = [ordered]@{}
    foreach ($item in ($Text -split ";\s*(?=[A-Za-z_]\w*=)")) {
        if (-not $item.Trim()) { continue }
        if ($item -notmatch "^\s*([A-Za-z_]\w*)=(.*)$") { return $null }
        $vars[$Matches[1]] = $Matches[2].Trim().TrimEnd(";")
    }
    return $vars
}

function Read-State {
    param([string]$Path)
    $cfg = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
    $presets = @()
    foreach ($entry in @($cfg.presets)) {
        if ($entry -is [string]) {
            $name, $keys = $entry -split "\|", 2
            $entry = [pscustomobject]@{ name = $name.Trim(); keys = ([string]$keys).Trim() }
        }
        if (-not $entry.name) { continue }
        $vars = [ordered]@{}
        if ($entry.env) {
            foreach ($v in $entry.env.PSObject.Properties) { $vars[$v.Name] = [string]$v.Value }
        }
        $presets += [pscustomobject]@{ Name = [string]$entry.name; Keys = [string]$entry.keys; Env = $vars; Comment = [string]$entry.comment }
    }
    $venvs = [ordered]@{}
    if ($cfg.venvs) {
        foreach ($v in $cfg.venvs.PSObject.Properties) { $venvs[$v.Name] = @($v.Value) }
    }
    return [pscustomobject]@{ Presets = $presets; Global = @($cfg.current | Where-Object { $_ }); Venvs = $venvs }
}

function Save-State {
    param([object]$State, [string]$Path)
    $data = [ordered]@{
        current = @($State.Global)
        venvs = $State.Venvs
        presets = @($State.Presets | ForEach-Object { [ordered]@{ name = $_.Name; keys = $_.Keys; env = $_.Env; comment = $_.Comment } })
    }
    $data | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $Path -Encoding UTF8
    $py = Get-Command python -ErrorAction SilentlyContinue
    if ($py) {
        # PowerShell's JSON layout is hard to read; rewrite it
        & $py.Source -c "import json,sys; p=sys.argv[1]; j=json.load(open(p,encoding='utf-8-sig')); json.dump(j, open(p,'w',encoding='utf-8-sig'), indent=2, ensure_ascii=False)" $Path
    }
}

# the extras of the chosen venv; without a venv the ticks for all venvs are the ones edited
function Get-OwnNames {
    param([object]$State)
    if (-not $VenvName) { return @($State.Global) }
    return @($State.Venvs[$VenvName] | Where-Object { $_ })
}

function Set-OwnNames {
    param([object]$State, [string[]]$Names)
    if (-not $VenvName) {
        $State.Global = @($Names)
        return
    }
    $own = @($Names | Where-Object { $State.Global -notcontains $_ })
    if ($own.Count) { $State.Venvs[$VenvName] = $own } else { $State.Venvs.Remove($VenvName) }
}

function Get-Launch {
    param([object]$State)
    $names = @($State.Global) + @(Get-OwnNames -State $State)
    $flags = @()
    $vars = [ordered]@{}
    $update = $true
    $used = @($State.Presets | Where-Object { $names -contains $_.Name })
    foreach ($p in $used) {
        $keys = $p.Keys
        if ($keys -match "(^|\s)@(no|skip)_update(\s|$)") {
            $update = $false
            $keys = $keys -replace "(^|\s)@(no|skip)_update(?=\s|$)", " "
        }
        if ($keys.Trim()) { $flags += $keys.Trim() }
    }
    # a variable set for the venv wins over one set for all venvs
    foreach ($p in @($used | Where-Object { $State.Global -contains $_.Name }) + @($used | Where-Object { $State.Global -notcontains $_.Name })) {
        foreach ($k in $p.Env.Keys) { $vars[$k] = $p.Env[$k] }
    }
    return [pscustomobject]@{ Names = @($used | ForEach-Object { $_.Name }); Flags = ($flags -join " "); Vars = $vars; Update = $update }
}

function Show-Launch {
    param([object]$State)
    $launch = Get-Launch -State $State
    $flags = if ($launch.Flags) { $launch.Flags } else { "(none)" }
    $vars = if ($launch.Vars.Count) { ConvertTo-VarText -Vars $launch.Vars } else { "(none)" }
    Write-Host ("flags:     {0}" -f $flags)
    Write-Host ("variables: {0}" -f $vars)
    if (-not $launch.Update) { Write-Host "frontend packages are not updated" }
}

function Show-Options {
    param([object]$State)
    $own = @(Get-OwnNames -State $State)
    $table = @()
    $i = 1
    foreach ($p in $State.Presets) {
        $mark = if ($State.Global -contains $p.Name) { "all" } elseif ($own -contains $p.Name) { "venv" } else { "" }
        $table += [pscustomobject]@{ No = $i; Used = $mark; Name = $p.Name; Flags = $p.Keys; Variables = (ConvertTo-VarText -Vars $p.Env); Comment = $p.Comment }
        $i++
    }
    $table | Format-Table -AutoSize -Wrap | Out-String | Write-Host
}

function Read-Number {
    param([string]$Text, [int]$Count)
    if ($Text -match "^\d+$" -and [int]$Text -ge 1 -and [int]$Text -le $Count) { return [int]$Text }
    return 0
}

function Read-Vars {
    param([string]$Prompt, [System.Collections.IDictionary]$Keep)
    while ($true) {
        $text = Read-Host $Prompt
        if ([string]::IsNullOrWhiteSpace($text)) { return $Keep }
        if ($text.Trim() -eq "-") { return [ordered]@{} }
        $vars = ConvertFrom-VarText -Text $text
        if ($null -ne $vars) { return $vars }
        Write-Host "Write variables as NAME=value; NAME2=value2"
    }
}

if (-not $ConfigPath) {
    $ConfigPath = Join-Path $PSScriptRoot "run_comfyui_flags_config.json"
}

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    $skip = [pscustomobject]@{ Name = "skip_frontend_update"; Keys = "@no_update"; Env = [ordered]@{}; Comment = "Skip frontend package update" }
    Save-State -State ([pscustomobject]@{ Presets = @($skip); Global = @(); Venvs = [ordered]@{} }) -Path $ConfigPath
}

$state = Read-State -Path $ConfigPath

Write-Host "======================================"
Write-Host "Launch options"
Write-Host "======================================"
Write-Host ("Config: {0}" -f $ConfigPath)
if ($VenvName) { Write-Host ("Venv:   {0}" -f $VenvName) }
Write-Host ""
Show-Launch -State $state

while ($true) {
    Write-Host ""
    $answer = Read-Host "Press Enter to launch, or type any key to choose/edit options"
    if ([string]::IsNullOrWhiteSpace($answer)) { break }

    Show-Options -State $state
    if ($VenvName) {
        Write-Host ("Numbers set the extras of {0}. Ticks for all venvs are changed in the GUI settings." -f $VenvName)
    }
    $answer = Read-Host "Numbers to replace, or + / - to add/remove (examples: 1 2 3, + 5 7, - 2) (A=add, E=edit, D=delete, Q=cancel)"
    if ([string]::IsNullOrWhiteSpace($answer) -or $answer -match "^[Qq]$") { break }
    $count = $state.Presets.Count

    if ($answer -match "^[Aa]$") {
        $name = (Read-Host "New option name").Trim()
        if (-not $name) { Write-Host "Name is required."; continue }
        if ($state.Presets.Name -contains $name) { Write-Host "An option with this name exists: edit it."; continue }
        $keys = Read-Host "Flags (optional)"
        $vars = Read-Vars -Prompt "Variables NAME=value; NAME2=value2 (optional)" -Keep ([ordered]@{})
        $comment = Read-Host "Comment (optional)"
        $state.Presets = @($state.Presets) + [pscustomobject]@{ Name = $name; Keys = $keys; Env = $vars; Comment = $comment }
        Save-State -State $state -Path $ConfigPath
        continue
    }
    if ($answer -match "^[Ee]$") {
        $index = Read-Number -Text (Read-Host "Number of the option to edit") -Count $count
        if (-not $index) { Write-Host "Use a number from the list."; continue }
        $target = $state.Presets[$index - 1]
        $old = $target.Name
        $name = (Read-Host ("New name (Enter to keep: {0})" -f $old)).Trim()
        if ($name -and $name -ne $old) {
            if ($state.Presets.Name -contains $name) { Write-Host "An option with this name exists."; continue }
            $target.Name = $name
            $state.Global = @($state.Global | ForEach-Object { if ($_ -eq $old) { $name } else { $_ } })
            foreach ($v in @($state.Venvs.Keys)) { $state.Venvs[$v] = @($state.Venvs[$v] | ForEach-Object { if ($_ -eq $old) { $name } else { $_ } }) }
        }
        $keys = Read-Host ("New flags (Enter to keep, - to clear: {0})" -f $target.Keys)
        if ($keys.Trim() -eq "-") { $target.Keys = "" } elseif ($keys.Trim()) { $target.Keys = $keys }
        $target.Env = Read-Vars -Prompt ("New variables (Enter to keep, - to clear: {0})" -f (ConvertTo-VarText -Vars $target.Env)) -Keep $target.Env
        $comment = Read-Host ("New comment (Enter to keep: {0})" -f $target.Comment)
        if ($comment) { $target.Comment = $comment }
        Save-State -State $state -Path $ConfigPath
        continue
    }
    if ($answer -match "^[Dd]$") {
        $parts = @((Read-Host "Numbers to delete, separated by spaces") -split "\s+" | Where-Object { $_ })
        $numbers = @($parts | ForEach-Object { Read-Number -Text $_ -Count $count })
        if ($numbers -contains 0) { Write-Host "Use numbers from the list."; continue }
        $gone = @($numbers | ForEach-Object { $state.Presets[$_ - 1].Name })
        $state.Presets = @($state.Presets | Where-Object { $gone -notcontains $_.Name })
        $state.Global = @($state.Global | Where-Object { $gone -notcontains $_ })
        foreach ($v in @($state.Venvs.Keys)) { $state.Venvs[$v] = @($state.Venvs[$v] | Where-Object { $gone -notcontains $_ }) }
        Save-State -State $state -Path $ConfigPath
        continue
    }

    $parts = @($answer.Trim() -split "\s+" | Where-Object { $_ })
    $mode = ""
    if ($parts[0] -eq "+" -or $parts[0] -eq "-") {
        $mode = $parts[0]
        $parts = @($parts | Select-Object -Skip 1)
    }
    $numbers = @($parts | ForEach-Object { Read-Number -Text $_ -Count $count })
    if (-not $numbers.Count -or $numbers -contains 0) {
        Write-Host "Use numbers from the list. Examples: 1 2 3, + 5 7, - 2"
        continue
    }
    $chosen = @($numbers | ForEach-Object { $state.Presets[$_ - 1].Name })
    $own = @(Get-OwnNames -State $state)
    if ($mode -eq "+") { $own = @($own + $chosen | Select-Object -Unique) }
    elseif ($mode -eq "-") { $own = @($own | Where-Object { $chosen -notcontains $_ }) }
    else { $own = @($chosen | Select-Object -Unique) }
    Set-OwnNames -State $state -Names $own
    Save-State -State $state -Path $ConfigPath
    Write-Host ""
    Show-Launch -State $state
    break
}

$launch = Get-Launch -State $state
$lines = @(
    ("COMFY_ARGS={0}" -f $launch.Flags),
    ("UPDATE_FRONTEND={0}" -f $(if ($launch.Update) { "1" } else { "0" })),
    ("FLAGS_PRESETS={0}" -f ($launch.Names -join ", "))
) + @($launch.Vars.Keys | ForEach-Object { "ENV={0}={1}" -f $_, $launch.Vars[$_] })

if ($OutPath) {
    [System.IO.File]::WriteAllLines($OutPath, [string[]]$lines)  # without a BOM, cmd would read it into the first name
} else {
    $lines | Write-Output
}
