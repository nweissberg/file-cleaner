#!/bin/bash
set -u

export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

REPO="nweissberg/file-cleaner"
TAG="v1.1.0"
IMAGINY_OUT="/Users/nyco3d/Documents/Imaginy-master/source/myworks/out"
IMAGINY_TAR="/tmp/imaginy-static.tar.gz"
DMG_PATH="$SCRIPT_DIR/release/File-Cleaner-Apple-Silicon-Test.dmg"

pause_on_exit() {
    echo ""
    read -r -p "Press Enter to close this window..."
}
trap pause_on_exit EXIT

step() {
    echo ""
    echo "============================================================"
    echo "STEP $1: $2"
    echo "============================================================"
}

# --- Step 1: Check git & gh ---
step 1 "Verify Git and GitHub CLI"
if ! command -v git >/dev/null 2>&1; then
    echo "Error: git is not installed."
    exit 1
fi
if ! command -v gh >/dev/null 2>&1; then
    echo "GitHub CLI (gh) not found. Trying to install via Homebrew..."
    if command -v brew >/dev/null 2>&1; then
        brew install gh || { echo "Failed to install gh."; exit 1; }
    else
        echo "Please install GitHub CLI from https://cli.github.com/ and re-run."
        exit 1
    fi
fi
echo "git and gh are available."

# --- Step 2: Authenticate gh ---
step 2 "Authenticate with GitHub"
if ! gh auth status -h github.com >/dev/null 2>&1; then
    echo "GitHub CLI is not authenticated (or token expired). Starting login..."
    gh auth login -h github.com -p https -w || { echo "GitHub login failed."; exit 1; }
fi
gh auth setup-git >/dev/null 2>&1 || true
echo "Authenticated with GitHub."

# --- Step 3: Commit any new local files (like README.md or this script) ---
step 3 "Ensure local git branch is clean and committed"
if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    git init -b main
fi
if [[ -d .git/rebase-merge || -d .git/rebase-apply ]]; then
    echo "Clearing an unfinished rebase from a previous run..."
    git rebase --abort || rm -rf .git/rebase-merge .git/rebase-apply
fi
if git show-ref --verify --quiet refs/heads/main; then
    git checkout main
else
    git checkout -B main
fi
if [[ -n "$(git status --porcelain)" ]]; then
    echo "Uncommitted changes detected. Staging and committing..."
    git add .
    git commit -m "Update File Cleaner release files and documentation" || true
fi
echo "Local branch '$(git branch --show-current)' is ready."

# --- Step 4: Create private repo (or connect existing) and push main ---
step 4 "Create private repository $REPO and push main"
if gh repo view "$REPO" >/dev/null 2>&1; then
    echo "Repository $REPO already exists on GitHub. Linking origin and pushing..."
    if ! git remote get-url origin >/dev/null 2>&1; then
        git remote add origin "https://github.com/$REPO.git"
    else
        git remote set-url origin "https://github.com/$REPO.git"
    fi
    git push -u origin main || {
        echo "Push failed. Rebasing local main onto origin/main..."
        git fetch origin main
        if ! git rebase origin/main; then
            echo "Rebase conflict. Keeping this project's README and continuing..."
            git checkout --theirs -- README.md 2>/dev/null || true
            git add README.md
            GIT_EDITOR=true git rebase --continue || { echo "Could not finish rebase."; exit 1; }
        fi
        git push -u origin main || { echo "Could not push main."; exit 1; }
    }
else
    gh repo create "$REPO" --private --source=. --remote=origin --push || {
        echo "Repo creation failed. Checking if remote was added..."
        git push -u origin main || { echo "Could not create or push $REPO."; exit 1; }
    }
fi
echo "Code pushed to https://github.com/$REPO"

# --- Step 5: Package Imaginy 3D static export ---
step 5 "Package Imaginy 3D static export"
if [[ -d "$IMAGINY_OUT" && -f "$IMAGINY_OUT/3dworld/embed/preview.html" ]]; then
    echo "Creating $IMAGINY_TAR from $IMAGINY_OUT..."
    ASSETS=()
    for rel in 3dworld/embed/preview.html _next/static hdri matcaps workers image/engine image/icon; do
        if [[ -e "$IMAGINY_OUT/$rel" ]]; then
            ASSETS+=("$rel")
        fi
    done
    tar -czf "$IMAGINY_TAR" -C "$IMAGINY_OUT" "${ASSETS[@]}" || { echo "Failed to archive Imaginy assets."; exit 1; }
    echo "Created $IMAGINY_TAR ($(du -h "$IMAGINY_TAR" | awk '{print $1}'))."
else
    echo "Warning: Imaginy static export not found at $IMAGINY_OUT."
    echo "Windows/Linux GitHub Actions builds require imaginy-static.tar.gz on the release."
fi

# --- Step 6: Create or update GitHub Release $TAG ---
step 6 "Create or update GitHub Release $TAG"
if git rev-parse "$TAG" >/dev/null 2>&1; then
    if ! git merge-base --is-ancestor "$TAG" HEAD; then
        echo "Moving $TAG onto the current main history..."
        git tag -f "$TAG" HEAD
    fi
else
    git tag "$TAG" HEAD
fi

UPLOAD_ARGS=()
[[ -f "$IMAGINY_TAR" ]] && UPLOAD_ARGS+=("$IMAGINY_TAR")
[[ -f "$DMG_PATH" ]] && UPLOAD_ARGS+=("${DMG_PATH}#File-Cleaner-Apple-Silicon.dmg")

if gh release view "$TAG" --repo "$REPO" >/dev/null 2>&1; then
    echo "Release $TAG already exists. Uploading updated assets..."
    if (( ${#UPLOAD_ARGS[@]} > 0 )); then
        gh release upload "$TAG" "${UPLOAD_ARGS[@]}" --repo "$REPO" --clobber || { echo "Asset upload failed."; exit 1; }
    fi
else
    gh release create "$TAG" "${UPLOAD_ARGS[@]}" \
        --repo "$REPO" \
        --title "File Cleaner $TAG" \
        --notes "Cross-platform File Cleaner release for macOS (Apple Silicon), Windows (x64), and Linux (x64)." || {
            echo "Release creation failed."
            exit 1
        }
fi

# --- Step 7: Push tag to trigger Windows & Linux GitHub Actions builds ---
step 7 "Push tag $TAG to trigger Windows & Linux installer builds"
git push origin "$TAG" || git push origin "$TAG" --force

echo ""
echo "============================================================"
echo "ALL DONE!"
echo "Repository: https://github.com/$REPO"
echo "Actions:    https://github.com/$REPO/actions"
echo "Release:    https://github.com/$REPO/releases/tag/$TAG"
echo "============================================================"
