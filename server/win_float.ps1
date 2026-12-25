# Windows 原生单行置顶悬浮条（深色圆角 HUD 风格，调用系统自带 .NET WPF，零第三方依赖）
Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase

$ErrorActionPreference = 'SilentlyContinue'
$rootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$dataDir = Join-Path $rootDir 'data'
if (!(Test-Path $dataDir)) { New-Item -ItemType Directory -Path $dataDir -Force | Out-Null }
$pidFile = Join-Path $dataDir 'float.pid'
Set-Content -Path $pidFile -Value $PID -Encoding UTF8

$port = 18923
$token = ''
$cfgPath = Join-Path $rootDir 'config.json'
if (Test-Path $cfgPath) {
    try {
        $cfg = Get-Content -Path $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($cfg.port) { $port = [int]$cfg.port }
        if ($cfg.admin_token) { $token = [string]$cfg.admin_token }
    } catch {}
}
$baseUrl = "http://127.0.0.1:$port"

[xml]$xaml = @"
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        WindowStyle="None" AllowsTransparency="True" Background="Transparent"
        Topmost="True" ShowInTaskbar="False" SizeToContent="WidthAndHeight"
        ResizeMode="NoResize" UseLayoutRounding="True" FontFamily="Microsoft YaHei UI">
    <Window.Resources>
        <Style x:Key="PillBtn" TargetType="Button">
            <Setter Property="Background" Value="#1E2925"/>
            <Setter Property="Foreground" Value="#E8F1ED"/>
            <Setter Property="BorderThickness" Value="0"/>
            <Setter Property="Cursor" Value="Hand"/>
            <Setter Property="FontSize" Value="11.5"/>
            <Setter Property="Padding" Value="9,3"/>
            <Setter Property="Template">
                <Setter.Value>
                    <ControlTemplate TargetType="Button">
                        <Border x:Name="bd" Background="{TemplateBinding Background}" CornerRadius="6" Padding="{TemplateBinding Padding}">
                            <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center"/>
                        </Border>
                        <ControlTemplate.Triggers>
                            <Trigger Property="IsMouseOver" Value="True">
                                <Setter TargetName="bd" Property="Background" Value="#2A3A34"/>
                            </Trigger>
                        </ControlTemplate.Triggers>
                    </ControlTemplate>
                </Setter.Value>
            </Setter>
        </Style>
        <Style x:Key="PrimaryBtn" TargetType="Button" BasedOn="{StaticResource PillBtn}">
            <Setter Property="Background" Value="#15805D"/>
            <Setter Property="Foreground" Value="#FFFFFF"/>
            <Setter Property="FontWeight" Value="SemiBold"/>
            <Setter Property="Template">
                <Setter.Value>
                    <ControlTemplate TargetType="Button">
                        <Border x:Name="bd" Background="{TemplateBinding Background}" CornerRadius="6" Padding="{TemplateBinding Padding}">
                            <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center"/>
                        </Border>
                        <ControlTemplate.Triggers>
                            <Trigger Property="IsMouseOver" Value="True">
                                <Setter TargetName="bd" Property="Background" Value="#19976E"/>
                            </Trigger>
                        </ControlTemplate.Triggers>
                    </ControlTemplate>
                </Setter.Value>
            </Setter>
        </Style>
        <Style x:Key="GhostBtn" TargetType="Button" BasedOn="{StaticResource PillBtn}">
            <Setter Property="Background" Value="Transparent"/>
            <Setter Property="Foreground" Value="#8EA39A"/>
            <Setter Property="Padding" Value="5,1"/>
        </Style>
    </Window.Resources>

    <Border Background="#F5151C19" BorderBrush="#2B3933" BorderThickness="1" CornerRadius="10" Margin="8">
        <Border.Effect>
            <DropShadowEffect BlurRadius="14" ShadowDepth="3" Opacity="0.32" Color="#000000"/>
        </Border.Effect>
        <Grid>
            <!-- 收起态：极简深色单行胶囊 -->
            <StackPanel x:Name="SingleBar" Orientation="Horizontal" VerticalAlignment="Center" Margin="8,6,6,6">
                <Button x:Name="BtnPrev" Content="▲" Style="{StaticResource PillBtn}" Width="22" Height="22" Padding="0" FontSize="8" Foreground="#9AB0A6" Margin="0,0,3,0"/>
                <Button x:Name="BtnNext" Content="▼" Style="{StaticResource PillBtn}" Width="22" Height="22" Padding="0" FontSize="8" Foreground="#9AB0A6" Margin="0,0,8,0"/>
                <Ellipse x:Name="StatusDot" Width="7" Height="7" Fill="#34D399" Margin="0,0,6,0" VerticalAlignment="Center"/>
                <TextBlock x:Name="TxtName" Text="连接中…" FontSize="12.5" FontWeight="SemiBold"
                           Foreground="#F2F7F4" VerticalAlignment="Center" MaxWidth="130" TextTrimming="CharacterEllipsis"/>
                <TextBlock x:Name="TxtQuota" Text="" FontSize="12.5" FontWeight="Bold"
                           Foreground="#CFE0D9" VerticalAlignment="Center" Margin="8,0,0,0"/>
                <Border x:Name="AlertBadge" Background="#3B1D20" CornerRadius="5" Padding="7,2"
                        Margin="8,0,0,0" Visibility="Collapsed" VerticalAlignment="Center">
                    <TextBlock x:Name="TxtAlert" Text="" FontSize="11" FontWeight="SemiBold" Foreground="#F87171"/>
                </Border>
                <Button x:Name="BtnExpand" Content="展开" Style="{StaticResource PillBtn}" Height="23" Margin="10,0,2,0"/>
                <Button x:Name="BtnCloseS" Content="×" Style="{StaticResource GhostBtn}" Width="22" Height="23" FontSize="13"/>
            </StackPanel>

            <!-- 展开态：次级弹窗三列 N 行 -->
            <StackPanel x:Name="ExpandedPanel" Visibility="Collapsed" Width="378">
                <DockPanel Margin="12,9,8,9" Background="Transparent">
                    <StackPanel Orientation="Horizontal" VerticalAlignment="Center">
                        <Ellipse x:Name="PanelDot" Width="7" Height="7" Fill="#34D399" Margin="0,0,6,0" VerticalAlignment="Center"/>
                        <TextBlock x:Name="TxtPanelTitle" Text="全部店铺" FontSize="12.5" FontWeight="Bold" Foreground="#F2F7F4"/>
                        <TextBlock x:Name="TxtSync" Text="" FontSize="10.5" Foreground="#8EA39A" Margin="8,2,0,0"/>
                    </StackPanel>
                    <StackPanel Orientation="Horizontal" HorizontalAlignment="Right">
                        <Button x:Name="BtnCollapse" Content="收起" Style="{StaticResource PillBtn}" Height="24" Margin="0,0,5,0"/>
                        <Button x:Name="BtnBoard" Content="看板" Style="{StaticResource PrimaryBtn}" Height="24" Margin="0,0,3,0"/>
                        <Button x:Name="BtnCloseE" Content="×" Style="{StaticResource GhostBtn}" Width="22" Height="24" FontSize="13"/>
                    </StackPanel>
                </DockPanel>
                <Border Height="1" Background="#222E29"/>
                <Grid Background="#1D2723">
                    <Grid.ColumnDefinitions>
                        <ColumnDefinition Width="*"/>
                        <ColumnDefinition Width="106"/>
                        <ColumnDefinition Width="78"/>
                    </Grid.ColumnDefinitions>
                    <TextBlock Grid.Column="0" Text="店铺名" FontSize="11" FontWeight="SemiBold" Foreground="#8EA39A" Margin="12,6,4,6"/>
                    <TextBlock Grid.Column="1" Text="花费 / 额度" FontSize="11" FontWeight="SemiBold" Foreground="#8EA39A" HorizontalAlignment="Right" Margin="4,6"/>
                    <TextBlock Grid.Column="2" Text="冷启动超单" FontSize="11" FontWeight="SemiBold" Foreground="#8EA39A" HorizontalAlignment="Right" Margin="4,6,12,6"/>
                </Grid>
                <Border Height="1" Background="#222E29"/>
                <ScrollViewer MaxHeight="320" VerticalScrollBarVisibility="Auto">
                    <StackPanel x:Name="RowsHost" Margin="0,0,0,6"/>
                </ScrollViewer>
            </StackPanel>
        </Grid>
    </Border>
