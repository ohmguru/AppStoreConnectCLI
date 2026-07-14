import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from appstore_cli.cli import cli
from appstore_cli.submission import (
    SubmissionError,
    SubmissionService,
    diagnostic_guidance,
    group_upload_diagnostics,
    validate_localization,
)


APP_ID = "app-1"
VERSION_ID = "version-1"
LOCALIZATION_ID = "loc-1"
BUILD_ID = "build-1"
DRAFT_ID = "draft-1"
APP_INFO_ID = "app-info-1"


def resource(resource_type, resource_id, **attributes):
    return {"type": resource_type, "id": resource_id, "attributes": attributes}


class FakeClient:
    def __init__(self, include_ipad=False):
        self.include_ipad = include_ipad
        self.posts = []
        self.patches = []
        self.uploads = []

    def get(self, path, params=None):
        if path == f"apps/{APP_ID}":
            return {
                "data": resource(
                    "apps",
                    APP_ID,
                    name="Example",
                    bundleId="com.example.app",
                    primaryLocale="en-US",
                )
            }
        if path == f"apps/{APP_ID}/appStoreVersions":
            return {
                "data": [
                    resource(
                        "appStoreVersions",
                        VERSION_ID,
                        platform="IOS",
                        versionString="1.0",
                        appStoreState="PREPARE_FOR_SUBMISSION",
                    )
                ]
            }
        if path == f"apps/{APP_ID}/appInfos":
            return {
                "data": [
                    resource(
                        "appInfos",
                        APP_INFO_ID,
                        state="PREPARE_FOR_SUBMISSION",
                        appStoreState="PREPARE_FOR_SUBMISSION",
                    )
                ]
            }
        if path == f"apps/{APP_ID}/buildUploads":
            return {
                "data": [
                    resource(
                        "buildUploads",
                        "upload-42",
                        cfBundleShortVersionString="1.0",
                        cfBundleVersion="42",
                        createdDate="2026-07-14T12:00:00Z",
                        uploadedDate="2026-07-14T12:01:00Z",
                        platform="IOS",
                        state={
                            "state": "COMPLETE",
                            "errors": [],
                            "warnings": [
                                {
                                    "code": "90683",
                                    "description": "Missing purpose string: "
                                    "NSLocationWhenInUseUsageDescription key is required.",
                                }
                            ],
                            "infos": [],
                        },
                    ),
                    resource(
                        "buildUploads",
                        "upload-41",
                        cfBundleShortVersionString="1.0",
                        cfBundleVersion="41",
                        createdDate="2026-07-14T10:00:00Z",
                        uploadedDate="2026-07-14T10:01:00Z",
                        platform="IOS",
                        state={
                            "state": "COMPLETE",
                            "errors": [],
                            "warnings": [
                                {
                                    "code": "90917",
                                    "description": "Missing push-to-talk entitlement.",
                                }
                            ],
                            "infos": [],
                        },
                    ),
                ]
            }
        if path == "bundleIds":
            return {
                "data": [
                    {
                        **resource(
                            "bundleIds",
                            "bundle-id-1",
                            identifier="com.example.app",
                            platform="UNIVERSAL",
                        ),
                        "relationships": {
                            "bundleIdCapabilities": {
                                "data": [
                                    {
                                        "type": "bundleIdCapabilities",
                                        "id": "capability-1",
                                    }
                                ]
                            }
                        },
                    }
                ],
                "included": [
                    resource(
                        "bundleIdCapabilities",
                        "capability-1",
                        capabilityType="PUSH_NOTIFICATIONS",
                        settings=[],
                    )
                ],
            }
        if path == "builds":
            return {
                "data": [resource("builds", BUILD_ID, version="42")]
                if params.get("filter[version]") == "42"
                else []
            }
        if path == f"appInfos/{APP_INFO_ID}/appInfoLocalizations":
            return {
                "data": [
                    resource(
                        "appInfoLocalizations",
                        "app-loc-en",
                        locale="en-US",
                        name="Example",
                        subtitle="Private chat",
                        privacyPolicyUrl="https://example.com/privacy",
                    )
                ]
            }
        if path == f"appStoreVersions/{VERSION_ID}/appStoreVersionLocalizations":
            return {
                "data": [
                    resource(
                        "appStoreVersionLocalizations",
                        LOCALIZATION_ID,
                        locale="en-US",
                        description="Description",
                        keywords="private,secure,messaging",
                        supportUrl="https://example.com/support",
                    )
                ]
            }
        if path == f"builds/{BUILD_ID}":
            return {
                "data": resource("builds", BUILD_ID, version="42"),
                "included": [
                    resource(
                        "buildBundles",
                        "bundle-1",
                        bundleId="com.example.app",
                        bundleType="APP",
                    )
                ],
            }
        if path == "buildBundles/bundle-1/buildBundleFileSizes":
            models = ["iPhone17,1"]
            if self.include_ipad:
                models.append("iPad16,6-A")
            return {
                "data": [
                    resource("buildBundleFileSizes", f"size-{index}", deviceModel=model)
                    for index, model in enumerate(models)
                ]
            }
        if path == f"appStoreVersionLocalizations/{LOCALIZATION_ID}/appScreenshotSets":
            sets = [
                resource(
                    "appScreenshotSets", "iphone-set", screenshotDisplayType="APP_IPHONE_65"
                )
            ]
            if self.include_ipad:
                sets.append(
                    resource(
                        "appScreenshotSets",
                        "ipad-set",
                        screenshotDisplayType="APP_IPAD_PRO_3GEN_129",
                    )
                )
            return {"data": sets}
        if path.startswith("appScreenshotSets/") and path.endswith("/appScreenshots"):
            set_id = path.split("/")[1]
            return {
                "data": [
                    resource(
                        "appScreenshots",
                        f"shot-{set_id}",
                        fileName=f"{set_id}.png",
                        assetDeliveryState={"state": "COMPLETE", "errors": []},
                    )
                ]
            }
        if path == "reviewSubmissions":
            return {
                "data": [
                    resource(
                        "reviewSubmissions",
                        DRAFT_ID,
                        state="READY_FOR_REVIEW",
                        platform="IOS",
                    )
                ]
            }
        if path == f"reviewSubmissions/{DRAFT_ID}/items":
            return {"data": []}
        if path.startswith("appScreenshots/"):
            return {
                "data": resource(
                    "appScreenshots",
                    path.split("/")[1],
                    assetDeliveryState={"state": "COMPLETE", "errors": []},
                )
            }
        raise AssertionError(f"Unexpected GET {path} {params}")

    def get_optional(self, path, params=None):
        if path == f"appStoreVersions/{VERSION_ID}/build":
            return {
                "data": resource(
                    "builds",
                    BUILD_ID,
                    version="42",
                    processingState="VALID",
                    expired=False,
                    uploadedDate="2026-07-14T00:00:00Z",
                )
            }
        raise AssertionError(f"Unexpected optional GET {path} {params}")

    def post(self, path, data):
        self.posts.append((path, data))
        if path == "appScreenshotSets":
            return {
                "data": resource(
                    "appScreenshotSets",
                    "new-set",
                    screenshotDisplayType=data["data"]["attributes"][
                        "screenshotDisplayType"
                    ],
                )
            }
        if path == "appScreenshots":
            return {
                "data": resource(
                    "appScreenshots",
                    "new-shot",
                    uploadOperations=[
                        {
                            "method": "PUT",
                            "url": "https://upload.example/signed",
                            "offset": 0,
                            "length": data["data"]["attributes"]["fileSize"],
                            "requestHeaders": [
                                {"name": "Content-Type", "value": "image/png"}
                            ],
                        }
                    ],
                )
            }
        if path == "reviewSubmissionItems":
            return {"data": resource("reviewSubmissionItems", "item-1", state="READY")}
        if path == "appInfoLocalizations":
            return {
                "data": resource(
                    "appInfoLocalizations",
                    "app-loc-new",
                    **data["data"]["attributes"],
                )
            }
        if path == "appStoreVersionLocalizations":
            return {
                "data": resource(
                    "appStoreVersionLocalizations",
                    "version-loc-new",
                    **data["data"]["attributes"],
                )
            }
        raise AssertionError(f"Unexpected POST {path}")

    def patch(self, path, data):
        self.patches.append((path, data))
        if path == "appScreenshots/new-shot":
            return {
                "data": resource(
                    "appScreenshots",
                    "new-shot",
                    assetDeliveryState={"state": "COMPLETE", "errors": []},
                )
            }
        if path == f"reviewSubmissions/{DRAFT_ID}":
            return {
                "data": resource(
                    "reviewSubmissions", DRAFT_ID, state="WAITING_FOR_REVIEW"
                )
            }
        return {"data": data.get("data")}

    def upload(self, method, url, headers, content):
        self.uploads.append((method, url, headers, content))


