#!/usr/bin/env bash
# Cloud build / test / benchmark, run by CodeBuild (see deploy/buildspec.yml) from the source root.
#
#   MODE=build (default): build the image, run tests inside it, push to REPOS
#     REPOS  space-separated ECR repository URIs, e.g.
#            "<acct>.dkr.ecr.us-east-1.amazonaws.com/webfetch-mcp <acct>.dkr.ecr.ap-northeast-1.amazonaws.com/webfetch-mcp"
#     TESTS  all (default: unit + security + live content) | offline (unit + security) | none
#   MODE=bench: TARGETS="name=<gateway or runtime MCP URL> ..." [ROUNDS=3] [GATEWAY_E2E=<gateway MCP URL>]
#               IDLE_TARGETS="name=<url> ..." [IDLE=960]: tests/idle_check.py through the stdio proxy
set -euo pipefail

if [ "${MODE:-build}" = "bench" ]; then
  python3 -m venv /tmp/venv && . /tmp/venv/bin/activate
  pip install -q mcp-proxy-for-aws==2.0.0
  if [ -n "${GATEWAY_E2E:-}" ]; then
    AWS_REGION=$(echo "$GATEWAY_E2E" | sed -E 's/.*bedrock-agentcore\.([a-z0-9-]+)\.amazonaws.*/\1/') \
      python tests/mcp_e2e.py --gateway "$GATEWAY_E2E"
  fi
  if [ -n "${IDLE_TARGETS:-}" ]; then
    python tests/idle_check.py $IDLE_TARGETS --idle "${IDLE:-960}"
  fi
  if [ -n "${TARGETS:-}" ]; then
    python tests/bench.py $TARGETS --rounds "${ROUNDS:-3}" --out /tmp/bench.json
  fi
  exit 0
fi

TAG=$(cat Dockerfile requirements.txt app/*.py | sha256sum | cut -c1-12)   # same tag as deploy.sh
echo "image tag $TAG"
docker build -q -t "webfetch:$TAG" . > /dev/null
docker image inspect "webfetch:$TAG" --format 'image size {{.Size}} bytes'

case "${TESTS:-all}" in
  all)     SEL="tests" ;;
  offline) SEL="tests/test_unit.py tests/test_security.py" ;;
  *)       SEL="" ;;
esac
if [ -n "${SCRIPT:-}" ]; then     # diagnostics: run one script from the repo inside the image
  docker run --rm --shm-size=1g -e PYTHONPATH=/app -v "$PWD/tests:/app/tests:ro" "webfetch:$TAG" python $SCRIPT
  exit 0
fi
if [ -n "$SEL" ]; then
  docker run --rm --shm-size=1g -v "$PWD/tests:/app/tests:ro" -v "$PWD/pytest.ini:/app/pytest.ini:ro" \
    "webfetch:$TAG" sh -c "python -m pip install -q --target /tmp/pt pytest pytest-asyncio && \
      PYTHONPATH=/tmp/pt python -m pytest -q -p no:cacheprovider $SEL"
fi

for repo in ${REPOS:-}; do
  region=$(echo "$repo" | cut -d. -f4)
  aws ecr get-login-password --region "$region" | docker login -u AWS --password-stdin "${repo%%/*}" > /dev/null
  if aws ecr describe-images --region "$region" --repository-name "${repo#*/}" --image-ids imageTag="$TAG" > /dev/null 2>&1; then
    echo "already in $repo:$TAG"
  else
    docker tag "webfetch:$TAG" "$repo:$TAG" && docker push -q "$repo:$TAG"
  fi
done
echo "IMAGE_TAG=$TAG"