</Window>
"@

$reader = New-Object System.Xml.XmlNodeReader $xaml
$win = [Windows.Markup.XamlReader]::Load($reader)

$StatusDot     = $win.FindName('StatusDot')
$PanelDot      = $win.FindName('PanelDot')
$SingleBar     = $win.FindName('SingleBar')
$ExpandedPanel = $win.FindName('ExpandedPanel')
$BtnPrev       = $win.FindName('BtnPrev')
$BtnNext       = $win.FindName('BtnNext')
$TxtName       = $win.FindName('TxtName')
$TxtQuota      = $win.FindName('TxtQuota')
$AlertBadge    = $win.FindName('AlertBadge')
$TxtAlert      = $win.FindName('TxtAlert')
$BtnExpand     = $win.FindName('BtnExpand')
$BtnCloseS     = $win.FindName('BtnCloseS')
$TxtPanelTitle = $win.FindName('TxtPanelTitle')
$TxtSync       = $win.FindName('TxtSync')
$BtnCollapse   = $win.FindName('BtnCollapse')
$BtnBoard      = $win.FindName('BtnBoard')
$BtnCloseE     = $win.FindName('BtnCloseE')
$RowsHost      = $win.FindName('RowsHost')

$workArea = [System.Windows.SystemParameters]::WorkArea
$win.Left = [Math]::Max(20, $workArea.Right - 360)
$win.Top  = 60

