import plistlib
import tempfile
import unittest
import zipfile
from pathlib import Path

from click.testing import CliRunner

from appstore_cli.cli import cli
from appstore_cli.preflight import PreflightError, _profile_issues, inspect_artifact


def make_app(root: Path, *, info=None, binary=b"", entitlements=None) -> tuple[Path, object]:
    app = root / "Example.app"
    app.mkdir()
    values = {
        "CFBundleDisplayName": "Example",
        "CFBundleIdentifier": "com.example.app",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "42",
        "CFBundleExecutable": "Example",
        "UIDeviceFamily": [1],
    }
    values.update(info or {})
    with (app / "Info.plist").open("wb") as handle:
        plistlib.dump(values, handle)
    (app / "Example").write_bytes(b"\xcf\xfa\xed\xfe" + binary)

    def reader(_bundle):
        return entitlements or {}, None

    return app, reader


class ArtifactPreflightTests(unittest.TestCase):
    def test_push_to_talk_mode_without_entitlement_catches_90917(self):
        with tempfile.TemporaryDirectory() as temp:
            app, reader = make_app(
                Path(temp), info={"UIBackgroundModes": ["audio", "push-to-talk"]}
            )
            report = inspect_artifact(app, entitlement_reader=reader)

        self.assertFalse(report["ready"])
        self.assertIn("ITMS-90917", [issue["code"] for issue in report["issues"]])

    def test_push_to_talk_symbols_catch_90863_for_mac_distribution(self):
        with tempfile.TemporaryDirectory() as temp:
            app, reader = make_app(
                Path(temp), binary=b"/PushToTalk.framework/PTChannelManager"
            )
            designed = inspect_artifact(
                app, mac_availability="designed", entitlement_reader=reader
            )
            disabled = inspect_artifact(
                app, mac_availability="disabled", entitlement_reader=reader
            )

        designed_issue = next(i for i in designed["issues"] if i["code"] == "ITMS-90863")
        disabled_issue = next(i for i in disabled["issues"] if i["code"] == "ITMS-90863")
        self.assertEqual(designed_issue["severity"], "error")
        self.assertEqual(disabled_issue["severity"], "warning")
        self.assertTrue(disabled["ready"])

    def test_speech_reference_requires_purpose_string(self):
        with tempfile.TemporaryDirectory() as temp:
            app, reader = make_app(Path(temp), binary=b"_OBJC_CLASS_$_SFSpeechRecognizer")
            report = inspect_artifact(app, entitlement_reader=reader)

        issue = next(i for i in report["issues"] if i["code"] == "ITMS-90683")
        self.assertIn("NSSpeechRecognitionUsageDescription", issue["message"])

    def test_present_purpose_strings_and_entitlement_pass(self):
        with tempfile.TemporaryDirectory() as temp:
            app, reader = make_app(
                Path(temp),
                info={
                    "UIBackgroundModes": ["push-to-talk"],
                    "NSSpeechRecognitionUsageDescription": "Transcribe voice messages.",
                },
                binary=b"SFSpeechRecognizer",
                entitlements={"com.apple.developer.push-to-talk": True},
            )
            report = inspect_artifact(
                app, mac_availability="disabled", entitlement_reader=reader
            )

        self.assertTrue(report["ready"])
        self.assertEqual(report["summary"]["errors"], 0)

    def test_device_families_expose_screenshot_requirements(self):
        with tempfile.TemporaryDirectory() as temp:
            app, reader = make_app(Path(temp), info={"UIDeviceFamily": [1, 2]})
            report = inspect_artifact(app, entitlement_reader=reader)

        self.assertEqual(report["app"]["deviceFamilies"], ["iphone", "ipad"])
        self.assertEqual(
            report["app"]["requiredScreenshotFamilies"], ["iphone", "ipad"]
        )

    def test_signed_entitlements_are_checked_against_profile_allowlist(self):
        profile = {
            "Entitlements": {
                "application-identifier": "TEAM.*",
                "aps-environment": "production",
            }
        }
        issues, warnings = _profile_issues(
            profile,
            None,
            "com.example.app",
            {
                "application-identifier": "TEAM.com.example.app",
                "aps-environment": "development",
                "com.apple.developer.associated-domains": ["applinks:example.com"],
            },
        )

        self.assertFalse(warnings)
        issue = next(
            item for item in issues
            if item["code"] == "PREFLIGHT-ENTITLEMENT-NOT-AUTHORIZED"
        )
        self.assertEqual(
            issue["evidence"],
            ["aps-environment", "com.apple.developer.associated-domains"],
        )

    def test_missing_required_distribution_profile_is_blocking(self):
        issues, warnings = _profile_issues(
            None,
            "No embedded.mobileprovision was found",
            "com.example.app",
            {},
            require_profile=True,
        )

        self.assertFalse(warnings)
        self.assertEqual(issues[0]["code"], "PREFLIGHT-MISSING-PROFILE")

    def test_required_reason_api_must_be_declared_in_privacy_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            app, reader = make_app(Path(temp), binary=b"_OBJC_CLASS_$_NSUserDefaults")
            report = inspect_artifact(app, entitlement_reader=reader)

        self.assertIn(
            "PREFLIGHT-REQUIRED-REASON-API",
            [issue["code"] for issue in report["issues"]],
        )

    def test_valid_required_reason_manifest_satisfies_binary_check(self):
        with tempfile.TemporaryDirectory() as temp:
            app, reader = make_app(Path(temp), binary=b"_OBJC_CLASS_$_NSUserDefaults")
            with (app / "PrivacyInfo.xcprivacy").open("wb") as handle:
                plistlib.dump(
                    {
                        "NSPrivacyAccessedAPITypes": [
                            {
                                "NSPrivacyAccessedAPIType": "NSPrivacyAccessedAPICategoryUserDefaults",
                                "NSPrivacyAccessedAPITypeReasons": ["CA92.1"],
                            }
                        ]
                    },
                    handle,
                )
            report = inspect_artifact(app, entitlement_reader=reader)

        self.assertNotIn(
            "PREFLIGHT-REQUIRED-REASON-API",
            [issue["code"] for issue in report["issues"]],
        )

    def test_invalid_privacy_manifest_schema_is_blocked(self):
        with tempfile.TemporaryDirectory() as temp:
            app, reader = make_app(Path(temp))
            with (app / "PrivacyInfo.xcprivacy").open("wb") as handle:
                plistlib.dump({"UnexpectedKey": True}, handle)
            report = inspect_artifact(app, entitlement_reader=reader)

        self.assertIn(
            "PREFLIGHT-PRIVACY-MANIFEST",
            [issue["code"] for issue in report["issues"]],
        )

    def test_extension_identity_and_versions_must_match_container(self):
        with tempfile.TemporaryDirectory() as temp:
            app, reader = make_app(Path(temp))
            extension = app / "PlugIns" / "Share.appex"
            extension.mkdir(parents=True)
            with (extension / "Info.plist").open("wb") as handle:
                plistlib.dump(
                    {
                        "CFBundleIdentifier": "com.other.share",
                        "CFBundleVersion": "7",
                        "CFBundleShortVersionString": "2.0",
                        "NSExtension": {
                            "NSExtensionPointIdentifier": "com.apple.share-services"
                        },
                    },
                    handle,
                )
            report = inspect_artifact(app, entitlement_reader=reader)

        codes = [issue["code"] for issue in report["issues"]]
        self.assertIn("PREFLIGHT-EXTENSION-ID", codes)
        self.assertEqual(codes.count("PREFLIGHT-EXTENSION-VERSION"), 2)

    def test_ipa_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            ipa = Path(temp) / "unsafe.ipa"
            with zipfile.ZipFile(ipa, "w") as archive:
                archive.writestr("../../outside", "bad")
            with self.assertRaises(PreflightError):
                inspect_artifact(ipa)

    def test_cli_exits_nonzero_for_archive_finding(self):
        with tempfile.TemporaryDirectory() as temp:
            app, _reader = make_app(
                Path(temp), info={"UIBackgroundModes": ["push-to-talk"]}
            )
            result = CliRunner().invoke(
                cli, ["submission", "preflight", str(app), "--mac-availability", "disabled"]
            )

        self.assertEqual(result.exit_code, 1)
        self.assertIn("ITMS-90917", result.output)


if __name__ == "__main__":
    unittest.main()
