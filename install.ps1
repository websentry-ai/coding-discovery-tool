param(
    [Parameter(Mandatory=$false)]
    [string]$ApiKey,

    [Parameter(Mandatory=$false)]
    [string]$Domain,

    [Parameter(Mandatory=$false)]
    [string]$AppName,

    # Deprecated and ignored: the scan authenticates with -ApiKey. Declared so a
    # stale MDM policy or cron that still passes it is not rejected outright.
    [Parameter(Mandatory=$false)]
    [string]$DiscoveryKey,

    [Parameter(Mandatory=$false)]
    [switch]$McpScan,

    [Parameter(Mandatory=$false)]
    [string]$McpServerName
)

if (-not [string]::IsNullOrWhiteSpace($DiscoveryKey)) {
    Write-Warning "-DiscoveryKey is deprecated and ignored - the scan uses -ApiKey."
}

$REPO_URL = "https://github.com/websentry-ai/coding-discovery-tool.git"

# Ask the backend which branch to run: staging only when it replies "staging",
# otherwise main. Reads the domain from -Domain or UNBOUND_DOMAIN.
$_domain = if ($Domain) { $Domain } else { $env:UNBOUND_DOMAIN }
$_key = if ($ApiKey) { $ApiKey } else { $env:UNBOUND_API_KEY }
# Scheme-less domain -> https (matches the reporting path); never send the key over http.
if ($_domain -and $_domain -notmatch '^https?://') { $_domain = "https://$_domain" }
$BRANCH = 'main'
if ($_domain -and $_key -and $_domain -match '^https://') {
    try {
        $_url = ($_domain.TrimEnd('/')) + '/api/v1/ai-tools/discovery-branch/'
        $_resp = Invoke-RestMethod -Uri $_url -TimeoutSec 5 -Headers @{ Authorization = "Bearer $_key" } -ErrorAction Stop
        if ($_resp.branch -eq 'staging') { $BRANCH = 'staging' }
    } catch { }
}

$TEMP_DIR = Join-Path $env:TEMP "coding-discovery-tool-$(Get-Random)"

function Write-Info { Write-Host "i " -ForegroundColor Blue -NoNewline; Write-Host $args[0] }
function Write-Success { Write-Host "[OK] " -ForegroundColor Green -NoNewline; Write-Host $args[0] }
function Write-Warning { Write-Host "[!] " -ForegroundColor Yellow -NoNewline; Write-Host $args[0] }
function Write-ErrorMessage { Write-Host "[X] " -ForegroundColor Red -NoNewline; Write-Host $args[0] }

function Remove-TempDirectory {
    if (Test-Path $TEMP_DIR) { Remove-Item -Path $TEMP_DIR -Recurse -Force -ErrorAction SilentlyContinue }
}
$null = Register-EngineEvent -SourceIdentifier PowerShell.Exiting -Action { Remove-TempDirectory }

function Get-PythonCommand {
    foreach ($cmd in @("python3", "python", "py -3")) {
        try {
            $v = & $cmd.Split(' ')[0] --version 2>&1
            if ($v -match "Python 3") { return $cmd }
        } catch {}
    }
    return $null
}

function Test-GitInstalled {
    try {
        $v = & git --version 2>&1
        return ($LASTEXITCODE -eq 0 -and "$v" -match 'git version')
    } catch { return $false }
}

function Test-RepositoryDownloaded {
    return (Test-Path (Join-Path $TEMP_DIR "scripts"))
}

function Get-RepositoryWithGit {
    New-Item -ItemType Directory -Path $TEMP_DIR -Force | Out-Null
    try {
        & git clone --depth 1 --branch $BRANCH --filter=blob:none --sparse $REPO_URL $TEMP_DIR 2>&1 | Out-Null
        if ($LASTEXITCODE -eq 0) {
            Push-Location $TEMP_DIR
            & git sparse-checkout set scripts/ 2>&1 | Out-Null
            Pop-Location
            if (Test-RepositoryDownloaded) { return $true }
        }
        Remove-Item -Path $TEMP_DIR -Recurse -Force -ErrorAction SilentlyContinue
        New-Item -ItemType Directory -Path $TEMP_DIR -Force | Out-Null
        & git clone --depth 1 --branch $BRANCH $REPO_URL $TEMP_DIR 2>&1 | Out-Null
        return ($LASTEXITCODE -eq 0 -and (Test-RepositoryDownloaded))
    } catch { return $false }
}

