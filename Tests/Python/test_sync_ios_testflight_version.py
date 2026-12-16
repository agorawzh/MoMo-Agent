import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = ROOT / "Scripts" / "sync-ios-testflight-version.py"


def load_sync_module():
    spec = importlib.util.spec_from_file_location("sync_ios_testflight_version", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sync_mod = load_sync_module()


def make_build_fixture(
    *,
    build_id: str,
    version: str,
    build_num: str,
    external_state: str,
    processing_state: str = "VALID",
    expired: bool = False,
    platform: str = "IOS",
    notes_zh: str | None = None,
    notes_en: str | None = None,
    uploaded_date: str = "2026-12-14T08:00:00Z",
):
    pre_id = f"pre-{build_id}"
    detail_id = f"detail-{build_id}"
    loc_refs = []
    included = [
        {
            "type": "preReleaseVersions",
            "id": pre_id,
            "attributes": {"version": version, "platform": platform},
        },
        {
            "type": "buildBetaDetails",
            "id": detail_id,
            "attributes": {"externalBuildState": external_state},
        },
    ]
    if notes_zh is not None:
        loc_id = f"loc-zh-{build_id}"
        loc_refs.append({"type": "betaBuildLocalizations", "id": loc_id})
        included.append(
            {
                "type": "betaBuildLocalizations",
                "id": loc_id,
                "attributes": {"locale": "zh-Hans", "whatsNew": notes_zh},
            }
        )
    if notes_en is not None:
        loc_id = f"loc-en-{build_id}"
        loc_refs.append({"type": "betaBuildLocalizations", "id": loc_id})
        included.append(
            {
                "type": "betaBuildLocalizations",
                "id": loc_id,
                "attributes": {"locale": "en-US", "whatsNew": notes_en},
            }
        )

    build_obj = {
        "type": "builds",
        "id": build_id,
        "attributes": {
            "version": build_num,
            "processingState": processing_state,
            "expired": expired,
            "uploadedDate": uploaded_date,
        },
        "relationships": {
            "preReleaseVersion": {"data": {"type": "preReleaseVersions", "id": pre_id}},
            "buildBetaDetail": {"data": {"type": "buildBetaDetails", "id": detail_id}},
            "betaBuildLocalizations": {"data": loc_refs},
        },
    }
    return build_obj, included


class SyncIosTestFlightVersionTests(unittest.TestCase):
    def test_ignores_unapproved_and_expired_builds_and_selects_highest_approved(self):
        b_review, inc_review = make_build_fixture(
            build_id="b-review",
            version="0.8.41",
            build_num="168",
            external_state="WAITING_FOR_BETA_REVIEW",
            notes_zh="尚未过审",
        )
        b_expired, inc_expired = make_build_fixture(
            build_id="b-expired",
            version="0.8.42",
            build_num="169",
            external_state="IN_BETA_TESTING",
            expired=True,
        )
        b_old, inc_old = make_build_fixture(
            build_id="b-old",
            version="0.8.39",
            build_num="165",
            external_state="IN_BETA_TESTING",
            notes_zh="旧版说明",
        )
        b_approved, inc_approved = make_build_fixture(
            build_id="b-approved",
            version="0.8.40",
            build_num="166",
            external_state="BETA_APPROVED",
            notes_zh="新版中文说明",
            notes_en="New English notes",
            uploaded_date="2026-12-14T09:15:00Z",
        )
        b_same_ver_higher_build, inc_higher = make_build_fixture(
            build_id="b-higher",
            version="0.8.40",
            build_num="167",
            external_state="IN_BETA_TESTING",
            notes_zh="167 构建修复",
            notes_en="Build 167 hotfix",
            uploaded_date="2026-12-14T10:00:00Z",
        )

        payload = {
            "data": [b_review, b_expired, b_old, b_approved, b_same_ver_higher_build],
            "included": inc_review + inc_expired + inc_old + inc_approved + inc_higher,
        }

        selected = sync_mod.select_latest_approved_build(payload)
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected.version, "0.8.40")
        self.assertEqual(selected.build, 167)
        self.assertEqual(selected.external_state, "IN_BETA_TESTING")
        self.assertEqual(selected.notes_zh, "167 构建修复")
        self.assertEqual(selected.notes_en, "Build 167 hotfix")

    def test_returns_none_when_only_in_review_or_rejected_builds_exist(self):
        b1, inc1 = make_build_fixture(
            build_id="b1", version="0.8.40", build_num="166", external_state="IN_BETA_REVIEW"
        )
        b2, inc2 = make_build_fixture(
            build_id="b2", version="0.8.40", build_num="165", external_state="BETA_REJECTED"
        )
        selected = sync_mod.select_latest_approved_build({"data": [b1, b2], "included": inc1 + inc2})
        self.assertIsNone(selected)

    def test_should_dispatch_update_handles_newer_same_and_downgrade(self):
        candidate = sync_mod.ApprovedTestFlightBuild(
            build_id="b166",
            version="0.8.40",
            build=166,
            external_state="IN_BETA_TESTING",
            published_at="2026-12-14T09:00:00Z",
            notes_zh="更新内容",
            notes_en="Release notes",
        )

        # Older live manifest -> dispatch
        live_old = {
            "schemaVersion": 1,
            "ios": {
                "channel": "testflight",
                "latestVersion": "0.8.39",
                "latestBuild": 165,
                "url": sync_mod.DEFAULT_TESTFLIGHT_URL,
                "notes": {"zh-Hans": "旧内容", "en": "Old"},
            },
        }
        should, _ = sync_mod.should_dispatch_update(candidate, live_old)
        self.assertTrue(should)

        # Identical live manifest -> skip
        live_same = {
            "schemaVersion": 1,
            "ios": {
                "channel": "testflight",
                "latestVersion": "0.8.40",
                "latestBuild": 166,
                "url": sync_mod.DEFAULT_TESTFLIGHT_URL,
                "notes": {"zh-Hans": "更新内容", "en": "Release notes"},
            },
        }
        should, _ = sync_mod.should_dispatch_update(candidate, live_same)
        self.assertFalse(should)

        # Newer live manifest -> refuse downgrade unless forced
        live_newer = {
            "schemaVersion": 1,
            "ios": {
                "channel": "testflight",
                "latestVersion": "0.8.41",
                "latestBuild": 168,
                "url": sync_mod.DEFAULT_TESTFLIGHT_URL,
                "notes": {},
            },
        }
        should, _ = sync_mod.should_dispatch_update(candidate, live_newer)
        self.assertFalse(should)
        should_forced, _ = sync_mod.should_dispatch_update(candidate, live_newer, force=True)
        self.assertTrue(should_forced)


if __name__ == "__main__":
    unittest.main()
