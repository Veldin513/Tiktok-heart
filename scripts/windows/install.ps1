# Windows PowerShell 5.1. No machine-wide installation or execution policy changes.
param([switch]$NoLaunch)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$base = (Get-Item -LiteralPath $PSScriptRoot).Parent.Parent.FullName
$runtime = Join-Path $base '.runtime'
$python = Join-Path $runtime 'python.exe'
$log = Join-Path $base 'logs\install.log'
$lock = Join-Path $PSScriptRoot 'runtime.lock'
$staging = Join-Path $base ('.heart-setup-' + [guid]::NewGuid().ToString('N'))
$pythonUrl = 'https://github.com/astral-sh/python-build-standalone/releases/download/20261211/cpython-3.14.11%2B20261211-x86_64-pc-windows-msvc-install_only_stripped.tar.gz'
$fingerprint = '5247f95c0eb3fa100b7b74257a224e4a82678c3454f006128c52ddff3ac22b50'
$guard = $null
$failure = 'Не удалось создать журнал. Распакуйте приложение в папку с правом записи.'
$utf8 = New-Object System.Text.UTF8Encoding($false)

function Write-SetupEvent([string]$message, [string]$level = 'INFO') {
    Write-Host $message
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') [$level] $message"
    [IO.File]::AppendAllText($log, $line + [Environment]::NewLine, $utf8)
}

function Get-HeartHash([string]$path) {
    $stream = [IO.File]::OpenRead($path)
    try {
        $sha = [Security.Cryptography.SHA256]::Create()
        try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
        finally { $sha.Dispose() }
    } finally { $stream.Dispose() }
}

function Test-HeartRuntime([string]$executable) {
    $ErrorActionPreference = 'Continue'
    if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) { return $false }
    & $executable -I -B -c "import tkinter, playwright.sync_api, psutil, certifi, cryptography.fernet; tkinter.Tcl()" 2>$null
    return $LASTEXITCODE -eq 0
}

function Test-HeartBrowser {
    $ErrorActionPreference = 'Continue'
    & $python -I -B -c "from pathlib import Path; from playwright.sync_api import sync_playwright; p=sync_playwright().start(); assert Path(p.chromium.executable_path).is_file(); b=p.chromium.launch(headless=True, args=['--disable-background-networking']); b.close(); p.stop()" 2>$null
    return $LASTEXITCODE -eq 0
}

