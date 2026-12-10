"""
Tiza.ia - Página web de consultas jurídicas con ayuda de IA
Hecho con Python y Flask.

La idea: el usuario escribe una consulta, el programa se la manda a la
inteligencia artificial de Google (Gemini) y le muestra la respuesta.
Tiene registro, inicio de sesion e historial de consultas.
"""

import os
import time
import sqlite3
import requests
from functools import wraps
from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, jsonify
)
from werkzeug.security import generate_password_hash, check_password_hash

# ------------------------------------------------------------------
# Configuracion
# ------------------------------------------------------------------
app = Flask(__name__)

# Clave que Flask usa para manejar las sesiones (saber quien inicio sesion).
app.secret_key = os.environ.get("SECRET_KEY", "clave-secreta-de-desarrollo-cambiar")

# Donde se guarda la base de datos (un archivo dentro de la carpeta data).
DB_PATH = os.path.join(os.path.dirname(__file__), "data", "tizaia.db")

# La clave de Gemini se lee de afuera para no dejarla escrita en el codigo.
# Por eso hay que ponerla en la terminal antes de arrancar.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODELO = "gemini-3.5-flash-lite"

# Esto le dice a la IA como debe comportarse antes de cada pregunta.
CONTEXTO_IA = (
    "Eres Tiza.ia, un asistente de orientación jurídica educativa para "
    "directivos docentes e instituciones educativas en Colombia. Responde de "
    "forma clara, profesional y breve. Aclara siempre que es orientación "
    "educativa y no reemplaza a un abogado. Consulta del usuario: "
)


# ------------------------------------------------------------------
# Base de datos
# ------------------------------------------------------------------
def get_db():
    # Abre la conexion con la base de datos.
    conexion = sqlite3.connect(DB_PATH)
    conexion.row_factory = sqlite3.Row  # para poder usar los nombres de las columnas
    return conexion


def init_db():
    # Crea las tablas la primera vez (si ya existen, no hace nada).
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conexion = get_db()
    conexion.executescript("""
        CREATE TABLE IF NOT EXISTS usuarios (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre        TEXT    NOT NULL,
            institucion   TEXT,
            correo        TEXT    NOT NULL UNIQUE,
            password_hash TEXT    NOT NULL,
            rol           TEXT    NOT NULL DEFAULT 'basico',
            creado_en     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS consultas (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL,
            pregunta   TEXT    NOT NULL,
            respuesta  TEXT    NOT NULL,
            creado_en  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (usuario_id) REFERENCES usuarios (id)
        );
    """)
    conexion.commit()
    conexion.close()


# ------------------------------------------------------------------
# Candado para las paginas que piden estar logueado
# ------------------------------------------------------------------
def login_requerido(f):
    # Si alguien entra a una pagina privada sin iniciar sesion, lo mandamos al login.
    @wraps(f)
    def envoltura(*args, **kwargs):
        if "usuario_id" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return envoltura


# ------------------------------------------------------------------
# Paginas (rutas)
# ------------------------------------------------------------------
@app.route("/")
def inicio():
    # Pagina de entrada: si ya esta logueado va a la app, si no al login.
    if "usuario_id" in session:
        return redirect(url_for("app_principal"))
    return redirect(url_for("login"))