class SubmissionAuditTests(unittest.TestCase):
    def test_audit_identifies_missing_ipad_screenshot(self):
        report = SubmissionService(FakeClient()).audit(APP_ID, devices="universal")

        self.assertFalse(report["ready"])
        self.assertEqual(report["build"]["number"], "42")
        self.assertEqual(
            report["blockers"],
            ["Missing a completed screenshot for 13-inch iPad displays."],
        )

    def test_audit_passes_for_complete_universal_listing(self):
        report = SubmissionService(FakeClient(include_ipad=True)).audit(APP_ID)

        self.assertTrue(report["ready"])
        self.assertEqual(report["blockers"], [])
        self.assertEqual(report["build"]["deviceFamilies"], ["ipad", "iphone"])

    def test_auto_detection_does_not_require_ipad_for_iphone_only_build(self):
        report = SubmissionService(FakeClient()).audit(APP_ID)

        self.assertTrue(report["ready"])
        self.assertEqual(report["build"]["deviceFamilies"], ["iphone"])

    def test_registration_audit_compares_bundle_and_enabled_capabilities(self):
        report = SubmissionService(FakeClient()).registration_audit(
            APP_ID,
            "com.example.app",
            {
                "aps-environment": "production",
                "com.apple.developer.associated-domains": ["applinks:example.com"],
            },
        )

        self.assertFalse(report["ready"])
        self.assertEqual(report["missingCapabilities"], ["ASSOCIATED_DOMAINS"])
        self.assertIn("PUSH_NOTIFICATIONS", report["enabledCapabilities"])

    def test_registration_audit_detects_wrong_archive_target(self):
        report = SubmissionService(FakeClient()).registration_audit(
            APP_ID, "com.example.staging", {"aps-environment": "production"}
        )

        self.assertFalse(report["ready"])
        self.assertIn("does not match", report["blockers"][0])

    def test_registration_audit_detects_version_mismatch_and_reused_build(self):
        report = SubmissionService(FakeClient()).registration_audit(
            APP_ID,
            "com.example.app",
            {"aps-environment": "production"},
            archived_version="2.0",
            archived_build="42",
        )

        self.assertFalse(report["ready"])
        self.assertTrue(report["buildNumberAlreadyExists"])
        self.assertTrue(any("marketing version" in item for item in report["blockers"]))
        self.assertTrue(any("already exists" in item for item in report["blockers"]))

    def test_submit_refuses_to_mutate_when_preflight_fails(self):
        client = FakeClient()

        with self.assertRaisesRegex(SubmissionError, "13-inch iPad"):
            SubmissionService(client).submit(APP_ID, "IOS", None, "universal")

        self.assertEqual(client.posts, [])
        self.assertEqual(client.patches, [])

    def test_submit_adds_version_then_submits_after_preflight(self):
        client = FakeClient(include_ipad=True)

        result = SubmissionService(client).submit(APP_ID, "IOS", None, "universal")

        self.assertEqual(result["state"], "WAITING_FOR_REVIEW")
        self.assertEqual([call[0] for call in client.posts], ["reviewSubmissionItems"])
        self.assertEqual(
            [call[0] for call in client.patches], [f"reviewSubmissions/{DRAFT_ID}"]
        )


