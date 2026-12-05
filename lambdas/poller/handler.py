"""Poller Lambda: Pulls CloudWatch metrics for the protected API Gateway,
extracts real unique callers and sample payloads from demo API CloudWatch logs,
checks DynamoDB Deployments heartbeat table, computes rolling baseline,
and triggers the Reasoner Lambda when traffic is detected.

Adheres strictly to the single-responsibility boundary defined in ARCHITECTURE.md.
"""

import json
import logging
import math
import os
import re
import time
import ipaddress
from decimal import Decimal
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
import boto3
from boto3.dynamodb.conditions import Attr

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# IPv4 regex with octet boundaries (0-255) to extract valid IPs from unformatted logs or headers
IPV4_REGEX = re.compile(
    r'\b(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\b'
)


def extract_caller_ip(msg: str) -> str:
    """Universal multi-schema IP extractor:
    1. Native API Gateway JSON access logs ($context.identity.sourceIp / ip / sourceIp)
    2. Common Log Format (CLF) / Apache web logs (leading IP)
    3. Custom application payloads (caller / ip / clientIp)
    4. General raw regex boundary search
    Never synthesizes or fabricates data — returns None if no valid external IP exists.
    """
    if not msg:
        return None

    # Step 1: Attempt JSON extraction
    brace_idx = msg.find("{")
    if brace_idx != -1:
        try:
            data = json.loads(msg[brace_idx:])
            for candidate_key in [
                "ip",
                "sourceIp",
                "clientIp",
                "caller",
                "identitySourceIp",
                "requestContext",
            ]:
                val = data.get(candidate_key)
                if isinstance(val, dict):
                    # Check nested requestContext.identity.sourceIp
                    nested_ip = val.get("identity", {}).get("sourceIp")
                    if nested_ip and nested_ip not in ["unknown", "-", ""]:
                        return nested_ip
                elif isinstance(val, str) and val not in ["unknown", "-", ""]:
                    if IPV4_REGEX.match(val):
                        return val
        except Exception:
            pass

    # Step 2: Universal regex extraction from raw or standard Apache/CLF log lines
    match = IPV4_REGEX.search(msg)
    if match:
        ip_candidate = match.group(0)
        # Filter out obvious loopback or non-routable defaults
        if not ip_candidate.startswith("127.") and not ip_candidate.startswith("0.0."):
            return ip_candidate

    return None


REGION_NAME = os.environ.get("AWS_REGION", "ap-south-1")
API_NAME = os.environ.get("API_NAME", "guardrail-demo-api")
STAGE_NAME = os.environ.get("STAGE_NAME", "prod")
DEPLOYMENTS_TABLE = os.environ.get("DEPLOYMENTS_TABLE", "Deployments")
DEMO_TARGET_LOG_GROUP = os.environ.get("DEMO_TARGET_LOG_GROUP", "/aws/lambda/guardrail-demo-target")
REASONER_FUNCTION_NAME = os.environ.get("REASONER_FUNCTION_NAME", "guardrail-reasoner")
WINDOW_MINUTES = int(os.environ.get("WINDOW_MINUTES", "15"))
MINIMUM_VOLUME_FLOOR = int(os.environ.get("MINIMUM_VOLUME_FLOOR", "50"))
Z_SCORE_THRESHOLD = float(os.environ.get("Z_SCORE_THRESHOLD", "2.5"))
REMEDIATOR_FUNCTION_NAME = os.environ.get("REMEDIATOR_FUNCTION_NAME", "guardrail-remediator")
RECOVERY_WINDOW_MINUTES = int(os.environ.get("RECOVERY_WINDOW_MINUTES", "15"))
BEDROCK_ENRICHMENT_ENABLED = os.environ.get("BEDROCK_ENRICHMENT_ENABLED", "true").lower() == "true"
INCIDENTS_TABLE = os.environ.get("INCIDENTS_TABLE", "Incidents")
CALLER_DOMINANCE_THRESHOLD = float(os.environ.get("CALLER_DOMINANCE_THRESHOLD", "0.85"))
TENANTS_TABLE = os.environ.get('TENANTS_TABLE', 'Fuse_Tenants')
MULTI_TENANT_ENABLED = os.environ.get('MULTI_TENANT_ENABLED', 'false').lower() == 'true'
APPROVAL_QUEUE_TABLE = os.environ.get("APPROVAL_QUEUE_TABLE", "ApprovalQueue")
SAFE_HARBOR_IPS = [ip.strip() for ip in os.environ.get("SAFE_HARBOR_IPS", "").split(",") if ip.strip()]
# Whole minutes to hold back from "now": CloudWatch 1-minute metrics are not complete immediately.
METRIC_LAG_MINUTES = int(os.environ.get("METRIC_LAG_MINUTES", "1"))
LOG_SAMPLE_LIMIT = int(os.environ.get("LOG_SAMPLE_LIMIT", "1000"))
LOG_SAMPLE_MAX_PAGES = int(os.environ.get("LOG_SAMPLE_MAX_PAGES", "5"))
# Share of sampled requests one caller needs before it is treated as the offender.
DOMINANT_CALLER_SHARE = float(os.environ.get("DOMINANT_CALLER_SHARE", "0.40"))
cw_client = boto3.client("cloudwatch", region_name=REGION_NAME)
logs_client = boto3.client("logs", region_name=REGION_NAME)
lambda_client = boto3.client("lambda", region_name=REGION_NAME)
sts_client = boto3.client('sts', region_name=REGION_NAME)
ddb_client = boto3.resource("dynamodb", region_name=REGION_NAME)
deployments_table = ddb_client.Table(DEPLOYMENTS_TABLE)


