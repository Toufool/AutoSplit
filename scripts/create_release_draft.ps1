#! /usr/bin/pwsh

<#
.SYNOPSIS
Creates the draft GitHub release for a version, with its executables attached.

.DESCRIPTION
Run by CI on release builds. Needs an authenticated `gh` (GH_TOKEN), and GH_REPO when not run from a clone of the target repository.

A new draft gets GitHub's generated list of changes since the previous release, followed by a guide on which asset to download.

If a draft already exists for that version (re-run after a fix), its notes are kept, since they may have been edited by hand, but its executables are replaced and its target is moved. Delete the draft first to regenerate the notes.

Fails if a release for that version is already published.
#>
param(
  # The release tag, such as v2.4.0. GitHub creates it on Target when the draft is published.
  [Parameter(Mandatory)][string]$Tag,
  # Branch or full commit SHA the tag will point to
  [Parameter(Mandatory)][string]$Target,
  # Folder containing the files to attach
  [Parameter(Mandatory)][string]$AssetsPath,
  # Whether multiple Python versions are shipped, adding an explanation to the notes
  [switch]$IncludePythonVersionTag
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

$assets = (Get-ChildItem $AssetsPath -File).FullName
if (-not $assets) { throw "No assets to attach in $AssetsPath" }

# Drafts have no git tag yet, gh still finds them by tag name
$release = try { gh release view $Tag --json isDraft,assets | ConvertFrom-Json } catch { $null }

if ($release -and -not $release.isDraft) {
  throw "Release $Tag is already published. Bump the version to make a new release."
}

if ($release) {
  Write-Output "Updating existing draft $Tag"
  foreach ($asset in $release.assets) {
    gh release delete-asset $Tag $asset.name --yes
  }
  gh release edit $Tag --target $Target
  gh release upload $Tag @assets
  exit
}

$pythonBullet = if ($IncludePythonVersionTag) {
  "- Python: This is the Python version bundled with AutoSplit. Try the newer version, it should be functionally identical, with a marginal performance boost. If you have any issue with it, please [report it here](https://github.com/Toufool/AutoSplit/issues) or on the Discord server and use an older Python version in the mean time.`n"
}
else { '' }
$assetGuide = @'
# Which Asset should I download?

- `.exe` is for Windows, `.AppImage` is for Linux. You can ignore `.zsync` files, they are used by AppImage updaters.
{{PYTHON}}
- `arm64` vs `x64`: [Check your Processor Platform Architecture](https://www.checkadevice.com/tests/system/) (note that `x86_64`==`x64` and `aarch64`==`arm64`). If you're still unsure, `x64` will work either way. `arm64` should be more efficient.
- WineCompat: This is for running the Windows executable under older Wine versions on Linux. Recent Wine and Proton versions can use the regular Windows executable. See [Wine Limitations](https://github.com/Toufool/AutoSplit/blob/{{TAG}}/README.md#wine-limitations) for which versions need it.
'@.Replace("{{PYTHON}}`n", $pythonBullet). # The bullet carries its own newline, if any
  Replace('{{TAG}}', $Tag) # The README as of this release

# GitHub's generated list of changes since the previous release.
# Not `gh release create --generate-notes`, which can only prepend our own notes.
$changes = gh api 'repos/{owner}/{repo}/releases/generate-notes' `
  -f tag_name=$Tag `
  -f target_commitish=$Target `
  --jq .body

gh release create $Tag @assets `
  --draft `
  --target $Target `
  --title $Tag `
  --notes "$($changes -join "`n")`n`n$assetGuide"
