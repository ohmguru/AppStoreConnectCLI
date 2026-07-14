"""Offline inspection of the exact app artifact that will be uploaded to Apple."""

from __future__ import annotations

import contextlib
import datetime as dt
import fnmatch
import mmap
import plistlib
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable, Iterator


class PreflightError(RuntimeError):
    """The supplied archive cannot be inspected safely."""


MACHO_MAGICS = {
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
}

PRIVACY_RULES = (
    {
        "key": "NSSpeechRecognitionUsageDescription",
        "needles": (b"SFSpeechRecognizer", b"/Speech.framework/"),
        "reason": "speech-recognition APIs or framework linkage",
    },
    {
        "key": "NSLocationWhenInUseUsageDescription",
        "needles": (b"CLLocationManager", b"/CoreLocation.framework/"),
        "reason": "Core Location APIs or framework linkage",
    },
    {
        "key": "NSLocationAlwaysAndWhenInUseUsageDescription",
        "needles": (
            b"requestAlwaysAuthorization",
            b"allowsBackgroundLocationUpdates",
            b"startMonitoringForRegion",
        ),
        "reason": "always/background location APIs",
    },
    {
        "key": "NSMicrophoneUsageDescription",
        "needles": (b"requestRecordPermission", b"AVAudioRecorder"),
        "reason": "microphone-recording APIs",
    },
    {
        "key": "NSCameraUsageDescription",
        "needles": (b"AVCaptureDevice", b"UIImagePickerController"),
        "reason": "camera/capture APIs",
    },
    {
        "key": "NSContactsUsageDescription",
        "needles": (b"CNContactStore",),
        "reason": "Contacts APIs",
    },
    {
        "key": "NSPhotoLibraryUsageDescription",
        "needles": (b"PHPhotoLibrary",),
        "reason": "Photo Library APIs",
    },
)

PRIVACY_MANIFEST_KEYS = {
    "NSPrivacyTracking",
    "NSPrivacyTrackingDomains",
    "NSPrivacyCollectedDataTypes",
    "NSPrivacyAccessedAPITypes",
}

REQUIRED_REASON_RULES = (
    ("NSPrivacyAccessedAPICategoryUserDefaults", (b"NSUserDefaults",)),
    (
        "NSPrivacyAccessedAPICategoryFileTimestamp",
        (b"attributesOfItemAtPath", b"contentModificationDateKey", b"fileModificationDate"),
    ),
    (
        "NSPrivacyAccessedAPICategorySystemBootTime",
        (b"systemUptime", b"mach_absolute_time"),
    ),
    (
        "NSPrivacyAccessedAPICategoryDiskSpace",
        (b"volumeAvailableCapacity", b"systemFreeSize", b"statfs"),
    ),
    ("NSPrivacyAccessedAPICategoryActiveKeyboards", (b"activeInputModes",)),
)

BUNDLE_ID_PATTERN = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
VERSION_PATTERN = re.compile(r"^\d+(?:\.\d+){0,2}$")
BUILD_PATTERN = re.compile(r"^\d+(?:\.\d+){0,2}(?:(?:d|a|b|fc)\d{1,3})?$")
URL_SCHEME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*$")
REASON_CODE_PATTERN = re.compile(r"^[A-Z0-9]{4}\.\d+$")


def _safe_extract_ipa(path: Path, destination: Path) -> None:
    root = destination.resolve()
    with zipfile.ZipFile(path) as archive:
        for member in archive.infolist():
            target = (destination / member.filename).resolve()
            if target != root and root not in target.parents:
                raise PreflightError(
                    f"Unsafe path in IPA archive: {member.filename!r}"
                )
        archive.extractall(destination)


def _single_app(candidates: list[Path], source: Path) -> Path:
    apps = sorted(candidate for candidate in candidates if candidate.is_dir())
    if not apps:
        raise PreflightError(f"No .app bundle found in {source}.")
    if len(apps) > 1:
        names = ", ".join(app.name for app in apps)
        raise PreflightError(f"Multiple top-level apps found in {source}: {names}")
    return apps[0]