def is_ip_in_safe_harbor(ip_str: str) -> bool:
    """Checks if an IP matches any configured enterprise Safe Harbor CIDR or IP."""
    if not ip_str or not SAFE_HARBOR_IPS:
        return False
    try:
        target = ipaddress.ip_address(ip_str)
        for safe in SAFE_HARBOR_IPS:
            try:
                net = ipaddress.ip_network(safe, strict=False)
                if target in net:
                    return True
            except ValueError:
                if ip_str == safe:
                    return True
    except ValueError:
        return False
    return False


def check_deploy_heartbeat(resource_name: str, window_seconds: int = 900):
    """Check if a deployment heartbeat was registered within the last window_seconds (default 15m)."""
    now_epoch = int(time.time())
    cutoff_epoch = now_epoch - window_seconds

    try:
        response = deployments_table.scan(
            FilterExpression=Attr("resource").eq(resource_name) & Attr("timestamp").gte(cutoff_epoch)
        )
        items = response.get("Items", [])
        if items:
            items.sort(key=lambda x: int(x.get("timestamp", 0)), reverse=True)
            latest = items[0]
            logger.info(f"Recent deploy detected for {resource_name}: {latest}")
            return True, latest.get("note", "No note provided"), latest.get("deployment_id")
        return False, None, None
    except Exception as e:
        logger.error(f"Error checking Deployments table: {e}", exc_info=True)
        return False, None, None


def _fetch_log_events(log_group_name: str, start_ms: int, end_ms: int, filter_pattern: str = None):
    """Fetches up to LOG_SAMPLE_LIMIT events from [start_ms, end_ms], following nextToken.

    FilterLogEvents can return a short or empty page together with a nextToken, so a single
    call is not a reliable sample. Pages are capped to stay inside the API's rate quota."""
    events = []
    kwargs = {
        "logGroupName": log_group_name,
        "startTime": start_ms,
        "endTime": end_ms,
        "limit": LOG_SAMPLE_LIMIT,
    }
    if filter_pattern:
        kwargs["filterPattern"] = filter_pattern
    for _ in range(LOG_SAMPLE_MAX_PAGES):
        resp = logs_client.filter_log_events(**kwargs)
        events.extend(resp.get("events", []))
        next_token = resp.get("nextToken")
        if not next_token or len(events) >= LOG_SAMPLE_LIMIT:
            break
        kwargs["nextToken"] = next_token
    return events[:LOG_SAMPLE_LIMIT]


