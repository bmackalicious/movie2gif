$ErrorActionPreference = 'Stop'
$toolsDir = Join-Path $PSScriptRoot '.tools'
New-Item -ItemType Directory -Path $toolsDir -Force | Out-Null

function Install-Archive($Name, $Url, $Sha256, $Executable) {
    $destination = Join-Path $toolsDir $Name
    if (Test-Path -LiteralPath $destination) {
        if (Get-ChildItem -LiteralPath $destination -Filter $Executable -Recurse -File | Select-Object -First 1) { return }
    }
    $archive = Join-Path $toolsDir "$Name.zip"
    Write-Host "Downloading $Name"
    curl.exe --fail --silent --show-error --location --retry 2 --output $archive $Url
    if ($LASTEXITCODE -ne 0) { throw "Could not download $Name" }
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $Sha256) {
        throw "The $Name archive failed its SHA-256 check."
    }
    Expand-Archive -LiteralPath $archive -DestinationPath $destination -Force
    Remove-Item -LiteralPath $archive
}

Install-Archive 'ffmpeg' 'https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.zip' 'b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd' 'ffmpeg.exe'
Install-Archive 'seconv' 'https://github.com/SubtitleEdit/subtitleedit/releases/download/v5.4.0/SeConv-Windows-x64.zip' 'aea19664f460fcfb84e8ba8eca72419091818c6005d4e063d9950c41ea81062d' 'seconv.exe'

$ocrDb = Join-Path $toolsDir 'Latin.nocr'
if (-not (Test-Path -LiteralPath $ocrDb)) {
    curl.exe --fail --silent --show-error --location --retry 2 --output "$ocrDb.download" 'https://raw.githubusercontent.com/SubtitleEdit/subtitleedit/v5.4.0/Ocr/Latin.nocr'
    if ($LASTEXITCODE -ne 0) { throw 'Could not download the subtitle OCR database.' }
    Move-Item -LiteralPath "$ocrDb.download" -Destination $ocrDb
}

Write-Host 'Media tools ready. Run python movie2gif.py to start.'
