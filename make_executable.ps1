# PowerShell helper to mark scripts executable in Git index on Windows
# Usage: Run from project directory in PowerShell: .\make_executable.ps1

if (Get-Command git -ErrorAction SilentlyContinue) {
    git update-index --add --chmod=+x install_service.sh 2>$null
    git update-index --add --chmod=+x uninstall_service.sh 2>$null
    Write-Host "Marked executable in git index for install_service.sh and uninstall_service.sh."
    Write-Host "Run 'git commit -m \"mark scripts executable\"' to persist changes."
} else {
    Write-Host "git not found. If you have WSL or Git Bash, run:"
    Write-Host "  chmod +x install_service.sh uninstall_service.sh"
}