def get_unique_callers_and_payloads(log_group_name: str, window_minutes: int = 3, start_ms: int = None, end_ms: int = None):
    """Extracts real unique caller IPs, request payload samples, and raw caller frequency list
    from API CloudWatch logs using multi-schema detection (no synthetic/fake data).

    When start_ms/end_ms are given, samples exactly that window (the minute the metric
    evaluation is about). Otherwise falls back to the last <= 3 minutes."""
    if start_ms is None or end_ms is None:
        end_ms = int(time.time() * 1000)
        start_ms = end_ms - (min(window_minutes, 3) * 60 * 1000)

    unique_ips = set()
    all_extracted_ips = []
    sample_payloads = []
    caller_paths = defaultdict(set)

    try:
        # First attempt: Try filtered search for tagged API logs
        events = []
        try:
            events = _fetch_log_events(log_group_name, start_ms, end_ms, filter_pattern='DEMO_API_REQUEST')
        except Exception:
            events = []

        # Second attempt fallback: If no tagged events, query raw recent events (universal API Gateway access logs)
        if not events:
            try:
                events = _fetch_log_events(log_group_name, start_ms, end_ms)
            except Exception as e:
                logger.warning(f"Fallback log fetch encountered: {e}")

        for ev in events:
            msg = ev.get("message", "").strip()
            # Universal IP extraction: Handles API Gateway JSON, CLF, Lambda headers
            ip = extract_caller_ip(msg)
            if ip:
                unique_ips.add(ip)
                all_extracted_ips.append(ip)

            extracted_path = None
            # Sample payload and path extraction if present
            try:
                brace_idx = msg.find("{")
                if brace_idx != -1:
                    data = json.loads(msg[brace_idx:])
                    extracted_path = (
                        data.get("path")
                        or data.get("resourcePath")
                        or data.get("rawPath")
                        or data.get("requestContext", {}).get("path")
                        or data.get("requestContext", {}).get("resourcePath")
                    )
                    body = data.get("body")
                    if body:
                        str_body = body if isinstance(body, str) else json.dumps(body)
                        if str_body not in sample_payloads and len(sample_payloads) < 5:
                            sample_payloads.append(str_body)
            except Exception:
                pass

            if not extracted_path:
                clf_match = re.search(r'"(?:GET|POST|PUT|DELETE|PATCH|HEAD)\s+([^\s?]+)', msg)
                if clf_match:
                    extracted_path = clf_match.group(1)

            if ip and extracted_path:
                caller_paths[ip].add(extracted_path)

        caller_count = max(len(unique_ips), 1) if events else 1
        logger.info(
            f"Extracted {len(unique_ips)} unique caller IPs ({len(all_extracted_ips)} occurrences), {len(caller_paths)} mapped paths, and {len(sample_payloads)} payloads."
        )
        return caller_count, sample_payloads, list(unique_ips), all_extracted_ips, dict(caller_paths)
    except Exception as e:
        logger.warning(f"Could not query logs from {log_group_name}: {e}")
        return 1, [], [], [], {}



def get_api_metric_data(api_name: str, stage_name: str, window_minutes: int = 15):
    """Query CloudWatch for 1-minute Count sums over window_minutes complete minutes.

    Returns (bucket_starts, values), newest first, one entry per minute. The window ends
    METRIC_LAG_MINUTES before the current minute so the newest bucket is not still filling,
    and minutes CloudWatch omits (no requests) are filled with 0 so they count in the baseline."""
    now = datetime.now(timezone.utc)
    end_time = now.replace(second=0, microsecond=0) - timedelta(minutes=METRIC_LAG_MINUTES)
    start_time = end_time - timedelta(minutes=window_minutes)

    metric_query = {
        "Id": "m1",
        "MetricStat": {
            "Metric": {
                "Namespace": "AWS/ApiGateway",
                "MetricName": "Count",
                "Dimensions": [
                    {"Name": "ApiName", "Value": api_name},
                    {"Name": "Stage", "Value": stage_name},
                ],
            },
            "Period": 60,
            "Stat": "Sum",
        },
        "ReturnData": True,
    }

    try:
        response = cw_client.get_metric_data(
            MetricDataQueries=[metric_query],
            StartTime=start_time,
            EndTime=end_time,
            ScanBy="TimestampDescending",
        )
        results = response.get("MetricDataResults", [])
        if not results:
            return [], []

        by_minute = {}
        for ts, value in zip(results[0].get("Timestamps", []), results[0].get("Values", [])):
            if not isinstance(ts, datetime):
                continue
            ts = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)
            by_minute[ts.replace(second=0, microsecond=0)] = float(value)

        bucket_starts = [end_time - timedelta(minutes=i) for i in range(1, window_minutes + 1)]
        values = [by_minute.get(bucket, 0.0) for bucket in bucket_starts]
        return bucket_starts, values
    except Exception as e:
        logger.error(f"Error fetching CloudWatch metric data: {e}", exc_info=True)
        return [], []


