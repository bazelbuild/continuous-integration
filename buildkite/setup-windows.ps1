## Stop on action error.
$ErrorActionPreference = "Stop"
$ConfirmPreference = "None"

## Use only the global PATH, not any user-specific bits.
$env:PATH = [Environment]::GetEnvironmentVariable("PATH", "Machine")

## Load PowerShell support for ZIP files.
Add-Type -AssemblyName "System.IO.Compression.FileSystem"

## Use TLS1.2 for HTTPS (fixes an issue where later steps can't connect to github.com)
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Write-SerialLog($msg) {
    $port = New-Object System.IO.Ports.SerialPort COM1,9600,None,8,one
    try {
        $port.Open()
        foreach ($line in ($msg -split "`r?`n")) {
            $port.WriteLine("[setup-windows.ps1]: $line")
        }
    } finally {
        if ($port.IsOpen) {
            $port.Close()
        }
    }
}

function Write-SerialLogFileTail($pattern, $tailLines = 40) {
    $file = Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
    if (-not $file) {
        return
    }
    $queue = New-Object 'System.Collections.Generic.Queue[string]'
    $fs = [System.IO.File]::Open(
        $file.FullName,
        [System.IO.FileMode]::Open,
        [System.IO.FileAccess]::Read,
        [System.IO.FileShare]::ReadWrite
    )
    try {
        $sr = New-Object System.IO.StreamReader($fs)
        try {
            while (($line = $sr.ReadLine()) -ne $null) {
                if ($queue.Count -ge $tailLines) {
                    $null = $queue.Dequeue()
                }
                $queue.Enqueue($line)
            }
        } finally {
            $sr.Dispose()
        }
    } finally {
        $fs.Dispose()
    }
    if ($queue.Count -gt 0) {
        $tail = ($queue.ToArray() -join "`n")
        Write-SerialLog "--- Tail of $($file.FullName) ---`n$tail"
    }
}

trap {
    $err = $_
    $lineNum = $err.InvocationInfo.ScriptLineNumber
    $lineText = if ($err.InvocationInfo.Line) { $err.InvocationInfo.Line.Trim() } else { "" }
    Write-SerialLog "ERROR: setup-windows.ps1 failed at line ${lineNum}: $($err.Exception.Message)"
    if ($lineText) {
        Write-SerialLog "ERROR: Failing command: $lineText"
    }
    try {
        Write-SerialLogFileTail "c:\setup-stderr-*.log" 40
        Write-SerialLogFileTail "c:\setup-stdout-*.log" 40
    } catch {
        Write-SerialLog "ERROR: Failed to read setup logs: $($_.Exception.Message)"
    }
    Write-SerialLog "FATAL: setup-windows.ps1 aborted."
    exit 1
}

## If choco is already installed, this is the second time the VM starts up (or an incremental image refresh),
## refresh the Git mirrors, run GCESysprep, and then shutdown.
function Sanitize-GitMirrors($mirrorRoot) {
    if (-not (Test-Path $mirrorRoot)) {
        return
    }
    $reparse = Get-ChildItem -Path $mirrorRoot -Recurse -Force -Attributes ReparsePoint -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($reparse) {
        throw "Symlinks or reparse points found in ${mirrorRoot}; aborting."
    }
    Get-ChildItem -Path $mirrorRoot -Directory -ErrorAction SilentlyContinue | ForEach-Object {
        $hooksDir = Join-Path $_.FullName "hooks"
        if (Test-Path $hooksDir) { Remove-Item -Recurse -Force $hooksDir }
        $cfgPath = Join-Path $_.FullName "config"
        if (Test-Path $cfgPath) {
            $remoteUrl = (& git config --file $cfgPath --get remote.origin.url 2>$null)
            $safeCfg = "[core]`n`trepositoryformatversion = 0`n`tfilemode = false`n`tbare = true`n[pack]`n`tcompression = 9`n"
            [System.IO.File]::WriteAllText($cfgPath, $safeCfg)
            if ($remoteUrl -match '^(https://|git@[A-Za-z0-9][A-Za-z0-9._-]*:)') {
                & git config --file $cfgPath -- remote.origin.url $remoteUrl
                & git config --file $cfgPath -- remote.origin.fetch "+refs/heads/*:refs/heads/*"
            }
        }
    }
}

