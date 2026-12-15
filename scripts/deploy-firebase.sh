#!/usr/bin/env bash
set -euo pipefail

# One-click deploy for FinFight / sim-trading to Google Cloud Run + Firebase Hosting.
# Recommended: run inside Google Cloud Shell (https://shell.cloud.google.com)
# where gcloud and firebase CLI are already installed and authenticated.

PROJECT_ID="${1:-${GOOGLE_CLOUD_PROJECT:-}}"
REGION="${REGION:-asia-east2}"          # Hong Kong
SERVICE_NAME="${SERVICE_NAME:-sim-trading}"
COLAB_URL="${COLAB_URL:-}"              # Optional: e.g. https://xxxx.serveousercontent.com

if [ -z "$PROJECT_ID" ]; then
  echo "Usage: bash scripts/deploy-firebase.sh <YOUR_FIREBASE_PROJECT_ID>"
  echo "Tip: Find your Project ID in https://console.firebase.google.com/"
  exit 1
fi

echo "==> Project: $PROJECT_ID | Region: $REGION | Service: $SERVICE_NAME"
gcloud config set project "$PROJECT_ID"

echo "==> Enabling required Google Cloud APIs (Cloud Run, Cloud Build, Artifact Registry)..."
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com

ENV_VARS="COOKIE_SECURE=1,SESSION_COOKIE_NAME=__session,APP_BASE_URL=https://${PROJECT_ID}.web.app"
if [ -n "$COLAB_URL" ]; then
  COLAB_URL="${COLAB_URL%/}"
  ENV_VARS="${ENV_VARS},OLLAMA_URL=${COLAB_URL},OLLAMA_MODEL=qwen2.5:7b,MOSS_API_URL=${COLAB_URL}/v1/audio/speech,MOSS_MODEL=moss-tts-nano,MOSS_VOICE=zh_1"
  echo "==> Wiring Colab AI server: $COLAB_URL"
fi

echo "==> Building & deploying FastAPI backend to Cloud Run ($REGION)..."
gcloud run deploy "$SERVICE_NAME" \
  --source . \
  --region "$REGION" \
  --platform managed \
  --allow-unauthenticated \
  --max-instances 1 \
  --memory 1Gi \
  --timeout 120 \
  --set-env-vars "$ENV_VARS"

echo "==> Deploying Firebase Hosting rewrite to https://${PROJECT_ID}.web.app ..."
if ! command -v firebase >/dev/null 2>&1; then
  npm install -g firebase-tools
fi
firebase deploy --only hosting --project "$PROJECT_ID"

echo ""
echo "============================================================"
echo " Deploy complete!"
echo " Live URL: https://${PROJECT_ID}.web.app"
echo "============================================================"
echo "To update Colab AI URL later without rebuilding:"
echo "  gcloud run services update $SERVICE_NAME --region $REGION \\"
echo "    --update-env-vars \"OLLAMA_URL=https://NEW_URL,MOSS_API_URL=https://NEW_URL/v1/audio/speech\""
