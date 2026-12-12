class IdentityError(Exception):
    """An error safe to translate at the HTTP boundary."""


class ConflictError(IdentityError):
    pass


class StorageError(IdentityError):
    pass


class InvalidAccessToken(IdentityError):
    pass


class AdminSessionRequired(IdentityError):
    pass
