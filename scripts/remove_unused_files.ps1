#! /usr/bin/pwsh

<#
.SYNOPSIS
Removes files from the Python environment that AutoSplit never loads, so the build leaves them out.

.DESCRIPTION
PyInstaller collects every plugin of the Qt modules it bundles, and some optional libraries,
including ones AutoSplit never loads, and has no option to leave out a single file. So they are
removed from the environment itself.

Run after installing dependencies, so that running from source matches the build: code that starts
needing one of these files fails during development, not only in the build. Also run before
building, in case a package was reinstalled or upgraded since.

`uv sync --reinstall` restores them.
#>

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

$sitePackages = uv run --active --no-sync python -c "import sysconfig; print(sysconfig.get_path('purelib'))"
$qtDir = if ($IsWindows) { "$sitePackages/PySide6" } else { "$sitePackages/PySide6/Qt" }
$unusedFiles = @(
  # Qt's networking bindings. PySide6/__init__.py only imports them when a PySide6/openssl folder exists.
  # Without them, the build also leaves out Qt's own OpenSSL libraries and its tls and networkinformation plugins.
  "$sitePackages/PySide6/QtNetwork.*",
  # FFmpeg videoio plugin, only for video files and streams: capture devices use the OS's camera API.
  # On Linux, cv2 links FFmpeg directly, so it can't be removed there.
  "$sitePackages/cv2/opencv_videoio_ffmpeg*.dll",
  # Software OpenGL renderer. AutoSplit's widgets don't render with OpenGL.
  "$qtDir/opengl32sw.dll",
  # Translations of Qt's own strings. AutoSplit doesn't install a QTranslator.
  "$qtDir/translations",
  # Input from evdev and TUIO devices, only loaded on request (QT_QPA_GENERIC_PLUGINS)
  "$qtDir/plugins/generic",
  # Only used by the eglfs platform, removed below
  "$qtDir/plugins/egldeviceintegrations"
)
# Keep the desktop platforms. Wayland is kept for users who set QT_QPA_PLATFORM=wayland themselves.
# Offscreen is kept for headless runs from source, such as UI screenshots.
# ForEach-Object, not .FullName: once already removed, that would add $null, which Get-Item rejects.
$unusedFiles += @(Get-ChildItem "$qtDir/plugins/platforms" |
    Where-Object Name -NotIn 'qwindows.dll', 'libqxcb.so', 'libqwayland.so', 'qoffscreen.dll', 'libqoffscreen.so' |
    ForEach-Object FullName)
# Images are read and written with OpenCV, not Qt.
# Keep .ico for the window icon, and SVG for the system icon themes.
$unusedFiles += @(Get-ChildItem "$qtDir/plugins/imageformats" |
    Where-Object Name -NotIn 'qico.dll', 'qsvg.dll', 'libqico.so', 'libqsvg.so' |
    ForEach-Object FullName)

$toRemove = Get-Item $unusedFiles -ErrorAction Ignore
if ($toRemove) {
  Write-Output "Removing unused files from ${sitePackages}:"
  foreach ($item in $toRemove) {
    Write-Output "  $([System.IO.Path]::GetRelativePath($sitePackages, $item.FullName))"
    Remove-Item $item -Recurse -Force
  }
}
