#!/bin/bash
# ============================================================================
# RustChain (RTC) Miner — One-Line Installer
# ============================================================================
# Usage:
#   curl -fsSL https://rustchain.org/install.sh | bash
#   curl -fsSL https://rustchain.org/install.sh | bash -s -- --wallet MY_WALLET
#
# The --wallet option is optional; when omitted, the installer uses
# a default wallet name based on <hostname>-<arch>.
#
# Or manually:
#   bash install.sh --wallet my-wallet-name
#
# This installs the RTC miner alongside your existing GPU mining setup.
# CPU overhead: <0.1% | GPU impact: 0% | RAM: <50MB
#
# macOS notes:
#   - Runs on macOS system bash 3.2 (no associative arrays, no `declare -A`).
#   - No GNU-only tools: no `sed -i` (use `sed -i ''`), no `readlink -f`,
#     no `grep -P`, no `apt` assumption (brew on macOS, apt/dnf/pacman on
#     Linux, clear error if unsupported).
#   - Apple Silicon (arm64) and Intel (x86_64) are both handled. The miner
#     is a Python script, so no Rosetta translation is required; the same
#     `miners/macos/rustchain_mac_miner_v2.5.py` runs natively on both.
# ============================================================================

set -euo pipefail

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

INSTALL_DIR="$HOME/.rustchain"
RUSTCHAIN_REF="${RUSTCHAIN_REF:-main}"
BASE_URL="${RUSTCHAIN_BASE_URL:-https://raw.githubusercontent.com/Scottcjn/Rustchain/${RUSTCHAIN_REF}}"
CHECKSUM_URL="${BASE_URL}/miners/checksums.sha256"
NODE_URL="https://rustchain.org"
VERSION="1.0.0"

# ─── Platform Detection (bash 3.2-safe: plain case, no declare -A) ──────

detect_platform() {
    # RUSTCHAIN_UNAME_S / RUSTCHAIN_UNAME_M allow dry-run simulation of other
    # platforms (e.g. macOS on a Linux box) without changing the script.
    local os arch
    os="${RUSTCHAIN_UNAME_S:-$(uname -s)}"
    arch="${RUSTCHAIN_UNAME_M:-$(uname -m)}"
    OS="$os"
    ARCH="$arch"

    case "$OS" in
        Linux)
            case "$ARCH" in
                x86_64|aarch64|arm64|ppc64le|ppc64|ppc) ;;
                *)
                    echo -e "${RED}Unsupported architecture: $ARCH${NC}" >&2
                    echo "  Supported Linux architectures: x86_64, aarch64, arm64, ppc64le, ppc64, ppc." >&2
                    exit 1
                    ;;
            esac
            MINER_PATH="linux/rustchain_linux_miner.py"
            FINGERPRINT_PATH="linux/fingerprint_checks.py"
            ;;
        Darwin)
            case "$ARCH" in
                arm64)
                    ARCH_NAME="Apple Silicon (arm64)"
                    ;;
                x86_64)
                    ARCH_NAME="Intel (x86_64)"
                    ;;
                *)
                    echo -e "${RED}Unsupported macOS architecture: $ARCH${NC}" >&2
                    echo "  Supported macOS architectures: arm64 (Apple Silicon), x86_64 (Intel)." >&2
                    echo "  The miner is a Python script and needs no Rosetta translation." >&2
                    exit 1
                    ;;
            esac
            # The macOS miner is a pure-Python script: identical file runs
            # natively on Apple Silicon and Intel, so no arch-specific path
            # (and no Rosetta) is needed.
            MINER_PATH="macos/rustchain_mac_miner_v2.5.py"
            FINGERPRINT_PATH="macos/fingerprint_checks.py"
            ;;
        FreeBSD)
            case "$ARCH" in
                amd64|arm64|i386|powerpc|powerpc64|riscv64) ;;
                *)
                    echo -e "${RED}Unsupported FreeBSD architecture: $ARCH${NC}" >&2
                    exit 1
                    ;;
            esac
            MINER_PATH="linux/rustchain_linux_miner.py"
            FINGERPRINT_PATH="linux/fingerprint_checks.py"
            ;;
        *)
            echo -e "${RED}Unsupported operating system: $OS${NC}" >&2
            echo "  This installer supports Linux, macOS (Darwin), and FreeBSD." >&2
            echo "  For Windows, use miners/windows/install-miner.sh from Git Bash." >&2
            exit 1
            ;;
    esac
}

