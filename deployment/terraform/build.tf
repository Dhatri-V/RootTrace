# ---------- Image builds inside AWS: CodeBuild (ARM) builds the three images from a source zip in S3 and pushes them to ECR. ----------
# Only the small source zip leaves the laptop, so slow home uploads are not a problem.

resource "aws_s3_bucket" "build_source" {
  bucket_prefix = "${local.name}-build-source-"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "build_source" {
  bucket                  = aws_s3_bucket.build_source.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "build_source" {
  bucket = aws_s3_bucket.build_source.id
  rule {
    id     = "expire-old-sources"
    status = "Enabled"
    filter {}
    expiration { days = 7 }
  }
}

resource "aws_cloudwatch_log_group" "build" {
  name              = "/codebuild/${local.name}-images"
  retention_in_days = 7
}

resource "aws_iam_role" "build" {
  name = "${local.name}-image-build"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "codebuild.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "build" {
  name = "build-and-push"
  role = aws_iam_role.build.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = "${aws_s3_bucket.build_source.arn}/*" },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.build.arn}:*" },
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
          "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer",
        ]
        Resource = [for repository in aws_ecr_repository.service : repository.arn]
      },
    ]
  })
}

resource "aws_codebuild_project" "images" {
  name          = "${local.name}-images"
  service_role  = aws_iam_role.build.arn
  build_timeout = 60

  source {
    type      = "S3"
    location  = "${aws_s3_bucket.build_source.bucket}/source.zip"
    buildspec = <<-YAML
      version: 0.2
      env:
        variables:
          DOCKER_BUILDKIT: "1"
      phases:
        pre_build:
          commands:
            - aws ecr get-login-password --region $AWS_REGION | docker login --username AWS --password-stdin $REGISTRY
        build:
          commands:
            - |
              for service in api worker dashboard; do
                docker build -f deployment/Dockerfile --target $service -t $REGISTRY/${local.name}-$service:$IMAGE_TAG .
                docker push $REGISTRY/${local.name}-$service:$IMAGE_TAG
              done
    YAML
  }

  artifacts { type = "NO_ARTIFACTS" }

  environment {
    type            = "ARM_CONTAINER"
    compute_type    = "BUILD_GENERAL1_SMALL"
    image           = "aws/codebuild/amazonlinux-aarch64-standard:3.0"
    privileged_mode = true # needed to run Docker inside the build
    environment_variable {
      name  = "REGISTRY"
      value = split("/", aws_ecr_repository.service["api"].repository_url)[0]
    }
    environment_variable {
      name  = "IMAGE_TAG"
      value = var.image_tag
    }
  }

  logs_config {
    cloudwatch_logs { group_name = aws_cloudwatch_log_group.build.name }
  }
}