function Get-RepositoryWithArchive {
    # No Git required: download the branch archive from GitHub and expand it.
    # Mirrors download_with_curl in install.sh. Invoke-WebRequest uses the
    # Windows certificate store, so customer-installed CAs (Zscaler etc.) work.
    $archiveUrl = "https://github.com/websentry-ai/coding-discovery-tool/archive/refs/heads/$BRANCH.zip"
    $zipPath = "$TEMP_DIR.zip"
    $extractDir = "$TEMP_DIR-extract"
    try {
        try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}
        Invoke-WebRequest -Uri $archiveUrl -OutFile $zipPath -UseBasicParsing -ErrorAction Stop
        Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force -ErrorAction Stop
        # The archive has a single top-level folder, e.g. coding-discovery-tool-main
        $root = Get-ChildItem -Path $extractDir -Directory | Select-Object -First 1
        if (-not $root) { return $false }
        New-Item -ItemType Directory -Path $TEMP_DIR -Force | Out-Null
        Get-ChildItem -Path $root.FullName -Force | Move-Item -Destination $TEMP_DIR -Force
        return (Test-RepositoryDownloaded)
    } catch {
        # Say which step failed so certificate, proxy, extraction and disk
        # problems are distinguishable from the log alone.
        Write-Warning ("Archive download failed: " + $_.Exception.Message)
        return $false
    } finally {
        Remove-Item -Path $zipPath, $extractDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Get-Repository {
    if (Test-GitInstalled) {
        if (Get-RepositoryWithGit) {
            Write-Success "Repository downloaded (via git)"
            return $true
        }
        Write-Warning "Git download failed, trying archive download..."
        Remove-Item -Path $TEMP_DIR -Recurse -Force -ErrorAction SilentlyContinue
    } else {
        Write-Info "Git not found, downloading archive instead..."
    }
    if (Get-RepositoryWithArchive) {
        Write-Success "Repository downloaded (via archive)"
        return $true
    }
    Write-ErrorMessage "Could not download the repository with git or as an archive."
    return $false
}

# --- MAIN EXECUTION ---
function Main {
    # Accept UNBOUND_API_KEY / UNBOUND_DOMAIN env vars so the scheduled wrapper
    # can invoke this script via -File without putting credentials in the command
    # line (which Win32_Process.CommandLine and Event Log 4688 capture).
    if ([string]::IsNullOrEmpty($ApiKey) -and -not [string]::IsNullOrEmpty($env:UNBOUND_API_KEY)) {
        $ApiKey = $env:UNBOUND_API_KEY
    }
    if ([string]::IsNullOrEmpty($Domain) -and -not [string]::IsNullOrEmpty($env:UNBOUND_DOMAIN)) {
        $Domain = $env:UNBOUND_DOMAIN
    }

    if (-not $ApiKey -or -not $Domain) {
        Write-ErrorMessage "Missing required arguments: -ApiKey and -Domain"
        exit 1
    }

    if ($McpScan -and [string]::IsNullOrWhiteSpace($McpServerName)) {
        Write-ErrorMessage "Missing required argument: -McpServerName is required with -McpScan"
        exit 1
    }

    $pythonCmd = Get-PythonCommand
    if (-not $pythonCmd) { Write-ErrorMessage "Python 3 required but not found."; exit 1 }

    if (-not (Get-Repository)) { Write-ErrorMessage "Failed to download repository."; exit 1 }

    # Point at the user profile only after git and the python probe ran: as SYSTEM they must not read
    # the user's .gitconfig or site-packages. python runs with -s below for the same reason.
    $CurrentID = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    if ($CurrentID -eq "NT AUTHORITY\SYSTEM") {
        Write-Info "Running as SYSTEM. Attempting to target console user..."
        
        try {
            $SysInfo = Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop
            $LoggedOnUser = $SysInfo.UserName
            
            if (-not [string]::IsNullOrWhiteSpace($LoggedOnUser)) {
                
                # Handle "DOMAIN\User" vs "User" formats safely
                if ($LoggedOnUser.Contains("\")) {
                    $CleanUser = $LoggedOnUser.Split('\')[-1]
                } else {
                    $CleanUser = $LoggedOnUser
                }

                $UserDir = "C:\Users\$CleanUser"
                
                if (Test-Path $UserDir) {
                    Write-Success "Targeting user profile: $CleanUser"
                    # curl uses the first .curlrc/_curlrc it finds, CURL_HOME first (older Windows builds read only
                    # _curlrc); these empty ones hide the user's. Set before the switch so a failure leaves it untouched.
                    foreach ($rc in ".curlrc", "_curlrc") {
                        New-Item -ItemType File -Path (Join-Path $TEMP_DIR $rc) -Force -ErrorAction Stop | Out-Null
                    }
                    $env:CURL_HOME    = $TEMP_DIR
                    $env:USERPROFILE  = $UserDir
                    $env:APPDATA      = "$UserDir\AppData\Roaming"
                    $env:LOCALAPPDATA = "$UserDir\AppData\Local"
                    $env:HOMEPATH     = "\Users\$CleanUser"
                } else {
                    Write-Warning "User '$CleanUser' detected, but folder '$UserDir' not found."
                }
            } else {
                Write-Warning "No active user logged in. Discovery may return 0 results."
            }
        } catch {
            Write-Warning "Failed to detect user context: $_"
        }
    }

    $previousApiKey = $env:UNBOUND_API_KEY
    Push-Location $TEMP_DIR
    try {
        # The scan reads UNBOUND_API_KEY / UNBOUND_MCP_SERVER_JSON from the environment,
        # so the key and the server config stay out of Win32_Process.CommandLine.
        if ($McpScan) {
            $env:UNBOUND_API_KEY = $ApiKey
            $pythonArgs = @("-s", "-m", "scripts.coding_discovery_tools.scan_single_mcp_server", "--name", $McpServerName, "--domain", $Domain)
        } else {
            # NOTE: --api-key appears in the Python process command line (Win32_Process.CommandLine /
            # Event Log 4688). This is a pre-existing limitation of the Python entry point,
            # the wrapper already avoids exposing the key at the PS level.
            $pythonArgs = @("-s", "-m", "scripts.coding_discovery_tools.ai_tools_discovery", "--api-key", $ApiKey, "--domain", $Domain)
            if ($AppName) { $pythonArgs += @("--app_name", $AppName) }
        }
        
        $env:PYTHONWARNINGS = "ignore" # Suppress syntax warnings

        if ($pythonCmd -eq "py -3") { & py -3 @pythonArgs } else { & $pythonCmd @pythonArgs }
        $pythonExitCode = $LASTEXITCODE
    }
    finally {
        $env:UNBOUND_API_KEY = $previousApiKey
        Pop-Location
        Remove-TempDirectory
    }

    if ($pythonExitCode -ne 0) { exit $pythonExitCode }
}

Main
