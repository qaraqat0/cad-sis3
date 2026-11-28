"""SIS 3 / Practice 8 order API: publishes an OrderCreated domain event to SNS.

GET  /health          -> 200 ok (ALB health check, not logged, not traced)
GET  /                -> which task answered and which commit it runs
POST /orders          -> publish OrderCreated with a new eventId
POST /orders?id=X     -> publish with a fixed eventId X (to demo deduplication)

Observability (week 13):
* every request writes ONE structured JSON log line that is also a CloudWatch
  Embedded Metric Format (EMF) record -> custom metrics in namespace CAD/Orders
  (dimensions: Service, Route) without any PutMetricData call;
* a correlation id is taken from X-Correlation-Id or created here, returned to the
  client, logged on every line and sent to SNS as a message attribute;
* X-Ray tracing (TRACING_ENABLED=true): one segment per request, the boto3 SNS call
  becomes a subsegment, and the trace header travels on to SNS -> SQS -> Lambda.
"""
import datetime
import json
import os
import socket
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import boto3

TOPIC_ARN = os.environ["TOPIC_ARN"]
APP_ENV = os.environ.get("APP_ENV", "dev")
APP_VERSION = os.environ.get("APP_VERSION", "local")  # image tag = git commit SHA
SERVICE = os.environ.get("SERVICE_NAME", "sis3-app")
METRIC_NAMESPACE = os.environ.get("METRIC_NAMESPACE", "CAD/Orders")
TRACING = os.environ.get("TRACING_ENABLED", "false").lower() == "true"
HOST = socket.gethostname()

if TRACING:  # patch boto3 BEFORE the client is created
    from aws_xray_sdk.core import patch, xray_recorder
    from aws_xray_sdk.core.models.trace_header import TraceHeader
    from aws_xray_sdk.ext.util import calculate_sampling_decision

    xray_recorder.configure(service=SERVICE, context_missing="LOG_ERROR", plugins=("ECSPlugin",))
    patch(["boto3"])

sns = boto3.client("sns", region_name=os.environ.get("AWS_REGION", "us-east-1"))


def log(level="INFO", msg="", **kw):
    """One JSON object per line -> queryable fields in CloudWatch Logs Insights."""
    print(json.dumps({"level": level, "msg": msg, "service": SERVICE, "env": APP_ENV,
                      "version": APP_VERSION[:7], **kw}), flush=True)


def emf(route, status, latency_ms, **fields):
    """Request log line in EMF: CloudWatch extracts Requests, Errors5xx and LatencyMs."""
    level = "ERROR" if status >= 500 else ("WARN" if status >= 400 else "INFO")
    record = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": METRIC_NAMESPACE,
                "Dimensions": [["Service", "Route"]],
                "Metrics": [
                    {"Name": "Requests", "Unit": "Count"},
                    {"Name": "Errors5xx", "Unit": "Count"},
                    {"Name": "LatencyMs", "Unit": "Milliseconds"},
                ],
            }],
        },
        "level": level, "msg": "request", "service": SERVICE, "env": APP_ENV,
        "version": APP_VERSION[:7], "Service": SERVICE, "Route": route, "route": route,
        "status": status, "Requests": 1, "Errors5xx": 1 if status >= 500 else 0,
        "LatencyMs": round(latency_ms, 2), "latencyMs": round(latency_ms, 2), "task": HOST,
        **fields,
    }
    print(json.dumps(record), flush=True)


class Handler(BaseHTTPRequestHandler):
    # ---------- helpers ----------
    def _begin(self, method):
        self._t0 = time.perf_counter()
        self._path = urlparse(self.path).path
        # bounded set of Route values: every new dimension value is a new billed metric
        known = self._path in ("/", "/orders", "/health")
        self._route = f"{method} {self._path if known else 'other'}"
        self._cid = self.headers.get("X-Correlation-Id") or str(uuid.uuid4())
        self._segment = None
        if TRACING and self._path != "/health":
            header = TraceHeader.from_header_str(self.headers.get("X-Amzn-Trace-Id"))
            decision = calculate_sampling_decision(
                trace_header=header, recorder=xray_recorder,
                sampling_req={"host": self.headers.get("Host"), "method": method,
                              "path": self._path, "service": SERVICE})
            if decision in ("0", "1"):  # a header can carry Sampled=0/1 as text
                decision = int(decision)
            self._segment = xray_recorder.begin_segment(
                name=SERVICE, traceid=header.root, parent_id=header.parent, sampling=decision)
            self._segment.put_http_meta("method", method)
            self._segment.put_http_meta("url", self._path)
            self._segment.put_annotation("correlationId", self._cid)

    def _trace_id(self):
        seg = self._segment
        return seg.trace_id if seg is not None and getattr(seg, "sampled", False) else None

    def _send(self, code, body, ctype="application/json", **log_fields):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Correlation-Id", self._cid)
        self.end_headers()
        self.wfile.write(data)
        if self._path != "/health":  # health checks: 2 targets x every 10 s, not worth logging
            emf(self._route, code, (time.perf_counter() - self._t0) * 1000,
                correlationId=self._cid, traceId=self._trace_id(), **log_fields)
        if self._segment is not None:
            self._segment.put_http_meta("status", code)
            if code >= 500:
                self._segment.add_fault_flag()
            xray_recorder.end_segment()

    # ---------- routes ----------
    def do_GET(self):
        self._begin("GET")
        if self._path == "/health":
            return self._send(200, "ok", "text/plain")
        if self._path == "/":
            return self._send(200, {"service": "sis3-orders", "env": APP_ENV,
                                    "version": APP_VERSION, "task": HOST})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        self._begin("POST")
        if self._path != "/orders":
            return self._send(404, {"error": "not found"})
        qs = parse_qs(urlparse(self.path).query)
        event_id = qs.get("id", [str(uuid.uuid4())])[0]
        event = {
            "eventId": event_id,
            "type": "OrderCreated",
            "orderId": event_id,
            "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "producer": HOST,
        }
        try:
            resp = sns.publish(
                TopicArn=TOPIC_ARN,
                Message=json.dumps(event),
                # correlation id travels as a message attribute (raw delivery keeps it for SQS)
                MessageAttributes={"correlationId": {"DataType": "String", "StringValue": self._cid}},
            )
        except Exception as e:  # SNS down / no permission -> 500, logged with its type
            return self._send(500, {"error": "could not publish order", "correlationId": self._cid},
                              eventId=event_id, errorType=type(e).__name__, error=str(e)[:300])
        return self._send(202, {"accepted": True, "eventId": event_id, "correlationId": self._cid},
                          eventId=event_id, snsMessageId=resp["MessageId"])

    def log_message(self, fmt, *args):  # replaced by the structured request line in _send
        pass


if __name__ == "__main__":
    log(msg="start", task=HOST, tracing=TRACING)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
