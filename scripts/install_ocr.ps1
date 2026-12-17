$ErrorActionPreference = "Stop"
$dir = Join-Path (Split-Path $PSScriptRoot -Parent) "runs/tessdata"
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$dest = Join-Path $dir "eng.traineddata"
$sha = "8280AED0782FE27257A68EA10FE7EF324CA0F8D85BD2FD145D1C2B560BCB66BA"
if (Test-Path -LiteralPath $dest) {
    if ((Get-FileHash -LiteralPath $dest).Hash -ne $sha) {throw "Different eng.traineddata exists. Check before replacing."}
    Write-Output "English OCR data verified."
    return
}
$tmp = Join-Path $dir ([guid]::NewGuid().ToString() + ".part")
Invoke-WebRequest -UseBasicParsing -Uri "https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/main/eng.traineddata" -OutFile $tmp -TimeoutSec 120
if ((Get-FileHash -LiteralPath $tmp).Hash -ne $sha) {throw "Unexpected OCR data checksum."}
Move-Item -LiteralPath $tmp -Destination $dest
Write-Output "English OCR data installed and verified."
