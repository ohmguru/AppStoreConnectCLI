"""High-level, safety-first App Store submission workflow."""

from __future__ import annotations

import hashlib
import re
import time
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


EDITABLE_VERSION_STATES = {
    "PREPARE_FOR_SUBMISSION",
    "DEVELOPER_REJECTED",
    "REJECTED",
    "METADATA_REJECTED",
    "INVALID_BINARY",
}

DEVICE_SCREENSHOTS = {
    "iphone": ({"APP_IPHONE_67", "APP_IPHONE_65"}, "iPhone 6.7-inch or 6.5-inch"),
    "ipad": ({"APP_IPAD_PRO_3GEN_129"}, "13-inch iPad"),
    "mac": ({"APP_DESKTOP"}, "Mac"),
    "tvos": ({"APP_APPLE_TV"}, "Apple TV"),
    "visionos": ({"APP_APPLE_VISION_PRO"}, "Apple Vision Pro"),
}

PLATFORM_DEVICE_FAMILIES = {
    "MAC_OS": ("mac",),
    "TV_OS": ("tvos",),
    "VISION_OS": ("visionos",),
}

APP_INFO_LOCALIZATION_FIELDS = (
    "name",
    "subtitle",
    "privacyPolicyUrl",
    "privacyChoicesUrl",
    "privacyPolicyText",
)
VERSION_LOCALIZATION_FIELDS = (
    "description",
    "keywords",
    "marketingUrl",
    "promotionalText",
    "supportUrl",
    "whatsNew",
)

LOCALIZATION_LIMITS = {
    ("appInfo", "name"): {"min": 2, "max": 30, "unit": "characters"},
    ("appInfo", "subtitle"): {"max": 30, "unit": "characters"},
    ("version", "description"): {"max": 4000, "unit": "characters"},
    ("version", "keywords"): {"max": 100, "unit": "bytes"},
    ("version", "promotionalText"): {"max": 170, "unit": "characters"},
    ("version", "whatsNew"): {"max": 4000, "unit": "characters"},
}

URL_FIELDS = {
    ("appInfo", "privacyPolicyUrl"),
    ("appInfo", "privacyChoicesUrl"),
    ("version", "marketingUrl"),
    ("version", "supportUrl"),
}

ENTITLEMENT_CAPABILITIES = {
    "aps-environment": "PUSH_NOTIFICATIONS",
    "com.apple.developer.push-to-talk": "PUSH_TO_TALK",
    "com.apple.developer.associated-domains": "ASSOCIATED_DOMAINS",
    "com.apple.developer.in-app-payments": "APPLE_PAY",
    "com.apple.security.application-groups": "APP_GROUPS",
    "com.apple.developer.healthkit": "HEALTHKIT",
    "com.apple.developer.homekit": "HOMEKIT",
    "com.apple.developer.icloud-services": "ICLOUD",
    "com.apple.developer.networking.networkextension": "NETWORK_EXTENSIONS",
    "com.apple.developer.networking.multipath": "MULTIPATH",
    "com.apple.developer.nfc.readersession.formats": "NFC_TAG_READING",
    "com.apple.developer.siri": "SIRIKIT",
    "com.apple.developer.applesignin": "APPLE_ID_AUTH",
    "com.apple.developer.networking.HotspotConfiguration": "HOT_SPOT",
    "com.apple.developer.networking.wifi-info": "ACCESS_WIFI_INFORMATION",
    "com.apple.developer.usernotifications.communication": "USERNOTIFICATIONS_COMMUNICATION",
    "com.apple.developer.usernotifications.time-sensitive": "USERNOTIFICATIONS_TIMESENSITIVE",
}


def diagnostic_guidance(code: str | None, description: str) -> dict[str, Any]:
    """Translate common Apple upload diagnostics into prevention-oriented guidance."""
    text = description or ""
    normalized_code = (code or "").upper()
    if normalized_code.startswith("ITMS-"):
        normalized_code = normalized_code[5:]
    if normalized_code == "90863" or "symbols that aren’t present in macos" in text.lower():
        return {
            "category": "apple_silicon_mac_compatibility",
            "summary": (
                "The iOS binary links symbols unavailable when the app runs on an "
                "Apple-silicon Mac."
            ),
            "steps": [
                "If Push to Talk was removed, delete all PushToTalk imports, framework "
                "linkage, and transitive SDK references, then create a clean archive.",
                "Inspect the archived executable with otool and nm to confirm neither "
                "PushToTalk.framework nor PT* symbols remain.",
                "If the feature remains iPhone-only, isolate and weak-link unsupported code "
                "with runtime guards, or disable Apple-silicon Mac availability for the app.",
            ],
        }
    if normalized_code == "90917" or "push-to-talk entitlement" in text.lower():
        return {
            "category": "entitlements",
            "summary": "The archived app declares Push to Talk background mode without its entitlement.",
            "steps": [
                "If Push to Talk is not used, remove 'push-to-talk' from UIBackgroundModes.",
                "If it is used, enable the capability for the App ID and ensure the signed "
                "archive contains com.apple.developer.push-to-talk.",
                "Inspect the archived Info.plist and signed entitlements, not only project source files.",
            ],
        }
    if normalized_code == "90683" or "missing purpose string" in text.lower():
        match = re.search(r"\b(NS[A-Za-z0-9]+UsageDescription)\b", text)
        key = match.group(1) if match else "the reported usage-description key"
        return {
            "category": "privacy_usage_description",
            "summary": f"The uploaded binary references protected APIs but is missing {key}.",
            "steps": [
                f"If the feature is used, add a clear user-facing {key} value and localize it.",
                "If the feature is not used, remove the API, capability, or SDK reference that triggers it.",
                "Inspect the final archived app because linked third-party SDKs can trigger this check.",
            ],
        }
    if "privacy manifest" in text.lower():
        return {
            "category": "privacy_manifest",
            "summary": "Apple could not validate required privacy-manifest declarations.",
            "steps": [
                "Update the named SDK and include a valid PrivacyInfo.xcprivacy file.",
                "Verify required-reason API declarations against the APIs present in the archive.",
                "Inspect every embedded framework, extension, and app clip in the final archive.",
            ],
        }
    if "invalid binary" in text.lower() or "invalid bundle" in text.lower():
        return {
            "category": "binary_validation",
            "summary": "Apple rejected the uploaded archive structure or signed binary.",
            "steps": [
                "Use the exact Apple error text to identify the bundle or executable.",
                "Validate the archive, signing identities, provisioning profiles, and embedded frameworks.",
                "Re-run validation on the exported archive before uploading another build number.",
            ],
        }
    return {
        "category": "apple_upload_diagnostic",
        "summary": "Apple reported an upload diagnostic that needs inspection.",
        "steps": [
            "Use the diagnostic code and full description as the coding-agent input.",
            "Verify the proposed fix against the final archive before uploading again.",
        ],
    }