recommend_python_install() {
    if [ "$OS" = "Darwin" ]; then
        echo "  Install with: brew install python@3.11"
    elif command -v apt-get &>/dev/null; then
        echo "  Install with: sudo apt-get install -y python3 python3-pip"
    elif command -v dnf &>/dev/null; then
        echo "  Install with: sudo dnf install -y python3 python3-pip"
    elif command -v pacman &>/dev/null; then
        echo "  Install with: sudo pacman -S python python-pip"
    elif command -v apk &>/dev/null; then
        echo "  Install with: sudo apk add python3 py3-pip"
    elif command -v pkg &>/dev/null; then
        echo "  Install with: sudo pkg install python3"
    else
        echo "  Install Python 3.6+ from your platform's package manager."
    fi
}

# ─── Parse Arguments ─────────────────────────────────────────────────

WALLET=""
SILENT=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
    case $1 in
        --wallet|-w)    WALLET="$2"; shift 2 ;;
        --silent|-s)    SILENT=1; shift ;;
        --dry-run)      DRY_RUN=1; shift ;;
        --help|-h)
            echo "RustChain Miner Installer v${VERSION}"
            echo ""
            echo "Usage: $0 [OPTIONS]"
            echo ""
            echo "Options:"
            echo "  --wallet, -w NAME    Set wallet name (optional; defaults to <hostname>-<arch>)"
            echo "  --silent, -s         Run miner in background (daemon mode)"
            echo "  --dry-run            Show what would be installed without doing it"
            echo "  --help, -h           Show this help"
            echo ""
            echo "Examples:"
            echo "  $0 --wallet my-mining-rig"
            echo "  $0 --wallet gpu-farm-rack3 --silent"
            echo "  curl -fsSL https://rustchain.org/install.sh | bash -s -- --wallet my-rig"
            exit 0
            ;;
        *)              echo "Unknown option: $1"; exit 1 ;;
    esac
done

# Detect platform once so dry-run and the real install agree.
detect_platform

# ─── Early Dry Run Check ─────────────────────────────────────────────

if [ "$DRY_RUN" -eq 1 ]; then
    if [ -z "$WALLET" ]; then
        HOSTNAME=$(hostname 2>/dev/null | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9-' | head -c 20)
        WALLET="${HOSTNAME:-miner}-$(echo "$ARCH" | tr '[:upper:]' '[:lower:]')"
    fi

    MINER_URL="${BASE_URL}/miners/${MINER_PATH}"
    FINGERPRINT_URL="${BASE_URL}/miners/${FINGERPRINT_PATH}"

    echo -e "${YELLOW}[DRY RUN] Would install to: $INSTALL_DIR${NC}"
    echo "  OS: $OS"
    echo "  Architecture: ${ARCH_NAME:-$ARCH}"
    echo "  Miner: $MINER_URL"
    echo "  Fingerprint: $FINGERPRINT_URL"
    echo "  Checksums: $CHECKSUM_URL"
    echo "  Wallet: $WALLET"
    echo "  Node: $NODE_URL"
    echo "  Silent: $SILENT"
    exit 0
fi

# ─── Banner ──────────────────────────────────────────────────────────

echo -e "${CYAN}"
echo "  ╔══════════════════════════════════════════════════╗"
echo "  ║        RustChain (RTC) Miner Installer          ║"
echo "  ║        Proof of Antiquity · CPU-Only             ║"
echo "  ║        Zero GPU Impact · <0.1% CPU               ║"
echo "  ╚══════════════════════════════════════════════════╝"
echo -e "${NC}"

# ─── System Detection ────────────────────────────────────────────────

echo -e "${GREEN}[1/6]${NC} Detecting system..."
echo "  OS: $OS"
echo "  Architecture: ${ARCH_NAME:-$ARCH}"

# Detect CPU
if [ -f /proc/cpuinfo ]; then
    CPU=$(grep -m1 "model name" /proc/cpuinfo 2>/dev/null | cut -d: -f2 | xargs || true)
    [ -z "$CPU" ] && CPU=$(grep -m1 "cpu" /proc/cpuinfo 2>/dev/null | cut -d: -f2 | xargs || true)
elif command -v sysctl &>/dev/null; then
    CPU=$(sysctl -n machdep.cpu.brand_string 2>/dev/null || echo "$ARCH")
else
    CPU="$ARCH"
fi
echo "  CPU: $CPU"

if [ "$OS" = "Darwin" ] && [ "$ARCH" = "x86_64" ]; then
    echo -e "  ${YELLOW}Note: Intel (x86_64) macOS detected. The miner is a Python script and runs natively; no Rosetta needed.${NC}"
elif [ "$OS" = "Darwin" ] && [ "$ARCH" = "arm64" ]; then
    echo -e "  ${GREEN}Note: Apple Silicon (arm64) macOS detected. The miner runs natively.${NC}"
fi

# ─── Download Helpers ────────────────────────────────────────────────

download_file() {
    url="$1"
    output="$2"

    if command -v curl &>/dev/null; then
        curl -fsSL "$url" -o "$output"
    elif command -v wget &>/dev/null; then
        wget -q "$url" -O "$output"
    else
        echo -e "${RED}  Neither curl nor wget found. Cannot download.${NC}"
        exit 1
    fi
}

file_sha256() {
    path="$1"

    if command -v sha256sum &>/dev/null; then
        sha256sum "$path" | awk '{print $1}'
    elif command -v shasum &>/dev/null; then
        shasum -a 256 "$path" | awk '{print $1}'
    else
        echo -e "${RED}  sha256sum or shasum is required to verify downloads.${NC}" >&2
        exit 1
    fi
}

verify_download() {
    file="$1"
    manifest_path="$2"
    manifest="$3"

    expected=$(awk -v p="$manifest_path" '$2 == p {print $1}' "$manifest")
    if [ -z "$expected" ]; then
        echo -e "${RED}  Missing checksum for $manifest_path${NC}"
        exit 1
    fi

    actual=$(file_sha256 "$file")
    if [ "$actual" != "$expected" ]; then
        echo -e "${RED}  Checksum verification failed for $manifest_path${NC}"
        echo "  Expected: $expected"
        echo "  Actual:   $actual"
        exit 1
    fi

    echo -e "  ${GREEN}✓ Verified:${NC} $manifest_path"
}

# Detect GPU (informational)
if command -v nvidia-smi &>/dev/null; then
    GPU=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1)
    GPU_UTIL=$(nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits 2>/dev/null | head -1)
    echo "  GPU: $GPU (currently ${GPU_UTIL}% utilized)"
    echo -e "  ${GREEN}✓ RTC miner will NOT touch your GPU${NC}"
