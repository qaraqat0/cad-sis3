# SIS 3: Reproducible container + messaging stack (CloudFormation)

Everything is defined as code. The console is only used for looking.

## Architecture

```
Client ──HTTP──▶ ALB ──▶ ECS Fargate service (2 tasks, ARM64, image from ECR)
                              │  POST /orders  (task role: sns:Publish only)
                              ▼
                     SNS topic  "OrderCreated" (domain event)
                              │  raw message delivery
                              ▼
                     SQS queue ──(after 5 receives)──▶ DLQ (14 days)
                              │
                              ▼
                     Lambda consumer (idempotent)
                              │  conditional PutItem on eventId
                              ▼
                     DynamoDB "processed-events"
```

| Stack | Template | Contents |
|---|---|---|
| `<p>-network` | `templates/network.yaml` | VPC, 2 public subnets in 2 AZs, IGW, route table, ALB SG, task SG |
| `<p>-messaging` | `templates/messaging.yaml` | SNS topic, SQS queue + DLQ (maxReceiveCount 5), Lambda consumer, DynamoDB dedup table, log group |
| `<p>-ecr` | `templates/ecr.yaml` | ECR repo: immutable tags, scan on push, lifecycle policy (keep last 5) |
| `<p>-app` | `templates/app.yaml` | ALB, target group (ip), ECS cluster, task definition, service, execution role, task role, log group |

Stacks are linked by **CloudFormation exports** prefixed with the project name, so a second copy never collides with the first.

## Requirements → where they are

| Requirement | Where |
|---|---|
| SQS queue with DLQ and maxReceiveCount | `messaging.yaml` → `OrdersQueue.RedrivePolicy` |
| Domain event through SNS | `OrdersTopic`, published by the app on `POST /orders` |
| Idempotent consumer, deduplication key | `eventId`; `ConditionExpression: attribute_not_exists(eventId)` |
| ECR: immutable tags, lifecycle policy | `ecr.yaml` |
| ECS Fargate behind ALB, two separate roles | `app.yaml` → `ExecutionRole` (pull image, write logs) and `TaskRole` (only `sns:Publish` on our topic) |
| Logs in CloudWatch with retention | `/ecs/<p>-app` and `/aws/lambda/<p>-consumer`, 7 days |
| Parameters for the environment | `ProjectName`, `Environment`, `ImageTag`, `DesiredCount`, `LogRetentionDays` |
| No secrets in the template | none. The task gets AWS access through its IAM role, not keys |

## Deploy (one command)

Prerequisites: AWS CLI v2 logged in, Docker running, region `us-east-1`.

```bash
./deploy.sh            # project name "sis3"
```

The script deploys the network, messaging and ECR stacks, builds and pushes the image tagged with the git commit, then deploys the app stack. It prints the app URL at the end.

### Reproducibility test (second copy)

```bash
git clone <repo-url> sis3-clean && cd sis3-clean
./deploy.sh sis3-copy
```

## Smoke test

```bash
URL=$(aws cloudformation describe-stacks --stack-name sis3-app \
  --query "Stacks[0].Outputs[?OutputKey=='AppUrl'].OutputValue" --output text)

curl $URL/                                  # which task answered
curl -X POST "$URL/orders"                  # new event
curl -X POST "$URL/orders?id=order-42"      # fixed eventId
curl -X POST "$URL/orders?id=order-42"      # same id again -> duplicate_skipped

aws logs tail /aws/lambda/sis3-consumer --since 10m
aws dynamodb scan --table-name sis3-processed-events --select COUNT
```

DLQ test (message without `eventId`, fails 5 times, then lands in the DLQ):

```bash
TOPIC=$(aws cloudformation describe-stacks --stack-name sis3-messaging \
  --query "Stacks[0].Outputs[?OutputKey=='TopicArn'].OutputValue" --output text)
aws sns publish --topic-arn $TOPIC --message '{"type":"Broken"}'
# wait about 10 minutes (5 receives x 120 s visibility timeout)
aws sqs get-queue-attributes --queue-url $(aws sqs get-queue-url --queue-name sis3-orders-dlq --query QueueUrl --output text) \
  --attribute-names ApproximateNumberOfMessages
```

