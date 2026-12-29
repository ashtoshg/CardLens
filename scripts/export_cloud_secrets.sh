#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SECRETS_DIR="${PROJECT_DIR}/secrets"

echo "Checking required secret files in ${SECRETS_DIR}..."
for f in config.yaml credentials.json token_personal.json token_college.json; do
  if [[ ! -f "${SECRETS_DIR}/${f}" ]]; then
    echo "Missing: ${SECRETS_DIR}/${f}"
    echo "Complete local setup and run '.venv/bin/python -m src.main auth' first."
    exit 1
  fi
done

echo ""
echo "If you have GitHub CLI (gh) authenticated to your private repo, run:"
echo "  gh secret set CONFIG_YAML_B64         < <(base64 -i secrets/config.yaml | tr -d '\n')"
echo "  gh secret set CREDENTIALS_JSON_B64    < <(base64 -i secrets/credentials.json | tr -d '\n')"
echo "  gh secret set TOKEN_PERSONAL_JSON_B64 < <(base64 -i secrets/token_personal.json | tr -d '\n')"
echo "  gh secret set TOKEN_COLLEGE_JSON_B64  < <(base64 -i secrets/token_college.json | tr -d '\n')"
echo ""
echo "Or copy each base64 string into GitHub -> Settings -> Secrets and variables -> Actions."