else
    echo "  GPU: None detected (that's fine — RTC is CPU-only)"
fi

# ─── Python Check ────────────────────────────────────────────────────

echo ""
echo -e "${GREEN}[2/6]${NC} Checking Python..."

PYTHON=""
for cmd in python3 python; do
    if command -v $cmd &>/dev/null; then
        ver=$($cmd --version 2>&1 | grep -E '[0-9]+\.[0-9]+' | head -1)
        major=$(echo "$ver" | cut -d. -f1)
        minor=$(echo "$ver" | cut -d. -f2)
        if [ "$major" -ge 3 ] && [ "$minor" -ge 6 ]; then
            PYTHON=$cmd
            echo "  Found: $cmd ($($cmd --version 2>&1))"
            break
        fi
    fi
done

if [ -z "$PYTHON" ]; then
    echo -e "${RED}  Python 3.6+ required but not found.${NC}"
    recommend_python_install
    exit 1
fi

# Check for requests module
if ! $PYTHON -c "import requests" 2>/dev/null; then
    echo "  Installing requests module..."
    $PYTHON -m pip install --user requests --quiet 2>/dev/null || \
        pip3 install --user requests --quiet 2>/dev/null || \
        echo -e "${YELLOW}  Warning: Could not install 'requests'. Install manually: pip3 install requests${NC}"
fi

# ─── Wallet Setup ────────────────────────────────────────────────────

echo ""
echo -e "${GREEN}[3/6]${NC} Wallet setup..."

