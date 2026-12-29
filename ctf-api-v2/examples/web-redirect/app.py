import os
import secrets
import sqlite3

from flask import Flask, redirect, render_template, request, session

app = Flask(__name__)
app.secret_key = secrets.token_bytes(32)
FLAG = os.environ.get("FLAG", "SUGUS{flag_de_prueba}")


def connect():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE users (name TEXT, password TEXT)")
    db.execute("INSERT INTO users VALUES ('encargado', ?)", (secrets.token_hex(16),))
    return db


@app.get("/")
def index():
    return redirect("/taquilla" if session.get("user") else "/login")


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        name, password = request.form.get("name", ""), request.form.get("password", "")
        # The vulnerability: user input is pasted into the query.
        query = f"SELECT name FROM users WHERE name = '{name}' AND password = '{password}'"
        try:
            row = connect().execute(query).fetchone()
        except (sqlite3.Error, sqlite3.Warning) as e:
            row, error = None, f"Error de la base de datos: {e}"
        if row:
            session["user"] = row[0]
            return redirect("/taquilla")
        error = error or "Usuario o contraseña incorrectos."
    return render_template("login.html", error=error)


@app.get("/taquilla")
def locker():
    if not session.get("user"):
        return redirect("/login")
    return render_template("locker.html", user=session["user"], flag=FLAG)


@app.get("/salir")
def logout():
    session.clear()
    return redirect("/login")
