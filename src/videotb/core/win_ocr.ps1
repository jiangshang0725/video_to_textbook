# Windows built-in OCR (Windows.Media.Ocr) helper.
#
# IMPORTANT: keep this file pure ASCII. Windows PowerShell 5.1 reads .ps1 as ANSI
# unless the file has a UTF-8 BOM, so non-ASCII text here would corrupt the parser.
# All user-facing Chinese strings live in the Python side (core/ocr.py).
#
# Usage:
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File win_ocr.ps1 ^
#       -ImagePath <jpg> [-Lang zh-Hans-CN] [-MaxLines 80]
# Output: one line of JSON on stdout: {"ok":true,"lang":"zh-Hans-CN","lines":[...],"ms":123}

param(
    [Parameter(Mandatory = $true)][string]$ImagePath,
    [string]$Lang = "",
    [int]$MaxLines = 80
)

$ErrorActionPreference = "Stop"
# 输出强制 UTF-8：重定向到管道时 PS 5.1 默认用 OEM 代码页，中文会变乱码
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$bitmap = $null
$stream = $null

try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null
    $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
    $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
    $null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType = WindowsRuntime]
    $null = [Windows.Storage.FileAccessMode, Windows.Foundation, ContentType = WindowsRuntime]
    $null = [Windows.Globalization.Language, Windows.Foundation, ContentType = WindowsRuntime]

    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]

    function Await($WinRtTask, $ResultType) {
        $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
        $netTask.Wait(-1) | Out-Null
        $netTask.Result
    }

    if (-not (Test-Path -LiteralPath $ImagePath)) {
        throw "image not found: $ImagePath"
    }

    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImagePath)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

    $engine = $null
    $usedLang = ""
    if ($Lang) {
        $language = [Windows.Globalization.Language]::new($Lang)
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language)
        $usedLang = $Lang
    }
    if ($null -eq $engine) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        if ($null -ne $engine) { $usedLang = $engine.RecognizerLanguage.LanguageTag }
    }
    if ($null -eq $engine) {
        throw "no OCR language pack available"
    }

    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    $lines = @()
    foreach ($line in $result.Lines) {
        $lines += $line.Text
    }

    $sw.Stop()
    $payload = [ordered]@{
        ok    = $true
        lang  = $usedLang
        lines = $lines
        ms    = [int]$sw.ElapsedMilliseconds
    }
    $payload | ConvertTo-Json -Compress -Depth 4
}
catch {
    $sw.Stop()
    $payload = [ordered]@{
        ok    = $false
        error = $_.Exception.Message
        ms    = [int]$sw.ElapsedMilliseconds
    }
    $payload | ConvertTo-Json -Compress -Depth 4
    exit 1
}
finally {
    if ($null -ne $bitmap) { $bitmap.Dispose() }
    if ($null -ne $stream) { $stream.Dispose() }
}
