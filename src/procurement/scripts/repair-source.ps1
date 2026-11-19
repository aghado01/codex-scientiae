#requires -Version 7.0
<#
.SYNOPSIS
  Manual repair and encoding override helper for source deposits.

.DESCRIPTION
  Inspects acquisition leaves for non-UTF-8 LaTeX source files (e.g. legacy MacRoman or
  Windows-1252 encodings), transcodes them to UTF-8 in place, re-receipts the source form
  in acquisition.json, and optionally triggers source deposit materialization.

.PARAMETER Catalog
  Catalog destination name or relative path (e.g. 'inventory' or 'supellex-private/gauntlet/voroninski').

.PARAMETER Slug
  One or more deposit slugs to repair under the specified catalog.

.PARAMETER Leaf
  One or more direct paths to acquisition leaf directories.

.PARAMETER Materialize
  Trigger source deposit materialization after transcoding.

.PARAMETER MainTex
  Explicit LaTeX entrypoint filename (e.g. 'main.tex') when materializing.
#>

[CmdletBinding()]
param(
    [Parameter(ParameterSetName = 'Catalog')]
    [string]$Catalog,

    [Parameter(ParameterSetName = 'Catalog')]
    [string[]]$Slug,

    [Parameter(ParameterSetName = 'Leaf')]
    [string[]]$Leaf,

    [switch]$Materialize,

    [string]$MainTex
)

$ErrorActionPreference = 'Stop'

$repoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../..'))
$venvPython = Join-Path $repoRoot '.venv/Scripts/python.exe'
$pythonExe = if (Test-Path -LiteralPath $venvPython) { $venvPython } else { 'python' }

$pythonArgs = @('-m', 'procurement.operations.repair')

if ($Catalog) {
    $pythonArgs += @('--catalog', $Catalog)
}
if ($Slug) {
    $pythonArgs += @('--slug') + $Slug
}
if ($Leaf) {
    $pythonArgs += @('--leaf') + $Leaf
}
if ($Materialize) {
    $pythonArgs += '--materialize'
}
if ($MainTex) {
    $pythonArgs += @('--main-tex', $MainTex)
}

& $pythonExe @pythonArgs
if ($LASTEXITCODE -ne 0) {
    throw "procurement repair failed with exit code $LASTEXITCODE"
}