$win.Add_MouseLeftButtonDown({
    if ($_.ButtonState -eq 'Pressed') {
        try { $win.DragMove() } catch {}
    }
})

$state = @{
    Expanded       = $false
    Connected      = $false
    SyncTime       = ''
    Shops          = @()
    SelectedMallId = $null
    UserPicked     = $false
}

$levelOrder = @{ 'none' = 0; 'info' = 1; 'warn' = 2; 'critical' = 3; 'emergency' = 4 }
$brushConverter = New-Object System.Windows.Media.BrushConverter
function Get-Brush($hex) { return $brushConverter.ConvertFromString($hex) }

function Format-ShortNum($cents) {
    if ($null -eq $cents) { return '—' }
    $v = [double]$cents / 100.0
    if ($v -eq [Math]::Floor($v)) { return ([int64]$v).ToString() }
    return ($v.ToString('0.##'))
}

function Get-ColdOver($shop) {
    $cnt = 0
    if ($shop.alerts) {
        foreach ($a in $shop.alerts) {
            if ($a.rule_type -eq 'cold_start_orders') { $cnt++ }
        }
    }
    return $cnt
}

function Get-ShopName($shop) {
    if ($shop.shop_alias) { return [string]$shop.shop_alias }
    return "店铺 $($shop.mall_id)"
}

function Get-ShopQuota($shop) {
    if ($shop.budget_state -eq 'disabled') { return @('未开启', 'normal') }
    $s = $shop.spend_cents
    $c = $shop.budget_limit_cents
    if ($null -eq $s) { return @('—', 'normal') }
    $txt = if ($c -and [double]$c -gt 0) { "$(Format-ShortNum $s)/$(Format-ShortNum $c)" } else { Format-ShortNum $s }
    $st = 'normal'
    if ($shop.budget_state -eq 'active' -and $c -and [double]$c -gt 0) {
        $warnPct = if ($shop.budget_warn_pct) { [double]$shop.budget_warn_pct } else { 80.0 }
        if ([double]$s -ge [double]$c -or $shop.is_over_deducted) { $st = 'over' }
        elseif (([double]$s * 10000.0 / [double]$c) -ge ($warnPct * 100.0)) { $st = 'near' }
    }
    return @($txt, $st)
}

function Pick-Shop {
    $shops = $state.Shops
    if (-not $shops -or $shops.Count -eq 0) { return $null }
    if ($state.UserPicked -and $null -ne $state.SelectedMallId) {
        foreach ($s in $shops) { if ($s.mall_id -eq $state.SelectedMallId) { return $s } }
    }
    foreach ($s in $shops) {
        if ((Get-ColdOver $s) -gt 0) { $state.SelectedMallId = $s.mall_id; return $s }
    }
    foreach ($s in $shops) {
        if ($s.mall_id -eq $state.SelectedMallId) { return $s }
    }
    $chosen = $shops[(Get-Random -Minimum 0 -Maximum $shops.Count)]
    $state.SelectedMallId = $chosen.mall_id
    return $chosen
}

