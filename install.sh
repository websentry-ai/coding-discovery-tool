#!/bin/bash
################################################################################
# AI Tools Discovery - Installation and Execution Script
# 
# Cross-platform script that downloads and runs the coding discovery tool.
# Can be executed directly or via curl pipe (similar to Cursor installation).
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/websentry-ai/coding-discovery-tool/main/install.sh | bash -s -- --api-key YOUR_API_KEY --domain YOUR_DOMAIN --app_name APP_NAME
#   OR
#   ./install.sh --api-key YOUR_API_KEY --domain YOUR_DOMAIN --app_name APP_NAME
################################################################################

set -e  # Exit on any error

# ==============================================================================
# CONFIGURATION
# ==============================================================================

REPO_URL="https://github.com/websentry-ai/coding-discovery-tool.git"

# The rules of nscurl_transport.py, with the org's switch as the last scan saved it, on before the first.
nscurl_usable() {
    [ "$(uname -s)" = "Darwin" ] && [ "$(uname -r | cut -d. -f1)" -ge 25 ] && [ -x /usr/bin/nscurl ] || return 1
    [ -z "$https_proxy$HTTPS_PROXY$all_proxy$ALL_PROXY" ] || return 1
    [ "$(command -v curl)" = /usr/bin/curl ] || [ -z "$CURL_CA_BUNDLE$SSL_CERT_FILE$SSL_CERT_DIR" ] || return 1
    local folder file state=~/.unbound proxies
    # curl also looks in the account's own home, whatever HOME says.
    for folder in "$CURL_HOME" "$XDG_CONFIG_HOME" "$HOME" "$(unset HOME; echo ~)"; do
        for file in .curlrc curlrc .config/curlrc; do
            [ ! -f "$folder/$file" ] || return 1
        done
    done
    if [ ! -w "$state" ] || [ ! -x "$state" ]; then
        state="/var/tmp/unbound-$(id -u)"
        [ -O "$state" ] && [ ! -L "$state" ] || state=""
    fi
    if [ -n "$state" ] && [ -f "$state/discovery-cache.json" ]; then
        [ "$(plutil -extract nscurl_enabled raw -expect bool -o - "$state/discovery-cache.json")" != "false" ] || return 1
    fi
    proxies=$(run_for 2 /usr/sbin/scutil --proxy) || return 1
    ! printf '%s' "$proxies" | grep -qE '(HTTPEnable|HTTPSEnable|SOCKSEnable|ProxyAutoConfigEnable|ProxyAutoDiscoveryEnable) : 1$'
}

# macOS has no timeout command. The alarm outlives the exec, and so would a caller's block on it.
run_for() { /usr/bin/perl -MPOSIX -e 'sigprocmask(SIG_UNBLOCK, POSIX::SigSet->new(SIGALRM)); $SIG{ALRM} = "DEFAULT"; alarm shift; exec @ARGV or exit 127' "$@"; }

