#!/usr/bin/env bash
# Build the linux/arm64 image, push it to ECR and deploy the CloudFormation stack.
#
#   ./deploy/deploy.sh                       # new gateway (default)
#   RUNTIME_PLATFORM=V1 ./deploy/deploy.sh   # original runtime and stateless new gateway
#   EXISTING_GATEWAY_ID=my-gw-abc123 EXISTING_GATEWAY_ROLE_NAME=my-gw-role ./deploy/deploy.sh
#   ./deploy/deploy.sh --print-policy        # print the least-privilege IAM policy for the deployer
#
# Requires: AWS CLI v2, docker with buildx and linux/arm64 support (native arm64, or QEMU binfmt).
set -euo pipefail
cd "$(dirname "$0")/.."

REGION=${AWS_REGION:-us-east-1}
STACK=${STACK_NAME:-webfetch-mcp}
REPO=${ECR_REPOSITORY:-webfetch-mcp}
PREFIX=${NAME_PREFIX:-webfetch}
EXISTING_GATEWAY_ID=${EXISTING_GATEWAY_ID:-}
EXISTING_GATEWAY_ROLE_NAME=${EXISTING_GATEWAY_ROLE_NAME:-}
ACCEPT_LANGUAGE=${ACCEPT_LANGUAGE:-en,*;q=0.5}
# Omit the override on ordinary updates so CloudFormation keeps the stack's selected platform.
platform_override=()
case "${RUNTIME_PLATFORM:-}" in
  V1|V2) platform_override=("RuntimePlatform=$RUNTIME_PLATFORM") ;;
  "") ;;
  *) echo "RUNTIME_PLATFORM must be V1 or V2" >&2; exit 2 ;;
esac
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)

if [[ "${1:-}" == "--print-policy" ]]; then
  sed -e "s/<ACCOUNT_ID>/$ACCOUNT/g" -e "s/<REGION>/$REGION/g" -e "s/<STACK>/$STACK/g" \
      -e "s/<REPO>/$REPO/g" -e "s/<PREFIX>/$PREFIX/g" deploy/deployer-policy.json
  exit 0
fi

REGISTRY=$ACCOUNT.dkr.ecr.$REGION.amazonaws.com
TAG=$(cat Dockerfile requirements.txt app/*.py | sha256sum | cut -c1-12)   # immutable, content-addressed
IMAGE=$REGISTRY/$REPO:$TAG

aws ecr describe-repositories --region "$REGION" --repository-names "$REPO" >/dev/null 2>&1 || \
  aws ecr create-repository --region "$REGION" --repository-name "$REPO" \
    --image-tag-mutability IMMUTABLE --image-scanning-configuration scanOnPush=true >/dev/null

if ! aws ecr describe-images --region "$REGION" --repository-name "$REPO" --image-ids imageTag="$TAG" >/dev/null 2>&1; then
  aws ecr get-login-password --region "$REGION" | docker login -u AWS --password-stdin "$REGISTRY"
  docker buildx build --platform linux/arm64 -t "$IMAGE" --push .
fi

aws cloudformation deploy --region "$REGION" --stack-name "$STACK" \
  --template-file deploy/template.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides ImageUri="$IMAGE" EcrRepositoryName="$REPO" NamePrefix="$PREFIX" \
    ExistingGatewayId="$EXISTING_GATEWAY_ID" ExistingGatewayRoleName="$EXISTING_GATEWAY_ROLE_NAME" \
    AcceptLanguage="$ACCEPT_LANGUAGE" "${platform_override[@]}"

aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
  --query 'Stacks[0].Outputs' --output table
