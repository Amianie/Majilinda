<#
.SYNOPSIS
  Deploys MajiLinda to Firebase: Hosting (dashboard) + Cloud Run (API) + Firestore
  + Cloud Scheduler, and optionally the Africa's Talking simulator.

.EXAMPLE
  # Demo / pitch: simulated phones, no real SMS, loads the Changamwe demo data
  .\deploy\deploy.ps1 -ProjectId majilinda-demo -SeedDemo

.EXAMPLE
  # Africa's Talking sandbox (real AT API, sandbox simulator at simulator.africastalking.com)
  .\deploy\deploy.ps1 -ProjectId majilinda-prod -Mode live -AtUsername sandbox -AtApiKey "atsk_..." -AtSandbox

.EXAMPLE
  # Production with a real shortcode
  .\deploy\deploy.ps1 -ProjectId majilinda-prod -Mode live -AtUsername mowasco -AtApiKey "atsk_..." -AtSenderId 22384

.NOTES
  Requires: gcloud CLI (logged in: gcloud auth login), Firebase CLI (firebase login),
  and a Firebase project on the Blaze (pay-as-you-go) plan.
  Re-running is safe: existing resources and secrets are reused.
#>
param(
    [Parameter(Mandatory = $true)][string]$ProjectId,
    [string]$Region = "europe-west1",
    [ValidateSet("simulator", "live")][string]$Mode = "simulator",
    [string]$AtUsername = "",
    [string]$AtApiKey = "",
    [string]$AtSenderId = "",
    [switch]$AtSandbox,
    [string]$Shortcode = "22384",
    [string]$UssdCode = "*384*4242#",
    [switch]$SeedDemo,
    [string]$Schedule = "*/5 * * * *",
    [string]$SiteId = "",       # Firebase Hosting site; default = the project's default site
    [switch]$SkipBuild          # reuse the last container image (faster re-runs)
)

$ErrorActionPreference = "Continue"   # native tools write progress to stderr; we check exit codes instead
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Api = "majilinda-api"
$Sim = "majilinda-sim"
$Repo = "majilinda"
$Image = "$Region-docker.pkg.dev/$ProjectId/$Repo/majilinda:latest"
$ServiceAccount = "majilinda-run@$ProjectId.iam.gserviceaccount.com"

function Step($text) { Write-Host "`n==> $text" -ForegroundColor Cyan }

function Native {
    # Run a native command, stop the script if it fails.
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$CommandLine)
    $exe = $CommandLine[0]
    $rest = @()
    if ($CommandLine.Count -gt 1) { $rest = $CommandLine[1..($CommandLine.Count - 1)] }
    & $exe @rest
    if ($LASTEXITCODE -ne 0) { throw "Command failed ($LASTEXITCODE): $($CommandLine -join ' ')" }
}

function Exists {
    # True if a native command succeeds (used for "does this resource exist?" checks).
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$CommandLine)
    $exe = $CommandLine[0]
    $rest = $CommandLine[1..($CommandLine.Count - 1)]
    $null = & $exe @rest 2>$null
    return ($LASTEXITCODE -eq 0)
}

function New-Token {
    $bytes = New-Object byte[] 24
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    return [Convert]::ToBase64String($bytes).TrimEnd("=").Replace("+", "-").Replace("/", "_")
}

