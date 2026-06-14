$ServerUrl = "http://134.173.236.127:8000/file_parse"
$OverwriteExisting = $false

function Read-RequiredInput {
    param(
        [string]$Prompt
    )

    while ($true) {
        $value = Read-Host $Prompt
        if (-not [string]::IsNullOrWhiteSpace($value)) {
            return $value.Trim()
        }
        Write-Host "This value is required." -ForegroundColor Yellow
    }
}

function Read-DefaultLanguage {
    while ($true) {
        $value = Read-Host "Enter default language [en/ch] (default: en, recommended: en or ch)"
        if ([string]::IsNullOrWhiteSpace($value)) {
            return "en"
        }

        $normalized = $value.Trim().ToLower()
        if ($normalized -in @("en", "ch")) {
            return $normalized
        }

        Write-Host "Invalid language. Please enter 'en' or 'ch'." -ForegroundColor Yellow
    }
}

function Read-YesNoDefaultYes {
    param(
        [string]$Prompt
    )

    while ($true) {
        $value = Read-Host "$Prompt [Y/n]"
        if ([string]::IsNullOrWhiteSpace($value)) {
            return $true
        }

        $normalized = $value.Trim().ToLower()
        if ($normalized -in @("y", "yes")) {
            return $true
        }
        if ($normalized -in @("n", "no")) {
            return $false
        }

        Write-Host "Invalid choice. Please enter Y or N." -ForegroundColor Yellow
    }
}

function Format-BoolForApi {
    param(
        [bool]$Value
    )

    if ($Value) {
        return "true"
    }

    return "false"
}

$InputDir = Read-RequiredInput "Enter source folder path"
$OutputDir = Read-RequiredInput "Enter output folder path"
$Language = Read-DefaultLanguage
$FormulaEnabled = Read-YesNoDefaultYes "Enable formula parsing?"
$TableEnabled = Read-YesNoDefaultYes "Enable table parsing?"

if (-not (Test-Path -LiteralPath $InputDir)) {
    Write-Host "Source folder does not exist: $InputDir" -ForegroundColor Red
    exit 1
}

$inputItem = Get-Item -LiteralPath $InputDir -ErrorAction SilentlyContinue
if ($null -eq $inputItem -or -not $inputItem.PSIsContainer) {
    Write-Host "Source path is not a folder: $InputDir" -ForegroundColor Red
    exit 1
}

New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

$pdfFiles = Get-ChildItem -LiteralPath $InputDir -Filter *.pdf -File | Sort-Object Name
$totalFiles = $pdfFiles.Count

if ($totalFiles -eq 0) {
    Write-Host "No PDF files found in input directory: $InputDir" -ForegroundColor Yellow
    exit 0
}

$successCount = 0
$failedCount = 0
$skippedCount = 0
$failedFiles = @()

$batchStart = Get-Date

Write-Host ""
Write-Host "MinerU Batch Markdown Export" -ForegroundColor Cyan
Write-Host "Server URL      : $ServerUrl"
Write-Host "Source Folder   : $InputDir"
Write-Host "Output Folder   : $OutputDir"
Write-Host "Default Language: $Language"
Write-Host "Formula Parsing : $(if ($FormulaEnabled) { 'Enabled' } else { 'Disabled' })"
Write-Host "Table Parsing   : $(if ($TableEnabled) { 'Enabled' } else { 'Disabled' })"
Write-Host "PDF Count       : $totalFiles"
Write-Host ""

$formulaValue = Format-BoolForApi -Value $FormulaEnabled
$tableValue = Format-BoolForApi -Value $TableEnabled

