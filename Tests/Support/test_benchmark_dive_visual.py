"""Offline contract checks for benchmark-dive-visual.py."""
from contextlib import redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
import json
import unittest


PATH = Path(__file__).with_name("benchmark-dive-visual.py")
SPEC = spec_from_file_location("benchmark_dive_visual", PATH)
BENCH = module_from_spec(SPEC)
SPEC.loader.exec_module(BENCH)


class BenchmarkVisualTests(unittest.TestCase):
    class Response:
        def __init__(self, text):
            self.text = text

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return self.text.encode()

    class HTTP:
        def __init__(self, text):
            self.text = text

        def open(self, *_args, **_kwargs):
            return BenchmarkVisualTests.Response(self.text)

    def test_case_matrix_has_paired_single_dual_and_control_variants(self):
        cases = BENCH._cases()
        self.assertEqual(len(cases), 10)
        self.assertEqual({case["name"] for case in cases} & {"single_cold", "single_warm",
                                                             "dual_default", "dual_prefix"},
                         {"single_cold", "single_warm", "dual_default", "dual_prefix"})
        self.assertEqual(len([case for case in cases if case.get("controls")]), 6)

    def test_synthetic_event_is_same_frame_shape_as_freefall(self):
        jpeg, event = BENCH._frame(16)
        self.assertTrue(jpeg)
        self.assertEqual(event["frame"], event["ax"]["table"])
        self.assertEqual(event["ax"]["frame"], [1000, 1000])
        self.assertEqual(len(event["ax"]["elements"]), 16)
        self.assertEqual(event["ax"]["fields_complete"], True)
        prefix = BENCH._ax_prefix(event)
        self.assertIn("当前控件几何信息", prefix)
        self.assertNotIn("synthetic value", prefix)
        self.assertNotEqual(BENCH._jpeg(0), BENCH._jpeg(1))

    def test_system_uses_full_swift_prompt_and_command_reference(self):
        self.assertIn("Each screenshot shows one display", BENCH.SYSTEM)
        self.assertIn("open APP", BENCH.SYSTEM)
        self.assertIn("done TEXT", BENCH.SYSTEM)
        self.assertNotIn(r"\(CommandParser.reference)", BENCH.SYSTEM)

    def test_pair_warms_only_the_old_frame_and_controls_defer_labels(self):
        cases = {row["name"]: row for row in BENCH._cases()}
        warm, formal = BENCH._requests(cases["dual_prefix"], 17)
        old, wait = warm[-1]["content"]
        ref, reminder, live, task = formal[-1]["content"]
        self.assertEqual(warm[0], formal[0])
        self.assertEqual(old["uuid"], ref["uuid"])
        self.assertEqual(ref["image_url"]["url"], "")
        self.assertTrue(old["image_url"]["url"].endswith(BENCH._jpeg(18)))
        self.assertTrue(live["image_url"]["url"].endswith(BENCH._jpeg(17)))
        self.assertNotEqual(old["uuid"], live["uuid"])
        self.assertIn("图 2 是当前画面", reminder["text"])
        self.assertIn("仅以第二张图判断", task["text"])
        self.assertNotIn(BENCH.TASK, wait["text"])
        self.assertIn(BENCH.TASK, task["text"])
        warm, formal = BENCH._requests(cases["ax64_prefix"], 17)
        self.assertNotIn("Item", warm[-1]["content"][-1]["text"])
        self.assertIn("Item", formal[-1]["content"][-1]["text"])

    def test_contaminated_measurement_excludes_both_sides(self):
        rows = [dict(case="a", pair="single", round=1, formal_ms=150),
                dict(case="b", pair="single", round=1, excluded="queue_busy")]
        for item in BENCH._aggregate(rows):
            self.assertEqual(item["rounds"], 0)
            self.assertEqual(item["excluded_rounds"], 1)
            self.assertNotIn("formal_ms", item)
        self.assertFalse(BENCH._parse_tool_response(None)["correct"])

    def test_dry_case_does_not_make_network_request_or_emit_content(self):
        args = SimpleNamespace(live=False, metrics_url=BENCH.METRICS_URL, timeout=1, max_tokens=8)
        row = BENCH._run_case({"name": "single_cold", "pair": "single", "warm": False}, 1, 1, args)
        self.assertTrue(row["simulated"])
        self.assertIsNone(row["formal_ms"])
        self.assertIsNone(row["usage"])
        encoded = json.dumps(row, ensure_ascii=False)
        self.assertNotIn("synthetic value", encoded)
        self.assertNotIn("commands", encoded)

    def test_parser_accepts_only_done_tool_call(self):
        response = {"message": {"tool_calls": [{"function": {"name": "computer", "arguments": json.dumps({"commands": "done 已核实"})}}]}}
        parsed = BENCH._parse_tool_response(response)
        self.assertEqual(parsed["tool_call"], True)
        self.assertEqual(parsed["arguments_valid"], True)
        self.assertEqual(parsed["done_only"], True)
        response["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps({"commands": "click 1,2"})
        self.assertFalse(BENCH._parse_tool_response(response)["done_only"])

    def test_live_url_is_strictly_local(self):
        self.assertTrue(BENCH._valid_live_url(BENCH.ENDPOINT))
        self.assertFalse(BENCH._valid_live_url("https://example.com/v1/chat/completions"))
        self.assertFalse(BENCH._valid_live_url("http://127.0.0.1:18000/v1/chat/completions"))
        self.assertTrue(BENCH._valid_live_url(BENCH.METRICS_URL, metrics=True))
        self.assertTrue(BENCH._queue_busy({"queue": {"running": 1, "waiting": 0}}))
        self.assertFalse(BENCH._queue_busy({"queue": {"running": 0, "waiting": 0}}))

    def test_metrics_use_exact_totals_and_single_request_histogram_delta(self):
        before_text = """# HELP test\nvllm:prefix_cache_hits_total{a=\"1\"} 2\nvllm:prefix_cache_hits_created 99\nvllm:prefix_cache_queries_total 4\nvllm:request_queue_time_seconds_sum 1.0\nvllm:request_queue_time_seconds_count 3\nvllm:request_prefill_time_seconds_count 1\nvllm:num_requests_running 0\nvllm:num_requests_waiting 0\n"""
        after_text = """vllm:prefix_cache_hits_total{a=\"1\"} 5\nvllm:prefix_cache_queries_total 8\nvllm:request_queue_time_seconds_sum 1.02\nvllm:request_queue_time_seconds_count 4\nvllm:request_prefill_time_seconds_count 2\nvllm:num_requests_running 0\nvllm:num_requests_waiting 0\n"""
        original = BENCH.HTTP
        try:
            BENCH.HTTP = self.HTTP(before_text)
            before = BENCH._metrics(BENCH.METRICS_URL, 1)
            BENCH.HTTP = self.HTTP(after_text)
            after = BENCH._metrics(BENCH.METRICS_URL, 1)
        finally:
            BENCH.HTTP = original
        self.assertEqual(before["prefix_cache_hits"], 2)
        self.assertEqual(after["prefix_cache_hits"], 5)
        delta = BENCH._delta(before, after)
        self.assertEqual((delta["prefix_cache_hits"], delta["prefix_cache_queries"]), (3, 4))
        self.assertEqual((delta["queue_time_count"], delta["prefill_time_count"]), (1, 1))
        self.assertEqual(delta["queue_wait_ms"], 20.0)

    def test_offline_main_returns_parseable_json(self):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(BENCH.main(["--rounds", "1"]), 0)
        result = json.loads(output.getvalue())
        self.assertTrue(result["dry_run"])
        self.assertEqual(len(result["rows"]), 10)
        self.assertEqual(len(result["summary"]), 10)

    def test_transition_scoring_rejects_the_old_target_and_old_state(self):
        old, old_box, old_code = BENCH._board(24, "click", True)
        new, box, code = BENCH._board(24, "click", False)
        self.assertNotEqual(old, new)
        def click(rect):
            return f"click {round((rect[0]+rect[2])/2.88)},{round((rect[1]+rect[3])/1.8)}"
        self.assertFalse(BENCH._score_transition("click", click(old_box), box, code))
        self.assertTrue(BENCH._score_transition("click", click(box), box, code))
        self.assertFalse(BENCH._score_transition("read", "done " + old_code, box, code))
        self.assertFalse(BENCH._score_transition("pending", "done 已结束", box, code))
        self.assertFalse(BENCH._score_transition("complete", "wait 500", box, code))
        self.assertFalse(BENCH._score_transition("complete", "done", box, code))
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(BENCH.main(["--transitions"]), 0)
        rows = json.loads(output.getvalue())["rows"]
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(r["simulated"] for r in rows))


if __name__ == "__main__":
    unittest.main()
