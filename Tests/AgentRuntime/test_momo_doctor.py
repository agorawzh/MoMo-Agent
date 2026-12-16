import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest


DOCTOR_PATH = Path(__file__).resolve().parents[1] / "Support" / "momo-doctor.py"
SPEC = importlib.util.spec_from_file_location("momo_doctor", DOCTOR_PATH)
assert SPEC and SPEC.loader
momo_doctor = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = momo_doctor
SPEC.loader.exec_module(momo_doctor)


class MoMoDoctorTests(unittest.TestCase):
    def _make_db(self, data_dir: Path, *, stale_job: bool) -> None:
        db_path = data_dir / "context" / "context.sqlite"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE sources(id TEXT PRIMARY KEY, revision TEXT, deleted INTEGER);
            CREATE TABLE jobs(id TEXT PRIMARY KEY, source_id TEXT, source_revision TEXT, state TEXT, first_attempt REAL);
            """
        )
        conn.execute("INSERT INTO sources VALUES('lib/s1', '1:2:abc:0', 0)")
        rev = "1:1:old:0" if stale_job else "1:2:abc:0"
        conn.execute("INSERT INTO jobs VALUES('j1', 'lib/s1', ?, 'pending', NULL)", (rev,))
        conn.commit()
        conn.close()

    def test_detects_stale_unadmitted_job_and_healthy_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_db(root, stale_job=True)
            res = momo_doctor.check_sqlite_jobs(root)
            self.assertEqual(res.status, "FAIL")
            self.assertEqual(res.details["stale_unadmitted_jobs"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_db(root, stale_job=False)
            res = momo_doctor.check_sqlite_jobs(root)
            self.assertEqual(res.status, "PASS")
            self.assertEqual(res.details["stale_unadmitted_jobs"], 0)

    def test_detects_conflict_loop_in_runtime_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "runtime" / "desktop-momo_agent.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text("\n".join(["ERROR daily_review: Conflict stale revision"] * 6), encoding="utf-8")
            res = momo_doctor.check_runtime_log(root)
            self.assertEqual(res.status, "FAIL")
            self.assertEqual(res.details["conflict_or_dispatch_errors"], 6)

    def test_ignores_pre_restart_errors_before_startup_banner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "runtime" / "desktop-momo_agent.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(
                "\n".join(
                    ["ERROR daily_review: Conflict stale revision"] * 10
                    + ['{"application": "MoMoAgent", "engine": "superagent"}']
                    + ["INFO daemon ready"]
                ),
                encoding="utf-8",
            )
            res = momo_doctor.check_runtime_log(root)
            self.assertEqual(res.status, "PASS")
            self.assertEqual(res.details["scope"], "current_session")

    def test_detects_idle_polling_storm_in_phone_link_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "access" / "phone-link.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            t0 = 1_796_290_000.0
            lines = []
            # 24 requests over 3 minutes = 8 req/min (>6 req/min threshold)
            for i in range(24):
                ts = t0 + i * 7.5
                aid = f"00000000-0000-0000-0000-{i:012d}"
                lines.append(f"{ts:.3f} {aid} received /context/v1/memories")
                lines.append(f"{ts + 0.05:.3f} {aid} response 200")
            log.write_text("\n".join(lines) + "\n", encoding="utf-8")
            res = momo_doctor.check_phone_link_log(root, window_minutes=30)
            self.assertEqual(res.status, "WARN")
            self.assertTrue(res.details["polling_storms"])

    def test_detects_crushed_desktop_webrtc_and_never_leaks_ip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nt = root / "tailscale" / "network-timing.json"
            nt.parent.mkdir(parents=True, exist_ok=True)
            now = time.time()
            payload = {
                "requests": [
                    {
                        "at": now - 6.0,
                        "category": "desktop-video",
                        "event": "sending",
                        "statistics": {
                            "outbound-rtp.frameWidth": "360",
                            "outbound-rtp.frameHeight": "640",
                            "outbound-rtp.bytesSent": "100000",
                            "outbound-rtp.framesPerSecond": "30",
                            "codec.mimeType": "video/H264",
                            "pair.remoteIP": "203.0.113.42",
                            "pair.rttMs": "120",
                        },
                    },
                    {
                        "at": now - 1.0,
                        "category": "desktop-video",
                        "event": "sending",
                        "statistics": {
                            "outbound-rtp.frameWidth": "360",
                            "outbound-rtp.frameHeight": "640",
                            "outbound-rtp.bytesSent": "132000",
                            "outbound-rtp.framesPerSecond": "30",
                            "codec.mimeType": "video/H264",
                            "pair.remoteIP": "203.0.113.42",
                            "pair.rttMs": "120",
                        },
                    },
                ]
            }
            nt.write_text(json.dumps(payload), encoding="utf-8")
            res = momo_doctor.check_desktop_webrtc(root, daemon_started_at=now - 60.0)
            self.assertEqual(res.status, "FAIL")
            serialized = json.dumps({"summary": res.summary, "details": res.details})
            self.assertNotIn("203.0.113.42", serialized)

    def test_distinguishes_receive_body_client_drops_from_mac_upstream_5xx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "access" / "phone-link.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            t0 = 1_797_265_000.0
            lines = []
            # 3 new-format 408 receive-body drops + 2 legacy 503 receive-body drops = 5 client_body_drops, 0 Mac 5xx
            for i in range(5):
                ts = t0 + i * 10.0
                aid = f"00000000-0000-0000-0000-{i:012d}"
                route = "/momo/v1/conversation/messages" if i < 3 else "/context/v1/audio/chunks"
                code = 408 if i < 3 else 503
                lines.append(f"{ts:.3f} {aid} received {route}")
                lines.append(f"{ts + 3.0:.3f} {aid} upload-failure receive-body ConnectionResetError")
                lines.append(f"{ts + 3.001:.3f} {aid} response {code}")
            log.write_text("\n".join(lines) + "\n", encoding="utf-8")
            res = momo_doctor.check_phone_link_log(root, window_minutes=30)
            self.assertEqual(res.status, "WARN")
            self.assertEqual(res.details["total_5xx"], 0)
            self.assertEqual(res.details["total_client_body_drops"], 5)

    def test_mac_app_process_health_detects_memory_leak_and_cpu_livelock(self) -> None:
        # Healthy app does not incur second sample / sleep.
        sleeps: list[float] = []
        healthy = momo_doctor.check_mac_app_process_health(
            sample_fn=lambda: [{"pid": 1001, "cpu_pct": 2.4, "rss_mib": 145.0}],
            sleep_fn=sleeps.append,
            sample_interval=1.0,
            platform_name="darwin",
        )
        self.assertEqual(healthy.status, "PASS")
        self.assertEqual(sleeps, [])

        # Transient single-sample CPU burst drops back down -> stays PASS.
        burst_samples = iter([
            [{"pid": 1001, "cpu_pct": 98.0, "rss_mib": 210.0}],
            [{"pid": 1001, "cpu_pct": 4.0, "rss_mib": 212.0}],
        ])
        sleeps.clear()
        burst = momo_doctor.check_mac_app_process_health(
            sample_fn=lambda: next(burst_samples),
            sleep_fn=sleeps.append,
            sample_interval=1.0,
            platform_name="darwin",
        )
        self.assertEqual(burst.status, "PASS")
        self.assertEqual(sleeps, [1.0])

        # Sustained 100%+ CPU livelock across both samples -> FAIL.
        spin_samples = iter([
            [{"pid": 1001, "cpu_pct": 101.5, "rss_mib": 420.0}],
            [{"pid": 1001, "cpu_pct": 100.2, "rss_mib": 680.0}],
        ])
        spin = momo_doctor.check_mac_app_process_health(
            sample_fn=lambda: next(spin_samples),
            sleep_fn=lambda _: None,
            sample_interval=1.0,
            platform_name="darwin",
        )
        self.assertEqual(spin.status, "FAIL")
        self.assertGreaterEqual(spin.details["sustained_cpu_pct"], 95.0)

        # Elevated RSS (2 GiB) -> WARN; runaway leak (3.5 GiB) -> FAIL.
        warn_mem = momo_doctor.check_mac_app_process_health(
            sample_fn=lambda: [{"pid": 1001, "cpu_pct": 1.0, "rss_mib": 2048.0}],
            sleep_fn=lambda _: None,
            platform_name="darwin",
        )
        self.assertEqual(warn_mem.status, "WARN")
        fail_mem = momo_doctor.check_mac_app_process_health(
            sample_fn=lambda: [{"pid": 1001, "cpu_pct": 1.0, "rss_mib": 3600.0}],
            sleep_fn=lambda _: None,
            platform_name="darwin",
        )
        self.assertEqual(fail_mem.status, "FAIL")

        # Non-macOS or not running -> SKIP.
        self.assertEqual(
            momo_doctor.check_mac_app_process_health(
                sample_fn=lambda: [],
                platform_name="darwin",
            ).status,
            "SKIP",
        )
        self.assertEqual(
            momo_doctor.check_mac_app_process_health(
                sample_fn=lambda: [{"pid": 1001, "cpu_pct": 100.0, "rss_mib": 5000.0}],
                platform_name="linux",
            ).status,
            "SKIP",
        )


if __name__ == "__main__":
    unittest.main()