class ScreenshotUploadTests(unittest.TestCase):
    def test_upload_creates_missing_set_and_finalizes_asset(self):
        client = FakeClient()
        service = SubmissionService(client)
        with tempfile.TemporaryDirectory() as directory:
            screenshot = Path(directory) / "ipad.png"
            screenshot.write_bytes(b"png-bytes")

            result = service.upload_screenshot(
                APP_ID,
                screenshot,
                "APP_IPAD_PRO_3GEN_129",
                "en-US",
                "IOS",
                None,
                wait_seconds=0,
            )

        self.assertEqual(result["deliveryState"]["state"], "COMPLETE")
        self.assertEqual(
            [call[0] for call in client.posts], ["appScreenshotSets", "appScreenshots"]
        )
        self.assertEqual(client.uploads[0][3], b"png-bytes")
        finalized = client.patches[0][1]["data"]["attributes"]
        self.assertTrue(finalized["uploaded"])
        self.assertEqual(len(finalized["sourceFileChecksum"]), 32)


class LocalizationTests(unittest.TestCase):
    def test_manifest_combines_app_and_version_metadata_by_locale(self):
        manifest = SubmissionService(FakeClient()).localization_manifest(APP_ID)

        self.assertEqual(manifest["schemaVersion"], 1)
        self.assertEqual(manifest["localizations"]["en-US"]["appInfo"]["name"], "Example")
        self.assertEqual(
            manifest["localizations"]["en-US"]["version"]["description"],
            "Description",
        )

    def test_localization_audit_checks_both_metadata_scopes(self):
        report = SubmissionService(FakeClient()).localization_audit(APP_ID)

        self.assertTrue(report["ready"])
        self.assertEqual(report["issues"], [])

    def test_apply_updates_existing_locale_and_creates_new_locale(self):
        client = FakeClient()
        manifest = {
            "schemaVersion": 1,
            "localizations": {
                "en-US": {
                    "appInfo": {"name": "Example Chat"},
                    "version": {"promotionalText": "A better release"},
                },
                "de-DE": {
                    "appInfo": {
                        "name": "Beispiel",
                        "privacyPolicyUrl": "https://example.com/de/privacy",
                    },
                    "version": {
                        "description": "Beschreibung",
                        "keywords": "privat,sicher,nachrichten",
                        "supportUrl": "https://example.com/de/support",
                    },
                },
            },
        }

        result = SubmissionService(client).apply_localization_manifest(APP_ID, manifest)

        self.assertEqual(len(result["actions"]), 4)
        self.assertEqual(
            [path for path, _ in client.posts],
            ["appInfoLocalizations", "appStoreVersionLocalizations"],
        )
        self.assertIn("appInfoLocalizations/app-loc-en", [path for path, _ in client.patches])
        self.assertIn(
            f"appStoreVersionLocalizations/{LOCALIZATION_ID}",
            [path for path, _ in client.patches],
        )

    def test_apply_validates_all_locales_before_mutating(self):
        client = FakeClient()
        manifest = {
            "schemaVersion": 1,
            "localizations": {
                "en-US": {"appInfo": {"name": "Would otherwise update"}},
                "zz-ZZ": {"version": {"descripton": "misspelled field"}},
            },
        }

        with self.assertRaisesRegex(SubmissionError, "unknown fields: descripton"):
            SubmissionService(client).apply_localization_manifest(APP_ID, manifest)

        self.assertEqual(client.posts, [])
        self.assertEqual(client.patches, [])

    def test_character_and_utf8_byte_limits_are_distinct(self):
        sections = {
            "appInfo": {
                "name": "N" * 31,
                "privacyPolicyUrl": "https://example.com/privacy",
            },
            "version": {
                "description": "Description",
                "keywords": "é" * 51,
                "supportUrl": "https://example.com/support",
            },
        }

        validation = validate_localization("fr-FR", sections, "IOS")

        self.assertIn("maximum is 30", "\n".join(validation["errors"]))
        self.assertIn("uses 102 bytes; maximum is 100", "\n".join(validation["errors"]))

    def test_length_failure_prevents_all_api_mutations(self):
        client = FakeClient()
        manifest = {
            "schemaVersion": 1,
            "localizations": {
                "en-US": {"appInfo": {"subtitle": "S" * 31}},
            },
        }

        with self.assertRaisesRegex(SubmissionError, "maximum is 30"):
            SubmissionService(client).apply_localization_manifest(APP_ID, manifest)

        self.assertEqual(client.posts, [])
        self.assertEqual(client.patches, [])

    def test_whats_new_is_required_for_updates_but_not_first_release(self):
        sections = {
            "appInfo": {
                "name": "Example",
                "privacyPolicyUrl": "https://example.com/privacy",
            },
            "version": {
                "description": "Description",
                "keywords": "private,secure,messaging",
                "supportUrl": "https://example.com/support",
            },
        }

        first = validate_localization("en-US", sections, "IOS", is_first_version=True)
        update = validate_localization("en-US", sections, "IOS", is_first_version=False)

        self.assertEqual(first["errors"], [])
        self.assertIn("version.whatsNew is required", "\n".join(update["errors"]))


