#!/usr/bin/env bash
# Sets up the B2 patch development environment on Linux / macOS.
#
#   - Checks that Python 3.11+ (with tkinter) is available.
#   - Checks for gsc-tool (warning only).
#   - Links the T6-B2CORE checkout into the patch as a "core" symlink.
#   - Optionally records the in-game Plutonium scripts folder.
#   - Writes core_checkout / game_scripts_dir into .b2local.json, keeping all other fields.
#
# Lives in the T6-B2DEVSCRIPT submodule. The patch it sets up is the nearest directory
# holding b2build.json: above this script first, then above the working directory.
#
# Usage: ./devscript/setup_dev.sh [--repo-root PATH] [--core-path PATH] [--game-scripts-dir PATH] [--unattended]
set -u

MIN_MAJOR=3
MIN_MINOR=11

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
BUILD_CONFIG_NAME='b2build.json'

if [ -t 1 ]; then
    C_STEP=$'\033[36m'; C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_OFF=$'\033[0m'
else
    C_STEP=''; C_OK=''; C_WARN=''; C_ERR=''; C_OFF=''
fi
step() { printf '\n%s==> %s%s\n' "$C_STEP" "$1" "$C_OFF"; }
ok()   { printf '    %s[ok]%s   %s\n' "$C_OK" "$C_OFF" "$1"; }
warn() { printf '    %s[warn]%s %s\n' "$C_WARN" "$C_OFF" "$1"; }
info() { printf '           %s\n' "$1"; }
die()  { printf '\n%s[error]%s %s\n' "$C_ERR" "$C_OFF" "$1" >&2; exit 1; }

usage() {
    cat <<'EOF'
Usage: ./devscript/setup_dev.sh [options]

  --repo-root PATH          Patch directory holding b2build.json (skips the search)
  --core-path PATH          T6-B2CORE checkout (skips the prompt)
  --game-scripts-dir PATH   In-game scripts folder (skips the prompt)
  --unattended              Never prompt; use flags, .b2local.json and auto-detected defaults
  -h, --help                Show this help
EOF
}

OPT_ROOT=''
OPT_CORE=''
OPT_GAME=''
UNATTENDED=0
while [ $# -gt 0 ]; do
    case "$1" in
        --repo-root)          [ $# -ge 2 ] || die "--repo-root needs a value"; OPT_ROOT="$2"; shift 2 ;;
        --repo-root=*)        OPT_ROOT="${1#*=}"; shift ;;
        --core-path)          [ $# -ge 2 ] || die "--core-path needs a value"; OPT_CORE="$2"; shift 2 ;;
        --core-path=*)        OPT_CORE="${1#*=}"; shift ;;
        --game-scripts-dir)   [ $# -ge 2 ] || die "--game-scripts-dir needs a value"; OPT_GAME="$2"; shift 2 ;;
        --game-scripts-dir=*) OPT_GAME="${1#*=}"; shift ;;
        --unattended|--non-interactive|-y) UNATTENDED=1; shift ;;
        -h|--help)            usage; exit 0 ;;
        *)                    usage >&2; die "Unknown option: $1" ;;
    esac
done

INTERACTIVE=1
if [ "$UNATTENDED" -eq 1 ] || [ ! -t 0 ]; then INTERACTIVE=0; fi

case "$(uname -s 2>/dev/null)" in
    MINGW*|MSYS*|CYGWIN*)
        die "This looks like Git Bash/MSYS on Windows, where 'ln -s' copies instead of linking. Run setup_dev.bat (or setup_dev.ps1) instead." ;;
esac

