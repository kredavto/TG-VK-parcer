# Prints the newest Telegram login code visible in the Telegram Desktop window.
# Reads the service-chat preview from the chat list (falls back to the open chat).
# Pure ASCII source. Output: "CODE=<digits>" or "CODE=NONE".
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

# "vhoda" = U+0432 U+0445 U+043E U+0434 U+0430 (keeps this file pure ASCII)
$wEnter = [string][char]0x0432 + [char]0x0445 + [char]0x043E + [char]0x0434 + [char]0x0430

$root = [System.Windows.Automation.AutomationElement]::RootElement
$wins = $root.FindAll(
    [System.Windows.Automation.TreeScope]::Children,
    [System.Windows.Automation.Condition]::TrueCondition
)

foreach ($w in $wins) {
    if ($w.Current.ClassName -ne 'class MainWindow') { continue }

    $items = $w.FindAll(
        [System.Windows.Automation.TreeScope]::Descendants,
        [System.Windows.Automation.Condition]::TrueCondition
    )

    # make sure the topmost sidebar folder ("All chats") is selected
    $folder = $null
    $best = [double]::MaxValue
    foreach ($e in $items) {
        $b = $e.Current.BoundingRectangle
        if ($b.Width -le 0 -or $b.Height -le 0) { continue }
        if ($b.X -gt 72) { continue }
        if ($e.Current.ControlType.ProgrammaticName -ne 'ControlType.ListItem') { continue }
        if ($b.Y -lt $best) { $best = $b.Y; $folder = $e }
    }
    if ($folder) {
        try {
            $ip = $folder.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
            $ip.Invoke()
            Start-Sleep -Milliseconds 800
        } catch { }
    }

    $items = $w.FindAll(
        [System.Windows.Automation.TreeScope]::Descendants,
        [System.Windows.Automation.Condition]::TrueCondition
    )

    # 1) chat-list preview (chat list column only: x in 72..685)
    $preview = $null
    foreach ($e in $items) {
        $b = $e.Current.BoundingRectangle
        if ($b.Width -le 0 -or $b.Height -le 0) { continue }
        if ($b.X -lt 72 -or $b.X -gt 685) { continue }
        if ($e.Current.ControlType.ProgrammaticName -ne 'ControlType.ListItem') { continue }
        $n = $e.Current.Name
        if ($n.Contains($wEnter) -and $n -match 'Telegram:\s*(\d{4,6})') {
            $preview = [pscustomobject]@{ Code = $Matches[1]; Y = $b.Y }
            break
        }
    }

    if ($preview) {
        Write-Output "CODE=$($preview.Code)"
        Write-Output '--- done ---'
        break
    }

    # 2) fallback: open chat pane, take the last match in tree order
    $last = $null
    foreach ($e in $items) {
        $n = $e.Current.Name
        if ([string]::IsNullOrWhiteSpace($n)) { continue }
        if ($n -match 'Telegram:\s*(\d{4,6})') {
            $last = [pscustomobject]@{ Code = $Matches[1] }
        }
    }
    if ($last) {
        Write-Output "CODE=$($last.Code)"
    } else {
        Write-Output 'CODE=NONE'
    }
    break
}
Write-Output '--- done ---'
