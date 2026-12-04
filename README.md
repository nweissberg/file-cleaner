<div align="center">

# ✨ FILE CLEANER
### Your files. Your workspace. Your flow.

**A thoughtfully designed desktop workspace for organizing files, exploring media, and previewing 3D creations — powered by Imaginy Preview.**

![Status](https://img.shields.io/badge/status-active%20development-8b5cf6?style=for-the-badge)
![Windows](https://img.shields.io/badge/Windows-planned-0078D4?style=for-the-badge&logo=windows&logoColor=white)
![macOS](https://img.shields.io/badge/macOS-planned-111827?style=for-the-badge&logo=apple&logoColor=white)
![Linux](https://img.shields.io/badge/Linux-planned-FCC624?style=for-the-badge&logo=linux&logoColor=black)

**🗂️ Organize** · **👁️ Preview** · **🧊 Explore 3D** · **🪟 Multitask** · **🔒 Stay in control**

[✨ Discover](#-meet-the-workspace) · [🚀 Get started](#-getting-started) · [⌨️ Shortcuts](#️-keyboard-shortcuts) · [🔗 Integration](#-how-the-two-projects-work-together) · [🛠️ Troubleshooting](#️-troubleshooting) · [🤝 Contribute](#-contributing)

</div>

---

> [!IMPORTANT]
> **Release transparency:** File Cleaner and Imaginy Preview are under active development. This README documents the intended cross-platform distribution and known project workflows. **Installer filenames, download links, build scripts, supported OS versions, and exact CLI commands must be verified against each repository before publication.** No download or install command below is presented as available unless a release has actually been published.

## 🌌 Meet the workspace

File Cleaner is more than a file browser: it brings navigation, rich previews, flexible floating windows, and useful tools into a single desktop experience. **Imaginy Preview** is the companion preview engine that can stand on its own and also powers the preview experience inside File Cleaner.

| 🗂️ **File Cleaner** | 🧊 **Imaginy Preview** |
|:--|:--|
| Your main workspace for browsing and managing files | Your focused viewer for supported files and 3D assets |
| File selection, contextual actions, and workspace navigation | Rich inspection, preview controls, and file information |
| Floating picture-in-picture workflows | Reusable standalone preview experience |
| Uses Imaginy Preview as an integrated component | Can be used independently of File Cleaner |

### 💫 Highlights

- **🧭 File navigation:** Explore your folders and work with selected files in a desktop-oriented interface.
- **👁️ Instant preview workflows:** Open a preview without losing your place in the file explorer.
- **🪟 Floating picture-in-picture:** Keep reference content visible while working elsewhere; preserve the floating state when reopening a preview.
- **🧊 3D-oriented viewing:** Inspect supported 3D assets with the dedicated Imaginy Preview experience.
- **ℹ️ On-demand details:** Show or hide the preview's file-information footer without closing the viewer.
- **🎛️ Customizable resources:** Access browser and AI-agent resources from the workspace sidebar, where supported.
- **📦 Archive actions:** Extract supported archive formats through file actions, where implemented.
- **🔐 Safety-minded operations:** Require PIN confirmation for designated destructive actions.

> [!NOTE]
> Feature availability can vary by build and operating system. Consult release notes and in-app controls for the version you have installed.

## 🚀 Getting started

### 1. Choose your operating system

<details open>
<summary><strong>🪟 Windows</strong></summary>

1. Open the **File Cleaner Releases** page when the repository is published.
2. Download the Windows installer for your system **if one is available** (typically `.exe` or `.msi`).
3. Verify the publisher and any published checksum or signature.
4. Run the installer and follow the on-screen prompts.
5. Launch **File Cleaner** from the Start menu.
6. Complete the first-run PIN setup described below.
7. Install Imaginy Preview separately only if the release instructions require it; otherwise use the integrated previewer.

**Release link:** _Add verified GitHub Releases URL here._

</details>

<details>
<summary><strong>🍎 macOS</strong></summary>

1. Open the **File Cleaner Releases** page when available.
2. Choose the build matching your Mac's processor (**Apple silicon** or **Intel**) if both are provided.
3. Download the published macOS package (for example, `.dmg` or `.pkg`).
4. Follow its installation instructions, then launch File Cleaner from **Applications**.
5. If macOS blocks the application, review its publisher and use the appropriate **Privacy & Security** approval flow **only if you trust the download**.
6. Create your own PIN on first launch.
7. Use Imaginy Preview through File Cleaner, or launch its standalone release if provided.

**Release link:** _Add verified GitHub Releases URL here._

</details>

<details>
<summary><strong>🐧 Linux</strong></summary>

1. Open the **File Cleaner Releases** page when available.
2. Select a package compatible with your distribution and CPU architecture (such as `.AppImage`, `.deb`, or `.rpm`, **if published**).
3. Follow the release-specific installation instructions; do not assume packages are interchangeable.
4. Start File Cleaner using your desktop's application launcher or the documented launch command.
5. Create your own PIN on first launch.
6. Install or run Imaginy Preview separately only when required by that release.

**Release link:** _Add verified GitHub Releases URL here._

</details>

### 2. 🔑 Set your PIN on first launch

The first time File Cleaner starts, it **should prompt you to create your own PIN** before allowing PIN-protected actions. Choose a PIN you can remember, confirm it in the application, and keep it private.

> [!CAUTION]
> **Never share your PIN.** It must not be bundled with installers, embedded in source code, included in screenshots or documentation, or transmitted to maintainers. The application must not ship with a preset developer PIN. PIN recovery and secure storage behavior must be verified before public release.

### 3. 🎉 Explore your first file

1. Open a folder in **File Cleaner**.
2. Select an image, media file, or supported 3D asset.
3. Press **Space** to open its preview.
4. Press **I** to toggle the preview's information footer.
5. Move the preview into **picture-in-picture** mode when you want it floating above your workspace.
6. Press **Space** again to close the preview; reopening should preserve its chosen presentation mode.

## 🔗 How the two projects work together

```mermaid
flowchart TD
    U[🧑 User] --> FC[🗂️ File Cleaner]
    FC --> FS[📁 File explorer & actions]
    FC --> PV[👁️ Integrated preview]
    PV --> IP[🧊 Imaginy Preview engine]
    S[🚀 Standalone Imaginy Preview] --> IP
    IP --> M[🖼️ Media & supported 3D files]
```

**The relationship is intentionally one-way:** File Cleaner **depends on** the Imaginy Preview integration for its preview experience; Imaginy Preview is designed to **also work independently**.

| Scenario | What to use |
|---|---|
| Browse, organize, or manage folders | **File Cleaner** |
| Preview a selected file while browsing | **File Cleaner + integrated Imaginy Preview** |
| Inspect an asset without the file-management workspace | **Standalone Imaginy Preview** |
| Develop or troubleshoot the viewer itself | **Imaginy Preview repository** |
| Develop file operations or workspace behavior | **File Cleaner repository** |

### 🧩 Compatibility and release coordination

When publishing the two repositories, maintainers should:

1. Document which **Imaginy Preview version** each File Cleaner release requires.
2. Package the preview dependency with File Cleaner **or** clearly explain how it is installed and discovered.
3. Test a fresh installation, upgrade, and uninstall on each supported operating system.
4. Publish matching release notes and checksums for downloadable artifacts.
5. Avoid requiring users to clone both repositories merely to run a production installer.

## ⌨️ Keyboard shortcuts

| Key / gesture | Expected behavior |
|:--|:--|
| `Space` | Open or close the selected file's preview |
| `I` | Toggle the **file-information footer** inside the preview (not the preview itself) |
| Drag a floating window | Reposition the picture-in-picture window |
| Click the preview | Intentionally focus and interact with the preview |
| Scroll the tab strip | Navigate horizontally through tabs, where supported |

**Focus matters:** Opening a preview should leave keyboard focus on the file explorer until you deliberately interact with the preview. Floating windows should preserve their layout mode until you explicitly return them to the main interface.

## 🪟 A workspace that remembers how you work

The picture-in-picture experience is designed around continuity:

- **Float once, keep floating:** Closing and reopening a preview should not unexpectedly dock it.
- **Keep your selection:** Previewing a file should not steal focus from your explorer.
- **Inspect without interruption:** The `I` shortcut changes information visibility, while `Space` controls preview visibility.
- **See your tools:** Floating-window menus should expose their useful controls when entering picture-in-picture mode.
- **Arrange naturally:** Window-edge snapping and placement previews are part of the intended desktop workflow; verify availability in your release.

## 🛡️ Security & privacy

We want a beautiful app **and** a trustworthy one.

| 🔒 Principle | What it means |
|---|---|
| **Your PIN is yours** | Each user creates their own PIN; no shared default PIN |
| **Secrets stay secret** | No API keys, tokens, client secrets, credentials, or `.env` files in Git |
| **Destructive actions require care** | Protected deletion and cleanup actions should ask for PIN confirmation |
| **Least privilege** | Only request filesystem and OS permissions needed for the requested feature |
| **Safe releases** | Distribute builds through verified release pages with checksums/signatures where available |
| **Local-first expectations** | Clearly disclose any network, AI, browser, or third-party services used by enabled features |

### 🔐 Repository hygiene checklist

Before any public push:

- [ ] Exclude `.env`, `.env.*`, private keys, certificates, token files, local credentials, and PIN material.
- [ ] Publish a **sanitized** `.env.example` only when configuration is needed, with placeholder values and no real secrets.
- [ ] Scan **Git history**, not just the latest working tree, for accidentally committed secrets.
- [ ] Rotate and revoke any credential that was ever exposed.
- [ ] Confirm first-launch PIN enrollment and protected-action behavior.
- [ ] Review dependencies, licenses, network access, and platform permissions.
- [ ] Verify that installers do not contain development credentials or personal data.

> [!WARNING]
> Adding `.env` to `.gitignore` **does not remove it from previous commits**. Clean the repository history and rotate exposed credentials before making a repository public.

## 🧑‍💻 Developers & contributors

The projects are intended to live in **separate repositories**, each with its own source code, issues, releases, and development instructions.

```text
📦 File Cleaner repository
├── 📄 README.md
├── 📄 CONTRIBUTING.md          (recommended)
├── 📄 SECURITY.md              (recommended)
├── 📄 LICENSE                  (choose and publish a license)
└── 🧩 Application source       (actual structure varies)

📦 Imaginy Preview repository
├── 📄 README.md
├── 📄 CONTRIBUTING.md          (recommended)
├── 📄 SECURITY.md              (recommended)
├── 📄 LICENSE                  (choose and publish a license)
└── 🧊 Previewer source         (actual structure varies)
```

### 🏗️ Build from source

**Exact commands are repository-specific.** Before publishing this section as a runnable guide, verify and document:

| Step | Information to supply |
|---|---|
| Prerequisites | Runtime, package manager, compiler, SDK, and supported versions |
| Clone | Actual GitHub repository URL for each project |
| Install | Verified dependency installation command |
| Configure | Safe `.env.example` and documented variables, if applicable |
| Develop | Verified local development command and ports |
| Test | Unit, integration, and smoke-test commands |
| Build | OS-specific packaging commands and artifact locations |
| Release | Signing, checksums, versioning, and upload process |

> [!TIP]
> For maintainers: add tested `scripts/` or CI workflows for **Windows, macOS, and Linux** so contributors can reproduce official builds. Never ask end users to paste private credentials into an issue or support ticket.

### 🤝 Contributing

Want to help make file management and 3D previewing better? Contributions in accessibility, cross-platform compatibility, performance, documentation, testing, and user experience are welcome **once the repositories and contribution process are published**.

Please open an issue describing the problem or proposal before major changes. For bug reports, include the app version, operating system, reproducible steps, expected behavior, and actual behavior — **without personal files, secrets, or PINs**.

## 🛠️ Troubleshooting

<details>
<summary><strong>👁️ The preview does not open</strong></summary>

Confirm that a supported file is selected. Try reopening the app. If the problem persists, check the release notes for supported formats and whether the Imaginy Preview dependency is bundled or requires separate installation.

</details>

<details>
<summary><strong>🧊 A 3D asset fails to display</strong></summary>

Check whether its format is supported by your installed version. Try a smaller known-good sample. Record the file format, approximate size, app version, and any non-sensitive error message when filing an issue.

</details>

<details>
<summary><strong>🪟 The floating preview resets or steals focus</strong></summary>

This is not the intended workflow. Note whether it happens after `Space`, file selection, or window docking, then report the exact reproduction steps and your OS.

</details>

<details>
<summary><strong>🔑 I cannot complete PIN setup</strong></summary>

Do not attempt to use a developer PIN or share yours with anyone. Consult the version's official recovery guidance. **A recovery procedure must be implemented and documented before public release**; this README does not invent one.

</details>

<details>
<summary><strong>🧰 The installer will not run</strong></summary>

Verify the package matches your OS and processor architecture, comes from an official release, and passes any provided integrity checks. Consult the platform-specific release notes for signing or permission requirements.

</details>

## 🗺️ Roadmap to a public release

- [ ] Publish separate, sanitized GitHub repositories.
- [ ] Verify the Imaginy Preview ↔ File Cleaner version contract.
- [ ] Produce and test signed or appropriately verified **Windows** installers.
- [ ] Produce and test **macOS** builds for supported architectures.
- [ ] Produce and test **Linux** packages for supported distributions.
- [ ] Test first-run PIN setup and protected destructive operations.
- [ ] Validate install, update, uninstall, and rollback workflows.
- [ ] Publish checksums, release notes, and compatibility tables.
- [ ] Add real screenshots, a short demo, and verified download links.
- [ ] Complete accessibility, privacy, and security reviews.

## ❓ Frequently asked questions

**Do I need both applications?**  
Not necessarily. Imaginy Preview is designed to run on its own. File Cleaner uses its preview functionality, so a particular File Cleaner release may bundle or require it. Follow that release's verified installation notes.

**Will it run on Windows, macOS, and Linux?**  
Cross-platform installers are the **distribution goal**. Only platforms with published, tested builds should be described as currently supported.

**Does pressing `I` close the preview?**  
No. `I` toggles the preview's information footer. `Space` opens and closes the preview.

**Can I keep the preview floating?**  
That is the intended picture-in-picture behavior, including after closing and reopening it.

**Is my PIN included with the project?**  
Absolutely not. Each user should choose their own PIN at first launch.

**Where can I download the applications?**  
Official release links will be added here after the repositories and verified installers are published.

---

<div align="center">

### ✨ Less friction. More creation.

**File Cleaner** makes room for your workflow. **Imaginy Preview** brings your files and 3D creations into focus.

Made for curious people, makers, artists, developers, and everyone who believes desktop software can feel delightful.

**🗂️ File Cleaner × 🧊 Imaginy Preview**

*Built with care. Designed to grow.*

</div>
