#Requires -Version 5.1
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$removed = $false

foreach ($TaskName in @("YandexMusicVault", "YandexMusicAutoRestore")) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Задача '$TaskName' удалена из Планировщика заданий Windows." -ForegroundColor Green
        $removed = $true
    }
}

if (-not $removed) {
    Write-Host "Задачи планировщика не найдены."
}
