"""领域异常与错误码。"""


class HallError(Exception):
    code = "hall_error"
    status = 400

    def __init__(self, message: str, **extra: object) -> None:
        super().__init__(message)
        self.message = message
        self.extra = extra


class ValidationError(HallError):
    code = "validation_error"
    status = 422


class NotFound(HallError):
    code = "not_found"
    status = 404


class Conflict(HallError):
    code = "conflict"
    status = 409


class Unauthorized(HallError):
    code = "unauthorized"
    status = 401


class Forbidden(HallError):
    code = "forbidden"
    status = 403