## Validate before deploy

```bash
pip install cfn-lint checkov
cfn-lint templates/*.yaml
checkov -d templates --framework cloudformation --quiet
```

## Clean up

```bash
./destroy.sh            # or ./destroy.sh sis3-copy
```

Deletes app → ecr → messaging → network. The ECR repo is emptied automatically (`EmptyOnDelete`).

## CI/CD (Practice 7): GitHub Actions + OIDC

Every push to `main` runs `.github/workflows/deploy.yml`:

1. **test** (no AWS access): `cfn-lint templates/*.yaml` and `python -m unittest discover -s app` (SNS is mocked).
2. **deploy** (GitHub Environment `production`, native ARM64 runner):
   OIDC → `gha-deploy-sis3` → deploy network / messaging / ECR stacks → build the image tagged with the **full commit SHA** → push to ECR → gate on zero CRITICAL scan findings → deploy `sis3-app` with `ImageTag=$GITHUB_SHA` (new task definition revision) → smoke test: the ALB must answer `"version": "<sha>"`.

No AWS keys are stored in GitHub. The deploy role can only push to `sis3-app` in ECR and hand templates to CloudFormation; CloudFormation creates the resources as `cfn-exec-sis3`.

### One-time setup

1. Get the numeric ids: open `https://api.github.com/repos/qaraqat0/cad-sis3` → top-level `id` (repo) and `owner.id`.
2. CloudFormation → Create stack → upload `templates/github-oidc.yaml`, stack name **`gha-oidc-sis3`** (must not start with `sis3-`), fill both ids, tick the IAM acknowledgement.
3. Copy output `DeployRoleArn` to GitHub → Settings → Secrets and variables → Actions → **Variables** → `DEPLOY_ROLE_ARN`.

Trust policy condition (immutable subject format for repos created after 15 Jul 2026):

```
token.actions.githubusercontent.com:aud = sts.amazonaws.com
token.actions.githubusercontent.com:sub = repo:qaraqat0@<ownerId>/cad-sis3@<repoId>:environment:production
```

### Teardown

Actions → **destroy** → Run workflow → type `sis3`. Then (optionally) delete the `gha-oidc-sis3` stack.

## Observability (Practice 8, week 13)

Stack **`sis3-observability`** (`templates/observability.yaml`) is deployed by the pipeline after the app stack. It needs the repository variable **`ALERT_EMAIL`**.

| Signal | How | Where |
|---|---|---|
| Custom metrics | Embedded Metric Format (EMF) in the JSON log lines, no `PutMetricData` | Namespace **`CAD/Orders`**: app `Requests`, `Errors5xx`, `LatencyMs` (dims `Service`, `Route`); consumer `Processed`, `Duplicates`, `ProcessingErrors`, `ProcessingLatency` (dim `Service`) |
| Structured logs | one JSON object per line: `level`, `msg`, `service`, `route`, `status`, `latencyMs`, `correlationId`, `traceId`, `errorType` | `/ecs/sis3-app`, `/aws/lambda/sis3-consumer` (retention 7 days) |
| Correlation ID | `X-Correlation-Id` header or a new UUID at the API; returned to the client; sent as SNS **message attribute** `correlationId` (raw delivery keeps it as an SQS message attribute); logged by the consumer and stored in DynamoDB | `app/app.py`, `messaging.yaml` |
| Tracing | ECS: X-Ray SDK (boto3 patched) + X-Ray daemon sidecar; Lambda: `TracingConfig: Active`. Path: client → sis3-app → SNS → SQS → sis3-consumer | X-Ray → Trace map |
| Alarms → SNS e-mail | `sis3-dlq-not-empty` (DLQ ≥ 1), `sis3-consumer-errors` (ProcessingErrors ≥ 1/min), `sis3-alb-5xx` (target + ELB 5xx ≥ 5/min) | topic `sis3-alerts` |
| Dashboard | `sis3-ops`: alarm status on top, then traffic / errors / latency / saturation rows, latest-errors log table, 3 h default range | exported JSON: [`dashboards/sis3-ops.json`](dashboards/sis3-ops.json) |

