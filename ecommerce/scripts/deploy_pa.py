#!/usr/bin/env python
"""
Script de despliegue automático en 1 comando hacia PythonAnywhere.

Uso desde la carpeta `ecommerce/`:
    python scripts/deploy_pa.py

Flujo automatizado (fail-fast):
1. Verifica que no existan cambios locales sin commitear y ejecuta `git push` a `origin`.
2. Se conecta por SSH (`ssh pythonanywhere`) a `PA_PROJECT_PATH`, activa el entorno `.venv`,
   y ejecuta: `git pull`, `pip install -r requirements.txt`, `python manage.py migrate --noinput`
   y `python manage.py collectstatic --noinput`.
3. Recarga la aplicación web llamando a la API oficial de PythonAnywhere:
   `POST https://www.pythonanywhere.com/api/v0/user/{PA_USERNAME}/webapps/{PA_DOMAIN}/reload/`
   con `Authorization: Token {PA_API_TOKEN}`.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

ECOMMERCE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = ECOMMERCE_DIR.parent


def _banner(paso: str, titulo: str) -> None:
    print(f"\n{'=' * 68}")
    print(f"[{paso}] {titulo}")
    print(f"{'=' * 68}")


def _fail(mensaje: str, code: int = 1) -> None:
    print(f"\n[ERROR DEPLOY] {mensaje}", file=sys.stderr)
    sys.exit(code)


def _run_local(cmd: list[str], cwd: Path) -> str:
    print(f"  $ {' '.join(cmd)}")
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        text=True,
        capture_output=True,
    )
    if proc.stdout.strip():
        print(proc.stdout.strip())
    if proc.returncode != 0:
        if proc.stderr.strip():
            print(proc.stderr.strip(), file=sys.stderr)
        _fail(f"El comando local falló con código {proc.returncode}: {' '.join(cmd)}")
    return proc.stdout.strip()


def paso_1_git_push(skip_git_check: bool = False) -> None:
    _banner("1/3", "Verificando estado de Git local y subiendo cambios a origin")
    estado = _run_local(["git", "status", "--porcelain"], cwd=REPO_ROOT)
    if estado and not skip_git_check:
        _fail(
            "Hay cambios locales sin commitear en el repositorio.\n"
            "Hacé commit o descartá los cambios antes de desplegar:\n" + estado
        )

    rama = _run_local(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=REPO_ROOT)
    print(f"  -> Rama activa detectada: {rama}")
    _run_local(["git", "push", "origin", rama], cwd=REPO_ROOT)
    print("  [OK] Repositorio remoto actualizado.")


def paso_2_ssh_pythonanywhere(ssh_alias: str, project_path: str) -> None:
    _banner("2/3", f"Actualizando servidor remoto vía SSH ({ssh_alias}:{project_path})")

    remote_script = f"""set -euo pipefail
TARGET_DIR={project_path}
if [ ! -d "$TARGET_DIR" ]; then
    echo "[ERROR REMOTO] No existe el directorio $TARGET_DIR en PythonAnywhere." >&2
    exit 1
fi
cd "$TARGET_DIR"
echo "-> Directorio remoto: $(pwd)"

if [ -f ".venv/bin/activate" ]; then
    source ".venv/bin/activate"
elif [ -f "../.venv/bin/activate" ]; then
    source "../.venv/bin/activate"
elif [ -d "$HOME/.virtualenvs" ] && ls "$HOME/.virtualenvs"/*/bin/activate >/dev/null 2>&1; then
    VENV_ACT=$(ls "$HOME/.virtualenvs"/*/bin/activate | head -n 1)
    source "$VENV_ACT"
else
    echo "[ERROR REMOTO] No se encontró entorno virtual (.venv ni ~/.virtualenvs)." >&2
    exit 1
fi

echo "-> Python activo: $(which python) ($(python --version))"
echo "-> Ejecutando git pull..."
git pull