def group_upload_diagnostics(uploads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group repeated diagnostics and show whether each remains on the newest build."""
    if not uploads:
        return []
    reference_upload = next(
        (
            upload
            for upload in uploads
            if upload.get("state") not in {"AWAITING_UPLOAD", "PROCESSING"}
        ),
        uploads[0],
    )
    newest_build = reference_upload.get("build")
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for upload in uploads:
        for diagnostic in upload.get("diagnostics", []):
            description = " ".join((diagnostic.get("description") or "").split())
            key = (diagnostic.get("code") or "", description)
            issue = grouped.setdefault(
                key,
                {
                    "code": diagnostic.get("code"),
                    "description": description,
                    "severities": set(),
                    "builds": [],
                    "guidance": diagnostic_guidance(diagnostic.get("code"), description),
                },
            )
            issue["severities"].add(diagnostic.get("severity"))
            if upload.get("build") not in issue["builds"]:
                issue["builds"].append(upload.get("build"))
    result = []
    for issue in grouped.values():
        issue["severities"] = sorted(value for value in issue["severities"] if value)
        issue["status"] = (
            "active_on_latest_processed"
            if newest_build in issue["builds"]
            else "absent_from_latest_processed"
        )
        result.append(issue)
    return sorted(
        result,
        key=lambda issue: (
            issue["status"] != "active_on_latest_processed",
            issue.get("code") or "",
            issue["description"],
        ),
    )


class SubmissionError(RuntimeError):
    """A submission workflow error that should be shown directly to the user."""


def _data(body: dict[str, Any]) -> Any:
    return body.get("data")


def _field_length(value: str, unit: str) -> int:
    normalized = unicodedata.normalize("NFC", value)
    return len(normalized.encode("utf-8")) if unit == "bytes" else len(normalized)


def validate_localization(
    locale: str,
    sections: dict[str, Any],
    platform: str,
    is_first_version: bool = True,
) -> dict[str, Any]:
    """Validate Apple's documented localized metadata constraints."""
    errors: list[str] = []
    warnings: list[str] = []
    usage: list[dict[str, Any]] = []
    app_info = sections.get("appInfo", {})
    version = sections.get("version", {})

    required = [
        ("appInfo", "name"),
        ("version", "description"),
        ("version", "keywords"),
        ("version", "supportUrl"),
    ]
    required.append(
        ("appInfo", "privacyPolicyText")
        if platform == "TV_OS"
        else ("appInfo", "privacyPolicyUrl")
    )
    if not is_first_version:
        required.append(("version", "whatsNew"))
    for section, field in required:
        values = app_info if section == "appInfo" else version
        if not values.get(field):
            errors.append(f"{locale}.{section}.{field} is required")

    for (section, field), rule in LOCALIZATION_LIMITS.items():
        values = app_info if section == "appInfo" else version
        value = values.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            errors.append(f"{locale}.{section}.{field} must be a string or null")
            continue
        used = _field_length(value, rule["unit"])
        usage.append(
            {
                "field": f"{section}.{field}",
                "used": used,
                "minimum": rule.get("min"),
                "maximum": rule["max"],
                "remaining": rule["max"] - used,
                "unit": rule["unit"],
            }
        )
        if used < rule.get("min", 0):
            errors.append(
                f"{locale}.{section}.{field} uses {used} {rule['unit']}; "
                f"minimum is {rule['min']}"
            )
        if used > rule["max"]:
            errors.append(
                f"{locale}.{section}.{field} uses {used} {rule['unit']}; "
                f"maximum is {rule['max']}"
            )

    for section, field in URL_FIELDS:
        values = app_info if section == "appInfo" else version
        value = values.get(field)
        if not value:
            continue
        if not isinstance(value, str):
            errors.append(f"{locale}.{section}.{field} must be a string or null")
            continue
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            errors.append(f"{locale}.{section}.{field} must be an HTTP(S) URL")

    keywords = version.get("keywords")
    if isinstance(keywords, str):
        short = [word.strip() for word in keywords.split(",") if 0 < len(word.strip()) <= 2]
        if short:
            warnings.append(
                f"{locale}.version.keywords contains keywords of two characters or fewer: "
                + ", ".join(short)
            )
    return {"errors": errors, "warnings": warnings, "usage": usage}


class SubmissionService:
    """Compose App Store Connect resources into a practical release workflow."""

    def __init__(self, client: Any):
        self.client = client

    def _app(self, app_id: str) -> dict[str, Any]:
        return _data(self.client.get(f"apps/{app_id}"))

    def _version(
        self, app_id: str, platform: str, version_id: str | None = None
    ) -> dict[str, Any]:
        versions = _data(
            self.client.get(
                f"apps/{app_id}/appStoreVersions",
                params={"filter[platform]": platform, "limit": 200},
            )
        ) or []
        if version_id:
            matches = [item for item in versions if item["id"] == version_id]
            if not matches:
                raise SubmissionError(
                    f"Version {version_id} is not an {platform} version of app {app_id}."
                )
            return matches[0]

        editable = [
            item
            for item in versions
            if item.get("attributes", {}).get("appStoreState") in EDITABLE_VERSION_STATES
        ]
        if not editable:
            raise SubmissionError(
                f"No editable {platform} App Store version found for app {app_id}."
            )
        if len(editable) > 1:
            choices = ", ".join(
                f"{v.get('attributes', {}).get('versionString')} ({v['id']})"
                for v in editable
            )
            raise SubmissionError(
                f"Multiple editable versions found: {choices}. Pass --version-id."
            )
        return editable[0]

    def _is_first_version(self, app_id: str, platform: str) -> bool:
        versions = _data(
            self.client.get(
                f"apps/{app_id}/appStoreVersions",
                params={"filter[platform]": platform, "limit": 200},
            )
        ) or []
        return len(versions) <= 1

    def _localizations(self, version_id: str) -> list[dict[str, Any]]:
        return _data(
            self.client.get(
                f"appStoreVersions/{version_id}/appStoreVersionLocalizations",
                params={"limit": 200},
            )
        ) or []

    def _app_info(self, app_id: str) -> dict[str, Any]:
        infos = _data(
            self.client.get(f"apps/{app_id}/appInfos", params={"limit": 200})
        ) or []
        if not infos:
            raise SubmissionError(f"No app info resource exists for app {app_id}.")
        editable = [
            item
            for item in infos
            if item.get("attributes", {}).get("state") in EDITABLE_VERSION_STATES
        ]
        candidates = editable or infos
        if len(candidates) > 1:
            raise SubmissionError(
                f"Multiple editable app info resources exist for app {app_id}; "
                "the CLI cannot choose safely."
            )
        return candidates[0]

    def _app_info_localizations(self, app_info_id: str) -> list[dict[str, Any]]:
        return _data(
            self.client.get(
                f"appInfos/{app_info_id}/appInfoLocalizations",
                params={"limit": 200},
            )
        ) or []

    def localization_manifest(
        self, app_id: str, platform: str = "IOS", version_id: str | None = None
    ) -> dict[str, Any]:
        """Export portable app-level and version-level localized metadata."""
        app = self._app(app_id)
        version = self._version(app_id, platform, version_id)
        is_first_version = self._is_first_version(app_id, platform)
        app_info = self._app_info(app_id)
        app_localizations = self._app_info_localizations(app_info["id"])
        version_localizations = self._localizations(version["id"])
        by_locale: dict[str, dict[str, Any]] = {}
        for item in app_localizations:
            attrs = item.get("attributes", {})
            locale = attrs.get("locale")
            if locale:
                by_locale.setdefault(locale, {})["appInfo"] = {
                    field: attrs.get(field)
                    for field in APP_INFO_LOCALIZATION_FIELDS
                    if attrs.get(field) is not None
                }
        for item in version_localizations:
            attrs = item.get("attributes", {})
            locale = attrs.get("locale")
            if locale:
                by_locale.setdefault(locale, {})["version"] = {
                    field: attrs.get(field)
                    for field in VERSION_LOCALIZATION_FIELDS
                    if attrs.get(field) is not None
                }
        return {
            "schemaVersion": 1,
            "app": {
                "id": app_id,
                "name": app.get("attributes", {}).get("name"),
                "bundleId": app.get("attributes", {}).get("bundleId"),
                "primaryLocale": app.get("attributes", {}).get("primaryLocale"),
            },
            "version": {
                "id": version["id"],
                "versionString": version.get("attributes", {}).get("versionString"),
                "platform": platform,
                "isFirstVersion": is_first_version,
            },
            "localizations": dict(sorted(by_locale.items())),
        }

    def localization_audit(
        self, app_id: str, platform: str = "IOS", version_id: str | None = None
    ) -> dict[str, Any]:
        manifest = self.localization_manifest(app_id, platform, version_id)
        primary_locale = manifest["app"].get("primaryLocale")
        results = []
        all_warnings = []
        for locale, sections in manifest["localizations"].items():
            validation = validate_localization(
                locale,
                sections,
                platform,
                manifest["version"].get("isFirstVersion", True),
            )
            all_warnings.extend(validation["warnings"])
            results.append(
                {
                    "locale": locale,
                    "primary": locale == primary_locale,
                    "complete": not validation["errors"],
                    "missing": validation["errors"],
                    "warnings": validation["warnings"],
                    "usage": validation["usage"],
                }
            )
        issues = [
            issue
            for item in results
            for issue in item["missing"]
        ]
        if primary_locale not in manifest["localizations"]:
            issues.insert(0, f"{primary_locale}: primary locale is absent")
        return {
            "ready": not issues,
            "app": manifest["app"],
            "version": manifest["version"],
            "locales": results,
            "issues": issues,
            "warnings": all_warnings,
        }

    def apply_localization_manifest(
        self,
        app_id: str,
        manifest: dict[str, Any],
        platform: str = "IOS",
        version_id: str | None = None,
    ) -> dict[str, Any]:
        """Create or update localized metadata without deleting unlisted locales."""
        if manifest.get("schemaVersion") != 1:
            raise SubmissionError("Localization file must have schemaVersion 1.")
        localizations = manifest.get("localizations")
        if not isinstance(localizations, dict) or not localizations:
            raise SubmissionError("Localization file must contain a non-empty localizations object.")

        version = self._version(app_id, platform, version_id)
        is_first_version = self._is_first_version(app_id, platform)
        app_info = self._app_info(app_id)
        existing_app = {
            item.get("attributes", {}).get("locale"): item
            for item in self._app_info_localizations(app_info["id"])
        }
        existing_version = {
            item.get("attributes", {}).get("locale"): item
            for item in self._localizations(version["id"])
        }

        # Validate the entire file before the first API mutation so a typo in a later
        # locale cannot leave App Store Connect partially updated.
        for locale, sections in sorted(localizations.items()):
            if not isinstance(locale, str) or not locale.strip():
                raise SubmissionError("Localization keys must be non-empty locale strings.")
            if not isinstance(sections, dict):
                raise SubmissionError(f"Localization {locale!r} must be an object.")
            unknown_sections = set(sections) - {"appInfo", "version"}
            if unknown_sections:
                raise SubmissionError(
                    f"{locale} has unknown sections: {', '.join(sorted(unknown_sections))}."
                )
            for section, allowed in (
                ("appInfo", set(APP_INFO_LOCALIZATION_FIELDS)),
                ("version", set(VERSION_LOCALIZATION_FIELDS)),
            ):
                values = sections.get(section)
                if values is None:
                    continue
                if not isinstance(values, dict):
                    raise SubmissionError(f"{locale}.{section} must be an object.")
                unknown_fields = set(values) - allowed
                if unknown_fields:
                    raise SubmissionError(
                        f"{locale}.{section} has unknown fields: "
                        f"{', '.join(sorted(unknown_fields))}."
                    )
                invalid_types = [
                    field
                    for field, value in values.items()
                    if value is not None and not isinstance(value, str)
                ]
                if invalid_types:
                    raise SubmissionError(
                        f"{locale}.{section} fields must be strings or null: "
                        f"{', '.join(sorted(invalid_types))}."
                    )

        validation_errors = []
        validation_warnings = []
        for locale, sections in sorted(localizations.items()):
            current_app = existing_app.get(locale, {}).get("attributes", {})
            current_version = existing_version.get(locale, {}).get("attributes", {})
            merged = {
                "appInfo": {
                    field: current_app.get(field)
                    for field in APP_INFO_LOCALIZATION_FIELDS
                    if current_app.get(field) is not None
                },
                "version": {
                    field: current_version.get(field)
                    for field in VERSION_LOCALIZATION_FIELDS
                    if current_version.get(field) is not None
                },
            }
            merged["appInfo"].update(sections.get("appInfo") or {})
            merged["version"].update(sections.get("version") or {})
            validation = validate_localization(
                locale, merged, platform, is_first_version
            )
            validation_errors.extend(validation["errors"])
            validation_warnings.extend(validation["warnings"])
        if validation_errors:
            raise SubmissionError(
                "Localization validation failed:\n- " + "\n- ".join(validation_errors)
            )

        actions = []
        for locale, sections in sorted(localizations.items()):
            app_values = sections.get("appInfo")
            if app_values is not None:
                attrs = {
                    field: app_values[field]
                    for field in APP_INFO_LOCALIZATION_FIELDS
                    if field in app_values
                }
                if attrs:
                    current = existing_app.get(locale)
                    if current:
                        self.client.patch(
                            f"appInfoLocalizations/{current['id']}",
                            data={
                                "data": {
                                    "type": "appInfoLocalizations",
                                    "id": current["id"],
                                    "attributes": attrs,
                                }
                            },
                        )
                        actions.append(f"updated app info {locale}")
                    else:
                        self.client.post(
                            "appInfoLocalizations",
                            data={
                                "data": {
                                    "type": "appInfoLocalizations",
                                    "attributes": {"locale": locale, **attrs},
                                    "relationships": {
                                        "appInfo": {
                                            "data": {
                                                "type": "appInfos",
                                                "id": app_info["id"],
                                            }
                                        }
                                    },
                                }
                            },
                        )
                        actions.append(f"created app info {locale}")

            version_values = sections.get("version")
            if version_values is not None:
                attrs = {
                    field: version_values[field]
                    for field in VERSION_LOCALIZATION_FIELDS
                    if field in version_values
                }
                if not attrs:
                    continue
                current = existing_version.get(locale)
                if current:
                    self.client.patch(
                        f"appStoreVersionLocalizations/{current['id']}",
                        data={
                            "data": {
                                "type": "appStoreVersionLocalizations",
                                "id": current["id"],
                                "attributes": attrs,
                            }
                        },
                    )
                    actions.append(f"updated version metadata {locale}")
                else:
                    self.client.post(
                        "appStoreVersionLocalizations",
                        data={
                            "data": {
                                "type": "appStoreVersionLocalizations",
                                "attributes": {"locale": locale, **attrs},
                                "relationships": {
                                    "appStoreVersion": {
                                        "data": {
                                            "type": "appStoreVersions",
                                            "id": version["id"],
                                        }
                                    }
                                },
                            }
                        },
                    )
                    actions.append(f"created version metadata {locale}")
        return {
            "appId": app_id,
            "versionId": version["id"],
            "actions": actions,
            "warnings": validation_warnings,
        }

    def _screenshot_sets(self, localization_id: str) -> list[dict[str, Any]]:
        return _data(
            self.client.get(
                f"appStoreVersionLocalizations/{localization_id}/appScreenshotSets",
                params={"limit": 200},
            )
        ) or []

    def _screenshots(self, screenshot_set_id: str) -> list[dict[str, Any]]:
        return _data(
            self.client.get(
                f"appScreenshotSets/{screenshot_set_id}/appScreenshots",
                params={"limit": 200},
            )
        ) or []

    def _build(self, version_id: str) -> dict[str, Any] | None:
        body = self.client.get_optional(f"appStoreVersions/{version_id}/build")
        return _data(body) if body else None

    def _device_families(self, build_id: str, platform: str) -> list[str]:
        """Derive storefront device families from Apple's processed build records."""
        fixed = PLATFORM_DEVICE_FAMILIES.get(platform)
        if fixed:
            return list(fixed)
        if platform != "IOS":
            return []

        detail = self.client.get(
            f"builds/{build_id}",
            params={"include": "buildBundles", "limit[buildBundles]": 50},
        )
        app_bundles = [
            bundle
            for bundle in detail.get("included", [])
            if bundle.get("type") == "buildBundles"
            and bundle.get("attributes", {}).get("bundleType") == "APP"
        ]
        families: set[str] = set()
        for bundle in app_bundles:
            sizes = _data(
                self.client.get(
                    f"buildBundles/{bundle['id']}/buildBundleFileSizes",
                    params={"limit": 200},
                )
            ) or []
            models = {
                item.get("attributes", {}).get("deviceModel", "") for item in sizes
            }
            if any(model.startswith("iPhone") for model in models):
                families.add("iphone")
            if any(model.startswith("iPad") for model in models):
                families.add("ipad")
        return sorted(families)

    def _draft_submission(self, app_id: str, platform: str) -> dict[str, Any] | None:
        submissions = _data(
            self.client.get(
                "reviewSubmissions",
                params={
                    "filter[app]": app_id,
                    "filter[platform]": platform,
                    "limit": 200,
                },
            )
        ) or []
        return next(
            (
                item
                for item in submissions
                if item.get("attributes", {}).get("state") == "READY_FOR_REVIEW"
            ),
            None,
        )

    def issue_report(
        self,
        app_id: str,
        platform: str = "IOS",
        build_number: str | None = None,
        history: int = 10,
    ) -> dict[str, Any]:
        """Collect persistent upload diagnostics and review state from Apple's API."""
        app = self._app(app_id)
        uploads = _data(
            self.client.get(f"apps/{app_id}/buildUploads", params={"limit": 200})
        ) or []
        uploads = [
            item
            for item in uploads
            if item.get("attributes", {}).get("platform") == platform
            and (
                build_number is None
                or item.get("attributes", {}).get("cfBundleVersion") == build_number
            )
        ]
        uploads.sort(
            key=lambda item: item.get("attributes", {}).get("createdDate") or "",
            reverse=True,
        )
        upload_reports = []
        for upload in uploads[:history]:
            attrs = upload.get("attributes", {})
            state = attrs.get("state") or {}
            diagnostics = []
            for severity in ("errors", "warnings", "infos"):
                for detail in state.get(severity) or []:
                    diagnostics.append(
                        {
                            "severity": severity[:-1],
                            "code": detail.get("code"),
                            "description": detail.get("description"),
                        }
                    )
            upload_reports.append(
                {
                    "id": upload["id"],
                    "version": attrs.get("cfBundleShortVersionString"),
                    "build": attrs.get("cfBundleVersion"),
                    "platform": attrs.get("platform"),
                    "state": state.get("state"),
                    "createdDate": attrs.get("createdDate"),
                    "uploadedDate": attrs.get("uploadedDate"),
                    "diagnostics": diagnostics,
                }
            )

        submissions = _data(
            self.client.get(
                "reviewSubmissions",
                params={
                    "filter[app]": app_id,
                    "filter[platform]": platform,
                    "limit": 200,
                },
            )
        ) or []
        review_reports = []
        for submission in submissions:
            attrs = submission.get("attributes", {})
            items = _data(
                self.client.get(
                    f"reviewSubmissions/{submission['id']}/items",
                    params={"limit": 200, "include": "appStoreVersion"},
                )
            ) or []
            review_reports.append(
                {
                    "id": submission["id"],
                    "state": attrs.get("state"),
                    "submittedDate": attrs.get("submittedDate"),
                    "items": [
                        {
                            "id": item["id"],
                            "state": item.get("attributes", {}).get("state"),
                        }
                        for item in items
                    ],
                }
            )
        return {
            "app": {
                "id": app_id,
                "name": app.get("attributes", {}).get("name"),
                "bundleId": app.get("attributes", {}).get("bundleId"),
            },
            "platform": platform,
            "uploads": upload_reports,
            "groupedIssues": group_upload_diagnostics(upload_reports),
            "reviewSubmissions": review_reports,
            "apiLimitations": [
                "Reviewer message threads and Resolution Center replies are not included "
                "in these API resources. Paste the Apple email alongside this JSON report "
                "when asking a coding agent to diagnose a human review rejection."
            ],
        }

    def registration_audit(
        self,
        app_id: str,
        archived_bundle_id: str,
        signed_entitlements: dict[str, Any],
        archived_version: str | None = None,
        archived_build: str | None = None,
        platform: str = "IOS",
    ) -> dict[str, Any]:
        """Compare an archived app with its registered App ID and capabilities."""
        app = self._app(app_id)
        registered_bundle_id = app.get("attributes", {}).get("bundleId")
        blockers: list[str] = []
        if archived_bundle_id != registered_bundle_id:
            blockers.append(
                f"Archive bundle ID {archived_bundle_id!r} does not match App Store app "
                f"bundle ID {registered_bundle_id!r}."
            )
        versions = _data(self.client.get(
            f"apps/{app_id}/appStoreVersions",
            params={"filter[platform]": platform, "limit": 200},
        )) or []
        matching_versions = [
            item for item in versions
            if item.get("attributes", {}).get("versionString") == archived_version
        ]
        registered_version = (
            matching_versions[0].get("attributes", {}).get("versionString")
            if matching_versions
            else None
        )
        if archived_version and not matching_versions:
            blockers.append(
                f"Archive marketing version {archived_version!r} has no {platform} "
                "App Store version record."
            )
        existing_builds = []
        if archived_build:
            existing_builds = [
                item
                for item in (
                    _data(self.client.get(
                        "builds",
                        params={
                            "filter[app]": app_id,
                            "filter[version]": archived_build,
                            "limit": 200,
                        },
                    ))
                    or []
                )
                if str(item.get("attributes", {}).get("version")) == str(archived_build)
            ]
            if existing_builds:
                blockers.append(
                    f"Build number {archived_build!r} already exists in App Store Connect; "
                    "increment CFBundleVersion before uploading."
                )
        body = self.client.get(
            "bundleIds",
            params={
                "filter[identifier]": registered_bundle_id,
                "include": "bundleIdCapabilities",
                "limit": 200,
            },
        )
        bundle_ids = [
            item for item in (_data(body) or [])
            if item.get("attributes", {}).get("identifier") == registered_bundle_id
        ]
        if len(bundle_ids) != 1:
            blockers.append(
                f"Expected one registered Bundle ID for {registered_bundle_id!r}; "
                f"found {len(bundle_ids)}."
            )
        capability_ids = {
            item.get("id")
            for bundle in bundle_ids
            for item in bundle.get("relationships", {})
            .get("bundleIdCapabilities", {})
            .get("data", [])
        }
        enabled = {
            item.get("attributes", {}).get("capabilityType")
            for item in body.get("included", [])
            if item.get("type") == "bundleIdCapabilities"
            and item.get("id") in capability_ids
        }
        expected = {
            capability
            for entitlement, capability in ENTITLEMENT_CAPABILITIES.items()
            if signed_entitlements.get(entitlement)
        }
        missing = sorted(expected - enabled)
        if missing:
            blockers.append(
                "Signed entitlements require capabilities not enabled for the registered "
                f"Bundle ID: {', '.join(missing)}."
            )
        stale_capabilities = sorted(
            (enabled - expected).intersection({"PUSH_TO_TALK"})
        )
        warnings = []
        if stale_capabilities:
            warnings.append(
                "Registered capabilities remain enabled but are absent from the signed "
                f"archive: {', '.join(stale_capabilities)}."
            )
        return {
            "ready": not blockers,
            "appId": app_id,
            "archivedBundleId": archived_bundle_id,
            "registeredBundleId": registered_bundle_id,
            "archivedVersion": archived_version,
            "registeredVersion": registered_version,
            "archivedBuild": archived_build,
            "buildNumberAlreadyExists": bool(existing_builds),
            "expectedCapabilities": sorted(expected),
            "enabledCapabilities": sorted(value for value in enabled if value),
            "missingCapabilities": missing,
            "staleCapabilities": stale_capabilities,
            "blockers": blockers,
            "warnings": warnings,
        }

    def audit(
        self,
        app_id: str,
        platform: str = "IOS",
        version_id: str | None = None,
        devices: str = "auto",
    ) -> dict[str, Any]:
        app = self._app(app_id)
        version = self._version(app_id, platform, version_id)
        version_id = version["id"]
        localizations = self._localizations(version_id)
        build = self._build(version_id)
        draft = self._draft_submission(app_id, platform)
        blockers: list[str] = []
        warnings: list[str] = []
        detected_families = self._device_families(build["id"], platform) if build else []
        if devices == "auto":
            required_families = tuple(detected_families)
            if build and not required_families:
                blockers.append(
                    "Could not determine supported devices from Apple's build metadata; "
                    "pass --devices explicitly."
                )
        elif devices == "universal":
            required_families = ("iphone", "ipad")
        else:
            required_families = (devices,)

        localization_report = self.localization_audit(app_id, platform, version_id)
        for issue in localization_report["issues"]:
            blockers.append(f"Localization {issue}")
        warnings.extend(localization_report["warnings"])

        if not localizations:
            blockers.append("No App Store version localization exists.")

        primary_locale = app.get("attributes", {}).get("primaryLocale")
        primary = next(
            (
                loc
                for loc in localizations
                if loc.get("attributes", {}).get("locale") == primary_locale
            ),
            localizations[0] if localizations else None,
        )
        if primary and primary_locale != primary.get("attributes", {}).get("locale"):
            warnings.append(
                f"Primary locale {primary_locale!r} was not found; auditing "
                f"{primary.get('attributes', {}).get('locale')!r} instead."
            )

        screenshot_summary: list[dict[str, Any]] = []
        if primary:
            attrs = primary.get("attributes", {})
            for field, label in (("description", "description"), ("supportUrl", "support URL")):
                if not attrs.get(field):
                    blockers.append(f"Primary localization is missing its {label}.")

            for screenshot_set in self._screenshot_sets(primary["id"]):
                display_type = screenshot_set.get("attributes", {}).get(
                    "screenshotDisplayType", "UNKNOWN"
                )
                screenshots = self._screenshots(screenshot_set["id"])
                complete = 0
                for screenshot in screenshots:
                    state = (
                        screenshot.get("attributes", {})
                        .get("assetDeliveryState", {})
                        .get("state")
                    )
                    if state == "COMPLETE":
                        complete += 1
                    else:
                        blockers.append(
                            f"Screenshot {screenshot['id']} ({display_type}) is {state or 'not uploaded'}."
                        )
                screenshot_summary.append(
                    {
                        "id": screenshot_set["id"],
                        "displayType": display_type,
                        "total": len(screenshots),
                        "complete": complete,
                    }
                )

            present = {
                item["displayType"]
                for item in screenshot_summary
                if item["complete"] > 0
            }
            for family in required_families:
                accepted, label = DEVICE_SCREENSHOTS[family]
                if not accepted.intersection(present):
                    blockers.append(f"Missing a completed screenshot for {label} displays.")

        if not build:
            blockers.append("No build is attached to the App Store version.")
        else:
            build_attrs = build.get("attributes", {})
            if build_attrs.get("processingState") != "VALID":
                blockers.append(
                    f"Attached build is {build_attrs.get('processingState', 'not VALID')}."
                )
            if build_attrs.get("expired"):
                blockers.append("Attached build is expired.")

        draft_items: list[dict[str, Any]] = []
        if draft:
            draft_items = _data(
                self.client.get(
                    f"reviewSubmissions/{draft['id']}/items",
                    params={"limit": 200, "include": "appStoreVersion"},
                )
            ) or []

        return {
            "ready": not blockers,
            "app": {
                "id": app_id,
                "name": app.get("attributes", {}).get("name"),
                "bundleId": app.get("attributes", {}).get("bundleId"),
                "primaryLocale": primary_locale,
            },
            "version": {
                "id": version_id,
                "versionString": version.get("attributes", {}).get("versionString"),
                "state": version.get("attributes", {}).get("appStoreState"),
                "platform": platform,
            },
            "build": None
            if not build
            else {
                "id": build["id"],
                "number": build.get("attributes", {}).get("version"),
                "processingState": build.get("attributes", {}).get("processingState"),
                "uploadedDate": build.get("attributes", {}).get("uploadedDate"),
                "deviceFamilies": detected_families,
            },
            "localization": None
            if not primary
            else {
                "id": primary["id"],
                "locale": primary.get("attributes", {}).get("locale"),
            },
            "screenshots": screenshot_summary,
            "localizationIssues": localization_report["issues"],
            "reviewSubmission": None
            if not draft
            else {
                "id": draft["id"],
                "state": draft.get("attributes", {}).get("state"),
                "itemCount": len(draft_items),
                "containsVersion": any(
                    item.get("attributes", {}).get("state") != "REMOVED"
                    and item.get("relationships", {})
                    .get("appStoreVersion", {})
                    .get("data", {})
                    .get("id")
                    == version_id
                    for item in draft_items
                ),
            },
            "blockers": blockers,
            "warnings": warnings,
            "note": (
                "This local preflight catches common blockers; Apple performs the final "
                "authoritative validation when the review item is created and submitted."
            ),
        }

    def attach_build(
        self, app_id: str, build_id: str, platform: str, version_id: str | None
    ) -> dict[str, Any]:
        version = self._version(app_id, platform, version_id)
        self.client.patch(
            f"appStoreVersions/{version['id']}/relationships/build",
            data={"data": {"type": "builds", "id": build_id}},
        )
        return {"versionId": version["id"], "buildId": build_id}

    def upload_screenshot(
        self,
        app_id: str,
        file_path: Path,
        display_type: str,
        locale: str | None,
        platform: str,
        version_id: str | None,
        wait_seconds: int = 60,
    ) -> dict[str, Any]:
        if not file_path.is_file():
            raise SubmissionError(f"Screenshot not found: {file_path}")
        version = self._version(app_id, platform, version_id)
        localizations = self._localizations(version["id"])
        if locale:
            localizations = [
                loc
                for loc in localizations
                if loc.get("attributes", {}).get("locale") == locale
            ]
        if len(localizations) != 1:
            available = ", ".join(
                loc.get("attributes", {}).get("locale", "?") for loc in localizations
            )
            raise SubmissionError(
                "Could not choose one localization. Pass --locale. "
                f"Available matches: {available or 'none'}."
            )
        localization = localizations[0]
        sets = self._screenshot_sets(localization["id"])
        screenshot_set = next(
            (
                item
                for item in sets
                if item.get("attributes", {}).get("screenshotDisplayType")
                == display_type
            ),
            None,
        )
        if screenshot_set is None:
            screenshot_set = _data(
                self.client.post(
                    "appScreenshotSets",
                    data={
                        "data": {
                            "type": "appScreenshotSets",
                            "attributes": {"screenshotDisplayType": display_type},
                            "relationships": {
                                "appStoreVersionLocalization": {
                                    "data": {
                                        "type": "appStoreVersionLocalizations",
                                        "id": localization["id"],
                                    }
                                }
                            },
                        }
                    },
                )
            )

        size = file_path.stat().st_size
        screenshot = _data(
            self.client.post(
                "appScreenshots",
                data={
                    "data": {
                        "type": "appScreenshots",
                        "attributes": {"fileName": file_path.name, "fileSize": size},
                        "relationships": {
                            "appScreenshotSet": {
                                "data": {
                                    "type": "appScreenshotSets",
                                    "id": screenshot_set["id"],
                                }
                            }
                        },
                    }
                },
            )
        )
        operations = screenshot.get("attributes", {}).get("uploadOperations") or []
        with file_path.open("rb") as source:
            for operation in operations:
                source.seek(operation.get("offset", 0))
                content = source.read(operation["length"])
                headers = {
                    item["name"]: item["value"]
                    for item in operation.get("requestHeaders", [])
                }
                self.client.upload(
                    operation.get("method", "PUT"),
                    operation["url"],
                    headers=headers,
                    content=content,
                )

        checksum = hashlib.md5(file_path.read_bytes()).hexdigest()
        updated = _data(
            self.client.patch(
                f"appScreenshots/{screenshot['id']}",
                data={
                    "data": {
                        "type": "appScreenshots",
                        "id": screenshot["id"],
                        "attributes": {
                            "sourceFileChecksum": checksum,
                            "uploaded": True,
                        },
                    }
                },
            )
        )
        deadline = time.monotonic() + wait_seconds
        while wait_seconds and time.monotonic() < deadline:
            state = (
                updated.get("attributes", {})
                .get("assetDeliveryState", {})
                .get("state")
            )
            if state in {"COMPLETE", "FAILED"}:
                break
            time.sleep(2)
            updated = _data(self.client.get(f"appScreenshots/{screenshot['id']}"))
        return {
            "id": screenshot["id"],
            "fileName": file_path.name,
            "displayType": display_type,
            "locale": localization.get("attributes", {}).get("locale"),
            "deliveryState": updated.get("attributes", {}).get("assetDeliveryState"),
        }

    def submit(
        self,
        app_id: str,
        platform: str,
        version_id: str | None,
        devices: str,
    ) -> dict[str, Any]:
        report = self.audit(app_id, platform, version_id, devices)
        if report["blockers"]:
            raise SubmissionError(
                "Preflight failed:\n- " + "\n- ".join(report["blockers"])
            )
        version_id = report["version"]["id"]
        draft = report["reviewSubmission"]
        if not draft:
            draft = _data(
                self.client.post(
                    "reviewSubmissions",
                    data={
                        "data": {
                            "type": "reviewSubmissions",
                            "attributes": {"platform": platform},
                            "relationships": {
                                "app": {"data": {"type": "apps", "id": app_id}}
                            },
                        }
                    },
                )
            )
            draft = {"id": draft["id"], "containsVersion": False}
        if not draft.get("containsVersion"):
            self.client.post(
                "reviewSubmissionItems",
                data={
                    "data": {
                        "type": "reviewSubmissionItems",
                        "relationships": {
                            "reviewSubmission": {
                                "data": {
                                    "type": "reviewSubmissions",
                                    "id": draft["id"],
                                }
                            },
                            "appStoreVersion": {
                                "data": {
                                    "type": "appStoreVersions",
                                    "id": version_id,
                                }
                            },
                        },
                    }
                },
            )
        result = _data(
            self.client.patch(
                f"reviewSubmissions/{draft['id']}",
                data={
                    "data": {
                        "type": "reviewSubmissions",
                        "id": draft["id"],
                        "attributes": {"submitted": True},
                    }
                },
            )
        )
        return {
            "submissionId": draft["id"],
            "versionId": version_id,
            "state": result.get("attributes", {}).get("state"),
        }
