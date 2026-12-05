#!/usr/bin/env python3
"""test_prefilter_gate.py - Automated validation suite for the statistical pre-filter gate.

Tests all three operational execution paths inside guardrail-poller:
1. Low-Volume Guard: Volume below floor (12 req) -> SKIPPED (Zero Bedrock cost).
2. Normal Baseline Variance: High volume with realistic variance (Z < 2.5) -> DETERMINISTIC_PASS (Zero Bedrock cost).
3. Runaway Anomaly: Severe traffic spike (Z >= 2.5) -> ANOMALY_EVALUATED (Invokes Bedrock).
"""

import io
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

# Append the lambda directory paths to the system environment path matrix
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../lambdas/poller")))

import handler


class TestFusePreFilterGate(unittest.TestCase):

    def setUp(self):
        """Reset mock parameters and initialize base config metrics variables."""
        handler.cw_client = MagicMock()
        handler.lambda_client = MagicMock()
        handler.logs_client = MagicMock()
        handler.deployments_table = MagicMock()

        # Mock deploy heartbeat to return no recent deploy
        handler.deployments_table.scan.return_value = {"Items": []}

        # Mock CloudWatch logs filter for unique callers
        handler.logs_client.filter_log_events.return_value = {
            "events": [
                {"message": 'DEMO_API_REQUEST {"caller":"192.168.1.10","body":{"action":"test"}}'}
            ]
        }

        # Configure test environment variable expectations
        handler.MINIMUM_VOLUME_FLOOR = 50
        handler.Z_SCORE_THRESHOLD = 2.5
        handler.REASONER_FUNCTION_NAME = "mock-guardrail-reasoner"
        handler.REMEDIATOR_FUNCTION_NAME = "mock-guardrail-remediator"
        handler.RECOVERY_WINDOW_MINUTES = 15
        handler.BEDROCK_ENRICHMENT_ENABLED = False  # disable for unit tests
        handler.INCIDENTS_TABLE = "Incidents"
        handler.CALLER_DOMINANCE_THRESHOLD = 0.85

        # Mock ddb_client for auto-recovery (Incidents table scan)
        mock_ddb = MagicMock()
        mock_incidents_tbl = MagicMock()
        mock_incidents_tbl.scan.return_value = {"Items": []}
        mock_ddb.Table.return_value = mock_incidents_tbl
        handler.ddb_client = mock_ddb

    def mock_cloudwatch_response(self, values, skip_indexes=()):
        """Builds a get_metric_data stand-in that answers like CloudWatch: one datapoint per
        minute, newest first, ending at the EndTime the poller asked for. Minutes listed in
        skip_indexes are left out, the way CloudWatch omits minutes with no requests."""
        handler.WINDOW_MINUTES = len(values)

        def respond(**kwargs):
            end_time = kwargs["EndTime"]
            points = [
                (end_time - timedelta(minutes=i + 1), float(v))
                for i, v in enumerate(values)
                if i not in skip_indexes
            ]
            return {
                "MetricDataResults": [
                    {"Id": "m1", "Timestamps": [p[0] for p in points], "Values": [p[1] for p in points]}
                ]
            }

        return respond

    def test_low_volume_safety_floor_bypass(self):
        """Path 1: Volume below floor (12 req) -> Must return SKIPPED with zero Bedrock invocation."""
        mock_metrics = [12, 2, 4, 3, 1, 5, 2]
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response(mock_metrics)

        mock_event = {"api_id": "test-api-123", "stage": "prod"}
        response = handler.lambda_handler(mock_event, None)
        body = response.get("body", {})

        self.assertEqual(response.get("statusCode"), 200)
        self.assertEqual(body.get("status"), "SKIPPED")
        self.assertFalse(body.get("bedrock_invoked"))
        self.assertIn("Volume below safety floor", body.get("reason", ""))
        handler.lambda_client.invoke.assert_not_called()
        print("[PASS] Path 1: Low-volume safety floor successfully bypassed Bedrock.")

    def test_normal_baseline_variance_bypass(self):
        """Path 2: Traffic is high with normal organic spread (Z < 2.5) -> Must return DETERMINISTIC_PASS."""
        # Mean of history is ~116, std_dev is ~5.5. Current of 120 gives Z ~ 0.72 < 2.5
        mock_metrics = [120, 110, 125, 115, 120, 118, 112, 122]
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response(mock_metrics)

        mock_event = {"api_id": "test-api-123", "stage": "prod"}
        response = handler.lambda_handler(mock_event, None)
        body = response.get("body", {})

        self.assertEqual(response.get("statusCode"), 200)
        self.assertEqual(body.get("status"), "DETERMINISTIC_PASS")
        self.assertFalse(body.get("bedrock_invoked"))
        self.assertIn("Within normal statistical variance", body.get("reason", ""))
        handler.lambda_client.invoke.assert_not_called()
        print("[PASS] Path 2: Normal variance traffic successfully bypassed Bedrock layer.")

    def test_runaway_anomaly_handoff_trigger(self):
        """Path 3: Severe traffic spike (Z >= 2.5) with single caller -> RUNAWAY classification with IP block."""
        # Baseline ~60, current jumps to 850 (Z >> 2.5)
        mock_metrics = [850, 62, 58, 65, 60, 57, 61, 59, 63]
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response(mock_metrics)

        # Mock remediator response
        import io
        rem_payload = json.dumps({
            "statusCode": 200,
            "body": {"status": "IP_BLOCKED", "action": "BLOCK"},
        }).encode("utf-8")
        handler.lambda_client.invoke.return_value = {"Payload": io.BytesIO(rem_payload)}

        mock_event = {"api_id": "test-api-123", "stage": "prod"}
        response = handler.lambda_handler(mock_event, None)
        body = response.get("body", {})

        self.assertEqual(response.get("statusCode"), 200)
        self.assertEqual(body.get("status"), "ANOMALY_EVALUATED")
        self.assertEqual(body.get("classification"), "RUNAWAY")
        decision_str = body.get("decision_reason", "").lower()
        self.assertTrue("dominant" in decision_str or "dominance" in decision_str)
        # Remediator should have been invoked to block
        handler.lambda_client.invoke.assert_called()
        print("[PASS] Path 3: Critical anomaly correctly classified as RUNAWAY with IP block.")

    def test_compute_baseline_and_delta_math(self):
        """Mathematical Verification: Check mean, standard deviation, and Z-score calculations."""
        values = [200, 100, 100, 100, 100]
        current_count, baseline, std_dev, z_score, delta, total = handler.compute_baseline_and_delta(values)

        self.assertEqual(current_count, 200)
        self.assertEqual(baseline, 100.0)
        self.assertEqual(std_dev, 0.0)
        self.assertEqual(delta, 100.0)
        # When std_dev is 0 and current > baseline, z_score defaults to 999.0 to indicate infinite deviation
        self.assertEqual(z_score, 999.0)
        print("[PASS] Mathematical Verification: compute_baseline_and_delta logic validated.")

    def test_is_ip_in_safe_harbor_helper(self):
        """Verify Safe Harbor IP and CIDR matching."""
        handler.SAFE_HARBOR_IPS = ["10.0.0.0/8", "192.168.1.100"]
        self.assertTrue(handler.is_ip_in_safe_harbor("10.5.2.1"))
        self.assertTrue(handler.is_ip_in_safe_harbor("10.254.254.254"))
        self.assertTrue(handler.is_ip_in_safe_harbor("192.168.1.100"))
        self.assertFalse(handler.is_ip_in_safe_harbor("192.168.1.101"))
        self.assertFalse(handler.is_ip_in_safe_harbor("203.0.113.5"))
        self.assertFalse(handler.is_ip_in_safe_harbor("invalid-ip"))
        self.assertFalse(handler.is_ip_in_safe_harbor(""))
        print("[PASS] Safe Harbor CIDR and exact IP resolution verified.")

    def test_safe_harbor_exemption_bypasses_block_and_queues(self):
        """Path 4: Severe spike from Safe Harbor IP -> SAFE_HARBOR_EXEMPT, routed to ApprovalQueue."""
        mock_metrics = [850, 62, 58, 65, 60, 57, 61, 59, 63]
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response(mock_metrics)
        handler.SAFE_HARBOR_IPS = ["192.168.1.0/24"]

        mock_event = {"api_id": "test-api-123", "stage": "prod"}
        response = handler.lambda_handler(mock_event, None)
        body = response.get("body", {})

        self.assertEqual(response.get("statusCode"), 200)
        self.assertEqual(body.get("status"), "ANOMALY_EVALUATED")
        self.assertEqual(body.get("classification"), "SAFE_HARBOR_EXEMPT")
        self.assertEqual(body.get("action_taken"), "PENDING_APPROVAL")
        self.assertTrue(body.get("poller_payload", {}).get("is_safe_harbor"))
        # Remediator (WAF block) must NOT be invoked
        handler.lambda_client.invoke.assert_not_called()
        # DynamoDB put_item should be called for ApprovalQueue and Incidents
        self.assertTrue(handler.ddb_client.Table.return_value.put_item.called)
        print("[PASS] Path 4: Safe Harbor IP bypassed WAF block and routed to ApprovalQueue.")

    def test_high_path_cardinality_nat_bypasses_block_and_queues(self):
        """Path 5: Severe spike from single IP with >= 3 distinct paths -> NAT_TRAFFIC_SUSPECTED, routed to ApprovalQueue."""
        mock_metrics = [850, 62, 58, 65, 60, 57, 61, 59, 63]
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response(mock_metrics)
        handler.SAFE_HARBOR_IPS = []  # Not in safe harbor

        # Simulate 4 corporate employees hitting distinct endpoints behind one corporate NAT IP
        handler.logs_client.filter_log_events.return_value = {
            "events": [
                {"message": 'DEMO_API_REQUEST {"caller":"198.51.100.25","path":"/login"}'},
                {"message": 'DEMO_API_REQUEST {"caller":"198.51.100.25","path":"/catalog"}'},
                {"message": 'DEMO_API_REQUEST {"caller":"198.51.100.25","path":"/cart"}'},
                {"message": 'DEMO_API_REQUEST {"caller":"198.51.100.25","path":"/checkout"}'},
            ]
        }

        mock_event = {"api_id": "test-api-123", "stage": "prod"}
        response = handler.lambda_handler(mock_event, None)
        body = response.get("body", {})

        self.assertEqual(response.get("statusCode"), 200)
        self.assertEqual(body.get("status"), "ANOMALY_EVALUATED")
        self.assertEqual(body.get("classification"), "NAT_TRAFFIC_SUSPECTED")
        self.assertEqual(body.get("action_taken"), "PENDING_APPROVAL")
        self.assertTrue(body.get("poller_payload", {}).get("is_likely_nat"))
        self.assertGreaterEqual(body.get("poller_payload", {}).get("distinct_paths_count", 0), 3)
        # Remediator (WAF block) must NOT be invoked
        handler.lambda_client.invoke.assert_not_called()
        # DynamoDB put_item should be called for ApprovalQueue and Incidents
        self.assertTrue(handler.ddb_client.Table.return_value.put_item.called)
        print("[PASS] Path 5: High path-entropy NAT traffic bypassed WAF block and routed to ApprovalQueue.")


    def test_metric_window_excludes_the_minute_still_filling(self):
        """The query must end on a whole minute at least METRIC_LAG_MINUTES before now."""
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response([10, 10, 10])
        before = datetime.now(timezone.utc)
        handler.get_api_metric_data("api", "prod", 3)
        end_time = handler.cw_client.get_metric_data.call_args.kwargs["EndTime"]
        self.assertEqual((end_time.second, end_time.microsecond), (0, 0))
        self.assertLessEqual(end_time, before.replace(second=0, microsecond=0) - timedelta(minutes=handler.METRIC_LAG_MINUTES))

    def test_minutes_without_requests_count_as_zero(self):
        """CloudWatch omits idle minutes; they must lower the baseline, not vanish from it."""
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response(
            [80, 0, 40, 0, 40], skip_indexes=(1, 3)
        )
        _, values = handler.get_api_metric_data("api", "prod", 5)
        self.assertEqual(values, [80.0, 0.0, 40.0, 0.0, 40.0])
        _, baseline, _, _, _, _ = handler.compute_baseline_and_delta(values)
        self.assertEqual(baseline, 20.0)

    def test_idle_newest_minute_is_not_replaced_by_an_older_spike(self):
        """If the newest minute had no requests, an older spike must not be read as current."""
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response(
            [0, 900, 60, 60, 60], skip_indexes=(0,)
        )
        response = handler.lambda_handler({}, None)
        self.assertEqual(response["body"]["status"], "SKIPPED")
        handler.lambda_client.invoke.assert_not_called()

    def test_flash_surge_with_many_callers_blocks_nobody(self):
        """A 5,000 req/min surge from 500 distinct callers on one endpoint is organic: no block, no queue."""
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response(
            [5000, 62, 58, 65, 60, 57, 61, 59, 63]
        )
        handler.SAFE_HARBOR_IPS = []
        handler.logs_client.filter_log_events.return_value = {
            "events": [
                {"message": "DEMO_API_REQUEST " + json.dumps({"caller": f"203.0.{i // 250}.{i % 250 + 1}", "path": "/checkout"})}
                for i in range(500)
            ]
        }
        body = handler.lambda_handler({}, None)["body"]
        self.assertEqual(body["classification"], "NORMAL")
        self.assertEqual(body["action_taken"], "NONE")
        self.assertEqual(body["poller_payload"]["source_ips"], [])
        handler.lambda_client.invoke.assert_not_called()
        self.assertFalse(handler.ddb_client.Table.return_value.put_item.called)

    def test_few_callers_without_a_dominant_one_go_to_review(self):
        """Five callers at 20% each: suspicious, but nobody is auto-blocked."""
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response(
            [850, 62, 58, 65, 60, 57, 61, 59, 63]
        )
        handler.SAFE_HARBOR_IPS = []
        handler.logs_client.filter_log_events.return_value = {
            "events": [
                {"message": "DEMO_API_REQUEST " + json.dumps({"caller": f"203.0.113.{i % 5 + 1}", "path": "/items"})}
                for i in range(100)
            ]
        }
        body = handler.lambda_handler({}, None)["body"]
        self.assertEqual(body["classification"], "LOW_DIVERSITY_SUSPECTED")
        self.assertEqual(body["action_taken"], "PENDING_APPROVAL")
        handler.lambda_client.invoke.assert_not_called()

    def test_log_sample_follows_next_token(self):
        """A short first page with a nextToken must not be taken as the whole sample."""
        handler.logs_client.filter_log_events.side_effect = [
            {"events": [], "nextToken": "t1"},
            {"events": [{"message": "DEMO_API_REQUEST " + json.dumps({"caller": "203.0.113.9"})}]},
        ]
        _, _, unique_ips, _, _ = handler.get_unique_callers_and_payloads("lg", start_ms=0, end_ms=60000)
        self.assertEqual(unique_ips, ["203.0.113.9"])
        self.assertEqual(handler.logs_client.filter_log_events.call_args.kwargs["nextToken"], "t1")

    def test_dispatched_tenant_run_does_not_dispatch_again(self):
        """With multi-tenant on, a per-tenant invocation must not re-invoke the poller."""
        handler.MULTI_TENANT_ENABLED = True
        self.addCleanup(setattr, handler, "MULTI_TENANT_ENABLED", False)
        handler.get_active_tenants = MagicMock(return_value=[{"tenant_id": "t-1", "role_arn": "arn:aws:iam::1:role/x"}])
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response([1, 1, 1])
        response = handler.lambda_handler({"_single_tenant_mode": True, "tenant_id": "t-1"}, None)
        self.assertNotEqual(response["body"]["status"], "MULTI_TENANT_DISPATCHED")
        handler.get_active_tenants.assert_not_called()
        handler.lambda_client.invoke.assert_not_called()


    def test_operator_approved_block_expires_after_cooldown(self):
        """Auto-recovery must release APPROVED_AND_BLOCKED incidents, timed from blocked_at."""
        now = 1_800_000_000
        incidents_tbl = handler.ddb_client.Table.return_value
        incidents_tbl.scan.return_value = {
            "Items": [
                # Detected long ago, approved 20 min ago: cooldown (15 min) has passed.
                {"incident_id": "inc-old", "action_taken": "APPROVED_AND_BLOCKED", "timestamp": now - 7200,
                 "blocked_at": now - 1200, "blocked_ips": ["203.0.113.7/32"]},
                # Detected long ago, approved 2 min ago: must stay blocked.
                {"incident_id": "inc-fresh", "action_taken": "APPROVED_AND_BLOCKED", "timestamp": now - 7200,
                 "blocked_at": now - 120, "blocked_ips": ["203.0.113.8/32"]},
            ]
        }
        handler._check_auto_recovery(now)

        self.assertEqual(handler.lambda_client.invoke.call_count, 1)
        sent = json.loads(handler.lambda_client.invoke.call_args.kwargs["Payload"])
        self.assertEqual((sent["action"], sent["incident_id"]), ("UNBLOCK", "inc-old"))
        # The scan itself must ask for approved blocks, not only automatic ones.
        scan_filter = incidents_tbl.scan.call_args.kwargs["FilterExpression"]
        self.assertIn("APPROVED_AND_BLOCKED", scan_filter.get_expression()["values"][1])


    def test_queued_incident_stores_metric_snapshot_without_floats(self):
        """A queued incident carries the numbers the dashboard shows, in DynamoDB-safe types."""
        handler.cw_client.get_metric_data.side_effect = self.mock_cloudwatch_response(
            [850, 62, 58, 65, 60, 57, 61, 59, 63]
        )
        handler.SAFE_HARBOR_IPS = ["192.168.1.0/24"]
        self.addCleanup(setattr, handler, "SAFE_HARBOR_IPS", [])
        handler.lambda_handler({}, None)

        items = [c.kwargs["Item"] for c in handler.ddb_client.Table.return_value.put_item.call_args_list]
        incident = next(i for i in items if "incident_id" in i)
        snapshot = incident["metric_snapshot"]
        self.assertEqual(snapshot["count"], 850)
        self.assertEqual(float(snapshot["baseline"]), 60.62)
        self.assertTrue(incident["decision_reason"])

        def has_float(value):
            if isinstance(value, float):
                return True
            if isinstance(value, dict):
                return any(has_float(v) for v in value.values())
            if isinstance(value, (list, tuple, set)):
                return any(has_float(v) for v in value)
            return False

        self.assertFalse(has_float(incident), "DynamoDB rejects Python floats")


if __name__ == "__main__":
    unittest.main()
