"""Build and package EasyProxy standalone Windows distribution."""
# The Cloudflare/Turnstile solver (Trawl) is not in the zip: its browser alone is
# ~1.3 GB, so services/trawl_install.py fetches it on first start.
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
BIN_DIR = ROOT_DIR / "bin"
DATA_DIR = ROOT_DIR / "data"
DIST_DIR = ROOT_DIR / "dist"

WIREPROXY_URL = "https://github.com/windtf/wireproxy/releases/download/v1.1.3/wireproxy_windows_amd64.tar.gz"
TOR_BUNDLE_URL = "https://archive.torproject.org/tor-package-archive/torbrowser/14.0.9/tor-expert-bundle-windows-x86_64-14.0.9.tar.gz"
CLOUDFLARED_URL = "https://github.com/cloudflare/cloudflared/releases/download/2026.11.2/cloudflared-windows-amd64.exe"
CLOUDFLARED_SHA256 = "555b46c85582461d189cac30d14ad05480d612613801be9f110b8ce08c5b2113"


def download_file(url: str, dest: Path) -> None:
    print(f"Downloading {url} -> {dest.name}...")
    dest.parent.mkdir(parents=True, exist_ok=True)
    urllib.request.urlretrieve(url, dest)


def prepare_binaries() -> None:
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    wireproxy_exe = BIN_DIR / "wireproxy.exe"
    if not wireproxy_exe.is_file():
        archive = ROOT_DIR / "temp_wireproxy.tar.gz"
        download_file(WIREPROXY_URL, archive)
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                if Path(member.name).name.lower() in ("wireproxy.exe", "wireproxy"):
                    member.name = "wireproxy.exe"
                    tar.extract(member, path=BIN_DIR)
        archive.unlink(missing_ok=True)
        print("Extracted wireproxy.exe")

    # tor MUST NOT be installed as "tor.exe": a Windows security component
    # blocks TLS traffic of processes literally named "tor.exe" (handshakes
    # abort on every relay), while the identical binary bootstraps fine under
    # any other name. It therefore ships as "torclient.exe".
    tor_exe = BIN_DIR / "torclient.exe"
    legacy_tor_exe = BIN_DIR / "tor.exe"
    lyrebird_exe = BIN_DIR / "lyrebird.exe"
    if legacy_tor_exe.is_file():
        legacy_tor_exe.rename(tor_exe)
        print("Renamed bin/tor.exe -> bin/torclient.exe (tor.exe is blocked by Windows)")
    if not tor_exe.is_file() or not lyrebird_exe.is_file():
        archive = ROOT_DIR / "temp_tor.tar.gz"
        download_file(TOR_BUNDLE_URL, archive)
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                name_lower = Path(member.name).name.lower()
                if name_lower == "tor.exe":
                    member.name = "torclient.exe"
                    tar.extract(member, path=BIN_DIR)
                elif name_lower == "lyrebird.exe":
                    member.name = "lyrebird.exe"
                    tar.extract(member, path=BIN_DIR)
                elif name_lower == "geoip":
                    member.name = "geoip"
                    tar.extract(member, path=DATA_DIR)
                elif name_lower == "geoip6":
                    member.name = "geoip6"
                    tar.extract(member, path=DATA_DIR)
        archive.unlink(missing_ok=True)
        print("Extracted torclient.exe, lyrebird.exe, geoip")

    cloudflared_exe = BIN_DIR / "cloudflared.exe"
    if not cloudflared_exe.is_file():
        temp_cf = BIN_DIR / "cloudflared.exe.tmp"
        download_file(CLOUDFLARED_URL, temp_cf)
        actual_sha = hashlib.sha256(temp_cf.read_bytes()).hexdigest().lower()
        if actual_sha != CLOUDFLARED_SHA256:
            temp_cf.unlink(missing_ok=True)
            raise RuntimeError(f"cloudflared.exe SHA256 mismatch: {actual_sha}")
        temp_cf.replace(cloudflared_exe)
        print("Downloaded cloudflared.exe")


def ensure_node_modules() -> None:
    """PPV/NTV runners import happy-dom; easyproxy.spec bundles node_modules."""
    node = shutil.which("node") or next(
        (str(p) for p in (BIN_DIR / "node.exe", ROOT_DIR / "node.exe") if p.is_file()), None
    )
    if not node:
        print("WARNING: node not found. Install Node.js or place node.exe in bin/, "
              "otherwise PPV/NTV extraction will fail in the exe.")

    marker = ROOT_DIR / "node_modules" / "happy-dom" / "package.json"
    if marker.exists():
        print("happy-dom already installed.")
        return
    npm = shutil.which("npm")
    if not npm:
        print("WARNING: npm not found. Install Node.js and run "
              "'npm install --no-save happy-dom@20.10.6' before building, "
              "otherwise PPV/NTV extraction will fail in the exe.")
        return
    print("Installing happy-dom for the PPV/NTV runners...")
    subprocess.run([npm, "install", "--no-save", "happy-dom@20.10.6"],
                   cwd=ROOT_DIR, check=True)


def build_easyproxy_exe() -> None:
    ensure_node_modules()
    print("Building EasyProxy.exe with PyInstaller...")
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "easyproxy.spec", "--clean", "-y"],
        cwd=ROOT_DIR,
        check=True
    )


def assemble_distribution() -> Path:
    print("Assembling final distribution...")
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    # Drop a stale solver bundle from previous builds; Trawl is external now.
    dist_flare = DIST_DIR / "flaresolverr"
    if dist_flare.exists():
        shutil.rmtree(dist_flare)

    # Ensure bin/ is copied to dist/bin/
    dist_bin = DIST_DIR / "bin"
    dist_bin.mkdir(parents=True, exist_ok=True)
    for exe in BIN_DIR.glob("*.exe"):
        shutil.copy2(exe, dist_bin / exe.name)

    # Ensure data/ is copied to dist/data/
    dist_data = DIST_DIR / "data"
    dist_data.mkdir(parents=True, exist_ok=True)
    for item in DATA_DIR.glob("*"):
        if item.is_file():
            shutil.copy2(item, dist_data / item.name)

    # Create zip archive in ROOT_DIR / "release_assets"
    release_dir = ROOT_DIR / "release_assets"
    release_dir.mkdir(parents=True, exist_ok=True)
    zip_path = release_dir / "EasyProxy-windows-amd64.zip"
    print(f"Creating zip archive: {zip_path.name}...")
    if zip_path.exists():
        zip_path.unlink()

    base_name = str(release_dir / "EasyProxy-windows-amd64")
    shutil.make_archive(base_name, "zip", root_dir=DIST_DIR)
    print(f"Distribution archive ready: {zip_path} ({zip_path.stat().st_size} bytes)")
    return zip_path


def main() -> None:
    prepare_binaries()
    build_easyproxy_exe()
    zip_path = assemble_distribution()
    print(f"\nAll done! Standalone release package: {zip_path}")


if __name__ == "__main__":
    main()