def compute_baseline_and_delta(values: list):
    """Computes current 1-min count, rolling baseline, standard deviation, and Z-score."""
    if not values:
        return 0, 0.0, 0.0, 0.0, 0, 0

    total_requests = int(sum(values))
    current_count = int(values[0])

    history = [float(v) for v in values[1:]]
    if history:
        baseline = round(float(sum(history)) / len(history), 2)
        variance = sum((x - baseline) ** 2 for x in history) / len(history)
        std_dev = round(math.sqrt(variance), 2)
    else:
        baseline = 0.0
        std_dev = 0.0

    delta = round(float(current_count - baseline), 2)

    if std_dev == 0.0:
        z_score = 0.0 if current_count == baseline else (999.0 if current_count > baseline else 0.0)
    else:
        z_score = round((current_count - baseline) / std_dev, 2)

    return current_count, baseline, std_dev, z_score, delta, total_requests


def trigger_reasoner(payload: dict):
    """Invokes the Reasoner Lambda with the evaluated traffic snapshot."""
    try:
        logger.info(f"Invoking Reasoner Lambda '{REASONER_FUNCTION_NAME}' with payload: {payload}")
        resp = lambda_client.invoke(
            FunctionName=REASONER_FUNCTION_NAME,
            InvocationType="RequestResponse",
            Payload=json.dumps(payload),
        )
        reasoner_result = json.loads(resp["Payload"].read().decode("utf-8"))
        logger.info(f"REASONER_TRIGGER_RESULT: {json.dumps(reasoner_result)}")
        return reasoner_result
    except Exception as e:
        logger.error(f"Error invoking Reasoner Lambda: {e}", exc_info=True)
        return {"error": str(e)}


def _check_auto_recovery(now_epoch: int):
    """Checks for active IP blocks older than RECOVERY_WINDOW_MINUTES and triggers unblock."""
    try:
        incidents_tbl = ddb_client.Table(INCIDENTS_TABLE)
        # Scan for active blocks, automatic or operator-approved
        items = []
        scan_kwargs = {"FilterExpression": Attr("action_taken").is_in(["IP_BLOCKED", "APPROVED_AND_BLOCKED"])}
        done = False
        while not done:
            response = incidents_tbl.scan(**scan_kwargs)
            items.extend(response.get("Items", []))
            if "LastEvaluatedKey" in response and len(items) < 50:
                scan_kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]
            else:
                done = True
        
        recovery_cutoff = now_epoch - (RECOVERY_WINDOW_MINUTES * 60)
        
        for item in items:
            # An approved block starts at approval time, which can be long after detection.
            block_time = int(item.get("blocked_at") or item.get("timestamp", 0))
            if block_time > 0 and block_time < recovery_cutoff:
                incident_id = item.get("incident_id", "")
                blocked_ips = item.get("blocked_ips", [])
                resource = item.get("resource", API_NAME)
                stage = item.get("stage", STAGE_NAME)
                
                if not blocked_ips:
                    continue
                    
                logger.info(f"AUTO_RECOVERY: Block for {incident_id} is {(now_epoch - block_time) // 60}min old. Triggering unblock for IPs: {blocked_ips}")
                try:
                    lambda_client.invoke(
                        FunctionName=REMEDIATOR_FUNCTION_NAME,
                        InvocationType="RequestResponse",
                        Payload=json.dumps({
                            "action": "UNBLOCK",
                            "incident_id": incident_id,
                            "source_ips": blocked_ips,
                            "resource": resource,
                            "stage": stage,
                            "trigger_source": "auto_recovery",
                            "reason": f"Auto-recovery after {RECOVERY_WINDOW_MINUTES}min cooldown",
                        }),
                    )
                    # Update incident to mark it recovered
                    incidents_tbl.update_item(
                        Key={"incident_id": incident_id},
                        UpdateExpression="SET action_taken = :act, recovered_at = :rat",
                        ExpressionAttributeValues={
                            ":act": "AUTO_RECOVERED",
                            ":rat": now_epoch,
                        },
                    )
                    logger.info(f"AUTO_RECOVERY: Successfully unblocked IPs for {incident_id}")
                except Exception as e:
                    logger.error(f"AUTO_RECOVERY: Failed to unblock for {incident_id}: {e}")
    except Exception as e:
        logger.warning(f"Auto-recovery check failed (non-critical): {e}")