# Post-quantum, unlike macOS's curl. The key goes in a configuration, as any local user can read arguments.
branch_from_nscurl() {
    local url="$1" key="$2" reply
    local BASH_COMPAT=50 # newer bash would send the configuration through a pipe, which nscurl cannot read
    case "$key" in *[!A-Za-z0-9._~+/=-]*) return 1 ;; esac
    nscurl_usable || return 1
    reply=$(run_for 3 /usr/bin/nscurl -i --ignore-location -H 'Accept-Encoding: identity' \
        --effective-configuration-read /dev/fd/3 "$url" 3<<EOF
<plist version="1.0"><dict>
<key>\$version</key><integer>100000</integer><key>\$archiver</key><string>NSKeyedArchiver</string>
<key>\$top</key><dict><key>root</key><dict><key>CF\$UID</key><integer>1</integer></dict></dict>
<key>\$objects</key><array><string>\$null</string>
<dict><key>\$class</key><dict><key>CF\$UID</key><integer>6</integer></dict>
<key>HTTPAdditionalHeaders</key><dict><key>CF\$UID</key><integer>2</integer></dict>
<key>TLSMinimumSupportedProtocol</key><integer>8</integer><key>HTTPMaximumConnectionsPerHost</key><integer>6</integer>
<key>timeoutIntervalForRequest</key><real>60</real><key>allowsCellularAccess</key><true/>
<key>allowsConstrainedNetworkAccess</key><true/><key>_allowsVirtualInterfaces</key><true/>
<key>_allowsTLSSessionResumption</key><true/><key>_allowsTLSFallback</key><true/>
<key>usesClassicLoadingMode</key><true/></dict>
<dict><key>\$class</key><dict><key>CF\$UID</key><integer>5</integer></dict>
<key>NS.keys</key><array><dict><key>CF\$UID</key><integer>3</integer></dict></array>
<key>NS.objects</key><array><dict><key>CF\$UID</key><integer>4</integer></dict></array></dict>
<string>Authorization</string><string>Bearer $key</string>
<dict><key>\$classname</key><string>NSDictionary</string>
<key>\$classes</key><array><string>NSDictionary</string><string>NSObject</string></array></dict>
<dict><key>\$classname</key><string>NSURLSessionConfiguration</string>
<key>\$classes</key><array><string>NSURLSessionConfiguration</string><string>NSObject</string></array></dict>
</array></dict></plist>
EOF
    ) || return 1
    # nscurl exits 0 whatever happened, and prints the 200 of a reply it lost part of: only whole JSON has a branch.
    [[ "$reply" =~ ^HTTP/[0-9.]+\ 2[0-9][0-9] ]] || return 1
    printf '%s\n' "$reply" | sed $'1,/^\r*$/d' | plutil -extract branch raw -expect string -o - -
}

# Ask the backend which branch to run: staging only when it replies "staging",
# otherwise main. Reads the domain from --domain / --domain= or UNBOUND_DOMAIN.
resolve_branch() {
    local domain="${UNBOUND_DOMAIN:-}" key="${UNBOUND_API_KEY:-}" prev=""
    for arg in "$@"; do
        case "$arg" in
            --domain=*)  domain="${arg#--domain=}" ;;
            --api-key=*) key="${arg#--api-key=}" ;;
        esac
        [ "$prev" = "--domain" ]  && domain="$arg"
        [ "$prev" = "--api-key" ] && key="$arg"
        prev="$arg"
    done

    # Scheme-less domain -> https (matches the reporting path); never send the key
    # over http. The key goes via stdin (-H @-), not argv.
    case "$domain" in
        http://*)  domain="" ;;
        https://*) ;;
        ?*)        domain="https://$domain" ;;
    esac
    if [ -n "$domain" ] && [ -n "$key" ] && command -v curl >/dev/null 2>&1; then
        local url="${domain%/}/api/v1/ai-tools/discovery-branch/" resp b
        # This script can itself be on stdin, so nscurl gets none.
        if ! { b=$(branch_from_nscurl "$url" "$key"); } </dev/null 2>/dev/null; then
            resp=$(printf 'Authorization: Bearer %s\n' "$key" | curl -fsS --connect-timeout 2 -m 5 -H @- -- "$url" 2>/dev/null) || resp=""
            b=$(printf '%s' "$resp" | sed -n 's/.*"branch"[[:space:]]*:[[:space:]]*"\([A-Za-z]*\)".*/\1/p')
        fi
        [ "$b" = "staging" ] && { printf 'staging'; return; }
    fi

    printf 'main'
}
BRANCH="$(resolve_branch "$@")"

# A macOS root run hands memory Fix It to a helper that runs this code as each scanned user,
# and root's own temp folder is root-only. main() opens the code for reading once downloaded.
TEMP_DIR=""
SHARED_CODE=""
if [ "$(id -u)" = "0" ] && [ "$(uname -s)" = "Darwin" ]; then
    TEMP_DIR=$(mktemp -d /tmp/coding-discovery-tool.XXXXXX 2>/dev/null) && SHARED_CODE=1