function Set-Secret($name, $value, [switch]$OnlyIfMissing) {
    $exists = Exists gcloud secrets describe $name --project $ProjectId
    if ($exists -and $OnlyIfMissing) { return }
    $tmp = [IO.Path]::GetTempFileName()
    try {
        [IO.File]::WriteAllText($tmp, $value)   # no trailing newline
        if ($exists) {
            Native gcloud secrets versions add $name "--data-file=$tmp" --project $ProjectId
        } else {
            Native gcloud secrets create $name "--data-file=$tmp" --replication-policy=automatic --project $ProjectId
        }
    } finally { Remove-Item $tmp -Force }
    Native gcloud secrets add-iam-policy-binding $name "--member=serviceAccount:$ServiceAccount" `
        --role=roles/secretmanager.secretAccessor --project $ProjectId --quiet | Out-Null
}

function Get-Secret($name) {
    $v = & gcloud secrets versions access latest "--secret=$name" --project $ProjectId
    if ($LASTEXITCODE -ne 0) { throw "Cannot read secret $name" }
    return ($v -join "")
}

function Get-RunUrl($service) {
    $u = & gcloud run services describe $service --region $Region --project $ProjectId --format "value(status.url)"
    if ($LASTEXITCODE -ne 0) { throw "Cannot read URL of $service" }
    return ($u -join "").Trim()
}

# ---------------------------------------------------------------------------
if ($Mode -eq "live" -and (-not $AtUsername -or -not $AtApiKey)) {
    throw "-Mode live needs -AtUsername and -AtApiKey (Africa's Talking dashboard > Settings > API Key)."
}
foreach ($tool in "gcloud", "firebase") {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "$tool CLI not found. Install it first (see deploy\README-firebase.md)."
    }
}

Step "Enabling Google Cloud APIs (first run takes a minute)"
Native gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com `
    firestore.googleapis.com secretmanager.googleapis.com cloudscheduler.googleapis.com `
    firebase.googleapis.com firebasehosting.googleapis.com firebaserules.googleapis.com --project $ProjectId

Step "Firebase Hosting site"
function Get-HostingSites {
    $out = & firebase hosting:sites:list --project $ProjectId --json 2>$null
    try { $parsed = ($out -join "`n") | ConvertFrom-Json } catch { return $null }
    if ($parsed.status -eq "success") { return @($parsed.result.sites) }
    if ("$($parsed.error)" -match "401|authentication|credentials|login") {
        throw "The Firebase CLI login has expired or is invalid. Run:  firebase login --reauth   then re-run this script with -SkipBuild."
    }
    return $null
}
$sites = Get-HostingSites
if ($null -eq $sites) {
    # Project exists in Google Cloud but Firebase was never added to it
    Write-Host "Firebase is not enabled on $ProjectId yet - adding it"
    & firebase projects:addfirebase $ProjectId --non-interactive
    $sites = Get-HostingSites
    if ($null -eq $sites) {
        throw "Could not reach Firebase Hosting for $ProjectId. Open https://console.firebase.google.com, add Firebase to the project '$ProjectId', click Hosting > Get started once, then re-run with -SkipBuild."
    }
}
$siteIds = @($sites | Where-Object { $_ -and $_.name } | ForEach-Object { ($_.name -split "/")[-1] })
if (-not $SiteId) {
    $default = @($sites | Where-Object { $_.type -eq "DEFAULT_SITE" }) | Select-Object -First 1
    if ($default) { $SiteId = ($default.name -split "/")[-1] } elseif ($siteIds.Count) { $SiteId = $siteIds[0] } else { $SiteId = $ProjectId }
}
if ($siteIds -notcontains $SiteId) {
    Write-Host "Creating Hosting site '$SiteId'"
    & firebase hosting:sites:create $SiteId --project $ProjectId --non-interactive
    if ($LASTEXITCODE -ne 0) {
        throw "Could not create Hosting site '$SiteId' (site names are global - it may be taken). Re-run with -SiteId <another-name>, e.g. -SiteId $ProjectId-ke"
    }
}
Write-Host "Using Hosting site: $SiteId  (https://$SiteId.web.app)"

Step "Firestore database"
if (-not (Exists gcloud firestore databases describe "--database=(default)" --project $ProjectId)) {
    Native gcloud firestore databases create "--location=$Region" --type=firestore-native --project $ProjectId
} else { Write-Host "exists" }

Step "Service account for Cloud Run"
if (-not (Exists gcloud iam service-accounts describe $ServiceAccount --project $ProjectId)) {
    Native gcloud iam service-accounts create majilinda-run --display-name "MajiLinda Cloud Run" --project $ProjectId
}
Native gcloud projects add-iam-policy-binding $ProjectId "--member=serviceAccount:$ServiceAccount" `
    --role=roles/datastore.user --condition=None --quiet | Out-Null

Step "Secrets (generated once, then reused)"
Set-Secret majilinda-admin-token (New-Token) -OnlyIfMissing
Set-Secret majilinda-task-token (New-Token) -OnlyIfMissing
Set-Secret majilinda-callback-secret (New-Token) -OnlyIfMissing
Set-Secret majilinda-phone-salt (New-Token) -OnlyIfMissing
if ($Mode -eq "live") { Set-Secret majilinda-at-api-key $AtApiKey }

Step "Building the container with Cloud Build"
if (-not (Exists gcloud artifacts repositories describe $Repo --location $Region --project $ProjectId)) {
    Native gcloud artifacts repositories create $Repo --repository-format=docker --location $Region --project $ProjectId
}
if ($SkipBuild) { Write-Host "skipped (-SkipBuild): reusing $Image" }
else { Native gcloud builds submit --tag $Image --project $ProjectId . }

$secrets = "MAJILINDA_ADMIN_TOKEN=majilinda-admin-token:latest,MAJILINDA_TASK_TOKEN=majilinda-task-token:latest," +
           "MAJILINDA_CALLBACK_SECRET=majilinda-callback-secret:latest,MAJILINDA_PHONE_SALT=majilinda-phone-salt:latest"
$envVars = "MAJILINDA_STORE=firestore,MAJILINDA_SMS_SEND_MODE=inline,MAJILINDA_ANALYSIS_INTERVAL=0," +
           "GOOGLE_CLOUD_PROJECT=$ProjectId,AT_SHORTCODE=$Shortcode,AT_USSD_CODE=$UssdCode,MAJILINDA_QUIET=0"
if ($Mode -eq "live") {
    $sandboxFlag = if ($AtSandbox) { "1" } else { "0" }
    # --set-env-vars replaces every variable, so the simulator's AT_API_BASE is removed here
    $envVars += ",AT_USERNAME=$AtUsername,AT_SANDBOX=$sandboxFlag,MAJILINDA_ALLOW_DEMO_SEED=0"
    if ($AtSenderId) { $envVars += ",AT_SENDER_ID=$AtSenderId" }
    $secrets += ",AT_API_KEY=majilinda-at-api-key:latest"
} else {
    $envVars += ",MAJILINDA_ALLOW_DEMO_SEED=1,AT_SENDER_ID=$Shortcode"
}

Step "Deploying the API to Cloud Run ($Api)"
Native gcloud run deploy $Api --image $Image --region $Region --project $ProjectId `
    --service-account $ServiceAccount --allow-unauthenticated `
    --memory 512Mi --cpu 1 --max-instances 3 --timeout 300 `
    "--set-env-vars=$envVars" "--set-secrets=$secrets" --quiet
