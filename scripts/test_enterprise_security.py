#!/usr/bin/env python3
"""test_enterprise_security.py — Unit test suite for Enterprise Multi-Tenant Isolation & Audit Trail.

Tests:
1. Tenant Query Isolation: get_incidents queries TenantIndex when tenant_id is in JWT claims or query parameters.
2. Cross-Tenant Protection: approve_action returns 403 Forbidden if caller tenant does not match incident tenant.
3. SOC-2 Structured Audit Trail: approve_action appends cryptographic caller identity to incident audit_trail list.
"""

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch
import boto3
from moto import mock_aws

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from lambdas.get_incidents import handler as get_incidents_handler
from lambdas.approve_action import handler as approve_action_handler


@mock_aws
class TestEnterpriseSecurity(unittest.TestCase):

    def setUp(self):
        self.region = "ap-south-1"
        self.dynamodb = boto3.resource("dynamodb", region_name=self.region)

        # Configure get_incidents handler
        get_incidents_handler.dynamodb_resource = self.dynamodb
        get_incidents_handler.INCIDENTS_TABLE = "Incidents"

        # Configure approve_action handler
        approve_action_handler.dynamodb_resource = self.dynamodb
        approve_action_handler.INCIDENTS_TABLE = "Incidents"
        approve_action_handler.APPROVAL_QUEUE_TABLE = "ApprovalQueue"
        approve_action_handler.REMEDIATOR_FUNCTION_NAME = "guardrail-remediator"

        # Mock Remediator invoke in approve_action
        self.mock_lambda = MagicMock()
        self.mock_lambda.invoke.return_value = {
            "Payload": MagicMock(read=lambda: json.dumps({"status": "IP_BLOCKED"}).encode("utf-8"))
        }
        approve_action_handler.lambda_client = self.mock_lambda

        # Create Incidents table with GSI TenantIndex
        self.incidents_table = self.dynamodb.create_table(
            TableName="Incidents",
            KeySchema=[{"AttributeName": "incident_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "incident_id", "AttributeType": "S"},
                {"AttributeName": "tenant_id", "AttributeType": "S"},
                {"AttributeName": "timestamp", "AttributeType": "N"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "TenantIndex",
                    "KeySchema": [
                        {"AttributeName": "tenant_id", "KeyType": "HASH"},
                        {"AttributeName": "timestamp", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )

        # Create ApprovalQueue table
        self.approval_table = self.dynamodb.create_table(
            TableName="ApprovalQueue",
            KeySchema=[{"AttributeName": "approval_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "approval_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

        # Wire handlers to mocked tables
        get_incidents_handler.table = self.incidents_table
        approve_action_handler.incidents_table = self.incidents_table
        approve_action_handler.approval_table = self.approval_table

        # Pre-seed items for two different tenants
        self.incidents_table.put_item(
            Item={
                "incident_id": "inc-tenant-alpha-001",
                "tenant_id": "tenant-alpha",
                "timestamp": 1700000100,
                "resource": "api-alpha",
                "classification": "RUNAWAY",
                "action_taken": "PENDING_APPROVAL",
                "source_ips": ["198.51.100.1"],
                "audit_trail": [],
            }
        )
        self.incidents_table.put_item(
            Item={
                "incident_id": "inc-tenant-beta-002",
                "tenant_id": "tenant-beta",
                "timestamp": 1700000200,
                "resource": "api-beta",
                "classification": "RUNAWAY",
                "action_taken": "PENDING_APPROVAL",
                "source_ips": ["203.0.113.5"],
                "audit_trail": [],
            }
        )

    def test_get_incidents_tenant_query_isolation(self):
        """Test that get_incidents with custom:tenant_id returns only that tenant's incidents."""
        event = {
            "httpMethod": "GET",
            "requestContext": {
                "authorizer": {
                    "claims": {
                        "email": "user@tenant-alpha.com",
                        "custom:tenant_id": "tenant-alpha",
                    }
                }
            },
        }

        resp = get_incidents_handler.lambda_handler(event, None)
        self.assertEqual(resp["statusCode"], 200)

        body = json.loads(resp["body"])
        incidents = body.get("incidents", [])
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["incident_id"], "inc-tenant-alpha-001")
        self.assertEqual(incidents[0]["tenant_id"], "tenant-alpha")

    def test_approve_action_cross_tenant_forbidden(self):
        """Test that an operator from tenant-alpha CANNOT approve tenant-beta's incident."""
        event = {
            "httpMethod": "POST",
            "pathParameters": {"incident_id": "inc-tenant-beta-002"},
            "requestContext": {
                "authorizer": {
                    "claims": {
                        "email": "attacker@tenant-alpha.com",
                        "sub": "user-uuid-111",
                        "custom:tenant_id": "tenant-alpha",
                    }
                },
                "identity": {"sourceIp": "198.51.100.99"},
            },
            "body": json.dumps({"decision": "APPROVED", "resolved_by": "Tenant Alpha Operator"}),
        }

        resp = approve_action_handler.lambda_handler(event, None)
        self.assertEqual(resp["statusCode"], 403)
        body = json.loads(resp["body"])
        self.assertIn("another tenant", body.get("message", "").lower())

    def test_approve_action_audit_trail_recorded(self):
        """Test that authorized approval appends cryptographic actor identity into audit_trail."""
        event = {
            "httpMethod": "POST",
            "pathParameters": {"incident_id": "inc-tenant-alpha-001"},
            "requestContext": {
                "authorizer": {
                    "claims": {
                        "email": "ciso@tenant-alpha.com",
                        "sub": "cognito-sub-uuid-999",
                        "custom:tenant_id": "tenant-alpha",
                    }
                },
                "identity": {"sourceIp": "103.21.244.2"},
            },
            "body": json.dumps({"decision": "APPROVED", "resolved_by": "Alpha Security Lead"}),
        }

        resp = approve_action_handler.lambda_handler(event, None)
        self.assertEqual(resp["statusCode"], 200)

        # Verify DynamoDB record updated with structured audit trail
        db_item = self.incidents_table.get_item(Key={"incident_id": "inc-tenant-alpha-001"}).get("Item")
        self.assertEqual(db_item["action_taken"], "APPROVED_AND_BLOCKED")

        audit_trail = db_item.get("audit_trail", [])
        self.assertEqual(len(audit_trail), 1)
        entry = audit_trail[0]
        self.assertEqual(entry["action"], "APPROVAL_APPROVED")
        self.assertEqual(entry["actor_identity"], "ciso@tenant-alpha.com")
        self.assertEqual(entry["actor_sub"], "cognito-sub-uuid-999")
        self.assertEqual(entry["client_ip"], "103.21.244.2")
        self.assertEqual(entry["decision"], "APPROVED")


    def _approve_event(self, incident_id, body):
        return {
            "httpMethod": "POST",
            "pathParameters": {"incident_id": incident_id},
            "requestContext": {
                "authorizer": {"claims": {"email": "op@tenant-alpha.com", "sub": "sub-1", "custom:tenant_id": "tenant-alpha"}},
                "identity": {"sourceIp": "103.21.244.2"},
            },
            "body": json.dumps(body),
        }

    def test_approve_ignores_source_ips_from_request_body(self):
        """Only the IPs stored on the incident are blocked, never ones the caller supplies."""
        event = self._approve_event("inc-tenant-alpha-001", {"decision": "APPROVED", "source_ips": ["8.8.8.8"]})
        resp = approve_action_handler.lambda_handler(event, None)
        self.assertEqual(resp["statusCode"], 200)
        sent = json.loads(self.mock_lambda.invoke.call_args.kwargs["Payload"])
        self.assertEqual(sent["source_ips"], ["198.51.100.1"])

    def test_approve_unknown_incident_is_rejected(self):
        """An incident id that exists nowhere cannot be used to block anything."""
        event = self._approve_event("inc-does-not-exist", {"decision": "APPROVED", "source_ips": ["8.8.8.8"]})
        resp = approve_action_handler.lambda_handler(event, None)
        self.assertEqual(resp["statusCode"], 404)
        self.mock_lambda.invoke.assert_not_called()
        self.assertIsNone(self.approval_table.get_item(Key={"approval_id": "inc-does-not-exist"}).get("Item"))

    def test_approve_records_block_time_for_auto_recovery(self):
        """An approved block stores blocked_at so the cooldown can expire it."""
        resp = approve_action_handler.lambda_handler(
            self._approve_event("inc-tenant-alpha-001", {"decision": "APPROVED"}), None
        )
        self.assertEqual(resp["statusCode"], 200)
        item = self.incidents_table.get_item(Key={"incident_id": "inc-tenant-alpha-001"})["Item"]
        self.assertGreater(int(item["blocked_at"]), 1700000100)

    def test_approve_does_not_record_a_block_the_remediator_failed_to_apply(self):
        """A remediator failure leaves the incident pending and returns an error."""
        self.mock_lambda.invoke.return_value = {
            "Payload": MagicMock(read=lambda: json.dumps({"statusCode": 500, "body": {"error": "waf down"}}).encode("utf-8"))
        }
        resp = approve_action_handler.lambda_handler(
            self._approve_event("inc-tenant-alpha-001", {"decision": "APPROVED"}), None
        )
        self.assertEqual(resp["statusCode"], 502)
        item = self.incidents_table.get_item(Key={"incident_id": "inc-tenant-alpha-001"})["Item"]
        self.assertEqual(item["action_taken"], "PENDING_APPROVAL")


    def test_get_incidents_returns_decision_reason(self):
        """The reason a queued incident was held must reach the dashboard."""
        self.incidents_table.update_item(
            Key={"incident_id": "inc-tenant-alpha-001"},
            UpdateExpression="SET decision_reason = :r",
            ExpressionAttributeValues={":r": "Low caller diversity without a dominant caller"},
        )
        event = {
            "httpMethod": "GET",
            "requestContext": {"authorizer": {"claims": {"custom:tenant_id": "tenant-alpha"}}},
        }
        body = json.loads(get_incidents_handler.lambda_handler(event, None)["body"])
        self.assertEqual(body["incidents"][0]["decision_reason"], "Low caller diversity without a dominant caller")


    def test_approve_refuses_incidents_that_are_not_pending(self):
        """Deciding an incident that is no longer pending must not touch the WAF or the record."""
        for state, decision in [("AUTO_RECOVERED", "APPROVED"), ("APPROVED_AND_BLOCKED", "APPROVED"),
                                ("IP_BLOCKED", "REJECTED"), ("REJECTED", "APPROVED")]:
            with self.subTest(state=state, decision=decision):
                self.mock_lambda.invoke.reset_mock()
                self.incidents_table.update_item(
                    Key={"incident_id": "inc-tenant-alpha-001"},
                    UpdateExpression="SET action_taken = :s",
                    ExpressionAttributeValues={":s": state},
                )
                resp = approve_action_handler.lambda_handler(
                    self._approve_event("inc-tenant-alpha-001", {"decision": decision}), None
                )
                self.assertEqual(resp["statusCode"], 409)
                self.assertIn(state, json.loads(resp["body"])["message"])
                self.mock_lambda.invoke.assert_not_called()
                item = self.incidents_table.get_item(Key={"incident_id": "inc-tenant-alpha-001"})["Item"]
                self.assertEqual(item["action_taken"], state)

    def test_queue_only_request_uses_queue_status(self):
        """With no incident record, the approval queue status decides whether it is pending."""
        self.approval_table.put_item(Item={"approval_id": "inc-queue-only", "status": "APPROVED",
                                           "source_ips": ["203.0.113.50"]})
        resp = approve_action_handler.lambda_handler(
            self._approve_event("inc-queue-only", {"decision": "APPROVED"}), None
        )
        self.assertEqual(resp["statusCode"], 409)
        self.mock_lambda.invoke.assert_not_called()


if __name__ == "__main__":
    unittest.main()