@app.route("/registro", methods=["GET", "POST"])
def registro():
    # Crea una cuenta nueva.
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()
        institucion = request.form.get("institucion", "").strip()
        correo = request.form.get("correo", "").strip().lower()
        password = request.form.get("password", "")
        rol = request.form.get("rol", "basico")

        # Revisar que no falten los campos importantes.
        if not nombre or not correo or not password:
            flash("Por favor completa todos los campos obligatorios.", "error")
            return render_template("registro.html")

        # Guardamos la contrasena encriptada (hash), no tal cual.
        hash_pw = generate_password_hash(password)

        try:
            conexion = get_db()
            conexion.execute(
                "INSERT INTO usuarios (nombre, institucion, correo, password_hash, rol) "
                "VALUES (?, ?, ?, ?, ?)",
                (nombre, institucion, correo, hash_pw, rol)
            )
            conexion.commit()
            conexion.close()
        except sqlite3.IntegrityError:
            # Esto salta si el correo ya estaba registrado.
            flash("Ese correo ya está registrado.", "error")
            return render_template("registro.html")

        flash("Cuenta creada con éxito. Ya puedes iniciar sesión.", "ok")
        return redirect(url_for("login"))

    return render_template("registro.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    # Inicia sesion con correo y contrasena.
    if request.method == "POST":
        correo = request.form.get("correo", "").strip().lower()
        password = request.form.get("password", "")

        conexion = get_db()
        usuario = conexion.execute(
            "SELECT * FROM usuarios WHERE correo = ?", (correo,)
        ).fetchone()
        conexion.close()

        # Revisamos que el usuario exista y que la contrasena coincida.
        if usuario and check_password_hash(usuario["password_hash"], password):
            session["usuario_id"] = usuario["id"]
            session["usuario_nombre"] = usuario["nombre"]
            session["usuario_rol"] = usuario["rol"]
            return redirect(url_for("app_principal"))
        else:
            flash("Correo o contraseña incorrectos.", "error")

    return render_template("login.html")


@app.route("/salir")
def salir():
    # Cierra la sesion.
    session.clear()
    return redirect(url_for("login"))


@app.route("/app")
@login_requerido
def app_principal():
    # Pantalla principal. Traemos el historial del usuario para mostrarlo.
    conexion = get_db()
    historial = conexion.execute(
        "SELECT * FROM consultas WHERE usuario_id = ? ORDER BY creado_en DESC",
        (session["usuario_id"],)
    ).fetchall()
    conexion.close()
    return render_template("app.html", historial=historial)


@app.route("/consultar", methods=["POST"])
@login_requerido
def consultar():
    # Aqui recibimos la pregunta, se la mandamos a Gemini y devolvemos la respuesta.
    datos = request.get_json()
    pregunta = (datos.get("pregunta") or "").strip()

    if not pregunta:
        return jsonify({"error": "La consulta está vacía."}), 400

    if not GEMINI_API_KEY:
        return jsonify({"error": "El servidor no tiene configurada la API key de Gemini."}), 500

    # Armamos la direccion de Gemini y el mensaje que le vamos a enviar.
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        + GEMINI_MODELO + ":generateContent?key=" + GEMINI_API_KEY
    )
    cuerpo = {"contents": [{"parts": [{"text": CONTEXTO_IA + pregunta}]}]}

    # A veces Gemini esta lento o lleno, asi que si falla lo intentamos de nuevo
    # (hasta 3 veces, esperando un poco mas cada vez).
    MAX_INTENTOS = 3
    respuesta = None
    ultimo_error = ""
    for intento in range(1, MAX_INTENTOS + 1):
        try:
            respuesta = requests.post(url, json=cuerpo, timeout=120)
        except requests.exceptions.RequestException as e:
            # Si no se pudo conectar, guardamos el error y volvemos a intentar.
            ultimo_error = str(e)
            respuesta = None
            if intento < MAX_INTENTOS:
                time.sleep(2 * intento)
                continue
            break

        # Si Gemini dice que esta ocupado (503 o 429), esperamos y reintentamos.
        if respuesta.status_code in (503, 429) and intento < MAX_INTENTOS:
            time.sleep(2 * intento)
            continue
        break

    # Si despues de intentarlo varias veces no respondio, avisamos.
    if respuesta is None:
        return jsonify({"error": "No se pudo conectar con la IA tras varios intentos. "
                                 "El servicio puede estar lento; intenta de nuevo. (" + ultimo_error + ")"}), 502

    if respuesta.status_code != 200:
        # Si vino un error, intentamos leer el mensaje que manda Google.
        detalle = ""
        try:
            detalle = ": " + respuesta.json()["error"]["message"]
        except Exception:
            pass
        return jsonify({"error": "La IA respondió con error " + str(respuesta.status_code) + detalle}), 502

    # Sacamos el texto de la respuesta (viene metido dentro de varios niveles).
    datos_ia = respuesta.json()
    try:
        texto = datos_ia["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError):
        return jsonify({"error": "La IA respondió sin texto (posible filtro de seguridad)."}), 502

    # Guardamos la consulta en el historial del usuario.
    conexion = get_db()
    conexion.execute(
        "INSERT INTO consultas (usuario_id, pregunta, respuesta) VALUES (?, ?, ?)",
        (session["usuario_id"], pregunta, texto)
    )
    conexion.commit()
    conexion.close()

    return jsonify({"respuesta": texto})


# ------------------------------------------------------------------
# Arranque
# ------------------------------------------------------------------
# Creamos las tablas al iniciar, por si es la primera vez.
init_db()

if __name__ == "__main__":
    # El debug=True ayuda a ver los errores mientras uno trabaja.
    app.run(debug=True, port=5000)