function Disable-AutomaticWindowsUpdates {
    Write-SerialLog "Disabling automatic Windows Updates..."
    $wuAuKey = "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU"
    # Even when this policy key is absent, Windows Update defaults to enabled, so
    # create the key (without wiping it if present) before setting NoAutoUpdate=1.
    if (-not (Test-Path -Path $wuAuKey)) {
        New-Item -Path $wuAuKey -Force | Out-Null
    }
    New-ItemProperty -Path $wuAuKey -Name "NoAutoUpdate" -Value 1 -PropertyType DWord -Force | Out-Null
    foreach ($name in @("AUOptions", "ScheduledInstallDay", "ScheduledInstallTime")) {
        if ($null -ne (Get-ItemProperty -Path $wuAuKey -Name $name -ErrorAction SilentlyContinue)) {
            Remove-ItemProperty -Path $wuAuKey -Name $name -Force
        }
    }
}

if (Get-Command choco -ErrorAction SilentlyContinue) {
    Write-SerialLog "choco is already installed, refreshing Git mirrors, running GCESysprep and then shutdown..."
    Disable-AutomaticWindowsUpdates
    $mirror_root = "c:\buildkite\bazelbuild"
    if (Test-Path $mirror_root) {
        Sanitize-GitMirrors $mirror_root
        $repos = @(Get-ChildItem -Path $mirror_root -Directory)
        $batchSize = 8
        for ($i = 0; $i -lt $repos.Count; $i += $batchSize) {
            $end = [Math]::Min($i + $batchSize - 1, $repos.Count - 1)
            $procs = @()
            foreach ($repo in $repos[$i..$end]) {
                $dir = $repo.FullName
                & git -c safe.bareRepository=all -c core.fsmonitor=false -c core.sshCommand=false --git-dir="$dir" config -- remote.origin.fetch "+refs/heads/*:refs/heads/*"
                $procs += Start-Process -FilePath "git.exe" -ArgumentList "-c safe.bareRepository=all -c core.fsmonitor=false -c core.sshCommand=false --git-dir=`"$dir`" fetch --prune --tags origin" -NoNewWindow -PassThru
            }
            if ($procs.Count -gt 0) {
                $procs | Wait-Process
            }
        }
        $bazel_mirror = "$mirror_root\https---github-com-bazelbuild-bazel-git"
        if (Test-Path $bazel_mirror) {
            Write-SerialLog "Pre-warming / refreshing Bazel repository cache..."
            $repo_cache = "c:\buildkite\bazeltest_repo_cache"
            $fetch_exit = -1
            $ErrorActionPreference = "Continue"
            Remove-Item "c:\temp\bazel", "c:\temp\bazel_root" -Recurse -Force -ErrorAction Ignore
            & git clone $bazel_mirror "c:\temp\bazel"
            if (Test-Path "c:\temp\bazel") {
                Push-Location "c:\temp\bazel"
                try {
                    $global:LASTEXITCODE = -1
                    & c:\bazel\bazel.exe --batch --output_user_root="c:\temp\bazel_root" fetch --repository_cache="$repo_cache" '--repo_contents_cache=' //src:bazel.exe //src:test_repos
                    $fetch_exit = $global:LASTEXITCODE
                } finally {
                    Pop-Location
                }
            }
            $cache_mb = 0
            if (Test-Path $repo_cache) {
                $bytes = (Get-ChildItem -Path $repo_cache -Recurse -File -ErrorAction Ignore | Measure-Object -Property Length -Sum).Sum
                if ($bytes) {
                    $cache_mb = [Math]::Round($bytes / 1MB, 1)
                }
            }
            Remove-Item "c:\temp\bazel", "c:\temp\bazel_root" -Recurse -Force -ErrorAction Ignore
            $ErrorActionPreference = "Stop"
            if ($fetch_exit -ne 0) {
                throw "Bazel repository cache warm-up failed (exit $fetch_exit)"
            }
            Write-SerialLog "Bazel repository cache warm-up succeeded (exit 0), cache size: $cache_mb MB"
        }
    }
    if (Get-LocalGroupMember -Group "Administrators" -Member "b" -ErrorAction SilentlyContinue) {
        Remove-LocalGroupMember -Group "Administrators" -Member "b"
    }
    Import-Module NTFSSecurity
    Add-NTFSAccess -Path "C:\buildkite" -Account "b" -AccessRights FullControl
    if (Test-Path "C:\temp") {
        Add-NTFSAccess -Path "C:\temp" -Account "b" -AccessRights FullControl
    }
    GCESysprep
    exit 0
}

Write-SerialLog "Starting to setup windows... This could take up to one hour, check C:/setup-stdout.log on the VM for progress."

## Create C:\temp
Write-Host "Creating temporary folder C:\temp..."
if (-Not (Test-Path "c:\temp")) {
    New-Item "c:\temp" -ItemType "directory"
}
[Environment]::SetEnvironmentVariable("TEMP", "C:\temp", "Machine")
[Environment]::SetEnvironmentVariable("TMP", "C:\temp", "Machine")
[Environment]::SetEnvironmentVariable("TEMP", "C:\temp", "User")
[Environment]::SetEnvironmentVariable("TMP", "C:\temp", "User")
$env:TEMP = [Environment]::GetEnvironmentVariable("TEMP", "Machine")
$env:TMP = [Environment]::GetEnvironmentVariable("TMP", "Machine")

## Disable Windows Firewall.
Write-Host "Disabling Windows Firewall..."
# Achtung: Set-NetFirewallProfile's parameter types are a bit special.
# "-Profile" doesn't want a String, and "-Enabled" doesn't want a Boolean, so
# don't quote the first one and don't use $false for the second one...
Set-NetFirewallProfile -Profile Domain,Public,Private -Enabled False

## Disable Windows Defender.
Write-Host "Disabling Windows Defender..."
Set-MpPreference -DisableRealtimeMonitoring $true
Set-MpPreference -DisableBehaviorMonitoring $true
Uninstall-WindowsFeature -Name "Windows-Defender"

## Set system timezone.
Write-Host "Setting timezone..."
Set-TimeZone "W. Europe Standard Time"

## Enable developer mode.
Write-Host "Enabling developer mode..."
& reg add "HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock" /t REG_DWORD /f /v "AllowDevelopmentWithoutDevLicense" /d "1"

## Enable long paths.
Write-Host "Enabling long paths..."
& reg add "HKEY_LOCAL_MACHINE\SYSTEM\CurrentControlSet\Control\FileSystem" /t REG_DWORD /f /v "LongPathsEnabled" /d "1"

## Enable Microsoft Updates.
Write-Host "Enabling PowerShell Gallery provider..."
Install-PackageProvider -Name NuGet -MinimumVersion 2.8.5.201 -Force
Set-PSRepository -Name PSGallery -InstallationPolicy Trusted

## Install support for managing NTFS ACLs in PowerShell.
Write-Host "Installing NTFSSecurity module..."
Install-Module NTFSSecurity

## Install Chocolatey
Write-SerialLog "Installing Chocolatey packages (curl, llvm, msys2)..."
Write-Host "Installing Chocolatey..."
# Chocolatey adds "C:\ProgramData\chocolatey\bin" to global PATH.
Invoke-Expression ((New-Object Net.WebClient).DownloadString("https://chocolatey.org/install.ps1"))
& choco feature enable -n allowGlobalConfirmation
$env:PATH = [Environment]::GetEnvironmentVariable("PATH", "Machine")

## Install curl
Write-Host "Installing curl..."
# FYI: choco installs curl.exe in C:\ProgramData\chocolatey\bin (which is on the PATH).
& choco install curl

## Install LLVM/Clang
Write-Host "Installing llvm..."
# FYI: choco installs clang in C:\Program Files\LLVM\bin (which is not on the PATH).
& choco install llvm
[Environment]::SetEnvironmentVariable("BAZEL_LLVM", "C:\Program Files\LLVM", "Machine")
$env:BAZEL_LLVM = [Environment]::GetEnvironmentVariable("BAZEL_LLVM", "Machine")

## Install MSYS2
Write-Host "Installing MSYS2..."
& choco install msys2
$env:PATH = [Environment]::GetEnvironmentVariable("PATH", "Machine") + ";C:\tools\msys64\usr\bin;C:\tools\msys64\mingw64\bin"
[Environment]::SetEnvironmentVariable("PATH", $env:PATH, "Machine")

[Environment]::SetEnvironmentVariable("BAZEL_SH", "C:\tools\msys64\usr\bin\bash.exe", "Machine")
$env:BAZEL_SH = [Environment]::GetEnvironmentVariable("BAZEL_SH", "Machine")
Set-Alias bash "c:\tools\msys64\usr\bin\bash.exe"

## Install MSYS2 packages required by Bazel.
Write-SerialLog "Updating MSYS2 packages with pacman..."
Write-Host "Installing required MSYS2 packages..."
& bash -lc "pacman --noconfirm -Syuu"
& bash -lc "pacman --noconfirm --needed -S curl zip unzip gcc tar diffutils patch perl mingw-w64-x86_64-gcc ed"

## Install Git for Windows.
Write-SerialLog "Installing Git for Windows..."
Write-Host "Installing Git for Windows..."
# FYI: choco adds "C:\Program Files\Git\cmd" to global PATH.
& choco install git --params "'/GitOnlyOnPath'"
$env:PATH = [Environment]::GetEnvironmentVariable("PATH", "Machine")
# Don't convert the line endings when cloning the repository because that could break some tests
& git config --system core.autocrlf false
# Turn on long path support on Windows
& git config --system core.longpaths true

# Function to install Azul Zulu JDK
function InstallAzulZuluJDK($filename, $rootPath) {
    $url = "https://cdn.azul.com/zulu/bin/${filename}"
    $zip = "c:\temp\${filename}"
    $extractedPath = "c:\temp\" + [IO.Path]::GetFileNameWithoutExtension($zip)
    $destination = "${rootPath}"

    (New-Object Net.WebClient).DownloadFile($url, $zip)
    [System.IO.Compression.ZipFile]::ExtractToDirectory($zip, "c:\temp")
    Move-Item $extractedPath -Destination $destination
    Remove-Item $zip
}

## Install Azul Zulu JDK 11
Write-SerialLog "Installing Azul Zulu JDKs (11, 21)..."
Write-Host "Installing Azul Zulu JDK 11..."
InstallAzulZuluJDK "zulu11.52.13-ca-jdk11.0.13-win_x64.zip" "c:\openjdk11"

## Install Azul Zulu JDK 21
Write-Host "Installing Azul Zulu JDK 21..."
InstallAzulZuluJDK "zulu21.28.85-ca-jdk21.0.0-win_x64.zip" "c:\openjdk21"

## Set default JDK to Zulu 21
$jdk_root = "c:\openjdk21"
$env:PATH = [Environment]::GetEnvironmentVariable("PATH", "Machine") + ";${jdk_root}\bin"
[Environment]::SetEnvironmentVariable("PATH", $env:PATH, "Machine")
$env:JAVA_HOME = $jdk_root
[Environment]::SetEnvironmentVariable("JAVA_HOME", $env:JAVA_HOME, "Machine")

## Install Visual C++ 2017 Build Tools.
Write-SerialLog "Installing Visual C++ 2017 Build Tools..."
Write-Host "Installing Visual C++ 2017 Build Tools..."
& choco install visualstudio2017buildtools
& choco install visualstudio2017-workload-vctools --params "--add Microsoft.VisualStudio.Component.VC.Tools.ARM --add Microsoft.VisualStudio.Component.VC.Tools.ARM64"

## Install Visual C++ 2019 Build Tools.
Write-SerialLog "Installing Visual C++ 2019 Build Tools..."
Write-Host "Installing Visual C++ 2019 Build Tools..."
& choco install visualstudio2019buildtools
& choco install visualstudio2019-workload-vctools --params "--add Microsoft.VisualStudio.Component.VC.Tools.ARM --add Microsoft.VisualStudio.Component.VC.Tools.ARM64"

## Install Visual C++ 2022 Build Tools.
Write-SerialLog "Installing Visual C++ 2022 Build Tools..."
Write-Host "Installing Visual C++ 2022 Build Tools..."
$tool_version="14.39.17.9."
& choco install visualstudio2022buildtools
# & choco install visualstudio2022-workload-vctools --params "--add Microsoft.VisualStudio.Component.VC.Tools.ARM --add Microsoft.VisualStudio.Component.VC.Tools.ARM64"
& choco install visualstudio2022-workload-vctools --params "--add Microsoft.VisualStudio.Component.VC.${tool_version}x86.x64 --add Microsoft.VisualStudio.Component.VC.${tool_version}ARM --add Microsoft.VisualStudio.Component.VC.${tool_version}ARM64"

## Prevent mysteirous failure caused by newer version of MSVC (14.40.33810). See https://github.com/bazelbuild/bazel/issues/22656
## Remove directories under C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Tools\MSVC that don't match the specified version.
$versionPrefix = "14.39" # The installed version doesn't match the version in the component name, so we need to use a substring match.
$msvcPath = "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Tools\MSVC"
$directories = Get-ChildItem -Path $msvcPath -Directory | Where-Object { $_.Name -notlike "$versionPrefix*" }
foreach ($directory in $directories) {
    $directoryPath = Join-Path -Path $msvcPath -ChildPath $directory.Name
    Write-Host "Deleting $directoryPath"
    Remove-Item -Path $directoryPath -Recurse -Force
}

[Environment]::SetEnvironmentVariable("BAZEL_VC", "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC", "Machine")
$env:BAZEL_VC = [Environment]::GetEnvironmentVariable("BAZEL_VC", "Machine")

## Install Python3
Write-SerialLog "Installing Python 3 and packages..."
Write-Host "Installing Python 3..."
& choco install python312 --params "/InstallDir:C:\python3"
$env:PATH = [Environment]::GetEnvironmentVariable("PATH", "Machine")
New-Item -ItemType SymbolicLink -Path "C:\python3\python3.exe" -Target "C:\python3\python.exe"

## Install a couple of Python modules required by TensorFlow.
Write-Host "Updating Python package management tools..."
& "C:\Python3\python.exe" -m pip install --upgrade pip setuptools wheel

Write-Host "Installing Python packages..."
& "C:\Python3\Scripts\pip.exe" install --upgrade `
    autograd `
    numpy `
    portpicker `
    protobuf `
    pyreadline3 `
    six `
    requests `
    pyyaml `
    keras_applications `
    keras_preprocessing `
    pywin32

## Get the latest release version number of Bazelisk.
Write-Host "Grabbing latest Bazelisk version number from GitHub..."
$url = "https://github.com/bazelbuild/bazelisk/releases/latest"
$req = [system.Net.HttpWebRequest]::Create($url)
$res = $req.getresponse()
$res.Close()
$bazelisk_version = $res.ResponseUri.AbsolutePath.TrimStart("/bazelbuild/bazelisk/releases/tag/")

## Download the latest Bazelisk.
Write-Host "Downloading Bazelisk ${bazelisk_version}..."
$bazelisk_url = "https://github.com/bazelbuild/bazelisk/releases/download/${bazelisk_version}/bazelisk-windows-amd64.exe"
New-Item "c:\bazel" -ItemType "directory" -Force
(New-Object Net.WebClient).DownloadFile($bazelisk_url, "c:\bazel\bazel.exe")
$env:PATH = [Environment]::GetEnvironmentVariable("PATH", "Machine") + ";c:\bazel"
[Environment]::SetEnvironmentVariable("PATH", $env:PATH, "Machine")

## Download the Android NDK r15c and install into C:\android-ndk\r15c.
Write-Host "Installing Android NDK r15c..."
$android_ndk_url = "https://dl.google.com/android/repository/android-ndk-r15c-windows-x86_64.zip"
$android_ndk_zip = "c:\temp\android_ndk.zip"
$android_ndk_root = "c:\android_ndk"
New-Item $android_ndk_root -ItemType "directory" -Force
(New-Object Net.WebClient).DownloadFile($android_ndk_url, $android_ndk_zip)
[System.IO.Compression.ZipFile]::ExtractToDirectory($android_ndk_zip, $android_ndk_root)
Rename-Item "${android_ndk_root}\android-ndk-r15c" -NewName "r15c"
Remove-Item $android_ndk_zip

Write-Host "Installing Android NDK r25b..."
## Download the Android NDK r25b and install into C:\android-ndk\r25b.
$android_ndk_url = "https://dl.google.com/android/repository/android-ndk-r25b-windows.zip"
$android_ndk_zip = "c:\temp\android_ndk.zip"
$android_ndk_root = "c:\android_ndk"
New-Item $android_ndk_root -ItemType "directory" -Force
(New-Object Net.WebClient).DownloadFile($android_ndk_url, $android_ndk_zip)
[System.IO.Compression.ZipFile]::ExtractToDirectory($android_ndk_zip, $android_ndk_root)
Rename-Item "${android_ndk_root}\android-ndk-r25b" -NewName "r25b"
Remove-Item $android_ndk_zip

## Set the ANDROID_NDK_HOME environment variable to r15c.
[Environment]::SetEnvironmentVariable("ANDROID_NDK_HOME", "${android_ndk_root}\r15c", "Machine")
$env:ANDROID_NDK_HOME = [Environment]::GetEnvironmentVariable("ANDROID_NDK_HOME", "Machine")

## Download the Android SDK and install into C:\android_sdk.
$android_sdk_url = "https://dl.google.com/android/repository/commandlinetools-win-7302050_latest.zip"
$android_sdk_zip = "c:\temp\android_sdk.zip"
$android_sdk_root = "c:\android_sdk"
$android_sdk_tools_root = "c:\android_sdk\cmdline-tools"
New-Item $android_sdk_root -ItemType "directory" -Force
New-Item $android_sdk_tools_root -ItemType "directory" -Force
(New-Object Net.WebClient).DownloadFile($android_sdk_url, $android_sdk_zip)
[System.IO.Compression.ZipFile]::ExtractToDirectory($android_sdk_zip, $android_sdk_tools_root)
Rename-Item "${android_sdk_tools_root}\cmdline-tools" -NewName "latest"
[Environment]::SetEnvironmentVariable("ANDROID_HOME", $android_sdk_root, "Machine")
$env:ANDROID_HOME = [Environment]::GetEnvironmentVariable("ANDROID_HOME", "Machine")
Remove-Item $android_sdk_zip

## Accept the Android SDK license agreement.
New-Item "${android_sdk_root}\licenses" -ItemType "directory" -Force
Add-Content -Value "`nd56f5187479451eabf01fb78af6dfcb131a6481e" -Path "${android_sdk_root}\licenses\android-sdk-license" -Encoding ASCII
Add-Content -Value "`n24333f8a63b6825ea9c5514f83c2829b004d1fee" -Path "${android_sdk_root}\licenses\android-sdk-license" -Encoding ASCII
Add-Content -Value "`nd975f751698a77b662f1254ddbeed3901e976f5a" -Path "${android_sdk_root}\licenses\intel-android-extra-license" -Encoding ASCII

## Install all required Android SDK components.
& "${android_sdk_tools_root}\latest\bin\sdkmanager.bat" "platform-tools"
& "${android_sdk_tools_root}\latest\bin\sdkmanager.bat" "build-tools;36.1.0"
& "${android_sdk_tools_root}\latest\bin\sdkmanager.bat" "platforms;android-24"
& "${android_sdk_tools_root}\latest\bin\sdkmanager.bat" "platforms;android-28"
& "${android_sdk_tools_root}\latest\bin\sdkmanager.bat" "platforms;android-29"
& "${android_sdk_tools_root}\latest\bin\sdkmanager.bat" "platforms;android-30"
& "${android_sdk_tools_root}\latest\bin\sdkmanager.bat" "platforms;android-31"
& "${android_sdk_tools_root}\latest\bin\sdkmanager.bat" "platforms;android-32"
& "${android_sdk_tools_root}\latest\bin\sdkmanager.bat" "extras;android;m2repository"

## Download and unpack our Git snapshot.
Write-Host "Downloading Git snapshot..."
$bazelbuild_url = "https://storage.googleapis.com/bazel-git-mirror/bazelbuild-mirror.zip"
$bazelbuild_zip = "c:\temp\bazelbuild-mirror.zip"
$bazelbuild_root = "c:\buildkite"
(New-Object Net.WebClient).DownloadFile($bazelbuild_url, $bazelbuild_zip)
Write-Host "Unpacking Git snapshot..."
Expand-Archive -LiteralPath $bazelbuild_zip -DestinationPath $bazelbuild_root -Force
Remove-Item $bazelbuild_zip
Sanitize-GitMirrors "${bazelbuild_root}\bazelbuild"

## Download and install the Buildkite agent.
Write-SerialLog "Installing Buildkite agent and NSSM service..."
Write-Host "Grabbing latest Buildkite Agent version number from GitHub..."
$url = "https://github.com/buildkite/agent/releases/latest"
$req = [system.Net.HttpWebRequest]::Create($url)
$res = $req.getresponse()
$res.Close()
$buildkite_agent_version = $res.ResponseUri.AbsolutePath.TrimStart("/buildkite/agent/releases/tag/v")

Write-Host "Downloading Buildkite agent..."
$buildkite_agent_url = "https://github.com/buildkite/agent/releases/download/v${buildkite_agent_version}/buildkite-agent-windows-amd64-${buildkite_agent_version}.zip"
$buildkite_agent_zip = "c:\temp\buildkite-agent.zip"
$buildkite_agent_root = "c:\buildkite"
New-Item $buildkite_agent_root -ItemType "directory" -Force
(New-Object Net.WebClient).DownloadFile($buildkite_agent_url, $buildkite_agent_zip)
[System.IO.Compression.ZipFile]::ExtractToDirectory($buildkite_agent_zip, $buildkite_agent_root)
Remove-Item $buildkite_agent_zip
New-Item "${buildkite_agent_root}\hooks" -ItemType "directory" -Force
New-Item "${buildkite_agent_root}\plugins" -ItemType "directory" -Force
$env:PATH = [Environment]::GetEnvironmentVariable("PATH", "Machine") + ";${buildkite_agent_root}"
[Environment]::SetEnvironmentVariable("PATH", $env:PATH, "Machine")

## Remove empty folders (";;") from PATH.
$env:PATH = [Environment]::GetEnvironmentVariable("PATH", "Machine").replace(";;", ";")
[Environment]::SetEnvironmentVariable("PATH", $env:PATH, "Machine")

## Create an unprivileged user that we'll run the Buildkite agent as.
# The password used here is not relevant for security, as the server is behind a
# firewall blocking all incoming access and locally we run the CI jobs as that
# user anyway.
Write-Host "Creating Buildkite service user..."
$buildkite_username = "b"
$buildkite_password = "Bu1ldk1t3"
$buildkite_secure_password = ConvertTo-SecureString $buildkite_password -AsPlainText -Force
New-LocalUser -Name $buildkite_username -Password $buildkite_secure_password -UserMayNotChangePassword
Add-NTFSAccess -Path "C:\buildkite" -Account "b" -AccessRights FullControl
Add-NTFSAccess -Path "C:\temp" -Account "b" -AccessRights FullControl

## Allow the Buildkite agent to store SSH host keys in this folder.
Write-Host "Creating C:\buildkite\.ssh folder..."
New-Item "c:\buildkite\.ssh" -ItemType "directory"

Write-Host "Creating C:\buildkite\logs folder..."
New-Item "c:\buildkite\logs" -ItemType "directory"

## Create a service for the Buildkite agent.
& choco install nssm

Write-Host "Creating Buildkite Agent service..."
nssm install "buildkite-agent" `
    "c:\buildkite\buildkite-agent.exe" `
    "start"
nssm set "buildkite-agent" "AppDirectory" "c:\buildkite"
nssm set "buildkite-agent" "DisplayName" "Buildkite Agent"
nssm set "buildkite-agent" "Start" "SERVICE_DEMAND_START"
nssm set "buildkite-agent" "ObjectName" ".\${buildkite_username}" "$buildkite_password"
nssm set "buildkite-agent" "AppExit" "Default" "Exit"
nssm set "buildkite-agent" "AppStdout" "COM1"
nssm set "buildkite-agent" "AppStderr" "COM1"

## Setup pagefile.sys, because otherwise we might run out of memory.
## The JVM uses 25% of the physical RAM as its default heap size and doesn't return free memory
## to the operating system. Windows doesn't overcommit memory, so we might get "unlucky" during
## some CI runs and run out of available heap space. Setting up a pagefile.sys is a hack to give
## Windows some breathing room, while we figure out how to use a more reasonable default heap size
## in Bazel.
$pagefile = Get-WmiObject -Query "SELECT * FROM Win32_PageFileSetting";
$pagefile.InitialSize = 4 * 1024;
$pagefile.MaximumSize = 64 * 1024;
$pagefile.Put();

### Install security updates
Write-SerialLog "Installing Windows security updates..."
# 1. Install the module (if not already present in the base image)
if (-not (Get-Module -ListAvailable -Name PSWindowsUpdate)) {
    Write-Output "Installing PSWindowsUpdate module..."
    Install-PackageProvider -Name NuGet -MinimumVersion 2.8.5.201 -Force -Scope AllUsers
    Install-Module -Name PSWindowsUpdate -Force -Scope AllUsers -SkipPublisherCheck
}

# 2. Import the module
Import-Module PSWindowsUpdate

# 3. Install only 'Security Updates'
# -AcceptAll: Auto-accepts EULAs
# -IgnoreReboot: Prevents the VM from rebooting mid-script
# -MicrosoftUpdate: Checks against MS servers (useful if WSUS isn't configured)
Write-Output "Checking for and installing Security Updates..."
try {
    $Results = Get-WindowsUpdate -Install -MicrosoftUpdate -Category "Security Updates" -AcceptAll -IgnoreReboot -Verbose -ErrorAction Stop
    if ($Results) {
        Write-Output "Updates successfully staged. A reboot is required."
        $Results | Select-Object -Property KBArticleID, Title, Result
    } else {
        Write-Output "No Security Updates found."
    }
}
catch {
    Write-Error "Update failed: $_"
}

Write-Host "All done, rebooting..."

Write-SerialLog "Setup windows done, rebooting..."

Restart-Computer