if [ -z "$WALLET" ]; then
    # Generate a default wallet name from hostname
    HOSTNAME=$(hostname 2>/dev/null | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9-' | head -c 20)
    DEFAULT_WALLET="${HOSTNAME:-miner}-$(echo "$ARCH" | tr '[:upper:]' '[:lower:]')"

    if [ -t 0 ]; then
        echo "  Enter your wallet name (or press Enter for: $DEFAULT_WALLET)"
        echo -n "  Wallet: "
        read -r WALLET
    else
        WALLET=""
    fi
    if [ -z "$WALLET" ]; then
        WALLET="$DEFAULT_WALLET"
    fi
fi

echo -e "  Wallet: ${CYAN}$WALLET${NC}"

# ─── Download Miner ──────────────────────────────────────────────────

echo ""
echo -e "${GREEN}[4/6]${NC} Downloading miner..."

mkdir -p "$INSTALL_DIR"

MINER_URL="${BASE_URL}/miners/${MINER_PATH}"
FINGERPRINT_URL="${BASE_URL}/miners/${FINGERPRINT_PATH}"

download_file "$CHECKSUM_URL" "$INSTALL_DIR/checksums.sha256"
download_file "$MINER_URL" "$INSTALL_DIR/rustchain_miner.py"
download_file "$FINGERPRINT_URL" "$INSTALL_DIR/fingerprint_checks.py"

if [ ! -s "$INSTALL_DIR/rustchain_miner.py" ]; then
    echo -e "${RED}  Download failed. Check your internet connection.${NC}"
    exit 1
fi

verify_download "$INSTALL_DIR/rustchain_miner.py" "$MINER_PATH" "$INSTALL_DIR/checksums.sha256"
verify_download "$INSTALL_DIR/fingerprint_checks.py" "$FINGERPRINT_PATH" "$INSTALL_DIR/checksums.sha256"

echo "  Downloaded to: $INSTALL_DIR/"

# ─── Create Config ───────────────────────────────────────────────────

echo ""
echo -e "${GREEN}[5/6]${NC} Creating configuration..."

cat > "$INSTALL_DIR/config.env" << EOF
# RustChain Miner Configuration
WALLET=$WALLET
NODE_URL=$NODE_URL
# Attestation interval (seconds) — default 600 (10 minutes)
ATTEST_INTERVAL=600
EOF

# Create launch script
cat > "$INSTALL_DIR/start-miner.sh" << 'SCRIPT'
#!/bin/bash
DIR="$(cd "$(dirname "$0")" && pwd)"
source "$DIR/config.env"

cd "$DIR"

PYTHON=""
for cmd in python3 python; do
    if command -v $cmd &>/dev/null; then
        PYTHON=$cmd
        break
    fi
done

exec $PYTHON -u "$DIR/rustchain_miner.py" --wallet "$WALLET" 2>&1
SCRIPT
chmod +x "$INSTALL_DIR/start-miner.sh"

# Create systemd service file (Linux only)
if [ "$OS" = "Linux" ]; then
    cat > "$INSTALL_DIR/rustchain-miner.service" << EOF
[Unit]
Description=RustChain RTC Miner (Proof of Antiquity)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER
WorkingDirectory=$INSTALL_DIR
ExecStart=$INSTALL_DIR/start-miner.sh
Restart=always
RestartSec=30
Nice=19
CPUSchedulingPolicy=idle

[Install]
WantedBy=multi-user.target
EOF
    echo "  Systemd service file created"
fi

echo "  Config: $INSTALL_DIR/config.env"

# ─── Start Miner ─────────────────────────────────────────────────────

echo ""
echo -e "${GREEN}[6/6]${NC} Starting miner..."

if [ "$SILENT" -eq 1 ]; then
    # Daemon mode
    nohup "$INSTALL_DIR/start-miner.sh" > "$INSTALL_DIR/miner.log" 2>&1 &
    MINER_PID=$!
    echo "  Miner running in background (PID: $MINER_PID)"
    echo "  Log: $INSTALL_DIR/miner.log"
    echo "  Stop: kill $MINER_PID"
    echo "$MINER_PID" > "$INSTALL_DIR/miner.pid"

    # Suggest systemd for persistence
    if [ "$OS" = "Linux" ]; then
        echo ""
        echo -e "  ${YELLOW}For auto-start on boot:${NC}"
        echo "    sudo cp $INSTALL_DIR/rustchain-miner.service /etc/systemd/system/"
        echo "    sudo systemctl enable rustchain-miner"
        echo "    sudo systemctl start rustchain-miner"
    fi
else
    echo -e "  ${YELLOW}Starting in foreground (Ctrl+C to stop)${NC}"
    echo ""
fi

# ─── Summary ─────────────────────────────────────────────────────────

echo ""
echo -e "${CYAN}  ╔══════════════════════════════════════════════════╗"
echo -e "  ║  ✓ RustChain Miner Installed Successfully!       ║"
echo -e "  ╠══════════════════════════════════════════════════╣"
printf "  ║  Wallet:  %s%*s║\n" "$WALLET" "$((36 - ${#WALLET}))" ""
echo -e "  ║  Install: ~/.rustchain/                          ║"
echo -e "  ║  CPU:     <0.1% overhead                         ║"
echo -e "  ║  GPU:     0% impact (proven by benchmark)        ║"
echo -e "  ║  RAM:     <50 MB                                 ║"
echo -e "  ╠══════════════════════════════════════════════════╣"
echo -e "  ║  Commands:                                       ║"
echo -e "  ║  Start:   ~/.rustchain/start-miner.sh            ║"
echo -e "  ║  Config:  ~/.rustchain/config.env                ║"
echo -e "  ║  Logs:    ~/.rustchain/miner.log                 ║"
echo -e "  ║  Balance: rustchain.org/explorer                 ║"
echo -e "  ╠══════════════════════════════════════════════════╣"
echo -e "  ║  Docs:    github.com/Scottcjn/Rustchain          ║"
echo -e "  ║  Web:     rustchain.org                          ║"
echo -e "  ╚══════════════════════════════════════════════════╝${NC}"
echo ""

# Start in foreground if not silent
if [ "$SILENT" -eq 0 ]; then
    exec "$INSTALL_DIR/start-miner.sh"
fi
