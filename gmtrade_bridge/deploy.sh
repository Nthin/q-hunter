#!/bin/bash
set -e

# Resolve script directory so rsync works regardless of CWD
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

if [ -f "$SCRIPT_DIR/main.py" ]; then
    SOURCE_DIR="$SCRIPT_DIR/"
elif [ -f "$SCRIPT_DIR/gmtrade_bridge/main.py" ]; then
    SOURCE_DIR="$SCRIPT_DIR/gmtrade_bridge/"
else
    echo "Error: cannot locate gmtrade_bridge source directory"
    exit 1
fi

# Configuration
REMOTE_HOST="ali"
REMOTE_DIR="/opt/gmtrade_bridge"
CONTAINER_NAME="gmtrade-bridge"
PORT=44000
IMAGE_NAME="gmtrade-bridge:latest"

# Capture local GMTRADE_ENDPOINT (if set) to pass into remote docker run
LOCAL_ENDPOINT="${GMTRADE_ENDPOINT:-}"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

echo -e "${YELLOW}Starting gmtrade bridge deployment...${NC}"

# Check if ssh alias exists
SSH_CHECK_OUTPUT="$(ssh "$REMOTE_HOST" "echo __SSH_OK__" 2>&1 || true)"
if ! printf '%s\n' "$SSH_CHECK_OUTPUT" | grep -q "__SSH_OK__"; then
    printf '%s\n' "$SSH_CHECK_OUTPUT"
    echo -e "${RED}Error: Cannot connect to $REMOTE_HOST via SSH${NC}"
    echo "Please ensure SSH alias 'ali' is configured in ~/.ssh/config"
    exit 1
fi

# Create remote directory
echo -e "${YELLOW}Creating remote directory...${NC}"
ssh "$REMOTE_HOST" "mkdir -p $REMOTE_DIR"

# Sync files to remote via tar stream (compatible with current ssh wrapper)
echo -e "${YELLOW}Syncing files to remote...${NC}"
COPYFILE_DISABLE=1 tar \
    --exclude='.git' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.venv' \
    --exclude='.ruff_cache' \
    --exclude='.opencode' \
    --exclude='.superpowers' \
    -C "$SOURCE_DIR" -cf - . | ssh "$REMOTE_HOST" "rm -rf '$REMOTE_DIR'/* && tar -xf - -C '$REMOTE_DIR'"

# Build and run on remote
echo -e "${YELLOW}Building and deploying on remote...${NC}"
REMOTE_OUTPUT="$(ssh "$REMOTE_HOST" "GMTRADE_ENDPOINT='${LOCAL_ENDPOINT}' bash -s" << 'REMOTEOF'
set -e

cd /opt/gmtrade_bridge

# Stop and remove existing container if running
if docker ps -a --format '{{.Names}}' | grep -q "^gmtrade-bridge$"; then
    echo "Stopping existing container..."
    docker stop gmtrade-bridge || true
    docker rm gmtrade-bridge || true
fi

# Remove old image if exists
if docker images gmtrade-bridge:latest --format '{{.Repository}}:{{.Tag}}' | grep -q "gmtrade-bridge:latest"; then
    echo "Removing old image..."
    docker rmi gmtrade-bridge:latest || true
fi

# Build new image
echo "Building Docker image..."
docker build --network host -t gmtrade-bridge:latest .

# Determine endpoint: use forwarded GMTRADE_ENDPOINT if set, else default
ENDPOINT_VALUE="${GMTRADE_ENDPOINT:-api.myquant.cn:9000}"

# Run container
echo "Starting container..."
docker run -d \
    --name gmtrade-bridge \
    --restart unless-stopped \
    --network host \
    -e GMTRADE_ENDPOINT="$ENDPOINT_VALUE" \
    gmtrade-bridge:latest

# Wait a moment for container to start
sleep 3

# Check if container is running
if docker ps --format '{{.Names}}' | grep -q "^gmtrade-bridge$"; then
    echo "Container is running successfully"
    docker ps --filter "name=gmtrade-bridge" --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
else
    echo "Error: Container failed to start"
    docker logs gmtrade-bridge
    exit 1
fi

python3 - <<'PY'
import sys
import urllib.request

url = 'http://127.0.0.1:44000/health'
with urllib.request.urlopen(url, timeout=10) as response:
    body = response.read().decode()
    print(body)
    if response.status != 200:
        sys.exit(1)
print('__DEPLOY_OK__')
PY
REMOTEOF
)"
printf '%s\n' "$REMOTE_OUTPUT"

if ! printf '%s\n' "$REMOTE_OUTPUT" | grep -q "__DEPLOY_OK__"; then
    echo -e "${RED}Error: remote deployment or health check failed${NC}"
    ssh "$REMOTE_HOST" "docker logs --tail 100 ${CONTAINER_NAME} 2>&1 || true"
    exit 1
fi

echo -e "${GREEN}Deployment completed successfully!${NC}"
echo -e "${GREEN}gmtrade bridge is running on port $PORT${NC}"
echo -e "${YELLOW}Note: Ensure GMTRADE_ENDPOINT environment variable is set if using a custom endpoint${NC}"
echo -e "${YELLOW}Default endpoint: api.myquant.cn:9000${NC}"