function Render-UI {
    if (-not $state.Expanded) {
        $SingleBar.Visibility = 'Visible'
        $ExpandedPanel.Visibility = 'Collapsed'
        if (-not $state.Connected) {
            $StatusDot.Fill = Get-Brush '#F87171'
            $TxtName.Text = '服务未连接'
            $TxtName.Foreground = Get-Brush '#F87171'
            $TxtQuota.Text = ''
            $AlertBadge.Visibility = 'Collapsed'
            return
        }
        $shop = Pick-Shop
        if ($null -eq $shop) {
            $StatusDot.Fill = Get-Brush '#8EA39A'
            $TxtName.Text = '暂无监控店铺'
            $TxtName.Foreground = Get-Brush '#8EA39A'
            $TxtQuota.Text = ''
            $AlertBadge.Visibility = 'Collapsed'
            return
        }
        $q = Get-ShopQuota $shop
        $overCold = Get-ColdOver $shop
        $th = if ($shop.default_order_threshold) { [int]$shop.default_order_threshold } else { 5 }
        $dotHex = if ($overCold -gt 0 -or $q[1] -eq 'over') { '#F87171' } elseif ($q[1] -eq 'near') { '#FBBF24' } else { '#34D399' }
        $StatusDot.Fill = Get-Brush $dotHex
        $TxtName.Text = Get-ShopName $shop
        $TxtName.Foreground = Get-Brush '#F2F7F4'
        $TxtQuota.Text = $q[0]
        $TxtQuota.Foreground = Get-Brush ($(if ($q[1] -eq 'over') { '#F87171' } elseif ($q[1] -eq 'near') { '#FBBF24' } else { '#CFE0D9' }))
        if ($overCold -gt 0) {
            $TxtAlert.Text = "冷启动 $overCold 条超${th}单"
            $AlertBadge.Visibility = 'Visible'
        } else {
            $AlertBadge.Visibility = 'Collapsed'
        }
        return
    }

    $SingleBar.Visibility = 'Collapsed'
    $ExpandedPanel.Visibility = 'Visible'
    $shops = $state.Shops
    $hasHot = $false
    foreach ($s in $shops) { if ((Get-ColdOver $s) -gt 0) { $hasHot = $true; break } }
    $PanelDot.Fill = Get-Brush ($(if (-not $state.Connected -or $hasHot) { '#F87171' } else { '#34D399' }))
    $TxtPanelTitle.Text = "全部店铺 · $($shops.Count)"
    $TxtSync.Text = "$(if ($state.Connected) { '同步 ' } else { '断线 ' })$($state.SyncTime)"

    $RowsHost.Children.Clear()
    if (-not $shops -or $shops.Count -eq 0) {
        $empty = New-Object System.Windows.Controls.TextBlock
        $empty.Text = if ($state.Connected) { '暂无监控店铺' } else { '服务中断，等待重连' }
        $empty.Foreground = Get-Brush '#8EA39A'
        $empty.FontSize = 11.5
        $empty.HorizontalAlignment = 'Center'
        $empty.Margin = New-Object System.Windows.Thickness(0, 18, 0, 18)
        $RowsHost.Children.Add($empty) | Out-Null
        return
    }

    $idx = 0
    foreach ($shop in $shops) {
        $overCold = Get-ColdOver $shop
        $q = Get-ShopQuota $shop
        $rowBorder = New-Object System.Windows.Controls.Border
        $rowBorder.BorderBrush = Get-Brush '#222E29'
        $rowBorder.BorderThickness = New-Object System.Windows.Thickness(0, 0, 0, 1)
        $bgHex = if ($overCold -gt 0) { '#2B191B' } elseif ($idx % 2 -eq 0) { '#151C19' } else { '#19221E' }
        $rowBorder.Background = Get-Brush $bgHex
        $idx++

        $g = New-Object System.Windows.Controls.Grid
        $c0 = New-Object System.Windows.Controls.ColumnDefinition; $c0.Width = New-Object System.Windows.GridLength(1, 'Star')
        $c1 = New-Object System.Windows.Controls.ColumnDefinition; $c1.Width = New-Object System.Windows.GridLength(106)
        $c2 = New-Object System.Windows.Controls.ColumnDefinition; $c2.Width = New-Object System.Windows.GridLength(78)
        $g.ColumnDefinitions.Add($c0); $g.ColumnDefinitions.Add($c1); $g.ColumnDefinitions.Add($c2)

        $t0 = New-Object System.Windows.Controls.TextBlock
        $t0.Text = Get-ShopName $shop
        $t0.FontSize = 12
        $t0.FontWeight = if ($overCold -gt 0) { 'SemiBold' } else { 'Normal' }
        $t0.Foreground = Get-Brush '#F2F7F4'
        $t0.TextTrimming = 'CharacterEllipsis'
        $t0.Margin = New-Object System.Windows.Thickness(12, 7, 4, 7)
        [System.Windows.Controls.Grid]::SetColumn($t0, 0)

        $t1 = New-Object System.Windows.Controls.TextBlock
        $t1.Text = $q[0]
        $t1.FontSize = 12
        $t1.FontWeight = if ($q[1] -ne 'normal') { 'Bold' } else { 'Normal' }
        $t1.Foreground = Get-Brush ($(if ($q[1] -eq 'over') { '#F87171' } elseif ($q[1] -eq 'near') { '#FBBF24' } else { '#CFE0D9' }))
        $t1.HorizontalAlignment = 'Right'
        $t1.Margin = New-Object System.Windows.Thickness(4, 7, 4, 7)
        [System.Windows.Controls.Grid]::SetColumn($t1, 1)

        $g.Children.Add($t0) | Out-Null
        $g.Children.Add($t1) | Out-Null

        if ($overCold -gt 0) {
            $b = New-Object System.Windows.Controls.Border
            $b.Background = Get-Brush '#3B1D20'
            $b.CornerRadius = New-Object System.Windows.CornerRadius(9)
            $b.Padding = New-Object System.Windows.Thickness(7, 1, 7, 1)
            $b.HorizontalAlignment = 'Right'
            $b.VerticalAlignment = 'Center'
            $b.Margin = New-Object System.Windows.Thickness(4, 4, 12, 4)
            $t2 = New-Object System.Windows.Controls.TextBlock
            $t2.Text = "$overCold 条"
            $t2.FontSize = 11
            $t2.FontWeight = 'Bold'
            $t2.Foreground = Get-Brush '#F87171'
            $b.Child = $t2
            [System.Windows.Controls.Grid]::SetColumn($b, 2)
            $g.Children.Add($b) | Out-Null
        } else {
            $t2 = New-Object System.Windows.Controls.TextBlock
            $t2.Text = '0'
            $t2.FontSize = 12
            $t2.Foreground = Get-Brush '#8EA39A'
            $t2.HorizontalAlignment = 'Right'
            $t2.Margin = New-Object System.Windows.Thickness(4, 7, 12, 7)
            [System.Windows.Controls.Grid]::SetColumn($t2, 2)
            $g.Children.Add($t2) | Out-Null
        }

        $rowBorder.Child = $g
        $RowsHost.Children.Add($rowBorder) | Out-Null
    }
}

