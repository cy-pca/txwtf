#!/bin/sh
#
# SeaweedFS S3 bucket initialization for TX.WTF.
#
# Runs as a one-shot compose service from the chrislusf/seaweedfs image itself
# (Alpine: /bin/sh, wget, curl and `weed` are all there), after the seaweedfs
# service reports healthy. It:
#   1. waits for the S3 gateway and the master to answer
#   2. creates $BUCKET_NAME if it does not exist yet (idempotent)
#   3. lists the buckets again and fails unless the bucket is there
#   4. fails unless an unsigned PUT is refused (the S3 config is in force)
#
# Credentials are not created here: SeaweedFS reads them from the S3 config
# JSON mounted into the server (-s3.config), and the backend gets the same
# pair through TXWTF_STORAGE_S3_ACCESS_KEY / TXWTF_STORAGE_S3_SECRET_KEY.
# A non-zero exit fails `compose up` for anything that depends on this job,
# instead of surfacing later as NoSuchBucket errors in the app or test suite.

set -eu

SEAWEEDFS_HOST="${SEAWEEDFS_HOST:-seaweedfs}"
S3_URL="${SEAWEEDFS_S3_URL:-http://${SEAWEEDFS_HOST}:8333}"
MASTER="${SEAWEEDFS_MASTER:-${SEAWEEDFS_HOST}:9333}"
BUCKET_NAME="${BUCKET_NAME:-txwtf-uploads}"

weed_shell() {
    echo "$1" | weed shell -master="$MASTER" 2>&1
}

bucket_exists() {
    # s3.bucket.list prints one "  <name>\tsize:..." line per bucket.
    weed_shell "s3.bucket.list" | grep -q "^[[:space:]]*${BUCKET_NAME}[[:space:]]"
}

echo "Waiting for SeaweedFS S3 at ${S3_URL} and master at ${MASTER}..."
i=1
until wget -q -O /dev/null "${S3_URL}/healthz" && wget -q -O /dev/null "http://${MASTER}/cluster/healthz"; do
    if [ "$i" -ge 90 ]; then
        echo "FATAL: SeaweedFS did not become ready within 180s."
        exit 1
    fi
    i=$((i + 1))
    sleep 2
done

if bucket_exists; then
    echo "Bucket already exists: ${BUCKET_NAME}"
else
    echo "Creating bucket: ${BUCKET_NAME}"
    weed_shell "s3.bucket.create -name ${BUCKET_NAME}"
fi

# Trust the listing, not the create command's exit status (weed shell exits 0
# even when a command inside it fails).
if ! bucket_exists; then
    echo "FATAL: bucket ${BUCKET_NAME} is not listed after creation."
    weed_shell "s3.bucket.list"
    exit 1
fi

# SeaweedFS runs its S3 gateway without authentication when it has no
# identities, so prove the mounted S3 config took effect: an unsigned write
# must be refused.
PROBE="${S3_URL}/${BUCKET_NAME}/.txwtf-init-anonymous-probe"
CODE=$(curl -s -o /dev/null -w '%{http_code}' -X PUT --data-binary probe "$PROBE" || echo "000")
case "$CODE" in
    401 | 403)
        echo "Anonymous write refused (HTTP ${CODE}): S3 credentials are enforced"
        ;;
    *)
        curl -s -o /dev/null -X DELETE "$PROBE" || true
        echo "FATAL: an unsigned PUT to ${BUCKET_NAME} returned HTTP ${CODE}, not 403."
        echo "  The S3 config (-s3.config) is missing or has no identities, so the"
        echo "  bucket is open to anyone who can reach port 8333."
        exit 1
        ;;
esac

echo ""
echo "========================================"
echo "SeaweedFS S3 Initialization Complete"
echo "========================================"
echo "Endpoint: ${S3_URL}"
echo "Bucket:   ${BUCKET_NAME}"
echo "========================================"