@contextlib.contextmanager
def resolve_app(path: str | Path) -> Iterator[tuple[Path, str]]:
    """Resolve .app/.xcarchive/.ipa to its top-level app, safely and temporarily."""
    source = Path(path).expanduser().resolve()
    if not source.exists():
        raise PreflightError(f"Artifact does not exist: {source}")
    suffix = source.suffix.lower()
    if suffix == ".app" and source.is_dir():
        yield source, "app"
        return
    if suffix == ".xcarchive" and source.is_dir():
        app = _single_app(
            list((source / "Products" / "Applications").glob("*.app")), source
        )
        yield app, "xcarchive"
        return
    if suffix == ".ipa" and source.is_file():
        with tempfile.TemporaryDirectory(prefix="appstore-preflight-") as temp_dir:
            temp = Path(temp_dir)
            _safe_extract_ipa(source, temp)
            app = _single_app(list((temp / "Payload").glob("*.app")), source)
            yield app, "ipa"
        return
    raise PreflightError("Expected an .app directory, .xcarchive directory, or .ipa file.")


def _load_plist(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            value = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException) as exc:
        raise PreflightError(f"Cannot read plist {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PreflightError(f"Expected a dictionary plist at {path}.")
    return value


def _signed_entitlements(bundle: Path) -> tuple[dict[str, Any], str | None]:
    codesign = shutil.which("codesign")
    if not codesign:
        return {}, "codesign is unavailable; signed entitlements were not verified"
    result = subprocess.run(
        [codesign, "-d", "--entitlements", ":-", str(bundle)],
        capture_output=True,
        check=False,
    )
    combined = result.stdout + b"\n" + result.stderr
    starts = [index for marker in (b"<?xml", b"bplist00") if (index := combined.find(marker)) >= 0]
    if not starts:
        return {}, "codesign did not return readable signed entitlements"
    payload = combined[min(starts) :]
    if payload.startswith(b"<?xml"):
        end = payload.find(b"</plist>")
        if end >= 0:
            payload = payload[: end + len(b"</plist>")]
    try:
        value = plistlib.loads(payload)
    except plistlib.InvalidFileException:
        return {}, "codesign returned malformed signed entitlements"
    return (value if isinstance(value, dict) else {}), None


def _is_macho(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(4) in MACHO_MAGICS
    except OSError:
        return False


def _binary_evidence(app: Path) -> tuple[bytes, list[str]]:
    needles = {
        needle
        for rule in PRIVACY_RULES
        for needle in rule["needles"]
    }
    needles.update(
        needle for _category, rule_needles in REQUIRED_REASON_RULES for needle in rule_needles
    )
    needles.update({
        b"PushToTalk.framework",
        b"PTChannelDescriptor",
        b"PTChannelManager",
        b"PTParticipant",
        b"PTPushResult",
    })
    hits: set[bytes] = set()
    paths: list[str] = []
    for candidate in app.rglob("*"):
        if candidate.is_symlink() or not candidate.is_file() or not _is_macho(candidate):
            continue
        try:
            with candidate.open("rb") as handle:
                with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as binary:
                    hits.update(needle for needle in needles if binary.find(needle) >= 0)
            paths.append(str(candidate.relative_to(app)))
        except (OSError, ValueError):
            continue
    return b"\n".join(sorted(hits)), paths


def _binary_architectures(path: Path) -> list[str]:
    lipo = shutil.which("lipo")
    if not lipo:
        return []
    result = subprocess.run(
        [lipo, "-archs", str(path)], capture_output=True, text=True, check=False
    )
    return result.stdout.strip().split() if result.returncode == 0 else []


def _architecture_issues(
    app: Path, info: dict[str, Any], binary_paths: list[str], bundle_id: str
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    architectures = {
        relative: _binary_architectures(app / relative) for relative in binary_paths
    }
    if info.get("DTPlatformName") != "iphoneos":
        return [], architectures
    issues: list[dict[str, Any]] = []
    simulator_slices = [
        f"{path}: {arch}"
        for path, values in architectures.items()
        for arch in values
        if arch in {"i386", "x86_64"}
    ]
    if simulator_slices:
        issues.append(_issue(
            "error", "PREFLIGHT-INVALID-ARCHITECTURE",
            "An iOS device artifact contains simulator architecture slices.",
            simulator_slices, "Rebuild every embedded binary for iphoneos.", bundle_id,
        ))
    executable = str(info.get("CFBundleExecutable") or "")
    main_arches = architectures.get(executable, [])
    if main_arches and "arm64" not in main_arches:
        issues.append(_issue(
            "error", "PREFLIGHT-MISSING-ARM64",
            "The iOS app executable does not contain an arm64 slice.", main_arches,
            "Archive the app for a generic iOS device using a supported architecture.", bundle_id,
        ))
    return issues, architectures


def _issue(
    severity: str,
    code: str,
    message: str,
    evidence: list[str],
    fix: str,
    bundle: str,
) -> dict[str, Any]:
    return {
        "severity": severity,
        "code": code,
        "bundle": bundle,
        "message": message,
        "evidence": evidence,
        "fix": fix,
    }


def _purpose_present(info: dict[str, Any], key: str) -> bool:
    value = info.get(key)
    return isinstance(value, str) and bool(value.strip())


def _signature_issue(app: Path, bundle_id: str) -> dict[str, Any] | None:
    codesign = shutil.which("codesign")
    if not codesign:
        return None
    result = subprocess.run(
        [codesign, "--verify", "--deep", "--strict", "--verbose=2", str(app)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return None
    detail = (result.stderr or result.stdout).strip().splitlines()[-1:]
    return _issue(
        "error",
        "PREFLIGHT-CODE-SIGNATURE",
        "The app or an embedded executable does not have a valid strict code signature.",
        detail,
        "Re-archive with valid distribution signing; do not modify the bundle after signing.",
        bundle_id,
    )


def _decode_profile(bundle: Path) -> tuple[dict[str, Any] | None, str | None]:
    profile = bundle / "embedded.mobileprovision"
    security = shutil.which("security")
    if not profile.exists():
        return None, "No embedded.mobileprovision was found"
    if not security:
        return None, "security is unavailable; provisioning profile was not decoded"
    result = subprocess.run(
        [security, "cms", "-D", "-i", str(profile)],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        return None, "The embedded provisioning profile could not be decoded"
    try:
        value = plistlib.loads(result.stdout)
    except plistlib.InvalidFileException:
        return None, "The embedded provisioning profile is malformed"
    return (value if isinstance(value, dict) else None), None


def _profile_issues(
    profile: dict[str, Any] | None,
    profile_warning: str | None,
    bundle_id: str,
    signed_entitlements: dict[str, Any],
    require_profile: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    issues: list[dict[str, Any]] = []
    warnings: list[str] = []
    if not profile:
        if require_profile:
            issues.append(_issue(
                "error", "PREFLIGHT-MISSING-PROFILE",
                "A provisioning profile required for App Store submission is missing or unreadable.",
                [profile_warning or "embedded.mobileprovision unavailable"],
                "Archive with App Store distribution signing and an embedded profile.", bundle_id,
            ))
        elif profile_warning:
            warnings.append(profile_warning)
        return issues, warnings
    expiration = profile.get("ExpirationDate")
    now = dt.datetime.now(dt.timezone.utc)
    if isinstance(expiration, dt.datetime):
        comparable = expiration if expiration.tzinfo else expiration.replace(tzinfo=dt.timezone.utc)
        if comparable <= now:
            issues.append(_issue(
                "error", "PREFLIGHT-PROFILE-EXPIRED",
                "The embedded provisioning profile has expired.",
                [comparable.isoformat()], "Create a new distribution profile and re-archive.",
                bundle_id,
            ))
    if profile.get("ProvisionedDevices") or profile.get("ProvisionsAllDevices"):
        issues.append(_issue(
            "error", "PREFLIGHT-NOT-APP-STORE-PROFILE",
            "The embedded profile is for development, ad hoc, or enterprise distribution.",
            [str(profile.get("Name") or "embedded.mobileprovision")],
            "Archive using an App Store distribution provisioning profile.", bundle_id,
        ))
    allowed = profile.get("Entitlements")
    if isinstance(allowed, dict):
        unauthorized = [
            key for key, value in signed_entitlements.items()
            if key not in allowed or not _entitlement_value_allowed(value, allowed.get(key))
        ]
        if unauthorized:
            issues.append(_issue(
                "error", "PREFLIGHT-ENTITLEMENT-NOT-AUTHORIZED",
                "Signed entitlements exceed the embedded profile's allowlist.",
                sorted(unauthorized),
                "Enable each capability for the App ID, regenerate the profile, and re-archive.",
                bundle_id,
            ))
    return issues, warnings


def _entitlement_value_allowed(claimed: Any, allowed: Any) -> bool:
    if isinstance(claimed, str) and isinstance(allowed, str):
        return fnmatch.fnmatchcase(claimed, allowed)
    if isinstance(claimed, list) and isinstance(allowed, str):
        return all(_entitlement_value_allowed(item, allowed) for item in claimed)
    if isinstance(claimed, list) and isinstance(allowed, list):
        return all(
            any(_entitlement_value_allowed(item, candidate) for candidate in allowed)
            for item in claimed
        )
    if isinstance(claimed, dict) and isinstance(allowed, dict):
        return all(
            key in allowed and _entitlement_value_allowed(value, allowed[key])
            for key, value in claimed.items()
        )
    return claimed == allowed


def _privacy_manifest_issues(app: Path, binary: bytes, bundle_id: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    declared_categories: set[str] = set()
    manifests = sorted(app.rglob("PrivacyInfo.xcprivacy"))
    for manifest in manifests:
        relative = str(manifest.relative_to(app))
        try:
            value = _load_plist(manifest)
        except PreflightError as exc:
            issues.append(_issue(
                "error", "PREFLIGHT-PRIVACY-MANIFEST", str(exc), [relative],
                "Replace it with a valid property-list privacy manifest.", bundle_id,
            ))
            continue
        unknown = sorted(set(value) - PRIVACY_MANIFEST_KEYS)
        if unknown:
            issues.append(_issue(
                "error", "PREFLIGHT-PRIVACY-MANIFEST",
                "A privacy manifest contains unsupported top-level keys.",
                [relative, *unknown], "Remove unexpected keys or update the SDK.", bundle_id,
            ))
        tracking = value.get("NSPrivacyTracking")
        domains = value.get("NSPrivacyTrackingDomains", [])
        collected = value.get("NSPrivacyCollectedDataTypes", [])
        invalid_types = []
        if tracking is not None and not isinstance(tracking, bool):
            invalid_types.append("NSPrivacyTracking must be boolean")
        if not isinstance(domains, list) or not all(isinstance(item, str) for item in domains):
            invalid_types.append("NSPrivacyTrackingDomains must be an array of strings")
        if not isinstance(collected, list) or not all(isinstance(item, dict) for item in collected):
            invalid_types.append("NSPrivacyCollectedDataTypes must be an array of dictionaries")
        if invalid_types:
            issues.append(_issue(
                "error", "PREFLIGHT-PRIVACY-MANIFEST",
                "A privacy manifest contains values with invalid types.",
                [relative, *invalid_types], "Correct the privacy manifest schema.", bundle_id,
            ))
        accessed = value.get("NSPrivacyAccessedAPITypes", [])
        if not isinstance(accessed, list):
            issues.append(_issue(
                "error", "PREFLIGHT-PRIVACY-MANIFEST",
                "NSPrivacyAccessedAPITypes must be an array.", [relative],
                "Correct the privacy manifest schema.", bundle_id,
            ))
            continue
        for entry in accessed:
            if not isinstance(entry, dict):
                continue
            category = entry.get("NSPrivacyAccessedAPIType")
            reasons = entry.get("NSPrivacyAccessedAPITypeReasons")
            if isinstance(category, str):
                declared_categories.add(category)
            valid_reasons = (
                isinstance(reasons, list)
                and bool(reasons)
                and all(
                    isinstance(reason, str) and REASON_CODE_PATTERN.fullmatch(reason)
                    for reason in reasons
                )
            )
            if not isinstance(category, str) or not valid_reasons:
                issues.append(_issue(
                    "error", "PREFLIGHT-PRIVACY-MANIFEST",
                    "A required-reason API declaration is incomplete.", [relative],
                    "Provide an API category and at least one valid reason code.", bundle_id,
                ))
    for category, needles in REQUIRED_REASON_RULES:
        hits = [needle.decode() for needle in needles if needle in binary]
        if hits and category not in declared_categories:
            issues.append(_issue(
                "error", "PREFLIGHT-REQUIRED-REASON-API",
                f"Binary evidence for {category} has no declaration in a bundled privacy manifest.",
                hits, "Add an approved reason to the responsible app/SDK PrivacyInfo.xcprivacy.",
                bundle_id,
            ))
    return issues


def _url_scheme_issues(info: dict[str, Any], bundle_id: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    url_types = info.get("CFBundleURLTypes", [])
    if url_types and not isinstance(url_types, list):
        return [_issue(
            "error", "PREFLIGHT-INFO-PLIST", "CFBundleURLTypes must be an array.",
            [type(url_types).__name__], "Correct the Info.plist URL type structure.", bundle_id,
        )]
    for url_type in url_types:
        schemes = url_type.get("CFBundleURLSchemes", []) if isinstance(url_type, dict) else []
        if not isinstance(schemes, list) or not schemes:
            issues.append(_issue(
                "error", "PREFLIGHT-URL-SCHEME", "A URL type has no valid URL schemes.",
                [repr(url_type)], "Add at least one valid CFBundleURLSchemes value.", bundle_id,
            ))
            continue
        invalid = [scheme for scheme in schemes if not isinstance(scheme, str) or not URL_SCHEME_PATTERN.fullmatch(scheme)]
        if invalid:
            issues.append(_issue(
                "error", "PREFLIGHT-URL-SCHEME", "The bundle contains malformed URL schemes.",
                [repr(value) for value in invalid], "Use RFC 3986-compatible URL schemes.", bundle_id,
            ))
    return issues


def _info_plist_issues(app: Path, info: dict[str, Any], entitlements: dict[str, Any]) -> list[dict[str, Any]]:
    bundle_id = str(info.get("CFBundleIdentifier") or "unknown")
    issues: list[dict[str, Any]] = []
    required = ("CFBundleIdentifier", "CFBundleExecutable", "CFBundleVersion", "CFBundleShortVersionString")
    missing = [key for key in required if not info.get(key)]
    if missing:
        issues.append(_issue(
            "error", "PREFLIGHT-INFO-PLIST", "Required bundle metadata is missing.", missing,
            "Set every required bundle identifier, executable, version, and build key.", bundle_id,
        ))
    if bundle_id != "unknown" and not BUNDLE_ID_PATTERN.fullmatch(bundle_id):
        issues.append(_issue(
            "error", "PREFLIGHT-BUNDLE-ID", "CFBundleIdentifier has an invalid format.",
            [bundle_id], "Use a reverse-DNS bundle identifier containing valid characters.", bundle_id,
        ))
    version = str(info.get("CFBundleShortVersionString") or "")
    build = str(info.get("CFBundleVersion") or "")
    if version and not VERSION_PATTERN.fullmatch(version):
        issues.append(_issue("error", "PREFLIGHT-VERSION", "The marketing version has an invalid format.", [version], "Use one to three period-separated integers.", bundle_id))
    if build and not BUILD_PATTERN.fullmatch(build):
        issues.append(_issue("error", "PREFLIGHT-BUILD", "The build version has an invalid format.", [build], "Use Apple's CFBundleVersion format.", bundle_id))
    executable = app / str(info.get("CFBundleExecutable") or "")
    if info.get("CFBundleExecutable") and (not executable.is_file() or not _is_macho(executable)):
        issues.append(_issue("error", "PREFLIGHT-EXECUTABLE", "CFBundleExecutable is missing or is not Mach-O.", [str(executable)], "Ensure the bundle names its real executable.", bundle_id))
    if str(info.get("DTPlatformName") or "").endswith("simulator"):
        issues.append(_issue("error", "PREFLIGHT-SIMULATOR", "Simulator builds cannot be submitted.", [str(info.get("DTPlatformName"))], "Archive for a generic device destination.", bundle_id))
    xcode_build = str(info.get("DTXcode") or "")
    if xcode_build.isdigit() and int(xcode_build) < 1600:
        issues.append(_issue(
            "error", "PREFLIGHT-XCODE-VERSION",
            "The app was built with an Xcode version below Apple's current upload minimum.",
            [xcode_build], "Rebuild with Xcode 16 or later.", bundle_id,
        ))
    if entitlements.get("get-task-allow") is True:
        issues.append(_issue("error", "PREFLIGHT-DEBUG-ENTITLEMENT", "get-task-allow is enabled in the signed app.", ["get-task-allow=true"], "Use App Store distribution signing.", bundle_id))
    app_identifier = entitlements.get("application-identifier")
    if isinstance(app_identifier, str) and not app_identifier.endswith(f".{bundle_id}"):
        issues.append(_issue("error", "PREFLIGHT-APP-ID-MISMATCH", "The signed application identifier does not match CFBundleIdentifier.", [app_identifier, bundle_id], "Regenerate signing assets for this bundle ID.", bundle_id))
    issues.extend(_url_scheme_issues(info, bundle_id))
    return issues


def _nested_bundle_issues(app: Path, root_info: dict[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    root_id = str(root_info.get("CFBundleIdentifier") or "")
    for nested in sorted(app.rglob("*.appex")):
        try:
            info = _load_plist(nested / "Info.plist")
        except PreflightError as exc:
            issues.append(_issue("error", "PREFLIGHT-EXTENSION", str(exc), [str(nested)], "Rebuild the extension bundle.", root_id))
            continue
        nested_id = str(info.get("CFBundleIdentifier") or "unknown")
        if root_id and not nested_id.startswith(f"{root_id}."):
            issues.append(_issue("error", "PREFLIGHT-EXTENSION-ID", "An extension bundle ID is not prefixed by its containing app ID.", [nested_id, root_id], "Use a child bundle identifier for the extension.", nested_id))
        for key in ("CFBundleVersion", "CFBundleShortVersionString"):
            if info.get(key) != root_info.get(key):
                issues.append(_issue("error", "PREFLIGHT-EXTENSION-VERSION", f"Extension {key} does not match the containing app.", [str(info.get(key)), str(root_info.get(key))], "Use the same marketing and build versions for app and extensions.", nested_id))
        extension = info.get("NSExtension")
        if not isinstance(extension, dict) or not extension.get("NSExtensionPointIdentifier"):
            issues.append(_issue("error", "PREFLIGHT-EXTENSION", "An .appex is missing NSExtensionPointIdentifier.", [str(nested.relative_to(app))], "Correct the extension Info.plist.", nested_id))
    return issues


def _capability_consistency_issues(
    info: dict[str, Any], entitlements: dict[str, Any], bundle_id: str
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    modes = info.get("UIBackgroundModes")
    modes = modes if isinstance(modes, list) else []
    pairs = (
        ("push-to-talk", "com.apple.developer.push-to-talk", "ITMS-90917"),
        ("remote-notification", "aps-environment", "PREFLIGHT-PUSH-CAPABILITY"),
    )
    for mode, entitlement, code in pairs:
        if mode in modes and not entitlements.get(entitlement):
            issues.append(_issue(
                "error", code,
                f"UIBackgroundModes contains {mode} without signed {entitlement}.",
                [mode], "Enable and sign the matching capability, or remove the background mode.",
                bundle_id,
            ))
    if "processing" in modes and not info.get("BGTaskSchedulerPermittedIdentifiers"):
        issues.append(_issue(
            "error", "PREFLIGHT-BACKGROUND-TASKS",
            "Background processing is enabled without permitted task identifiers.",
            ["UIBackgroundModes=processing"],
            "Add BGTaskSchedulerPermittedIdentifiers or remove the processing mode.", bundle_id,
        ))
    purpose_entitlements = (
        ("com.apple.developer.siri", "NSSiriUsageDescription"),
        ("com.apple.developer.healthkit", "NSHealthShareUsageDescription"),
        ("com.apple.developer.homekit", "NSHomeKitUsageDescription"),
    )
    for entitlement, purpose in purpose_entitlements:
        if entitlements.get(entitlement) and not _purpose_present(info, purpose):
            issues.append(_issue(
                "error", "ITMS-90683",
                f"Signed {entitlement} capability is missing {purpose}.", [entitlement],
                f"Add a clear {purpose} string or remove the unused capability.", bundle_id,
            ))
    environment = entitlements.get("aps-environment")
    if environment == "development":
        issues.append(_issue(
            "error", "PREFLIGHT-DEVELOPMENT-APS",
            "The archive has the development APNs entitlement.", ["aps-environment=development"],
            "Archive with App Store distribution signing so APNs uses production.", bundle_id,
        ))
    return issues


def _embedded_bundle_audit(
    app: Path,
    read_entitlements: Callable[[Path], tuple[dict[str, Any], str | None]],
    verify_signing: bool,
    require_profile: bool,
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    warnings: list[str] = []
    bundles: list[dict[str, Any]] = []
    for bundle in sorted(app.rglob("*.appex")):
        try:
            info = _load_plist(bundle / "Info.plist")
        except PreflightError as exc:
            issues.append(_issue(
                "error", "PREFLIGHT-EXTENSION", str(exc), [str(bundle)],
                "Rebuild the extension bundle.", "unknown",
            ))
            continue
        bundle_id = str(info.get("CFBundleIdentifier") or "unknown")
        entitlements, entitlement_warning = read_entitlements(bundle)
        if entitlement_warning:
            warnings.append(f"{bundle_id}: {entitlement_warning}")
        issues.extend(_info_plist_issues(bundle, info, entitlements))
        issues.extend(_capability_consistency_issues(info, entitlements, bundle_id))
        if verify_signing:
            signature_issue = _signature_issue(bundle, bundle_id)
            if signature_issue:
                issues.append(signature_issue)
            profile, profile_warning = _decode_profile(bundle)
            findings, profile_warnings = _profile_issues(
                profile, profile_warning, bundle_id, entitlements, require_profile
            )
            issues.extend(findings)
            warnings.extend(f"{bundle_id}: {warning}" for warning in profile_warnings)
        bundles.append({
            "path": str(bundle.relative_to(app)),
            "bundleId": bundle_id,
            "version": info.get("CFBundleShortVersionString"),
            "build": info.get("CFBundleVersion"),
            "signedEntitlements": entitlements,
        })
    return issues, warnings, bundles


def inspect_artifact(
    path: str | Path,
    mac_availability: str = "designed",
    entitlement_reader: Callable[[Path], tuple[dict[str, Any], str | None]] | None = None,
) -> dict[str, Any]:
    """Inspect an app artifact for common post-upload App Store diagnostics."""
    if mac_availability not in {"designed", "disabled", "native"}:
        raise PreflightError(f"Unsupported Mac availability: {mac_availability}")
    read_entitlements = entitlement_reader or _signed_entitlements
    source = Path(path).expanduser().resolve()
    with resolve_app(source) as (app, artifact_type):
        info = _load_plist(app / "Info.plist")
        entitlements, entitlement_warning = read_entitlements(app)
        binary, binary_paths = _binary_evidence(app)
        bundle_id = str(info.get("CFBundleIdentifier") or "unknown")
        issues: list[dict[str, Any]] = []
        warnings: list[str] = []
        if entitlement_warning:
            warnings.append(entitlement_warning)
        if entitlement_reader is None:
            signature_issue = _signature_issue(app, bundle_id)
            if signature_issue:
                issues.append(signature_issue)
            profile, profile_warning = _decode_profile(app)
            profile_findings, profile_warnings = _profile_issues(
                profile,
                profile_warning,
                bundle_id,
                entitlements,
                info.get("DTPlatformName") != "macosx",
            )
            issues.extend(profile_findings)
            warnings.extend(profile_warnings)

        issues.extend(_info_plist_issues(app, info, entitlements))
        issues.extend(_capability_consistency_issues(info, entitlements, bundle_id))
        issues.extend(_nested_bundle_issues(app, info))
        issues.extend(_privacy_manifest_issues(app, binary, bundle_id))
        embedded_issues, embedded_warnings, embedded_bundles = _embedded_bundle_audit(
            app,
            read_entitlements,
            entitlement_reader is None,
            info.get("DTPlatformName") != "macosx",
        )
        issues.extend(embedded_issues)
        warnings.extend(embedded_warnings)
        architecture_issues, architectures = _architecture_issues(
            app, info, binary_paths, bundle_id
        )
        issues.extend(architecture_issues)

        background_modes = info.get("UIBackgroundModes") or []
        if not isinstance(background_modes, list):
            background_modes = []
        ptt_mode = "push-to-talk" in background_modes
        ptt_entitlement = bool(entitlements.get("com.apple.developer.push-to-talk"))
        if ptt_entitlement and not ptt_mode:
            issues.append(
                _issue(
                    "warning",
                    "PREFLIGHT-STALE-PTT",
                    "The signed Push to Talk entitlement exists without its background mode.",
                    ["signed entitlement com.apple.developer.push-to-talk"],
                    "Remove the stale capability if Push to Talk is no longer shipped.",
                    bundle_id,
                )
            )

        ptt_needles = (
            b"PushToTalk.framework",
            b"PTChannelDescriptor",
            b"PTChannelManager",
            b"PTParticipant",
            b"PTPushResult",
        )
        ptt_hits = [needle.decode() for needle in ptt_needles if needle in binary]
        if ptt_hits:
            severity = "error" if mac_availability != "disabled" else "warning"
            message = (
                "PushToTalk framework or PT symbols remain in a binary intended to run on Mac."
                if mac_availability != "disabled"
                else "PushToTalk framework or PT symbols remain; Mac availability is declared disabled."
            )
            issues.append(
                _issue(
                    severity,
                    "ITMS-90863",
                    message,
                    ptt_hits,
                    "Remove all direct/transitive PushToTalk linkage, or disable Apple-silicon Mac availability.",
                    bundle_id,
                )
            )

        for rule in PRIVACY_RULES:
            hits = [needle.decode(errors="replace") for needle in rule["needles"] if needle in binary]
            if hits and not _purpose_present(info, rule["key"]):
                issues.append(
                    _issue(
                        "error",
                        "ITMS-90683",
                        f"{rule['key']} is missing or empty despite {rule['reason']}.",
                        hits,
                        f"Add a clear user-facing {rule['key']} value, or remove the triggering API/SDK linkage.",
                        bundle_id,
                    )
                )

        raw_families = info.get("UIDeviceFamily") or []
        if isinstance(raw_families, int):
            raw_families = [raw_families]
        family_names = [
            name
            for number, name in ((1, "iphone"), (2, "ipad"), (3, "apple-tv"), (7, "vision"))
            if number in raw_families
        ]
        error_count = sum(issue["severity"] == "error" for issue in issues)
        warning_count = sum(issue["severity"] == "warning" for issue in issues)
        return {
            "ready": error_count == 0,
            "artifact": {
                "path": str(source),
                "type": artifact_type,
                "appPath": str(app),
            },
            "app": {
                "name": info.get("CFBundleDisplayName") or info.get("CFBundleName"),
                "bundleId": bundle_id,
                "version": info.get("CFBundleShortVersionString"),
                "build": info.get("CFBundleVersion"),
                "minimumOSVersion": info.get("MinimumOSVersion"),
                "deviceFamilies": family_names,
                "rawDeviceFamilies": raw_families,
                "requiredScreenshotFamilies": family_names,
                "backgroundModes": background_modes,
            },
            "macAvailability": mac_availability,
            "signedEntitlements": entitlements,
            "embeddedBundles": embedded_bundles,
            "scannedBinaries": binary_paths,
            "architectures": architectures,
            "issues": issues,
            "warnings": warnings,
            "summary": {"errors": error_count, "warnings": warning_count},
            "note": (
                "This catches common artifact-level failures, but Apple's server-side "
                "validation remains authoritative."
            ),
        }