function Fetch-Data {
    try {
        $headers = @{}
        if ($token) { $headers['Authorization'] = "Bearer $token" }
        $resp = Invoke-RestMethod -Uri "$baseUrl/api/summary" -Headers $headers -TimeoutSec 3
        $state.Connected = [bool]$resp.ok
        $arr = @()
        if ($resp.shops) { $arr = @($resp.shops) }
        $state.Shops = @($arr | Sort-Object -Property @{Expression={ Get-ColdOver $_ }; Descending=$true}, @{Expression={ $sv = [string]$_.severity; if ($levelOrder.ContainsKey($sv)) { $levelOrder[$sv] } else { 0 } }; Descending=$true})
        if ($resp.now) {
            $sec = [int64]([Math]::Floor([double]$resp.now / 1000.0) + 8 * 3600) % 86400
            $hh = [int][Math]::Floor($sec / 3600)
            $mm = [int][Math]::Floor(($sec % 3600) / 60)
            $ss = [int]($sec % 60)
            $state.SyncTime = ('{0:D2}:{1:D2}:{2:D2}' -f $hh, $mm, $ss)
        }
    } catch {
        $state.Connected = $false
    }
    Render-UI
}

function Step-Shop($delta) {
    $shops = $state.Shops
    if (-not $shops -or $shops.Count -le 1) { return }
    $cur = Pick-Shop
    $idx = 0
    for ($i = 0; $i -lt $shops.Count; $i++) {
        if ($shops[$i].mall_id -eq $cur.mall_id) { $idx = $i; break }
    }
    $nxt = $shops[(($idx + $delta + $shops.Count) % $shops.Count)]
    $state.SelectedMallId = $nxt.mall_id
    $state.UserPicked = $true
    Render-UI
}

$BtnPrev.Add_Click({ Step-Shop -1 })
$BtnNext.Add_Click({ Step-Shop 1 })
$BtnExpand.Add_Click({ $state.Expanded = $true; Render-UI })
$BtnCollapse.Add_Click({ $state.Expanded = $false; Render-UI })
$BtnBoard.Add_Click({ Start-Process "$baseUrl/" })
$closeAction = {
    if (Test-Path $pidFile) { Remove-Item $pidFile -Force -ErrorAction SilentlyContinue }
    $win.Close()
}
$BtnCloseS.Add_Click($closeAction)
$BtnCloseE.Add_Click($closeAction)

$timer = New-Object System.Windows.Threading.DispatcherTimer
$timer.Interval = [TimeSpan]::FromSeconds(5)
$timer.Add_Tick({ Fetch-Data })
$timer.Start()

Fetch-Data
$win.ShowDialog() | Out-Null
if (Test-Path $pidFile) { Remove-Item $pidFile -Force -ErrorAction SilentlyContinue }
