#!/usr/bin/env bash
# Delete everything:  ./destroy.sh [project-name]
# Order matters: observability imports from app and messaging, app from the others.
set -euo pipefail
P="${1:-sis3}"
export AWS_REGION="${AWS_REGION:-us-east-1}"

for s in observability app ecr messaging network; do
  echo ">>> Deleting $P-$s"
  aws cloudformation delete-stack --stack-name "$P-$s"
  aws cloudformation wait stack-delete-complete --stack-name "$P-$s"
done
echo "All stacks for $P deleted."