def get_active_tenants():
    """Scan Fuse_Tenants table for CONNECTED tenants with valid role ARNs."""
    try:
        tenants_tbl = ddb_client.Table(TENANTS_TABLE)
        response = tenants_tbl.scan(
            FilterExpression=Attr('status').eq('CONNECTED') & Attr('role_arn').begins_with('arn:aws:iam')
        )
        return response.get('Items', [])
    except Exception as e:
        logger.warning(f'Could not scan Fuse_Tenants: {e}. Falling back to single-tenant mode.')
        return []


def get_cross_account_clients(role_arn: str, external_id: str, tenant_id: str):
    """Assume tenant cross-account role and return scoped boto3 clients."""
    try:
        creds = sts_client.assume_role(
            RoleArn=role_arn,
            RoleSessionName=f'fuse-poller-{tenant_id[:8]}',
            ExternalId=external_id,
            DurationSeconds=900,
        )['Credentials']
        kwargs = dict(
            aws_access_key_id=creds['AccessKeyId'],
            aws_secret_access_key=creds['SecretAccessKey'],
            aws_session_token=creds['SessionToken'],
            region_name=REGION_NAME,
        )
        return {
            'cloudwatch': boto3.client('cloudwatch', **kwargs),
            'logs': boto3.client('logs', **kwargs),
        }
    except Exception as e:
        logger.error(f'Failed to assume role {role_arn} for tenant {tenant_id}: {e}')
        return None


