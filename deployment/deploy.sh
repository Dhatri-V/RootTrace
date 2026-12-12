#!/usr/bin/env bash
# Build the three service images inside AWS (CodeBuild) and roll out the stack with Terraform.
# Only a small source zip is uploaded, so this works on slow connections.
# Usage (from anywhere):  AWS_PROFILE=cloudrca-deploy deployment/deploy.sh
# Terraform shows its plan and asks before creating or changing anything.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
repo_root="$(cd "$here/.." && pwd)"
profile="${AWS_PROFILE:-cloudrca-deploy}"
tag="$(git -C "$repo_root" rev-parse --short HEAD)"
tf_vars=(-var "aws_profile=$profile" -var "image_tag=$tag")

cd "$here/terraform"
terraform init -input=false
echo "Step 1/4: create the image repositories and the CodeBuild project"
terraform apply "${tf_vars[@]}" \
  -target=aws_ecr_repository.service -target=aws_codebuild_project.images \
  -target=aws_s3_bucket_public_access_block.build_source -target=aws_s3_bucket_lifecycle_configuration.build_source

region="$(terraform output -raw region 2>/dev/null || echo "${AWS_REGION:-ap-southeast-2}")"
bucket="$(terraform state show -no-color aws_s3_bucket.build_source | awk -F'"' '/^ *bucket  *=/{print $2; exit}')"

echo "Step 2/4: upload the source zip"
zip_file="$(mktemp -d)/source.zip"
git -C "$repo_root" ls-files -co --exclude-standard -- pyproject.toml uv.lock README.md src backend/src config \
  streamlit_app.py .streamlit deployment/Dockerfile .dockerignore | (cd "$repo_root" && zip -q "$zip_file" -@)
aws s3 cp "$zip_file" "s3://$bucket/source.zip" --profile "$profile" --region "$region" --only-show-errors

echo "Step 3/4: build and push images in CodeBuild (tag $tag)"
build_id="$(aws codebuild start-build --project-name cloudrca-images --profile "$profile" --region "$region" \
  --environment-variables-override "name=IMAGE_TAG,value=$tag" --query build.id --output text)"
while true; do
  status="$(aws codebuild batch-get-builds --ids "$build_id" --profile "$profile" --region "$region" --query 'builds[0].buildStatus' --output text)"
  [ "$status" != "IN_PROGRESS" ] && break
  sleep 20
done
[ "$status" = "SUCCEEDED" ] || { echo "Image build $build_id ended with $status; see /codebuild/cloudrca-images logs"; exit 1; }

echo "Step 4/4: create or update everything else"
terraform apply "${tf_vars[@]}"
echo "Dashboard: $(terraform output -raw app_url)"
