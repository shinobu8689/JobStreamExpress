import shutil
import tempfile
from pathlib import Path


ORIGINAL_PROFILE_DIR = Path.home() / ".job_scraper_profile"
RECOVERED_PROFILE_DIR = Path.home() / ".job_scraper_profile_recovered"

_PROFILE_FILES = (
    "Local State",
    "Default/Preferences",
    "Default/Secure Preferences",
    "Default/Cookies",
    "Default/Network/Cookies",
    "Default/Login Data",
    "Default/Web Data",
)
_PROFILE_DIRECTORIES = (
    "Default/Local Storage",
    "Default/IndexedDB",
    "Default/Service Worker/Database",
)
_PROFILE_LOCKS = ("SingletonLock", "SingletonCookie", "SingletonSocket")


def active_profile_dir() -> Path:
    if RECOVERED_PROFILE_DIR.is_dir():
        return RECOVERED_PROFILE_DIR
    return ORIGINAL_PROFILE_DIR


def profile_is_locked(profile_dir: Path) -> bool:
    return any(
        (profile_dir / name).exists() or (profile_dir / name).is_symlink()
        for name in _PROFILE_LOCKS
    )


def recover_profile(
    source: Path = ORIGINAL_PROFILE_DIR,
    destination: Path = RECOVERED_PROFILE_DIR,
) -> Path:
    if not source.is_dir():
        raise FileNotFoundError(f"Browser profile not found: {source}")
    if destination.exists():
        raise FileExistsError(f"Recovered browser profile already exists: {destination}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=f"{destination.name}-staging-",
        dir=destination.parent,
    ) as temporary_dir:
        staging_dir = Path(temporary_dir) / "profile"
        staging_dir.mkdir()

        for relative_path in _PROFILE_FILES:
            source_path = source / relative_path
            if not source_path.is_file():
                continue
            target_path = staging_dir / relative_path
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, target_path)

        for relative_path in _PROFILE_DIRECTORIES:
            source_path = source / relative_path
            if source_path.is_dir():
                target_path = staging_dir / relative_path
                target_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(source_path, target_path)

        (staging_dir / "Default").mkdir(exist_ok=True)
        staging_dir.rename(destination)

    return destination