class PlatformPolicyTests(unittest.TestCase):
    def test_non_ios_platforms_map_to_their_storefront_asset_family(self):
        service = SubmissionService(FakeClient())

        self.assertEqual(service._device_families(BUILD_ID, "MAC_OS"), ["mac"])
        self.assertEqual(service._device_families(BUILD_ID, "TV_OS"), ["tvos"])
        self.assertEqual(service._device_families(BUILD_ID, "VISION_OS"), ["visionos"])


class SubmissionIssueTests(unittest.TestCase):
    def test_issue_report_groups_active_and_historical_diagnostics(self):
        report = SubmissionService(FakeClient()).issue_report(APP_ID)

        self.assertEqual([upload["build"] for upload in report["uploads"]], ["42", "41"])
        issues = {issue["code"]: issue for issue in report["groupedIssues"]}
        self.assertEqual(issues["90683"]["status"], "active_on_latest_processed")
        self.assertEqual(issues["90917"]["status"], "absent_from_latest_processed")
        self.assertEqual(
            issues["90917"]["guidance"]["category"], "entitlements"
        )

    def test_privacy_guidance_extracts_the_missing_plist_key(self):
        guidance = diagnostic_guidance(
            "90683",
            "Missing purpose string for NSSpeechRecognitionUsageDescription key.",
        )

        self.assertIn("NSSpeechRecognitionUsageDescription", guidance["summary"])

    def test_apple_silicon_mac_guidance_handles_email_only_itms_code(self):
        guidance = diagnostic_guidance("ITMS-90863", "")

        self.assertEqual(guidance["category"], "apple_silicon_mac_compatibility")
        self.assertIn("Apple-silicon Mac", guidance["summary"])

    def test_explain_code_does_not_require_app_store_credentials(self):
        result = CliRunner().invoke(
            cli, ["submission", "explain-code", "ITMS-90863"]
        )

        self.assertEqual(result.exit_code, 0)
        self.assertIn("PushToTalk.framework", result.output)

    def test_grouping_deduplicates_repeated_diagnostic_across_builds(self):
        diagnostic = {
            "severity": "warning",
            "code": "90917",
            "description": "Missing push-to-talk entitlement.",
        }
        grouped = group_upload_diagnostics(
            [
                {"build": "2", "diagnostics": [diagnostic]},
                {"build": "1", "diagnostics": [diagnostic]},
            ]
        )

        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]["builds"], ["2", "1"])
        self.assertEqual(grouped[0]["status"], "active_on_latest_processed")

    def test_pending_upload_does_not_hide_latest_processed_warning(self):
        grouped = group_upload_diagnostics(
            [
                {"build": "3", "state": "AWAITING_UPLOAD", "diagnostics": []},
                {
                    "build": "2",
                    "state": "COMPLETE",
                    "diagnostics": [
                        {
                            "severity": "warning",
                            "code": "90683",
                            "description": "Missing purpose string.",
                        }
                    ],
                },
            ]
        )

        self.assertEqual(grouped[0]["status"], "active_on_latest_processed")