# Absolute path for user input: strips quotes, expands ~, resolves relative to $PWD.
to_abs() {
    local p="$1"
    p="${p#"${p%%[![:space:]]*}"}"; p="${p%"${p##*[![:space:]]}"}"
    p="${p#\"}"; p="${p%\"}"; p="${p#\'}"; p="${p%\'}"
    [ -n "$p" ] || return 1
    case "$p" in
        "~")   p="$HOME" ;;
        "~/"*) p="$HOME/${p#\~/}" ;;
    esac
    case "$p" in
        /*) ;;
        *)  p="$PWD/$p" ;;
    esac
    if [ -d "$p" ]; then
        (cd "$p" && pwd -P)
    else
        # Normalise trailing slashes only; the path is reported as missing later.
        while [ "${#p}" -gt 1 ] && [ "${p%/}" != "$p" ]; do p="${p%/}"; done
        printf '%s\n' "$p"
    fi
}

ask() {  # ask PROMPT DEFAULT -> answer on stdout
    local answer
    if [ -n "$2" ]; then
        read -r -p "    $1 [$2]: " answer || answer=''
    else
        read -r -p "    $1: " answer || answer=''
    fi
    if [ -z "$answer" ]; then printf '%s\n' "$2"; else printf '%s\n' "$answer"; fi
}

# Nearest directory at or above $1 holding b2build.json; prints nothing if none.
find_patch_root() {
    local dir="$1"
    while :; do
        if [ -f "$dir/$BUILD_CONFIG_NAME" ]; then printf '%s\n' "$dir"; return 0; fi
        [ "$dir" != "/" ] || return 1
        dir="$(dirname "$dir")"
    done
}

if [ -n "$OPT_ROOT" ]; then
    REPO_ROOT="$(to_abs "$OPT_ROOT")" || die "--repo-root is empty"
    [ -f "$REPO_ROOT/$BUILD_CONFIG_NAME" ] || die "--repo-root has no $BUILD_CONFIG_NAME: $REPO_ROOT"
else
    REPO_ROOT="$(find_patch_root "$SCRIPT_DIR")" || REPO_ROOT="$(find_patch_root "$(pwd -P)")" \
        || die "No $BUILD_CONFIG_NAME found above $SCRIPT_DIR or the current folder. Run this from a patch's devscript submodule, or pass --repo-root."
fi
LOCAL_JSON="$REPO_ROOT/.b2local.json"
CORE_LINK="$REPO_ROOT/core"

# How to start the builder, as typed from the patch root (devscript/compile.pyw).
BUILDER="$SCRIPT_DIR/compile.pyw"
case "$BUILDER" in "$REPO_ROOT"/*) BUILDER="${BUILDER#"$REPO_ROOT"/}" ;; esac

printf 'B2 patch development environment setup\n'
printf 'Patch: %s\n' "$REPO_ROOT"

OS_NAME="$(uname -s 2>/dev/null || echo unknown)"
DISTRO_ID=''
if [ -r /etc/os-release ]; then
    DISTRO_ID="$( . /etc/os-release; printf '%s %s' "${ID:-}" "${ID_LIKE:-}")"
fi

python_install_hint() {
    if [ "$OS_NAME" = "Darwin" ]; then
        info "brew install python@3.13 python-tk@3.13   (or https://www.python.org/downloads/macos/)"
        return
    fi
    case " $DISTRO_ID " in
        *" debian "*|*" ubuntu "*) info "sudo apt install python3 python3-tk   (Debian/Ubuntu; older releases may need the deadsnakes PPA or pyenv for 3.11+)" ;;
        *" fedora "*|*" rhel "*)   info "sudo dnf install python3 python3-tkinter   (Fedora)" ;;
        *" arch "*)                info "sudo pacman -S python tk   (Arch)" ;;
        *" suse "*|*" opensuse "*) info "sudo zypper install python311 python311-tk   (openSUSE)" ;;
        *)                         info "Install Python $MIN_MAJOR.$MIN_MINOR+ with your package manager, pyenv, or from https://www.python.org/downloads/" ;;
    esac
}

tk_install_hint() {
    if [ "$OS_NAME" = "Darwin" ]; then
        info "brew install python-tk@$PY_MM   (or use the python.org installer, which bundles Tk)"
        return
    fi
    case " $DISTRO_ID " in
        *" debian "*|*" ubuntu "*) info "Debian/Ubuntu: sudo apt install python3-tk" ;;
        *" fedora "*|*" rhel "*)   info "Fedora:        sudo dnf install python3-tkinter" ;;
        *" arch "*)                info "Arch:          sudo pacman -S tk" ;;
        *)
            info "Debian/Ubuntu: sudo apt install python3-tk"
            info "Fedora:        sudo dnf install python3-tkinter"
            info "Arch:          sudo pacman -S tk" ;;
    esac
}

# ---------------------------------------------------------------- 1. Python

step "Checking Python"
PYTHON=''
PY_VER=''
TOO_OLD=''
for cand in python3 python; do
    command -v "$cand" >/dev/null 2>&1 || continue
    ver="$("$cand" -c 'import sys; print(*sys.version_info[:3], sep=".")' 2>/dev/null)" || continue
    [ -n "$ver" ] || continue
    if "$cand" -c "import sys; sys.exit(0 if sys.version_info >= ($MIN_MAJOR, $MIN_MINOR) else 1)" 2>/dev/null; then
        PYTHON="$(command -v "$cand")"
        PY_VER="$ver"
        break
    fi
    TOO_OLD="$TOO_OLD $cand->$ver"
done
if [ -z "$PYTHON" ]; then
    if [ -n "$TOO_OLD" ]; then
        printf '\n%s[error]%s Python %s.%s or newer is required. Found only:%s\n' "$C_ERR" "$C_OFF" "$MIN_MAJOR" "$MIN_MINOR" "$TOO_OLD" >&2
    else
        printf '\n%s[error]%s Python %s.%s or newer was not found (tried python3, python).\n' "$C_ERR" "$C_OFF" "$MIN_MAJOR" "$MIN_MINOR" >&2
    fi
    info "Install it with:"
    python_install_hint
    exit 1
fi
PY_MM="${PY_VER%.*}"
ok "Python $PY_VER ($PYTHON)"

TK_OK=0
if "$PYTHON" -c 'import tkinter' >/dev/null 2>&1; then
    TK_OK=1
    ok "tkinter is available"
else
    warn "tkinter is not available, so $BUILDER (GUI) will not start. Install it with:"
    tk_install_hint
    info "The CLI (python3 $BUILDER --cli) still works without it."
fi

# ---------------------------------------------------------------- 2. Compiler

step "Checking gsc-tool"
GSC_TOOL=''
if [ -x "$REPO_ROOT/gsc-tool" ]; then
    GSC_TOOL="$REPO_ROOT/gsc-tool"
elif command -v gsc-tool >/dev/null 2>&1; then
    GSC_TOOL="$(command -v gsc-tool)"
fi
if [ -n "$GSC_TOOL" ]; then
    ok "gsc-tool found: $GSC_TOOL"
else
    warn "gsc-tool was not found in the patch root or on PATH."
    info "Download it from https://github.com/xensik/gsc-tool/releases (1.6.1+) and either"
    info "  put it at $REPO_ROOT/gsc-tool (chmod +x), or put it on your PATH."
    if [ -f "$REPO_ROOT/gsc-tool" ]; then
        info "  $REPO_ROOT/gsc-tool exists but is not executable: chmod +x gsc-tool"
    fi
    info "Setup continues; you only need it to compile."
fi

# ---------------------------------------------------------------- existing local config

# Prints one top-level string field of .b2local.json (empty if missing/invalid).
json_get() {
    [ -f "$LOCAL_JSON" ] || return 0
    B2_SETUP_LOCAL="$LOCAL_JSON" B2_SETUP_KEY="$1" "$PYTHON" -I - <<'PY' 2>/dev/null || true
import json, os
try:
    with open(os.environ['B2_SETUP_LOCAL'], encoding='utf-8') as f:
        v = json.load(f).get(os.environ['B2_SETUP_KEY'])
except Exception:
    v = None
if isinstance(v, str) and v.strip():
    print(v)
PY
}

# ---------------------------------------------------------------- 3. Core checkout

# core_target CHECKOUT -> prints link target or returns 1.
core_target() {
    local c="$1"
    [ -n "$c" ] && [ -d "$c" ] || return 1
    [ "$c" != "$CORE_LINK" ] || return 1
    if [ -f "$c/core/b2core.gsc" ]; then printf '%s\n' "$c/core"; return 0; fi
    if [ -f "$c/b2core.gsc" ]; then printf '%s\n' "$c"; return 0; fi
    return 1
}

core_hint() {
    if [ "$1" = "$CORE_LINK" ]; then
        warn "That is the repo's own core link; point at the T6-B2CORE checkout instead."
    elif [ ! -d "$1" ]; then
        warn "Directory not found: $1"
    else
        warn "No b2core.gsc in $1 or $1/core"
    fi
}

step "Locating the T6-B2CORE checkout"
CORE_DEFAULT=''
cfg_core="$(json_get core_checkout)"
if [ -n "$cfg_core" ]; then
    case "$cfg_core" in /*) ;; *) cfg_core="$REPO_ROOT/$cfg_core" ;; esac
    cfg_core="$(to_abs "$cfg_core")" || cfg_core=''
    if core_target "$cfg_core" >/dev/null; then CORE_DEFAULT="$cfg_core"; fi
fi
if [ -z "$CORE_DEFAULT" ] && [ -d "$REPO_ROOT/../T6-B2CORE" ]; then
    sib="$(to_abs "$REPO_ROOT/../T6-B2CORE")"
    if core_target "$sib" >/dev/null; then CORE_DEFAULT="$sib"; fi
fi

CORE_CHECKOUT=''
CORE_TARGET=''
if [ -n "$OPT_CORE" ]; then
    CORE_CHECKOUT="$(to_abs "$OPT_CORE")" || die "--core-path is empty"
    CORE_TARGET="$(core_target "$CORE_CHECKOUT")" || {
        core_hint "$CORE_CHECKOUT"
        die "--core-path does not point at a T6-B2CORE checkout (needs core/b2core.gsc or b2core.gsc)."
    }
elif [ "$INTERACTIVE" -eq 1 ]; then
    if [ -n "$CORE_DEFAULT" ]; then
        info "Detected: $CORE_DEFAULT (press Enter to use it)"
    else
        info "No checkout detected. Clone https://github.com/B2ORG/T6-B2CORE and enter its path."
    fi
    while [ -z "$CORE_TARGET" ]; do
        answer="$(ask "Path to T6-B2CORE checkout" "$CORE_DEFAULT")"
        if [ -z "$answer" ]; then warn "A path is required (Ctrl+C to abort)."; continue; fi
        CORE_CHECKOUT="$(to_abs "$answer")" || continue
        CORE_TARGET="$(core_target "$CORE_CHECKOUT")" || { CORE_TARGET=''; core_hint "$CORE_CHECKOUT"; }
    done
elif [ -n "$CORE_DEFAULT" ]; then
    CORE_CHECKOUT="$CORE_DEFAULT"
    CORE_TARGET="$(core_target "$CORE_CHECKOUT")"
    info "Using detected checkout (unattended): $CORE_CHECKOUT"
else
    die "No T6-B2CORE checkout found. Pass --core-path PATH or run the script interactively."
fi
ok "Core checkout: $CORE_CHECKOUT"

# ---------------------------------------------------------------- 4. core symlink

step "Linking core"
if [ -L "$CORE_LINK" ]; then
    rm -f -- "$CORE_LINK" || die "Could not remove the existing core symlink."
    info "Removed the previous core symlink."
elif [ -d "$CORE_LINK" ]; then
    if [ -n "$(ls -A -- "$CORE_LINK" 2>/dev/null)" ]; then
        die "$CORE_LINK is a real directory with files in it. Move or delete it yourself, then run setup again."
    fi
    rmdir -- "$CORE_LINK" || die "Could not remove the empty core directory."
    info "Removed an empty core directory."
elif [ -e "$CORE_LINK" ]; then
    die "$CORE_LINK is a file. Move or delete it, then run setup again."
fi
ln -s "$CORE_TARGET" "$CORE_LINK" || die "Could not create the core symlink."
[ -f "$CORE_LINK/b2core.gsc" ] || die "Symlink created but $CORE_LINK/b2core.gsc is not reachable."
ok "core -> $CORE_TARGET"

# ---------------------------------------------------------------- 5. In-game scripts folder

step "In-game scripts folder (optional)"
GAME_DEFAULT="$(json_get game_scripts_dir)"
if [ -z "$GAME_DEFAULT" ]; then
    # Plutonium running under Wine with the default prefix.
    wine_dir="$HOME/.wine/drive_c/users/${USER:-$(id -un)}/AppData/Local/Plutonium-oldstable/storage/t6/raw/scripts/zm"
    if [ -d "$wine_dir" ]; then GAME_DEFAULT="$wine_dir"; fi
fi

GAME_MODE='keep'   # set = write GAME_DIR, clear = write null, keep = leave the file's value
GAME_DIR=''
if [ -n "$OPT_GAME" ]; then
    GAME_DIR="$(to_abs "$OPT_GAME")" || die "--game-scripts-dir is empty"
    GAME_MODE='set'
elif [ "$INTERACTIVE" -eq 1 ]; then
    info 'Used by the builder to link built scripts into the game. Enter = accept, "-" = skip.'
    [ -z "$GAME_DEFAULT" ] || info "Detected: $GAME_DEFAULT"
    while :; do
        answer="$(ask "In-game scripts folder" "$GAME_DEFAULT")"
        if [ -z "$answer" ]; then GAME_MODE='keep'; break; fi
        if [ "$answer" = "-" ]; then GAME_MODE='clear'; break; fi
        GAME_DIR="$(to_abs "$answer")" || continue
        if [ -d "$GAME_DIR" ]; then GAME_MODE='set'; break; fi
        read -r -p "    $GAME_DIR does not exist. Create it? [y/N] " yn || yn=''
        case "$yn" in
            y|Y|yes|YES) mkdir -p -- "$GAME_DIR" || die "Could not create $GAME_DIR"; GAME_MODE='set'; break ;;
        esac
        GAME_DIR=''
    done
elif [ -n "$GAME_DEFAULT" ]; then
    GAME_DIR="$GAME_DEFAULT"
    GAME_MODE='set'
fi
if [ "$GAME_MODE" = 'set' ]; then
    [ -d "$GAME_DIR" ] || warn "Folder does not exist yet: $GAME_DIR"
    ok "In-game scripts folder: $GAME_DIR"
else
    info "Skipped; you can set it later in the builder."
fi

# ---------------------------------------------------------------- 6. .b2local.json

step "Writing .b2local.json"
B2_SETUP_LOCAL="$LOCAL_JSON" B2_SETUP_CORE="$CORE_CHECKOUT" B2_SETUP_GAME="$GAME_DIR" B2_SETUP_GAME_MODE="$GAME_MODE" \
"$PYTHON" -I - <<'PY' || die "Failed to write .b2local.json (see Python output above)."
import json, os, shutil
path = os.environ['B2_SETUP_LOCAL']
data = {}
if os.path.exists(path):
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError('top level is not an object')
    except (ValueError, OSError) as e:
        shutil.copyfile(path, path + '.bak')
        print('Backed up unreadable .b2local.json to .b2local.json.bak (%s)' % e)
        data = {}
data['core_checkout'] = os.environ['B2_SETUP_CORE']
mode = os.environ.get('B2_SETUP_GAME_MODE', 'keep')
if mode == 'set':
    data['game_scripts_dir'] = os.environ['B2_SETUP_GAME']
elif mode == 'clear' or 'game_scripts_dir' not in data:
    data['game_scripts_dir'] = None
tmp = path + '.tmp'
with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
    json.dump(data, f, indent=4, ensure_ascii=False)
    f.write('\n')
os.replace(tmp, path)
PY
ok "$LOCAL_JSON"

# ---------------------------------------------------------------- 7. Summary

FINAL_GAME="$(json_get game_scripts_dir)"
printf '\n%sSetup complete%s\n' "$C_OK" "$C_OFF"
printf '  Python        : %s (%s)%s\n' "$PY_VER" "$PYTHON" "$([ "$TK_OK" -eq 1 ] || printf '  - tkinter MISSING')"
printf '  gsc-tool      : %s\n' "${GSC_TOOL:-MISSING (see warning above)}"
printf '  core          : %s -> %s\n' "$CORE_LINK" "$CORE_TARGET"
printf '  core_checkout : %s\n' "$CORE_CHECKOUT"
printf '  game scripts  : %s\n' "${FINAL_GAME:-not set}"
printf '\nNext: from the patch root, run "python3 %s" (GUI) or "python3 %s --cli" (CLI).\n' "$BUILDER" "$BUILDER"
exit 0
