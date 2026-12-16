#!/usr/bin/env bash
# One-time setup: keyless GitHub Actions -> Cloud Run deploy (Workload Identity Federation).
set -e
PROJECT_ID="finfight-sim-trading"
PROJECT_NUM=$(gcloud projects describe "$PROJECT_ID" --format="value(projectNumber)")
SA_NAME="github-ci-deployer"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
REPO="basson2233/sim-trading"

gcloud services enable iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com \
  run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com --project="$PROJECT_ID"

gcloud iam service-accounts describe "$SA_EMAIL" --project="$PROJECT_ID" >/dev/null 2>&1 || \
  gcloud iam service-accounts create "$SA_NAME" --display-name="GitHub Actions Cloud Run Deployer" --project="$PROJECT_ID"

for ROLE in roles/run.admin roles/cloudbuild.builds.editor roles/storage.admin roles/artifactregistry.admin \
            roles/iam.serviceAccountUser roles/logging.viewer roles/serviceusage.serviceUsageConsumer; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:${SA_EMAIL}" \
    --role="$ROLE" --condition=None --quiet >/dev/null
done

gcloud iam workload-identity-pools describe github-pool --project="$PROJECT_ID" --location=global >/dev/null 2>&1 || \
  gcloud iam workload-identity-pools create github-pool --project="$PROJECT_ID" --location=global --display-name="GitHub Actions Pool"

gcloud iam workload-identity-pools providers describe github-provider --project="$PROJECT_ID" --location=global --workload-identity-pool=github-pool >/dev/null 2>&1 || \
  gcloud iam workload-identity-pools providers create-oidc github-provider --project="$PROJECT_ID" --location=global \
    --workload-identity-pool=github-pool --display-name="GitHub OIDC" \
    --issuer-uri="https://token.actions.githubusercontent.com" \
    --attribute-mapping="google.subject=assertion.sub,attribute.actor=assertion.actor,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
    --attribute-condition="assertion.repository == '${REPO}' && assertion.ref == 'refs/heads/main'"

gcloud iam service-accounts add-iam-policy-binding "$SA_EMAIL" --project="$PROJECT_ID" \
  --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/projects/${PROJECT_NUM}/locations/global/workloadIdentityPools/github-pool/attribute.repository/${REPO}" >/dev/null

PROVIDER_NAME=$(gcloud iam workload-identity-pools providers describe github-provider --project="$PROJECT_ID" \
  --location=global --workload-identity-pool=github-pool --format="value(name)")
echo "OIDC_READY | SA=${SA_EMAIL} | PROVIDER=${PROVIDER_NAME}"