fi
[ -n "$TEMP_DIR" ] || TEMP_DIR=$(mktemp -d 2>/dev/null || mktemp -d -t 'coding-discovery-tool')

# ==============================================================================
# OUTPUT COLORS
# ==============================================================================

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'  # No Color

# ==============================================================================
# UTILITY FUNCTIONS
# ==============================================================================

# Cleanup temporary directory on exit
cleanup() {
    if [ -d "$TEMP_DIR" ]; then
        rm -rf "$TEMP_DIR"
    fi
}
trap cleanup EXIT

# Print colored messages
print_info() {
    echo -e "${BLUE}ℹ${NC} $1"
}

print_success() {
    echo -e "${GREEN}✓${NC} $1"
}

print_warning() {
    echo -e "${YELLOW}⚠${NC} $1"
}

print_error() {
    echo -e "${RED}✗${NC} $1" >&2
}

# ==============================================================================
# SYSTEM DETECTION
# ==============================================================================

# Detect the operating system
detect_os() {
    case "$(uname -s)" in
        Darwin*)
            echo "Darwin"
            ;;
        Linux*)
            echo "Linux"
            ;;
        MINGW*|MSYS*|CYGWIN*)
            echo "Windows"
            ;;
        *)
            echo "Unknown"
            ;;
    esac
}

# ==============================================================================
# DEPENDENCY CHECKS
# ==============================================================================

# Check if Python 3 is installed and available
check_python() {
    if command -v python3 &> /dev/null; then
        PYTHON_CMD="python3"
    elif command -v python &> /dev/null; then
        # Check if 'python' command is actually Python 3
        if python --version 2>&1 | grep -q "Python 3"; then
            PYTHON_CMD="python"
        else
            print_error "Python 3 is required but only Python 2 was found."
            print_info "Please install Python 3 and try again."
            exit 1
        fi
    else
        print_error "Python 3 is required but not found."
        print_info "Please install Python 3 and try again."
        exit 1
    fi

    if ! $PYTHON_CMD -c "import sys; print('ok')" &> /dev/null; then
        print_error "Python 3 is installed but fails to execute."
        exit 1
    fi
}

# ==============================================================================
# REPOSITORY DOWNLOAD
# ==============================================================================

check_git_functional() {
    # Check if git command exists
    if ! command -v git &> /dev/null; then
        return 1
    fi

    # Test if git actually works (catches Xcode CLT stub on fresh macOS)
    local git_output
    git_output=$(git --version 2>&1)

    # Check for Xcode CLT error messages
    if echo "$git_output" | grep -q "xcrun: error\|xcode-select\|command line tools"; then
        return 1
    fi

    if ! echo "$git_output" | grep -q "git version"; then
        return 1
    fi

    return 0
}

download_with_git() {
    local clone_output

    if clone_output=$(git clone --depth 1 --branch "$BRANCH" --filter=blob:none --sparse "$REPO_URL" "$TEMP_DIR" 2>&1); then
        cd "$TEMP_DIR"
        git sparse-checkout set scripts/ 2>/dev/null || true
        return 0
    fi

    if echo "$clone_output" | grep -q "xcrun: error\|xcode-select\|invalid active developer path"; then
        return 1
    fi

    if git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$TEMP_DIR" 2>&1; then
        return 0
    fi

    return 1
}

download_with_curl() {
    local ARCHIVE_URL="https://github.com/websentry-ai/coding-discovery-tool/archive/refs/heads/${BRANCH}.tar.gz"

    if ! command -v curl &> /dev/null; then
        print_error "curl is not installed."
        print_info "Please install curl and try again."
        return 1
    fi

    if ! command -v tar &> /dev/null; then
        print_error "tar is not installed."
        print_info "Please install tar and try again."
        return 1
    fi

    if curl -fsSL "$ARCHIVE_URL" 2>/dev/null | tar -xz -C "$TEMP_DIR" --strip-components=1 2>/dev/null; then
        return 0
    fi

    return 1
}