try {
    [IO.Directory]::CreateDirectory((Split-Path -Parent $log)) | Out-Null
    $failure = 'Другая установка уже работает. Дождитесь её завершения.'
    $guard = [IO.File]::Open("$log.lock", 'OpenOrCreate', 'ReadWrite', 'None')
    Write-SetupEvent 'TikTok Heart. Подготовка приложения для Windows.'
    $failure = 'Требуется Windows 10 или 11 для компьютера с процессором x64.'
    if (-not [Environment]::Is64BitOperatingSystem -or [Environment]::OSVersion.Version.Major -lt 10) { throw 'Windows' }
    $failure = 'Распакуйте весь архив в отдельную папку, например C:\TikTokHeart. Затем снова запустите Install.bat.'
    foreach ($file in @('app_shell\server.py', 'app_shell\web\index.html', 'start_app.vbs', 'yara_app\project_adapter.py', 'scripts\windows\runtime.lock')) {
        if (-not [IO.File]::Exists((Join-Path $base $file))) { throw 'Incomplete archive' }
    }
    $env:PYTHONNOUSERSITE = '1'
    $env:PYTHONUTF8 = '1'
    $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $base '.playwright-browsers'
    $env:PIP_CONFIG_FILE = 'nul'
    $env:YARA_BASE_DIR = $base
    $env:YARA_PROJECT_ROOT = $base
    $env:YARA_PYTHON = $python
    $failure = 'Не удалось проверить компоненты. Закройте приложение и повторите установку.'
    if (Test-HeartRuntime $python) {
        Write-SetupEvent '1/3  Локальный Python уже установлен.'
        Write-SetupEvent '2/3  Библиотеки проверены.'
    } else {
        $failure = 'Папка .runtime уже существует, но Python не работает. Закройте приложение и переименуйте только .runtime, затем повторите установку.'
        if (Test-Path -LiteralPath $runtime) { throw 'Existing runtime' }
        $failure = 'Не удалось создать временную папку. Проверьте права записи и свободное место на диске.'
        [IO.Directory]::CreateDirectory($staging) | Out-Null
        $archive = Join-Path $staging 'python.tar.gz'
        Write-SetupEvent '1/3  Загружаем локальный Python для этой папки…'
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        for ($attempt = 1; $attempt -le 3; $attempt++) {
            try {
                $failure = 'Не удалось загрузить Python с GitHub. Проверьте подключение и повторите установку.'
                Invoke-WebRequest -UseBasicParsing -Uri $pythonUrl -OutFile $archive -TimeoutSec 180
                $failure = 'Не удалось прочитать загруженный архив Python. Проверьте права на папку.'
                $digest = Get-HeartHash $archive
                if ($digest -eq $fingerprint) { break }
                $size = [IO.FileInfo]::new($archive).Length
                $failure = "Контрольная сумма Python не совпала. Получено $size байт. Архив не распакован."
                throw 'Integrity'
            } catch {
                if ($attempt -eq 3) { throw }
                Write-SetupEvent "$failure Повторяем загрузку ($attempt/3)." 'WARNING'
                Start-Sleep -Seconds 2
            }
        }
        $failure = 'Не удалось распаковать Python. Проверьте наличие tar.exe, свободное место и длину пути к папке.'
        & "$env:SystemRoot\System32\tar.exe" -xzf $archive -C $staging
        if ($LASTEXITCODE -ne 0) { throw 'Archive' }
        $exe = Join-Path $staging 'python\python.exe'
        Write-SetupEvent '2/3  Устанавливаем проверенные библиотеки из PyPI…'
        $failure = 'Не удалось установить библиотеки. Проверьте доступ к pypi.org и files.pythonhosted.org, затем повторите установку.'
        & $exe -I -B -m pip --isolated --disable-pip-version-check install --quiet --index-url https://pypi.org/simple --no-input --no-compile --no-cache-dir --only-binary=:all: --require-hashes -r $lock
        if ($LASTEXITCODE -ne 0 -or -not (Test-HeartRuntime $exe)) { throw 'Packages' }
        $failure = 'Не удалось сохранить Python. Проверьте права на папку приложения.'
        [IO.Directory]::Move((Join-Path $staging 'python'), $runtime)
    }
    Write-SetupEvent '3/3  Проверяем Chromium без входа в аккаунт…'
    $failure = 'Не удалось подготовить Chromium. Проверьте доступ к cdn.playwright.dev, свободное место и повторите установку.'
    if (-not (Test-HeartBrowser)) {
        Write-SetupEvent 'Загружаем Chromium. Это может занять несколько минут.'
        & $python -I -B -m playwright install chromium
        if ($LASTEXITCODE -ne 0 -or -not (Test-HeartBrowser)) { throw 'Chromium' }
    }
    $failure = 'Не удалось сохранить результат установки. Проверьте права на папку приложения.'
    [IO.File]::WriteAllText((Join-Path $runtime 'heart-ready'), (Get-HeartHash $lock), $utf8)
    Write-SetupEvent 'Установка завершена. Следующий запуск — через start_app.vbs.' 'SUCCESS'
    if (-not $NoLaunch) {
        $failure = 'Установка завершена. Не удалось открыть окно. Запустите start_app.bat.'
        Start-Process -FilePath "$env:SystemRoot\System32\wscript.exe" -ArgumentList ('"' + (Join-Path $base 'start_app.vbs') + '"') -WorkingDirectory $base -WindowStyle Hidden
    }
} catch {
    # Never persist arbitrary stderr, exception text, URLs with credentials or environment variables.
    if ($guard) {
        Write-SetupEvent $failure 'ERROR'
    } else {
        Write-Host $failure -ForegroundColor Red
    }
    exit 1
} finally {
    if ($guard) { $guard.Dispose() }
    if ([IO.Directory]::Exists($staging)) {
        $dir = Get-Item -LiteralPath $staging -Force
        if ($dir.Parent.FullName -eq $base -and $dir.Name -match '^\.heart-setup-[a-f0-9]{32}$' -and -not ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Remove-Item -LiteralPath $dir.FullName -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}
