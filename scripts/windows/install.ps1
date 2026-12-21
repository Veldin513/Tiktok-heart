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
$cache = Join-Path $base ".heart-python-$fingerprint.tar.gz"
$keepArchive = $false
$check = Join-Path $base 'scripts\check_runtime.py'
$failure = 'Не удалось создать журнал. Распакуйте приложение в папку с правом записи.'
$utf8 = New-Object System.Text.UTF8Encoding($false)

function Write-SetupEvent([string]$message, [string]$level = 'INFO') {
    Write-Host $message
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') [$level] $message"
    try { [IO.File]::AppendAllText($log, $line + [Environment]::NewLine, $utf8) }
    catch {
        if (-not $script:logWarning) {
            Write-Host 'Журнал установки недоступен. Результат будет показан в этом окне.' -ForegroundColor Yellow
            $script:logWarning = $true
        }
    }
}

function Get-HeartHash([string]$path) {
    $stream = [IO.File]::OpenRead($path)
    try {
        $sha = [Security.Cryptography.SHA256]::Create()
        try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
        finally { $sha.Dispose() }
    } finally { $stream.Dispose() }
}

function Set-HeartComponent([string]$source, [string]$destination, [string]$name) {
    $previous = $null
    if (Test-Path -LiteralPath $destination) {
        $old = Get-Item -LiteralPath $destination -Force
        if (-not $old.PSIsContainer -or ($old.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Unexpected installation folder'
        }
        $backup = Join-Path $base ('.heart-previous-' + [guid]::NewGuid().ToString('N'))
        [IO.Directory]::Move($destination, $backup)
        $previous = $backup
    }
    try {
        [IO.Directory]::Move($source, $destination)
    } catch {
        if ($previous -and -not [IO.Directory]::Exists($destination)) { [IO.Directory]::Move($previous, $destination) }
        throw
    }
    if ($previous) { Write-SetupEvent ("Предыдущая копия $name сохранена в " + [IO.Path]::GetFileName($previous)) }
}

function Test-HeartRuntime([string]$executable) {
    $ErrorActionPreference = 'Continue'
    if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) { return $false }
    try {
        $ErrorActionPreference = 'Stop'
        # Cache only the imported runtime modules during setup. Both shortcuts
        # run with -B and reuse this bytecode without writing it on every start.
        & $executable -I $check --setup 2>$null
        return $LASTEXITCODE -eq 0
    } catch { return $false }
}