$ApiUrl = Get-RunUrl $Api

if ($Mode -eq "simulator") {
    Step "Deploying the Africa's Talking simulator ($Sim)"
    # One instance with always-on CPU: the simulator keeps phone state in memory and
    # sends delivery reports from a timer after responding.
    Native gcloud run deploy $Sim --image $Image --region $Region --project $ProjectId `
        --service-account $ServiceAccount --allow-unauthenticated `
        --memory 512Mi --cpu 1 --min-instances 0 --max-instances 1 --no-cpu-throttling --timeout 300 `
        --command python "--args=-m,majilinda.simulator" `
        "--set-env-vars=MAJILINDA_URL=$ApiUrl,AT_SHORTCODE=$Shortcode,AT_USSD_CODE=$UssdCode" `
        "--set-secrets=MAJILINDA_ADMIN_TOKEN=majilinda-admin-token:latest,MAJILINDA_CALLBACK_SECRET=majilinda-callback-secret:latest" `
        --quiet
    $SimUrl = Get-RunUrl $Sim
    Step "Pointing the API's SMS sending at the simulator"
    Native gcloud run services update $Api --region $Region --project $ProjectId `
        "--update-env-vars=AT_USERNAME=sandbox,AT_API_KEY=atsk_simulator,AT_API_BASE=$SimUrl,AT_SANDBOX=1" --quiet
} else {
    if (Exists gcloud run services describe $Sim --region $Region --project $ProjectId) {
        Step "Live mode: deleting the simulator service (its buttons could otherwise trigger real SMS)"
        Native gcloud run services delete $Sim --region $Region --project $ProjectId --quiet
    }
}

Step "Cloud Scheduler: leak analysis + SMS retries ($Schedule, Nairobi time)"
$taskToken = Get-Secret majilinda-task-token
$jobArgs = @("--location", $Region, "--project", $ProjectId, "--schedule", $Schedule, "--time-zone", "Africa/Nairobi",
             "--uri", "$ApiUrl/api/tasks/run", "--http-method", "POST", "--attempt-deadline", "300s")
if (Exists gcloud scheduler jobs describe majilinda-tasks --location $Region --project $ProjectId) {
    Native gcloud scheduler jobs update http majilinda-tasks @jobArgs "--update-headers=X-Task-Token=$taskToken" --quiet
} else {
    Native gcloud scheduler jobs create http majilinda-tasks @jobArgs "--headers=X-Task-Token=$taskToken" --quiet
}

Step "Firebase Hosting + Firestore rules"
$fb = Get-Content firebase.json -Raw | ConvertFrom-Json
$rewrites = @(@{ source = "/api/**"; run = @{ serviceId = $Api; region = $Region } })
if ($Mode -eq "simulator") { $rewrites += @{ source = "/sim/**"; run = @{ serviceId = $Sim; region = $Region } } }
$fb.hosting.rewrites = $rewrites
$fb.hosting | Add-Member -NotePropertyName site -NotePropertyValue $SiteId -Force
[IO.File]::WriteAllText((Join-Path $Root "firebase.json"), ($fb | ConvertTo-Json -Depth 10))
Native firebase deploy --only "hosting,firestore:rules,firestore:indexes" --project $ProjectId --non-interactive

$Site = "https://$SiteId.web.app"
$admin = Get-Secret majilinda-admin-token
$cbSecret = Get-Secret majilinda-callback-secret

if ($SeedDemo) {
    if ($Mode -ne "simulator") { Write-Warning "-SeedDemo is only allowed in simulator mode; skipped." }
    else {
        Step "Loading the Changamwe demo data (about 30 s)"
        $r = Invoke-RestMethod -Method Post -Uri "$ApiUrl/api/admin/seed-demo" -Headers @{ "X-Admin-Token" = $admin } -TimeoutSec 300
        Write-Host "Demo loaded; leak analysis says: $($r.leak_classification)"
    }
}

Write-Host "`nDone." -ForegroundColor Green
Write-Host "  Dashboard        : $Site"
if ($Mode -eq "simulator") { Write-Host "  Phone simulator  : $Site/simulator" }
Write-Host "  API (Cloud Run)  : $ApiUrl"
Write-Host "  Operator token   : $admin"
Write-Host "`nAfrica's Talking callback URLs (dashboard > SMS / USSD):"
Write-Host "  Incoming SMS     : $Site/api/sms?secret=$cbSecret"
Write-Host "  Delivery reports : $Site/api/sms/delivery?secret=$cbSecret"
Write-Host "  USSD             : $Site/api/ussd?secret=$cbSecret"
