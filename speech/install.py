"""Ставит расшифровку речи: python speech/install.py

Скачивает исходники и модели tinyasr (https://github.com/dkaraush/tinyasr, Apache 2.0), собирает программу
и кладёт рядом: bin/speech и models/. Повторный запуск ничего не делает, пока не изменились файлы в этой папке.
Нужен компилятор C (gcc или Xcode Command Line Tools). Rust, если его нет, скачивается на время сборки.
"""
import gzip
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

FOLDER = Path(__file__).resolve().parent
PROGRAM, MODELS, STAMP = FOLDER / "bin" / "speech", FOLDER / "models", FOLDER / "bin" / "version"

COMMIT = "c2e03f26442ab2e4b9e14c3919a85eede2f86d84"
SOURCES = [
    "Cargo.toml",
    "LICENSE",
    "src/compat.rs",
    "src/context.rs",
    "src/fbank.rs",
    "src/ffi.rs",
    "src/file.rs",
    "src/kernels.rs",
    "src/lib.rs",
    "src/lid/ffi.rs",
    "src/lid/gemm.rs",
    "src/lid/mod.rs",
    "src/model.rs",
    "src/no_std_runtime.rs",
    "src/onnx.rs",
    "src/par.rs",
    "src/pool.rs",
    "src/session.rs",
    "src/text.rs",
    "src/tinypar.rs",
    "src/vad.rs",
    "src/zapformer.rs",
]
SOURCES_SHA256 = "6ccffaf11e5d3068c8b7b8bd0b6258b5e562c3b63fb393d75e8725948be2d0a3"
MODEL_FILES = {
    # имя в models/: (файл в репозитории, sha256)
    "model.tzf": ("models/en-ru-uk.tzf.gz", "5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53"),
    "silero_vad.onnx": ("models/silero_vad.onnx.gz", "4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13"),
    "tinypar.tpar": ("models/tinypar.tpar.gz", "e8b35212b43fd673de7fd86ced813fe44a2b126132a52b1c394d227e04917f4c"),
    "tinylid.bin": ("models/tinylid.bin.gz", "3c5a84e8ef21c8245f07a9fe1f3ea2c0bf1366b2a2db7ecc26668d491ecf8e79"),
}

MIN_RUST = (1, 89)
RUST_VERSION = "1.98.1"
RUST_TARGETS = {
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
    ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
    ("Darwin", "x86_64"): "x86_64-apple-darwin",
    ("Darwin", "arm64"): "aarch64-apple-darwin",
}


def download(url: str) -> bytes:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return response.read()
        except OSError:
            if attempt == 2:
                raise


def fetch(name: str) -> bytes:
    return download(f"https://raw.githubusercontent.com/dkaraush/tinyasr/{COMMIT}/{name}")


def check(data: bytes, sha256: str, name: str) -> None:
    if hashlib.sha256(data).hexdigest() != sha256:
        sys.exit(f"{name}: скачалось не то, что ожидалось")


def version() -> str:
    files = [Path(__file__), FOLDER / "Cargo.toml", FOLDER / "src" / "main.rs"]
    return hashlib.sha256(b"".join(file.read_bytes() for file in files)).hexdigest()


def find_cargo() -> str | None:
    cargo = shutil.which("cargo") or shutil.which("cargo", path=str(Path.home() / ".cargo" / "bin"))
    if not cargo:
        return None
    found = re.search(r"(\d+)\.(\d+)", subprocess.run([cargo, "--version"], capture_output=True, text=True).stdout)
    return cargo if found and tuple(map(int, found.groups())) >= MIN_RUST else None


def install_rust(folder: Path, env: dict) -> str:
    target = RUST_TARGETS.get((platform.system(), platform.machine()))
    if not target:
        sys.exit("Для этой системы поставьте Rust сами: https://rustup.rs")
    print("Скачиваю Rust…", flush=True)
    base = f"https://static.rust-lang.org/rustup/dist/{target}/rustup-init"
    data = download(base)
    check(data, download(base + ".sha256").decode().split()[0], "rustup-init")
    installer = folder / "rustup-init"
    installer.write_bytes(data)
    installer.chmod(0o755)
    env.update(RUSTUP_HOME=str(folder / "rustup"), CARGO_HOME=str(folder / "cargo"))
    subprocess.run([installer, "-y", "--quiet", "--no-modify-path", "--profile", "minimal",
                    "--default-toolchain", RUST_VERSION], env=env, check=True)
    return str(folder / "cargo" / "bin" / "cargo")


def main() -> None:
    if STAMP.exists() and STAMP.read_text() == version():
        print("Расшифровка речи уже установлена")
        return
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        print("Скачиваю tinyasr…", flush=True)
        with ThreadPoolExecutor(8) as pool:
            sources = list(pool.map(fetch, SOURCES))
            models = list(pool.map(fetch, [path for path, _ in MODEL_FILES.values()]))
        check(b"".join(sources), SOURCES_SHA256, "Исходники tinyasr")
        for name, data in zip(SOURCES, sources):
            path = temp / "tinyasr" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        MODELS.mkdir(exist_ok=True)
        for (name, (_, sha256)), data in zip(MODEL_FILES.items(), models):
            check(data, sha256, name)
            (MODELS / name).write_bytes(gzip.decompress(data))

        shutil.copy(FOLDER / "Cargo.toml", temp)
        shutil.copytree(FOLDER / "src", temp / "src")
        env = dict(os.environ, RUSTFLAGS="-A warnings")
        cargo = find_cargo() or install_rust(temp, env)
        print("Собираю…", flush=True)
        subprocess.run([cargo, "build", "--release", "--quiet", "--target-dir", temp / "target"],
                       cwd=temp, env=env, check=True)
        PROGRAM.parent.mkdir(exist_ok=True)
        # Через переименование: работающий бот может прямо сейчас запускать старую программу.
        fresh = PROGRAM.with_suffix(".new")
        shutil.copy(temp / "target" / "release" / "speech", fresh)
        os.replace(fresh, PROGRAM)
    # Секунда тишины: проверяем, что программа запускается и читает модели.
    subprocess.run([PROGRAM, MODELS], input=bytes(64_000), check=True)
    STAMP.write_text(version())
    print("Расшифровка речи установлена")


if __name__ == "__main__":
    main()