def lambda_handler(event, context):
    """Entry point for EventBridge schedule or manual test trigger."""
    now_epoch = int(time.time())
    logger.info(f"Poller execution started for {API_NAME} [{STAGE_NAME}] at epoch {now_epoch}")

    # Skip multi-tenant loop if this is a per-tenant invocation
    if event.get('_single_tenant_mode'):
        # Use tenant-provided context
        now_epoch = int(time.time())
        # Override API_NAME and STAGE_NAME for this invocation from event
        api_id_override = event.get('api_id', '')
        stage_override = event.get('stage', STAGE_NAME)
        tenant_id_ctx = event.get('tenant_id', 'self')
        logger.info(f'Single-tenant mode for tenant {tenant_id_ctx}, api={api_id_override}, stage={stage_override}')
        # Fall through to existing detection logic below

    # Multi-tenant dispatch: if MULTI_TENANT_ENABLED and tenants exist, poll each one concurrently
    # A dispatched per-tenant invocation must not dispatch again, or every run fans out forever.
    if MULTI_TENANT_ENABLED and not event.get('_single_tenant_mode'):
        tenants = get_active_tenants()
        if tenants:
            logger.info(f'Multi-tenant mode: concurrently polling {len(tenants)} active tenant(s)')
            from concurrent.futures import ThreadPoolExecutor

            def dispatch_tenant(tenant):
                tid = tenant.get('tenant_id', 'unknown')
                role_arn = tenant.get('role_arn', '')
                ext_id = tenant.get('external_id', '')
                tenant_api_id = tenant.get('api_gateway_id', event.get('api_id', ''))
                tenant_stage = tenant.get('api_stage', STAGE_NAME)
                try:
                    cross_clients = get_cross_account_clients(role_arn, ext_id, tid)
                    if not cross_clients:
                        return {'tenant_id': tid, 'status': 'ROLE_ASSUME_FAILED'}
                    tenant_event = {
                        'api_id': tenant_api_id,
                        'stage': tenant_stage,
                        'tenant_id': tid,
                        'role_arn': role_arn,
                        'external_id': ext_id,
                        '_single_tenant_mode': True,  # skip multi-tenant loop in recursive call
                    }
                    lambda_client.invoke(
                        FunctionName=os.environ.get('AWS_LAMBDA_FUNCTION_NAME', 'guardrail-poller'),
                        InvocationType='Event',  # async
                        Payload=json.dumps(tenant_event),
                    )
                    return {'tenant_id': tid, 'status': 'DISPATCHED'}
                except Exception as e:
                    logger.error(f'Tenant {tid} dispatch failed: {e}')
                    return {'tenant_id': tid, 'status': 'DISPATCH_FAILED', 'error': str(e)}

            with ThreadPoolExecutor(max_workers=min(len(tenants), 10)) as executor:
                results = list(executor.map(dispatch_tenant, tenants))

            return {
                'statusCode': 200,
                'body': {'status': 'MULTI_TENANT_DISPATCHED', 'tenants': results},
            }

    # 0. Auto-Recovery: Check for active blocks that should be released
    _check_auto_recovery(now_epoch)

    # 1. Pull CloudWatch metrics
    timestamps, values = get_api_metric_data(API_NAME, STAGE_NAME, WINDOW_MINUTES)
    current_count, baseline, std_dev, z_score, delta, total_requests = compute_baseline_and_delta(values)

    # 2. Check Deployments heartbeat table
    recent_deploy, deploy_note, deployment_id = check_deploy_heartbeat(API_NAME, window_seconds=WINDOW_MINUTES * 60)

    # 3. Extract real unique callers and sample payloads from demo API CloudWatch logs
    #    Sample the same minute the metric evaluation is about, not an older slice of the window.
    sample_start_ms = sample_end_ms = None
    if timestamps:
        sample_start_ms = int(timestamps[0].timestamp() * 1000)
        sample_end_ms = sample_start_ms + 60 * 1000
    unique_caller_count, sample_payloads, unique_ips, all_extracted_ips, caller_paths = get_unique_callers_and_payloads(
        DEMO_TARGET_LOG_GROUP, window_minutes=WINDOW_MINUTES, start_ms=sample_start_ms, end_ms=sample_end_ms
    )

    # Calculate actual observed caller frequency distribution (No fake/assumed numbers)
    ip_counter = Counter(all_extracted_ips)
    total_observed_occurrences = len(all_extracted_ips)
    dominant_offender_ips = []

    # Diversity is measured inside the log sample. Dividing sampled callers by the full
    # metric count made every large surge look like a single caller once the sample capped out.
    caller_diversity_score = (
        round(len(ip_counter) / total_observed_occurrences, 4) if total_observed_occurrences > 0 else 1.0
    )

    if total_observed_occurrences > 0:
        for candidate_ip, count in ip_counter.most_common(5):
            if count / total_observed_occurrences >= DOMINANT_CALLER_SHARE:
                dominant_offender_ips.append(candidate_ip)

    # 4. Construct structured metric snapshot payload
    payload = {
        "timestamp": now_epoch,
        "resource": API_NAME,
        "stage": STAGE_NAME,
        "current_count_per_min": current_count,
        "baseline_count_per_min": baseline,
        "baseline_std_dev": std_dev,
        "z_score": z_score,
        "delta": delta,
        "unique_caller_count": unique_caller_count,
        "caller_diversity_score": caller_diversity_score,
        "sampled_request_count": total_observed_occurrences,
        "sample_payloads": sample_payloads,
        "total_requests_in_window": total_requests,
        "recent_deploy": recent_deploy,
        "deploy_note": deploy_note,
        "deployment_id": deployment_id,
        "data_points_count": len(values),
    }

    # 5. Structured log for monitoring
    logger.info(f"POLLER_CYCLE_RESULT: {json.dumps(payload)}")

    # 6. Deterministic Pre-Filter Execution Guard
    # Check volume floor
    if current_count < MINIMUM_VOLUME_FLOOR:
        logger.info(f"Volume ({current_count}) below safety floor ({MINIMUM_VOLUME_FLOOR}). Terminating cycle without Bedrock invocation.")
        return {
            "statusCode": 200,
            "body": {
                "status": "SKIPPED",
                "reason": f"Volume below safety floor ({current_count} < {MINIMUM_VOLUME_FLOOR})",
                "poller_payload": payload,
                "bedrock_invoked": False,
            },
        }

    # Check Z-score & moving average surge
    is_statistically_anomalous = (z_score >= Z_SCORE_THRESHOLD) or (current_count > 2 * baseline and baseline > 0)
    if not is_statistically_anomalous:
        logger.info(f"Telemetry inside normal variance bands (Z={z_score} < {Z_SCORE_THRESHOLD}). Circuit remains CLOSED ($0 Bedrock cost).")
        return {
            "statusCode": 200,
            "body": {
                "status": "DETERMINISTIC_PASS",
                "reason": "Within normal statistical variance",
                "poller_payload": payload,
                "bedrock_invoked": False,
            },
        }

    # --- NEW: Deterministic classification ---
    # Anomaly detected. Classify deterministically based on caller pattern.
    logger.info(f"ANOMALY DETECTED (count={current_count}, Z={z_score}, delta={delta}). Running deterministic classification...")

    # Only a caller measured at >= DOMINANT_CALLER_SHARE of the sample is ever auto-blocked.
    is_single_caller_dominant = len(dominant_offender_ips) > 0
    # Few callers but none dominant (e.g. a handful of workers): suspicious, never auto-blocked.
    is_low_diversity = (
        not is_single_caller_dominant
        and total_observed_occurrences > 0
        and caller_diversity_score < (1.0 - CALLER_DOMINANCE_THRESHOLD)
    )
    is_post_deploy = recent_deploy  # Recent deploy + spike = likely code bug

    if is_single_caller_dominant:
        target_block_ips = dominant_offender_ips
    elif is_low_diversity:
        target_block_ips = [ip for ip, _ in ip_counter.most_common(5)]  # for operator review only
    else:
        target_block_ips = []

    # --- NAT and Safe Harbor Protection Logic ---
    is_safe_harbor = any(is_ip_in_safe_harbor(ip) for ip in target_block_ips)
    
    # Calculate URI path cardinality (entropy) for the dominant candidate IP(s)
    # 500 users behind a NAT hit diverse paths (/items, /login, /cart, /reports)
    # A runaway loop hits 1 single endpoint continuously
    max_distinct_paths = max((len(caller_paths.get(ip, set())) for ip in target_block_ips), default=1)
    is_likely_nat = (max_distinct_paths >= 3)

    classification = "NORMAL"
    reason_parts = []

    if is_single_caller_dominant:
        if is_safe_harbor:
            classification = "SAFE_HARBOR_EXEMPT"
            reason_parts.append(f"Safe Harbor enterprise IP ({', '.join(target_block_ips)}) detected. Auto-block bypassed; routed to ApprovalQueue.")
        elif is_likely_nat:
            classification = "NAT_TRAFFIC_SUSPECTED"
            reason_parts.append(f"Likely corporate NAT: dominant IP {target_block_ips[0]} accessed {max_distinct_paths} distinct URI paths. Auto-block bypassed to preserve multi-user availability; routed to ApprovalQueue.")
        else:
            classification = "RUNAWAY"
            top_offender = dominant_offender_ips[0]
            top_count = ip_counter[top_offender]
            top_share = round((top_count / max(total_observed_occurrences, 1)) * 100, 1)
            reason_parts.append(
                f"Dominant caller {top_offender} drove {top_count}/{total_observed_occurrences} requests ({top_share}%)"
            )
    elif is_low_diversity:
        classification = "LOW_DIVERSITY_SUSPECTED"
        reason_parts.append(
            f"Low caller diversity without a dominant caller ({len(ip_counter)} callers across "
            f"{total_observed_occurrences} sampled requests). Auto-block bypassed; routed to ApprovalQueue."
        )

    if is_post_deploy and is_single_caller_dominant and classification == "RUNAWAY":
        reason_parts.append(f"Post-deploy spike correlated with caller anomaly (deploy note: {deploy_note})")

    if z_score > 5.0 and unique_caller_count <= 2 and classification == "RUNAWAY":
        reason_parts.append(f"Extreme Z-score ({z_score}) with very low caller diversity ({unique_caller_count} callers)")

    decision_reason = "; ".join(reason_parts) if reason_parts else f"Statistical anomaly (Z={z_score}) but healthy caller diversity ({unique_caller_count} callers) — likely organic surge"
    logger.info(f"DETERMINISTIC_CLASSIFICATION: {classification} — {decision_reason}")

    # 7. Act on classification
    remediation_result = None
    action_taken = "NONE"

    incident_id = f"inc-{now_epoch}"
    payload["incident_id"] = incident_id
    payload["classification"] = classification
    payload["decision_reason"] = decision_reason
    payload["source_ips"] = target_block_ips
    payload["is_safe_harbor"] = is_safe_harbor
    payload["is_likely_nat"] = is_likely_nat
    payload["distinct_paths_count"] = max_distinct_paths

    if classification == "RUNAWAY" and target_block_ips:
        logger.info(f"RUNAWAY detected. Invoking Remediator to block IPs: {target_block_ips}")
        try:
            rem_payload = {
                "action": "BLOCK",
                "incident_id": incident_id,
                "source_ips": target_block_ips,
                "resource": API_NAME,
                "stage": STAGE_NAME,
                "trigger_source": "auto_detection",
                "reason": decision_reason,
            }
            rem_resp = lambda_client.invoke(
                FunctionName=REMEDIATOR_FUNCTION_NAME,
                InvocationType="RequestResponse",
                Payload=json.dumps(rem_payload),
            )
            remediation_result = json.loads(rem_resp["Payload"].read().decode("utf-8"))
            action_taken = "IP_BLOCKED"
            logger.info(f"Remediation result: {remediation_result}")
        except Exception as e:
            logger.error(f"Failed to invoke Remediator: {e}", exc_info=True)
            action_taken = "BLOCK_FAILED"

    elif classification in ("SAFE_HARBOR_EXEMPT", "NAT_TRAFFIC_SUSPECTED", "LOW_DIVERSITY_SUSPECTED") and target_block_ips:
        logger.info(f"{classification}: Routing {target_block_ips} to ApprovalQueue instead of WAF block.")
        try:
            approval_table = ddb_client.Table(APPROVAL_QUEUE_TABLE)
            approval_table.put_item(
                Item={
                    "approval_id": incident_id,
                    "resource": API_NAME,
                    "stage": STAGE_NAME,
                    "timestamp": now_epoch,
                    "source_ips": target_block_ips,
                    "status": "PENDING_APPROVAL",
                    "reason": decision_reason,
                    "classification": classification,
                    "is_safe_harbor": is_safe_harbor,
                    "is_likely_nat": is_likely_nat,
                    "distinct_paths_count": max_distinct_paths,
                }
            )
            # Record in incidents table as PENDING_APPROVAL
            incidents_tbl = ddb_client.Table(INCIDENTS_TABLE)
            incidents_tbl.put_item(
                Item={
                    "incident_id": incident_id,
                    "timestamp": now_epoch,
                    "resource": API_NAME,
                    "environment": STAGE_NAME,
                    "classification": classification,
                    "action_taken": "PENDING_APPROVAL",
                    "source_ips": target_block_ips,
                    "decision_reason": decision_reason,
                    # Same shape the reasoner writes, so the dashboard shows real numbers
                    # for incidents that never reach Bedrock. DynamoDB rejects floats.
                    "metric_snapshot": {
                        "count": int(current_count),
                        "baseline": Decimal(str(baseline)),
                        "delta": Decimal(str(delta)),
                        "unique_callers": int(unique_caller_count),
                        "total_requests": int(total_requests),
                    },
                    "is_safe_harbor": is_safe_harbor,
                    "is_likely_nat": is_likely_nat,
                    "distinct_paths_count": max_distinct_paths,
                }
            )
            action_taken = "PENDING_APPROVAL"
        except Exception as e:
            logger.error(f"Failed to route to ApprovalQueue: {e}", exc_info=True)
            action_taken = "QUEUE_FAILED"

    # 8. Optional Bedrock enrichment (non-blocking, fire-and-forget)
    enrichment_result = None
    if BEDROCK_ENRICHMENT_ENABLED and classification == "RUNAWAY":
        try:
            logger.info(f"Invoking Reasoner for enrichment of {incident_id} (non-blocking)...")
            enrichment_resp = lambda_client.invoke(
                FunctionName=REASONER_FUNCTION_NAME,
                InvocationType="Event",  # async, fire-and-forget
                Payload=json.dumps(payload),
            )
            logger.info(f"Reasoner enrichment invoked asynchronously (StatusCode={enrichment_resp.get('StatusCode')})")
        except Exception as e:
            logger.warning(f"Reasoner enrichment failed (non-critical): {e}")

    return {
        "statusCode": 200,
        "body": {
            "status": "ANOMALY_EVALUATED",
            "classification": classification,
            "decision_reason": decision_reason,
            "action_taken": action_taken,
            "remediation_result": remediation_result,
            "poller_payload": payload,
            "bedrock_enrichment": "invoked" if (BEDROCK_ENRICHMENT_ENABLED and classification == "RUNAWAY") else "skipped",
        },
    }
