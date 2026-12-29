import os
import time

import psycopg
from flask import Flask, render_template, request

FLAG = os.environ.get("FLAG", "SUGUS{flag_de_prueba}")
BOOKS = [
    ("El guardián de los puertos", "Marina Solé", 1998),
    ("Cartas a un cortafuegos", "Iván Lara", 2004),
    ("La noche de los paquetes perdidos", "Rosa Quintana", 2011),
    ("Manual del buen administrador", "Tomás Vega", 1987),
    ("Diecisiete formas de contar hasta uno", "Aitana Ruiz", 2019),
]


def connect():
    return psycopg.connect(host=os.environ["DB_HOST"], dbname="club", user="club", password=os.environ["DB_PASSWORD"], connect_timeout=5)


def fill():
    with connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS books (title text, author text, year int)")
        db.execute("CREATE TABLE IF NOT EXISTS reservado (nota text)")
        db.execute("TRUNCATE books, reservado")
        db.cursor().executemany("INSERT INTO books VALUES (%s, %s, %s)", BOOKS)
        db.execute("INSERT INTO reservado VALUES (%s)", (FLAG,))


# The database takes a few seconds to accept connections, so keep trying.
for attempt in range(60):
    try:
        fill()
        break
    except psycopg.OperationalError:
        time.sleep(1)
else:
    raise SystemExit("La base de datos no responde.")

app = Flask(__name__)


@app.get("/")
def search():
    text, books, error = request.args.get("q", ""), [], None
    try:
        with connect() as db:
            # The vulnerability: user input is pasted into the query.
            books = db.execute(f"SELECT title, author, year FROM books WHERE title ILIKE '%{text}%' ORDER BY 1".encode()).fetchall()
    except psycopg.Error as e:
        error = f"Error de la base de datos: {e}"
    return render_template("search.html", text=text, books=books, error=error)
