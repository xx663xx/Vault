#Requires -Version 5.1
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$TaskName = "YandexMusicVaultBot"

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Фоновый Telegram-бот '$TaskName' остановлен и удален из Windows." -ForegroundColor Green
} else {
    Write-Host "Задача '$TaskName' не найдена."
}
