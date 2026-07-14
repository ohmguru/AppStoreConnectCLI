# appstore-cli

A command-line interface for the [App Store Connect API](https://developer.apple.com/documentation/appstoreconnectapi). Manage apps, builds, TestFlight, certificates, provisioning profiles, App Store submissions, and 190+ other resources — all from your terminal.

Commands are auto-generated from Apple's OpenAPI spec via a compact manifest, so when Apple ships new API endpoints, a single `python3 generate_manifest.py` brings them into the CLI.

## Quick start

```bash
pip install appstore-cli
appstore auth setup          # walks you through Key ID, Issuer ID, .p8 path
appstore apps list           # verify it works
```

## Requirements

- Python 3.9+
- An [App Store Connect API key](https://appstoreconnect.apple.com/access/integrations/api) (`.p8` file)

## Installation

**From PyPI (recommended):**

```bash
pip install appstore-cli
```

Or with [pipx](https://pipx.pypa.io/) for an isolated install:

```bash
pipx install appstore-cli
```

**With Homebrew:**

```bash
brew tap ohmguru/tap
brew install appstore-cli
```

**From source:**

```bash
git clone https://github.com/ohmguru/AppStoreConnectCLI.git
cd AppStoreConnectCLI
pip install .
```

## Authentication

`appstore` needs three values to authenticate: **Key ID**, **Issuer ID**, and the path to your **`.p8` private key**.

**Interactive setup (recommended):**

```bash
appstore auth setup
```

Prompts for each value and saves them to `~/.config/appstore/default.env` (chmod 600).

**Environment variables** (override any profile):

```bash
export ASC_KEY_ID=...
export ASC_ISSUER_ID=...
export ASC_KEY_PATH=...
```

### Multiple profiles

If you work across multiple teams or accounts, create named profiles:

```bash
appstore auth setup                  # default profile
appstore auth setup --profile work   # additional profile
appstore auth setup --profile client # another one

appstore auth list                   # show all profiles
appstore auth use work               # switch active profile
appstore auth status                 # show active profile details
appstore auth reset --profile client # remove a profile
```

Use `--profile` on any command for a one-off override without switching:

```bash
appstore --profile work apps list
```

Profiles are stored as individual files in `~/.config/appstore/`:

```
~/.config/appstore/
  active          # contains name of active profile
  default.env     # default profile credentials
  work.env        # work profile credentials
```

## Usage

```
appstore [--json] [--profile NAME] <resource> <command> [options]
```

### Apps & Builds

```bash
appstore apps list
appstore apps list --filter-bundle-id com.example.MyApp
appstore apps get APP_ID

appstore builds list --include app --sort -uploadedDate
appstore builds list --filter-app APP_ID --include app
appstore builds get BUILD_ID
```

### Certificates, Profiles & Devices

```bash
appstore certificates list --filter-certificate-type IOS_DISTRIBUTION --sort displayName
appstore certificates create --csr-content "$(cat req.csr)" --certificate-type IOS_DISTRIBUTION
appstore certificates delete CERT_ID

appstore profiles list --filter-profile-type IOS_APP_STORE
appstore devices list --filter-platform IOS
appstore devices create --name "iPhone" --platform IOS --udid UDID_HERE

appstore bundle-ids list --filter-platform IOS
appstore bundle-ids create --name "MyApp" --platform IOS --identifier com.example.MyApp
```

### TestFlight

```bash
appstore beta-groups list --include app
appstore beta-groups create --name "Testers" --app-id APP_ID
appstore beta-groups add-build GROUP_ID BUILD_ID
appstore beta-groups remove-build GROUP_ID BUILD_ID

appstore beta-testers list --filter-email user@example.com
appstore beta-testers create --email user@example.com --first-name Jane --last-name Doe \
    --beta-groups-id GROUP_ID

appstore beta-app-review-submissions create --build-id BUILD_ID
```

### App Store Submissions

```bash
appstore app-store-versions create --version-string 1.2.0 --platform IOS --app-id APP_ID
appstore app-store-versions set-build VERSION_ID BUILD_ID

appstore review-submissions create --platform IOS --app-id APP_ID
appstore review-submissions get SUBMISSION_ID
```

### Guided submission workflow

Use the high-level `submission` commands when you want the CLI to resolve the editable
version and explain blockers instead of manually traversing App Store Connect resources.
The audit is read-only and exits with status 1 when blockers are found, making it useful in
release scripts and CI:

```bash
appstore submission audit APP_ID
```

It checks the attached build, primary localization, screenshot delivery, and current draft
review submission. By default it uses Apple's processed build-bundle and per-device size
metadata to determine whether an iOS build supports iPhone, iPad, or both. macOS, tvOS, and
visionOS versions automatically use their platform-specific screenshot families. You can
override detection when diagnosing older builds:

```bash
appstore submission audit APP_ID --devices iphone
```

For another Apple platform, select the editable version by platform:

```bash
appstore submission audit APP_ID --platform MAC_OS
appstore submission audit APP_ID --platform TV_OS
appstore submission audit APP_ID --platform VISION_OS
```

Fix the most common blockers without looking up localization or screenshot-set IDs:

```bash
appstore submission attach-build APP_ID BUILD_ID --confirm

appstore submission upload-screenshot APP_ID ./ipad-13-inch.png \
  --locale en-US \
  --display-type APP_IPAD_PRO_3GEN_129 \
  --confirm
```

Audit again, then explicitly submit. `submit` refuses to mutate App Store Connect when its
local preflight has blockers; Apple still performs the authoritative server-side validation.

```bash
appstore submission audit APP_ID
appstore submission submit APP_ID --confirm
```

#### Build and submission diagnostics

Before uploading, inspect the exact signed artifact that Apple will analyze. This command is
offline, requires no App Store Connect credentials, and exits with status 1 when it finds an
artifact-level blocker:

```bash
appstore submission preflight ./MyApp.xcarchive
appstore submission preflight ./MyApp.ipa
appstore submission preflight ./MyApp.app
appstore --json submission preflight ./MyApp.xcarchive > preflight.json
```

It reads the archived `Info.plist`, signed entitlements, device families, and Mach-O binaries.
Current checks catch missing privacy purpose strings (ITMS-90683), a Push to Talk background
mode without its entitlement (ITMS-90917), stale Push to Talk capability state, and
PushToTalk framework/PT symbols that can fail Apple-silicon Mac compatibility (ITMS-90863).
It also validates strict code signatures, App Store distribution profiles, profile expiration,
signed entitlements against the profile allowlist, production APNs, bundle IDs, versions,
executables, device architectures, extension identity/version consistency, URL schemes,
privacy-manifest structure, required-reason API declarations, and capability-to-purpose-string
consistency. It reports whether the binary declares iPhone and/or iPad support so screenshot
requirements can be caught before submission.

Optionally compare the archived target and its signed capabilities with the actual registered
App ID. This is read-only but requires configured App Store Connect credentials:

```bash
appstore submission preflight ./MyApp.xcarchive --app-id APP_ID
```

This detects accidentally checking a Staging archive against the production app, and catches
signed capabilities that are not enabled for the registered Bundle ID. It also verifies that
the marketing version has a corresponding App Store version record, rejects build numbers
already present in App Store Connect, and warns about sensitive stale registered capabilities
such as Push to Talk.

The default assumes the iOS app is offered as “Designed for iPhone/iPad” on Apple-silicon
Macs. If that storefront availability is explicitly disabled in App Store Connect, say so;
the CLI still reports residual unsupported symbols as a warning:

```bash
appstore submission preflight ./MyApp.xcarchive --mac-availability disabled
```

Run this after creating a clean Release archive and before upload. Apple's server-side
validation remains authoritative, so this complements rather than replaces Xcode/Transporter
validation.

#### Historical build and submission diagnostics

Apple retains structured errors, warnings, and informational messages for build uploads.
Analyze recent uploads, group repeated diagnostics across build numbers, and see whether each
issue remains on the newest processed upload:

```bash
appstore submission issues APP_ID
appstore submission issues APP_ID --build 39
appstore --json submission issues APP_ID --history 25 > appstore-issues.json
```

For a code that appears only in an Apple delivery email, request offline guidance without
storing the email or requiring App Store credentials:

```bash
appstore submission explain-code ITMS-90863
appstore submission explain-code ITMS-90683 \
  --description "Missing NSSpeechRecognitionUsageDescription purpose string"
```

The report includes prevention guidance for common privacy-purpose-string, entitlement,
privacy-manifest, and binary-validation failures. Pending or abandoned `AWAITING_UPLOAD`
records remain visible but do not make problems on the latest completed upload look resolved.
The JSON report is designed to be pasted into a coding-agent session with any related Apple
email.

App Store Connect exposes submission and item states through the API, but not the full human
reviewer conversation, Resolution Center message thread, or necessarily every warning included
in a delivery email. For human review rejections, paste the Apple email together with the CLI
JSON report; the CLI intentionally does not store email.

All mutating guided commands require `--confirm`. Use global `--json` for automation:

```bash
appstore --json submission audit APP_ID
```

#### International metadata

The guided workflow manages both localization scopes Apple uses during release:

- app information: localized name, subtitle, and privacy URLs/text;
- version information: description, keywords, promotional text, URLs, and What's New.

Audit every configured locale, export a portable UTF-8 JSON manifest, edit or translate it,
then apply it explicitly:

```bash
appstore submission localizations audit APP_ID
appstore submission localizations export APP_ID --output appstore-localizations.json
appstore submission localizations apply APP_ID appstore-localizations.json --confirm
```

The apply command validates the complete file before making its first API request, upserts
listed locales, and never deletes unlisted locales. The same manifest shape can be reused for
future versions or another app after adjusting its localized content.

The audit and apply commands enforce Apple's documented content limits before upload:

| Field | Limit |
|---|---:|
| App name | 2–30 characters |
| Subtitle | 30 characters |
| Promotional text | 170 characters |
| Description | 4,000 characters |
| Keywords | 100 UTF-8 bytes total |
| What's New | 4,000 characters |

They also validate required fields, HTTP(S) URLs, and warn about comma-separated keywords
with two characters or fewer. URL fields have no Apple-published character maximum, so the
CLI validates their format and leaves final acceptance to App Store Connect.

### More resources

There are 198 resource groups in total. Run `appstore --help` to see them all, or `appstore <resource> --help` for available subcommands.

```bash
appstore users list
appstore in-app-purchases list
appstore subscriptions get SUB_ID
appstore customer-reviews list
```

### Common options

Every `list` command supports:

| Option | Description |
|---|---|
| `--limit N` | Max results per page (default 200) |
| `--all` | Auto-paginate through all results |
| `--sort FIELD` | Sort by field (prefix with `-` for descending) |
| `--filter-FIELD VALUE` | Filter results (available filters vary by resource) |
| `--include TYPE` | Sideload related resources into the response |

Add `--json` before any subcommand for raw JSON:API output:

```bash
appstore --json builds list --limit 5
```

Use `--help` on any command to see all available options:

```bash
appstore certificates list --help
```

## How it works

```
openapi.oas.json  ──▶  generate_manifest.py  ──▶  manifest.json  ──▶  appstore (generic engine)
   (Apple spec)            (one-time gen)          (198 resources)       (CLI commands)
```

1. **`generate_manifest.py`** parses Apple's OpenAPI spec and extracts a compact manifest of every resource: paths, operations, filters, sort fields, create/update schemas, and display attributes.
2. **`manifest.json`** is the generated output — bundled inside the `appstore_cli` package so the CLI works without the 6 MB OpenAPI spec at runtime.
3. **`appstore`** loads the manifest at startup and dynamically registers Click command groups for each resource. The only hand-written command is `auth` (credential management).

### Updating when Apple releases a new API version

1. Download the latest [OpenAPI spec](https://developer.apple.com/sample-code/app-store-connect/app-store-connect-openapi-specification.zip)
2. Place `openapi.oas.json` in the project root
3. Regenerate:

```bash
python3 generate_manifest.py
```

4. Commit the updated `appstore_cli/manifest.json`

### Customizing commands

To override any generic command with a hand-written one, add a Click group with the same name in `cli.py` before `register_generic_commands()` is called. The engine skips any name that's already registered.

## Project structure

```
appstore_cli/
  __init__.py           Package init
  cli.py                CLI entry point
  manifest.json         Generated resource definitions (198 resources)
generate_manifest.py    OpenAPI → manifest generator
pyproject.toml          Package metadata and dependencies
```

## License

MIT
