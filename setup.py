import os
import shutil
import subprocess
import sys


def _load_requirements(req_path: str) -> list[str]:
    if not os.path.isfile(req_path):
        return []
    reqs: list[str] = []
    with open(req_path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.split("#", 1)[0].strip()
            if line:
                reqs.append(line)
    return reqs


def _run_step(desc: str, cmd: list[str], cwd: str | None = None, required: bool = True) -> bool:
    print(f"\n[+] {desc}...")
    try:
        subprocess.run(cmd, cwd=cwd, check=True)
        return True
    except subprocess.CalledProcessError as e:
        msg = f"    Error: {desc} failed (exit code {e.returncode})."
        print(msg)
        if required:
            return False
    except Exception as e:
        print(f"    Warning: {desc} encountered an issue: {e}")
        if required:
            return False
    return True


def main() -> int:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    os.chdir(base_dir)

    if sys.version_info < (3, 10):
        print(f"[!] Python 3.10+ is required (detected {sys.version.split()[0]}).")
        return 1

    print("=" * 60)
    print("   AMIGO VOICE ASSISTANT — SETUP")
    print("=" * 60)
    print(f"[+] Python runtime: {sys.version.split()[0]} ({sys.executable})")

    # 1. Install only the required Python dependencies
    req_path = os.path.join(base_dir, "requirements.txt")
    if not os.path.isfile(req_path):
        print(f"[!] Missing requirements.txt at {req_path}")
        return 1

    if not _run_step(
        "Installing Python dependencies",
        [sys.executable, "-m", "pip", "install", "-r", req_path],
        required=True,
    ):
        return 1

    # 2. Build Frontend UI only if pre-built dist is missing
    ui_dir = os.path.join(base_dir, "ui_app")
    dist_dir = os.path.join(ui_dir, "dist")
    if os.path.isdir(ui_dir):
        has_dist = os.path.isdir(dist_dir) and bool(os.listdir(dist_dir))
        if has_dist:
            print("\n[+] Web UI: Pre-built distribution is ready.")
        else:
            npm_bin = shutil.which("npm")
            if npm_bin:
                _run_step("Installing UI dependencies", [npm_bin, "install"], cwd=ui_dir, required=False)
                _run_step("Building Web UI bundle", [npm_bin, "run", "build"], cwd=ui_dir, required=False)
            else:
                print("\n[!] Web UI dist is missing and npm was not found; skipping UI build.")

    # 3. Ensure runtime data & model directories exist
    os.makedirs(os.path.join(base_dir, "rag_data"), exist_ok=True)
    os.makedirs(os.path.join(base_dir, "models"), exist_ok=True)

    # 4. Verify local llama-server binary
    llama_exe = os.path.join(base_dir, "amigo", "lib", "llama", "llama-server.exe" if sys.platform == "win32" else "llama-server")
    if os.path.isfile(llama_exe) or shutil.which("llama-server.exe" if sys.platform == "win32" else "llama-server"):
        print("[+] Local LLM server binary: Ready.")
    else:
        print(f"[!] Warning: llama-server binary not found at {llama_exe} or in PATH.")

    # 5. Verify / download required AI models
    print("\n[+] Checking AI models...")

    model_name_display = "Ternary Bonsai 2 9B"
    try:
        from amigo.core.llm_agent import ensure_model_downloaded, get_active_model_info, get_model_path

        model_info = get_active_model_info()
        model_name_display = model_info.get("name", model_name_display)
        model_path = get_model_path()
        if model_info.get("downloaded") or (os.path.isfile(model_path) and os.path.getsize(model_path) > 500_000_000):
            print(f" -> LLM ({model_name_display}): Ready at {model_path}")
        else:
            print(f" -> Downloading LLM ({model_name_display}, ~{model_info.get('size_gb', '?')}GB)...")
            ensure_model_downloaded()
    except Exception as e:
        print(f"    LLM model check note: {e}")

    try:
        from amigo.utils.tts import get_stt_recognizer, is_stt_available

        print(" -> Checking Faster-Whisper Offline STT...")
        get_stt_recognizer()
        if is_stt_available():
            print("    Faster-Whisper STT: Ready.")
        else:
            print("    Faster-Whisper model will be fetched on first voice input.")
    except Exception as e:
        print(f"    STT check note: {e}")

    try:
        from amigo.utils.tts import _SUPERTONIC_MODEL_DIR, _get_engine, get_tts_engine_name

        print(" -> Checking Supertonic 3 Offline TTS...")
        if os.path.isfile(os.path.join(_SUPERTONIC_MODEL_DIR, "onnx", "tts.json")) or _get_engine() is not None:
            print(f"    {get_tts_engine_name()}: Ready.")
        else:
            print(f"    Supertonic 3 assets not found in {_SUPERTONIC_MODEL_DIR}.")
    except Exception as e:
        print(f"    TTS check note: {e}")

    print("\n" + "=" * 60)
    print("           AMIGO SETUP COMPLETED SUCCESSFULLY!")
    print("=" * 60)
    print("\nActive Engine Stack:")
    print(f"  LLM   : {model_name_display}")
    print("  TTS   : Supertonic 3 (44.1kHz offline ONNX)")
    print("  STT   : Faster-Whisper (offline)")
    print("  Vision: Windows Media OCR (winocr)")
    print("\nHow to launch Amigo:")
    print("  1. Web Dashboard (Recommended):")
    print(f"     {sys.executable} -m amigo.ui.server")
    print("     (Then open http://localhost:5000 in your browser)")
    print("\n  2. Terminal Voice & Type Mode:")
    print(f'     {sys.executable} "{os.path.join("scripts", "amigo_main.py")}"')
    print("=" * 60 + "\n")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("egg_info", "dist_info", "bdist_wheel", "sdist", "develop"):
        from setuptools import find_packages, setup

        setup(
            name="amigo-assistant",
            version="2.0.0",
            description="Local Offline Agentic AI Voice Assistant for Windows",
            python_requires=">=3.10",
            packages=find_packages(include=["amigo", "amigo.*"]),
            install_requires=_load_requirements(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")
            ),
        )
    else:
        raise SystemExit(main())