for ($i = 0; $i -lt $totalFiles; $i++) {
    $pdf = $pdfFiles[$i]
    $index = $i + 1

    $baseName = [System.IO.Path]::GetFileNameWithoutExtension($pdf.Name)
    $mdFile = Join-Path $OutputDir ($baseName + ".md")
    $jsonFile = Join-Path $OutputDir ($baseName + ".response.json")
    $errFile = Join-Path $OutputDir ($baseName + ".error.txt")

    $sizeMB = [math]::Round(($pdf.Length / 1MB), 2)

    if ((Test-Path -LiteralPath $mdFile) -and (-not $OverwriteExisting)) {
        Write-Host ("[{0}/{1}] Skipping existing result: {2}" -f $index, $totalFiles, $pdf.Name) -ForegroundColor Yellow
        $skippedCount++
        continue
    }

    Write-Host ("[{0}/{1}] Processing: {2} ({3} MB)" -f $index, $totalFiles, $pdf.Name, $sizeMB) -ForegroundColor Cyan

    $fileStart = Get-Date

    curl.exe -sS `
      -X POST $ServerUrl `
      -F "files=@$($pdf.FullName)" `
      -F "lang_list=$Language" `
      -F "formula_enable=$formulaValue" `
      -F "table_enable=$tableValue" `
      -o $jsonFile

    $elapsed = (Get-Date) - $fileStart
    $elapsedText = "{0:N1}s" -f $elapsed.TotalSeconds

    if ($LASTEXITCODE -ne 0) {
        Write-Host ("[{0}/{1}] Request failed: {2} ({3})" -f $index, $totalFiles, $pdf.Name, $elapsedText) -ForegroundColor Red
        $failedCount++
        $failedFiles += $pdf.Name
        continue
    }

    try {
        $response = Get-Content -Raw -LiteralPath $jsonFile | ConvertFrom-Json
    } catch {
        Write-Host ("[{0}/{1}] Invalid JSON response: {2} ({3})" -f $index, $totalFiles, $pdf.Name, $elapsedText) -ForegroundColor Red
        Move-Item -Force $jsonFile $errFile
        $failedCount++
        $failedFiles += $pdf.Name
        continue
    }

    if ($response.error) {
        Set-Content -LiteralPath $errFile -Value $response.error -Encoding UTF8
        Remove-Item -Force -LiteralPath $jsonFile -ErrorAction SilentlyContinue
        Write-Host ("[{0}/{1}] Server error: {2} ({3})" -f $index, $totalFiles, $response.error, $elapsedText) -ForegroundColor Red
        $failedCount++
        $failedFiles += $pdf.Name
        continue
    }

    $result = $response.results.$baseName
    if ($null -eq $result -or $null -eq $result.md_content) {
        Move-Item -Force $jsonFile $errFile
        Write-Host ("[{0}/{1}] Markdown not found in response: {2} ({3})" -f $index, $totalFiles, $pdf.Name, $elapsedText) -ForegroundColor Red
        $failedCount++
        $failedFiles += $pdf.Name
        continue
    }

    Set-Content -LiteralPath $mdFile -Value $result.md_content -Encoding UTF8
    Remove-Item -Force -LiteralPath $jsonFile -ErrorAction SilentlyContinue
    Remove-Item -Force -LiteralPath $errFile -ErrorAction SilentlyContinue

    Write-Host ("[{0}/{1}] Saved Markdown: {2} ({3})" -f $index, $totalFiles, $mdFile, $elapsedText) -ForegroundColor Green
    $successCount++
    Write-Host ""
}

$totalElapsed = (Get-Date) - $batchStart

Write-Host ""
Write-Host "Batch Summary" -ForegroundColor Cyan
Write-Host ("Succeeded : {0}" -f $successCount) -ForegroundColor Green
Write-Host ("Failed    : {0}" -f $failedCount) -ForegroundColor Red
Write-Host ("Skipped   : {0}" -f $skippedCount) -ForegroundColor Yellow
Write-Host ("Total     : {0}" -f $totalFiles)
Write-Host ("Elapsed   : {0:N1}s" -f $totalElapsed.TotalSeconds)

if ($failedFiles.Count -gt 0) {
    Write-Host ""
    Write-Host "Failed Files" -ForegroundColor Red
    foreach ($name in $failedFiles) {
        Write-Host ("- {0}" -f $name) -ForegroundColor Red
    }
}
