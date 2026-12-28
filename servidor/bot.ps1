# Maneja EuroTurBot en la PC remota de la empresa (compatible con Windows PowerShell 5.1).
#
#   bot.ps1 revisar    conexiones, Python y suspension del equipo (no cambia nada)
#   bot.ps1 instalar   crea el venv e instala dependencias y Chromium
#   bot.ps1 iniciar    levanta el monitor en segundo plano: http://localhost:8000
#   bot.ps1 estado     monitor encendido o no, y ultimas lineas del log
#   bot.ps1 apagar     apaga el monitor (con -Forzar aunque haya una corrida activa)
#
# El monitor escucha solo en 127.0.0.1: se usa desde el navegador de esa misma PC,
# entrando por Guacamole. No queda expuesto a la red.
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('revisar', 'instalar', 'iniciar', 'estado', 'apagar')]
    [string]$Accion,
    [int]$Puerto = 8000,
    [switch]$Forzar
)

$ErrorActionPreference = 'Stop'
$raiz = Split-Path -Parent $PSScriptRoot
$app = Join-Path $raiz 'automatizacion'
$python = Join-Path $raiz 'venv\Scripts\python.exe'
$envFile = Join-Path $app '.env'
$logs = Join-Path $app 'outputs\logs'

function Get-EnvValue($nombre) {
    if (-not (Test-Path $envFile)) { return $null }
    $linea = Get-Content $envFile | Where-Object { $_ -match "^\s*$nombre\s*=" } | Select-Object -Last 1
    if (-not $linea) { return $null }
    return ($linea -split '=', 2)[1].Trim().Trim('"').Trim("'")
}

function Get-MonitorProcessId {
    $conexion = Get-NetTCPConnection -LocalPort $Puerto -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($conexion) { return $conexion.OwningProcess }
    return $null
}

function Get-RunState {
    # El header identifica un pedido local del propio dashboard.
    try {
        return (Invoke-RestMethod "http://127.0.0.1:$Puerto/api/stats" -TimeoutSec 5 `
            -Headers @{ 'Sec-Fetch-Site' = 'same-origin' }).state
    } catch { return 'sin respuesta' }
}

function Test-Destino($nombre, $direccion, $puertoTcp) {
    if (-not $direccion) { Write-Host "[ -- ] $nombre : sin configurar en .env"; return }
    if ($direccion -match '^https?://') {
        $uri = [Uri]$direccion
        $direccion = $uri.Host
        $puertoTcp = $uri.Port
    }
    $ok = Test-NetConnection $direccion -Port $puertoTcp -InformationLevel Quiet -WarningAction SilentlyContinue
    $marca = if ($ok) { '[ OK ]' } else { '[FALLA]' }
    Write-Host "$marca $nombre (${direccion}:$puertoTcp)"
}

switch ($Accion) {
    'revisar' {
        if (-not (Test-Path $envFile)) { Write-Host "[FALLA] Falta $envFile" }
        Test-Destino 'TourplanNX' (Get-EnvValue 'LOGIN_URL') 443
        $dbPuerto = Get-EnvValue 'DB_PORT'
        if (-not $dbPuerto) { $dbPuerto = 5432 }
        Test-Destino 'Base del tracker' (Get-EnvValue 'DB_HOST') $dbPuerto
        Test-Destino 'Centralog' (Get-EnvValue 'CENTRALOG_ENDPOINT') 443
        Test-Destino 'Descarga de paquetes Python' 'pypi.org' 443

        if (Get-Command python -ErrorAction SilentlyContinue) {
            Write-Host "Python: $(python --version 2>&1)  (hace falta 3.11 o mas nuevo)"
        } else {
            Write-Host '[FALLA] Python no esta instalado o no esta en el PATH'
        }
        Write-Host 'Suspension del equipo (con corriente alterna tiene que ser 0x00000000):'
        powercfg /query SCHEME_CURRENT SUB_SLEEP STANDBYIDLE | Select-Object -Last 3
    }

    'instalar' {
        if (-not (Test-Path $python)) { python -m venv (Join-Path $raiz 'venv') }
        & $python -m pip install -r (Join-Path $app 'requirements.txt')
        if ($LASTEXITCODE -ne 0) { throw 'Fallo la instalacion de dependencias' }
        & $python -m playwright install chromium
        if ($LASTEXITCODE -ne 0) { throw 'Fallo la descarga de Chromium' }
        if (-not (Test-Path $envFile)) { Write-Host "Falta copiar el .env a $envFile" }
    }

    'iniciar' {
        if (Get-MonitorProcessId) { Write-Host "Ya hay algo escuchando en el puerto $Puerto"; break }
        if (-not (Test-Path $python)) { throw 'Falta instalar: bot.ps1 instalar' }
        New-Item -ItemType Directory -Force $logs | Out-Null
        Start-Process $python -WorkingDirectory $app -WindowStyle Hidden `
            -ArgumentList '-m', 'uvicorn', 'monitor.app:app', '--host', '127.0.0.1', '--port', $Puerto `
            -RedirectStandardOutput (Join-Path $logs 'monitor.out.log') `
            -RedirectStandardError (Join-Path $logs 'monitor.err.log')
        foreach ($intento in 1..30) {
            Start-Sleep -Seconds 1
            if (Get-MonitorProcessId) { break }
        }
        if (Get-MonitorProcessId) {
            Write-Host "Monitor encendido: http://localhost:$Puerto"
        } else {
            Write-Host "El monitor no arranco. Revisar $logs\monitor.err.log"
            exit 1
        }
    }

    'estado' {
        if (Get-MonitorProcessId) {
            Write-Host "Monitor ENCENDIDO (http://localhost:$Puerto) - corrida: $(Get-RunState)"
        } else {
            Write-Host 'Monitor APAGADO'
        }
        $log = Join-Path $logs 'automation.log'
        if (Test-Path $log) { Get-Content $log -Tail 20 -Encoding UTF8 }
    }

    'apagar' {
        $id = Get-MonitorProcessId
        if (-not $id) { Write-Host 'El monitor ya estaba apagado'; break }
        $estado = Get-RunState
        if ($estado -in 'running', 'stopping' -and -not $Forzar) {
            Write-Host "Hay una corrida activa ($estado). Detenela desde el monitor y espera, o usa -Forzar."
            Write-Host 'Forzar puede cortar una carga a la mitad.'
            exit 1
        }
        # /T incluye el Chromium que abre Playwright.
        taskkill /PID $id /T /F | Out-Null
        Write-Host 'Monitor apagado'
    }
}