function Test-HeartBrowser {
    $ErrorActionPreference = 'Continue'
    & $python -I -B -c "from pathlib import Path; from playwright.sync_api import sync_playwright; p=sync_playwright().start(); exe=Path(p.chromium.executable_path); assert exe.is_file() and exe.stat().st_size; b=p.chromium.launch(headless=True, args=['--disable-background-networking']); b.close(); p.stop()" 2>$null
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
    # During an update only the bootstrap files have to exist. The server
    # restores the other sources before importing the application.
    $pending = Join-Path $base 'release\source_updates'
    $recovering = [IO.File]::Exists((Join-Path $pending 'installing.json')) -or
                  [IO.File]::Exists((Join-Path $pending 'rolling_back.json'))
    $required = @('scripts\check_runtime.py', 'app_shell\server.py', 'start_app.vbs', 'scripts\windows\runtime.lock')
    if (-not $recovering) { $required += @('app_shell\web\index.html', 'yara_app\project_adapter.py') }
    foreach ($file in $required) {
        if (-not [IO.File]::Exists((Join-Path $base $file))) { throw 'Incomplete archive' }
    }
    # Catch partial extraction before installing Python or Chromium.
    $manifestPath = Join-Path $base 'UPDATE_MANIFEST.json'
    if (-not $recovering -and [IO.File]::Exists($manifestPath)) {
        $manifest = $null
        if ([IO.FileInfo]::new($manifestPath).Length -le 65536) {
            try { $manifest = [IO.File]::ReadAllText($manifestPath) | ConvertFrom-Json }
            catch { Write-SetupEvent 'Список файлов обновления повреждён. Расширенная проверка пропущена.' 'WARNING' }
        }
        foreach ($name in $manifest.files.PSObject.Properties.Name) {
            if ($name -cnotmatch '^(?:(?:scripts|yara_app(?:/ttbot)?|app_shell)/[a-z_][a-z0-9_]{0,80}\.py|app_shell/web/[a-z_][a-z0-9_-]{0,80}\.(?:js|html|css))\z') { continue }
            $source = [IO.FileInfo]::new((Join-Path $base $name))
            if (-not $source.Exists -or $source.Length -eq 0) {
                $failure = "Отсутствует или пуст файл $name. Распакуйте весь архив заново и повторите установку."
                throw 'Incomplete source tree'
            }
        }
    }
    $env:PYTHONNOUSERSITE = '1'
    $env:PYTHONUTF8 = '1'
    $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $base '.playwright-browsers'
    $env:PIP_CONFIG_FILE = 'nul'
    $env:YARA_BASE_DIR = $base
    $env:YARA_PROJECT_ROOT = $base
    $env:YARA_PYTHON = $python
    foreach ($folder in @($runtime, $env:PLAYWRIGHT_BROWSERS_PATH)) {
        if (Test-Path -LiteralPath $folder) {
            $failure = 'Нужны обычные папки .runtime и .playwright-browsers. Распакуйте приложение в отдельную папку.'
            $item = Get-Item -LiteralPath $folder -Force
            if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'Unexpected installation folder'
            }
        }
    }
    $failure = 'Не удалось проверить компоненты. Закройте приложение и повторите установку.'
    # A previous build can have the same runtime.lock even if its browser no
    # longer starts. Do not leave a usable marker after a failed repair.
    $marker = Join-Path $runtime 'heart-ready'
    if ([IO.File]::Exists($marker)) { [IO.File]::Delete($marker) }
    if (Test-HeartRuntime $python) {
        Write-SetupEvent '1/3  Локальный Python уже установлен.'
        Write-SetupEvent '2/3  Библиотеки проверены.'
    } else {
        if (Test-Path -LiteralPath $runtime) {
            Write-SetupEvent 'Компоненты повреждены или устарели. Подготовим замену отдельно.' 'WARNING'
        }
        $failure = 'Не удалось создать временную папку. Проверьте права записи и свободное место на диске.'
        [IO.Directory]::CreateDirectory($staging) | Out-Null
        $download = Join-Path $staging 'python.tar.gz'
        $archive = $download
        $cached = $false
        if ([IO.File]::Exists($cache)) {
            $saved = Get-Item -LiteralPath $cache -Force
            if (-not ($saved.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                $failure = 'Не удалось прочитать сохранённый архив Python. Проверьте права на папку.'
                $cached = (Get-HeartHash $cache) -eq $fingerprint
                if (-not $cached) {
                    [IO.File]::Move($cache, $download)
                    Write-SetupEvent 'Сохранённый архив повреждён. Загрузим его заново.' 'WARNING'
                }
            }
        }
        if ($cached) { Write-SetupEvent '1/3  Сохранённый архив Python проверен. Продолжаем установку.' }
        else { Write-SetupEvent '1/3  Загружаем локальный Python для этой папки…' }
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        for ($attempt = 1; -not $cached -and $attempt -le 3; $attempt++) {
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
                Write-SetupEvent "$failure Следующая попытка — $($attempt + 1) из 3." 'WARNING'
                Start-Sleep -Seconds 2
            }
        }
        # A terminated installer never runs catch/finally. Publish only verified
        # downloads and keep them available until the runtime swap succeeds.
        if (-not $cached -and -not (Test-Path -LiteralPath $cache)) {
            try {
                [IO.File]::Move($download, $cache)
                $cached = $true
            } catch { } # The private download can still be unpacked in place.
        }
        if ($cached) {
            $archive = $cache
            $keepArchive = $true
        }
        $failure = 'Не удалось распаковать Python. Проверьте наличие tar.exe, свободное место и длину пути к папке.'
        & "$env:SystemRoot\System32\tar.exe" -xzf $archive -C $staging
        if ($LASTEXITCODE -ne 0) { throw 'Archive' }
        $exe = Join-Path $staging 'python\python.exe'
        Write-SetupEvent '2/3  Устанавливаем проверенные библиотеки из PyPI…'
        $failure = 'Не удалось установить библиотеки. Проверьте доступ к pypi.org и files.pythonhosted.org, затем повторите установку.'
        & $exe -I -B -m pip --isolated --disable-pip-version-check install --quiet --no-warn-script-location --index-url https://pypi.org/simple --no-input --no-compile --no-cache-dir --only-binary=:all: --require-hashes -r $lock
        if ($LASTEXITCODE -ne 0 -or -not (Test-HeartRuntime $exe)) { throw 'Packages' }
        $failure = 'Не удалось заменить Python. Закройте приложение и фоновые процессы этой копии, затем повторите установку.'
        Set-HeartComponent (Join-Path $staging 'python') $runtime 'Python'
        if ($keepArchive) {
            $keepArchive = $false
            try { [IO.File]::Move($cache, $download) }
            catch { Write-SetupEvent 'Не удалось убрать архив Python. Установку можно продолжить.' 'WARNING' }
        }
    }
    Write-SetupEvent '3/3  Проверяем Chromium без входа в аккаунт…'
    $failure = 'Не удалось подготовить Chromium. Проверьте доступ к cdn.playwright.dev, свободное место и повторите установку.'
    if (-not (Test-HeartBrowser)) {
        Write-SetupEvent 'Загружаем Chromium. Это может занять несколько минут.'
        # Playwright may clean existing files before its download completes.
        # Leave the old browser directory untouched until the new copy runs.
        $browsers = $env:PLAYWRIGHT_BROWSERS_PATH
        $replacement = Join-Path $staging 'browsers'
        [IO.Directory]::CreateDirectory($replacement) | Out-Null
        try {
            $env:PLAYWRIGHT_BROWSERS_PATH = $replacement
            & $python -I -B -m playwright install chromium
            if ($LASTEXITCODE -ne 0 -or -not (Test-HeartBrowser)) { throw 'Chromium repair' }
        } finally {
            $env:PLAYWRIGHT_BROWSERS_PATH = $browsers
        }
        $failure = 'Не удалось заменить Chromium. Закройте приложение и его браузер, затем повторите установку.'
        Set-HeartComponent $replacement $browsers 'Chromium'
    }
    $failure = 'Проверка компонентов после установки не пройдена. Распакуйте полную сборку Offline в отдельную папку.'
    & $python -I -B $check --verify-install
    if ($LASTEXITCODE -ne 0) { throw 'Ready check' }
    $failure = 'Не удалось сохранить результат установки. Проверьте права на папку приложения.'
    [IO.File]::WriteAllText($marker, (Get-HeartHash $lock), $utf8)
    Write-SetupEvent 'Установка завершена. Следующий запуск — через start_app.vbs.' 'SUCCESS'
    if (-not $NoLaunch) {
        $failure = 'Установка завершена. Не удалось открыть окно. Запустите start_app.bat.'
        Start-Process -FilePath "$env:SystemRoot\System32\wscript.exe" -ArgumentList ('"' + (Join-Path $base 'start_app.vbs') + '"') -WorkingDirectory $base -WindowStyle Hidden
    }
} catch {
    # Never persist arbitrary stderr, exception text, URLs with credentials or environment variables.
    if ($keepArchive -and [IO.File]::Exists($cache)) {
        $failure += ' Архив Python сохранён. Для продолжения снова откройте Install.bat.'
    }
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
