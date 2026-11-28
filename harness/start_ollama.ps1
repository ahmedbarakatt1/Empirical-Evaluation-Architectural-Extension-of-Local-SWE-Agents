# Run from PowerShell on Windows with Docker Desktop using Linux containers.
[CmdletBinding()]
param(
    [string]$ModelStore = (Join-Path ([IO.Path]::GetPathRoot($PSScriptRoot)) 'SW403-local-runtime/ollama')
)

$ErrorActionPreference = 'Stop'
$server = 'sw403-ollama'
$network = 'sw403-inference'
$endpoint = 'http://127.0.0.1:11434'
$image = 'ollama/ollama@sha256:41cac4de8913952adc161777b5a241eaed84d49f2663e0f280ed960198beb099'
$base = 'qwen2.5-coder:1.5b'
$expected = 'd7372fd828518a4d38b1eb196c673c31a85f2ed302b3d1e406c4c2d1b64a0668'
$reference = Get-Content (Join-Path $PSScriptRoot 'Modelfile') -Raw

function Invoke-Docker {
    & docker @args
    if ($LASTEXITCODE -ne 0) { throw "Docker command failed ($LASTEXITCODE): docker $args" }
}

New-Item -ItemType Directory -Force -Path $ModelStore | Out-Null
$ModelStore = (Resolve-Path -LiteralPath $ModelStore).Path
$networks = Invoke-Docker network ls --format '{{.Name}}'
if ($networks -notcontains $network) {
    Invoke-Docker network create --label 'sw403.assignment=local-evaluation' $network
}

$servers = Invoke-Docker container ls --all --format '{{.Names}}'
if ($servers -contains $server) {
    $config = (Invoke-Docker container inspect $server | ConvertFrom-Json)[0]
    if ($config.Config.Labels.'sw403.assignment' -ne 'local-evaluation' -or $config.Config.Image -ne $image) {
        throw "A different container already uses the name $server."
    }
    $source = ($config.Mounts | Where-Object Destination -eq '/root/.ollama').Source
    # Docker Desktop can expose the bind-mount path as /run/desktop/mnt/host/d/...
    $storageLabel = $config.Config.Labels.'sw403.model-store'
    if ($storageLabel -ne $ModelStore -or !$source) {
        throw "Existing $server has a different model store ($storageLabel)."
    }
    if (!$config.State.Running) { Invoke-Docker start $server }
} else {
    Invoke-Docker run -d --name $server --network $network --network-alias ollama `
        --publish '127.0.0.1:11434:11434' --label 'sw403.assignment=local-evaluation' `
        --label "sw403.model-store=$ModelStore" --mount "type=bind,src=$ModelStore,dst=/root/.ollama" `
        --env OLLAMA_NUM_PARALLEL=1 --env OLLAMA_MAX_LOADED_MODELS=1 $image
}

$ready = $false
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    try {
        $version = (Invoke-RestMethod "$endpoint/api/version" -TimeoutSec 3).version
        $ready = $true
        break
    } catch { Start-Sleep -Seconds 1 }
}
if (!$ready) { throw "Ollama did not become ready. Inspect docker logs $server." }
if ($version -ne '0.9.6') { throw "Unexpected Ollama version $version." }

function Get-BaseDigest {
    ((Invoke-RestMethod "$endpoint/api/tags").models | Where-Object name -eq $base).digest
}

if (!(Get-BaseDigest)) { Invoke-Docker exec $server ollama pull $base }
if ((Get-BaseDigest) -ne $expected) { throw "Model digest mismatch for $base. Check the pinned manifest before continuing." }

foreach ($arm in @(@('sw403-16k',16384), @('sw403-32k',32768))) {
    $name, $context = $arm
    $modelFile = $reference -replace '(?m)^PARAMETER num_ctx [0-9]+', "PARAMETER num_ctx $context"
    $modelFile | docker exec -i $server ollama create $name -f /dev/stdin
    if ($LASTEXITCODE -ne 0) { throw "Unable to create $name." }
}

(Invoke-RestMethod "$endpoint/api/tags").models |
    Where-Object { $_.name -in @($base, 'sw403-16k:latest', 'sw403-32k:latest') } |
    Select-Object name,digest,size