download_repo() {
    print_info "Downloading repository..."

    if check_git_functional; then
        if download_with_git; then
            print_success "Repository downloaded successfully (via git)"
            return 0
        fi
        print_warning "Git download failed, trying fallback method..."
    fi

    if download_with_curl; then
        print_success "Repository downloaded successfully (via curl)"
        return 0
    fi

    print_error "Failed to download repository."
    echo ""
    print_info "Please check your internet connection and try again."

    if [ "$(detect_os)" = "Darwin" ]; then
        echo ""
        print_info "Both Git and Curl methods failed. Please check these installations and try again."
    fi

    exit 1
}

# ==============================================================================
# MAIN EXECUTION
# ==============================================================================

main() {
    # Check dependencies (silently)
    check_python
    download_repo
    # Readable by every user and writable only by root, whatever root's umask. Write is dropped while the
    # folder is still root-only, so nothing is writable once it opens. A failure costs only Fix It.
    [ -z "$SHARED_CODE" ] || { chmod -R go-w "$TEMP_DIR" && chmod -R a+rX "$TEMP_DIR"; } \
        || print_warning "Could not open the scanner code for reading; memory Fix It is unavailable this run"
    # Python would otherwise add __pycache__ folders under root's umask to the now-open tree.
    [ -z "$SHARED_CODE" ] || export PYTHONDONTWRITEBYTECODE=1

    # Change to repository root directory
    cd "$TEMP_DIR"

    # Accept --api-key via UNBOUND_API_KEY env var so the scheduled wrapper can
    # avoid putting the key value in /proc/pid/cmdline or ps output. Only prepend
    # the flag if --api-key is not already present in the explicit arguments.
    _extra_args=()
    case " $* " in
        *" --api-key "*) ;;
        *) [ -n "${UNBOUND_API_KEY:-}" ] && _extra_args+=(--api-key "$UNBOUND_API_KEY") ;;
    esac

    # NOTE: the Python subprocess still receives --api-key as a CLI argument, so the
    # key appears in /proc/pid/cmdline and ps for the duration of the Python process.
    # This is a pre-existing limitation of the Python entry point (not introduced by
    # this PR); the scheduled wrapper already avoids exposing the key at the shell level.
    #
    # Routing: a leading "mcp-scan" runs the on-demand single-server scan (used by
    # the agent hooks when the gateway reports an MCP server it has no record of);
    # anything else runs the full daily discovery sweep.
    if [ "${1:-}" = "mcp-scan" ]; then
        shift
        $PYTHON_CMD -m scripts.coding_discovery_tools.scan_single_mcp_server "${_extra_args[@]}" "$@"
    else
        $PYTHON_CMD -m scripts.coding_discovery_tools.ai_tools_discovery "${_extra_args[@]}" "$@"
    fi
}

# ==============================================================================
# ARGUMENT PARSING AND SCRIPT ENTRY POINT
# ==============================================================================

# Check if arguments were provided (allow skipping --api-key when env var is set)
if [ $# -eq 0 ] && [ -z "${UNBOUND_API_KEY:-}" ]; then
    echo ""
    print_error "Missing required arguments"
    echo ""
    echo "Usage:"
    echo "  $0 --api-key YOUR_API_KEY --domain YOUR_DOMAIN [--app_name APP_NAME]"
    echo ""
    echo "Or run via curl:"
    echo "  curl -fsSL https://raw.githubusercontent.com/websentry-ai/coding-discovery-tool/$BRANCH/install.sh | bash -s -- --api-key YOUR_API_KEY --domain YOUR_DOMAIN --app_name APP_NAME"
    echo ""
    exit 1
fi

# Execute main function with all arguments
main "$@"