echo "-> Instalando dependencias de requirements.txt..."
pip install -r requirements.txt

echo "-> Aplicando migraciones de Django..."
python manage.py migrate --noinput

echo "-> Recolectando archivos estáticos..."
python manage.py collectstatic --noinput
echo "[OK REMOTO] Código, base de datos y estáticos actualizados."
"""

    cmd_ssh = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=20",
        ssh_alias,
        "bash -s",
    ]
    print(f"  $ ssh {ssh_alias} 'git pull && pip install && migrate && collectstatic'")
    proc = subprocess.run(
        cmd_ssh,
        input=remote_script,
        text=True,
    )
    if proc.returncode != 0:
        _fail(
            f"Falló la ejecución remota por SSH en '{ssh_alias}' (código {proc.returncode}).\n"
            "Verificá que tu clave pública (~/.ssh/id_ed25519.pub) esté agregada en "
            "~/.ssh/authorized_keys dentro de PythonAnywhere."
        )


def paso_3_reload_webapp(username: str, domain: str, api_token: str) -> None:
    _banner("3/3", f"Recargando Web App '{domain}' mediante la API de PythonAnywhere")
    if not api_token:
        _fail(
            "PA_API_TOKEN está vacío en ecommerce/.env.\n"
            "Copiá tu API Token desde PythonAnywhere (Account -> API token) y pegalo en PA_API_TOKEN."
        )

    url = f"https://www.pythonanywhere.com/api/v0/user/{username}/webapps/{domain}/reload/"
    headers = {"Authorization": f"Token {api_token}"}

    try:
        response = requests.post(url, headers=headers, timeout=30)
    except requests.RequestException as exc:
        _fail(f"Error de red al conectar con la API de PythonAnywhere: {exc}")

    if response.status_code == 200:
        print(f"  [OK] Web App '{domain}' recargada con éxito (HTTP 200).")
    else:
        _fail(
            f"La API de PythonAnywhere devolvió HTTP {response.status_code}: {response.text[:300]}"
        )


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Despliegue automático a PythonAnywhere.")
    parser.add_argument(
        "--ssh-host",
        default="pythonanywhere",
        help="Alias SSH configurado en ~/.ssh/config (default: pythonanywhere).",
    )
    parser.add_argument(
        "--skip-git-check",
        action="store_true",
        help="Omitir validación de working tree limpio antes de git push.",
    )
    args = parser.parse_args()

    load_dotenv(ECOMMERCE_DIR / ".env", override=True)

    pa_username = os.getenv("PA_USERNAME", "fotografiavitale").strip() or "fotografiavitale"
    pa_domain = os.getenv("PA_DOMAIN", "fotografiavitale.com.ar").strip() or "fotografiavitale.com.ar"
    pa_project_path = (
        os.getenv("PA_PROJECT_PATH", "~/Fotografiavitale/ecommerce").strip()
        or "~/Fotografiavitale/ecommerce"
    )
    pa_api_token = os.getenv("PA_API_TOKEN", "").strip()

    print(f"Iniciando deploy automático de Fotografía Vitale -> {pa_domain} ({pa_username})")

    if not pa_api_token:
        _fail(
            "PA_API_TOKEN no está configurado en ecommerce/.env.\n"
            "Obtenelo en https://www.pythonanywhere.com/user/"
            f"{pa_username}/account/#api_token y agregalo a ecommerce/.env antes de desplegar."
        )

    paso_1_git_push(skip_git_check=args.skip_git_check)
    paso_2_ssh_pythonanywhere(ssh_alias=args.ssh_host, project_path=pa_project_path)
    paso_3_reload_webapp(username=pa_username, domain=pa_domain, api_token=pa_api_token)

    print(f"\n{'*' * 68}")
    print(f"¡DESPLIEGUE COMPLETADO CON ÉXITO EN https://{pa_domain}!")
    print(f"{'*' * 68}\n")


if __name__ == "__main__":
    main()
