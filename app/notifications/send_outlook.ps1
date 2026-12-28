# The application supplies the approved preview through stdin, never a shell command.
param([switch]$ValidateOnly)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)

# Only emit bounded stage/code diagnostics. Never echo a body, token,
# authentication response, recipient, exception message or attachment bytes.
function Write-Diagnostic([string]$Stage, [int]$Http = 0, [string]$Aadsts = '') {
    $line = "LM_OUTLOOK stage=$Stage"
    if ($Http -ge 100 -and $Http -le 599) { $line += " http=$Http" }
    if ($Aadsts -match '^AADSTS[0-9]{1,12}$') { $line += " aadsts=$Aadsts" }
    [Console]::Error.WriteLine($line)
}

$stage = 'payload'
Write-Diagnostic $stage
try {
    $preview = [Console]::In.ReadToEnd() | ConvertFrom-Json
    if (-not $preview.address -or -not $preview.subject -or -not $preview.body) {
        throw 'Missing envelope fields'
    }
    $files = @()
    if ($preview.attachment) { $files = @($preview.attachment) }
    if ($preview.attachments) {
        if ($preview.attachment) { throw 'Ambiguous attachment payload' }
        $files = @($preview.attachments)
    }
    $request = @{
        message = @{
            subject = $preview.subject
            body = @{
                contentType = $(if ($preview.html) { 'HTML' } else { 'Text' })
                content = $(if ($preview.html) { $preview.html } else { $preview.body })
            }
            toRecipients = @(@{emailAddress = @{address = $preview.address}})
        }
        saveToSentItems = $true
    }
    if ($files.Count -gt 0) {
        $attachments = @(
            foreach ($file in $files) {
                if (-not $file.name -or -not $file.content) { throw 'Missing attachment fields' }
                @{
                    '@odata.type' = '#microsoft.graph.fileAttachment'
                    name = $file.name
                    contentType = 'application/pdf'
                    contentBytes = $file.content
                }
            }
        )
        $request['message']['attachments'] = $attachments
    }
    $message = $request | ConvertTo-Json -Depth 10 -Compress
    # Validate the exact serialized array shape before any authentication or POST.
    $roundtrip = $message | ConvertFrom-Json
    if (@($roundtrip.message.toRecipients).Count -ne 1 -or
        $roundtrip.message.toRecipients[0].emailAddress.address -ne $preview.address) {
        throw 'Unexpected recipient shape'
    }
    if ($files.Count -gt 0) {
        $encoded = @($roundtrip.message.attachments)
        if ($encoded.Count -ne $files.Count) { throw 'Unexpected attachment count' }
        for ($i = 0; $i -lt $files.Count; $i++) {
            if ($encoded[$i].name -cne $files[$i].name -or
                $encoded[$i].contentBytes -cne $files[$i].content) {
                throw 'Attachment serialization mismatch'
            }
        }
    }

    $stage = 'module'
    Write-Diagnostic $stage
    $module = Join-Path $PSScriptRoot '..\..\instance\graph-2.42.0\Microsoft.Graph.Authentication.psd1'
    Import-Module $module -ErrorAction Stop
    $stage = 'auth'
    Write-Diagnostic $stage
    Connect-MgGraph -Scopes 'Mail.Send' -LoginHint $preview.address -ContextScope CurrentUser -NoWelcome | Out-Null
    $stage = 'context'
    Write-Diagnostic $stage
    $context = Get-MgContext
    if (-not $context -or $context.Account -ne $preview.address -or
        $context.AuthType -ne 'Delegated' -or 'Mail.Send' -notin @($context.Scopes)) {
        Write-Diagnostic $stage
        exit 11
    }
    $stage = 'request_context'
    Write-Diagnostic $stage
    Set-MgRequestContext -MaxRetry 0 | Out-Null

    # The diagnostic mode must return before reaching the send endpoint.
    if ($ValidateOnly) {
        $diagnostic = @{ status = 'Validated'; attachment_count = $files.Count;
           account_matches = $true; delegated_mail_send = $true;
           send_attempted = $false } | ConvertTo-Json -Compress
        [Console]::WriteLine("LM_OUTLOOK_VALIDATED $diagnostic")
        exit 0
    }
} catch {
    $code = [regex]::Match($_.Exception.Message,'AADSTS[0-9]+').Value
    Write-Diagnostic $stage 0 $code
    exit 10
}

try {
    Write-Diagnostic 'graph_send'
    Invoke-MgGraphRequest -Method POST -Uri 'https://graph.microsoft.com/v1.0/me/sendMail' -Body $message -ContentType 'application/json; charset=utf-8' -StatusCodeVariable status -SkipHttpErrorCheck | Out-Null
    if ([int]$status -eq 202) { exit 0 }
    Write-Diagnostic 'graph_send' ([int]$status)
    if ([int]$status -in 400,401,403,404,429) { exit 12 }
    exit 13
} catch {
    $http = 0
    try { $http = [int]$_.Exception.Response.StatusCode } catch {}
    Write-Diagnostic 'graph_send' $http
    exit 13
}
