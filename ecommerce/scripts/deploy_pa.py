#!/usr/bin/env python
"""
Script de despliegue automático en 1 comando hacia PythonAnywhere (100% vía API v0, sin SSH).

Ideal para cuentas de PythonAnywhere sin acceso SSH habilitado (código 254).
Utiliza exclusivamente la API oficial v0:
    https://www.pythonanywhere.com/api/v0/user/{PA_USERNAME}/

Flujo automatizado (fail-fast):
1. Verifica que no existan cambios locales sin commitear y ejecuta `git push` a `origin`.
2. Consulta `GET /consoles/` buscando una consola Bash activa (`executable == "bash"` o consola Bash
   en virtualenv iniciada desde el navegador).
3. Envía la secuencia de despliegue mediante `POST /consoles/{id}/send_input/`:
   activación de `.venv`, `git pull`, `pip install -r requirements.txt`,
   `python manage.py migrate --noinput` y `python manage.py collectstatic --noinput`,
   emitiendo `__DEPLOY_OK__` o `__DEPLOY_ERR__`.
4. Hace polling cada 3 segundos a `GET /consoles/{id}/get_latest_output/` (timeout máx. 180 s)
   mostrando el progreso en vivo hasta confirmar `__DEPLOY_OK__` (o abortar ante `__DEPLOY_ERR__`).
5. Recarga la Web App con `POST /webapps/{PA_DOMAIN}/reload/` (con fallback automático a `GET /webapps/`
   si el dominio configurado difiere del dominio interno de PythonAnywhere) y valida HTTP 200 OK.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

ECOMMERCE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = ECOMMERCE_DIR.parent

PA_API_BASE = "https://www.pythonanywhere.com/api/v0/user"
POLL_INTERVAL_SECONDS = 3
POLL_TIMEOUT_SECONDS = 180

ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def _limpiar_ansi(texto: str) -> str:
    """Elimina secuencias de escape ANSI/VT100 para imprimir salida limpia en consola."""
    limpio = ANSI_ESCAPE_RE.sub("", texto)
    return limpio.replace("\r\n", "\n").replace("\r", "\n")


def _banner(paso: str, titulo: str) -> None:
    print(f"\n{'=' * 70}")
    print(f"[{paso}] {titulo}")
    print(f"{'=' * 70}")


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


def _headers_pa(api_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Token {api_token}",
        "Accept": "application/json",
    }


def paso_1_git_push(skip_git_check: bool = False) -> str:
    _banner("1/4", "Verificando estado local de Git y ejecutando git push a origin")
    estado = _run_local(["git", "status", "--porcelain"], cwd=REPO_ROOT)
    if estado and not skip_git_check:
        _fail(
            "Hay cambios locales sin commitear en el repositorio.\n"
            "Hacé commit o descartá los cambios antes de desplegar:\n" + estado
        )

    rama = _run_local(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=REPO_ROOT)
    print(f"  -> Rama activa: {rama}")
    _run_local(["git", "push", "origin", rama], cwd=REPO_ROOT)
    print("  [OK] Cambios locales sincronizados con origin.")
    return rama


def paso_2_buscar_consola_bash(username: str, api_token: str) -> tuple[int, str]:
    _banner("2/4", "Buscando consola Bash activa en PythonAnywhere (GET /consoles/)")
    url_consoles = f"{PA_API_BASE}/{username}/consoles/"
    headers = _headers_pa(api_token)

    try:
        resp = requests.get(url_consoles, headers=headers, timeout=20)
    except requests.RequestException as exc:
        _fail(f"Error de red al consultar {url_consoles}: {exc}")

    if resp.status_code != 200:
        _fail(
            f"GET /consoles/ devolvió HTTP {resp.status_code}: {resp.text[:300]}\n"
            "Verificá que PA_USERNAME y PA_API_TOKEN sean válidos en ecommerce/.env."
        )

    consolas: list[dict[str, Any]] = resp.json() if resp.text else []

    # Priorizar consolas con executable == "bash", seguidas por consolas Bash en virtualenv
    exactas_bash = [
        c for c in consolas if str(c.get("executable") or "").strip().lower() == "bash"
    ]
    otras_bash = [
        c
        for c in consolas
        if c not in exactas_bash
        and (
            "bash" in str(c.get("executable") or "").lower()
            or "bash" in str(c.get("name") or "").lower()
        )
    ]
    candidatas = exactas_bash + otras_bash

    if not candidatas:
        _fail(
            "No se encontró ninguna consola Bash abierta en tu cuenta de PythonAnywhere.\n"
            f"Abrí una consola Bash desde el navegador en:\n"
            f"  https://www.pythonanywhere.com/user/{username}/consoles/\n"
            "(La API de PythonAnywhere requiere que la consola se haya iniciado al menos una vez "
            "desde el navegador para aceptar comandos vía send_input)."
        )

    # Verificar cuál de las consolas Bash está efectivamente iniciada y responde a get_latest_output
    for consola in candidatas:
        cid = consola.get("id")
        cname = consola.get("name") or f"Console {cid}"
        cexec = consola.get("executable")
        url_out = f"{PA_API_BASE}/{username}/consoles/{cid}/get_latest_output/"
        try:
            r_out = requests.get(url_out, headers=headers, timeout=15)
        except requests.RequestException:
            continue

        if r_out.status_code == 200:
            baseline = (r_out.json() or {}).get("output", "")
            print(f"  [OK] Consola Bash activa detectada: ID={cid} ({cname} | executable={cexec})")
            return int(cid), str(baseline)

    ids_encontrados = ", ".join(str(c.get("id")) for c in candidatas)
    _fail(
        f"Se encontraron consolas Bash registradas (IDs: {ids_encontrados}), pero ninguna tiene un proceso activo iniciado.\n"
        f"Ingresá por única vez a https://www.pythonanywhere.com/user/{username}/consoles/, "
        "hacé clic en una consola Bash para despertarla y volvé a ejecutar este comando."
    )
    return 0, ""


def paso_3_ejecutar_deploy_en_consola(
    username: str,
    api_token: str,
    console_id: int,
    baseline_output: str,
    project_path: str,
) -> None:
    _banner(
        "3/4",
        f"Ejecutando secuencia de deploy en consola #{console_id} ({project_path})",
    )
    headers = _headers_pa(api_token)
    url_input = f"{PA_API_BASE}/{username}/consoles/{console_id}/send_input/"
    url_output = f"{PA_API_BASE}/{username}/consoles/{console_id}/get_latest_output/"

    # Usamos variable de prefijo D_TAG="__DEPLOY" para que el eco del comando tipeado en la PTY
    # no contenga literalmente "__DEPLOY_OK__" ni "__DEPLOY_ERR__" antes de que termine de ejecutarse.
    comando_remoto = (
        f'D_TAG="__DEPLOY"; '
        f'( cd {project_path} '
        f'&& source .venv/bin/activate '
        f'&& git pull '
        f'&& pip install -r requirements.txt '
        f'&& python manage.py migrate --noinput '
        f'&& python manage.py collectstatic --noinput '
        f') && echo "${{D_TAG}}_OK__" || echo "${{D_TAG}}_ERR__"\n'
    )

    print("  -> Enviando comandos vía POST /consoles/{id}/send_input/ ...")
    try:
        r_send = requests.post(
            url_input,
            headers=headers,
            json={"input": comando_remoto},
            timeout=20,
        )
    except requests.RequestException as exc:
        _fail(f"Error de red en POST /consoles/{console_id}/send_input/: {exc}")

    if r_send.status_code != 200:
        _fail(
            f"POST /consoles/{console_id}/send_input/ falló con HTTP {r_send.status_code}: {r_send.text[:300]}\n"
            f"Asegurate de que la consola #{console_id} esté abierta/iniciada en el navegador."
        )

    print(
        f"  -> Esperando resultado (polling cada {POLL_INTERVAL_SECONDS}s, máx. {POLL_TIMEOUT_SECONDS}s)..."
    )

    inicio = time.monotonic()
    impreso_len = len(baseline_output)
    ancla_baseline = baseline_output[-120:] if baseline_output else ""

    while (time.monotonic() - inicio) < POLL_TIMEOUT_SECONDS:
        time.sleep(POLL_INTERVAL_SECONDS)
        try:
            r_out = requests.get(url_output, headers=headers, timeout=15)
        except requests.RequestException as exc:
            print(f"  [Aviso] Reintentando lectura de consola tras error temporal: {exc}")
            continue

        if r_out.status_code != 200:
            _fail(
                f"GET /consoles/{console_id}/get_latest_output/ devolvió HTTP {r_out.status_code}: {r_out.text[:250]}"
            )

        output_total = str((r_out.json() or {}).get("output", ""))

        # Extraer únicamente la porción nueva posterior al baseline previo al send_input
        if ancla_baseline and ancla_baseline in output_total:
            pos_ancla = output_total.rfind(ancla_baseline) + len(ancla_baseline)
            salida_nueva_ejecucion = output_total[pos_ancla:]
        elif len(output_total) >= len(baseline_output):
            salida_nueva_ejecucion = output_total[len(baseline_output) :]
        else:
            salida_nueva_ejecucion = output_total

        # Imprimir incrementalmente las líneas nuevas en tiempo real
        if len(output_total) > impreso_len:
            delta = output_total[impreso_len:]
            impreso_len = len(output_total)
            delta_limpio = _limpiar_ansi(delta).strip()
            if delta_limpio:
                for linea in delta_limpio.splitlines():
                    print(f"    | {linea}")

        salida_limpia = _limpiar_ansi(salida_nueva_ejecucion)

        if "__DEPLOY_ERR__" in salida_limpia:
            _fail(
                "La ejecución remota en PythonAnywhere reportó '__DEPLOY_ERR__'. "
                "Revisá las líneas anteriores para ver el detalle del fallo."
            )

        if "__DEPLOY_OK__" in salida_limpia:
            print("  [OK] Comandos remotos completados exitosamente (__DEPLOY_OK__).")
            return

    _fail(
        f"Se alcanzó el tiempo máximo de espera ({POLL_TIMEOUT_SECONDS}s) sin recibir "
        "__DEPLOY_OK__ ni __DEPLOY_ERR__ desde la consola de PythonAnywhere."
    )


def paso_4_recargar_webapp(username: str, domain: str, api_token: str) -> None:
    _banner("4/4", f"Recargando Web App en PythonAnywhere (POST /webapps/{domain}/reload/)")
    headers = _headers_pa(api_token)
    url_reload = f"{PA_API_BASE}/{username}/webapps/{domain}/reload/"

    try:
        resp = requests.post(url_reload, headers=headers, timeout=30)
    except requests.RequestException as exc:
        _fail(f"Error de red al recargar Web App '{domain}': {exc}")

    if resp.status_code == 200:
        print(f"  [OK] Web App '{domain}' recargada exitosamente (HTTP 200 OK).")
        return

    print(
        f"  [Aviso] POST /webapps/{domain}/reload/ devolvió HTTP {resp.status_code}. "
        "Consultando GET /webapps/ para detectar el dominio configurado en la cuenta..."
    )
    url_webapps = f"{PA_API_BASE}/{username}/webapps/"
    try:
        r_list = requests.get(url_webapps, headers=headers, timeout=20)
    except requests.RequestException as exc:
        _fail(f"Error de red al consultar GET /webapps/: {exc}")

    if r_list.status_code != 200:
        _fail(
            f"No se pudo recargar '{domain}' (HTTP {resp.status_code}) ni listar /webapps/ "
            f"(HTTP {r_list.status_code}: {r_list.text[:250]})."
        )

    webapps = r_list.json() if r_list.text else []
    dominios = [w.get("domain_name") for w in webapps if isinstance(w, dict) and w.get("domain_name")]
    if not dominios:
        _fail("No se encontraron Web Apps activas en GET /webapps/ para esta cuenta.")

    dominio_activo = dominios[0]
    print(f"  -> Web App activa encontrada: {dominio_activo}. Ejecutando reload...")
    url_fallback = f"{PA_API_BASE}/{username}/webapps/{dominio_activo}/reload/"
    try:
        r_rel = requests.post(url_fallback, headers=headers, timeout=30)
    except requests.RequestException as exc:
        _fail(f"Error de red al recargar '{dominio_activo}': {exc}")

    if r_rel.status_code == 200:
        print(f"  [OK] Web App '{dominio_activo}' recargada exitosamente (HTTP 200 OK).")
    else:
        _fail(
            f"Falló la recarga de '{dominio_activo}' con HTTP {r_rel.status_code}: {r_rel.text[:300]}"
        )


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(
        description="Despliegue automático a PythonAnywhere usando únicamente la API oficial v0."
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

    if not pa_api_token:
        _fail(
            "PA_API_TOKEN está vacío en ecommerce/.env.\n"
            f"Copiá tu token desde https://www.pythonanywhere.com/user/{pa_username}/account/#api_token "
            "y pegalo en PA_API_TOKEN dentro de ecommerce/.env."
        )

    print(f"Iniciando deploy vía API v0 de PythonAnywhere -> usuario='{pa_username}', dominio='{pa_domain}'")

    paso_1_git_push(skip_git_check=args.skip_git_check)
    console_id, baseline = paso_2_buscar_consola_bash(username=pa_username, api_token=pa_api_token)
    paso_3_ejecutar_deploy_en_consola(
        username=pa_username,
        api_token=pa_api_token,
        console_id=console_id,
        baseline_output=baseline,
        project_path=pa_project_path,
    )
    paso_4_recargar_webapp(username=pa_username, domain=pa_domain, api_token=pa_api_token)

    print(f"\n{'*' * 70}")
    print("¡DESPLIEGUE VÍA API DE PYTHONANYWHERE COMPLETADO CON ÉXITO!")
    print(f"{'*' * 70}\n")


if __name__ == "__main__":
    main()
