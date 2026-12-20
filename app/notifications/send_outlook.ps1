# The application supplies the approved preview through stdin, never a shell command.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
$preview = [Console]::In.ReadToEnd() | ConvertFrom-Json
$module = Join-Path $PSScriptRoot '..\..\instance\graph-2.42.0\Microsoft.Graph.Authentication.psd1'
Import-Module $module
try {
    Connect-MgGraph -Scopes 'Mail.Send' -LoginHint $preview.address -ContextScope CurrentUser -NoWelcome
    $context = Get-MgContext
    if ($context.Account -ne $preview.address -or $context.AuthType -ne 'Delegated') {
        exit 11
    }
    Set-MgRequestContext -MaxRetry 0 | Out-Null
    $message = @{
        message = @{
            subject = $preview.subject
            body = @{ contentType = $(if ($preview.html) { 'HTML' } else { 'Text' }); content = $(if ($preview.html) { $preview.html } else { $preview.body }) }
            toRecipients = @(@{emailAddress = @{address = $preview.address}})
        }
        saveToSentItems = $true
    } | ConvertTo-Json -Depth 8 -Compress
    if ($preview.attachment) {
        $draft = $message | ConvertFrom-Json
        $draft.message | Add-Member -NotePropertyName attachments -NotePropertyValue @(@{
            '@odata.type' = '#microsoft.graph.fileAttachment'
            name = $preview.attachment.name
            contentType = 'application/pdf'
            contentBytes = $preview.attachment.content
        })
        $message = $draft | ConvertTo-Json -Depth 10 -Compress
    }
} catch {
    $code = [regex]::Match($_.Exception.Message,'AADSTS[0-9]+').Value
    [Console]::Error.WriteLine("Microsoft authentication failed $code $($_.Exception.GetType().Name)")
    exit 10
}
try {
    Invoke-MgGraphRequest -Method POST -Uri 'https://graph.microsoft.com/v1.0/me/sendMail' -Body $message -ContentType 'application/json; charset=utf-8' -StatusCodeVariable status -SkipHttpErrorCheck | Out-Null
    if ([int]$status -eq 202) { exit 0 }
    if ([int]$status -in 400,401,403,404,429) { exit 12 }
    exit 13
} catch {
    exit 13
}