class SubmissionCliSafetyTests(unittest.TestCase):
    def test_audit_exits_nonzero_when_blocked(self):
        report = {
            "ready": False,
            "app": {"name": "Example", "bundleId": "com.example.app"},
            "version": {
                "versionString": "1.0",
                "platform": "IOS",
                "state": "PREPARE_FOR_SUBMISSION",
            },
            "build": None,
            "localization": None,
            "screenshots": [],
            "reviewSubmission": None,
            "blockers": ["No build is attached."],
            "warnings": [],
            "note": "Server validation remains authoritative.",
        }
        service = MockAuditService(report)
        with patch("appstore_cli.cli._submission_service", return_value=service):
            result = CliRunner().invoke(cli, ["submission", "audit", APP_ID])

        self.assertEqual(result.exit_code, 1)
        self.assertIn("BLOCKED", result.output)
        self.assertIn("No build is attached.", result.output)

    def test_submit_requires_explicit_confirmation_before_creating_client(self):
        result = CliRunner().invoke(cli, ["submission", "submit", APP_ID])

        self.assertEqual(result.exit_code, 2)
        self.assertIn("Pass --confirm", result.output)

    def test_upload_requires_explicit_confirmation_before_reading_file(self):
        result = CliRunner().invoke(
            cli,
            [
                "submission",
                "upload-screenshot",
                APP_ID,
                "missing.png",
                "--display-type",
                "APP_IPAD_PRO_3GEN_129",
            ],
        )

        self.assertEqual(result.exit_code, 2)
        self.assertIn("Pass --confirm", result.output)


class MockAuditService:
    def __init__(self, report):
        self.report = report

    def audit(self, *args, **kwargs):
        return self.report


if __name__ == "__main__":
    unittest.main()