### Saved Logs Insights queries

`sis3/errors-by-type` (app + consumer):

```
fields @timestamp, service, errorType
| filter level = "ERROR"
| stats count(*) as errors by service, errorType
| sort errors desc
```

`sis3/p95-latency-per-route` (app):

```
filter msg = "request"
| stats count(*) as requests, pct(latencyMs, 95) as p95_ms, avg(latencyMs) as avg_ms, sum(Errors5xx) as errors_5xx by route
| sort p95_ms desc
```

`sis3/follow-one-correlation-id` (app + consumer):

```
fields @timestamp, @log, service, msg, route, status, result, eventId, traceId
| filter correlationId = "PASTE-CORRELATION-ID"
| sort @timestamp asc
```

### Demo / test commands

```bash
URL=$(aws cloudformation describe-stacks --stack-name sis3-app \
  --query "Stacks[0].Outputs[?OutputKey=='AppUrl'].OutputValue" --output text)

# traffic
for i in $(seq 1 30); do curl -s -X POST "$URL/orders" >/dev/null; curl -s "$URL/" >/dev/null; done
curl -si -X POST "$URL/orders" -H "X-Correlation-Id: demo-123"     # correlation id is echoed back

# failure: a broken event -> consumer-errors alarm in ~1-2 min, DLQ alarm after ~10 min
TOPIC=$(aws cloudformation describe-stacks --stack-name sis3-messaging \
  --query "Stacks[0].Outputs[?OutputKey=='TopicArn'].OutputValue" --output text)
aws sns publish --topic-arn "$TOPIC" --message '{"type":"Broken"}' \
  --message-attributes '{"correlationId":{"DataType":"String","StringValue":"broken-1"}}'
```

Temporary 100 % sampling for `/orders` during the demo (delete afterwards):

```bash
aws xray create-sampling-rule --sampling-rule '{"RuleName":"sis3-orders-all","Priority":100,"ReservoirSize":1,"FixedRate":1.0,
  "URLPath":"/orders*","Host":"*","HTTPMethod":"*","ServiceName":"sis3-app","ServiceType":"*","ResourceARN":"*","Version":1}'
aws xray delete-sampling-rule --rule-name sis3-orders-all
```

Export the dashboard JSON into the repository:

```bash
aws cloudwatch get-dashboard --dashboard-name sis3-ops --query DashboardBody --output text \
  | python3 -m json.tool > dashboards/sis3-ops.json
```

### Why the X-Ray SDK and not OpenTelemetry

The X-Ray SDKs and daemon are in maintenance mode since 25 Feb 2026 (end of support 25 Feb 2027). The course accepts either path for SIS 4; the SDK + daemon sidecar was the smallest change to this plain `http.server` app. The follow-up is ADOT / OpenTelemetry with the collector replacing the daemon; span and annotation concepts map one to one.

## SIS 4 (week 14): operations and cost

* Pipeline (Practice 7) deploys everything, including the observability stack, on every push to `main`.
* Observability (Practice 8, section above): EMF metrics, structured JSON logs with correlation id, X-Ray traces, 3 alarms → SNS e-mail, dashboard `sis3-ops`.
* Cost estimate (per-request method + fixed monthly cost): [`docs/cost-estimate.md`](docs/cost-estimate.md).
* Cost per environment: all stacks carry `Project`, `Environment`, `Owner` tags; activate them under Billing → Cost allocation tags.

Outage test for the `sis3-alb-5xx` alarm (no healthy targets → ELB 503):

```bash
aws ecs update-service --cluster sis3-cluster --service sis3-svc --desired-count 0 >/dev/null
for i in $(seq 1 150); do curl -s -o /dev/null -w "%{http_code}\n" "$URL/"; sleep 1; done | sort | uniq -c
aws ecs update-service --cluster sis3-cluster --service sis3-svc --desired-count 2 >/dev/null
```
