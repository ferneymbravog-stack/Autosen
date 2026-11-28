"""
Token de acceso para la API móvil (/api/**).

Se usa un token firmado con SECRET_KEY (django.core.signing): no necesita tabla
nueva ni librerías externas, caduca solo (API_TOKEN_DURACION_SEG) y no se puede
falsificar sin la clave del servidor.

La app lo recibe en la respuesta de /api/auth/login (clave "token") y lo envía en
cada petición con la cabecera:

    Authorization: Bearer <token>        (o bien  X-API-Token: <token>)

Compatibilidad: mientras API_TOKEN_OBLIGATORIO=False (desarrollo) las peticiones
sin token se siguen aceptando, para no romper la app Android actual. En producción
se activa API_TOKEN_OBLIGATORIO=True y toda petición protegida exige el token.
Si llega un token, SIEMPRE se valida y se comprueba que el correo o el vehículo
pertenezcan al cliente dueño del token.
"""
from functools import wraps

from django.conf import settings
from django.core import signing
from django.http import JsonResponse

from core.models import Cliente, Vehiculo

SALT = "autosen.api.token.v1"


def generar_token(cliente: Cliente) -> str:
    """Token firmado con el id del cliente y la fecha de emisión."""
    return signing.dumps({"c": cliente.pk}, salt=SALT, compress=True)


def cliente_desde_token(token: str) -> Cliente | None:
    """Devuelve el cliente activo dueño del token, o None si es inválido, caducó o la cuenta está bloqueada."""
    if not token:
        return None
    try:
        datos = signing.loads(token, salt=SALT, max_age=settings.API_TOKEN_DURACION_SEG)
    except (signing.BadSignature, signing.SignatureExpired, ValueError, TypeError):
        return None
    cliente = Cliente.objects.filter(pk=datos.get("c")).first() if isinstance(datos, dict) else None
    if cliente is None or cliente.estado == "bloqueado":
        return None
    return cliente


def token_de_peticion(request) -> str:
    cabecera = request.META.get("HTTP_AUTHORIZATION", "").strip()
    if cabecera.lower().startswith("bearer "):
        return cabecera[7:].strip()
    return request.META.get("HTTP_X_API_TOKEN", "").strip()


def _error(mensaje: str, status: int) -> JsonResponse:
    return JsonResponse({"ok": False, "mensaje": mensaje}, status=status, json_dumps_params={"ensure_ascii": False})


def token_api(correo_kw: str | None = None, correo_param: str | None = None,
              vehiculo_kw: str | None = None, vehiculo_param: str | None = None):
    """
    Protege una vista de la API con el token.

    - correo_kw / correo_param: el correo (en la URL o en el formulario) debe ser el del dueño del token.
    - vehiculo_kw / vehiculo_param: el vehículo (en la URL o en el formulario) debe ser del dueño del token.
    """

    def decorador(vista):
        @wraps(vista)
        def envoltura(request, *args, **kwargs):
            token = token_de_peticion(request)
            request.api_cliente = None
            if not token:
                if settings.API_TOKEN_OBLIGATORIO:
                    return _error("Token de acceso requerido.", 401)
                return vista(request, *args, **kwargs)

            cliente = cliente_desde_token(token)
            if cliente is None:
                return _error("Token inválido o expirado. Inicia sesión de nuevo.", 401)
            request.api_cliente = cliente

            correo = kwargs.get(correo_kw) if correo_kw else request.POST.get(correo_param) if correo_param else None
            if correo is not None and correo.strip().lower() != (cliente.correo or "").strip().lower():
                return _error("No tienes permisos sobre este cliente.", 403)

            id_vehiculo = kwargs.get(vehiculo_kw) if vehiculo_kw else (
                request.POST.get(vehiculo_param) if vehiculo_param else None)
            if id_vehiculo not in (None, ""):
                try:
                    id_vehiculo = int(id_vehiculo)
                except (TypeError, ValueError):
                    id_vehiculo = None
                if id_vehiculo is not None:
                    dueno = Vehiculo.objects.filter(pk=id_vehiculo).values_list("cliente_id", flat=True).first()
                    if dueno is not None and dueno != cliente.pk:
                        return _error("No tienes permisos sobre este vehículo.", 403)
            return vista(request, *args, **kwargs)

        return envoltura

    return decorador
