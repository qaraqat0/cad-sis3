# SIS 4 — cost estimate (us-east-1, on-demand, list prices Nov 2026, before Free Tier)

Method from the Week 13 lecture (slide 28): list every service on the request path, units per request,
unit price, multiply; then add the fixed monthly costs (slide 27). Environment: `prod` (tags
`Project=sis3`, `Environment=prod`, `Owner=imangali` on every stack).

## 1. Variable cost — one `POST /orders` (order accepted and processed)

| Service on the path | Units per order | Unit price | USD per 1,000,000 orders |
|---|---|---|---|
| ALB (LCU: new connections / processed bytes) | 1 request, ~1 KB | $0.008 per LCU-hour (25 new conn/s = 1 LCU) | 0.09 |
| SNS publish (to SQS: delivery free) | 1 publish | $0.50 / M | 0.50 |
| SQS (receive + delete, batch up to 10) | ≤ 2 requests | $0.40 / M | 0.80 |
| Lambda requests | ≤ 1 invocation | $0.20 / M | 0.20 |
| Lambda duration (Arm, 128 MB, ~50 ms) | 0.00625 GB-s | $0.0000133334 / GB-s | 0.08 |
| DynamoDB on-demand write (item < 1 KB) | 1 WRU | $0.625 / M | 0.63 |
| CloudWatch Logs ingestion (app line ~0.7 KB + consumer line ~0.7 KB + Lambda START/END/REPORT ~0.4 KB) | ~1.8 KB | $0.50 / GB | 0.90 |
| X-Ray traces (5 % sampled, app + linked Lambda trace) | 0.1 trace | $5.00 / M recorded | 0.50 |
| EMF custom metrics | 0 (no API call, metrics extracted from the log line) | — | 0.00 |
| **Total** | | | **≈ 3.70** |

≈ **$0.0000037 per order**. Observability (logs + traces) is $1.40 of $3.70 ≈ 38 %.

Caveat (slide 18): the default X-Ray rule is *1 request/s + 5 %*. At course-project traffic (< 1 req/s)
almost every request is traced: ~2 traces per order → **$10 per million** instead of $0.50. The first
100,000 traces per month are free, so for us it is $0, but in production I would set the reservoir to 0
for `/orders` or use a fixed 5 %.

## 2. Fixed monthly cost — bills while nobody uses it (730 h)

| Resource | Rate | Monthly USD |
|---|---|---|
| Application Load Balancer (hourly part) | $0.0225 / h | 16.43 |
| Fargate, 2 tasks × (0.25 vCPU + 0.5 GB), Arm | $0.03238 / vCPU-h + $0.00356 / GB-h | 14.42 |
| Public IPv4: 2 ALB nodes + 2 tasks | $0.005 / h each | 14.60 |
| CloudWatch custom metrics: 10 (6 app: 3 metrics × 2 routes, 4 consumer) | $0.30 / metric-month | 3.00 |
| CloudWatch alarms: 3 standard | $0.10 / alarm-month | 0.30 |
| Dashboard sis3-ops | first 3 dashboards free | 0.00 |
| SQS empty long polls by the Lambda event source (~0.6 M/month) | $0.40 / M (first 1 M free) | 0.26 |
| ECR storage (≤ 5 images × ~65 MB, lifecycle rule) | $0.10 / GB-month | 0.03 |
| CloudWatch Logs storage (7-day retention) | $0.03 / GB-month | < 0.01 |
| **Total fixed** | | **≈ 49.04** |

## 3. Monthly total for one environment

| Orders per month | Variable | Fixed | Total |
|---|---|---|---|
| 100,000 | 0.37 | 49.04 | **≈ 49.41** |
| 1,000,000 | 3.70 | 49.04 | **≈ 52.74** |
| 10,000,000 | 37.00 | 49.04 + scale-out | **≈ 86+** |

Fixed costs dominate: 99 % of the bill at 100,000 orders. The biggest levers are therefore not in the code:
(1) tear down outside demos (IaC: `destroy` workflow, redeploy in ~10 min); (2) public IPv4 costs as much as
the two Fargate tasks — private subnets need a NAT gateway ($32.85) or interface endpoints (~$7.30 each per AZ),
both dearer at this size, so I keep public IPs with a strict security group; (3) for this traffic an HTTP API +
Lambda front end (slide 28: ≈ $3.83 per million, no hourly cost) would remove ALB, Fargate and IPv4 (~$45/month).

## 4. Cost per environment

Every stack is deployed by the pipeline with `--tags Project=sis3 Environment=prod Owner=imangali`;
CloudFormation propagates stack tags to the resources that support tags. After the keys are activated as
**cost allocation tags** (Billing → Cost allocation tags), Cost Explorer → *Group by: Tag Environment* shows the
cost of `prod` separately (tags apply only to costs after activation; data appears within 24 h).
A second environment (`Environment=dev`, `ProjectName=sis3-dev`) would add the same fixed ≈ $49/month.
