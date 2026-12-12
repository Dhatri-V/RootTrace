# ---------- Object storage: uploaded log files and archived RCA reports in S3 ----------
# The database keeps metadata and findings; large write-once files live in S3.
# Tasks reach S3 through a gateway VPC endpoint (free), so this traffic never crosses the internet.

resource "aws_s3_bucket" "data" {
  bucket_prefix = "${local.name}-data-"
  force_destroy = true # demo stack: terraform destroy removes stored logs and reports too
}

resource "aws_s3_bucket_public_access_block" "data" {
  bucket                  = aws_s3_bucket.data.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "data" {
  bucket = aws_s3_bucket.data.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "data" {
  bucket = aws_s3_bucket.data.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_versioning" "data" {
  bucket = aws_s3_bucket.data.id
  versioning_configuration { status = "Enabled" } # recover from accidental overwrite or delete
}

resource "aws_s3_bucket_lifecycle_configuration" "data" {
  bucket = aws_s3_bucket.data.id
  rule {
    id     = "raw-logs"
    status = "Enabled"
    filter { prefix = "datasets/" }
    transition {
      days          = 30
      storage_class = "STANDARD_IA"
    }
    expiration { days = 90 }
    noncurrent_version_expiration { noncurrent_days = 7 }
  }
  rule {
    id     = "reports"
    status = "Enabled"
    filter { prefix = "reports/" }
    transition {
      days          = 30
      storage_class = "STANDARD_IA"
    }
    noncurrent_version_expiration { noncurrent_days = 7 }
  }
}

resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.main.id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.public.id]
  tags              = { Name = "${local.name}-s3" }
}

# Least privilege: the API only writes uploads; the worker reads uploads and writes reports.
resource "aws_iam_role_policy" "api_storage" {
  name = "store-uploads"
  role = aws_iam_role.api.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "s3:PutObject", Resource = "${aws_s3_bucket.data.arn}/datasets/*" }]
  })
}

resource "aws_iam_role_policy" "worker_storage" {
  name = "read-uploads-write-reports"
  role = aws_iam_role.worker.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "s3:GetObject", Resource = "${aws_s3_bucket.data.arn}/datasets/*" },
      { Effect = "Allow", Action = "s3:PutObject", Resource = "${aws_s3_bucket.data.arn}/reports/*" },
    ]
  })
}
