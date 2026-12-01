"""Единый формат ошибки {error_code, message} (п. 3 документа)."""
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str = ""):
        self.status, self.code, self.message = status, code, message


def install_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api(_, e: ApiError):
        return JSONResponse(status_code=e.status,
                            content={"error_code": e.code, "message": e.message})

    @app.exception_handler(RequestValidationError)
    async def _validation(_, e: RequestValidationError):
        # FastAPI по умолчанию отвечает 422, в контракте — 400 invalid_body
        return JSONResponse(status_code=400,
                            content={"error_code": "invalid_body", "message": "неверное тело запроса"})
