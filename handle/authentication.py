from functools import lru_cache
from urllib.parse import urlsplit

import jwt
from django.conf import settings
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientError, PyJWTError
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed


@lru_cache(maxsize=2)
def get_jwks_client(jwks_url):
    return PyJWKClient(jwks_url)


class NeonAuthUser:
    """Minimal authenticated user object built from a verified Neon JWT."""

    is_authenticated = True
    is_anonymous = False
    is_active = True
    is_staff = False
    is_superuser = False

    def __init__(self, claims):
        self.id = claims["sub"]
        self.pk = self.id
        self.email = claims.get("email", "")
        self.name = claims.get("name", "")
        self.username = self.email or self.id

    def __str__(self):
        return self.username


class NeonJWTAuthentication(BaseAuthentication):
    """Verify Neon Managed Better Auth bearer tokens for Django REST Framework."""

    def authenticate(self, request):
        auth_header = get_authorization_header(request).split()
        if not auth_header:
            return None
        if auth_header[0].lower() != b"bearer":
            return None
        if len(auth_header) != 2:
            raise AuthenticationFailed("Invalid Authorization header.")

        try:
            token = auth_header[1].decode("utf-8")
        except UnicodeDecodeError as error:
            raise AuthenticationFailed("Invalid bearer token.") from error

        auth_url = getattr(settings, "AUTH_URL", "")
        jwks_url = getattr(settings, "JWKS_URL", "")
        if not auth_url or not jwks_url:
            raise AuthenticationFailed("Neon Auth is not configured on the backend.")

        try:
            parsed_auth_url = urlsplit(auth_url)
            if parsed_auth_url.scheme not in {"http", "https"} or not parsed_auth_url.netloc:
                raise ValueError("AUTH_URL is invalid")
            auth_origin = f"{parsed_auth_url.scheme}://{parsed_auth_url.netloc}"

            signing_key = get_jwks_client(jwks_url).get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                signing_key,
                algorithms=["EdDSA"],
                issuer=auth_origin,
                audience=auth_origin,
                options={"require": ["exp", "iat", "sub"]},
            )
        except (PyJWKClientError, PyJWTError, ValueError, OSError) as error:
            raise AuthenticationFailed("Invalid or expired Neon Auth token.") from error

        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise AuthenticationFailed("Neon Auth token has no user subject.")

        return NeonAuthUser(claims), claims

    def authenticate_header(self, request):
        return "Bearer"
