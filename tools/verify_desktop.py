"""Inspect built Linux packages without installing them. Never publish."""
import argparse
import json
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import time
from email.parser import BytesHeaderParser
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parents[1]
MACHINES = {"x64": ("x86_64", "amd64", 62), "arm64": ("aarch64", "arm64", 183)}
VERSION = json.loads((ROOT / "package.json").read_text())["version"]


def normalize(name):
    return re.sub("[-_.]+", "-", name).lower()


def inventory(resources, arch):
    venv = resources / "venv"
    manifest = json.loads((venv / "cinesort-runtime.json").read_text())
    py = manifest["python"]
    version = f'{py["major"]}.{py["minor"]}'
    site = venv / "lib" / f"python{version}" / "site-packages"
    problems = []
    if manifest["arch"] != arch or manifest["builtFor"] != arch:
        problems.append("wrong runtime target")
    cfg = (venv / "pyvenv.cfg").read_text()
    if not re.search(rf"^version\s*=\s*{re.escape(version)}(?:\.|$)", cfg, re.M):
        problems.append("interpreter version disagrees with manifest")
    if py["major"] != 3 or py["minor"] < 11:
        problems.append("unsupported Python")
    if list((venv / "lib").glob("python*/site-packages")) != [site]:
        problems.append("unexpected Python trees")
    expected = {normalize(name): pin for name, pin in re.findall(
        r"^([\w.-]+)==(\S+)", (ROOT / "requirements.lock").read_text(), re.M)}
    installed = {}
    for metadata in sorted(site.glob("*.dist-info/METADATA")):
        info = BytesHeaderParser().parsebytes(metadata.read_bytes())
        name = normalize(info["Name"])
        if name in installed:
            problems.append(f"duplicate {name}")
        installed[name] = info["Version"]
    # venv bootstrap tools vary by interpreter and are listed separately.
    bootstrap = ("pip", "setuptools") if version == "3.11" else ("pip",)
    tools = {key: installed.pop(key) for key in bootstrap if key in installed}
    for name in sorted(expected.keys() | installed.keys()):
        if expected.get(name) != installed.get(name):
            problems.append(f"{name}: expected {expected.get(name)}, got {installed.get(name)}")
    extensions = list(site.rglob("*.so"))
    if not extensions:
        problems.append("missing native extensions")
    for binary in [resources.parent / "cinesort", *extensions]:
        with binary.open("rb") as stream:
            header = stream.read(20)
        if header[:6] != b"\x7fELF\x02\x01" or int.from_bytes(header[18:20], "little") != MACHINES[arch][2]:
            problems.append(f"wrong architecture: {binary.name}")
    return {"arch": arch, "python": version, "installed": installed, "tools": tools, "problems": problems}


def unpack(package, work):
    tree = work / "tree"
    if package.suffix == ".AppImage":
        # Type 2 AppImages append SquashFS after the ELF section headers.
        with package.open("rb") as src:
            header = src.read(64)
        offset = int.from_bytes(header[40:48], "little") + (
            int.from_bytes(header[58:60], "little") * int.from_bytes(header[60:62], "little"))
        subprocess.run(["unsquashfs", "-no-progress", "-quiet", "-o", str(offset),
                        "-d", tree, package], check=True)
        return tree / "resources"
    if package.suffix == ".deb":
        subprocess.run(["dpkg-deb", "-x", package, tree], check=True)
    else:
        tree.mkdir()
        with tempfile.TemporaryFile(dir=work) as archive:
            subprocess.run(["rpm2cpio", package], stdout=archive, check=True)
            archive.seek(0)
            subprocess.run(["cpio", "-idm", "--quiet", "--no-absolute-filenames"],
                           cwd=tree, stdin=archive, check=True)
    return tree / "opt/CineSort/resources"


def healthy(process, url, timeout=30):
    deadline = time.monotonic() + timeout
    opener = build_opener(ProxyHandler({}))
    while time.monotonic() < deadline and process.poll() is None:
        try:
            with opener.open(url, timeout=1) as response:
                if response.status == 200 and json.load(response).get("status") == "ok":
                    return process.poll() is None
        except (OSError, ValueError):
            pass
        time.sleep(.2)
    return False


def smoke(resources, work, timeout=30):
    env = dict(HOME=str(work), PATH=os.environ["PATH"], CINESORT_DATA_DIR=str(work / "data"),
               CINESORT_UPDATE_CHECK="0", PYTHONDONTWRITEBYTECODE="1", PIP_NO_INDEX="1")
    python = resources / "venv/bin/python3"
    # Fail instead of silently importing the host's packages on a broken link.
    if not python.is_file():
        raise RuntimeError("bundled Python link is broken")
    app = resources / "app"
    run = subprocess.run([python, "-I", "-B", app / "app/cli.py", "--version"],
                         cwd=work, env=env, capture_output=True, text=True, timeout=timeout, check=True)
    if run.stdout.strip() != f"CineSort {VERSION}":
        raise RuntimeError("wrong CLI version")
    # Hand the bound descriptor to this child so a different listener cannot
    # satisfy the readiness check between port selection and startup.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        command = [python, "-m", "uvicorn", "app.main:app", "--fd", str(sock.fileno())]
        with subprocess.Popen(command, cwd=app, env=env, pass_fds=(sock.fileno(),),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            try:
                if not healthy(process, f"http://127.0.0.1:{port}/api/health", timeout):
                    raise RuntimeError(f"unhealthy backend, exit={process.poll()}")
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    parser.add_argument("--arch", choices=MACHINES)
    parser.add_argument("--strict", action="store_true", help="fail on dependency drift")
    parser.add_argument("--smoke", action="store_true", help="start CLI and backend for native targets")
    args = parser.parse_args()
    if args.smoke and args.arch and MACHINES[args.arch][0] != platform.machine():
        parser.error("selected target cannot be launched on this runner")
    failed = False
    for arch in ([args.arch] if args.arch else MACHINES):
        machine, deb, _ = MACHINES[arch]
        suffix = "-arm64" if arch == "arm64" else ""
        for name in (f"CineSort-{VERSION}{suffix}.AppImage", f"cinesort_{VERSION}_{deb}.deb",
                     f"cinesort-{VERSION}.{machine}.rpm"):
            with tempfile.TemporaryDirectory() as temp:
                work = Path(temp)
                resources = unpack(args.dist.resolve() / name, work)
                report = inventory(resources, arch)
                print(json.dumps({"artifact": name, **report}), flush=True)
                failed |= bool(report["problems"])
                if args.smoke and machine == platform.machine():
                    smoke(resources, work)
                    print(f"{name}: CLI and health passed")
                else:
                    print(f"{name}: inventory only")
    return int(args.strict and failed)


if __name__ == "__main__":
    sys.exit(main())
