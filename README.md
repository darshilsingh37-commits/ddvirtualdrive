# DDVirtualDrive

**DDVirtualDrive** turns your **TeraBox**, **Google Drive**, **OneDrive**, **Dropbox**, **MEGA**, **S3**, **Backblaze B2**, and **WebDAV** accounts into persistent **local Windows virtual drives** (`Z:\`, `G:\`, etc.).

## Features
- **Direct TeraBox Integration:** Built-in local WebDAV bridge backed by TeraBox's web API (supports directory listing, HTTP Range streaming, chunked uploads, rename, move, copy, and delete).
- **One-Click TeraBox Browser Sign-In:** Opens an Edge/Chrome sign-in window and captures your session automatically, or lets you paste your `ndus` cookie directly.
- **Native Windows Disk Compatibility:** Mounts via `rclone mount --vfs-cache-mode full` + **WinFsp** as a local fixed disk (`DRIVE_FIXED`), allowing standard Windows file operations and native installation/execution of compatible `.exe` apps and games.
- **Multi-Cloud & Multi-Drive:** Mount TeraBox alongside Google Drive, OneDrive, Dropbox, MEGA, S3, B2, or WebDAV on separate drive letters simultaneously.
- **Survives Restarts:** Encrypted credentials (Windows DPAPI), persistent local SSD VFS cache, System Tray background mode, and automatic Windows startup/re-mount on logon.

## Requirements
- Windows 10 / 11 (x64)
- [WinFsp](https://winfsp.dev/rel/) (auto-detected; can be installed with one click inside Settings or via `winget install WinFsp.WinFsp`)

## Run from Source
```powershell
pip install -r requirements.txt
python main.py
```

## Build Standalone EXE
```powershell
python build_exe.py
```
