"""Every message here is read by people: say what happened, and in `hint`, what to do about it."""


def issue(code, message, hint=None, path=None):
    return {"code": code, "message": message, "hint": hint, "path": path}


class ApiError(Exception):
    def __init__(self, status, code, message, hint=None, detail=None):
        super().__init__(message)
        self.status, self.code, self.message, self.hint, self.detail = status, code, message, hint, detail

    def body(self):
        return {"error": {"code": self.code, "message": self.message, "hint": self.hint, "detail": self.detail}}


def invalid(message, hint=None, code="invalid_spec"):
    return ApiError(422, code, message, hint)


def not_found():
    return ApiError(404, "not_found", "Esa instancia ya no existe.", "Vuelve a la página del reto y arráncala de nuevo.")


def capacity(message="Ahora mismo no cabe ninguna instancia más.", detail=None):
    return ApiError(429, "capacity", message, "Espera un par de minutos y vuelve a intentarlo.", detail)
