#! /usr/bin/pwsh

<#
.SYNOPSIS
Creates the draft GitHub release for a version, with its executables attached.

.DESCRIPTION
Run by CI on release builds. Needs an authenticated `gh` (GH_TOKEN), and GH_REPO when not run from a
clone of the target repository.

A new draft lists every commit since the previous release with its full message, direct commits
included, followed by GitHub's generated new contributors and full changelog link, then a guide on
which asset to download.

If a draft already exists for that version (re-run after a fix), its notes are kept, since they may
have been edited by hand, but its executables are replaced and its target is moved. Delete the draft
first to regenerate the notes.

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

# Drafts have no git tag yet, gh still finds them by tag name.
# Only "not found" means there is no draft yet. Any other failure must stop here,
# or a second draft gets created next to the hand-edited one.
$PSNativeCommandUseErrorActionPreference = $false
# Quoted: an unquoted `isDraft, assets` is a PowerShell array, passed to gh as 2 arguments
$releaseJson = gh release view $Tag --json 'isDraft,assets' 2>&1
$PSNativeCommandUseErrorActionPreference = $true
$release = if ($LASTEXITCODE -eq 0) { $releaseJson | ConvertFrom-Json }
elseif ("$releaseJson" -match 'release not found') { $null }
else { throw "gh release view $Tag failed: $releaseJson" }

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
  "- Python: This is the Python version bundled with AutoSplit. Try the newer version, it should be functionally identical, with a marginal performance boost. If you have any issue with it, please [report it here](/../../issues) or on the Discord server and use an older Python version in the meantime.`n"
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

# GitHub's generated notes only list pull request titles. We keep the rest (new contributors, full changelog link),
# and use the previous release GitHub picked for them to list the commits ourselves.
# Not `gh release create --generate-notes`, which can only prepend our own notes.
$generated = (
  gh api 'repos/{owner}/{repo}/releases/generate-notes' `
    -f tag_name=$Tag `
    -f target_commitish=$Target `
    --jq .body
) -join "`n"
if ($generated -notmatch "/compare/(?<previous>\S+)\.\.\.$([regex]::Escape($Tag))") {
  throw "No previous release in GitHub's generated notes:`n$generated"
}
$generatedFooter = $generated -replace '(?sm)\A.*?(?=^## New Contributors|^\*\*Full Changelog)', ''

$commits = gh api --paginate "repos/{owner}/{repo}/compare/$($Matches.previous)...$Target`?per_page=100" `
  --jq '.commits[] | @json' |
  ConvertFrom-Json
$changes = foreach ($commit in $commits) {
  # Dependency bumps are never user-facing changes
  if ($commit.author.login -eq 'dependabot[bot]') { continue }
  $lines = $commit.commit.message.Trim() -split '\r?\n'
  $title = $lines[0]
  if ($commit.parents.Count -gt 1) {
    # Skip syncing merges ("Merge branch 'main' of ..."), their commits are listed on their own
    if ($title -notmatch '^Merge pull request (?<pr>#\d+)') { continue }
    # "Merge pull request #N from branch", then the pull request title. Match the squash merges.
    $lines = @($lines | Select-Object -Skip 1 | Where-Object { $_ })
    $title = "$($lines[0]) ($($Matches.pr))"
  }
  # The maintainer is in every release, only credit other authors
  $author = switch ($commit.author.login) {
    'Avasam' { ''; break }
    { $_ } { " by @$_" }
    default { " by $($commit.commit.author.name)" }
  }
  # Drop bot trailers (autofix-ci), keep human co-authors.
  # Drop horizontal rules, they would split the list.
  $body = (
    $lines |
      Select-Object -Skip 1 |
      Where-Object { $_ -notmatch '^[\w-]+-by: .*\[bot\]' -and $_ -notmatch '^\s*---+\s*$' }
  ) -join "`n"
  # A pull request reference already links to the change, the SHA is only for direct commits
  if ($title -notmatch '\(#\d+\)$') { $title += " ($($commit.sha))" }
  "* $title$author"
  if ($body.Trim()) { $body.Trim("`n") -replace '(?m)^(?=.)', '  ' }
}

gh release create $Tag @assets `
  --draft `
  --target $Target `
  --title $Tag `
  --notes "# What's Changed`n$($changes -join "`n")`n`n$generatedFooter`n`n$assetGuide"
