# Deploying CloudRCA as microservices

Three services built from one `Dockerfile`:

| Service | Command | Talks to |
|---|---|---|
| `api` | `cloudrca-api` (queue mode) | PostgreSQL, SQS (send) |
| `worker` | `cloudrca-worker` | SQS (receive), PostgreSQL, JCode → LLM provider |
| `dashboard` | `streamlit run streamlit_app.py` | `api` |

Queue mode turns on when `CLOUDRCA_JOB_QUEUE_URL` is set: the API stores the job and sends its ID to the queue, and a worker runs it. Without that variable everything runs in one process, as before. `CLOUDRCA_DATABASE_URL` switches the job store from the local SQLite file to PostgreSQL.

## 1. Run the microservices locally (Docker)

Needs Docker Desktop running and a `.env` in the repository root.

```bash
export JCODE_SHA256=<sha256 of jcode-linux-aarch64.tar.gz from the v0.88.0 SHA256SUMS>
docker compose -f deployment/compose.yaml up --build
```

- Dashboard: http://localhost:8600
- API docs: http://localhost:8100/docs

Postgres and ElasticMQ (an SQS-compatible queue) stand in for RDS and SQS. The worker reads LLM keys from `.env` at runtime; they are never copied into an image.

## 2. Deploy to AWS (trimmed demo stack)

Creates in one region: VPC (2 public + 2 isolated subnets, no NAT gateway), ALB, ECS Fargate cluster (API and dashboard on Fargate, worker on Fargate Spot, ARM64), ECR repositories, SQS queue + dead-letter queue, RDS PostgreSQL `db.t4g.micro` single-AZ, Secrets Manager, CloudWatch logs and a failed-jobs alarm.

1. An AWS CLI profile that can create these resources, named `cloudrca-deploy` (or set `AWS_PROFILE`). The read-only collector profile cannot deploy.
2. `deployment/terraform/terraform.tfvars` (gitignored):
   ```hcl
   allowed_cidr = "<your public IP>/32"
   ```
3. Deploy (Terraform shows the plan and asks before each apply):
   ```bash
   JCODE_SHA256=<sha> deployment/deploy.sh
   ```
4. Store the OpenRouter key in Secrets Manager. Until it exists the worker cannot start:
   ```bash
   aws secretsmanager put-secret-value --profile cloudrca-deploy --secret-id cloudrca/openrouter-api-key --secret-string "$OPENROUTER_API_KEY"
   aws ecs update-service --profile cloudrca-deploy --cluster cloudrca --service worker --force-new-deployment
   ```
5. Open the `app_url` output. The browser console is at `/ui/`.

**Tear it all down after the demo** (it costs money every hour it runs):

```bash
cd deployment/terraform && terraform destroy -var aws_profile=cloudrca-deploy
```

### Differences from the full design

| Full design | Trimmed demo | Why |
|---|---|---|
| Tasks in private subnets behind a NAT gateway | Tasks in public subnets with public IPs; security groups only admit the ALB | A NAT gateway costs more per day than the rest of the stack |
| RDS Multi-AZ | Single-AZ | Halves the database cost; one AZ outage takes the database down |
| HTTPS with an ACM certificate | HTTP, limited to your IP | A certificate needs a domain name |
| Cross-region DR copies | None | Out of scope for a demo |

The Terraform state file holds the generated database password. It stays on your machine and is gitignored; do not commit or share it.
