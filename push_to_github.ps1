param(
    [Parameter(Mandatory=$true)]
    [string]$RepoUrl
)

$ErrorActionPreference = "Stop"
git init -b main
git add .
git commit -m "feat: initial OmniDesk v2 (WebRTC, file transfer, UU-style multi-platform clients)"
git remote remove origin 2>$null
git remote add origin $RepoUrl
git push -u origin main
Write-Host "推送完成: $RepoUrl" -ForegroundColor Green
